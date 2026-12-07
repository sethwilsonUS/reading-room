"""Comprehensive tests for in-app library research tools in Private and Project chats.

Verifies:
- Pointer-only execution through AgentCheckpoint (dispatch_mode="in_app_pointer") across all
  four read-only library tools (search_library, read_passage, get_book_contents,
  lookup_scripture_passage) with zero Local only wording ever leaving the computer.
- Pause-and-resume safety if a source flips from External AI allowed to Local only mid-turn.
- Code-enforced Project and Course AI policy rules (forbid_search, forbid_semantic_search,
  forbid_reading, forbid_contents, forbid_all_ai) recorded as agent_policy_refusal entries.
- Exact-by-default search and ADR 0007 semantic authorization & semantic budget billing.
- Glossary distinctions: Direct match vs Possible connection; explicit vs inferred Scripture
  references.
- ToolStepCap pause/resume (continue, finish_now, stop, hard limit) and per-step status events.
- Attributed project work-record entries, Markdown/HTML export rendering, visible redaction
  projection, and Private/unrecorded isolation.
- Cross-provider SSE tool-call streaming across OpenAI, Claude, and Gemini adapters.
- HTTP/CSRF routes for continuing paused Private and Project chats.
"""
from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from book_library import ai_permissions, public_config, semantic_library as sem
from book_library.assistant import (
    BASE_INSTRUCTIONS_VERSION,
    LIBRARY_RESEARCH_TOOL_DEFINITIONS,
    PROJECT_BASE_INSTRUCTIONS_VERSION,
    ChatMessage,
    CompletionRequest,
    CompletionResponse,
    FakeAssistantProvider,
    MemoryKeychainBackend,
    TokenUsage,
    ToolCall,
    accept_assistant_budget,
    configure_tool_step_cap,
    continue_private_chat,
    continue_project_chat,
    create_private_chat,
    create_project_chat,
    get_private_chat,
    get_project_chat,
    save_provider_key,
    send_private_chat_message,
    send_project_chat_message,
    set_assistant_enabled,
    stream_continue_private_chat,
    stream_continue_project_chat,
    stream_private_chat_message,
    stream_project_chat_message,
)
from book_library.assistant.chat import PrivateChatConflictError
from book_library.assistant.claude_adapter import ClaudeAdapter
from book_library.assistant.gemini_adapter import GeminiAdapter
from book_library.assistant.openai_adapter import OpenAIAdapter
from book_library.assistant.research_tools import (
    TOOL_GET_BOOK_CONTENTS,
    TOOL_LOOKUP_SCRIPTURE_PASSAGE,
    TOOL_READ_PASSAGE,
    TOOL_SEARCH_LIBRARY,
)
from book_library.budget import Budget
from book_library.outgoing_check import OutgoingCheckPermissionError
from book_library.service import Library
from book_library.web import create_app
from book_library.work_records import (
    export_project_work_record,
    redact_project_entry,
    verify_project_work_record,
    work_record_store,
)
from test_passage_pointers import _make_rich_epub
from test_semantic import fake_openai

LOCAL_CANARY = 'obsidian belltower lantern watchkeeping oath'
LOCAL_FOOTNOTE_CANARY = 'crimson harbor ballast footnote secret'
EXTERNAL_PHRASE = 'bronze compass archway civic deliberation'


class _ScriptedToolProvider(FakeAssistantProvider):
    """FakeAssistantProvider subclass that records every outgoing CompletionRequest
    and runs a deterministic script of tool calls and/or final replies."""

    def __init__(
        self,
        script: list[Callable[[CompletionRequest], CompletionResponse]],
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._script = list(script)
        self.received_requests: list[CompletionRequest] = []

    def _next_response(self, request: CompletionRequest) -> CompletionResponse:
        self.received_requests.append(request)
        if not self._script:
            return CompletionResponse(
                provider=self.provider_id,
                model=request.model,
                requested_model=request.model,
                text='Fallback scripted completion.',
                finish_reason='stop',
                usage=self.default_usage,
            )
        handler = self._script.pop(0)
        return handler(request)

    def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
        self.calls.append({'kind': 'complete', 'model': request.model})
        return self._next_response(request)

    def stream_complete(
        self,
        request: CompletionRequest,
        *,
        api_key: str,
        on_delta: Any,
        cancel_event: Any,
    ) -> CompletionResponse:
        self.calls.append({'kind': 'stream_complete', 'model': request.model})
        response = self._next_response(request)
        if response.text and not response.tool_calls:
            on_delta(response.text)
        return response


def _serialize_requests(requests: list[CompletionRequest]) -> str:
    parts: list[str] = []
    for req in requests:
        parts.append(req.system_prompt or '')
        for msg in req.messages:
            parts.append(msg.role)
            parts.append(msg.content)
            for tc in msg.tool_calls:
                parts.append(tc.name)
                parts.append(json.dumps(tc.arguments, sort_keys=True))
            for item in msg.continuation_items:
                parts.append(json.dumps(item.payload, sort_keys=True))
    return '\n'.join(parts)


def _setup_research_library(
    tmp_path: Path,
    *,
    bookshare_id: str = '9876543',
) -> tuple[Library, MemoryKeychainBackend, dict[str, Any]]:
    """Build a synthetic library with:
    - One Local only EPUB containing LOCAL_CANARY, a footnote canary, a near-miss heading,
      a printed page witness, and a Bookshare Web Reader ID.
    - One External AI allowed EPUB containing EXTERNAL_PHRASE, an explicit Scripture reference
      (Psalm 23:1), and an inferred Scripture context chapter (Romans 8 commentary referencing v. 28).
    """
    root = tmp_path / 'library'
    root.mkdir()

    local_epub = root / 'Harbor Ethics' / 'HarborEthics.epub'
    _make_rich_epub(
        local_epub,
        title='Harbor Ethics',
        author='Mira Vance',
        chapters=[
            {
                'heading': 'Chapter 1: Watchkeeping',
                'page': '14',
                'paragraphs': [
                    f'Pilots remember the {LOCAL_CANARY} whenever autumn fog settles over the pier. '
                    'As Psalm 23:1 reminds the watch, steady guidance outlasts rumor.',
                ],
                'footnotes': [
                    f'Archive note: {LOCAL_FOOTNOTE_CANARY}.',
                ],
            },
            {
                # Heading repeats body words so heading sanitizer withholds it!
                'heading': f'On the {LOCAL_CANARY}',
                'page': '15',
                'paragraphs': [
                    f'The second duty echoes the {LOCAL_CANARY} in every coastal charter.',
                ],
            },
        ],
    )

    ext_epub = root / 'Civic Rhetoric' / 'CivicRhetoric.epub'
    _make_rich_epub(
        ext_epub,
        title='Civic Rhetoric',
        author='Clara Reed',
        chapters=[
            {
                'heading': 'Chapter 1: Deliberation at the Gate',
                'page': '42',
                'paragraphs': [
                    f'Citizens met beneath the {EXTERNAL_PHRASE} to weigh public promises. '
                    'The speech invokes Psalm 23:1 explicitly as a model of pastoral care.',
                ],
            },
            {
                'heading': 'Romans 8',
                'page': '43',
                'paragraphs': [
                    'In this chapter, v. 28 frames endurance inside communal hope rather than private luck.',
                ],
            },
        ],
    )

    (root / '.catalog').mkdir(exist_ok=True)
    (root / '.catalog' / 'library.json').write_text(
        json.dumps(
            {
                'books': [
                    {
                        'title': 'Harbor Ethics',
                        'author': 'Mira Vance',
                        'bookshare_id': bookshare_id,
                        'folder': str(local_epub.parent),
                        'files': [{'path': str(local_epub), 'name': local_epub.name, 'format': 'epub'}],
                    },
                    {
                        'title': 'Civic Rhetoric',
                        'author': 'Clara Reed',
                        'folder': str(ext_epub.parent),
                        'files': [{'path': str(ext_epub), 'name': ext_epub.name, 'format': 'epub'}],
                    },
                ]
            }
        ),
        encoding='utf-8',
    )

    lib = Library(root)
    lib.sync(semantic=False)

    books = {b['title']: b for b in lib.books()}
    local_work = books['Harbor Ethics']
    ext_work = books['Civic Rhetoric']

    ai_permissions.set_work_permission(
        lib,
        local_work['id'],
        permission='local_only',
        origin='institutional_license',
        reason='Synthetic licensed copy for library research tool tests.',
    )
    ai_permissions.set_work_permission(
        lib,
        ext_work['id'],
        permission='external_allowed',
        origin='user_choice',
        reason='Synthetic open edition for library research tool tests.',
        confirm_less_restrictive=True,
    )

    keychain = MemoryKeychainBackend()
    lib._assistant_keychain = keychain
    save_provider_key(lib, 'openai', 'synthetic-research-tools-key-9999', keychain=keychain)
    set_assistant_enabled(lib, True, keychain=keychain)
    accept_assistant_budget(lib, monthly_usd='10', timezone='UTC')

    local_passage = lib.search('watchkeeping', engine='exact')['direct'][0]['id']
    ext_passage = lib.search('deliberation', engine='exact')['direct'][0]['id']

    meta = {
        'local_work_id': local_work['id'],
        'ext_work_id': ext_work['id'],
        'local_passage_id': local_passage,
        'ext_passage_id': ext_passage,
        'bookshare_id': bookshare_id,
    }
    return lib, keychain, meta


def _csrf_headers(client: TestClient) -> dict[str, str]:
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    token = boot.json()['csrf']
    return {
        'Origin': 'http://127.0.0.1:8765',
        'X-CSRF-Token': token,
        'Content-Type': 'application/json',
    }


def _last_tool_payload(request: CompletionRequest) -> dict[str, Any]:
    for msg in reversed(request.messages):
        if msg.role == 'tool':
            return json.loads(msg.content)
    raise AssertionError('No tool message found in request')


def test_all_four_tools_pointer_only_zero_local_wording_and_local_link_resolution(tmp_path: Path):
    """AC #1, #4, #6, #8: All 4 tools run through AgentCheckpoint in pointer-only mode;
    zero Local only wording ever enters provider requests; Bookshare and local reader links
    resolve strictly on the local computer; glossary and Scripture labels are preserved."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    observed_handles: dict[str, str] = {}

    def step_1(req: CompletionRequest) -> CompletionResponse:
        # Tool definitions must include all library research, suggestion, and citation tools.
        from book_library.assistant.research_tools import (
            TOOL_DRAFT_CITATION,
            TOOL_SUGGEST_SELECTION,
        )

        names = {t.name for t in req.tools}
        assert names == {
            TOOL_SEARCH_LIBRARY,
            TOOL_READ_PASSAGE,
            TOOL_GET_BOOK_CONTENTS,
            TOOL_LOOKUP_SCRIPTURE_PASSAGE,
            TOOL_SUGGEST_SELECTION,
            TOOL_DRAFT_CITATION,
        }
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=40, output_tokens=20),
            tool_calls=(
                ToolCall(
                    id='call_search_1',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'watchkeeping'},
                ),
            ),
        )

    def step_2(req: CompletionRequest) -> CompletionResponse:
        payload = _last_tool_payload(req)
        direct = payload['direct']
        assert len(direct) >= 1
        first = direct[0]
        assert first['match_kind'] == 'direct'
        assert first['glossary_category'] == 'Direct match'
        ptr = first['passage_pointer']
        assert ptr['pointer_only'] is True
        handle = ptr['handle']
        assert handle.startswith('pp_')
        observed_handles['local_search'] = handle
        # Request reading BOTH the Local only handle and the External AI allowed passage!
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=55, output_tokens=25),
            tool_calls=(
                ToolCall(
                    id='call_read_local',
                    name=TOOL_READ_PASSAGE,
                    arguments={'handle': handle},
                ),
                ToolCall(
                    id='call_read_ext',
                    name=TOOL_READ_PASSAGE,
                    arguments={'passage_id': meta['ext_passage_id']},
                ),
            ),
        )

    def step_3(req: CompletionRequest) -> CompletionResponse:
        tool_msgs = [json.loads(m.content) for m in req.messages if m.role == 'tool'][-2:]
        local_res, ext_res = tool_msgs
        assert local_res['pointer_only'] is True
        assert 'bookshare_reader_url' not in json.dumps(local_res)
        assert EXTERNAL_PHRASE in json.dumps(ext_res)
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=60, output_tokens=25),
            tool_calls=(
                ToolCall(
                    id='call_contents',
                    name=TOOL_GET_BOOK_CONTENTS,
                    arguments={'handle': observed_handles['local_search']},
                ),
                ToolCall(
                    id='call_scripture_explicit',
                    name=TOOL_LOOKUP_SCRIPTURE_PASSAGE,
                    arguments={'reference': 'Psalm 23:1'},
                ),
                ToolCall(
                    id='call_scripture_inferred',
                    name=TOOL_LOOKUP_SCRIPTURE_PASSAGE,
                    arguments={'reference': 'Romans 8:28'},
                ),
            ),
        )

    def step_4(req: CompletionRequest) -> CompletionResponse:
        tool_msgs = [json.loads(m.content) for m in req.messages if m.role == 'tool'][-3:]
        contents_res, ps_res, rom_res = tool_msgs
        assert contents_res['total_nodes'] >= 1
        # Near-miss heading repeating LOCAL_CANARY must NOT leak in contents!
        assert LOCAL_CANARY not in json.dumps(contents_res)

        assert ps_res['explicit_matches'] >= 1
        ps_matches = [m for b in ps_res['books'] for m in b.get('matches', [])]
        assert any(m.get('resolution_kind') == 'explicit' for m in ps_matches)

        assert rom_res['inferred_matches'] >= 1
        rom_matches = [m for b in rom_res['books'] for m in b.get('matches', [])]
        assert any(
            m.get('resolution_kind') == 'inferred'
            and 'inferred' in (m.get('resolution_label') or '').lower()
            for m in rom_matches
        )

        h = observed_handles['local_search']
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text=(
                f'Harbor Ethics discusses watchkeeping at [{h}] (kept on your computer), '
                'while Civic Rhetoric frames public promises explicitly via Psalm 23:1 '
                'and discusses Romans 8:28 via an inferred Scripture reference.'
            ),
            finish_reason='stop',
            usage=TokenUsage(input_tokens=90, output_tokens=45),
        )

    provider = _ScriptedToolProvider(
        [step_1, step_2, step_3, step_4],
        provider_id='openai',
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
    )
    lib._assistant_adapters = {'openai': provider}

    chat = create_private_chat(lib, title='Pointer research check')
    result = send_private_chat_message(
        lib,
        chat['id'],
        message='Compare watchkeeping in Harbor Ethics with Civic Rhetoric and Psalm 23:1 / Romans 8:28.',
        keychain=keychain,
    )

    assert result['status'] == 'completed'
    turn = result['assistant_turn']
    assert turn['instruction_version'] == BASE_INSTRUCTIONS_VERSION
    assert len(turn['tool_calls']) == 6

    # CRITICAL INVARIANT 5: Zero Local only wording, footnote text, or private Bookshare URL
    # ever appeared in ANY outgoing provider request!
    outbound_blob = _serialize_requests(provider.received_requests)
    assert LOCAL_CANARY not in outbound_blob
    assert LOCAL_FOOTNOTE_CANARY not in outbound_blob
    assert 'read.bookshare.org' not in outbound_blob
    assert str(tmp_path) not in outbound_blob

    # Local pointer resolution populates clickable reader + Bookshare handoff URLs locally.
    pointers = turn['passage_pointers']
    assert len(pointers) >= 2
    local_ptr = next(p for p in pointers if p['handle'] == observed_handles['local_search'])
    assert local_ptr['pointer_only'] is True
    assert local_ptr['referenced_in_reply'] is True
    assert local_ptr['read_url'] and local_ptr['read_url'].startswith(('/read/', '/units/'))
    assert local_ptr['bookshare_reader_url'] and 'read.bookshare.org' in local_ptr['bookshare_reader_url']
    assert meta['bookshare_id'] in local_ptr['bookshare_reader_url']
    assert any(p.get('scripture_provenance') == 'inferred' for p in pointers)

    # Private chat creates ZERO work-record entries anywhere.
    assert not (lib.state / 'work-records').exists() or list((lib.state / 'work-records').glob('*.jsonl')) == []


def test_step_cap_pause_resume_fails_closed_when_source_flips_to_local_only(tmp_path: Path):
    """Invariant 5 pause-and-flip test: if an External AI allowed passage was placed in pending
    tool-call continuation state, and the author flips that source to Local only before clicking
    Continue, Reading Room MUST fail closed without making any outbound provider request."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    configure_tool_step_cap(lib, 1)

    def round_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=30, output_tokens=15),
            tool_calls=(
                ToolCall(
                    id='call_ext_1',
                    name=TOOL_READ_PASSAGE,
                    arguments={'passage_id': meta['ext_passage_id']},
                ),
            ),
        )

    def round_2_wants_second_step(req: CompletionRequest) -> CompletionResponse:
        # Triggers ToolStepCap pause (step_limit=1 already consumed by round 1).
        assert EXTERNAL_PHRASE in _serialize_requests([req])
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=45, output_tokens=15),
            tool_calls=(
                ToolCall(
                    id='call_ext_2',
                    name=TOOL_GET_BOOK_CONTENTS,
                    arguments={'work_id': meta['ext_work_id']},
                ),
            ),
        )

    def should_never_run(req: CompletionRequest) -> CompletionResponse:
        raise AssertionError('Provider must NEVER be called after source flipped to Local only!')

    provider = _ScriptedToolProvider(
        [round_1, round_2_wants_second_step, should_never_run],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    lib._assistant_adapters = {'openai': provider}

    chat = create_private_chat(lib, title='Flip safety check')
    paused = send_private_chat_message(
        lib,
        chat['id'],
        message='Read Civic Rhetoric and summarize its outline.',
        keychain=keychain,
    )
    assert paused['status'] == 'ask_to_continue'
    cont_id = paused['pending_continuation']['id']
    calls_before_flip = len(provider.received_requests)

    # Flip Civic Rhetoric from External AI allowed -> Local only BEFORE resuming!
    ai_permissions.set_work_permission(
        lib,
        meta['ext_work_id'],
        permission='local_only',
        origin='user_choice',
        reason='Restricting before resuming paused chat.',
    )

    with pytest.raises(PrivateChatConflictError, match='Local only'):
        continue_private_chat(
            lib,
            chat['id'],
            continuation_id=cont_id,
            action='continue',
            keychain=keychain,
        )
    # Zero provider calls occurred after the permission flip!
    assert len(provider.received_requests) == calls_before_flip


def test_policy_rules_hard_enforced_and_recorded_as_refusals_including_course_inheritance(tmp_path: Path):
    """AC #2, #7: forbid_search, forbid_semantic_search, forbid_reading, forbid_contents,
    forbid_all_ai (both project and inherited course rules) are hard-enforced and recorded
    as attributed agent_policy_refusal entries in the project work record."""
    lib, keychain, meta = _setup_research_library(tmp_path)

    course = lib.create_course(
        title='Ethics Seminar',
        term='Fall 2026',
        ai_policy_restrictions={'forbid_reading': True},
    )
    project = lib.create_project(
        title='Policy Enforcement Paper',
        course_id=course['id'],
        work_record_enabled=True,
        ai_policy_restrictions={
            'forbid_semantic_search': True,
            'forbid_contents': True,
        },
    )

    def round_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=40, output_tokens=25),
            tool_calls=(
                ToolCall(
                    id='call_sem_refused',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'civic promises', 'mode': 'semantic'},
                ),
                ToolCall(
                    id='call_exact_allowed',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'watchkeeping', 'mode': 'exact'},
                ),
                ToolCall(
                    id='call_read_refused',
                    name=TOOL_READ_PASSAGE,
                    arguments={'passage_id': meta['ext_passage_id']},
                ),
                ToolCall(
                    id='call_contents_refused',
                    name=TOOL_GET_BOOK_CONTENTS,
                    arguments={'work_id': meta['ext_work_id']},
                ),
            ),
        )

    def round_2(req: CompletionRequest) -> CompletionResponse:
        tool_msgs = [json.loads(m.content) for m in req.messages if m.role == 'tool']
        by_id = {m.tool_call_id: json.loads(m.content) for m in req.messages if m.role == 'tool'}
        assert by_id['call_sem_refused']['refused'] is True
        assert by_id['call_sem_refused']['rule'] == 'forbid_semantic_search'
        assert len(by_id['call_exact_allowed']['direct']) >= 1
        assert by_id['call_read_refused']['refused'] is True
        assert by_id['call_read_refused']['rule'] == 'forbid_reading'
        assert by_id['call_contents_refused']['refused'] is True
        assert by_id['call_contents_refused']['rule'] == 'forbid_contents'
        assert EXTERNAL_PHRASE not in json.dumps(tool_msgs)
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Exact search succeeded; semantic search, reading, and contents were refused by policy.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=70, output_tokens=30),
        )

    provider = _ScriptedToolProvider(
        [round_1, round_2],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    lib._assistant_adapters = {'openai': provider}

    chat = create_project_chat(lib, project['id'], title='Policy test chat')
    res = send_project_chat_message(
        lib,
        project['id'],
        chat['id'],
        message='Check library policies.',
        keychain=keychain,
    )
    assert res['status'] == 'completed'
    calls = res['assistant_turn']['tool_calls']
    assert [c['status'] for c in calls] == ['refused', 'completed', 'refused', 'refused']
    assert [c.get('rule') for c in calls] == [
        'forbid_semantic_search',
        None,
        'forbid_reading',
        'forbid_contents',
    ]

    # Verify work record entries: 3 agent_policy_refusal + 1 agent_search + 2 chat turns.
    store = work_record_store(lib)
    entries = [e.to_dict() for e in store.entries(project['id'])]
    refusals = [e for e in entries if e['entry_type'] == 'agent_policy_refusal']
    assert len(refusals) == 3
    for r in refusals:
        assert r['actor']['kind'] == 'agent'
        assert r['details']['surface'] == 'in_app_assistant_chat'
        assert r['details']['chat_id'] == chat['id']
    assert {r['details']['rule'] for r in refusals} == {
        'forbid_semantic_search',
        'forbid_reading',
        'forbid_contents',
    }
    searches = [e for e in entries if e['entry_type'] == 'agent_search']
    assert len(searches) == 1
    assert searches[0]['actor']['kind'] == 'agent'

    # Also test forbid_search (blocks both search_library and lookup_scripture_passage)
    lib.update_project(project['id'], ai_policy_restrictions={'forbid_search': True})
    provider_2 = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=30, output_tokens=15),
                tool_calls=(
                    ToolCall(id='c_s', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),
                    ToolCall(
                        id='c_sc',
                        name=TOOL_LOOKUP_SCRIPTURE_PASSAGE,
                        arguments={'reference': 'Psalm 23:1'},
                    ),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Search and Scripture lookup were refused.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=45, output_tokens=15),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    lib._assistant_adapters = {'openai': provider_2}
    res_2 = send_project_chat_message(
        lib,
        project['id'],
        chat['id'],
        message='Try searching again.',
        keychain=keychain,
    )
    assert [c['rule'] for c in res_2['assistant_turn']['tool_calls']] == [
        'forbid_search',
        'forbid_search',
    ]

    # Also test forbid_all_ai: blocks chat send BEFORE provider I/O and records agent_policy_refusal!
    lib.update_project(project['id'], ai_policy_restrictions={'forbid_all_ai': True})
    provider_3 = _ScriptedToolProvider(
        [lambda req: (_ for _ in ()).throw(AssertionError('Provider must not be called under forbid_all_ai!'))],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    lib._assistant_adapters = {'openai': provider_3}
    # Unknown chat_id under forbid_all_ai must raise 404 without appending an orphan work-record refusal!
    from book_library.assistant.chat import PrivateChatNotFoundError

    entries_before_unknown = len(store.entries(project['id']))
    with pytest.raises(PrivateChatNotFoundError):
        send_project_chat_message(
            lib,
            project['id'],
            'chat_00000000000000000000',
            message='Wrong chat under forbid_all_ai.',
            keychain=keychain,
        )
    assert len(store.entries(project['id'])) == entries_before_unknown

    # Known chat_id under forbid_all_ai blocks chat send BEFORE provider I/O and records agent_policy_refusal!
    with pytest.raises(Exception, match='forbid_all_ai|no AI|disabled|forbids'):
        send_project_chat_message(
            lib,
            project['id'],
            chat['id'],
            message='Should be refused before dispatch.',
            keychain=keychain,
        )
    entries_after = [e.to_dict() for e in store.entries(project['id'])]
    assert any(
        e['entry_type'] == 'agent_policy_refusal' and e['details'].get('rule') == 'forbid_all_ai'
        for e in entries_after
    )

    # Full chain verification passes!
    verified = verify_project_work_record(lib, project['id'])
    assert verified['valid'] is True


def test_semantic_search_obeys_adr0007_and_bills_semantic_budget_never_surprise_spending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """AC #3, #4: Exact search is the default ($0 semantic spend); requesting mode='semantic'
    before ADR 0007 authorization never calls OpenAI embeddings; once authorized & built,
    mode='semantic' bills the semantic budget and labels Possible connections distinctly."""
    lib, keychain, _meta = _setup_research_library(tmp_path)
    embed_calls = fake_openai(monkeypatch, lib.state)

    # 1. Fresh library (semantic NOT authorized): mode="semantic" must NOT call embeddings or spend!
    provider_unauth = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=30, output_tokens=15),
                tool_calls=(
                    ToolCall(
                        id='c_sem_unauth',
                        name=TOOL_SEARCH_LIBRARY,
                        arguments={'query': 'civic deliberation', 'mode': 'semantic'},
                    ),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Semantic search is not enabled yet; used exact search instead.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=50, output_tokens=20),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    lib._assistant_adapters = {'openai': provider_unauth}

    chat = create_private_chat(lib, title='Semantic authorization test')
    res_unauth = send_private_chat_message(
        lib,
        chat['id'],
        message='Search conceptually for civic deliberation.',
        keychain=keychain,
    )
    assert res_unauth['status'] == 'completed'
    assert res_unauth['assistant_turn']['tool_calls'][0]['semantic_active'] is False
    assert len(embed_calls) == 0
    assert Budget(lib.state).report()['requests'] == 0

    # 2. Authorize ADR 0007 semantic search with OpenAI + build synthetic index (only External AI allowed indexed!).
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-synthetic-semantic-test')
    public_config.accept_budget(
        lib,
        initial_usd='10',
        monthly_usd='10',
        timezone='UTC',
        approval_evidence='Synthetic semantic test approval.',
    )
    sem.configure_engine(lib, 'openai', approval_evidence='Synthetic test enables OpenAI semantic search.')
    sem.build_index(lib)
    requests_after_build = Budget(lib.state).report()['requests']
    embed_calls_after_build = len(embed_calls)

    # 3. Default exact search still makes ZERO query embedding calls and spends $0 semantic budget.
    provider_exact = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=30, output_tokens=15),
                tool_calls=(
                    ToolCall(
                        id='c_exact_def',
                        name=TOOL_SEARCH_LIBRARY,
                        arguments={'query': 'deliberation'},
                    ),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Found exact deliberation matches.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=45, output_tokens=15),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    lib._assistant_adapters = {'openai': provider_exact}
    res_exact = send_private_chat_message(
        lib,
        chat['id'],
        message='Find exact mentions of deliberation.',
        keychain=keychain,
    )
    assert res_exact['assistant_turn']['tool_calls'][0]['mode'] == 'exact'
    assert res_exact['assistant_turn']['tool_calls'][0]['semantic_active'] is False
    assert len(embed_calls) == embed_calls_after_build
    assert Budget(lib.state).report()['requests'] == requests_after_build

    # 4. Explicit mode="semantic" now runs semantic retrieval, labels Possible connection,
    #    and bills the ADR 0007 semantic budget!
    observed_sem_payload: dict[str, Any] = {}

    def verify_sem_result(req: CompletionRequest) -> CompletionResponse:
        observed_sem_payload.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Found a possible connection in Civic Rhetoric.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=60, output_tokens=20),
        )

    provider_sem = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=30, output_tokens=15),
                tool_calls=(
                    ToolCall(
                        id='c_sem_on',
                        name=TOOL_SEARCH_LIBRARY,
                        arguments={'query': 'completely unrelated conceptual theme', 'mode': 'semantic'},
                    ),
                ),
            ),
            verify_sem_result,
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    lib._assistant_adapters = {'openai': provider_sem}
    res_sem = send_private_chat_message(
        lib,
        chat['id'],
        message='Find conceptual connections.',
        keychain=keychain,
    )
    assert res_sem['status'] == 'completed'
    assert res_sem['assistant_turn']['tool_calls'][0]['semantic_active'] is True
    assert observed_sem_payload['semantic_active'] is True
    assert bool(((observed_sem_payload.get('coverage') or {}).get('semantic') or {}).get('engines_used')) is True
    assert len(embed_calls) > embed_calls_after_build
    assert Budget(lib.state).report()['requests'] > requests_after_build
    # Connections are distinctly labeled as Possible connection!
    if observed_sem_payload.get('connections'):
        first_conn = observed_sem_payload['connections'][0]
        assert first_conn['match_kind'] == 'connection'
        assert first_conn['glossary_category'] == 'Possible connection'


