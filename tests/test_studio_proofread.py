"""Synthetic unit and HTTP integration tests for the in-app proofreading pass (Studio).

All tests use synthetic fixtures, ``MemoryKeychainBackend``, and ``FakeAssistantProvider``
with zero live network calls, zero live macOS Keychain calls, and zero access to real books.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from decimal import Decimal
import json
import os
from pathlib import Path
import stat

from fastapi.testclient import TestClient
import pytest

from book_library import citation_styles, studio_proofread
from book_library.agent_checkpoint import PolicyRefusalError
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
    ProviderTimeoutError,
    TokenUsage,
    accept_assistant_budget,
    configure_assistant_model,
    save_provider_key,
    set_assistant_enabled,
)
from book_library.service import Library
from book_library.web import create_app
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

    # 5. Author explicitly confirms both edits via Studio confirm endpoint
    conf_resp = client.post(
        f'/api/projects/{project["id"]}/studio/proofread/confirm',
        headers=headers,
        json={
            'fields': {
                'pass_id': pass_id,
                'decisions_json': json.dumps({'edit_001': 'adopted', 'edit_002': 'adopted'}),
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
