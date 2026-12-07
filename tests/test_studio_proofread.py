"""Synthetic unit and HTTP integration tests for the in-app proofreading pass (Studio).

All tests use synthetic fixtures, ``MemoryKeychainBackend``, and ``FakeAssistantProvider``
with zero live network calls, zero live macOS Keychain calls, and zero access to real books.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
import stat
import threading

from fastapi.testclient import TestClient
import pytest

from book_library import citation_styles, outgoing_check, studio_proofread
from book_library.agent_checkpoint import (
    DISPATCH_MODE_IN_APP_POINTER,
    AgentCheckpoint,
    PolicyRefusalError,
)
from book_library.assistant import (
    AssistantBudget,
    AssistantBudgetExceededError,
    AssistantBudgetRequiredError,
    ClaudeAdapter,
    CompletionRequest,
    CompletionResponse,
    FakeAssistantProvider,
    GeminiAdapter,
    MemoryKeychainBackend,
    OpenAIAdapter,
    ProviderResponseError,
    ProviderTimeoutError,
    TokenUsage,
    accept_assistant_budget,
    configure_assistant_model,
    raise_assistant_monthly_limit,
    save_provider_key,
    set_assistant_enabled,
)
from book_library.service import Library
from book_library.web import create_app
from book_library.work_record import REDACTED_BUNDLE_NOTICE, Actor
from test_service import docx
from test_studio import _make_docx_draft_bytes

LOCAL_BASE = 'http://127.0.0.1:18765'
ORIGIN = {'Origin': LOCAL_BASE}
SYNTH_KEY = 'synthetic-proofread-test-key-9876'

LOCAL_ONLY_QUOTE = 'Copper birds gather beside the winter river with silver lanterns.'
EXTERNAL_ALLOWED_QUOTE = 'Harbor winds announce the autumn tide across quiet piers.'


@dataclass
class _RecordingFakeProvider(FakeAssistantProvider):
    """FakeAssistantProvider subclass that also records exact CompletionRequest objects."""

    recorded_requests: list[CompletionRequest] = field(default_factory=list)

    def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
        self.recorded_requests.append(request)
        return super().complete(request, api_key=api_key)

    def enqueue_response(
        self,
        *,
        structured_data: dict,
        model: str,
        usage: TokenUsage,
    ) -> None:
        self.queue_response(
            CompletionResponse(
                provider=self.provider_id,
                model=model,
                requested_model=model,
                text=json.dumps(structured_data),
                structured_data=structured_data,
                usage=usage,
            )
        )

    def enqueue_error(self, exc: Exception) -> None:
        self.queue_response(exc)


class _BoomKeychain:
    """Fails if anything touches Keychain during read-only Studio page loads."""

    def get(self, provider: str) -> str | None:
        raise AssertionError(f'Unexpected Keychain.get({provider!r}) during read-only page load')

    def set(self, provider: str, secret: str) -> None:
        raise AssertionError('Unexpected Keychain.set')

    def delete(self, provider: str) -> bool:
        raise AssertionError('Unexpected Keychain.delete')


def _clear_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        'OPENAI_API_KEY',
        'LIBRARY_OPENAI_ENV',
        'ANTHROPIC_API_KEY',
        'LIBRARY_ANTHROPIC_ENV',
        'GEMINI_API_KEY',
        'LIBRARY_GEMINI_ENV',
    ):
        monkeypatch.delenv(var, raising=False)


def _build_proofread_library(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    citation_style: str = 'chicago_18',
    enable_assistant: bool = True,
    accept_budget: bool = True,
    monthly_usd: str = '10',
    provider: str = 'openai',
    default_level: str = 'everyday',
    work_record_enabled: bool = True,
    course_ai_policy: dict | None = None,
    project_ai_policy: dict | None = None,
) -> tuple[Library, dict, MemoryKeychainBackend, Path]:
    """Create a synthetic library with one Local-only book and one External-AI-allowed book."""
    _clear_provider_env(monkeypatch)
    root = tmp_path / 'library'

    local_src = docx(
        root / 'Winter River' / 'WinterRiver.docx',
        [
            ('Heading1', 'Publication'),
            'The Winter River',
            'Jane Doe',
            'North Press, 2024',
            ('Heading1', 'Chapter 1'),
            LOCAL_ONLY_QUOTE + ' This sentence belongs exclusively to the restricted work.',
        ],
    )
    allowed_src = docx(
        root / 'Harbor Notes' / 'HarborNotes.docx',
        [
            ('Heading1', 'Publication'),
            'Harbor Notes',
            'Samuel Reed',
            'East Press, 2023',
            ('Heading1', 'Chapter 1'),
            EXTERNAL_ALLOWED_QUOTE + ' Merchants record each arrival in neat ledgers.',
        ],
    )
    (root / '.catalog').mkdir(parents=True, exist_ok=True)
    (root / '.catalog' / 'library.json').write_text(
        json.dumps(
            {
                'books': [
                    {
                        'title': 'The Winter River',
                        'author': 'Jane Doe',
                        'folder': str(local_src.parent),
                        'files': [{'path': str(local_src), 'name': local_src.name, 'format': 'docx'}],
                    },
                    {
                        'title': 'Harbor Notes',
                        'author': 'Samuel Reed',
                        'folder': str(allowed_src.parent),
                        'files': [{'path': str(allowed_src), 'name': allowed_src.name, 'format': 'docx'}],
                    },
                ]
            }
        ),
        encoding='utf-8',
    )

    lib = Library(root)
    lib.sync()
    downloads_dir = tmp_path / 'downloads'
    downloads_dir.mkdir(parents=True, exist_ok=True)
    lib._downloads_dir = downloads_dir  # type: ignore[attr-defined]

    # Mark The Winter River as Local only and Harbor Notes as External AI allowed.
    works = lib.books()
    winter_work = next(w for w in works if 'Winter River' in w['title'])
    harbor_work = next(w for w in works if 'Harbor Notes' in w['title'])
    lib.set_ai_permission(
        winter_work['id'],
        'local-only',
        reason='Synthetic restricted Bookshare/copyrighted source',
    )
    lib.set_ai_permission(
        harbor_work['id'],
        'external-allowed',
        reason='Synthetic public-domain note',
        confirm_less_restrictive=True,
    )

    keychain = MemoryKeychainBackend()
    lib._assistant_keychain = keychain  # type: ignore[attr-defined]
    if enable_assistant:
        save_provider_key(lib, provider, SYNTH_KEY, keychain=keychain)
        configure_assistant_model(
            lib,
            provider=provider,
            default_level=default_level,
            keychain=keychain,
        )
        set_assistant_enabled(
            lib,
            enabled=True,
            expected_provider=provider,
            keychain=keychain,
        )
    if accept_budget:
        accept_assistant_budget(lib, monthly_usd=monthly_usd, timezone='UTC')

    course = lib.create_course(
        term='Spring 2027',
        title='Methods Seminar',
        citation_style=citation_style,
        ai_policy_restrictions=course_ai_policy,
    )
    project = lib.create_project(
        title='Seminar Paper',
        course_id=course['id'],
        work_record_enabled=work_record_enabled,
        ai_policy_restrictions=project_ai_policy,
    )
    return lib, project, keychain, downloads_dir


def _http_client(lib: Library) -> tuple[TestClient, dict[str, str]]:
    app = create_app(lib)
    client = TestClient(app, base_url=LOCAL_BASE)
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    csrf = boot.json()['csrf']
    headers = {**ORIGIN, 'X-CSRF-Token': csrf}
    return client, headers


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode('ascii')


# ---------------------------------------------------------------------------
# 1. Extensible Chicago 18 citation style profile
# ---------------------------------------------------------------------------


def test_chicago_18_profile_loaded_and_data_only_extensible(tmp_path: Path) -> None:
    profiles = citation_styles.load_citation_style_profiles()
    assert 'chicago_18' in profiles
    chicago = profiles['chicago_18']
    assert chicago.name == 'Chicago 18 notes-bibliography'
    assert chicago.edition == '18th edition'
    assert chicago.system == 'notes-bibliography'
    assert len(chicago.official_rule_links) >= 2
    for link in chicago.official_rule_links:
        assert link.url.startswith('https://www.chicagomanualofstyle.org/')
    assert len(chicago.style_check_guidance) >= 5
    assert all(rule.severity == 'note' for rule in chicago.style_check_guidance)
    assert len(chicago.synthetic_test_examples) >= 3
    for ex in chicago.synthetic_test_examples:
        assert chicago.rule_by_id(ex.rule_id) is not None

    # Data-only extensibility: adding a new JSON file in profiles_dir requires zero code changes.
    custom_dir = tmp_path / 'styles'
    custom_dir.mkdir()
    sample_profile = {
        'schema_version': 1,
        'id': 'sample_author_date',
        'name': 'Sample Author-Date Style',
        'short_name': 'Sample AD',
        'edition': '1st edition',
        'system': 'author-date',
        'description': 'Synthetic test style verifying data-only extensibility.',
        'profile_version': 'sample-ad-2026-v1',
        'official_rule_links': [
            {
                'title': 'Sample Official Guide',
                'url': 'https://example.org/style-guide',
                'description': 'Synthetic HTTPS official link.',
            }
        ],
        'prompt_guidance_summary': 'Emit reviewable style notes only.',
        'style_check_guidance': [
            {
                'rule_id': 'in_text_year',
                'title': 'Author-year parentheses',
                'guidance': 'Check that in-text citations include author and publication year.',
                'severity': 'note',
                'rule_url': 'https://example.org/style-guide',
            }
        ],
        'synthetic_test_examples': [
            {
                'example_id': 'ex_1',
                'label': 'Missing year',
                'input_sample': 'See (Rivera) for the argument.',
                'expected_note_focus': 'Note that publication year is omitted.',
                'rule_id': 'in_text_year',
            }
        ],
    }
    (custom_dir / 'sample_author_date.json').write_text(json.dumps(sample_profile), encoding='utf-8')
    loaded = citation_styles.load_citation_style_profiles(profiles_dir=custom_dir)
    assert list(loaded.keys()) == ['sample_author_date']
    fetched = citation_styles.get_citation_style_profile('sample_author_date', profiles_dir=custom_dir)
    assert fetched is not None
    assert fetched.name == 'Sample Author-Date Style'
    assert 'in_text_year' in fetched.format_prompt_block()


def test_citation_style_profile_validation_fails_closed(tmp_path: Path) -> None:
    def _write(subdir: str, filename: str, payload: dict) -> Path:
        d = tmp_path / subdir
        d.mkdir()
        p = d / filename
        p.write_text(json.dumps(payload), encoding='utf-8')
        return d

    base = {
        'schema_version': 1,
        'id': 'bad_style',
        'name': 'Bad Style',
        'short_name': 'Bad',
        'edition': '1st',
        'system': 'notes',
        'description': 'Bad test profile.',
        'profile_version': 'v1',
        'official_rule_links': [{'title': 'Guide', 'url': 'https://example.org/g', 'description': 'ok'}],
        'prompt_guidance_summary': 'Notes only.',
        'style_check_guidance': [
            {'rule_id': 'r1', 'title': 'Rule', 'guidance': 'Check.', 'severity': 'note'}
        ],
        'synthetic_test_examples': [
            {'example_id': 'e1', 'label': 'Ex', 'input_sample': 'Text', 'expected_note_focus': 'Note', 'rule_id': 'r1'}
        ],
    }

    # Reject non-HTTPS link
    bad_url = json.loads(json.dumps(base))
    bad_url['official_rule_links'][0]['url'] = 'http://example.org/insecure'
    with pytest.raises(ValueError, match='https://'):
        citation_styles.load_citation_style_profiles(profiles_dir=_write('d1', 'bad_style.json', bad_url))

    # Reject severity != 'note' (never silent rewrites)
    bad_sev = json.loads(json.dumps(base))
    bad_sev['style_check_guidance'][0]['severity'] = 'rewrite'
    with pytest.raises(ValueError, match='severity'):
        citation_styles.load_citation_style_profiles(profiles_dir=_write('d2', 'bad_style.json', bad_sev))

    # Reject filename/id mismatch
    with pytest.raises(ValueError, match='does not match'):
        citation_styles.load_citation_style_profiles(profiles_dir=_write('d3', 'other_name.json', base))

    # Reject symlinked profile file
    sym_dir = tmp_path / 'd_sym'
    sym_dir.mkdir()
    real_target = tmp_path / 'target_style.json'
    real_target.write_text(json.dumps(base), encoding='utf-8')
    os.symlink(real_target, sym_dir / 'bad_style.json')
    with pytest.raises(ValueError, match='ordinary regular JSON file'):
        citation_styles.load_citation_style_profiles(profiles_dir=sym_dir)


# ---------------------------------------------------------------------------
# 2. Withheld quotations round-trip, quotation protection, Chicago 18 notes, Careful pricing
# ---------------------------------------------------------------------------


def test_withheld_quotations_roundtrip_quotation_protection_and_chicago_notes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(
        tmp_path,
        monkeypatch,
        citation_style='chicago_18',
        default_level='everyday',  # Proofreading must still default to Careful!
    )

    draft_bytes = _make_docx_draft_bytes(
        [
            f'In teh opening section, Doe observes: "{LOCAL_ONLY_QUOTE}" This frames the study.',
            f'Meanwhile, Reed notes: "{EXTERNAL_ALLOWED_QUOTE}" We recieve this evidence carefully.',
        ],
        footnotes={
            '1': 'Jane Doe, The Winter River (North Press, 2024), 12.',
            '2': 'Ibid., 14.',
        },
    )

    fake = _RecordingFakeProvider(provider_id='openai')
    fake.enqueue_response(
        structured_data={
            'edits': [
                # Valid edit outside quotation, referencing withheld placeholder in context
                {
                    'category': 'spelling',
                    'before': 'In teh opening section',
                    'after': 'In the opening section',
                    'anchor': 'Body, paragraph 1',
                    'context': 'In teh opening section, Doe observes: "[Quotation 1, kept on this computer]"',
                    'note': 'Fix transposed letters in "the".',
                },
                # Valid edit outside allowed quotation
                {
                    'category': 'spelling',
                    'before': 'We recieve this evidence',
                    'after': 'We receive this evidence',
                    'anchor': 'Body, paragraph 2',
                    'context': 'We recieve this evidence carefully.',
                    'note': 'Fix spelling of "receive".',
                },
                # ILLEGAL: tries to edit inside withheld quotation placeholder -> MUST BE DROPPED
                {
                    'category': 'punctuation',
                    'before': '[Quotation 1, kept on this computer]',
                    'after': 'Altered placeholder text',
                    'anchor': 'Body, paragraph 1',
                    'context': 'Attempted placeholder edit',
                    'note': 'Should be filtered out.',
                },
                # ILLEGAL: tries to edit inside External-AI-allowed direct quotation -> MUST BE DROPPED
                {
                    'category': 'spelling',
                    'before': 'Harbor winds announce the autumn tide',
                    'after': 'Harbor breezes announce the autumn tide',
                    'anchor': 'Body, paragraph 2',
                    'context': 'Attempted direct quotation edit',
                    'note': 'Should be filtered out.',
                },
            ],
            'substantive_notes': [
                {
                    'topic': 'Transition',
                    'anchor': 'Body, paragraph 2',
                    'comment': 'Consider linking "[Quotation 1, kept on this computer]" more explicitly to Reed.',
                }
            ],
            'citation_style_notes': [
                {
                    'rule_id': 'cmos18_shortened_notes_not_ibid',
                    'anchor': 'Footnote 2',
                    'comment': 'Chicago 18 favors concise shortened notes over Ibid. for clarity beside "[Quotation 1, kept on this computer]".',
                }
            ],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=1000, output_tokens=200, total_tokens=1200, complete=True),
    )

    result = lib.studio_proofread_draft(
        project['id'],
        draft_source='upload',
        raw_bytes=draft_bytes,
        filename='seminar-draft.docx',
        note='First careful pass',
        request_id='req_proof_roundtrip_1',
        keychain=keychain,
        adapter=fake,
    )

    assert result['ok'] is True
    assert result['replayed'] is False
    assert result['withheld_quotation_count'] >= 1
    assert result['dropped_quotation_edits_count'] == 2
    assert result['chunk_count'] == 1

    # Verify ZERO restricted Local-only wording was sent in ANY prompt/message!
    assert len(fake.recorded_requests) == 1
    sent_req = fake.recorded_requests[0]
    assert sent_req.model == 'gpt-6.2-astra'  # Careful default even when chat default is Everyday
    assert sent_req.temperature is None  # Cross-provider safe (OpenAI + Claude + Gemini)
    combined_sent = (sent_req.system_prompt or '') + '\n' + '\n'.join(m.content for m in sent_req.messages)
    assert '[Quotation 1, kept on this computer]' in combined_sent
    assert 'Copper birds gather' not in combined_sent
    assert 'winter river with silver lanterns' not in combined_sent
    assert EXTERNAL_ALLOWED_QUOTE in combined_sent
    assert 'Chicago 18 notes-bibliography' in (sent_req.system_prompt or '')

    # Verify restored proposals & dropped quotation edits
    p = result['proofread_pass']
    assert p['producer'] == 'reading_room_studio_ai'
    assert p['provider'] == 'openai'
    assert p['model'] == 'gpt-6.2-astra'
    assert p['level'] == 'careful'
    assert p['instruction_version'] == 'proofread-v1'
    assert p['citation_style'] == 'chicago_18'
    assert p['withheld_quotation_count'] >= 1

    # Only the 2 valid edits survive; the 2 quotation-targeting edits were dropped
    assert len(p['edits']) == 2
    assert [e['before'] for e in p['edits']] == ['In teh opening section', 'We recieve this evidence']
    # Placeholder cleanly restored in edit context!
    assert LOCAL_ONLY_QUOTE in p['edits'][0]['context']
    assert '[Quotation 1, kept on this computer]' not in p['edits'][0]['context']

    # Citation style note attached as reviewable note with verified official URL (never silent rewrite)
    citation_notes = [c for c in p['comments'] if c.get('note_kind') == 'citation_style']
    substantive_notes = [c for c in p['comments'] if c.get('note_kind') != 'citation_style']
    assert len(citation_notes) == 1
    assert citation_notes[0]['rule_id'] == 'cmos18_shortened_notes_not_ibid'
    assert citation_notes[0]['rule_url'] == 'https://www.chicagomanualofstyle.org/tools_citationguide.html'
    assert LOCAL_ONLY_QUOTE in citation_notes[0]['comment']
    assert len(substantive_notes) == 1
    assert LOCAL_ONLY_QUOTE in substantive_notes[0]['comment']

    # Verify Careful pricing ($8/M input, $40/M output): 1000*$8/1M + 200*$40/1M = $0.008 + $0.008 = $0.0160
    assert Decimal(result['cost_usd']) == Decimal('0.0160')
    meter = AssistantBudget(lib.state).meter()
    assert Decimal(meter['spent_or_reserved_usd']) == Decimal('0.0160')
    assert meter['requests'] == 1

    # Verify work record entries: snapshot 0o600, outgoing_text_withheld without leaking text, AI revisions
    wr = lib.project_work_record(project['id'])
    assert wr['verification']['valid'] is True
    entry_types = [e['entry_type'] for e in wr['entries']]
    assert 'outgoing_check_match_found' in entry_types
    assert 'outgoing_text_withheld' in entry_types
    assert 'draft_snapshot' in entry_types
    assert 'ai_revision' in entry_types
    for ev in wr['entries']:
        if ev['entry_type'] in ('outgoing_check_match_found', 'outgoing_text_withheld'):
            raw_dump = json.dumps(ev)
            assert 'Copper birds gather' not in raw_dump

    snap_entries = [e for e in wr['entries'] if e['entry_type'] == 'draft_snapshot']
    snap_path = lib.state / 'work-records' / snap_entries[-1]['details']['archive_relpath']
    assert stat.S_IMODE(snap_path.stat().st_mode) == 0o600

    # Idempotent replay with same request_id must NOT call provider again or charge budget again
    replay = lib.studio_proofread_draft(
        project['id'],
        draft_source='upload',
        raw_bytes=draft_bytes,
        filename='seminar-draft.docx',
        note='First careful pass',
        request_id='req_proof_roundtrip_1',
        keychain=keychain,
        adapter=fake,
    )
    assert replay['replayed'] is True
    assert replay['pass_id'] == result['pass_id']
    assert len(fake.recorded_requests) == 1
    assert AssistantBudget(lib.state).meter()['requests'] == 1

    # Conflicting request_id with different level raises ValueError
    with pytest.raises(ValueError, match='already used'):
        lib.studio_proofread_draft(
            project['id'],
            draft_source='upload',
            raw_bytes=draft_bytes,
            filename='seminar-draft.docx',
            level='everyday',
            note='First careful pass',
            request_id='req_proof_roundtrip_1',
            keychain=keychain,
            adapter=fake,
        )


def test_blockquote_edits_dropped_deterministically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(tmp_path, monkeypatch)
    md_draft = (
        'My prose has a speling error before the blockquote.\n\n'
        '> This indented blockquote has intentionally archaic speling inside it.\n\n'
        'My closing prose is fine.\n'
    ).encode('utf-8')

    fake = _RecordingFakeProvider(provider_id='openai')
    fake.enqueue_response(
        structured_data={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'has a speling error',
                    'after': 'has a spelling error',
                    'anchor': 'Body, paragraph 1',
                    'context': 'My prose has a speling error before the blockquote.',
                    'note': 'Fix spelling.',
                },
                {
                    'category': 'spelling',
                    'before': 'archaic speling inside',
                    'after': 'archaic spelling inside',
                    'anchor': 'Blockquote',
                    'context': 'This indented blockquote has intentionally archaic speling inside it.',
                    'note': 'Should be dropped because it is inside a blockquote.',
                },
            ],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=200, output_tokens=80, total_tokens=280, complete=True),
    )

    res = lib.studio_proofread_draft(
        project['id'],
        draft_source='upload',
        raw_bytes=md_draft,
        filename='blockquote-draft.md',
        keychain=keychain,
        adapter=fake,
    )
    assert res['dropped_quotation_edits_count'] == 1
    assert [e['before'] for e in res['proofread_pass']['edits']] == ['has a speling error']


# ---------------------------------------------------------------------------
# 3. Multi-provider (Claude & Gemini) + Everyday vs Careful pricing
# ---------------------------------------------------------------------------


def test_cross_provider_request_validation_and_claude_careful_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(
        tmp_path,
        monkeypatch,
        provider='claude',
        default_level='everyday',
    )
    md_draft = b'A brief essay with teh typo.\n'
    fake = _RecordingFakeProvider(provider_id='claude')
    fake.enqueue_response(
        structured_data={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'with teh typo',
                    'after': 'with the typo',
                    'anchor': 'Body, paragraph 1',
                    'context': 'A brief essay with teh typo.',
                    'note': 'Fix typo.',
                }
            ],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='claude-opus-5-5',
        usage=TokenUsage(input_tokens=1000, output_tokens=500, total_tokens=1500, complete=True),
    )
    res = lib.studio_proofread_draft(
        project['id'],
        draft_source='upload',
        raw_bytes=md_draft,
        filename='claude-draft.md',
        keychain=keychain,
        adapter=fake,
    )
    assert res['proofread_pass']['provider'] == 'claude'
    assert res['proofread_pass']['model'] == 'claude-opus-5-5'
    assert res['proofread_pass']['level'] == 'careful'
    # Claude Opus 5.5 Careful: $4/M input + $20/M output => 1000*$4/1M + 500*$20/1M = $0.004 + $0.010 = $0.0140
    assert Decimal(res['cost_usd']) == Decimal('0.0140')

    # Verify the emitted CompletionRequest passes pre-send validate_request on ALL 3 real adapters!
    req = fake.recorded_requests[0]
    OpenAIAdapter().validate_request(req)
    ClaudeAdapter().validate_request(req)
    GeminiAdapter().validate_request(req)


def test_explicit_everyday_level_uses_everyday_model_and_pricing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(
        tmp_path,
        monkeypatch,
        provider='openai',
        default_level='careful',
    )
    fake = _RecordingFakeProvider(provider_id='openai')
    fake.enqueue_response(
        structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
        model='gpt-6.2-sol',
        usage=TokenUsage(input_tokens=1000, output_tokens=200, total_tokens=1200, complete=True),
    )
    res = lib.studio_proofread_draft(
        project['id'],
        draft_source='upload',
        raw_bytes=b'Clean short prose.\n',
        filename='short.md',
        level='everyday',
        keychain=keychain,
        adapter=fake,
    )
    assert fake.recorded_requests[0].model == 'gpt-6.2-sol'
    assert res['proofread_pass']['level'] == 'everyday'
    # Everyday ($2/M input, $10/M output): 1000*$2/1M + 200*$10/1M = $0.0040 (4x less than Careful!)
    assert Decimal(res['cost_usd']) == Decimal('0.0040')


# ---------------------------------------------------------------------------
# 4. Chunking long drafts without splitting or losing footnotes
# ---------------------------------------------------------------------------


def test_long_draft_chunking_preserves_every_docx_and_md_footnote_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(tmp_path, monkeypatch)

    fn_texts = {
        '1': 'Footnote one explains archival provenance in Harbor Press records, 2021, page 18.',
        '2': 'Footnote two compares editorial conventions across three regional seminar volumes.',
        '3': 'Footnote three notes manuscript variants observed in chapter four.',
        '4': 'Footnote four documents the chronological sequence of council proceedings.',
    }
    paragraphs = [
        f'Paragraph {i}: ' + ('This synthetic analytical paragraph explores methodology and clear prose structure. ' * 4)
        for i in range(1, 7)
    ]
    docx_bytes = _make_docx_draft_bytes(paragraphs, footnotes=fn_texts)

    fake = _RecordingFakeProvider(provider_id='openai')
    for idx in range(1, 20):
        fake.enqueue_response(
            structured_data={
                'edits': [
                    {
                        'category': 'grammar',
                        'before': f'Paragraph {min(idx, 6)}: This synthetic',
                        'after': f'Paragraph {min(idx, 6)}: This clear synthetic',
                        'anchor': f'Body, paragraph {min(idx, 6)}',
                        'context': f'Chunk {idx}',
                        'note': f'Minor style polish {idx}.',
                    }
                ] if idx <= 2 else [],
                'substantive_notes': [],
                'citation_style_notes': [],
            },
            model='gpt-6.2-astra',
            usage=TokenUsage(input_tokens=200, output_tokens=50, total_tokens=250, complete=True),
        )

    res = studio_proofread.run_studio_proofread_pass(
        lib,
        project['id'],
        draft_source='upload',
        raw_bytes=docx_bytes,
        filename='long-essay.docx',
        keychain=keychain,
        adapter=fake,
        max_chunk_tokens=220,
    )
    assert res['chunk_count'] >= 3
    assert len(fake.recorded_requests) == res['chunk_count']
    chunk_prompts = [r.messages[0].content for r in fake.recorded_requests]

    # Every footnote must appear INTACT in EXACTLY ONE chunk — never split, never dropped, never duplicated!
    for nid, expected_fn in fn_texts.items():
        occurrences = sum(1 for body in chunk_prompts if expected_fn in body)
        assert occurrences == 1, f'Footnote {nid} appeared {occurrences} times across {res["chunk_count"]} chunks'

    assert res['token_usage']['input_tokens'] == 200 * res['chunk_count']
    assert res['token_usage']['output_tokens'] == 50 * res['chunk_count']
    assert len(res['proofread_pass']['edits']) == 2
    assert [e['edit_id'] for e in res['proofread_pass']['edits']] == ['edit_001', 'edit_002']

    # Also test Markdown footnote preservation across chunks
    md_fns = {
        'a': 'First markdown note with bibliographic detail from River Study, 44.',
        'b': 'Second markdown note discussing manuscript collation across two copies.',
        'c': 'Third markdown note verifying spelling of proper geographical names.',
    }
    md_text = (
        'First long paragraph explaining context[^a]. ' + ('Additional analytical prose continues cleanly. ' * 5) + '\n\n'
        'Second long paragraph building the central point[^b]. ' + ('Further evidence clarifies the claim. ' * 5) + '\n\n'
        'Third long paragraph drawing careful conclusions[^c]. ' + ('Closing synthesis ties ideas together. ' * 5) + '\n\n'
        f"[^a]: {md_fns['a']}\n"
        f"[^b]: {md_fns['b']}\n"
        f"[^c]: {md_fns['c']}\n"
    ).encode('utf-8')
    fake_md = _RecordingFakeProvider(provider_id='openai')
    for _ in range(20):
        fake_md.enqueue_response(
            structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
            model='gpt-6.2-astra',
            usage=TokenUsage(input_tokens=150, output_tokens=30, total_tokens=180, complete=True),
        )
    res_md = studio_proofread.run_studio_proofread_pass(
        lib,
        project['id'],
        draft_source='upload',
        raw_bytes=md_text,
        filename='long-essay.md',
        keychain=keychain,
        adapter=fake_md,
        max_chunk_tokens=220,
    )
    assert res_md['chunk_count'] >= 3
    md_prompts = [r.messages[0].content for r in fake_md.recorded_requests]
    for fid, expected_fn in md_fns.items():
        occurrences = sum(1 for body in md_prompts if expected_fn in body)
        assert occurrences == 1, f'Markdown footnote {fid} appeared {occurrences} times'


# ---------------------------------------------------------------------------
# 5. Budget refusal & uncertain timeout retention (zero spurious outgoing events)
# ---------------------------------------------------------------------------


def test_unaccepted_and_exceeded_budget_block_before_sending_without_spurious_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(
        tmp_path,
        monkeypatch,
        accept_budget=False,
    )
    draft_with_local_quote = f'Note: "{LOCAL_ONLY_QUOTE}"\n'.encode('utf-8')
    fake = _RecordingFakeProvider(provider_id='openai')
    lib._assistant_adapters = {'openai': fake}  # type: ignore[attr-defined]

    client, headers = _http_client(lib)
    resp = client.post(
        f'/api/projects/{project["id"]}/studio/proofread',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'budget-test.md',
                'draft_format': 'md',
                'draft_base64': _b64(draft_with_local_quote),
            }
        },
    )
    assert resp.status_code == 409
    assert 'budget' in resp.json()['error'].lower()
    assert len(fake.recorded_requests) == 0
    # Zero spurious outgoing_text_withheld events because nothing was sent!
    wr = lib.project_work_record(project['id'])
    assert not any(e['entry_type'] == 'outgoing_text_withheld' for e in wr['entries'])

    # Now accept a tiny $0.01 monthly budget: Careful max_output_tokens=8192 reserve (~$0.33) exceeds $0.01
    accept_assistant_budget(lib, monthly_usd='0.01', timezone='UTC')
    resp_exceeded = client.post(
        f'/api/projects/{project["id"]}/studio/proofread',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'budget-test.md',
                'draft_format': 'md',
                'draft_base64': _b64(draft_with_local_quote),
            }
        },
    )
    assert resp_exceeded.status_code == 409
    assert len(fake.recorded_requests) == 0
    wr_after = lib.project_work_record(project['id'])
    assert not any(e['entry_type'] == 'outgoing_text_withheld' for e in wr_after['entries'])

    # Now accept $10 budget and simulate a provider timeout -> HTTP 504, uncertain hold retained,
    # and outgoing_text_withheld IS recorded because sanitized text was dispatched!
    accept_assistant_budget(lib, monthly_usd='10', timezone='UTC')
    fake.enqueue_error(
        ProviderTimeoutError(
            'Provider timed out while proofreading.',
            provider='openai',
            model='gpt-6.2-astra',
            uncertain_cost=True,
        )
    )
    resp_timeout = client.post(
        f'/api/projects/{project["id"]}/studio/proofread',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'budget-test.md',
                'draft_format': 'md',
                'draft_base64': _b64(draft_with_local_quote),
            }
        },
    )
    assert resp_timeout.status_code == 504
    meter = AssistantBudget(lib.state).meter()
    assert meter['uncertain_reservations'] == 1
    assert Decimal(meter['spent_or_reserved_usd']) > Decimal('0')
    wr_timeout = lib.project_work_record(project['id'])
    assert any(e['entry_type'] == 'outgoing_text_withheld' for e in wr_timeout['entries'])


# ---------------------------------------------------------------------------
# 6. Policy enforcement: forbid_proofreading & forbid_all_ai
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('rule', ['forbid_proofreading', 'forbid_all_ai'])
def test_policy_rules_block_proofreading_in_code_and_record_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rule: str,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(
        tmp_path,
        monkeypatch,
        course_ai_policy={rule: True},
    )
    fake = _RecordingFakeProvider(provider_id='openai')
    lib._assistant_adapters = {'openai': fake}  # type: ignore[attr-defined]

    client, headers = _http_client(lib)
    resp = client.post(
        f'/api/projects/{project["id"]}/studio/proofread',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'policy-test.md',
                'draft_format': 'md',
                'draft_base64': _b64(f'Draft with "{LOCAL_ONLY_QUOTE}"\n'.encode('utf-8')),
            }
        },
    )
    assert resp.status_code == 403
    assert rule in resp.json()['error']
    assert len(fake.recorded_requests) == 0
    assert AssistantBudget(lib.state).meter()['requests'] == 0

    wr = lib.project_work_record(project['id'])
    refusals = [e for e in wr['entries'] if e['entry_type'] == 'agent_policy_refusal']
    assert len(refusals) == 1
    assert refusals[0]['details']['rule'] == rule
    assert refusals[0]['details']['cli_command'] == 'studio-proofread'
    assert not any(e['entry_type'] == 'outgoing_text_withheld' for e in wr['entries'])

    # Recording an explicit author override allows the pass to proceed
    lib.record_project_ai_override(
        project['id'],
        rule=rule,
        reason='Instructor approved mechanics proofreading for final revision.',
    )
    fake.enqueue_response(
        structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=100, output_tokens=20, total_tokens=120, complete=True),
    )
    resp_ok = client.post(
        f'/api/projects/{project["id"]}/studio/proofread',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'policy-test.md',
                'draft_format': 'md',
                'draft_base64': _b64(b'Clean prose after override.\n'),
            }
        },
    )
    assert resp_ok.status_code == 200
    assert resp_ok.json()['ok'] is True
    assert len(fake.recorded_requests) == 1


def test_policy_refusal_does_not_enable_paused_work_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(
        tmp_path,
        monkeypatch,
        work_record_enabled=False,
        project_ai_policy={'forbid_proofreading': True},
    )
    fake = _RecordingFakeProvider(provider_id='openai')
    with pytest.raises(PolicyRefusalError) as exc_info:
        lib.studio_proofread_draft(
            project['id'],
            draft_source='upload',
            raw_bytes=b'Draft text.\n',
            filename='paused.md',
            keychain=keychain,
            adapter=fake,
        )
    assert exc_info.value.refusal['rule'] == 'forbid_proofreading'
    assert exc_info.value.refusal['work_record_recorded'] is False
    assert lib.project(project['id'])['work_record_enabled'] is False


# ---------------------------------------------------------------------------
# 7. Review decisions, resume, final export reconciliation (ambiguous provisional), confirmation, bundle
# ---------------------------------------------------------------------------


def test_review_decisions_resume_reconciliation_ambiguous_provisional_and_confirmation_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(tmp_path, monkeypatch)
    fake = _RecordingFakeProvider(provider_id='openai')
    lib._assistant_adapters = {'openai': fake}  # type: ignore[attr-defined]

    # Draft has two identical "teh" occurrences so changing one creates an ambiguous match!
    before_draft = (
        'Paragraph one mentions teh archive clearly.\n\n'
        'Paragraph two has recieve in the middle.\n\n'
        'Paragraph three mentions teh archive again.\n'
    ).encode('utf-8')

    fake.enqueue_response(
        structured_data={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'teh archive',
                    'after': 'the archive',
                    'anchor': '',
                    'context': '',
                    'note': 'Fix "teh" to "the".',
                },
                {
                    'category': 'spelling',
                    'before': 'has recieve in',
                    'after': 'has receive in',
                    'anchor': 'Body, paragraph 2',
                    'context': 'Paragraph two has recieve in the middle.',
                    'note': 'Fix "recieve" to "receive".',
                },
            ],
            'substantive_notes': [],
            'citation_style_notes': [
                {
                    'rule_id': 'cmos18_note_vs_bibliography_punctuation',
                    'anchor': 'Bibliography',
                    'comment': 'Verify commas in notes versus periods in bibliography entries.',
                }
            ],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=400, output_tokens=150, total_tokens=550, complete=True),
    )

    client, headers = _http_client(lib)

    # 1. Run pass via HTTP
    pr_resp = client.post(
        f'/api/projects/{project["id"]}/studio/proofread',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'draft-v1.md',
                'draft_format': 'md',
                'draft_base64': _b64(before_draft),
                'request_id': 'http_pr_1',
            }
        },
    )
    assert pr_resp.status_code == 200
    pr_data = pr_resp.json()
    pass_id = pr_data['pass_id']
    assert pr_data['proofread_pass']['review_progress']['total_items'] == 3
    assert pr_data['proofread_pass']['review_progress']['decided_items'] == 0
    assert pr_data['proofread_pass']['review_progress']['next_undecided_index'] == 0

    # 2. Decide item 1 ("accepted") and verify resume points to item index 1 (edit_002)
    dec1 = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/decision',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'edit_id': 'edit_001',
                'decision': 'accepted',
                'request_id': 'dec_1',
            }
        },
    )
    assert dec1.status_code == 200
    prog1 = dec1.json()['proofread_pass']['review_progress']
    assert prog1['decided_items'] == 1
    assert prog1['remaining_items'] == 2
    assert prog1['next_undecided_index'] == 1

    # Reload Studio page data and verify resume progress persists cleanly!
    studio_get = client.get(f'/api/ui/projects/{project["id"]}/studio')
    assert studio_get.status_code == 200
    loaded_pass = studio_get.json()['data']['proofreading_passes'][0]
    assert loaded_pass['review_progress']['next_undecided_index'] == 1
    assert loaded_pass['edits'][0]['review_decision'] == 'accepted'

    # 3. Decide item 2 ("rewrite") and item 3 (citation note -> "reviewed")
    dec2 = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/decision',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'edit_id': 'edit_002',
                'decision': 'rewrite',
                'request_id': 'dec_2',
            }
        },
    )
    assert dec2.status_code == 200
    assert dec2.json()['proofread_pass']['review_progress']['next_undecided_index'] == 2

    dec3 = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/decision',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'comment_id': 'comment_001',
                'decision': 'reviewed',
                'request_id': 'dec_3',
            }
        },
    )
    assert dec3.status_code == 200
    prog3 = dec3.json()['proofread_pass']['review_progress']
    assert prog3['completed'] is True
    assert prog3['remaining_items'] == 0
    assert prog3['next_undecided_index'] is None

    # 4. Reconcile final exported draft where edit_001 is AMBIGUOUS (both "teh archive" and "the archive" exist!)
    # and edit_002 was adopted ("has receive in")
    final_draft = (
        'Paragraph one mentions the archive clearly.\n\n'
        'Paragraph two has receive in the middle.\n\n'
        'Paragraph three mentions teh archive again.\n'
    ).encode('utf-8')

    rec_resp = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/reconcile',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'draft_source': 'upload',
                'draft_filename': 'draft-final.md',
                'draft_format': 'md',
                'draft_base64': _b64(final_draft),
            }
        },
    )
    assert rec_resp.status_code == 200
    rec_data = rec_resp.json()
    reconciled_pass = rec_data['proofread_pass']
    e1 = next(e for e in reconciled_pass['edits'] if e['edit_id'] == 'edit_001')
    e2 = next(e for e in reconciled_pass['edits'] if e['edit_id'] == 'edit_002')
    assert e1['classification'] == 'ambiguous'
    assert e1['needs_author_confirmation'] is True
    assert e1['confirmed'] is False
    assert e2['classification'] == 'adopted'
    assert reconciled_pass['latest_reconciliation']['provisional'] is True

    # 5. Author explicitly confirms both edits via Studio confirm endpoint (bound to reconciliation SHA-256)
    conf_resp = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/confirm',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'decisions_json': json.dumps({'edit_001': 'adopted', 'edit_002': 'adopted'}),
                'checked_draft_sha256': rec_data['reconciliation']['current_sha256'],
                'request_id': 'conf_1',
                'note': 'Fixed paragraph 1; left paragraph 3 for second pass.',
            }
        },
    )
    assert conf_resp.status_code == 200
    confirmed_pass = conf_resp.json()['proofread_pass']
    assert all(e['confirmed'] is True for e in confirmed_pass['edits'])
    assert confirmed_pass['latest_reconciliation']['confirmed'] is True

    # 6. Exported work-record bundle includes in-app AI provenance and review decisions
    bundle = lib.export_work_record(project['id'], fmt='markdown')
    md_bundle = bundle['content'] if isinstance(bundle, dict) else str(bundle)
    assert 'gpt-6.2-astra' in md_bundle
    assert 'proofread-v1' in md_bundle


# ---------------------------------------------------------------------------
# 8. Zero-Keychain GET /studio & CSRF enforcement on all 4 new endpoints
# ---------------------------------------------------------------------------


def test_studio_get_never_touches_keychain_and_csrf_enforced_on_proofread_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, _, _ = _build_proofread_library(
        tmp_path,
        monkeypatch,
        enable_assistant=False,
        accept_budget=False,
    )
    lib._assistant_keychain = _BoomKeychain()  # type: ignore[attr-defined]
    client, _headers = _http_client(lib)

    resp = client.get(f'/api/ui/projects/{project["id"]}/studio')
    assert resp.status_code == 200
    data = resp.json()['data']
    assert data['assistant_status']['enabled'] is False
    assert data['assistant_status']['default_proofread_level'] == 'careful'
    assert data['citation_style_profile']['id'] == 'chicago_18'
    assert data['citation_style_profile']['name'] == 'Chicago 18 notes-bibliography'

    # Missing CSRF token -> HTTP 403 on every new POST endpoint
    for suffix in (
        '/studio/proofread',
        '/studio/proofread/decision',
        '/studio/proofread/reconcile',
        '/studio/proofread/confirm',
    ):
        r = client.post(
            f'/api/projects/{project["id"]}{suffix}',
            headers=ORIGIN,
            json={'fields': {}},
        )
        assert r.status_code == 403, f'Expected 403 CSRF rejection for {suffix}, got {r.status_code}'


def test_paused_work_record_disabled_assistant_and_non_chicago_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Paused work record refuses cleanly (HTTP 400) without calling provider or enabling recording
    lib_paused, proj_paused, _, _ = _build_proofread_library(
        tmp_path / 'paused',
        monkeypatch,
        work_record_enabled=False,
    )
    fake_paused = _RecordingFakeProvider(provider_id='openai')
    lib_paused._assistant_adapters = {'openai': fake_paused}  # type: ignore[attr-defined]
    client_p, headers_p = _http_client(lib_paused)
    resp_p = client_p.post(
        f'/api/projects/{proj_paused["id"]}/studio/proofread',
        headers=headers_p,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'draft.md',
                'draft_format': 'md',
                'draft_base64': _b64(b'Simple prose.\n'),
            }
        },
    )
    assert resp_p.status_code == 400
    assert len(fake_paused.recorded_requests) == 0
    assert lib_paused.project(proj_paused['id'])['work_record_enabled'] is False

    # 2. Assistant off refuses cleanly (HTTP 400) without calling provider or writing outgoing events
    lib_off, proj_off, _, _ = _build_proofread_library(
        tmp_path / 'off',
        monkeypatch,
        enable_assistant=False,
        accept_budget=True,
    )
    fake_off = _RecordingFakeProvider(provider_id='openai')
    lib_off._assistant_adapters = {'openai': fake_off}  # type: ignore[attr-defined]
    client_o, headers_o = _http_client(lib_off)
    resp_o = client_o.post(
        f'/api/projects/{proj_off["id"]}/studio/proofread',
        headers=headers_o,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'draft.md',
                'draft_format': 'md',
                'draft_base64': _b64(f'Note: "{LOCAL_ONLY_QUOTE}"\n'.encode('utf-8')),
            }
        },
    )
    assert resp_o.status_code == 400
    assert len(fake_off.recorded_requests) == 0
    wr_off = lib_off.project_work_record(proj_off['id'])
    assert not any(e['entry_type'] == 'outgoing_text_withheld' for e in wr_off['entries'])

    # 3. When no style profile is active, prompt omits Chicago guidance and style notes are ignored
    no_style_prompt = studio_proofread._build_proofread_system_prompt(None)
    assert 'Chicago 18 notes-bibliography' not in no_style_prompt
    assert 'No citation style profile is active' in no_style_prompt
    _edits, no_style_comments, _dropped, _warnings = studio_proofread._restore_and_filter_proposals(
        raw_edits=[],
        raw_substantive_notes=[],
        raw_citation_style_notes=[
            {
                'rule_id': 'cmos18_place_of_publication',
                'anchor': 'Footnote 1',
                'comment': 'Spurious Chicago note when no profile is active.',
            }
        ],
        restore_map=None,
        original_extracted='Simple prose.',
        segments=[],
        style_profile=None,
    )
    assert no_style_comments == []


def test_downloads_draft_proofread_and_drift_rejection_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, _, downloads_dir = _build_proofread_library(tmp_path, monkeypatch)
    fake = _RecordingFakeProvider(provider_id='openai')
    lib._assistant_adapters = {'openai': fake}  # type: ignore[attr-defined]

    dl_file = downloads_dir / 'seminar-dl.md'
    dl_file.write_text('Teh draft from Downloads.\n', encoding='utf-8')
    st = dl_file.stat()

    client, headers = _http_client(lib)
    # Wrong expected_size -> HTTP 409 DraftChangedError without calling provider
    resp_drift = client.post(
        f'/api/projects/{project["id"]}/studio/proofread',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'downloads',
                'download_filename': 'seminar-dl.md',
                'expected_mtime_ns': str(st.st_mtime_ns),
                'expected_size': str(st.st_size + 5),
            }
        },
    )
    assert resp_drift.status_code == 409
    assert len(fake.recorded_requests) == 0

    # Matching mtime/size succeeds
    fake.enqueue_response(
        structured_data={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'Teh draft',
                    'after': 'The draft',
                    'anchor': 'Body, paragraph 1',
                    'context': 'Teh draft from Downloads.',
                    'note': 'Fix spelling.',
                }
            ],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=80, output_tokens=40, total_tokens=120, complete=True),
    )
    resp_ok = client.post(
        f'/api/projects/{project["id"]}/studio/proofread',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'downloads',
                'download_filename': 'seminar-dl.md',
                'expected_mtime_ns': str(st.st_mtime_ns),
                'expected_size': str(st.st_size),
            }
        },
    )
    assert resp_ok.status_code == 200
    assert resp_ok.json()['proofread_pass']['edits'][0]['after'] == 'The draft'


def test_prose_edit_adjacent_to_restored_withheld_placeholder_survives_while_interior_edit_drops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(tmp_path, monkeypatch)
    draft_bytes = (
        f'In teh note, Doe writes "{LOCAL_ONLY_QUOTE}" with care.\n'
    ).encode('utf-8')
    fake = _RecordingFakeProvider(provider_id='openai')
    fake.enqueue_response(
        structured_data={
            'edits': [
                # Preserves placeholder untouched while fixing "teh" -> "the" OUTSIDE quotation
                {
                    'category': 'spelling',
                    'before': 'In teh note, Doe writes "[Quotation 1, kept on this computer]"',
                    'after': 'In the note, Doe writes "[Quotation 1, kept on this computer]"',
                    'anchor': 'Body, paragraph 1',
                    'context': 'In teh note, Doe writes "[Quotation 1, kept on this computer]" with care.',
                    'note': 'Fix "teh" outside quotation.',
                },
                # Mutates punctuation inside placeholder -> DROPPED
                {
                    'category': 'punctuation',
                    'before': '"[Quotation 1, kept on this computer]"',
                    'after': '"[Quotation 1, kept on this computer]!"',
                    'anchor': 'Body, paragraph 1',
                    'context': 'Attempted quote punctuation rewrite.',
                    'note': 'Should be dropped.',
                },
            ],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=120, output_tokens=80, total_tokens=200, complete=True),
    )
    res = lib.studio_proofread_draft(
        project['id'],
        draft_source='upload',
        raw_bytes=draft_bytes,
        filename='adjacent.md',
        keychain=keychain,
        adapter=fake,
    )
    assert res['dropped_quotation_edits_count'] == 1
    assert len(res['proofread_pass']['edits']) == 1
    kept = res['proofread_pass']['edits'][0]
    assert LOCAL_ONLY_QUOTE in kept['before']
    assert LOCAL_ONLY_QUOTE in kept['after']
    assert '[Quotation 1, kept on this computer]' not in kept['before']
    assert '[Quotation 1, kept on this computer]' not in kept['after']


# ---------------------------------------------------------------------------
# 9. Hardening regression tests (chunk checkpoints, mid-pass recheck,
#    filename privacy, quotation boundaries, DOCX callouts, bounds & redactions)
# ---------------------------------------------------------------------------


def test_mid_pass_policy_and_work_record_pause_stop_subsequent_chunks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A. Enabling forbid_proofreading after chunk 1 blocks chunk 2 before dispatch or spend.
    lib_pol, proj_pol, keychain_pol, _ = _build_proofread_library(tmp_path / 'pol', monkeypatch)
    long_md = '\n\n'.join(
        f'Paragraph {i}: ' + ' '.join(f'word{i}_{j}' for j in range(90)) + '.'
        for i in range(1, 5)
    ).encode('utf-8')

    @dataclass
    class _MidPassMutatingProvider(_RecordingFakeProvider):
        on_after_first: object = None

        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            resp = super().complete(request, api_key=api_key)
            if len(self.recorded_requests) == 1 and callable(self.on_after_first):
                self.on_after_first()
            return resp

    fake_pol = _MidPassMutatingProvider(
        provider_id='openai',
        on_after_first=lambda: lib_pol.update_project(
            proj_pol['id'],
            ai_policy='No proofreading.',
            ai_policy_restrictions={'forbid_proofreading': True},
        ),
    )
    for _ in range(4):
        fake_pol.enqueue_response(
            structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
            model='gpt-6.2-astra',
            usage=TokenUsage(input_tokens=150, output_tokens=30, total_tokens=180, complete=True),
        )
    with pytest.raises(PolicyRefusalError) as exc_pol:
        studio_proofread.run_studio_proofread_pass(
            lib_pol,
            proj_pol['id'],
            draft_source='upload',
            raw_bytes=long_md,
            filename='multi-pol.md',
            keychain=keychain_pol,
            adapter=fake_pol,
            max_chunk_tokens=220,
        )
    assert exc_pol.value.refusal['rule'] == 'forbid_proofreading'
    assert len(fake_pol.recorded_requests) == 1
    wr_pol = lib_pol.project_work_record(proj_pol['id'])
    assert any(e['entry_type'] == 'agent_policy_refusal' for e in wr_pol['entries'])

    # B. Pausing the project work record after chunk 1 blocks chunk 2 before dispatch or spend.
    lib_pause, proj_pause, keychain_pause, _ = _build_proofread_library(tmp_path / 'pause', monkeypatch)
    fake_pause = _MidPassMutatingProvider(
        provider_id='openai',
        on_after_first=lambda: lib_pause.set_project_work_record(proj_pause['id'], enabled=False),
    )
    for _ in range(4):
        fake_pause.enqueue_response(
            structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
            model='gpt-6.2-astra',
            usage=TokenUsage(input_tokens=150, output_tokens=30, total_tokens=180, complete=True),
        )
    with pytest.raises(ValueError, match='work record'):
        studio_proofread.run_studio_proofread_pass(
            lib_pause,
            proj_pause['id'],
            draft_source='upload',
            raw_bytes=long_md,
            filename='multi-pause.md',
            keychain=keychain_pause,
            adapter=fake_pause,
            max_chunk_tokens=220,
        )
    assert len(fake_pause.recorded_requests) == 1


def test_draft_filename_never_sent_to_provider_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(tmp_path, monkeypatch)
    fake = _RecordingFakeProvider(provider_id='openai')
    fake.enqueue_response(
        structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=80, output_tokens=20, total_tokens=100, complete=True),
    )
    sensitive_filename = 'Copper birds gather beside the winter river.md'
    res = lib.studio_proofread_draft(
        project['id'],
        draft_source='upload',
        raw_bytes=b'Plain essay prose without restricted words.\n',
        filename=sensitive_filename,
        keychain=keychain,
        adapter=fake,
    )
    sent_req = fake.recorded_requests[0]
    sent_blob = (sent_req.system_prompt or '') + '\n' + '\n'.join(m.content for m in sent_req.messages)
    assert 'Copper birds gather' not in sent_blob
    assert sensitive_filename not in sent_blob
    assert 'Draft excerpt (chunk 1 of 1, .md format).' in sent_blob
    # Local work record retains the original filename.
    assert res['proofread_pass']['filename'] == sensitive_filename


def test_partial_multi_chunk_failure_resumes_from_0600_checkpoint_without_collision_or_double_charge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A. Timeout on chunk 2 with near-max-length request_id -> retry with SAME request_id resumes chunk 2!
    lib, project, keychain, _ = _build_proofread_library(tmp_path / 'timeout', monkeypatch)
    draft_md = (
        'Paragraph 1 has teh first typo. ' + ' '.join(f'alpha{i}' for i in range(60)) + '.\n\n'
        'Paragraph 2 has recieve second typo. ' + ' '.join(f'beta{i}' for i in range(60)) + '.\n'
    ).encode('utf-8')
    long_req_id = 'r' + ('x' * 150)  # Near 160-char _SAFE_ID_RE boundary!

    fake = _RecordingFakeProvider(provider_id='openai')
    fake.enqueue_response(
        structured_data={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'has teh first typo',
                    'after': 'has the first typo',
                    'anchor': 'Body, paragraph 1',
                    'context': 'Paragraph 1 has teh first typo.',
                    'note': 'Fix first typo.',
                }
            ],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=300, output_tokens=80, total_tokens=380, complete=True),
    )
    fake.enqueue_error(ProviderTimeoutError('Chunk 2 timed out.', provider='openai', model='gpt-6.2-astra'))

    with pytest.raises(ProviderTimeoutError):
        studio_proofread.run_studio_proofread_pass(
            lib,
            project['id'],
            draft_source='upload',
            raw_bytes=draft_md,
            filename='two-chunk.md',
            request_id=long_req_id,
            keychain=keychain,
            adapter=fake,
            max_chunk_tokens=220,
        )
    assert len(fake.recorded_requests) == 2

    # Verify private 0o600 checkpoint exists and reservation IDs in ledger are bounded and namespaced.
    cp_dir = Path(lib.state) / studio_proofread.PROOFREAD_CHECKPOINTS_DIRNAME
    cp_files = list(cp_dir.glob('*.json'))
    assert len(cp_files) == 1
    assert stat.S_IMODE(cp_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(cp_files[0].stat().st_mode) == 0o600
    ledger_events = [
        json.loads(line)
        for line in (Path(lib.state) / 'assistant-costs.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    res_ids = [ev['request_id'] for ev in ledger_events if ev.get('kind') == 'reserve']
    assert len(res_ids) == 2
    assert all(rid.startswith('prchk_') and len(rid) <= 40 for rid in res_ids)

    # Retry with the EXACT SAME long_req_id: chunk 1 is NOT resent; chunk 2 succeeds with a new attempt ID.
    fake.enqueue_response(
        structured_data={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'has recieve second typo',
                    'after': 'has receive second typo',
                    'anchor': 'Body, paragraph 2',
                    'context': 'Paragraph 2 has recieve second typo.',
                    'note': 'Fix second typo.',
                }
            ],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=300, output_tokens=80, total_tokens=380, complete=True),
    )
    resumed = studio_proofread.run_studio_proofread_pass(
        lib,
        project['id'],
        draft_source='upload',
        raw_bytes=draft_md,
        filename='two-chunk.md',
        request_id=long_req_id,
        keychain=keychain,
        adapter=fake,
        max_chunk_tokens=220,
    )
    # Provider called only 1 more time (chunk 2), total 3 calls across both attempts!
    assert resumed['chunk_count'] == 2
    assert len(fake.recorded_requests) == 3
    assert sum('chunk 1 of 2' in req.messages[0].content for req in fake.recorded_requests) == 1
    assert sum('chunk 2 of 2' in req.messages[0].content for req in fake.recorded_requests) == 2
    assert [e['before'] for e in resumed['proofread_pass']['edits']] == [
        'has teh first typo',
        'has recieve second typo',
    ]
    assert any('Resumed 1 previously completed chunk' in w for w in resumed['warnings'])
    # Checkpoint file is removed cleanly once committed to the work record.
    assert list(cp_dir.glob('*.json')) == []

    # B. Budget-exceeded on chunk 2 -> raise limit -> retry with NEW request_id STILL resumes chunk 1!
    lib_b, proj_b, keychain_b, _ = _build_proofread_library(
        tmp_path / 'budget_resume',
        monkeypatch,
        monthly_usd='0.50',
    )
    fake_b = _RecordingFakeProvider(provider_id='openai')
    fake_b.enqueue_response(
        structured_data={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'has teh first typo',
                    'after': 'has the first typo',
                    'anchor': 'Body, paragraph 1',
                    'context': 'Paragraph 1 has teh first typo.',
                    'note': 'Fix first typo.',
                }
            ],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=5000, output_tokens=6000, total_tokens=11000, complete=True),
    )
    with pytest.raises(AssistantBudgetExceededError):
        studio_proofread.run_studio_proofread_pass(
            lib_b,
            proj_b['id'],
            draft_source='upload',
            raw_bytes=draft_md,
            filename='two-chunk.md',
            request_id='budget_attempt_1',
            keychain=keychain_b,
            adapter=fake_b,
            max_chunk_tokens=220,
        )
    assert len(fake_b.recorded_requests) == 1
    raise_assistant_monthly_limit(lib_b, amount_usd='10.00')
    fake_b.enqueue_response(
        structured_data={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'has recieve second typo',
                    'after': 'has receive second typo',
                    'anchor': 'Body, paragraph 2',
                    'context': 'Paragraph 2 has recieve second typo.',
                    'note': 'Fix second typo.',
                }
            ],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=200, output_tokens=50, total_tokens=250, complete=True),
    )
    resumed_b = studio_proofread.run_studio_proofread_pass(
        lib_b,
        proj_b['id'],
        draft_source='upload',
        raw_bytes=draft_md,
        filename='two-chunk.md',
        request_id='budget_attempt_2_new_id',
        keychain=keychain_b,
        adapter=fake_b,
        max_chunk_tokens=220,
    )
    # Chunk 1 was NOT re-sent even with a new request_id!
    assert len(fake_b.recorded_requests) == 2
    assert len(resumed_b['proofread_pass']['edits']) == 2


def test_agent_checkpoint_bounds_derived_review_note_and_bundle_honors_decision_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(tmp_path, monkeypatch)
    fake = _RecordingFakeProvider(provider_id='openai')
    fake.enqueue_response(
        structured_data={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'teh archive',
                    'after': 'the archive',
                    'anchor': 'Body, paragraph 1',
                    'context': 'Inspect teh archive carefully.',
                    'note': 'Fix spelling.',
                }
            ],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=100, output_tokens=40, total_tokens=140, complete=True),
    )
    pr = lib.studio_proofread_draft(
        project['id'],
        draft_source='upload',
        raw_bytes=b'Inspect teh archive carefully.\n',
        filename='notes-bounds.md',
        keychain=keychain,
        adapter=fake,
    )
    pass_id = pr['pass_id']
    secret_note = (
        'Author detailed reflection on why this edit fits the chapter structure and argument flow '
        'across multiple paragraphs before the final canary PRIVATE_REVIEW_NOTE_CANARY_88421.'
    )
    dec = lib.studio_record_proofread_decision(
        project['id'],
        pass_id=pass_id,
        edit_id='edit_001',
        decision='accepted',
        note=secret_note,
        request_id='dec_note_1',
    )
    dec_entry_id = dec['entry']['entry_id']

    # 1. AgentCheckpoint pointer-only (in-app pointer mode + require_local_only) clears derived review_note completely.
    lib.update_project(
        project['id'],
        ai_policy='Local only pointer policy.',
        ai_policy_restrictions={'require_local_only': True},
    )
    wr_raw = lib.project_work_record(project['id'])
    assert wr_raw['proofreading_passes'][0]['edits'][0]['review_note'] == secret_note
    cp_ptr = AgentCheckpoint(
        lib,
        actor=Actor.agent('Codex'),
        project=lib.project(project['id']),
        dispatch_mode=DISPATCH_MODE_IN_APP_POINTER,
    )
    bounded_ptr = cp_ptr.apply_work_record_bounds(wr_raw)
    assert bounded_ptr['proofreading_passes'][0]['edits'][0]['review_note'] == ''
    assert secret_note not in json.dumps(bounded_ptr)

    # 2. AgentCheckpoint max_excerpt_chars caps/clears derived review_note when budget is tight.
    lib.update_project(
        project['id'],
        ai_policy='Tight excerpt cap.',
        ai_policy_restrictions={'max_excerpt_chars': 100},
    )
    cp_cap = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(project['id']))
    bounded_cap = cp_cap.apply_work_record_bounds(lib.project_work_record(project['id']))
    assert 'PRIVATE_REVIEW_NOTE_CANARY_88421' not in bounded_cap['proofreading_passes'][0]['edits'][0]['review_note']

    # Also verify pre-submission check bounds clear review_note on proofreading.passes[].edits[].
    lib.update_project(
        project['id'],
        ai_policy='Local only pointer policy.',
        ai_policy_restrictions={'require_local_only': True},
    )
    cp_psc = AgentCheckpoint(
        lib,
        actor=Actor.agent('Codex'),
        project=lib.project(project['id']),
        dispatch_mode=DISPATCH_MODE_IN_APP_POINTER,
    )
    synthetic_psc = {
        'sections': {
            'proofreading': {
                'passes': [
                    {
                        'pass_id': pass_id,
                        'edits': [{'edit_id': 'edit_001', 'review_note': secret_note}],
                    }
                ]
            }
        }
    }
    bounded_psc = cp_psc.apply_pre_submission_bounds(synthetic_psc)
    assert bounded_psc['sections']['proofreading']['passes'][0]['edits'][0]['review_note'] == ''

    # 3. Redacting the editorial_decision entry hides review_decision in BOTH Markdown and HTML bundles!
    lib.redact_work_record_entry(
        project['id'],
        entry_id=dec_entry_id,
        field='details.decision',
        start=0,
        end=len('accepted'),
        reason='Hide private review decision in instructor export',
        export_scope='instructor-share',
    )
    bundle = lib.export_submission_bundle(project['id'], fmt='dir', export_scope='instructor-share')
    assert '(review: accepted)' not in bundle['markdown']
    assert '(review: accepted)' not in bundle['html']
    assert f'(review: {REDACTED_BUNDLE_NOTICE})' in bundle['markdown']
    assert f'(review: {REDACTED_BUNDLE_NOTICE})' in bundle['html']


def test_reconcile_and_confirm_idempotent_replay_and_stale_sha256_409_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, _, _ = _build_proofread_library(tmp_path, monkeypatch)
    fake = _RecordingFakeProvider(provider_id='openai')
    lib._assistant_adapters = {'openai': fake}  # type: ignore[attr-defined]
    fake.enqueue_response(
        structured_data={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'teh archive',
                    'after': 'the archive',
                    'anchor': 'Body, paragraph 1',
                    'context': 'Draft mentions teh archive.',
                    'note': 'Fix spelling.',
                }
            ],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=100, output_tokens=40, total_tokens=140, complete=True),
    )
    client, headers = _http_client(lib)
    pr = client.post(
        f'/api/projects/{project["id"]}/studio/proofread',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'draft-v1.md',
                'draft_format': 'md',
                'draft_base64': _b64(b'Draft mentions teh archive.\n'),
            }
        },
    )
    assert pr.status_code == 200
    pass_id = pr.json()['pass_id']

    draft_a = b'Draft mentions the archive.\n'
    draft_b = b'Draft mentions the archive with extra line.\n'

    # 1. Reconcile draft A with request_id; replaying same request_id appends ZERO duplicates.
    r1 = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/reconcile',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'draft_source': 'upload',
                'draft_filename': 'draft-a.md',
                'draft_format': 'md',
                'draft_base64': _b64(draft_a),
                'request_id': 'rec_idemp_1',
            }
        },
    )
    assert r1.status_code == 200
    assert r1.json()['replayed'] is False
    sha_a = r1.json()['reconciliation']['current_sha256']
    rec_entry_id = r1.json()['entry']['entry_id']

    r1_replay = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/reconcile',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'draft_source': 'upload',
                'draft_filename': 'draft-a.md',
                'draft_format': 'md',
                'draft_base64': _b64(draft_a),
                'request_id': 'rec_idemp_1',
            }
        },
    )
    assert r1_replay.status_code == 200
    assert r1_replay.json()['replayed'] is True
    assert r1_replay.json()['entry']['entry_id'] == rec_entry_id
    # Reusing rec_idemp_1 with different draft fails with 400.
    r1_conflict = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/reconcile',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'draft_source': 'upload',
                'draft_filename': 'draft-b.md',
                'draft_format': 'md',
                'draft_base64': _b64(draft_b),
                'request_id': 'rec_idemp_1',
            }
        },
    )
    assert r1_conflict.status_code == 400

    # 2. Another tab reconciles draft B; confirming with stale sha_a OR missing SHA returns 409!
    r2 = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/reconcile',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'draft_source': 'upload',
                'draft_filename': 'draft-b.md',
                'draft_format': 'md',
                'draft_base64': _b64(draft_b),
                'request_id': 'rec_idemp_2',
            }
        },
    )
    assert r2.status_code == 200
    sha_b = r2.json()['reconciliation']['current_sha256']
    assert sha_b != sha_a

    stale_conf = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/confirm',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'decisions_json': json.dumps({'edit_001': 'adopted'}),
                'checked_draft_sha256': sha_a,
                'request_id': 'conf_stale_1',
            }
        },
    )
    assert stale_conf.status_code == 409

    missing_sha_conf = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/confirm',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'decisions_json': json.dumps({'edit_001': 'adopted'}),
                'request_id': 'conf_missing_sha',
            }
        },
    )
    assert missing_sha_conf.status_code == 409

    # 3. Confirming with matching sha_b succeeds; replaying same request_id returns replayed=True!
    ok_conf = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/confirm',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'decisions_json': json.dumps({'edit_001': 'adopted'}),
                'checked_draft_sha256': sha_b,
                'request_id': 'conf_idemp_1',
            }
        },
    )
    assert ok_conf.status_code == 200
    assert ok_conf.json()['replayed'] is False
    conf_entry_id = ok_conf.json()['entry']['entry_id']

    replay_conf = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/confirm',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'decisions_json': json.dumps({'edit_001': 'adopted'}),
                'checked_draft_sha256': sha_b,
                'request_id': 'conf_idemp_1',
            }
        },
    )
    assert replay_conf.status_code == 200
    assert replay_conf.json()['replayed'] is True
    assert replay_conf.json()['entry']['entry_id'] == conf_entry_id

    # Reusing conf_idemp_1 with different decision fails with 400.
    bad_replay = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/confirm',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'decisions_json': json.dumps({'edit_001': 'rejected'}),
                'checked_draft_sha256': sha_b,
                'request_id': 'conf_idemp_1',
            }
        },
    )
    assert bad_replay.status_code == 400

    # Verify work record contains exactly 2 reconciliations and 1 confirmation (zero duplicates).
    wr_entries = lib.project_work_record(project['id'])['entries']
    rec_entries = [e for e in wr_entries if e['details'].get('decision_kind') == 'proofread_reconciliation']
    conf_entries = [e for e in wr_entries if e['details'].get('decision_kind') == 'proofread_confirmation']
    assert len(rec_entries) == 2
    assert len(conf_entries) == 1


def test_quotation_boundary_insertions_single_quotes_and_verbatim_matching() -> None:
    doc_text = (
        'She wrote "grace alone" in her essay.\n\n'
        'She wrote \u2018teh original wording\u2019 and \'anoter single quote\' here.\n\n'
        "Augustine\u2019s essay and teachers' notes have teh prose typo.\n\n"
        "> The traveler\u2019s lantern\n> shines brightly.\n"
    )
    bq_start = doc_text.index('> The')
    segments = [
        {'area': 'blockquote', 'start': bq_start, 'end': len(doc_text)},
    ]

    edits, _comments, dropped_quotes, warnings = studio_proofread._restore_and_filter_proposals(
        raw_edits=[
            # 1. Zero-width insertion at opening boundary of inline double quote -> DROPPED
            {
                'category': 'grammar',
                'before': '"grace alone"',
                'after': '"only grace alone"',
                'anchor': 'Body, paragraph 1',
                'context': '',
                'note': 'Insert inside opening quote.',
            },
            # 2. Zero-width insertion at closing boundary of inline double quote -> DROPPED
            {
                'category': 'punctuation',
                'before': '"grace alone"',
                'after': '"grace alone!"',
                'anchor': 'Body, paragraph 1',
                'context': '',
                'note': 'Insert inside closing quote.',
            },
            # 3. Insertion strictly OUTSIDE closing quote -> ALLOWED
            {
                'category': 'punctuation',
                'before': '"grace alone" in',
                'after': '"grace alone", in',
                'anchor': 'Body, paragraph 1',
                'context': '',
                'note': 'Comma outside quote.',
            },
            # 4. Edit inside curly single-quoted direct quotation -> DROPPED
            {
                'category': 'spelling',
                'before': '\u2018teh original wording\u2019',
                'after': '\u2018the original wording\u2019',
                'anchor': 'Body, paragraph 2',
                'context': '',
                'note': 'Should drop.',
            },
            # 5. Edit inside straight single-quoted direct quotation -> DROPPED
            {
                'category': 'spelling',
                'before': "'anoter single quote'",
                'after': "'another single quote'",
                'anchor': 'Body, paragraph 2',
                'context': '',
                'note': 'Should drop.',
            },
            # 6. Prose near apostrophes/possessives -> ALLOWED (not misclassified as single quote!)
            {
                'category': 'spelling',
                'before': "Augustine\u2019s essay and teachers' notes have teh prose typo.",
                'after': "Augustine\u2019s essay and teachers' notes have the prose typo.",
                'anchor': 'Body, paragraph 3',
                'context': '',
                'note': 'Fix prose typo near apostrophes.',
            },
            # 7. Normalized apostrophe + collapsed newline inside blockquote -> DROPPED as quotation edit
            {
                'category': 'spelling',
                'before': "The traveler's lantern shines brightly.",
                'after': "The traveler's lamp shines brightly.",
                'anchor': 'Body, blockquote',
                'context': '',
                'note': 'Should drop normalized blockquote edit.',
            },
            # 8. Hallucinated/paraphrased before not in draft -> DROPPED as non-verbatim
            {
                'category': 'spelling',
                'before': 'Completely invented sentence not in the draft',
                'after': 'Completely invented sentence corrected',
                'anchor': 'Body, paragraph 1',
                'context': '',
                'note': 'Should drop ungrounded edit.',
            },
        ],
        raw_substantive_notes=[],
        raw_citation_style_notes=[],
        restore_map=None,
        original_extracted=doc_text,
        segments=segments,
        style_profile=None,
    )
    assert dropped_quotes == 5
    assert [e['before'] for e in edits] == [
        '"grace alone" in',
        "Augustine\u2019s essay and teachers' notes have teh prose typo.",
    ]
    assert any('did not appear verbatim' in w for w in warnings)


def test_malformed_provider_json_rejected_instead_of_committing_clean_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(tmp_path, monkeypatch)

    # 1. Missing required top-level keys (e.g. {}) -> ProviderResponseError, zero entries committed
    fake_empty = _RecordingFakeProvider(provider_id='openai')
    fake_empty.enqueue_response(
        structured_data={},
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=50, output_tokens=10, total_tokens=60, complete=True),
    )
    with pytest.raises(ProviderResponseError, match='omitted required proofreading sections'):
        lib.studio_proofread_draft(
            project['id'],
            draft_source='upload',
            raw_bytes=b'Short prose draft.\n',
            filename='bad-json-1.md',
            keychain=keychain,
            adapter=fake_empty,
        )

    # 2. Missing 'after' field on an edit -> ProviderResponseError (never coerced to "" deletion!)
    fake_missing_after = _RecordingFakeProvider(provider_id='openai')
    fake_missing_after.enqueue_response(
        structured_data={
            'edits': [{'category': 'spelling', 'before': 'Short prose', 'anchor': 'Body', 'context': '', 'note': ''}],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=50, output_tokens=10, total_tokens=60, complete=True),
    )
    with pytest.raises(ProviderResponseError, match='malformed mechanics edit'):
        lib.studio_proofread_draft(
            project['id'],
            draft_source='upload',
            raw_bytes=b'Short prose draft.\n',
            filename='bad-json-2.md',
            keychain=keychain,
            adapter=fake_missing_after,
        )

    # Verify zero clean_pass or draft_snapshot entries were committed!
    assert lib.project_work_record(project['id'])['proofreading_passes'] == []


def test_outgoing_check_coverage_warnings_surfaced_and_careful_multiple_exposed_in_studio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(tmp_path, monkeypatch)

    # Verify real studio_page_data returns the formatted string multiplier for OpenAI ('4').
    studio_data = lib.studio_page_data(project['id'])
    assert studio_data['assistant_status']['careful_relative_cost_multiple'] == '4'

    # Modify the Local only source file on disk without re-syncing so outgoing_check emits a coverage warning.
    winter_file = Path(lib.root) / 'Winter River' / 'WinterRiver.docx'
    docx(
        winter_file,
        [
            ('Heading1', 'Publication'),
            'The Winter River',
            'Jane Doe',
            'North Press, 2024',
            ('Heading1', 'Chapter 1'),
            LOCAL_ONLY_QUOTE + ' Updated line after sync.',
        ],
    )
    fake = _RecordingFakeProvider(provider_id='openai')
    fake.enqueue_response(
        structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=80, output_tokens=20, total_tokens=100, complete=True),
    )
    res = lib.studio_proofread_draft(
        project['id'],
        draft_source='upload',
        raw_bytes=b'Clean essay prose.\n',
        filename='coverage-warn.md',
        keychain=keychain,
        adapter=fake,
    )
    assert any('changed on disk since the last sync' in w for w in res['warnings'])


def _make_docx_with_mid_callout(before_callout: str, after_callout: str, footnote_text: str) -> bytes:
    from io import BytesIO
    from zipfile import ZipFile

    def _esc(s: str) -> str:
        return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body><w:p>'
        f'<w:r><w:t xml:space="preserve">{_esc(before_callout)}</w:t></w:r>'
        '<w:r><w:footnoteReference w:id="1"/></w:r>'
        f'<w:r><w:t xml:space="preserve">{_esc(after_callout)}</w:t></w:r>'
        '</w:p></w:body></w:document>'
    )
    fn_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:footnote w:id="1"><w:p><w:r><w:t xml:space="preserve">{_esc(footnote_text)}</w:t></w:r></w:p></w:footnote>'
        '</w:footnotes>'
    )
    buf = BytesIO()
    with ZipFile(buf, 'w') as zf:
        zf.writestr(
            '[Content_Types].xml',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '</Types>',
        )
        zf.writestr('word/document.xml', doc_xml)
        zf.writestr('word/footnotes.xml', fn_xml)
    return buf.getvalue()


def test_docx_callout_positions_preserved_in_chunks_and_reconcile_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(tmp_path, monkeypatch)
    # Build a .docx with a footnote callout right beside a withheld quotation and a prose typo.
    docx_bytes = _make_docx_with_mid_callout(
        'In teh essay, Doe observes "' + LOCAL_ONLY_QUOTE + '"',
        ' before concluding.',
        'Jane Doe, The Winter River (North Press, 2024), 12.',
    )
    fake = _RecordingFakeProvider(provider_id='openai')
    fake.enqueue_response(
        structured_data={
            'edits': [
                # Valid prose edit spanning near/without synthetic marker -> survives & reconciles!
                {
                    'category': 'spelling',
                    'before': 'In teh essay',
                    'after': 'In the essay',
                    'anchor': 'Body, paragraph 1',
                    'context': 'In teh essay, Doe observes "[Quotation 1, kept on this computer]"[^1] before concluding.',
                    'note': 'Fix transposed letters.',
                },
                # Spurious edit trying only to move synthetic [^1] callout -> cleanly dropped!
                {
                    'category': 'punctuation',
                    'before': 'before concluding.[^1]',
                    'after': 'before[^1] concluding.',
                    'anchor': 'Body, paragraph 1',
                    'context': '',
                    'note': 'Should not leak as mechanics edit.',
                },
            ],
            'substantive_notes': [],
            'citation_style_notes': [
                {
                    'rule_id': 'cmos18_note_callouts_and_quotations',
                    'anchor': 'Body, paragraph 1',
                    'comment': 'Check footnote 1 callout placement after closing punctuation.',
                }
            ],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=200, output_tokens=60, total_tokens=260, complete=True),
    )
    res = lib.studio_proofread_draft(
        project['id'],
        draft_source='upload',
        raw_bytes=docx_bytes,
        filename='callout-pos.docx',
        keychain=keychain,
        adapter=fake,
    )
    sent_user = fake.recorded_requests[0].messages[0].content
    # Exact inline callout marker appears immediately after the withheld quotation!
    assert '"[Quotation 1, kept on this computer]"[^1] before concluding.' in sent_user
    assert '[Footnote 1] Jane Doe, The Winter River' in sent_user
    # Synthetic marker never leaks into mechanics edits or breaks reconciliation!
    assert [e['before'] for e in res['proofread_pass']['edits']] == ['In teh essay']
    assert '[^1]' not in res['proofread_pass']['edits'][0]['context']

    # Reconcile updated .docx where 'teh' -> 'the' was adopted
    updated_docx = _make_docx_with_mid_callout(
        'In the essay, Doe observes "' + LOCAL_ONLY_QUOTE + '"',
        ' before concluding.',
        'Jane Doe, The Winter River (North Press, 2024), 12.',
    )
    rec = lib.studio_reconcile_proofread(
        project['id'],
        pass_id=res['pass_id'],
        draft_source='upload',
        raw_bytes=updated_docx,
        filename='callout-pos-final.docx',
    )
    assert rec['reconciliation']['adopted_count'] == 1
    assert rec['reconciliation']['ambiguous_count'] == 0


def test_oversized_sentence_falls_back_to_whitespace_and_duplicate_note_labels_do_not_crash() -> None:
    # 1. Paragraph with one oversized sentence followed by a short sentence splits cleanly at whitespace.
    oversized_para = ' '.join(f'longword{i}' for i in range(250)) + '. Short closing sentence.'
    pieces = studio_proofread._split_oversized_body_text(oversized_para, max_tokens=200)
    assert len(pieces) >= 2
    assert all(studio_proofread.estimate_text_tokens(p) <= 200 for p in pieces)
    assert ' '.join(pieces) == oversized_para

    # 2. Multi-chunk draft with repeated footnote label '1' preserves both notes without RuntimeError.
    p1 = 'First body paragraph. ' + ' '.join(f'alpha{i}' for i in range(110)) + '.'
    p2 = 'Second body paragraph. ' + ' '.join(f'beta{i}' for i in range(110)) + '.'
    fn1a = 'First footnote with label one.'
    fn1b = 'Second footnote also labeled one.'
    prepared = f'{p1}\n\n{p2}\n\n{fn1a}\n\n{fn1b}'
    segments = [
        {'area': 'body', 'index': 1, 'start': 0, 'end': len(p1), 'draft_location': 'Body, paragraph 1'},
        {
            'area': 'body',
            'index': 2,
            'start': prepared.index(p2),
            'end': prepared.index(p2) + len(p2),
            'draft_location': 'Body, paragraph 2',
        },
        {
            'area': 'footnote',
            'index': 1,
            'note_id': '1',
            'start': prepared.index(fn1a),
            'end': prepared.index(fn1a) + len(fn1a),
            'draft_location': 'Footnote 1',
        },
        {
            'area': 'footnote',
            'index': 2,
            'note_id': '1',
            'start': prepared.index(fn1b),
            'end': prepared.index(fn1b) + len(fn1b),
            'draft_location': 'Footnote 1 (duplicate)',
        },
    ]
    chunks = studio_proofread.plan_proofread_chunks(
        prepared_text=prepared,
        segments=segments,
        restore_map=None,
        draft_format='md',
        max_chunk_tokens=220,
    )
    assert len(chunks) >= 2
    all_keys = [nk for c in chunks for nk in c.note_keys]
    assert ('footnote', '1') in all_keys
    assert ('footnote', '1_2') in all_keys
    joined = '\n'.join(c.text for c in chunks)
    assert fn1a in joined
    assert fn1b in joined


def test_concurrent_proofread_retry_blocked_with_409_and_never_double_charges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(tmp_path, monkeypatch)
    draft_bytes = b'Paragraph 1 has teh first spelling error for concurrent retry safety.\n'

    entered = threading.Event()
    release = threading.Event()

    @dataclass
    class _BlockingFakeProvider(_RecordingFakeProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            entered.set()
            assert release.wait(timeout=10.0), 'Timed out waiting to release blocked provider call'
            return super().complete(request, api_key=api_key)

    fake = _BlockingFakeProvider(provider_id='openai')
    fake.enqueue_response(
        structured_data={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'has teh first',
                    'after': 'has the first',
                    'anchor': 'Body, paragraph 1',
                    'context': 'Paragraph 1 has teh first spelling error.',
                    'note': 'Fix transposed letters.',
                }
            ],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=160, output_tokens=50, total_tokens=210, complete=True),
    )
    lib._assistant_adapters = {'openai': fake}  # type: ignore[attr-defined]
    client, headers = _http_client(lib)

    result_box: dict[str, object] = {}

    def _run_first() -> None:
        try:
            result_box['result'] = studio_proofread.run_studio_proofread_pass(
                lib,
                project['id'],
                draft_source='upload',
                raw_bytes=draft_bytes,
                filename='concurrent.md',
                request_id='req_concurrent_1',
                keychain=keychain,
                adapter=fake,
            )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            result_box['error'] = exc

    worker = threading.Thread(target=_run_first, daemon=True)
    worker.start()
    try:
        assert entered.wait(timeout=10.0), 'First pass did not reach provider call'

        # Overlapping HTTP retry with SAME request_id fails immediately with HTTP 409.
        resp_same = client.post(
            f'/api/projects/{project["id"]}/studio/proofread',
            headers=headers,
            json={
                'fields': {
                    'draft_source': 'upload',
                    'draft_filename': 'concurrent.md',
                    'draft_format': 'md',
                    'draft_base64': _b64(draft_bytes),
                    'request_id': 'req_concurrent_1',
                }
            },
        )
        assert resp_same.status_code == 409
        assert 'already running' in resp_same.json()['error'].lower()

        # Overlapping HTTP retry with DIFFERENT request_id on the SAME draft also fails with 409.
        resp_diff = client.post(
            f'/api/projects/{project["id"]}/studio/proofread',
            headers=headers,
            json={
                'fields': {
                    'draft_source': 'upload',
                    'draft_filename': 'concurrent.md',
                    'draft_format': 'md',
                    'draft_base64': _b64(draft_bytes),
                    'request_id': 'req_concurrent_2',
                }
            },
        )
        assert resp_diff.status_code == 409
        assert 'already running' in resp_diff.json()['error'].lower()
    finally:
        release.set()
        worker.join(timeout=10.0)

    assert not worker.is_alive()
    assert 'error' not in result_box, f'Unexpected worker error: {result_box.get("error")!r}'
    first_res = result_box['result']
    assert isinstance(first_res, dict)
    assert first_res['replayed'] is False

    # Only ONE provider call and ONE reserve/settle pair occurred (zero double-charge).
    assert len(fake.recorded_requests) == 1
    ledger_events = [
        json.loads(line)
        for line in (Path(lib.state) / 'assistant-costs.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    assert sum(1 for ev in ledger_events if ev.get('kind') == 'reserve') == 1
    assert sum(1 for ev in ledger_events if ev.get('kind') == 'settle') == 1

    # Sequential retry after completion replays cleanly with zero extra provider calls or charges.
    replay = client.post(
        f'/api/projects/{project["id"]}/studio/proofread',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'concurrent.md',
                'draft_format': 'md',
                'draft_base64': _b64(draft_bytes),
                'request_id': 'req_concurrent_1',
            }
        },
    )
    assert replay.status_code == 200
    assert replay.json()['replayed'] is True
    assert replay.json()['pass_id'] == first_res['pass_id']
    assert len(fake.recorded_requests) == 1

    # Verify cross-process flock contention also raises ProofreadInProgressError cleanly.
    cp_dir = Path(lib.state) / studio_proofread.PROOFREAD_CHECKPOINTS_DIRNAME
    cp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    ext_lock_path = cp_dir / 'cp_external_proc_test.lock'
    ext_fd = os.open(ext_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(ext_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(studio_proofread.ProofreadInProgressError):
            with studio_proofread._acquire_proofread_execution_lock(
                lib,
                'cp_external_proc_test',
                project_id=project['id'],
                request_id=None,
            ):
                pass  # pragma: no cover
    finally:
        fcntl.flock(ext_fd, fcntl.LOCK_UN)
        os.close(ext_fd)


def test_mid_pass_permission_change_blocks_later_chunk_before_restricted_text_leaves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, keychain, _ = _build_proofread_library(tmp_path, monkeypatch)
    harbor_work = next(w for w in lib.books() if 'Harbor Notes' in w['title'])

    # Chunk 1 contains ordinary prose; Chunk 2 quotes Harbor Notes (initially external-allowed).
    draft_md = (
        'Paragraph 1 examines teh maritime archive. '
        + ' '.join(f'alpha{i}' for i in range(75))
        + '.\n\n'
        + f'Paragraph 2 quotes Reed directly: "{EXTERNAL_ALLOWED_QUOTE}" '
        + ' '.join(f'beta{i}' for i in range(75))
        + '.\n'
    ).encode('utf-8')

    flipped = {'done': False}

    @dataclass
    class _PermissionFlippingProvider(_RecordingFakeProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            resp = super().complete(request, api_key=api_key)
            if not flipped['done']:
                flipped['done'] = True
                lib.set_ai_permission(
                    harbor_work['id'],
                    'local-only',
                    reason='Author switched Harbor Notes to Local only mid-pass',
                )
            return resp

    fake = _PermissionFlippingProvider(provider_id='openai')
    for _ in range(4):
        fake.enqueue_response(
            structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
            model='gpt-6.2-astra',
            usage=TokenUsage(input_tokens=180, output_tokens=40, total_tokens=220, complete=True),
        )
    lib._assistant_adapters = {'openai': fake}  # type: ignore[attr-defined]

    # Direct call fails closed with OutgoingCheckPermissionError before chunk 2 is sent.
    with pytest.raises(outgoing_check.OutgoingCheckPermissionError):
        studio_proofread.run_studio_proofread_pass(
            lib,
            project['id'],
            draft_source='upload',
            raw_bytes=draft_md,
            filename='mid-perm.md',
            keychain=keychain,
            adapter=fake,
            max_chunk_tokens=220,
        )

    assert len(fake.recorded_requests) == 1
    sent_chunk1 = '\n'.join(m.content for m in fake.recorded_requests[0].messages)
    assert EXTERNAL_ALLOWED_QUOTE not in sent_chunk1

    # Budget ledger charged chunk 1 only (zero chunk 2 reservation or spend).
    ledger_after_abort = [
        json.loads(line)
        for line in (Path(lib.state) / 'assistant-costs.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    assert sum(1 for ev in ledger_after_abort if ev.get('kind') == 'reserve') == 1
    assert sum(1 for ev in ledger_after_abort if ev.get('kind') == 'settle') == 1

    # Retrying after the permission change succeeds with Harbor Notes withheld cleanly!
    retry_fake = _RecordingFakeProvider(provider_id='openai')
    for _ in range(3):
        retry_fake.enqueue_response(
            structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
            model='gpt-6.2-astra',
            usage=TokenUsage(input_tokens=180, output_tokens=40, total_tokens=220, complete=True),
        )
    res_retry = studio_proofread.run_studio_proofread_pass(
        lib,
        project['id'],
        draft_source='upload',
        raw_bytes=draft_md,
        filename='mid-perm.md',
        keychain=keychain,
        adapter=retry_fake,
        max_chunk_tokens=220,
    )
    assert res_retry['ok'] is True
    assert res_retry['withheld_quotation_count'] == 1
    assert len(retry_fake.recorded_requests) >= 2
    all_sent_retry = '\n'.join(
        m.content for req in retry_fake.recorded_requests for m in req.messages
    )
    assert EXTERNAL_ALLOWED_QUOTE not in all_sent_retry
    assert '[Quotation 1, kept on this computer]' in all_sent_retry

    # Also verify HTTP route maps mid-pass OutgoingCheckPermissionError to HTTP 409.
    lib2, proj2, _kc2, _ = _build_proofread_library(tmp_path / 'http_perm', monkeypatch)
    harbor2 = next(w for w in lib2.books() if 'Harbor Notes' in w['title'])
    flipped2 = {'done': False}

    @dataclass
    class _HttpFlipProvider(_RecordingFakeProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            resp = super().complete(request, api_key=api_key)
            if not flipped2['done']:
                flipped2['done'] = True
                lib2.set_ai_permission(
                    harbor2['id'],
                    'local-only',
                    reason='Mid-pass HTTP restriction change',
                )
            return resp

    fake_http = _HttpFlipProvider(provider_id='openai')
    for _ in range(4):
        fake_http.enqueue_response(
            structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
            model='gpt-6.2-astra',
            usage=TokenUsage(input_tokens=180, output_tokens=40, total_tokens=220, complete=True),
        )
    lib2._assistant_adapters = {'openai': fake_http}  # type: ignore[attr-defined]
    monkeypatch.setattr(studio_proofread, '_resolve_chunk_token_limit', lambda *a, **kw: (220, 4096))
    client2, headers2 = _http_client(lib2)
    resp_409 = client2.post(
        f'/api/projects/{proj2["id"]}/studio/proofread',
        headers=headers2,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'mid-perm-http.md',
                'draft_format': 'md',
                'draft_base64': _b64(draft_md),
            }
        },
    )
    assert resp_409.status_code == 409
    assert 'permissions changed' in resp_409.json()['error'].lower()
    assert len(fake_http.recorded_requests) == 1


def test_saved_proofread_pass_warnings_persist_across_reload_and_request_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, project, _keychain, _ = _build_proofread_library(tmp_path, monkeypatch)

    # Modify the Local-only source on disk after sync so outgoing-check emits a coverage warning.
    winter_path = Path(lib.root) / 'Winter River' / 'WinterRiver.docx'
    docx(
        winter_path,
        [
            ('Heading1', 'Publication'),
            'The Winter River',
            'Jane Doe',
            'North Press, 2024',
            ('Heading1', 'Chapter 1'),
            LOCAL_ONLY_QUOTE + ' Additional revised paragraph on disk after last sync.',
        ],
    )

    draft_bytes = (
        f'In teh note, Doe writes "{LOCAL_ONLY_QUOTE}" clearly.\n'
    ).encode('utf-8')

    fake = _RecordingFakeProvider(provider_id='openai')
    fake.enqueue_response(
        structured_data={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'In teh note',
                    'after': 'In the note',
                    'anchor': 'Body, paragraph 1',
                    'context': 'In teh note, Doe writes "[Quotation 1, kept on this computer]" clearly.',
                    'note': 'Fix transposed letters.',
                },
                {
                    'category': 'punctuation',
                    'before': '"[Quotation 1, kept on this computer]"',
                    'after': '"[Quotation 1, kept on this computer]!"',
                    'anchor': 'Body, paragraph 1',
                    'context': 'Attempted edit inside withheld quotation.',
                    'note': 'Must be filtered and warned.',
                },
            ],
            'substantive_notes': [],
            'citation_style_notes': [],
        },
        model='gpt-6.2-astra',
        usage=TokenUsage(input_tokens=150, output_tokens=60, total_tokens=210, complete=True),
    )
    lib._assistant_adapters = {'openai': fake}  # type: ignore[attr-defined]
    client, headers = _http_client(lib)

    resp = client.post(
        f'/api/projects/{project["id"]}/studio/proofread',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'warn-persist.md',
                'draft_format': 'md',
                'draft_base64': _b64(draft_bytes),
                'request_id': 'req_warn_persist_1',
            }
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    expected_warnings = body['warnings']
    assert len(expected_warnings) >= 2
    assert any('changed on disk since the last sync' in w for w in expected_warnings)
    assert any('attempted to edit inside a quotation' in w.lower() for w in expected_warnings)
    assert all(LOCAL_ONLY_QUOTE not in w for w in expected_warnings)
    assert body['dropped_quotation_edits_count'] == 1
    assert body['proofread_pass']['warnings'] == expected_warnings
    assert body['proofread_pass']['dropped_quotation_edits_count'] == 1

    # Reloading Studio page preserves all saved pass warnings and dropped count.
    reloaded = client.get(f'/api/ui/projects/{project["id"]}/studio')
    assert reloaded.status_code == 200
    saved_passes = reloaded.json()['data']['proofreading_passes']
    assert len(saved_passes) == 1
    assert saved_passes[0]['warnings'] == expected_warnings
    assert saved_passes[0]['dropped_quotation_edits_count'] == 1

    # Replaying the same request_id returns persisted warnings and dropped count (zero extra calls).
    replay = client.post(
        f'/api/projects/{project["id"]}/studio/proofread',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'warn-persist.md',
                'draft_format': 'md',
                'draft_base64': _b64(draft_bytes),
                'request_id': 'req_warn_persist_1',
            }
        },
    )
    assert replay.status_code == 200
    replay_body = replay.json()
    assert replay_body['replayed'] is True
    assert replay_body['warnings'] == expected_warnings
    assert replay_body['dropped_quotation_edits_count'] == 1
    assert replay_body['proofread_pass']['warnings'] == expected_warnings
    assert len(fake.recorded_requests) == 1


def test_multi_chunk_pass_reuses_prepared_draft_when_unchanged_and_rechecks_on_live_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A. 4-chunk draft with unchanged permissions & index prepares ONCE and reuses across all chunks.
    lib_a, proj_a, kc_a, _ = _build_proofread_library(tmp_path / 'reuse', monkeypatch)
    draft_a = (
        f'Paragraph 1 quotes Doe: "{LOCAL_ONLY_QUOTE}" '
        + ' '.join(f'alpha{i}' for i in range(65))
        + '.\n\n'
        + 'Paragraph 2 prose. '
        + ' '.join(f'beta{i}' for i in range(75))
        + '.\n\n'
        + 'Paragraph 3 prose. '
        + ' '.join(f'gamma{i}' for i in range(75))
        + '.\n\n'
        + 'Paragraph 4 prose. '
        + ' '.join(f'delta{i}' for i in range(75))
        + '.\n'
    ).encode('utf-8')

    real_prepare = outgoing_check.prepare_outgoing_text
    real_state_token = studio_proofread._outgoing_permission_and_index_state_token
    prepare_calls = 0
    state_token_calls = 0

    def _counting_prepare(*args: object, **kwargs: object) -> dict:
        nonlocal prepare_calls
        prepare_calls += 1
        return real_prepare(*args, **kwargs)

    def _counting_state_token(*args: object, **kwargs: object) -> tuple:
        nonlocal state_token_calls
        state_token_calls += 1
        return real_state_token(*args, **kwargs)

    monkeypatch.setattr(outgoing_check, 'prepare_outgoing_text', _counting_prepare)
    monkeypatch.setattr(studio_proofread, '_outgoing_permission_and_index_state_token', _counting_state_token)

    fake_a = _RecordingFakeProvider(provider_id='openai')
    for _ in range(6):
        fake_a.enqueue_response(
            structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
            model='gpt-6.2-astra',
            usage=TokenUsage(input_tokens=150, output_tokens=30, total_tokens=180, complete=True),
        )
    res_a = studio_proofread.run_studio_proofread_pass(
        lib_a,
        proj_a['id'],
        draft_source='upload',
        raw_bytes=draft_a,
        filename='four-chunk.md',
        keychain=kc_a,
        adapter=fake_a,
        max_chunk_tokens=220,
    )
    assert res_a['chunk_count'] >= 4
    assert len(fake_a.recorded_requests) == res_a['chunk_count']
    assert res_a['withheld_quotation_count'] == 1
    assert prepare_calls == 1
    assert state_token_calls >= res_a['chunk_count'] + 2
    sent_a = '\n'.join(m.content for req in fake_a.recorded_requests for m in req.messages)
    assert LOCAL_ONLY_QUOTE not in sent_a
    assert '[Quotation 1, kept on this computer]' in sent_a

    # B. Syncing an unrelated External-allowed source mid-pass re-prepares once, then reuses again.
    lib_b, proj_b, kc_b, _ = _build_proofread_library(tmp_path / 'sync_unrelated', monkeypatch)
    prepare_calls = 0
    synced_unrelated = {'done': False}

    @dataclass
    class _SyncUnrelatedAfterFirst(_RecordingFakeProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            resp = super().complete(request, api_key=api_key)
            if not synced_unrelated['done']:
                synced_unrelated['done'] = True
                harbor_path = Path(lib_b.root) / 'Harbor Notes' / 'HarborNotes.docx'
                docx(
                    harbor_path,
                    [
                        ('Heading1', 'Publication'),
                        'Harbor Notes',
                        'Samuel Reed',
                        'East Press, 2023',
                        ('Heading1', 'Chapter 1'),
                        EXTERNAL_ALLOWED_QUOTE + ' Additional harbor entry synced mid-pass.',
                    ],
                )
                lib_b.sync()
            return resp

    fake_b = _SyncUnrelatedAfterFirst(provider_id='openai')
    for _ in range(6):
        fake_b.enqueue_response(
            structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
            model='gpt-6.2-astra',
            usage=TokenUsage(input_tokens=150, output_tokens=30, total_tokens=180, complete=True),
        )
    res_b = studio_proofread.run_studio_proofread_pass(
        lib_b,
        proj_b['id'],
        draft_source='upload',
        raw_bytes=draft_a,
        filename='four-chunk-sync.md',
        keychain=kc_b,
        adapter=fake_b,
        max_chunk_tokens=220,
    )
    assert res_b['chunk_count'] >= 4
    assert len(fake_b.recorded_requests) == res_b['chunk_count']
    assert prepare_calls == 2  # Initial prepare + 1 re-check after index update, then reused!

    # C. Modifying a Local-only source on disk mid-pass (stale coverage) triggers re-check & fails closed.
    lib_c, proj_c, kc_c, _ = _build_proofread_library(tmp_path / 'stale_local', monkeypatch)
    prepare_calls = 0
    touched_local = {'done': False}

    @dataclass
    class _TouchLocalOnlyAfterFirst(_RecordingFakeProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            resp = super().complete(request, api_key=api_key)
            if not touched_local['done']:
                touched_local['done'] = True
                winter_path = Path(lib_c.root) / 'Winter River' / 'WinterRiver.docx'
                docx(
                    winter_path,
                    [
                        ('Heading1', 'Publication'),
                        'The Winter River',
                        'Jane Doe',
                        'North Press, 2024',
                        ('Heading1', 'Chapter 1'),
                        LOCAL_ONLY_QUOTE + ' Unsynced local-only edit mid-pass.',
                    ],
                )
            return resp

    fake_c = _TouchLocalOnlyAfterFirst(provider_id='openai')
    for _ in range(6):
        fake_c.enqueue_response(
            structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
            model='gpt-6.2-astra',
            usage=TokenUsage(input_tokens=150, output_tokens=30, total_tokens=180, complete=True),
        )
    with pytest.raises(outgoing_check.OutgoingCheckPermissionError):
        studio_proofread.run_studio_proofread_pass(
            lib_c,
            proj_c['id'],
            draft_source='upload',
            raw_bytes=draft_a,
            filename='four-chunk-stale.md',
            keychain=kc_c,
            adapter=fake_c,
            max_chunk_tokens=220,
        )
    assert len(fake_c.recorded_requests) == 1
    assert prepare_calls == 2

    # D. Corrupting ai-permissions.json mid-pass fails closed immediately before chunk 2 dispatches.
    lib_d, proj_d, kc_d, _ = _build_proofread_library(tmp_path / 'corrupt_perm', monkeypatch)
    prepare_calls = 0
    corrupted = {'done': False}

    @dataclass
    class _CorruptPermissionsAfterFirst(_RecordingFakeProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            resp = super().complete(request, api_key=api_key)
            if not corrupted['done']:
                corrupted['done'] = True
                (Path(lib_d.state) / 'ai-permissions.json').write_text('{corrupt', encoding='utf-8')
            return resp

    fake_d = _CorruptPermissionsAfterFirst(provider_id='openai')
    for _ in range(6):
        fake_d.enqueue_response(
            structured_data={'edits': [], 'substantive_notes': [], 'citation_style_notes': []},
            model='gpt-6.2-astra',
            usage=TokenUsage(input_tokens=150, output_tokens=30, total_tokens=180, complete=True),
        )
    with pytest.raises(outgoing_check.OutgoingCheckPermissionError):
        studio_proofread.run_studio_proofread_pass(
            lib_d,
            proj_d['id'],
            draft_source='upload',
            raw_bytes=draft_a,
            filename='four-chunk-corrupt.md',
            keychain=kc_d,
            adapter=fake_d,
            max_chunk_tokens=220,
        )
    assert len(fake_d.recorded_requests) == 1
    assert prepare_calls == 1  # Failed closed directly on live permission read before chunk 2!