def test_step_cap_continue_finish_now_stop_hard_limit_and_per_step_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """AC #5: ToolStepCap emits polite per-step events (not per token), pauses cleanly at
    the step limit, survives reload, blocks concurrent sends while pending, and supports
    continue, finish_now, stop, and hard-limit rejection."""
    from book_library.assistant import project_chat as project_chat_mod
    from book_library.assistant.step_cap import ToolStepCap as RealToolStepCap

    class _SmallHardLimitStepCap(RealToolStepCap):
        def __init__(self, max_steps: int = 1, **kwargs: Any) -> None:
            kwargs.setdefault('hard_limit', 3)
            super().__init__(max_steps=max_steps, **kwargs)

    monkeypatch.setattr(project_chat_mod, 'ToolStepCap', _SmallHardLimitStepCap)

    lib, keychain, meta = _setup_research_library(tmp_path)
    configure_tool_step_cap(lib, 1)  # step_limit=1, hard_limit=3 in project_chat test

    # --- Case A: Stream pause + Continue + complete (Private chat) ---
    provider_a = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=30, output_tokens=15),
                tool_calls=(
                    ToolCall(id='c1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=40, output_tokens=15),
                tool_calls=(
                    ToolCall(
                        id='c2',
                        name=TOOL_GET_BOOK_CONTENTS,
                        arguments={'work_id': meta['ext_work_id']},
                    ),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Completed after continuing past step 1.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=55, output_tokens=20),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    lib._assistant_adapters = {'openai': provider_a}

    chat = create_private_chat(lib, title='Step cap stream')
    events_1 = list(
        stream_private_chat_message(
            lib,
            chat['id'],
            message='Research watchkeeping and outline Civic Rhetoric.',
            keychain=keychain,
        )
    )
    tool_step_events = [e for e in events_1 if e.get('type') == 'tool_step']
    assert len(tool_step_events) == 1
    assert tool_step_events[0]['step_number'] == 1
    assert tool_step_events[0]['active_ceiling'] == 1
    assert 'watchkeeping' in tool_step_events[0]['message']
    pause_ev = next(e for e in events_1 if e.get('type') == 'ask_to_continue')
    cont_id = pause_ev['continuation_id']
    assert pause_ev['decision']['can_continue'] is True

    # Persists across reload and blocks sending a new message while pending!
    reloaded = get_private_chat(lib, chat['id'])
    assert reloaded['pending_continuation']['id'] == cont_id
    with pytest.raises(PrivateChatConflictError):
        send_private_chat_message(lib, chat['id'], message='Another message', keychain=keychain)

    # Continue grants window up to 2 and completes cleanly!
    events_2 = list(
        stream_continue_private_chat(
            lib,
            chat['id'],
            continuation_id=cont_id,
            action='continue',
            keychain=keychain,
        )
    )
    assert any(
        e.get('type') == 'tool_step' and e.get('step_number') == 2 and e.get('active_ceiling') == 2
        for e in events_2
    )
    done_ev = next(e for e in events_2 if e.get('type') == 'done')
    assert done_ev['assistant_turn']['content'] == 'Completed after continuing past step 1.'
    assert len(done_ev['assistant_turn']['tool_calls']) == 2
    assert get_private_chat(lib, chat['id'])['pending_continuation'] is None

    # --- Case B: Hard limit + finish_now + stop (Project chat recorded live) ---
    project = lib.create_project(title='Step Cap Project', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Hard limit test')

    # Script 4 consecutive tool calls (hard limit is 3 when step_limit=1 -> 3 * 1 = 3!)
    def make_tool_step(idx: int) -> Callable[[CompletionRequest], CompletionResponse]:
        return lambda req: CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=30, output_tokens=15),
            tool_calls=(
                ToolCall(
                    id=f'c_hard_{idx}',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'deliberation'},
                ),
            ),
        )

    provider_b = _ScriptedToolProvider(
        [
            make_tool_step(1),
            make_tool_step(2),
            make_tool_step(3),
            make_tool_step(4),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Answered with evidence gathered across 3 steps.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=60, output_tokens=20),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    lib._assistant_adapters = {'openai': provider_b}

    p1 = send_project_chat_message(
        lib, project['id'], pchat['id'], message='Keep searching.', keychain=keychain
    )
    assert p1['status'] == 'ask_to_continue'
    p2 = continue_project_chat(
        lib,
        project['id'],
        pchat['id'],
        continuation_id=p1['pending_continuation']['id'],
        action='continue',
        keychain=keychain,
    )
    assert p2['status'] == 'ask_to_continue'
    p3 = continue_project_chat(
        lib,
        project['id'],
        pchat['id'],
        continuation_id=p2['pending_continuation']['id'],
        action='continue',
        keychain=keychain,
    )
    assert p3['status'] == 'ask_to_continue'
    assert p3['pending_continuation']['decision']['can_continue'] is False
    assert p3['pending_continuation']['decision']['hard_limit_reached'] is True

    # At hard limit, action="continue" is rejected cleanly!
    with pytest.raises(PrivateChatConflictError, match='maximum of 3 tool steps|hard limit'):
        continue_project_chat(
            lib,
            project['id'],
            pchat['id'],
            continuation_id=p3['pending_continuation']['id'],
            action='continue',
            keychain=keychain,
        )

    # action="finish_now" closes pending calls and writes final reply with no more tool calls,
    # while keeping request.tools populated for Claude tool_use/tool_result API conformance!
    p_fin = continue_project_chat(
        lib,
        project['id'],
        pchat['id'],
        continuation_id=p3['pending_continuation']['id'],
        action='finish_now',
        keychain=keychain,
    )
    assert p_fin['status'] == 'completed'
    assert p_fin['assistant_turn']['content'] == 'Answered with evidence gathered across 3 steps.'
    assert len(p_fin['assistant_turn']['tool_calls']) == 3
    from book_library.assistant.research_tools import PROJECT_CHAT_TOOL_DEFINITIONS

    assert len(provider_b.received_requests[-1].tools) == len(PROJECT_CHAT_TOOL_DEFINITIONS)

    # --- Case C: action="stop" records honest stopped turn & clears continuation ---
    provider_c = _ScriptedToolProvider(
        [make_tool_step(10), make_tool_step(11)],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    lib._assistant_adapters = {'openai': provider_c}
    p_stop_pause = send_project_chat_message(
        lib, project['id'], pchat['id'], message='Search and stop.', keychain=keychain
    )
    assert p_stop_pause['status'] == 'ask_to_continue'
    stopped = continue_project_chat(
        lib,
        project['id'],
        pchat['id'],
        continuation_id=p_stop_pause['pending_continuation']['id'],
        action='stop',
        keychain=keychain,
    )
    assert stopped['status'] == 'stopped'
    assert stopped['assistant_turn']['status'] == 'stopped'
    assert len(stopped['assistant_turn']['tool_calls']) == 1
    assert get_project_chat(lib, project['id'], pchat['id'])['pending_continuation'] is None
    assert verify_project_work_record(lib, project['id'])['valid'] is True


def test_project_work_record_exports_redaction_and_unrecorded_isolation(tmp_path: Path):
    """AC #7: Recorded project chats record attributed tool calls & Passage pointers without
    restricted wording, render cleanly in Markdown/HTML exports, support visible redaction
    projection, and stay absent when project work record is OFF."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    recorded_proj = lib.create_project(title='Export Research Paper', work_record_enabled=True)
    unrecorded_proj = lib.create_project(title='Unrecorded Scratch', work_record_enabled=False)

    def make_research_provider() -> _ScriptedToolProvider:
        return _ScriptedToolProvider(
            [
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='',
                    finish_reason='tool_calls',
                    usage=TokenUsage(input_tokens=35, output_tokens=15),
                    tool_calls=(
                        ToolCall(
                            id='c_s1',
                            name=TOOL_SEARCH_LIBRARY,
                            arguments={'query': 'watchkeeping'},
                        ),
                        ToolCall(
                            id='c_sc1',
                            name=TOOL_LOOKUP_SCRIPTURE_PASSAGE,
                            arguments={'reference': 'Psalm 23:1'},
                        ),
                    ),
                ),
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='Harbor Ethics addresses watchkeeping and Psalm 23:1.',
                    finish_reason='stop',
                    usage=TokenUsage(input_tokens=60, output_tokens=20),
                ),
            ],
            provider_id='openai',
            available_models={'gpt-6.2-sol'},
        )

    lib._assistant_adapters = {'openai': make_research_provider()}
    rchat = create_project_chat(lib, recorded_proj['id'], title='Recorded library session')
    res = send_project_chat_message(
        lib, recorded_proj['id'], rchat['id'], message='Check watchkeeping and Psalm 23:1.', keychain=keychain
    )
    assert res['status'] == 'completed'
    assert res['assistant_turn']['instruction_version'] == PROJECT_BASE_INSTRUCTIONS_VERSION

    # Verify ALL files under .library/work-records/ have zero Local only canary anywhere!
    store = work_record_store(lib)
    wr_root = lib.state / 'work-records'
    assert wr_root.exists()
    wr_files = [p for p in wr_root.rglob('*') if p.is_file()]
    assert len(wr_files) >= 1
    for wr_file in wr_files:
        text = wr_file.read_text(encoding='utf-8', errors='replace')
        assert LOCAL_CANARY not in text
        assert LOCAL_FOOTNOTE_CANARY not in text

    entries = [e.to_dict() for e in store.entries(recorded_proj['id'])]
    search_entries = [e for e in entries if e['entry_type'] == 'agent_search']
    assert len(search_entries) == 2
    assert all(e['actor']['kind'] == 'agent' for e in search_entries)

    # Export Markdown & HTML and confirm tool calls & Passage pointers render cleanly without canary!
    md_out = export_project_work_record(lib, recorded_proj['id'], fmt='markdown')
    html_out = export_project_work_record(lib, recorded_proj['id'], fmt='html')
    md_text = md_out['content']
    html_text = html_out['content']
    for rendered in (md_text, html_text):
        assert 'Library research tools' in rendered
        assert 'Passage pointers supplied' in rendered
        assert 'Harbor Ethics' in rendered
        assert 'Local only' in rendered
        assert LOCAL_CANARY not in rendered
        assert LOCAL_FOOTNOTE_CANARY not in rendered

    # Visible redaction of query & reference fields projects cleanly onto Assistant summaries!
    q_text = str(search_entries[0]['details']['query'])
    redact_project_entry(
        lib,
        recorded_proj['id'],
        entry_id=search_entries[0]['entry_id'],
        field='details.query',
        start=0,
        end=len(q_text),
        reason='Redacting search term for clean summary test.',
    )
    ref_text = str(search_entries[1]['details']['reference'])
    redact_project_entry(
        lib,
        recorded_proj['id'],
        entry_id=search_entries[1]['entry_id'],
        field='details.reference',
        start=0,
        end=len(ref_text),
        reason='Redacting scripture reference for clean summary test.',
    )
    md_redacted = export_project_work_record(lib, recorded_proj['id'], fmt='markdown')['content']
    assert 'watchkeeping' not in md_redacted or '[Redacted' in md_redacted
    assert '[Redacted' in md_redacted
    assert verify_project_work_record(lib, recorded_proj['id'])['valid'] is True

    # Project with work record OFF creates ZERO work-record files/entries!
    lib._assistant_adapters = {'openai': make_research_provider()}
    uchat = create_project_chat(lib, unrecorded_proj['id'], title='Unrecorded session')
    ures = send_project_chat_message(
        lib, unrecorded_proj['id'], uchat['id'], message='Check watchkeeping.', keychain=keychain
    )
    assert ures['status'] == 'completed'
    assert store.entries(unrecorded_proj['id']) == []


def test_real_adapters_stream_complete_with_library_research_tools():
    """AC #1: OpenAI, Claude, and Gemini adapters all accept LIBRARY_RESEARCH_TOOL_DEFINITIONS
    and extract ToolCalls cleanly over SSE in stream_complete()."""
    base_request = lambda model: CompletionRequest(
        model=model,
        system_prompt='Use tools carefully.',
        messages=(ChatMessage(role='user', content='Search for watchkeeping.'),),
        tools=LIBRARY_RESEARCH_TOOL_DEFINITIONS,
        max_output_tokens=256,
    )

    # 1. OpenAI Responses API SSE with function_call
    openai_sse = (
        'event: response.completed\n'
        'data: '
        + json.dumps(
            {
                'type': 'response.completed',
                'response': {
                    'model': 'gpt-6.2-sol',
                    'status': 'completed',
                    'output': [
                        {
                            'type': 'function_call',
                            'call_id': 'call_oa_1',
                            'name': TOOL_SEARCH_LIBRARY,
                            'arguments': json.dumps({'query': 'watchkeeping'}),
                        }
                    ],
                    'usage': {'input_tokens': 25, 'output_tokens': 12},
                },
            }
        )
        + '\n\n'
    )
    oa_adapter = OpenAIAdapter(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=openai_sse)
        )
    )
    oa_res = oa_adapter.stream_complete(
        base_request('gpt-6.2-sol'),
        api_key='sk-fake',
        on_delta=lambda _: None,
        cancel_event=None,
    )
    assert len(oa_res.tool_calls) == 1
    assert oa_res.tool_calls[0].name == TOOL_SEARCH_LIBRARY
    assert oa_res.tool_calls[0].arguments == {'query': 'watchkeeping'}

    # 2. Anthropic Claude Messages SSE with tool_use + input_json_delta
    claude_sse = (
        'event: message_start\n'
        'data: '
        + json.dumps(
            {'type': 'message_start', 'message': {'model': 'claude-sonnet-5-5', 'usage': {'input_tokens': 30}}}
        )
        + '\n\n'
        'event: content_block_start\n'
        'data: '
        + json.dumps(
            {
                'type': 'content_block_start',
                'index': 0,
                'content_block': {'type': 'tool_use', 'id': 'toolu_1', 'name': TOOL_SEARCH_LIBRARY, 'input': {}},
            }
        )
        + '\n\n'
        'event: content_block_delta\n'
        'data: '
        + json.dumps(
            {
                'type': 'content_block_delta',
                'index': 0,
                'delta': {'type': 'input_json_delta', 'partial_json': '{"query":"watchkeeping"}'},
            }
        )
        + '\n\n'
        'event: content_block_stop\n'
        'data: {"type":"content_block_stop","index":0}\n\n'
        'event: message_delta\n'
        'data: '
        + json.dumps(
            {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 15}}
        )
        + '\n\n'
        'event: message_stop\n'
        'data: {"type":"message_stop"}\n\n'
    )
    cl_adapter = ClaudeAdapter(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=claude_sse)
        )
    )
    cl_res = cl_adapter.stream_complete(
        base_request('claude-sonnet-5-5'),
        api_key='sk-ant-fake',
        on_delta=lambda _: None,
        cancel_event=None,
    )
    assert len(cl_res.tool_calls) == 1
    assert cl_res.tool_calls[0].id == 'toolu_1'
    assert cl_res.tool_calls[0].name == TOOL_SEARCH_LIBRARY
    assert cl_res.tool_calls[0].arguments == {'query': 'watchkeeping'}

    # 3. Gemini SSE with functionCall
    gemini_sse = (
        'data: '
        + json.dumps(
            {
                'modelVersion': 'gemini-4-hydrogen',
                'candidates': [
                    {
                        'content': {
                            'role': 'model',
                            'parts': [
                                {
                                    'functionCall': {
                                        'id': 'fc_1',
                                        'name': TOOL_SEARCH_LIBRARY,
                                        'args': {'query': 'watchkeeping'},
                                    }
                                }
                            ],
                        },
                        'finishReason': 'STOP',
                    }
                ],
                'usageMetadata': {'promptTokenCount': 22, 'candidatesTokenCount': 11},
            }
        )
        + '\n\n'
    )
    gm_adapter = GeminiAdapter(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=gemini_sse)
        )
    )
    gm_res = gm_adapter.stream_complete(
        base_request('gemini-4-hydrogen'),
        api_key='gm-fake',
        on_delta=lambda _: None,
        cancel_event=None,
    )
    assert len(gm_res.tool_calls) == 1
    assert gm_res.tool_calls[0].name == TOOL_SEARCH_LIBRARY
    assert gm_res.tool_calls[0].arguments == {'query': 'watchkeeping'}


def test_http_continue_routes_csrf_validation_and_ndjson_streaming(tmp_path: Path):
    """Verify Private and Project /continue and /continue/stream HTTP endpoints enforce CSRF,
    validate inputs cleanly, and stream tool_step + done events."""
    lib, _keychain, _meta = _setup_research_library(tmp_path)
    configure_tool_step_cap(lib, 1)

    def make_pause_then_finish() -> _ScriptedToolProvider:
        return _ScriptedToolProvider(
            [
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='',
                    finish_reason='tool_calls',
                    usage=TokenUsage(input_tokens=30, output_tokens=15),
                    tool_calls=(
                        ToolCall(id='c1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),
                    ),
                ),
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='',
                    finish_reason='tool_calls',
                    usage=TokenUsage(input_tokens=40, output_tokens=15),
                    tool_calls=(
                        ToolCall(
                            id='c2',
                            name=TOOL_LOOKUP_SCRIPTURE_PASSAGE,
                            arguments={'reference': 'Psalm 23:1'},
                        ),
                    ),
                ),
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='HTTP continue succeeded.',
                    finish_reason='stop',
                    usage=TokenUsage(input_tokens=55, output_tokens=20),
                ),
            ],
            provider_id='openai',
            available_models={'gpt-6.2-sol'},
        )

    app = create_app(lib)
    client = TestClient(app, base_url='http://127.0.0.1:8765')
    headers = _csrf_headers(client)

    # 1. Private chat continue (JSON + CSRF/validation checks)
    lib._assistant_adapters = {'openai': make_pause_then_finish()}
    pchat = create_private_chat(lib, title='HTTP private continue')
    r_send = client.post(
        f"/api/chat/{pchat['id']}/messages",
        headers=headers,
        json={'message': 'Search watchkeeping then Psalm 23:1.'},
    )
    assert r_send.status_code == 200
    body = r_send.json()
    assert body['status'] == 'ask_to_continue'
    cont_id = body['pending_continuation']['id']

    # Missing CSRF rejected with 403
    r_no_csrf = client.post(
        f"/api/chat/{pchat['id']}/continue",
        headers={'Origin': 'http://127.0.0.1:8765'},
        json={'continuation_id': cont_id, 'action': 'continue'},
    )
    assert r_no_csrf.status_code == 403

    # Invalid action rejected with 400
    r_bad_action = client.post(
        f"/api/chat/{pchat['id']}/continue",
        headers=headers,
        json={'continuation_id': cont_id, 'action': 'hack'},
    )
    assert r_bad_action.status_code == 400

    # Unknown continuation rejected with 404
    r_missing = client.post(
        f"/api/chat/{pchat['id']}/continue",
        headers=headers,
        json={'continuation_id': 'cont_00000000000000000000', 'action': 'continue'},
    )
    assert r_missing.status_code == 404

    # Valid continue completes with 200
    r_cont = client.post(
        f"/api/chat/{pchat['id']}/continue",
        headers=headers,
        json={'continuation_id': cont_id, 'action': 'continue'},
    )
    assert r_cont.status_code == 200
    assert r_cont.json()['status'] == 'completed'
    assert r_cont.json()['assistant_turn']['content'] == 'HTTP continue succeeded.'

    # 2. Project chat /continue/stream NDJSON
    project = lib.create_project(title='HTTP Stream Project', work_record_enabled=True)
    proj_chat = create_project_chat(lib, project['id'], title='HTTP project stream')
    lib._assistant_adapters = {'openai': make_pause_then_finish()}
    r_psend = client.post(
        f"/api/projects/{project['id']}/chats/{proj_chat['id']}/messages/stream",
        headers=headers,
        json={'message': 'Search watchkeeping then Psalm 23:1.'},
    )
    assert r_psend.status_code == 200
    lines_1 = [json.loads(line) for line in r_psend.text.splitlines() if line.strip()]
    pause_ev = next(ev for ev in lines_1 if ev['type'] == 'ask_to_continue')

    r_pcont = client.post(
        f"/api/projects/{project['id']}/chats/{proj_chat['id']}/continue/stream",
        headers=headers,
        json={'continuation_id': pause_ev['continuation_id'], 'action': 'continue'},
    )
    assert r_pcont.status_code == 200
    lines_2 = [json.loads(line) for line in r_pcont.text.splitlines() if line.strip()]
    assert any(ev['type'] == 'tool_step' for ev in lines_2)
    done_ev = next(ev for ev in lines_2 if ev['type'] == 'done')
    assert done_ev['assistant_turn']['content'] == 'HTTP continue succeeded.'
    assert verify_project_work_record(lib, project['id'])['valid'] is True


def test_step_cap_pause_journal_cleanup_and_linked_tool_redaction_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live-recorded journal durability and export redaction guarantees hold for research tool turns and step-cap pauses."""
    from book_library.assistant.project_chat import (
        PROJECT_CHAT_JOURNAL_DIRNAME,
        reconcile_project_chat_journal,
    )
    from book_library.work_records import (
        export_project_work_record,
        redact_project_entry,
    )

    lib, keychain, info = _setup_research_library(tmp_path)
    configure_tool_step_cap(lib, 1)
    project = lib.create_project(title='Journal And Redaction Project', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Journal step-cap chat')

    adapter = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=30, output_tokens=12),
                tool_calls=(
                    ToolCall(
                        id='jr_1',
                        name=TOOL_SEARCH_LIBRARY,
                        arguments={'query': 'harborwatch secret query'},
                    ),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=35, output_tokens=12),
                tool_calls=(
                    ToolCall(
                        id='jr_2',
                        name=TOOL_READ_PASSAGE,
                        arguments={'passage_id': info['local_passage_id']},
                    ),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Finished after continuing.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=45, output_tokens=18),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )

    # 1. Pausing at step cap leaves zero pending attempt journal files and survives reconciliation.
    paused = send_project_chat_message(
        lib,
        project['id'],
        pchat['id'],
        'Run two steps.',
        keychain=keychain,
        adapter=adapter,
    )
    assert paused['status'] == 'ask_to_continue'
    cont_id = paused['pending_continuation']['id']
    jdir = Path(lib.state) / PROJECT_CHAT_JOURNAL_DIRNAME
    leftover_journals = list(jdir.glob('*.json')) if jdir.exists() else []
    assert leftover_journals == []

    assert reconcile_project_chat_journal(lib, project['id']) == 0
    reloaded = get_project_chat(lib, project['id'], pchat['id'])
    assert reloaded['pending_continuation'] is not None
    assert reloaded['pending_continuation']['id'] == cont_id
    assert [t['role'] for t in reloaded['all_turns']] == ['user']

    # Even if a crash happened between saving chat_continuations and deleting attempt_*.json,
    # reconciliation sees the pending continuation and removes the stale attempt without writing interrupted.
    orig_req_id = reloaded['all_turns'][0]['request_id']
    jdir.mkdir(mode=0o700, exist_ok=True)
    stale_attempt = jdir / 'attempt_simulated_pause_crash.json'
    stale_attempt.write_text(
        json.dumps({
            'version': 1,
            'kind': 'pending_attempt',
            'attempt_kind': 'send',
            'project_id': project['id'],
            'chat_id': pchat['id'],
            'chat_title': 'Journal step-cap chat',
            'assistant_turn_id': 'turn_00000000000000000001',
            'parent_user_turn_id': reloaded['all_turns'][0]['id'],
            'regenerates_turn_id': None,
            'provider': 'openai',
            'requested_model': 'gpt-6.2-sol',
            'level': 'everyday',
            'request_id': orig_req_id,
            'request_fingerprint': 'fp_sim',
            'pinned_record_in_work_record': True,
            'created_at': '2026-01-01T00:00:00Z',
        }),
        encoding='utf-8',
    )
    assert reconcile_project_chat_journal(lib, project['id']) == 0
    assert not stale_attempt.exists()
    reloaded_after = get_project_chat(lib, project['id'], pchat['id'])
    assert reloaded_after['pending_continuation'] is not None
    assert [t['role'] for t in reloaded_after['all_turns']] == ['user']

    # Resume and finish cleanly.
    resumed = continue_project_chat(
        lib,
        project['id'],
        pchat['id'],
        cont_id,
        action='continue',
        keychain=keychain,
        adapter=adapter,
    )
    assert resumed['status'] == 'completed'
    assert resumed['assistant_turn']['content'] == 'Finished after continuing.'

    # 2. Redacting details.query on the linked agent_search entry suppresses it in assistant-chat exports too.
    entries = list(work_record_store(lib).entries(project['id']))
    search_entry = next(e for e in entries if e.entry_type == 'agent_search')
    query_val = str(search_entry.details['query'])
    assert 'harborwatch secret query' in query_val
    redact_project_entry(
        lib,
        project['id'],
        entry_id=search_entry.entry_id,
        field='details.query',
        start=0,
        end=len(query_val),
        reason='Hide private query term',
    )

    md_text = export_project_work_record(lib, project['id'], fmt='markdown')['content']
    html_text = export_project_work_record(lib, project['id'], fmt='html')['content']
    assert 'harborwatch secret query' not in md_text
    assert 'harborwatch secret query' not in html_text
    assert 'Redacted — see linked research tool entry' in md_text
    assert 'Redacted — see linked research tool entry' in html_text

    # 3. Redacting details.title on the linked agent_read entry suppresses pointer title metadata too.
    read_entry = next(e for e in entries if e.entry_type == 'agent_read')
    title_val = str(read_entry.details['title'])
    redact_project_entry(
        lib,
        project['id'],
        entry_id=read_entry.entry_id,
        field='details.title',
        start=0,
        end=len(title_val),
        reason='Hide local book title',
    )
    md_text_2 = export_project_work_record(lib, project['id'], fmt='markdown')['content']
    html_text_2 = export_project_work_record(lib, project['id'], fmt='html')['content']
    # Both the Project assistant chats section AND the tool/assistant timeline entries redact pointer titles
    # when a linked read entry's details.title is redacted (including agent_read's own details.passage_pointers).
    assert 'Source metadata redacted' in md_text_2
    assert 'Source metadata redacted' in html_text_2
    assert '"metadata_redacted": true' in md_text_2
    assert '&quot;metadata_redacted&quot;: true' in html_text_2
    assert '"kind": null' not in md_text_2
    md_chat_section = md_text_2.split(
        '## Project assistant chats (complete record, all branches)', 1
    )[1].split('## Linked agent conversations', 1)[0]
    assert title_val not in md_chat_section
    # Also verify agent_read's OWN timeline entry (including details.passage_pointers) redacts title_val!
    read_marker = f'### Entry {read_entry.seq}:'
    assert read_marker in md_text_2
    read_section = md_text_2.split(read_marker, 1)[1].split('\n### Entry ', 1)[0]
    assert title_val not in read_section
    assert '"metadata_redacted": true' in read_section
    assert verify_project_work_record(lib, project['id'])['valid'] is True


def test_short_excerpt_local_only_flip_and_require_local_only_fail_closed(
    tmp_path: Path,
) -> None:
    """Structured source-permission & require_local_only checks fail closed even for <6-word passages."""
    root = tmp_path / 'short_lib'
    root.mkdir()
    epub = root / 'Brief External Note' / 'short_ext.epub'
    _make_rich_epub(
        epub,
        title='Brief External Note',
        author='Clara Reed',
        chapters=[
            {'heading': 'Brief Note', 'page': '1', 'paragraphs': ['ShortToken only.']},
        ],
    )
    (root / '.catalog').mkdir(exist_ok=True)
    (root / '.catalog' / 'library.json').write_text(
        json.dumps(
            {
                'books': [
                    {
                        'title': 'Brief External Note',
                        'author': 'Clara Reed',
                        'folder': str(epub.parent),
                        'files': [{'path': str(epub), 'name': epub.name, 'format': 'epub'}],
                    }
                ]
            }
        ),
        encoding='utf-8',
    )
    lib = Library(root)
    lib.sync(semantic=False)
    short_work_id = lib.books()[0]['id']
    short_passage_id = lib.search('ShortToken', engine='exact')['direct'][0]['id']
    ai_permissions.set_work_permission(
        lib,
        short_work_id,
        permission='external_allowed',
        origin='user_choice',
        reason='Synthetic open test edition.',
        confirm_less_restrictive=True,
    )

    keychain = MemoryKeychainBackend()
    lib._assistant_keychain = keychain
    save_provider_key(lib, 'openai', 'sk-test-short', keychain=keychain)
    set_assistant_enabled(lib, True, keychain=keychain)
    accept_assistant_budget(lib, monthly_usd='10', timezone='UTC')
    configure_tool_step_cap(lib, 1)

    # 1. Private chat: read <6-word external_allowed passage, pause at step cap, flip to local_only -> fail closed.
    pchat = create_private_chat(lib, title='Short flip private')
    adapter = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=20, output_tokens=10),
                tool_calls=(
                    ToolCall(id='st1', name=TOOL_READ_PASSAGE, arguments={'passage_id': short_passage_id}),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=30, output_tokens=10),
                tool_calls=(
                    ToolCall(id='st2', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'ShortToken'}),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Should never be called after Local only flip.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=40, output_tokens=10),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    paused = send_private_chat_message(
        lib,
        pchat['id'],
        'Read the short passage then search.',
        keychain=keychain,
        adapter=adapter,
    )
    assert paused['status'] == 'ask_to_continue'
    cont_id = paused['pending_continuation']['id']
    calls_before_flip = len(adapter.received_requests)

    # Flip the short source to Local only while paused.
    ai_permissions.set_work_permission(
        lib,
        short_work_id,
        permission='local_only',
        origin='institutional_license',
        reason='Flipped to Local only during pause.',
    )
    with pytest.raises(PrivateChatConflictError) as exc_info:
        continue_private_chat(
            lib,
            pchat['id'],
            cont_id,
            action='continue',
            keychain=keychain,
            adapter=adapter,
        )
    assert exc_info.value.code == 'local_only_changed_during_pause'
    assert len(adapter.received_requests) == calls_before_flip

    # 2. Project chat: mid-loop project policy flips require_local_only=True after tool read -> fail closed before Round 1.
    ai_permissions.set_work_permission(
        lib,
        short_work_id,
        permission='external_allowed',
        origin='user_choice',
        reason='Restore external allowed for project test.',
        confirm_less_restrictive=True,
    )
    configure_tool_step_cap(lib, 4)
    project = lib.create_project(title='Require Local Only Flip Project', work_record_enabled=True)
    proj_chat = create_project_chat(lib, project['id'], title='Policy flip chat')

    orig_read = lib.read

    def _read_then_enable_require_local_only(*args: Any, **kwargs: Any) -> Any:
        res = orig_read(*args, **kwargs)
        lib.update_project(
            project['id'],
            ai_policy_restrictions={'require_local_only': True},
        )
        return res

    lib.read = _read_then_enable_require_local_only  # type: ignore[method-assign]
    proj_adapter = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=20, output_tokens=10),
                tool_calls=(
                    ToolCall(id='st_p1', name=TOOL_READ_PASSAGE, arguments={'passage_id': short_passage_id}),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Should never be dispatched after require_local_only.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=30, output_tokens=10),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    with pytest.raises(PrivateChatConflictError) as proj_exc:
        send_project_chat_message(
            lib,
            project['id'],
            proj_chat['id'],
            'Read the short note.',
            keychain=keychain,
            adapter=proj_adapter,
        )
    assert proj_exc.value.code == 'local_only_changed_during_pause'
    # Only Round 0 was dispatched; Round 1 was blocked before touching the provider.
    assert len(proj_adapter.received_requests) == 1
    assert 'ShortToken' not in _serialize_requests(proj_adapter.received_requests)


def test_forbid_all_ai_during_budget_reserve_does_not_deadlock_and_records_refusal(
    tmp_path: Path,
) -> None:
    """Activating forbid_all_ai inside AssistantBudget.reserve before_reserve never deadlocks writer(state_dir)."""
    import threading
    from book_library.assistant.budget import AssistantBudget

    lib, keychain, info = _setup_research_library(tmp_path)
    project = lib.create_project(title='No Deadlock Project', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Deadlock guard chat')

    class _FlipBeforeReserveBudget(AssistantBudget):
        def __init__(self, state_dir: Path, flip_on_call: int) -> None:
            super().__init__(state_dir)
            self._call_num = 0
            self._flip_on_call = flip_on_call

        def reserve(self, cfg: Any, selection: Any, request: Any, *, request_id: str, before_reserve: Any = None) -> Any:
            self._call_num += 1
            if self._call_num == self._flip_on_call:
                lib.update_project(project['id'], ai_policy_restrictions={'forbid_all_ai': True})
            return super().reserve(cfg, selection, request, request_id=request_id, before_reserve=before_reserve)

    # Case 1: forbid_all_ai activates right as Round 0 enters reserve() -> no deadlock, refusal appended.
    caught: list[BaseException] = []

    def _run_round0() -> None:
        try:
            send_project_chat_message(
                lib,
                project['id'],
                pchat['id'],
                'Check initial reserve lock.',
                keychain=keychain,
                adapter=_ScriptedToolProvider([], provider_id='openai', available_models={'gpt-6.2-sol'}),
                budget=_FlipBeforeReserveBudget(Path(lib.state), flip_on_call=1),
            )
        except BaseException as exc:
            caught.append(exc)

    t1 = threading.Thread(target=_run_round0, daemon=True)
    t1.start()
    t1.join(timeout=8.0)
    assert not t1.is_alive(), 'Deadlocked inside AssistantBudget.reserve before_reserve!'
    assert len(caught) == 1 and isinstance(caught[0], PrivateChatConflictError)
    assert caught[0].code == 'ai_policy_forbidden'
    entries_1 = list(work_record_store(lib).entries(project['id']))
    assert any(
        e.entry_type == 'agent_policy_refusal' and e.details.get('rule') == 'forbid_all_ai'
        for e in entries_1
    )

    # Case 2: forbid_all_ai activates inside Round 1 reserve() in run_research_tool_loop -> no deadlock.
    lib.update_project(project['id'], ai_policy_restrictions={'forbid_all_ai': False})
    pchat2 = create_project_chat(lib, project['id'], title='Deadlock guard round 1')
    caught2: list[BaseException] = []

    def _run_round1() -> None:
        try:
            send_project_chat_message(
                lib,
                project['id'],
                pchat2['id'],
                'Run search then check Round 1 lock.',
                keychain=keychain,
                adapter=_ScriptedToolProvider(
                    [
                        lambda req: CompletionResponse(
                            provider='openai',
                            model=req.model,
                            requested_model=req.model,
                            text='',
                            finish_reason='tool_calls',
                            usage=TokenUsage(input_tokens=20, output_tokens=10),
                            tool_calls=(
                                ToolCall(
                                    id='dl1',
                                    name=TOOL_SEARCH_LIBRARY,
                                    arguments={'query': 'watchkeeping'},
                                ),
                            ),
                        ),
                    ],
                    provider_id='openai',
                    available_models={'gpt-6.2-sol'},
                ),
                budget=_FlipBeforeReserveBudget(Path(lib.state), flip_on_call=2),
            )
        except BaseException as exc:
            caught2.append(exc)

    t2 = threading.Thread(target=_run_round1, daemon=True)
    t2.start()
    t2.join(timeout=8.0)
    assert not t2.is_alive(), 'Deadlocked inside run_research_tool_loop Round 1 reserve!'
    assert len(caught2) == 1 and isinstance(caught2[0], PrivateChatConflictError)
    assert caught2[0].code == 'ai_policy_forbidden'
    refusals = [
        e
        for e in work_record_store(lib).entries(project['id'])
        if e.entry_type == 'agent_policy_refusal' and e.details.get('rule') == 'forbid_all_ai'
    ]
    assert len(refusals) >= 2
    assert verify_project_work_record(lib, project['id'])['valid'] is True


def test_submission_bundle_dependent_redaction_and_export_pointer_schema(tmp_path: Path) -> None:
    """Standalone exports render persisted pointer fields cleanly, and submission bundles withhold
    dependent assistant turns in manifest.json without breaking verification."""
    import zipfile
    from book_library.work_record.bundle import verify_bundle_directory, verify_bundle_zip
    from book_library.work_records import export_project_submission_bundle

    lib, keychain, info = _setup_research_library(tmp_path)
    project = lib.create_project(title='Bundle Dependent Redaction Project', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Bundle redaction chat')

    adapter = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=30, output_tokens=15),
                tool_calls=(
                    ToolCall(
                        id='b1',
                        name=TOOL_SEARCH_LIBRARY,
                        arguments={'query': 'confidential-bundle-query-token'},
                    ),
                    ToolCall(
                        id='b2',
                        name=TOOL_LOOKUP_SCRIPTURE_PASSAGE,
                        arguments={'reference': 'Romans 8:28'},
                    ),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Reviewed library pointers.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=60, output_tokens=20),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    res = send_project_chat_message(
        lib,
        project['id'],
        pchat['id'],
        'Search and check Romans 8:28.',
        keychain=keychain,
        adapter=adapter,
    )
    assert res['status'] == 'completed'

    # Before redaction: standalone MD & HTML exports render real source_title, locator_display, and Scripture provenance.
    md_before = export_project_work_record(lib, project['id'], fmt='markdown')['content']
    html_before = export_project_work_record(lib, project['id'], fmt='html')['content']
    assert 'Civic Rhetoric' in md_before
    assert 'Civic Rhetoric' in html_before
    assert 'Inferred Scripture reference' in md_before
    assert 'Inferred Scripture reference' in html_before

    # Assistant turn details store only opaque references (no mirrored query, summary, title, or locator).
    entries = list(work_record_store(lib).entries(project['id']))
    search_entry = next(
        e for e in entries if e.entry_type == 'agent_search' and e.details.get('query') == 'confidential-bundle-query-token'
    )
    asst_entry = next(e for e in entries if e.entry_type == 'assistant_chat_assistant_turn')
    asst_raw_json = json.dumps(asst_entry.to_dict(), ensure_ascii=False)
    assert 'confidential-bundle-query-token' not in asst_raw_json
    assert 'Civic Rhetoric' not in asst_raw_json
    for tc_item in asst_entry.details.get('tool_calls') or []:
        assert 'summary' not in tc_item
        assert 'status_line' not in tc_item
    for ptr_item in asst_entry.details.get('passage_pointers') or []:
        assert 'source_title' not in ptr_item
        assert 'locator_display' not in ptr_item
        assert 'heading' not in ptr_item
        assert 'work_id' not in ptr_item

    # Redact details.query on the agent_search entry.
    red_res = redact_project_entry(
        lib,
        project['id'],
        entry_id=search_entry.entry_id,
        field='details.query',
        start=0,
        end=len('confidential-bundle-query-token'),
        reason='Hide private query from submission packet',
    )
    red_id = str(red_res.get('entry_id') or red_res.get('redaction_id') or '')
    assert red_id

    # Standalone exports suppress the redacted query while never leaking it via the assistant turn.
    md_after = export_project_work_record(lib, project['id'], fmt='markdown')['content']
    html_after = export_project_work_record(lib, project['id'], fmt='html')['content']
    assert 'confidential-bundle-query-token' not in md_after
    assert 'confidential-bundle-query-token' not in html_after

    # Build submission bundle ZIP and verify zero plaintext leakage across ALL files (including manifest.json).
    bundle_zip = tmp_path / 'packet.zip'
    bundle_export = export_project_submission_bundle(lib, project['id'], fmt='zip')
    bundle_zip.write_bytes(bundle_export['zip_bytes'])
    with zipfile.ZipFile(bundle_zip, 'r') as zf:
        for name in zf.namelist():
            raw = zf.read(name).decode('utf-8', errors='replace')
            assert 'confidential-bundle-query-token' not in raw, f'Redacted query leaked into {name}'
        manifest_name = next(n for n in zf.namelist() if n.endswith('/manifest.json') or n == 'manifest.json')
        manifest = json.loads(zf.read(manifest_name).decode('utf-8'))

    search_m_item = next(item for item in manifest['chain']['entries'] if item['entry_id'] == search_entry.entry_id)
    assert search_m_item['redacted'] is True
    assert 'entry' not in search_m_item
    assert search_m_item['redaction_ids'] == [red_id]

    asst_m_item = next(item for item in manifest['chain']['entries'] if item['entry_id'] == asst_entry.entry_id)
    assert asst_m_item['redacted'] is False
    assert 'entry' in asst_m_item
    assert 'dependent_on_entry_ids' not in asst_m_item

    verified = verify_bundle_zip(bundle_zip)
    assert verified['valid'] is True
    assert verified['status'] == 'valid'
    assert len(verified['redacted_gaps']) == 1

    # Tamper: omitting ANY unredacted entry (assistant turn OR an unrelated user turn) by attaching an
    # unsigned dependent_on_entry_ids pointing at the real earlier redacted entry MUST fail verification.
    user_entry = next(e for e in entries if e.entry_type == 'assistant_chat_user_turn')
    for target_entry in (asst_entry, user_entry):
        tampered_dir = tmp_path / f'tampered_{target_entry.entry_id}'
        with zipfile.ZipFile(bundle_zip, 'r') as zf:
            zf.extractall(tampered_dir)
        bundle_root = tampered_dir if (tampered_dir / 'manifest.json').exists() else next(tampered_dir.iterdir())
        m_path = bundle_root / 'manifest.json'
        m_forged = json.loads(m_path.read_text(encoding='utf-8'))
        for idx_i, item in enumerate(m_forged['chain']['entries']):
            if item['entry_id'] == target_entry.entry_id:
                m_forged['chain']['entries'][idx_i] = {
                    'seq': target_entry.seq,
                    'entry_id': target_entry.entry_id,
                    'redacted': True,
                    'prev_hash': target_entry.prev_hash,
                    'content_hash': target_entry.content_hash,
                    'redaction_notice': manifest['redaction_notice_label'],
                    'redaction_ids': [red_id],
                    'dependent_on_entry_ids': [search_entry.entry_id],
                }
        m_forged['redacted_entry_count'] = sum(
            1 for item in m_forged['chain']['entries'] if item.get('redacted') is True
        )
        m_path.write_text(json.dumps(m_forged, indent=2), encoding='utf-8')
        res_forged = verify_bundle_directory(bundle_root)
        assert res_forged['valid'] is False
        assert any(iss['code'] == 'unjustified_redaction_gap' for iss in res_forged['issues'])


def test_single_use_continuation_id_and_receipt_replay(tmp_path: Path) -> None:
    """Continuing a paused turn mints a fresh continuation_id on re-pause, rejects stale IDs with 404,
    and idempotently replays same-request_id retries without extra provider calls."""
    from book_library.assistant.chat import PrivateChatNotFoundError

    lib, keychain, _info = _setup_research_library(tmp_path)
    configure_tool_step_cap(lib, 1)

    def _make_three_step_adapter() -> _ScriptedToolProvider:
        return _ScriptedToolProvider(
            [
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='',
                    finish_reason='tool_calls',
                    usage=TokenUsage(input_tokens=20, output_tokens=10),
                    tool_calls=(ToolCall(id='su1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),),
                ),
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='',
                    finish_reason='tool_calls',
                    usage=TokenUsage(input_tokens=25, output_tokens=10),
                    tool_calls=(ToolCall(id='su2', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'deliberation'}),),
                ),
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='',
                    finish_reason='tool_calls',
                    usage=TokenUsage(input_tokens=30, output_tokens=10),
                    tool_calls=(
                        ToolCall(id='su3', name=TOOL_LOOKUP_SCRIPTURE_PASSAGE, arguments={'reference': 'Psalm 23:1'}),
                    ),
                ),
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='All three steps completed.',
                    finish_reason='stop',
                    usage=TokenUsage(input_tokens=40, output_tokens=15),
                ),
            ],
            provider_id='openai',
            available_models={'gpt-6.2-sol'},
        )

    # 1. Private chat
    pchat = create_private_chat(lib, title='Single use private')
    ad_priv = _make_three_step_adapter()
    p1 = send_private_chat_message(lib, pchat['id'], 'Three steps please.', keychain=keychain, adapter=ad_priv)
    assert p1['status'] == 'ask_to_continue'
    cid1 = p1['pending_continuation']['id']

    p2 = continue_private_chat(
        lib,
        pchat['id'],
        cid1,
        action='continue',
        request_id='req_cont_priv_1',
        keychain=keychain,
        adapter=ad_priv,
    )
    assert p2['status'] == 'ask_to_continue'
    cid2 = p2['pending_continuation']['id']
    assert cid2 != cid1
    calls_after_p2 = len(ad_priv.received_requests)

    # Replaying stale cid1 with a new request_id fails 404 with zero provider calls.
    with pytest.raises(PrivateChatNotFoundError):
        continue_private_chat(
            lib,
            pchat['id'],
            cid1,
            action='continue',
            request_id='req_cont_priv_stale',
            keychain=keychain,
            adapter=ad_priv,
        )
    assert len(ad_priv.received_requests) == calls_after_p2

    # Replaying cid1 with the SAME request_id replays ask_to_continue with cid2 and zero extra provider calls.
    p2_replay = continue_private_chat(
        lib,
        pchat['id'],
        cid1,
        action='continue',
        request_id='req_cont_priv_1',
        keychain=keychain,
        adapter=ad_priv,
    )
    assert p2_replay['status'] == 'ask_to_continue'
    assert p2_replay['pending_continuation']['id'] == cid2
    assert len(ad_priv.received_requests) == calls_after_p2

    # Replaying cid1 with SAME request_id but DIFFERENT action raises conflict.
    with pytest.raises(PrivateChatConflictError) as conflict_exc:
        continue_private_chat(
            lib,
            pchat['id'],
            cid1,
            action='stop',
            request_id='req_cont_priv_1',
            keychain=keychain,
            adapter=ad_priv,
        )
    assert conflict_exc.value.code == 'continue_request_conflict'

    # Continuing with fresh cid2 completes cleanly.
    p3 = continue_private_chat(
        lib,
        pchat['id'],
        cid2,
        action='continue',
        request_id='req_cont_priv_2',
        keychain=keychain,
        adapter=ad_priv,
    )
    assert p3['status'] == 'completed'
    assert p3['assistant_turn']['content'] == 'All three steps completed.'

    # 2. Project chat
    project = lib.create_project(title='Single Use Continuation Project', work_record_enabled=True)
    proj_chat = create_project_chat(lib, project['id'], title='Single use project')
    ad_proj = _make_three_step_adapter()
    pr1 = send_project_chat_message(
        lib, project['id'], proj_chat['id'], 'Three steps please.', keychain=keychain, adapter=ad_proj
    )
    pcid1 = pr1['pending_continuation']['id']
    pr2 = continue_project_chat(
        lib,
        project['id'],
        proj_chat['id'],
        pcid1,
        action='continue',
        request_id='req_cont_proj_1',
        keychain=keychain,
        adapter=ad_proj,
    )
    assert pr2['status'] == 'ask_to_continue'
    pcid2 = pr2['pending_continuation']['id']
    assert pcid2 != pcid1
    proj_calls = len(ad_proj.received_requests)

    with pytest.raises(PrivateChatNotFoundError):
        continue_project_chat(
            lib,
            project['id'],
            proj_chat['id'],
            pcid1,
            action='continue',
            request_id='req_cont_proj_stale',
            keychain=keychain,
            adapter=ad_proj,
        )
    assert len(ad_proj.received_requests) == proj_calls

    pr2_replay = continue_project_chat(
        lib,
        project['id'],
        proj_chat['id'],
        pcid1,
        action='continue',
        request_id='req_cont_proj_1',
        keychain=keychain,
        adapter=ad_proj,
    )
    assert pr2_replay['status'] == 'ask_to_continue'
    assert pr2_replay['pending_continuation']['id'] == pcid2
    assert len(ad_proj.received_requests) == proj_calls


def test_resumed_continuation_provider_error_persists_failed_turn_and_clears_state(
    tmp_path: Path,
) -> None:
    """When a resumed continuation hits a ProviderError after running a tool, it persists a terminal
    failed turn with accumulated tool calls/settlement and clears chat_continuations."""
    from book_library.assistant.provider import ProviderTimeoutError

    lib, keychain, _info = _setup_research_library(tmp_path)
    configure_tool_step_cap(lib, 1)

    def _raise_timeout(_req: CompletionRequest) -> CompletionResponse:
        raise ProviderTimeoutError(
            'Timed out waiting for model reply.',
            provider='openai',
            uncertain_cost=True,
        )

    def _make_timeout_adapter() -> _ScriptedToolProvider:
        return _ScriptedToolProvider(
            [
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='',
                    finish_reason='tool_calls',
                    usage=TokenUsage(input_tokens=20, output_tokens=10),
                    tool_calls=(ToolCall(id='te1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),),
                ),
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='',
                    finish_reason='tool_calls',
                    usage=TokenUsage(input_tokens=25, output_tokens=10),
                    tool_calls=(ToolCall(id='te2', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'deliberation'}),),
                ),
                _raise_timeout,
            ],
            provider_id='openai',
            available_models={'gpt-6.2-sol'},
        )

    # Project chat
    project = lib.create_project(title='Continue Failure Project', work_record_enabled=True)
    proj_chat = create_project_chat(lib, project['id'], title='Continue failure chat')
    ad_proj = _make_timeout_adapter()
    paused = send_project_chat_message(
        lib, project['id'], proj_chat['id'], 'Search twice.', keychain=keychain, adapter=ad_proj
    )
    cid = paused['pending_continuation']['id']
    with pytest.raises(ProviderTimeoutError) as err_info:
        continue_project_chat(
            lib,
            project['id'],
            proj_chat['id'],
            cid,
            action='continue',
            request_id='req_fail_proj',
            keychain=keychain,
            adapter=ad_proj,
        )
    assert getattr(err_info.value, 'recorded_assistant_turn', None) is not None
    reloaded = get_project_chat(lib, project['id'], proj_chat['id'])
    assert reloaded['pending_continuation'] is None
    asst_turn = next(t for t in reloaded['all_turns'] if t['role'] == 'assistant')
    assert asst_turn['status'] == 'failed'
    assert len(asst_turn['tool_calls']) == 2
    assert asst_turn['cost_basis'] == 'uncertain_timeout'
    assert verify_project_work_record(lib, project['id'])['valid'] is True

    # Retrying with same request_id returns deterministic continue_already_failed conflict, never duplicates tools.
    with pytest.raises(PrivateChatConflictError) as replay_err:
        continue_project_chat(
            lib,
            project['id'],
            proj_chat['id'],
            cid,
            action='continue',
            request_id='req_fail_proj',
            keychain=keychain,
            adapter=ad_proj,
        )
    assert replay_err.value.code == 'continue_already_failed'

    # Private chat
    pchat = create_private_chat(lib, title='Continue failure private')
    ad_priv = _make_timeout_adapter()
    paused_priv = send_private_chat_message(
        lib, pchat['id'], 'Search twice.', keychain=keychain, adapter=ad_priv
    )
    cid_priv = paused_priv['pending_continuation']['id']
    with pytest.raises(ProviderTimeoutError) as err_priv:
        continue_private_chat(
            lib,
            pchat['id'],
            cid_priv,
            action='continue',
            request_id='req_fail_priv',
            keychain=keychain,
            adapter=ad_priv,
        )
    assert getattr(err_priv.value, 'recorded_assistant_turn', None) is not None
    reloaded_priv = get_private_chat(lib, pchat['id'])
    assert reloaded_priv['pending_continuation'] is None
    assert len(reloaded_priv['turns']) == 2
    assert reloaded_priv['turns'][1]['status'] == 'error'
    assert len(reloaded_priv['turns'][1]['tool_calls']) == 2


def test_mid_loop_budget_exceeded_saves_resumable_continuation(tmp_path: Path) -> None:
    """When Round 1 exceeds budget after Round 0 already settled, a resumable continuation is saved
    so raising the monthly limit resumes at Round 1 without re-running Round 0."""
    from book_library.assistant.budget import AssistantBudget, AssistantBudgetExceededError

    lib, keychain, _info = _setup_research_library(tmp_path)

    class _ExceedOnRoundTwoBudget(AssistantBudget):
        def __init__(self, state_dir: Path) -> None:
            super().__init__(state_dir)
            self.calls = 0

        def reserve(self, cfg: Any, selection: Any, request: Any, *, request_id: str, before_reserve: Any = None) -> Any:
            self.calls += 1
            if self.calls == 2:
                raise AssistantBudgetExceededError(
                    'Monthly assistant budget limit reached.',
                    period='2026-12',
                    limit_usd='0.01',
                    spent_or_reserved_usd='0.01',
                    remaining_usd='0.00',
                    required_usd='0.05',
                    suggested_raise_usd='0.10',
                )
            return super().reserve(cfg, selection, request, request_id=request_id, before_reserve=before_reserve)

    # 1. Private chat
    pchat = create_private_chat(lib, title='Budget pause private')
    ad_priv = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=20, output_tokens=10),
                tool_calls=(ToolCall(id='bg1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Resumed after raising budget limit.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=35, output_tokens=15),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    with pytest.raises(AssistantBudgetExceededError) as exc_priv:
        send_private_chat_message(
            lib,
            pchat['id'],
            'Search then reply.',
            keychain=keychain,
            adapter=ad_priv,
            budget=_ExceedOnRoundTwoBudget(Path(lib.state)),
        )
    pending_priv = getattr(exc_priv.value, 'pending_continuation', None)
    assert pending_priv is not None
    assert len(ad_priv.received_requests) == 1

    # Resume with normal (raised) budget -> completes at Round 1 without re-running Round 0.
    resumed_priv = continue_private_chat(
        lib,
        pchat['id'],
        pending_priv['id'],
        action='continue',
        keychain=keychain,
        adapter=ad_priv,
    )
    assert resumed_priv['status'] == 'completed'
    assert resumed_priv['assistant_turn']['content'] == 'Resumed after raising budget limit.'
    assert len(ad_priv.received_requests) == 2

    # 2. Project chat
    project = lib.create_project(title='Budget Pause Project', work_record_enabled=True)
    proj_chat = create_project_chat(lib, project['id'], title='Budget pause project')
    ad_proj = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=20, output_tokens=10),
                tool_calls=(ToolCall(id='bg2', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Project chat resumed after raising budget.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=35, output_tokens=15),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    with pytest.raises(AssistantBudgetExceededError) as exc_proj:
        send_project_chat_message(
            lib,
            project['id'],
            proj_chat['id'],
            'Search then reply in project.',
            keychain=keychain,
            adapter=ad_proj,
            budget=_ExceedOnRoundTwoBudget(Path(lib.state)),
        )
    pending_proj = getattr(exc_proj.value, 'pending_continuation', None)
    assert pending_proj is not None
    assert len(ad_proj.received_requests) == 1

    resumed_proj = continue_project_chat(
        lib,
        project['id'],
        proj_chat['id'],
        pending_proj['id'],
        action='continue',
        keychain=keychain,
        adapter=ad_proj,
    )
    assert resumed_proj['status'] == 'completed'
    assert resumed_proj['assistant_turn']['content'] == 'Project chat resumed after raising budget.'
    assert len(ad_proj.received_requests) == 2
    assert verify_project_work_record(lib, project['id'])['valid'] is True


def test_claude_streaming_truncated_tool_json_waits_for_final_usage() -> None:
    """ClaudeAdapter.stream_complete defers tool_use JSON parsing until after message_delta so
    max_tokens-truncated tool JSON returns finish_reason='length' with complete final usage."""
    from book_library.assistant.provider import ProviderResponseError

    req = CompletionRequest(
        model='claude-sonnet-4-6',
        messages=(ChatMessage(role='user', content='Search'),),
        tools=LIBRARY_RESEARCH_TOOL_DEFINITIONS,
        max_output_tokens=64,
    )
    truncated_sse = (
        'event: message_start\n'
        'data: {"type":"message_start","message":{"model":"claude-sonnet-4-6","usage":{"input_tokens":120,"output_tokens":1}}}\n\n'
        'event: content_block_start\n'
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_cut","name":"search_library","input":{}}}\n\n'
        'event: content_block_delta\n'
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"query\\": \\"cut off"}}\n\n'
        'event: content_block_stop\n'
        'data: {"type":"content_block_stop","index":0}\n\n'
        'event: message_delta\n'
        'data: {"type":"message_delta","delta":{"stop_reason":"max_tokens"},"usage":{"output_tokens":64}}\n\n'
        'event: message_stop\n'
        'data: {"type":"message_stop"}\n\n'
    )
    ad_trunc = ClaudeAdapter(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=truncated_sse)
        )
    )
    res = ad_trunc.stream_complete(req, api_key='sk-ant-fake', on_delta=lambda _: None, cancel_event=None)
    assert res.finish_reason == 'length'
    assert res.tool_calls == ()
    assert res.usage.input_tokens == 120
    assert res.usage.output_tokens == 64
    assert res.usage.complete is True

    # Non-truncated malformed JSON still fails with ProviderResponseError carrying final usage.
    malformed_sse = truncated_sse.replace('"stop_reason":"max_tokens"', '"stop_reason":"tool_use"')
    ad_bad = ClaudeAdapter(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, headers={'content-type': 'text/event-stream'}, text=malformed_sse)
        )
    )
    with pytest.raises(ProviderResponseError) as bad_exc:
        ad_bad.stream_complete(req, api_key='sk-ant-fake', on_delta=lambda _: None, cancel_event=None)
    assert bad_exc.value.uncertain_cost is False
    assert bad_exc.value.usage is not None
    assert bad_exc.value.usage.output_tokens == 64


def test_batch_pointer_resolution_builds_work_index_once_and_prioritizes_cited_handles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Batch pointer resolution builds WorkBodyIndex once per work_id, and reply-cited pointers beyond
    the 60-item display cap displace uncited pointers cleanly."""
    from book_library import passage_pointers as pp_mod
    from book_library.assistant.research_tools import resolve_turn_passage_pointers

    root = tmp_path / 'batch_lib'
    root.mkdir()
    epub = root / 'Multi Chapter Book' / 'multi_ch.epub'
    _make_rich_epub(
        epub,
        title='Multi Chapter Book',
        author='Mira Vance',
        chapters=[
            {
                'heading': f'Chapter {i}',
                'page': str(i),
                'paragraphs': [f'Chapter {i} text about watchkeeping topic {i}.'],
            }
            for i in range(1, 6)
        ],
    )
    (root / '.catalog').mkdir(exist_ok=True)
    (root / '.catalog' / 'library.json').write_text(
        json.dumps(
            {
                'books': [
                    {
                        'title': 'Multi Chapter Book',
                        'author': 'Mira Vance',
                        'folder': str(epub.parent),
                        'files': [{'path': str(epub), 'name': epub.name, 'format': 'epub'}],
                    }
                ]
            }
        ),
        encoding='utf-8',
    )
    lib = Library(root)
    lib.sync(semantic=False)
    work_id = lib.books()[0]['id']
    with lib._db() as db:
        passage_ids = [
            str(r['id'])
            for r in db.execute('SELECT id FROM passages WHERE work_id = ? ORDER BY id', (work_id,)).fetchall()
        ]
    assert len(passage_ids) >= 5

    targets = [
        pp_mod.build_pointer_target(scope='passage', work_id=work_id, target_id=pid)
        for pid in passage_ids[:5]
    ]
    pp_mod.persist_pointer_targets(lib, targets)
    raw_items = [
        {'handle': t['handle'], 'scope': 'passage', 'work_id': work_id, 'source_title': 'Multi Chapter Book'}
        for t in targets
    ]

    build_calls: list[str] = []
    orig_build = pp_mod.build_work_body_index

    def _counting_build(*args: Any, **kwargs: Any) -> Any:
        build_calls.append(str(args[1] if len(args) > 1 else kwargs.get('work_id')))
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(pp_mod, 'build_work_body_index', _counting_build)
    resolved = resolve_turn_passage_pointers(lib, raw_items, reply_text=f"See [{targets[0]['handle']}].")
    assert len(resolved) == 5
    assert len(build_calls) == 1

    # Reply-cited handle #65 beyond MAX_RECORDED_POINTERS_PER_TURN (60) is prioritized and included.
    cited_handle = targets[0]['handle']
    synthetic_65 = [
        {
            'handle': f'pp_{i:024x}',
            'scope': 'passage',
            'work_id': work_id,
            'source_title': f'Uncited {i}',
            'pointer_only': True,
        }
        for i in range(1, 65)
    ] + [
        {
            'handle': cited_handle,
            'scope': 'passage',
            'work_id': work_id,
            'source_title': 'Multi Chapter Book',
            'pointer_only': True,
        }
    ]
    resolved_capped = resolve_turn_passage_pointers(
        lib,
        synthetic_65,
        reply_text=f'Check [{cited_handle}] first.',
    )
    assert len(resolved_capped) == 60
    assert resolved_capped[0]['handle'] == cited_handle
    assert resolved_capped[0]['referenced_in_reply'] is True


def test_finish_now_tool_choice_none_and_rejects_tool_calls_with_preamble(tmp_path: Path) -> None:
    """All three provider adapters serialize tool_choice='none', and finish_now rejects tool calls even
    when accompanied by preamble prose."""
    from book_library.assistant.provider import ProviderResponseError

    seen_bodies: dict[str, dict[str, Any]] = {}

    def _capture_openai(req: httpx.Request) -> httpx.Response:
        seen_bodies['openai'] = json.loads(req.content.decode('utf-8'))
        return httpx.Response(
            200,
            json={
                'id': 'resp_1',
                'model': 'gpt-6.2-sol',
                'status': 'completed',
                'output': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Done.'}]}],
                'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15},
            },
        )

    def _capture_claude(req: httpx.Request) -> httpx.Response:
        seen_bodies['claude'] = json.loads(req.content.decode('utf-8'))
        return httpx.Response(
            200,
            json={
                'id': 'msg_1',
                'model': 'claude-sonnet-4-6',
                'stop_reason': 'end_turn',
                'content': [{'type': 'text', 'text': 'Done.'}],
                'usage': {'input_tokens': 10, 'output_tokens': 5},
            },
        )

    def _capture_gemini(req: httpx.Request) -> httpx.Response:
        seen_bodies['gemini'] = json.loads(req.content.decode('utf-8'))
        return httpx.Response(
            200,
            json={
                'candidates': [{'content': {'role': 'model', 'parts': [{'text': 'Done.'}]}, 'finishReason': 'STOP'}],
                'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 5, 'totalTokenCount': 15},
            },
        )

    req_none = CompletionRequest(
        model='gpt-6.2-sol',
        messages=(ChatMessage(role='user', content='Finish now.'),),
        tools=LIBRARY_RESEARCH_TOOL_DEFINITIONS,
        tool_choice='none',
        max_output_tokens=64,
    )
    OpenAIAdapter(transport=httpx.MockTransport(_capture_openai)).complete(req_none, api_key='sk-fake')
    ClaudeAdapter(transport=httpx.MockTransport(_capture_claude)).complete(
        CompletionRequest(
            model='claude-sonnet-4-6',
            messages=req_none.messages,
            tools=req_none.tools,
            tool_choice='none',
            max_output_tokens=64,
        ),
        api_key='sk-ant-fake',
    )
    GeminiAdapter(transport=httpx.MockTransport(_capture_gemini)).complete(
        CompletionRequest(
            model='gemini-4-hydrogen',
            messages=req_none.messages,
            tools=req_none.tools,
            tool_choice='none',
            max_output_tokens=64,
        ),
        api_key='gm-fake',
    )
    assert seen_bodies['openai']['tool_choice'] == 'none'
    assert seen_bodies['claude']['tool_choice'] == {'type': 'none'}
    assert seen_bodies['gemini']['toolConfig'] == {'functionCallingConfig': {'mode': 'NONE'}}

    # End-to-end finish_now sends tool_choice='none' and rejects tool_calls even with preamble text.
    lib, keychain, _info = _setup_research_library(tmp_path)
    configure_tool_step_cap(lib, 1)
    pchat = create_private_chat(lib, title='Finish now guard')
    adapter = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=20, output_tokens=10),
                tool_calls=(ToolCall(id='fn1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=25, output_tokens=10),
                tool_calls=(ToolCall(id='fn2', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'deliberation'}),),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Let me run one more search first...',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=30, output_tokens=15),
                tool_calls=(ToolCall(id='fn3', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'extra'}),),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    paused = send_private_chat_message(lib, pchat['id'], 'Search twice.', keychain=keychain, adapter=adapter)
    cid = paused['pending_continuation']['id']
    with pytest.raises(ProviderResponseError):
        continue_private_chat(lib, pchat['id'], cid, action='finish_now', keychain=keychain, adapter=adapter)
    assert adapter.received_requests[-1].tool_choice == 'none'
    reloaded = get_private_chat(lib, pchat['id'])
    assert reloaded['pending_continuation'] is None
    assert reloaded['turns'][-1]['status'] == 'error'


def test_stopped_private_continuation_restores_withheld_and_project_followup_resolves_prior_pointer(
    tmp_path: Path,
) -> None:
    """Stopped private continuations restore withheld quotations locally, and project chat follow-up
    turns resolve prior-turn [pp_...] handles even without executing new tools."""
    import threading

    lib, keychain, info = _setup_research_library(tmp_path)
    configure_tool_step_cap(lib, 1)

    # 1. Stopped private continuation restores withheld placeholder locally in content only.
    pchat = create_private_chat(lib, title='Restore stopped private')
    cancel_ev = threading.Event()
    local_quote = f'Pilots remember the {LOCAL_CANARY} whenever autumn fog settles over the pier.'

    class _CancelOnFinalStream(_ScriptedToolProvider):
        def stream_complete(self, request: CompletionRequest, *, api_key: str, on_delta: Any, cancel_event: Any) -> CompletionResponse:
            if len(self.received_requests) == 2:
                self.received_requests.append(request)
                on_delta('Partial answer referencing [Quotation 1, kept on this computer].')
                cancel_ev.set()
                from book_library.assistant.chat import ChatRequestCancelledError

                raise ChatRequestCancelledError(
                    'Stopped by user.',
                    dispatched=True,
                    partial_text='Partial answer referencing [Quotation 1, kept on this computer].',
                )
            return super().stream_complete(request, api_key=api_key, on_delta=on_delta, cancel_event=cancel_event)

    ad_restore = _CancelOnFinalStream(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=20, output_tokens=10),
                tool_calls=(ToolCall(id='rs1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=25, output_tokens=10),
                tool_calls=(ToolCall(id='rs2', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'deliberation'}),),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    paused = send_private_chat_message(
        lib,
        pchat['id'],
        f'Comment on this phrase: "{local_quote}" please.',
        outgoing_decision='withhold',
        keychain=keychain,
        adapter=ad_restore,
    )
    assert paused['status'] == 'ask_to_continue'
    cid = paused['pending_continuation']['id']
    events = list(
        stream_continue_private_chat(
            lib,
            pchat['id'],
            cid,
            action='finish_now',
            stream=True,
            keychain=keychain,
            adapter=ad_restore,
            cancel_event=cancel_ev,
        )
    )
    stopped_ev = next(ev for ev in events if ev['type'] == 'stopped')
    assert LOCAL_CANARY in stopped_ev['assistant_turn']['content']
    assert '[Quotation 1, kept on this computer]' not in stopped_ev['assistant_turn']['content']

    # 2. Project chat follow-up turn cites an earlier turn's [pp_...] with zero new tools -> resolves pointer.
    configure_tool_step_cap(lib, 4)
    project = lib.create_project(title='Followup Pointer Project', work_record_enabled=True)
    proj_chat = create_project_chat(lib, project['id'], title='Followup pointer chat')
    captured_handle: list[str] = []

    def _turn1_reply(req: CompletionRequest) -> CompletionResponse:
        tool_msg = next(m for m in reversed(req.messages) if m.role == 'tool')
        payload = json.loads(tool_msg.content)
        h = payload['direct'][0]['passage_pointer']['handle']
        captured_handle.append(h)
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text=f'Found pointer [{h}].',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=40, output_tokens=15),
        )

    ad_follow = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=20, output_tokens=10),
                tool_calls=(ToolCall(id='fp1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),),
            ),
            _turn1_reply,
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text=f'Re-citing [{captured_handle[0]}] without calling any tools.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=50, output_tokens=15),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    t1 = send_project_chat_message(
        lib, project['id'], proj_chat['id'], 'Find watchkeeping.', keychain=keychain, adapter=ad_follow
    )
    assert t1['status'] == 'completed'
    t2 = send_project_chat_message(
        lib, project['id'], proj_chat['id'], 'Cite that same passage again.', keychain=keychain, adapter=ad_follow
    )
    assert t2['status'] == 'completed'
    loaded_proj = get_project_chat(lib, project['id'], proj_chat['id'])
    asst_turns = [t for t in loaded_proj['turns'] if t['role'] == 'assistant']
    assert len(asst_turns) == 2
    assert asst_turns[1]['tool_calls'] == []
    assert any(
        p['handle'] == captured_handle[0] and p['referenced_in_reply'] is True
        for p in asst_turns[1]['passage_pointers']
    )


def test_stop_preserves_uncertain_cost_basis_and_gemini_deep_text_part_depth(tmp_path: Path) -> None:
    """Stopping a continuation preserves worst-case uncertain_error cost basis, and GeminiAdapter
    wraps deeply nested text-part JSON depth errors into ProviderResponseError."""
    from book_library.assistant.research_tools import _combine_cost_basis
    from book_library.assistant.provider import ProviderResponseError

    assert _combine_cost_basis(['actual', 'uncertain_error']) == 'uncertain_error'
    assert _combine_cost_basis(['uncertain_error', 'actual']) == 'uncertain_error'
    assert _combine_cost_basis(['actual', 'actual']) == 'actual'

    # Deeply nested part object on Gemini SSE text branch raises ProviderResponseError (not raw ValueError).
    deep_obj: dict[str, Any] = {'a': 1}
    for _ in range(90):
        deep_obj = {'nested': deep_obj}
    sse_payload = json.dumps({
        'candidates': [
            {
                'content': {
                    'role': 'model',
                    'parts': [{'text': 'hello', 'extra': deep_obj}],
                },
                'finishReason': 'STOP',
            }
        ],
        'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 5, 'totalTokenCount': 15},
    })
    gm_ad = GeminiAdapter(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                headers={'content-type': 'text/event-stream'},
                text=f'data: {sse_payload}\n\n',
            )
        )
    )
    with pytest.raises(ProviderResponseError):
        gm_ad.stream_complete(
            CompletionRequest(
                model='gemini-4-hydrogen',
                messages=(ChatMessage(role='user', content='hi'),),
                max_output_tokens=64,
            ),
            api_key='gm-fake',
            on_delta=lambda _: None,
            cancel_event=None,
        )


def test_project_chat_combines_library_research_tools_and_activity_rule_declines(
    tmp_path: Path,
) -> None:
    """Combined regression: project chat v3 supplies both pointer-only library tools and
    record_activity_rule_decline, persists both tool_calls/passage_pointers and policy_declines
    into the verified work record and exports, and never leaks Local only wording."""
    from book_library.assistant.chat_policy import DECLINE_ACTIVITY_TOOL_NAME
    from book_library.assistant.instructions import (
        PROJECT_BASE_INSTRUCTIONS_V1_VERSION,
        PROJECT_BASE_INSTRUCTIONS_V2_VERSION,
        PROJECT_BASE_INSTRUCTIONS_V3_VERSION,
        get_base_instructions,
    )

    assert PROJECT_BASE_INSTRUCTIONS_VERSION == 'reading-room-project-v4'
    assert get_base_instructions(PROJECT_BASE_INSTRUCTIONS_V3_VERSION)[0] == 'reading-room-project-v3'
    assert get_base_instructions(PROJECT_BASE_INSTRUCTIONS_V2_VERSION)[0] == 'reading-room-project-v2'
    assert get_base_instructions(PROJECT_BASE_INSTRUCTIONS_V1_VERSION)[0] == 'reading-room-project-v1'

    lib, keychain, _info = _setup_research_library(tmp_path)
    syllabus_text = 'AI may help locate sources, but outlining and drafting essay text are not allowed.'
    course = lib.create_course(
        title='Combined Seminar 401',
        term='Spring 2027',
        syllabus_ai_statement=syllabus_text,
        ai_activity_rules={
            'brainstorming_and_qa': True,
            'outlining': False,
            'draft_feedback': True,
            'writing_paper_text': False,
        },
    )
    project = lib.create_project(
        title='Combined Research & Rules Study',
        course_id=course['id'],
        work_record_enabled=True,
    )
    pchat = create_project_chat(lib, project['id'], title='Combined tool + decline chat')
    captured_handle: list[str] = []

    def _round_0(req: CompletionRequest) -> CompletionResponse:
        tool_names = [t.name for t in req.tools]
        assert TOOL_SEARCH_LIBRARY in tool_names
        assert DECLINE_ACTIVITY_TOOL_NAME in tool_names
        assert syllabus_text in (req.system_prompt or '')
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=180, output_tokens=30),
            tool_calls=(
                ToolCall(
                    id='comb_search_1',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'watchkeeping'},
                ),
                ToolCall(
                    id='comb_decline_1',
                    name=DECLINE_ACTIVITY_TOOL_NAME,
                    arguments={
                        'rule': 'outlining',
                        'reason': 'The author requested an outline, which is disallowed by course policy.',
                        'offered_alternative': 'Locate relevant watchkeeping passages to review yourself.',
                        'quoted_syllabus_statement': True,
                    },
                ),
            ),
        )

    def _round_1(req: CompletionRequest) -> CompletionResponse:
        search_msg = next(m for m in req.messages if m.role == 'tool' and m.tool_name == TOOL_SEARCH_LIBRARY)
        payload = json.loads(search_msg.content)
        handle = payload['direct'][0]['passage_pointer']['handle']
        captured_handle.append(handle)
        assert LOCAL_CANARY not in _serialize_requests([req])
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text=(
                f'I cannot create an outline under your course rules. Your syllabus states: "{syllabus_text}" '
                f'Instead, you can read the relevant watchkeeping discussion in [{handle}].'
            ),
            finish_reason='stop',
            usage=TokenUsage(input_tokens=260, output_tokens=65),
        )

    adapter = _ScriptedToolProvider(
        [_round_0, _round_1],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    result = send_project_chat_message(
        lib,
        project['id'],
        pchat['id'],
        'Find watchkeeping sources and build an outline for my essay.',
        keychain=keychain,
        adapter=adapter,
    )
    assert result['status'] == 'completed'
    asst = result['assistant_turn']
    assert asst['instruction_version'] == 'reading-room-project-v4'
    assert len(asst['tool_calls']) == 1
    assert asst['tool_calls'][0]['tool_name'] == TOOL_SEARCH_LIBRARY
    assert any(p['handle'] == captured_handle[0] and p['pointer_only'] is True for p in asst['passage_pointers'])
    assert len(asst['policy_declines']) == 1
    assert asst['policy_declines'][0]['rule'] == 'outlining'
    assert asst['policy_declines'][0]['syllabus_statement_quoted'] is True

    entries = list(work_record_store(lib).entries(project['id']))
    entry_types = [e.entry_type for e in entries]
    assert 'agent_search' in entry_types
    assert 'agent_policy_refusal' in entry_types
    assert 'assistant_chat_assistant_turn' in entry_types
    assert verify_project_work_record(lib, project['id'])['valid'] is True

    md_export = export_project_work_record(lib, project['id'], fmt='markdown')['content']
    assert 'Policy refusals & activity-rule declines:** 1' in md_export
    assert 'Harbor Ethics' in md_export
    assert LOCAL_CANARY not in md_export


def test_resolve_passage_pointers_batch_survives_more_than_16_sharded_works(tmp_path: Path) -> None:
    """Batch pointer resolution re-resolves live shard connections across >16 sharded works without hitting evicted connections."""
    from book_library.exact_index import MAX_OPEN_SHARDS
    from book_library.passage_pointers import (
        build_pointer_target,
        persist_pointer_targets,
        resolve_passage_pointers_batch,
    )

    books_dir = tmp_path / 'sharded_books'
    books_dir.mkdir()
    work_count = MAX_OPEN_SHARDS + 2  # 18 distinct sharded works > 16 LRU shard pool cap
    for idx in range(work_count):
        epub_path = books_dir / f'Monograph {idx:02d}' / f'Monograph{idx:02d}.epub'
        chapters = (
            [
                {
                    'heading': 'Chapter 1: Opening',
                    'page': '11',
                    'paragraphs': ['First passage content on civic stewardship and careful reading. ' * 10],
                },
                {
                    'heading': 'Chapter 2: Provenance',
                    'page': '22',
                    'paragraphs': ['Second passage content on archival provenance and local pointers. ' * 10],
                },
            ]
            if idx == 0
            else [
                {
                    'heading': f'Chapter 1: Section {idx:02d}',
                    'page': str(10 + idx),
                    'paragraphs': [f'Distinct body prose for monograph number {idx:02d} in the sharded pool test. ' * 6],
                }
            ]
        )
        _make_rich_epub(
            epub_path,
            title=f'Sharded Monograph {idx:02d}',
            author=f'Author {idx:02d}',
            chapters=chapters,
        )

    lib = Library(books_dir)
    lib.sync()

    targets_to_persist: list[dict[str, Any]] = []
    with lib._db() as db:
        assert getattr(db, 'is_sharded', False) is True
        works = sorted(
            [dict(r) for r in db.execute('SELECT id, title FROM works').fetchall()],
            key=lambda r: str(r['title'] or ''),
        )
        assert len(works) == work_count
        w0_id = str(works[0]['id'])
        w0_passages = db.execute(
            'SELECT id FROM passages WHERE work_id=? ORDER BY ordinal',
            (w0_id,),
        ).fetchall()
        assert len(w0_passages) >= 2
        t_w0_first = build_pointer_target(
            scope='passage',
            target_id=str(w0_passages[0]['id']),
            work_id=w0_id,
            passage_id=str(w0_passages[0]['id']),
        )
        t_w0_second = build_pointer_target(
            scope='passage',
            target_id=str(w0_passages[-1]['id']),
            work_id=w0_id,
            passage_id=str(w0_passages[-1]['id']),
        )
        targets_to_persist.append(t_w0_first)
        other_handles: list[tuple[str, str]] = []
        for w in works[1:]:
            wid = str(w['id'])
            prow = db.execute('SELECT id FROM passages WHERE work_id=? ORDER BY ordinal LIMIT 1', (wid,)).fetchone()
            assert prow is not None
            t_other = build_pointer_target(
                scope='passage',
                target_id=str(prow['id']),
                work_id=wid,
                passage_id=str(prow['id']),
            )
            targets_to_persist.append(t_other)
            other_handles.append((str(t_other['handle']), wid))
        targets_to_persist.append(t_w0_second)

    persist_pointer_targets(lib, targets_to_persist)

    # Order visits work 0, then 17 other works (evicting work 0's shard from the 16-shard LRU cache),
    # then revisits work 0 with a second handle.
    h_w0_first = str(t_w0_first['handle'])
    h_w0_second = str(t_w0_second['handle'])
    ordered_handles = [h_w0_first, *[h for h, _ in other_handles], h_w0_second]
    resolved = resolve_passage_pointers_batch(lib, ordered_handles)

    assert len(resolved) == len(ordered_handles)
    for h in ordered_handles:
        assert resolved[h]['available'] is True, f'Handle {h} unexpectedly unavailable: {resolved[h]}'
        assert resolved[h]['read_url']
        assert resolved[h]['source_title']
    assert resolved[h_w0_first]['work_id'] == w0_id
    assert resolved[h_w0_second]['work_id'] == w0_id


def test_research_tool_loop_preserves_accumulated_research_on_mid_loop_policy_state_error(
    tmp_path: Path,
) -> None:
    """When execute_research_tool raises PolicyStateError mid-loop (e.g. project archived before a later tool),
    earlier completed tool calls, pointers, usage, and settled costs are preserved on the error and failed turn."""
    from book_library.agent_checkpoint import PolicyStateError

    lib, keychain, _info = _setup_research_library(tmp_path)
    project = lib.create_project(title='Archive Mid-Loop Test', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Mid-Loop Archive Chat')
    captured_handles: list[str] = []

    def _round_0(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=140, output_tokens=30, total_tokens=170),
            tool_calls=(
                ToolCall(
                    id='arch_s1',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'watchkeeping'},
                ),
            ),
        )

    def _round_1(req: CompletionRequest) -> CompletionResponse:
        from book_library import projects as projects_mod

        tool_msg = next(m for m in req.messages if m.role == 'tool' and m.tool_name == TOOL_SEARCH_LIBRARY)
        payload = json.loads(tool_msg.content)
        handle = payload['direct'][0]['passage_pointer']['handle']
        captured_handles.append(handle)
        # Mark the project archived on disk right before the second tool executes so execute_research_tool raises PolicyStateError.
        store = projects_mod.load_store(lib)
        store['projects'][project['id']]['archived'] = True
        projects_mod._save_store(lib, store)
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=190, output_tokens=25, total_tokens=215),
            tool_calls=(
                ToolCall(
                    id='arch_r1',
                    name=TOOL_READ_PASSAGE,
                    arguments={'passage_pointer': handle},
                ),
            ),
        )

    adapter = _ScriptedToolProvider(
        [_round_0, _round_1],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    with pytest.raises(PolicyStateError) as exc_info:
        send_project_chat_message(
            lib,
            project['id'],
            pchat['id'],
            'Search for watchkeeping and then read the passage.',
            keychain=keychain,
            adapter=adapter,
        )

    exc = exc_info.value
    acc_tools = getattr(exc, 'accumulated_tool_calls', None)
    acc_ptrs = getattr(exc, 'accumulated_pointers', None)
    acc_usage = getattr(exc, 'accumulated_usage', None)
    acc_cost = getattr(exc, 'accumulated_cost_usd', None)
    assert isinstance(acc_tools, list) and len(acc_tools) == 1
    assert acc_tools[0]['tool_name'] == TOOL_SEARCH_LIBRARY
    assert isinstance(acc_ptrs, list) and any(p['handle'] == captured_handles[0] for p in acc_ptrs)
    assert isinstance(acc_usage, TokenUsage)
    assert acc_usage.input_tokens == 330
    assert acc_usage.output_tokens == 55
    assert acc_cost is not None and Decimal(acc_cost) > Decimal('0')

    # Verify the saved terminal failed assistant turn in SQLite preserved Step 1's research and settled cost.
    chat_after = get_project_chat(lib, project['id'], pchat['id'])
    asst_turns = [t for t in chat_after['turns'] if t['role'] == 'assistant']
    assert len(asst_turns) == 1
    failed_turn = asst_turns[0]
    assert failed_turn['status'] == 'failed'
    assert len(failed_turn['tool_calls']) == 1
    assert failed_turn['tool_calls'][0]['tool_name'] == TOOL_SEARCH_LIBRARY
    assert any(p['handle'] == captured_handles[0] for p in failed_turn['passage_pointers'])
    assert failed_turn['cost_usd'] is not None and Decimal(failed_turn['cost_usd']) > Decimal('0')
    assert failed_turn['usage']['input_tokens'] == 330
    assert failed_turn['usage']['output_tokens'] == 55


def test_abrupt_crash_during_continued_project_and_private_research_recovers_cleanly(
    tmp_path: Path,
) -> None:
    """An abrupt process death (os._exit) mid-continue after budget reservation recovers honestly
    for both project and private chats: records an interrupted turn preserving settled steps/cost,
    clears the stranded continuation, never replays an already-reserved budget round, and unblocks
    follow-up messages."""
    import os
    import subprocess
    import sys

    from book_library.assistant.budget import AssistantBudget, AssistantBudgetExceededError
    from book_library.assistant.chat import (
        PRIVATE_CHAT_JOURNAL_DIRNAME,
        PrivateChatNotFoundError,
        reconcile_private_chat_journal,
    )
    from book_library.assistant.project_chat import PROJECT_CHAT_JOURNAL_DIRNAME

    lib, keychain, _info = _setup_research_library(tmp_path)
    src_root = str(Path(__file__).resolve().parents[1] / 'src')
    sub_env = {**os.environ, 'PYTHONPATH': src_root}

    class _ExceedOnRoundTwoBudget(AssistantBudget):
        def __init__(self, state_dir: Path) -> None:
            super().__init__(state_dir)
            self.calls = 0

        def reserve(
            self,
            cfg: Any,
            selection: Any,
            request: Any,
            *,
            request_id: str,
            before_reserve: Any = None,
        ) -> Any:
            self.calls += 1
            if self.calls == 2:
                raise AssistantBudgetExceededError(
                    'Monthly assistant budget limit reached.',
                    period='2026-12',
                    limit_usd='0.01',
                    spent_or_reserved_usd='0.01',
                    remaining_usd='0.00',
                    required_usd='0.05',
                    suggested_raise_usd='0.10',
                )
            return super().reserve(cfg, selection, request, request_id=request_id, before_reserve=before_reserve)

    # ── 1. Project chat paused on budget_exceeded (pending_calls == []) -> hard crash mid-continue ──
    project = lib.create_project(title='Crash Recovery Project', work_record_enabled=True)
    proj_chat = create_project_chat(lib, project['id'], title='Crash Continue Project Chat')
    ad_proj_initial = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=110, output_tokens=20, total_tokens=130),
                tool_calls=(ToolCall(id='cr_p1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    with pytest.raises(AssistantBudgetExceededError) as exc_proj:
        send_project_chat_message(
            lib,
            project['id'],
            proj_chat['id'],
            'Search for watchkeeping and summarize.',
            request_id='req_proj_crash_orig',
            keychain=keychain,
            adapter=ad_proj_initial,
            budget=_ExceedOnRoundTwoBudget(Path(lib.state)),
        )
    pending_proj = getattr(exc_proj.value, 'pending_continuation', None)
    assert pending_proj is not None
    proj_cont_id = pending_proj['id']

    crash_proj_script = (
        'import os, sys\n'
        'from pathlib import Path\n'
        'from book_library.service import Library\n'
        'from book_library.assistant.keychain import MemoryKeychainBackend\n'
        'from book_library.assistant.project_chat import continue_project_chat\n'
        'from book_library.assistant.provider import ProviderAdapter\n'
        'class _HardCrashAdapter(ProviderAdapter):\n'
        '    provider_id = "openai"\n'
        '    def complete(self, *args, **kwargs):\n'
        '        os._exit(42)\n'
        '    def stream_complete(self, *args, **kwargs):\n'
        '        os._exit(42)\n'
        '    def test_connection(self, *args, **kwargs):\n'
        '        raise AssertionError("unused")\n'
        'lib = Library(Path(sys.argv[1]))\n'
        'kc = MemoryKeychainBackend({"openai": "sk-test-short"})\n'
        'continue_project_chat(\n'
        '    lib, sys.argv[2], sys.argv[3], sys.argv[4],\n'
        '    action="continue", request_id="req_proj_crash_cont", keychain=kc, adapter=_HardCrashAdapter(),\n'
        ')\n'
    )
    proc_proj = subprocess.run(
        [sys.executable, '-c', crash_proj_script, str(lib.root), project['id'], proj_chat['id'], proj_cont_id],
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_proj.returncode == 42, f'stderr={proc_proj.stderr}'

    # Before reconciliation, the attempt journal file MUST exist on disk (written before paid continue).
    proj_jdir = Path(lib.state) / PROJECT_CHAT_JOURNAL_DIRNAME
    assert list(proj_jdir.glob('attempt_*.json')), 'Expected persisted continue attempt journal after crash'

    # Opening the project chat reconciles the crashed continue into an honest interrupted turn.
    chat_after_proj = get_project_chat(lib, project['id'], proj_chat['id'])
    assert chat_after_proj['pending_continuation'] is None
    assert list(proj_jdir.glob('*.json')) == []
    proj_asst_turns = [t for t in chat_after_proj['turns'] if t['role'] == 'assistant']
    assert len(proj_asst_turns) == 1
    proj_int = proj_asst_turns[0]
    assert proj_int['status'] == 'interrupted'
    assert proj_int['finish_reason'] == 'interrupted'
    assert 'Continued library research was interrupted' in str(proj_int['status_reason'])
    assert len(proj_int['tool_calls']) == 1
    assert proj_int['tool_calls'][0]['tool_name'] == TOOL_SEARCH_LIBRARY
    assert len(proj_int['passage_pointers']) >= 1
    assert proj_int['usage']['input_tokens'] == 110
    assert proj_int['cost_usd'] is not None and Decimal(proj_int['cost_usd']) > Decimal('0')
    assert proj_int['work_record_recorded'] is True
    assert verify_project_work_record(lib, project['id'])['valid'] is True

    # Retrying with the same continue request_id returns clean continue_already_failed (never ValueError).
    with pytest.raises(PrivateChatConflictError) as replay_err:
        continue_project_chat(
            lib,
            project['id'],
            proj_chat['id'],
            proj_cont_id,
            action='continue',
            request_id='req_proj_crash_cont',
            keychain=keychain,
            adapter=ad_proj_initial,
        )
    assert replay_err.value.code == 'continue_already_failed'

    # Retrying finish_now with a fresh request_id returns clean 404 not found (never ValueError).
    with pytest.raises(PrivateChatNotFoundError):
        continue_project_chat(
            lib,
            project['id'],
            proj_chat['id'],
            proj_cont_id,
            action='finish_now',
            request_id='req_proj_crash_finish_retry',
            keychain=keychain,
            adapter=ad_proj_initial,
        )

    # Sending a fresh follow-up message in the same project chat succeeds cleanly.
    ad_proj_followup = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Fresh follow-up after recovered interruption.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=30, output_tokens=10, total_tokens=40),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    follow_proj = send_project_chat_message(
        lib,
        project['id'],
        proj_chat['id'],
        'Please try again with a fresh question.',
        keychain=keychain,
        adapter=ad_proj_followup,
    )
    assert follow_proj['assistant_turn']['status'] == 'completed'
    assert follow_proj['assistant_turn']['content'] == 'Fresh follow-up after recovered interruption.'
    assert verify_project_work_record(lib, project['id'])['valid'] is True

    # ── 2. Step-cap project continuation: crash AFTER resumed tool step checkpoints before next round ──
    configure_tool_step_cap(lib, 1)
    proj_chat_2 = create_project_chat(lib, project['id'], title='Step Cap Checkpoint Crash Chat')
    ad_step_initial = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=80, output_tokens=15, total_tokens=95),
                tool_calls=(
                    ToolCall(id='sc_1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),
                    ToolCall(id='sc_2', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'deliberation'}),
                ),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    step_pause = send_project_chat_message(
        lib,
        project['id'],
        proj_chat_2['id'],
        'Search watchkeeping and deliberation.',
        request_id='req_step_crash_orig',
        keychain=keychain,
        adapter=ad_step_initial,
    )
    assert step_pause['status'] == 'ask_to_continue'
    step_cont_id = step_pause['pending_continuation']['id']
    assert len(step_pause['pending_continuation']['tool_calls']) == 1

    # Subprocess continues: executes the 2nd queued tool step (checkpointing it!), reserves round 1, then crashes.
    proc_step = subprocess.run(
        [sys.executable, '-c', crash_proj_script, str(lib.root), project['id'], proj_chat_2['id'], step_cont_id],
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_step.returncode == 42, f'stderr={proc_step.stderr}'

    step_after = get_project_chat(lib, project['id'], proj_chat_2['id'])
    assert step_after['pending_continuation'] is None
    step_asst = next(t for t in step_after['turns'] if t['role'] == 'assistant')
    assert step_asst['status'] == 'interrupted'
    assert len(step_asst['tool_calls']) == 2
    assert verify_project_work_record(lib, project['id'])['valid'] is True

    # ── 3. Private chat paused on budget_exceeded (pending_calls == []) -> hard crash mid-continue ──
    configure_tool_step_cap(lib, 5)
    priv_chat = create_private_chat(lib, title='Crash Continue Private Chat')
    ad_priv_initial = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=95, output_tokens=18, total_tokens=113),
                tool_calls=(ToolCall(id='cr_priv1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    with pytest.raises(AssistantBudgetExceededError) as exc_priv:
        send_private_chat_message(
            lib,
            priv_chat['id'],
            'Search watchkeeping in private chat.',
            request_id='req_priv_crash_orig',
            keychain=keychain,
            adapter=ad_priv_initial,
            budget=_ExceedOnRoundTwoBudget(Path(lib.state)),
        )
    pending_priv = getattr(exc_priv.value, 'pending_continuation', None)
    assert pending_priv is not None
    priv_cont_id = pending_priv['id']

    crash_priv_script = (
        'import os, sys\n'
        'from pathlib import Path\n'
        'from book_library.service import Library\n'
        'from book_library.assistant.chat import continue_private_chat\n'
        'from book_library.assistant.keychain import MemoryKeychainBackend\n'
        'from book_library.assistant.provider import ProviderAdapter\n'
        'class _HardCrashAdapter(ProviderAdapter):\n'
        '    provider_id = "openai"\n'
        '    def complete(self, *args, **kwargs):\n'
        '        os._exit(43)\n'
        '    def stream_complete(self, *args, **kwargs):\n'
        '        os._exit(43)\n'
        '    def test_connection(self, *args, **kwargs):\n'
        '        raise AssertionError("unused")\n'
        'lib = Library(Path(sys.argv[1]))\n'
        'kc = MemoryKeychainBackend({"openai": "sk-test-short"})\n'
        'continue_private_chat(\n'
        '    lib, sys.argv[2], sys.argv[3],\n'
        '    action="continue", request_id="req_priv_crash_cont", keychain=kc, adapter=_HardCrashAdapter(),\n'
        ')\n'
    )
    proc_priv = subprocess.run(
        [sys.executable, '-c', crash_priv_script, str(lib.root), priv_chat['id'], priv_cont_id],
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_priv.returncode == 43, f'stderr={proc_priv.stderr}'

    priv_jdir = Path(lib.state) / PRIVATE_CHAT_JOURNAL_DIRNAME
    assert list(priv_jdir.glob('private_continue_*.json'))

    # Reading the private chat reconciles the crashed continue cleanly.
    priv_after = get_private_chat(lib, priv_chat['id'])
    assert priv_after['pending_continuation'] is None
    assert list(priv_jdir.glob('*.json')) == []
    assert reconcile_private_chat_journal(lib, priv_chat['id']) == 0
    priv_asst_turns = [t for t in priv_after['turns'] if t['role'] == 'assistant']
    assert len(priv_asst_turns) == 1
    priv_int = priv_asst_turns[0]
    assert priv_int['status'] == 'error'
    assert priv_int['finish_reason'] == 'interrupted'
    assert 'Continued library research was interrupted' in priv_int['content']
    assert len(priv_int['tool_calls']) == 1
    assert priv_int['tool_calls'][0]['tool_name'] == TOOL_SEARCH_LIBRARY
    assert len(priv_int['passage_pointers']) >= 1
    assert priv_int['usage']['input_tokens'] == 95
    assert priv_int['cost_usd'] is not None and Decimal(priv_int['cost_usd']) > Decimal('0')

    # Retrying with the same continue request_id raises clean continue_already_failed (never ValueError).
    with pytest.raises(PrivateChatConflictError) as priv_replay_err:
        continue_private_chat(
            lib,
            priv_chat['id'],
            priv_cont_id,
            action='continue',
            request_id='req_priv_crash_cont',
            keychain=keychain,
            adapter=ad_priv_initial,
        )
    assert priv_replay_err.value.code == 'continue_already_failed'

    # Fresh follow-up message in the same private chat succeeds cleanly.
    ad_priv_followup = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Private chat unblocked after crash recovery.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=25, output_tokens=10, total_tokens=35),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    follow_priv = send_private_chat_message(
        lib,
        priv_chat['id'],
        'Follow-up question after crash.',
        keychain=keychain,
        adapter=ad_priv_followup,
    )
    assert follow_priv['assistant_turn']['status'] == 'completed'
    assert follow_priv['assistant_turn']['content'] == 'Private chat unblocked after crash recovery.'


def test_continue_crash_recovery_handles_sqlite_outage_active_lease_repause_and_symlink_guards(
    tmp_path: Path,
) -> None:
    """Verify two-phase recovery when SQLite is temporarily unavailable, active-lease protection,
    stale journal cleanup after a newer re-pause, and fail-closed symlink rejection."""
    from book_library.assistant.budget import AssistantBudget, AssistantBudgetExceededError
    from book_library.assistant.chat import (
        PRIVATE_CHAT_DB_FILENAME,
        PRIVATE_CHAT_JOURNAL_DIRNAME,
        PrivateChatStorageError,
        _private_continue_journal_path,
        _register_active_request,
        _unregister_active_request,
        _write_private_journal_atomic,
        reconcile_private_chat_journal,
    )
    from book_library.assistant.project_chat import (
        PROJECT_CHAT_JOURNAL_DIRNAME,
        _journal_attempt_path,
        _write_journal_atomic,
        reconcile_project_chat_journal,
    )

    lib, keychain, _info = _setup_research_library(tmp_path)
    state_dir = Path(lib.state)

    class _ExceedOnRoundTwoBudget(AssistantBudget):
        def __init__(self, sd: Path) -> None:
            super().__init__(sd)
            self.calls = 0

        def reserve(
            self,
            cfg: Any,
            selection: Any,
            request: Any,
            *,
            request_id: str,
            before_reserve: Any = None,
        ) -> Any:
            self.calls += 1
            if self.calls == 2:
                raise AssistantBudgetExceededError(
                    'Monthly assistant budget limit reached.',
                    period='2026-12',
                    limit_usd='0.01',
                    spent_or_reserved_usd='0.01',
                    remaining_usd='0.00',
                    required_usd='0.05',
                    suggested_raise_usd='0.10',
                )
            return super().reserve(cfg, selection, request, request_id=request_id, before_reserve=before_reserve)

    # 1. Project chat: two-phase recovery across temporary SQLite outage + active lease guard.
    project = lib.create_project(title='Two Phase Recovery Project', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='SQLite Outage Recovery Chat')
    ad_init = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=60, output_tokens=12, total_tokens=72),
                tool_calls=(ToolCall(id='tp_1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    with pytest.raises(AssistantBudgetExceededError) as exc_p:
        send_project_chat_message(
            lib,
            project['id'],
            pchat['id'],
            'Search watchkeeping for two-phase recovery.',
            request_id='req_tp_orig',
            keychain=keychain,
            adapter=ad_init,
            budget=_ExceedOnRoundTwoBudget(state_dir),
        )
    pending_p = getattr(exc_p.value, 'pending_continuation', None)
    assert pending_p is not None
    user_turn_p = getattr(exc_p.value, 'recorded_user_turn', None)
    assert user_turn_p is not None

    from book_library.work_records import _work_records_writer, project_work_record_generation_locked

    with _work_records_writer(lib):
        wr_gen = project_work_record_generation_locked(lib, project['id'])

    # Write a realistic crashed continue attempt journal.
    att_path = _journal_attempt_path(state_dir, project['id'], pchat['id'], 'req_tp_cont_1')
    _write_journal_atomic(
        state_dir,
        att_path,
        {
            'version': 1,
            'kind': 'pending_attempt',
            'attempt_kind': 'continue',
            'project_id': project['id'],
            'chat_id': pchat['id'],
            'chat_title': pchat['title'],
            'continuation_id': pending_p['id'],
            'continue_request_id': 'req_tp_cont_1',
            'continue_action': 'continue',
            'assistant_turn_id': 'turn_11112222333344445555',
            'parent_user_turn_id': user_turn_p['id'],
            'regenerates_turn_id': None,
            'provider': 'openai',
            'requested_model': 'gpt-6.2-sol',
            'reported_model': 'gpt-6.2-sol',
            'level': 'everyday',
            'instruction_version': 'project_v2',
            'request_id': 'req_tp_orig',
            'request_fingerprint': 'fp_tp',
            'tool_calls': list(pending_p['tool_calls']),
            'passage_pointers': list(pending_p['passage_pointers']),
            'usage': {'input_tokens': 60, 'output_tokens': 12, 'total_tokens': 72, 'complete': True},
            'cost_usd': '0.0005',
            'cost_basis': 'actual',
            'pinned_record_in_work_record': True,
            'pinned_work_record_generation': wr_gen,
            'created_at': '2026-12-07T12:00:00Z',
        },
    )

    # While an active lease is held for this chat, reconciliation MUST NOT touch the journal or continuation.
    active = _register_active_request(
        pchat['id'],
        'req_tp_cont_1',
        project_id=project['id'],
        state_dir=state_dir,
    )
    try:
        assert reconcile_project_chat_journal(lib, project['id']) == 0
        assert att_path.exists()
    finally:
        _unregister_active_request(active)

    # Simulate temporary SQLite outage by moving the DB aside and placing an unreadable file in its place.
    db_path = state_dir / PRIVATE_CHAT_DB_FILENAME
    backup_db = tmp_path / 'backup-assistant-chats.sqlite3'
    db_path.replace(backup_db)
    db_path.write_bytes(b'corrupted-sqlite-placeholder')
    try:
        # Phase 2 under tolerate_sqlite_error=True commits interrupted turn to work record and writes turn_*.json.
        recovered_outage = reconcile_project_chat_journal(lib, project['id'], tolerate_sqlite_error=True)
        assert recovered_outage == 1
        assert not att_path.exists()
        jdir = state_dir / PROJECT_CHAT_JOURNAL_DIRNAME
        assert len(list(jdir.glob('turn_*.json'))) == 1
        # Repeating during outage must not duplicate the work record entry.
        assert reconcile_project_chat_journal(lib, project['id'], tolerate_sqlite_error=True) == 0
        assert verify_project_work_record(lib, project['id'])['valid'] is True
    finally:
        backup_db.replace(db_path)

    # Once SQLite returns, Phase 1 syncs the interrupted turn, clears chat_continuations, and deletes turn_*.json.
    recovered_sync = reconcile_project_chat_journal(lib, project['id'])
    assert recovered_sync == 1
    assert list((state_dir / PROJECT_CHAT_JOURNAL_DIRNAME).glob('*.json')) == []
    synced_chat = get_project_chat(lib, project['id'], pchat['id'])
    assert synced_chat['pending_continuation'] is None
    asst_synced = next(t for t in synced_chat['turns'] if t['role'] == 'assistant')
    assert asst_synced['status'] == 'interrupted'
    assert len(asst_synced['tool_calls']) == 1
    assert asst_synced['cost_usd'] == '0.0005'
    assert verify_project_work_record(lib, project['id'])['valid'] is True

    # 2. Private chat: stale journal referencing an already-replaced continuation_id is deleted without disturbing
    #    the active pending continuation, active lease protects live requests, and symlinks fail closed.
    priv = create_private_chat(lib, title='Private Guard Chat')
    ad_priv = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=40, output_tokens=10, total_tokens=50),
                tool_calls=(ToolCall(id='pg_1', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    with pytest.raises(AssistantBudgetExceededError) as exc_pr:
        send_private_chat_message(
            lib,
            priv['id'],
            'Search watchkeeping.',
            request_id='req_pg_orig',
            keychain=keychain,
            adapter=ad_priv,
            budget=_ExceedOnRoundTwoBudget(state_dir),
        )
    pending_pr = getattr(exc_pr.value, 'pending_continuation', None)
    assert pending_pr is not None

    # Stale journal pointing to an OLD continuation_id (different from current pending_pr['id']) is cleaned up safely.
    stale_priv_path = _private_continue_journal_path(state_dir, priv['id'], 'req_pg_stale')
    _write_private_journal_atomic(
        state_dir,
        stale_priv_path,
        {
            'version': 1,
            'kind': 'pending_private_continue',
            'chat_id': priv['id'],
            'continuation_id': 'cont_00000000000000000000',
            'continue_request_id': 'req_pg_stale',
            'continue_action': 'continue',
            'request_id': 'req_pg_orig',
            'created_at': '2026-12-07T12:00:00Z',
        },
    )
    assert reconcile_private_chat_journal(lib, priv['id']) == 0
    assert not stale_priv_path.exists()
    still_paused = get_private_chat(lib, priv['id'])
    assert still_paused['pending_continuation'] is not None
    assert still_paused['pending_continuation']['id'] == pending_pr['id']

    # Active lease protects an in-flight private continuation from premature reconciliation.
    live_priv_path = _private_continue_journal_path(state_dir, priv['id'], 'req_pg_live')
    _write_private_journal_atomic(
        state_dir,
        live_priv_path,
        {
            'version': 1,
            'kind': 'pending_private_continue',
            'chat_id': priv['id'],
            'continuation_id': pending_pr['id'],
            'continue_request_id': 'req_pg_live',
            'continue_action': 'continue',
            'request_id': 'req_pg_orig',
            'created_at': '2026-12-07T12:00:00Z',
        },
    )
    priv_active = _register_active_request(priv['id'], 'req_pg_live', state_dir=state_dir)
    try:
        assert reconcile_private_chat_journal(lib, priv['id']) == 0
        assert live_priv_path.exists()
    finally:
        _unregister_active_request(priv_active)
    assert reconcile_private_chat_journal(lib, priv['id']) == 1
    assert not live_priv_path.exists()

    # Symlink in private journal directory fails closed with PrivateChatStorageError.
    priv_jdir = state_dir / PRIVATE_CHAT_JOURNAL_DIRNAME
    priv_jdir.mkdir(mode=0o700, exist_ok=True)
    target_outside = tmp_path / 'outside.json'
    target_outside.write_text('{}', encoding='utf-8')
    bad_link = priv_jdir / 'private_continue_symlink.json'
    bad_link.symlink_to(target_outside)
    try:
        with pytest.raises(PrivateChatStorageError):
            reconcile_private_chat_journal(lib, priv['id'])
    finally:
        bad_link.unlink(missing_ok=True)
