"""Tests for chat-activity rules, Course syllabus instructions, structured declines, and forbid_all_ai."""
from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
import io
import json
from pathlib import Path
import threading
from typing import Any
import zipfile

from fastapi.testclient import TestClient
import httpx
import pytest

from book_library import ai_permissions
from book_library.ai_policy import (
    ACTIVITY_RULE_ENFORCEMENT_LABEL,
    ACTIVITY_RULE_KEYS,
    ACTIVITY_RULE_METADATA,
    TOOL_RULE_ENFORCEMENT_LABEL,
)
from book_library.assistant import (
    accept_assistant_budget,
    save_provider_key,
    set_assistant_enabled,
)
from book_library.assistant.budget import AssistantBudget, AssistantBudgetExceededError
from book_library.assistant.chat import (
    ChatRequestCancelledError,
    PrivateChatConflictError,
    PrivateChatNotFoundError,
)
from book_library.assistant.chat_policy import (
    DECLINE_ACTIVITY_TOOL_NAME,
    assert_chat_scope_allows_ai,
    build_activity_decline_tool,
    build_scoped_chat_instructions,
    reply_quotes_syllabus_statement,
    resolve_chat_policy_for_course,
    resolve_chat_policy_for_project,
    validate_activity_decline_tool_call,
)
from book_library.assistant.claude_adapter import ClaudeAdapter
from book_library.assistant.fake_provider import FakeAssistantProvider
from book_library.assistant.gemini_adapter import GeminiAdapter
from book_library.assistant.instructions import (
    BASE_INSTRUCTIONS_V1_VERSION,
    BASE_INSTRUCTIONS_VERSION,
    PROJECT_BASE_INSTRUCTIONS_TEXT,
    PROJECT_BASE_INSTRUCTIONS_V1_TEXT,
    PROJECT_BASE_INSTRUCTIONS_V1_VERSION,
    PROJECT_BASE_INSTRUCTIONS_V2_TEXT,
    PROJECT_BASE_INSTRUCTIONS_V2_VERSION,
    PROJECT_BASE_INSTRUCTIONS_VERSION,
    get_base_instructions,
)
from book_library.assistant.keychain import MemoryKeychainBackend
from book_library.assistant.openai_adapter import OpenAIAdapter
from book_library.assistant.project_chat import (
    create_project_chat,
    get_project_chat,
    project_chat_workspace_view,
    regenerate_project_chat_reply,
    send_project_chat_message,
    stream_project_chat_message,
    stream_project_chat_regenerate,
)
from book_library.assistant.provider import (
    ChatMessage,
    CompletionRequest,
    CompletionResponse,
    ProviderResponseError,
    TokenUsage,
    ToolCall,
)
from book_library.projects import (
    create_course,
    create_project,
    record_project_ai_override,
    revoke_project_ai_override,
    update_project,
)
from book_library.service import Library
from book_library.web import create_app
from book_library.work_record.bundle import verify_bundle_zip
from book_library.work_records import (
    export_project_submission_bundle,
    export_project_work_record,
    redact_project_entry,
    verify_project_work_record,
    work_record_store,
)
from test_service import docx


RESTRICTED_POLICY_QUOTE = (
    'Amber streetlamps shimmer quietly over the northern timber harbor before midnight fog settles.'
)


def _setup_library(
    tmp_path: Path,
    *,
    budget_usd: str = '10',
    with_restricted_book: bool = False,
) -> tuple[Library, MemoryKeychainBackend]:
    books_dir = tmp_path / 'books'
    books_dir.mkdir(parents=True, exist_ok=True)
    if with_restricted_book:
        book_path = docx(
            books_dir / 'Harbor Ledger Notes' / 'Harbor.docx',
            [
                ('Heading1', 'Chapter One'),
                RESTRICTED_POLICY_QUOTE,
            ],
        )
        (books_dir / '.catalog').mkdir(exist_ok=True)
        (books_dir / '.catalog' / 'library.json').write_text(
            json.dumps({
                'books': [
                    {
                        'title': 'Harbor Ledger Notes',
                        'author': 'Nora Lin',
                        'folder': str(book_path.parent),
                        'files': [{'path': str(book_path), 'name': book_path.name, 'format': 'docx'}],
                    }
                ]
            }),
            encoding='utf-8',
        )
    lib = Library(books_dir)
    if with_restricted_book:
        lib.sync(semantic=False)
        work = next(b for b in lib.books() if b['title'] == 'Harbor Ledger Notes')
        ai_permissions.set_work_permission(
            lib,
            work['id'],
            permission='local_only',
            origin='institutional_license',
            reason='Synthetic local-only fixture for policy-text outgoing check.',
        )
    keychain = MemoryKeychainBackend()
    lib._assistant_keychain = keychain
    save_provider_key(
        lib,
        'openai',
        'sk-test-activity-rules-0001',
        keychain=keychain,
    )
    set_assistant_enabled(lib, True, keychain=keychain)
    accept_assistant_budget(lib, monthly_usd=budget_usd, timezone='UTC')
    return lib, keychain


class _ScriptedDeclineProvider(FakeAssistantProvider):
    """Deterministic fake provider that replays a scripted sequence of CompletionResponses."""

    def __init__(
        self,
        responses: list[CompletionResponse],
        *,
        provider_id: str = 'openai',
        available_models: set[str] | None = None,
    ) -> None:
        super().__init__(
            provider_id=provider_id,
            available_models=available_models or {'gpt-6.2-sol', 'gpt-6.2-astra'},
            default_reply_text='Fallback reply.',
        )
        self._queue = list(responses)
        self.recorded_requests: list[CompletionRequest] = []

    def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
        self.recorded_requests.append(request)
        if self._queue:
            resp = self._queue.pop(0)
            self.calls.append({'kind': 'complete', 'model': request.model})
            return resp
        return super().complete(request, api_key=api_key)


def _decline_tool_response(
    *,
    rule: str,
    reason: str,
    offered_alternative: str = 'We can brainstorm questions or discuss your ideas instead.',
    quoted_syllabus_statement: bool = True,
    call_id: str = 'call_decline_01',
    text: str = '',
    finish_reason: str = 'tool_calls',
    model: str = 'gpt-6.2-sol',
) -> CompletionResponse:
    return CompletionResponse(
        provider='openai',
        model=model,
        requested_model=model,
        text=text,
        tool_calls=(
            ToolCall(
                id=call_id,
                name=DECLINE_ACTIVITY_TOOL_NAME,
                arguments={
                    'rule': rule,
                    'reason': reason,
                    'offered_alternative': offered_alternative,
                    'quoted_syllabus_statement': quoted_syllabus_statement,
                },
            ),
        ),
        usage=TokenUsage(input_tokens=180, output_tokens=45, total_tokens=225),
        finish_reason=finish_reason,
    )


def _reply_response(text: str, *, model: str = 'gpt-6.2-sol') -> CompletionResponse:
    return CompletionResponse(
        provider='openai',
        model=model,
        requested_model=model,
        text=text,
        usage=TokenUsage(input_tokens=260, output_tokens=90, total_tokens=350),
        finish_reason='stop',
    )


def test_instruction_versions_preserved_and_v2_matches_doc_verbatim():
    from book_library.assistant.instructions import (
        BASE_INSTRUCTIONS_V2_TEXT,
        BASE_INSTRUCTIONS_V2_VERSION,
        PROJECT_BASE_INSTRUCTIONS_V3_TEXT,
        PROJECT_BASE_INSTRUCTIONS_V3_VERSION,
    )

    doc_path = Path(__file__).resolve().parents[1] / 'docs' / 'assistant-instructions.md'
    doc_text = doc_path.read_text(encoding='utf-8')

    assert PROJECT_BASE_INSTRUCTIONS_VERSION == 'reading-room-project-v4'
    assert get_base_instructions(PROJECT_BASE_INSTRUCTIONS_VERSION) == (
        'reading-room-project-v4',
        PROJECT_BASE_INSTRUCTIONS_TEXT,
    )
    assert get_base_instructions(PROJECT_BASE_INSTRUCTIONS_V3_VERSION) == (
        'reading-room-project-v3',
        PROJECT_BASE_INSTRUCTIONS_V3_TEXT,
    )
    assert get_base_instructions(PROJECT_BASE_INSTRUCTIONS_V2_VERSION) == (
        'reading-room-project-v2',
        PROJECT_BASE_INSTRUCTIONS_V2_TEXT,
    )
    assert get_base_instructions(PROJECT_BASE_INSTRUCTIONS_V1_VERSION) == (
        'reading-room-project-v1',
        PROJECT_BASE_INSTRUCTIONS_V1_TEXT,
    )
    assert get_base_instructions(BASE_INSTRUCTIONS_VERSION)[0] == 'reading-room-base-v3'
    assert get_base_instructions(BASE_INSTRUCTIONS_V2_VERSION) == (
        'reading-room-base-v2',
        BASE_INSTRUCTIONS_V2_TEXT,
    )
    assert get_base_instructions(BASE_INSTRUCTIONS_V1_VERSION)[0] == 'reading-room-base-v1'

    marker_current = f'## Current project-chat version: `{PROJECT_BASE_INSTRUCTIONS_VERSION}`'
    assert marker_current in doc_text
    after_current = doc_text.split(marker_current, 1)[1]
    start = after_current.index('```text\n') + len('```text\n')
    end = after_current.index('\n```', start)
    assert after_current[start:end] == PROJECT_BASE_INSTRUCTIONS_TEXT

    marker_v3 = f'### `{PROJECT_BASE_INSTRUCTIONS_V3_VERSION}`'
    assert marker_v3 in doc_text
    after_v3 = doc_text.split(marker_v3, 1)[1]
    v3_start = after_v3.index('```text\n') + len('```text\n')
    v3_end = after_v3.index('\n```', v3_start)
    assert after_v3[v3_start:v3_end] == PROJECT_BASE_INSTRUCTIONS_V3_TEXT

    marker_v2 = f'### `{PROJECT_BASE_INSTRUCTIONS_V2_VERSION}`'
    assert marker_v2 in doc_text
    after_v2 = doc_text.split(marker_v2, 1)[1]
    v2_start = after_v2.index('```text\n') + len('```text\n')
    v2_end = after_v2.index('\n```', v2_start)
    assert after_v2[v2_start:v2_end] == PROJECT_BASE_INSTRUCTIONS_V2_TEXT

    marker_v1 = f'### `{PROJECT_BASE_INSTRUCTIONS_V1_VERSION}`'
    assert marker_v1 in doc_text
    after_v1 = doc_text.split(marker_v1, 1)[1]
    v1_start = after_v1.index('```text\n') + len('```text\n')
    v1_end = after_v1.index('\n```', v1_start)
    assert after_v1[v1_start:v1_end] == PROJECT_BASE_INSTRUCTIONS_V1_TEXT


def test_scope_policy_instructions_for_standalone_course_narrowing_and_course_scope(tmp_path: Path):
    lib, _keychain = _setup_library(tmp_path)

    # 1. Standalone project defaults: all 4 rules allowed -> no decline tool exposed.
    standalone = create_project(
        lib,
        title='Independent Monograph',
        ai_policy='Keep discussion grounded in primary texts.',
    )
    pol_standalone = resolve_chat_policy_for_project(standalone)
    assert pol_standalone['forbid_all_ai'] is False
    assert pol_standalone['disallowed_activity_rules'] == []
    assert len(pol_standalone['allowed_activity_rules']) == 4
    assert build_activity_decline_tool(pol_standalone) is None
    prompt_standalone = build_scoped_chat_instructions(pol_standalone)
    assert prompt_standalone.startswith(PROJECT_BASE_INSTRUCTIONS_TEXT)
    assert 'Brainstorming and Q&A (brainstorming_and_qa): Allowed' in prompt_standalone
    assert 'Writing text for your paper (writing_paper_text): Allowed' in prompt_standalone
    assert 'Course syllabus AI statement: None recorded for this scope.' in prompt_standalone
    assert 'Keep discussion grounded in primary texts.' in prompt_standalone

    # 2. Course defaults: brainstorming_and_qa & draft_feedback allowed; outlining & writing_paper_text disallowed.
    syllabus_quote = (
        'AI may be used only for brainstorming questions and receiving general feedback; '
        'do not use AI to create outlines or write essay prose.'
    )
    course = create_course(
        lib,
        title='HIST 410 Seminar',
        term='Fall 2026',
        syllabus_ai_statement=syllabus_quote,
        ai_policy_restrictions={'forbid_proofreading': True},
    )
    pol_course = resolve_chat_policy_for_course(course)
    assert pol_course['scope_kind'] == 'course'
    assert pol_course['disallowed_activity_rules'] == ['outlining', 'writing_paper_text']
    assert pol_course['forbid_proofreading'] is True
    assert pol_course['syllabus_ai_statement'] == syllabus_quote
    tool_course = build_activity_decline_tool(pol_course)
    assert tool_course is not None
    assert tool_course.name == DECLINE_ACTIVITY_TOOL_NAME
    assert tool_course.parameters['properties']['rule']['enum'] == ['outlining', 'writing_paper_text']
    prompt_course = build_scoped_chat_instructions(pol_course)
    assert f'> {syllabus_quote}' in prompt_course
    assert 'forbid_proofreading' in prompt_course

    # 3. Course project narrowing: Project further disallows draft_feedback; Course stays strict on outlining & writing_paper_text.
    course_proj = create_project(
        lib,
        title='Seminar Paper',
        course_id=course['id'],
        ai_activity_rules={
            'brainstorming_and_qa': True,
            'outlining': True,  # cannot broaden Course disallow without explicit override
            'draft_feedback': False,  # narrows Course allow -> disallowed
            'writing_paper_text': False,
        },
    )
    pol_proj = resolve_chat_policy_for_project(course_proj)
    assert pol_proj['effective_activity_rules'] == {
        'brainstorming_and_qa': True,
        'outlining': False,
        'draft_feedback': False,
        'writing_paper_text': False,
    }
    assert pol_proj['activity_rule_sources']['outlining'] == 'course'
    assert pol_proj['activity_rule_sources']['draft_feedback'] == 'project'
    assert pol_proj['activity_rule_sources']['writing_paper_text'] == 'course_and_project'
    assert pol_proj['syllabus_ai_statement'] == syllabus_quote
    tool_proj = build_activity_decline_tool(pol_proj)
    assert tool_proj is not None
    assert tool_proj.parameters['properties']['rule']['enum'] == [
        'outlining',
        'draft_feedback',
        'writing_paper_text',
    ]
    prompt_proj = build_scoped_chat_instructions(pol_proj)
    assert 'Outlining (outlining): Not allowed [source: Course]' in prompt_proj
    assert 'Feedback on your draft (draft_feedback): Not allowed [source: Project]' in prompt_proj
    assert 'Writing text for your paper (writing_paper_text): Not allowed [source: Course & Project]' in prompt_proj
    assert f'> {syllabus_quote}' in prompt_proj


@pytest.mark.parametrize('rule_key', ACTIVITY_RULE_KEYS)
def test_structured_decline_recorded_for_each_of_the_four_activity_rules(tmp_path: Path, rule_key: str):
    lib, keychain = _setup_library(tmp_path)
    syllabus_text = 'Course policy forbids the requested activity for this seminar paper.'
    course = create_course(
        lib,
        title='THEO 502',
        term='Spring 2027',
        syllabus_ai_statement=syllabus_text,
        ai_activity_rules={
            k: (k != rule_key) for k in ACTIVITY_RULE_KEYS
        },
    )
    proj = create_project(
        lib,
        title=f'Rule test {rule_key}',
        course_id=course['id'],
        work_record_enabled=True,
    )
    chat = create_project_chat(lib, proj['id'], title=f'Decline {rule_key}')
    meta = ACTIVITY_RULE_METADATA[rule_key]

    provider = _ScriptedDeclineProvider([
        _decline_tool_response(
            rule=rule_key,
            reason=f'The author asked for {meta["label"].lower()}, which is not allowed.',
            offered_alternative='I can help with an allowed step instead.',
            quoted_syllabus_statement=True,
            call_id=f'call_{rule_key}',
        ),
        _reply_response(
            f'I cannot help with {meta["label"]} under this project’s rules. '
            f'Your Course syllabus states: "{syllabus_text}" '
            'Instead, we can work on an allowed activity.'
        ),
    ])

    result = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        f'Please do {rule_key} for my paper.',
        keychain=keychain,
        adapter=provider,
    )

    assert result['status'] == 'completed'
    assert len(provider.recorded_requests) == 2

    # Call 1 carried scoped system prompt (naming the Course, not Standalone) and decline tool restricted strictly to [rule_key].
    req1 = provider.recorded_requests[0]
    assert req1.system_prompt is not None
    assert req1.system_prompt.startswith(PROJECT_BASE_INSTRUCTIONS_TEXT)
    assert 'THEO 502' in req1.system_prompt
    assert 'Standalone project' not in req1.system_prompt
    assert f'> {syllabus_text}' in req1.system_prompt
    decline_tools = [t for t in req1.tools if t.name == DECLINE_ACTIVITY_TOOL_NAME]
    assert len(decline_tools) == 1
    assert decline_tools[0].parameters['properties']['rule']['enum'] == [rule_key]

    # Call 2 preserves tools definition (required by Claude Messages API for tool_use/tool_result) and carries tool result.
    req2 = provider.recorded_requests[1]
    assert req2.tools == req1.tools
    tool_msgs = [m for m in req2.messages if m.role == 'tool']
    assert len(tool_msgs) == 1
    tool_payload = json.loads(tool_msgs[0].content)
    assert tool_payload['recorded'] is True
    assert tool_payload['rule'] == rule_key
    assert tool_payload['syllabus_ai_statement'] == syllabus_text
    assert len(tool_payload['allowed_alternatives']) == 3

    # Returned assistant turn carries the structured decline metadata and instruction version v2.
    asst_turn = result['assistant_turn']
    assert asst_turn['instruction_version'] == PROJECT_BASE_INSTRUCTIONS_VERSION
    assert syllabus_text in asst_turn['content']
    assert len(asst_turn['policy_declines']) == 1
    dec = asst_turn['policy_declines'][0]
    assert dec['rule'] == rule_key
    assert dec['rule_label'] == meta['label']
    assert dec['policy_source'] == 'course'
    assert dec['enforcement'] == 'instruction'
    assert dec['enforcement_label'] == ACTIVITY_RULE_ENFORCEMENT_LABEL
    assert dec['syllabus_statement_present'] is True
    assert dec['syllabus_statement_quoted'] is True
    assert dec['work_record_entry_id'] is not None
    assert isinstance(dec['work_record_seq'], int)

    # Work record chain is valid and has agent_policy_refusal attributed to the assistant right before assistant turn.
    ver = verify_project_work_record(lib, proj['id'])
    assert ver['valid'] is True
    entries = work_record_store(lib).entries(proj['id'])
    assert [e.entry_type for e in entries] == [
        'assistant_chat_user_turn',
        'agent_policy_refusal',
        'assistant_chat_assistant_turn',
    ]
    refusal_entry = entries[1]
    assert refusal_entry.actor.kind == 'agent'
    assert refusal_entry.category == 'ai_assistance'
    assert refusal_entry.attestation == 'system_recorded'
    assert refusal_entry.details['rule'] == rule_key
    assert refusal_entry.details['rule_label'] == meta['label']
    assert refusal_entry.details['chat_id'] == chat['id']
    assert refusal_entry.details['turn_id'] == asst_turn['id']
    assert refusal_entry.details['syllabus_statement_quoted'] is True
    assert refusal_entry.details['instruction_version'] == PROJECT_BASE_INSTRUCTIONS_VERSION
    assert entries[2].details['policy_decline_entry_ids'] == [refusal_entry.entry_id]

    # Reloaded chat from SQLite preserves policy_declines.
    reloaded = get_project_chat(lib, proj['id'], chat['id'])
    assert reloaded['turns'][-1]['policy_declines'][0]['rule'] == rule_key
    assert reloaded['turns'][-1]['policy_declines'][0]['work_record_seq'] == refusal_entry.seq


def test_prose_refusal_and_invalid_tool_calls_never_fabricate_policy_refusals(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    course = create_course(lib, title='PHIL 210', term='Fall 2026')
    proj = create_project(
        lib,
        title='Negative Refusal Check',
        course_id=course['id'],
        work_record_enabled=True,
    )
    chat = create_project_chat(lib, proj['id'], title='Prose and invalid tool checks')

    # 1. Prose-only decline without tool call -> 0 agent_policy_refusal entries!
    prose_provider = _ScriptedDeclineProvider([
        _reply_response('I decline to write text for your paper because that violates the rules.'),
    ])
    res_prose = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Write my introduction.',
        keychain=keychain,
        adapter=prose_provider,
    )
    assert res_prose['status'] == 'completed'
    assert res_prose['assistant_turn']['policy_declines'] == []
    refusals = [
        e for e in work_record_store(lib).entries(proj['id']) if e.entry_type == 'agent_policy_refusal'
    ]
    assert refusals == []

    # 2. Tool call naming an ALLOWED rule (brainstorming_and_qa) -> rejected in tool result, 0 refusal entries.
    bad_rule_provider = _ScriptedDeclineProvider([
        _decline_tool_response(
            rule='brainstorming_and_qa',
            reason='Mistakenly tried to decline an allowed rule.',
            call_id='call_bad_rule',
        ),
        _reply_response('Sure, here are three brainstorming questions for your topic.'),
    ])
    res_bad = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Help me brainstorm research questions.',
        keychain=keychain,
        adapter=bad_rule_provider,
    )
    assert res_bad['status'] == 'completed'
    assert res_bad['assistant_turn']['policy_declines'] == []
    tool_msgs = [m for m in bad_rule_provider.recorded_requests[1].messages if m.role == 'tool']
    assert json.loads(tool_msgs[0].content)['recorded'] is False
    refusals_after = [
        e for e in work_record_store(lib).entries(proj['id']) if e.entry_type == 'agent_policy_refusal'
    ]
    assert refusals_after == []

    # 3. Direct unit check: unknown tool and missing syllabus quoting gate.
    pol = resolve_chat_policy_for_project(proj)
    unknown_dec, unknown_res = validate_activity_decline_tool_call(
        ToolCall(id='c_unk', name='not_a_real_tool', arguments={'rule': 'outlining'}),
        pol,
    )
    assert unknown_dec is None
    assert unknown_res['recorded'] is False

    # Course has NO syllabus_ai_statement -> even if model claims quoted_syllabus_statement=True, server forces False!
    no_syl_dec, no_syl_res = validate_activity_decline_tool_call(
        ToolCall(
            id='c_nosyl',
            name=DECLINE_ACTIVITY_TOOL_NAME,
            arguments={
                'rule': 'outlining',
                'reason': 'Outlining is disallowed.',
                'quoted_syllabus_statement': True,
            },
        ),
        pol,
    )
    assert no_syl_dec is not None
    assert no_syl_dec['syllabus_statement_present'] is False
    assert no_syl_dec['syllabus_statement_quoted'] is False
    assert no_syl_res['has_syllabus_ai_statement'] is False
    assert 'syllabus_ai_statement' not in no_syl_res


def test_single_shot_multi_rule_streaming_regenerate_and_unrecorded_declines(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    course = create_course(
        lib,
        title='HIST 305',
        term='Fall 2026',
        syllabus_ai_statement='No AI outlines or essay prose.',
    )
    proj_rec = create_project(lib, title='Recorded Multi', course_id=course['id'], work_record_enabled=True)
    chat_rec = create_project_chat(lib, proj_rec['id'], title='Multi & Stream')

    # Single-shot multi-rule decline + duplicate rule deduplication.
    single_shot_resp = CompletionResponse(
        provider='openai',
        model='gpt-6.2-sol',
        requested_model='gpt-6.2-sol',
        text='I cannot create an outline or write paper prose. Your syllabus states: "No AI outlines or essay prose."',
        tool_calls=(
            ToolCall(
                id='c1',
                name=DECLINE_ACTIVITY_TOOL_NAME,
                arguments={'rule': 'outlining', 'reason': 'No outlining.', 'quoted_syllabus_statement': True},
            ),
            ToolCall(
                id='c2',
                name=DECLINE_ACTIVITY_TOOL_NAME,
                arguments={'rule': 'writing_paper_text', 'reason': 'No writing prose.', 'quoted_syllabus_statement': True},
            ),
            ToolCall(
                id='c3',
                name=DECLINE_ACTIVITY_TOOL_NAME,
                arguments={'rule': 'outlining', 'reason': 'Duplicate outlining call.'},
            ),
        ),
        usage=TokenUsage(input_tokens=150, output_tokens=60, total_tokens=210),
        finish_reason='stop',
    )
    p1 = _ScriptedDeclineProvider([single_shot_resp])
    res1 = send_project_chat_message(
        lib,
        proj_rec['id'],
        chat_rec['id'],
        'Write an outline and first paragraph.',
        keychain=keychain,
        adapter=p1,
    )
    assert len(p1.recorded_requests) == 1
    assert [d['rule'] for d in res1['assistant_turn']['policy_declines']] == [
        'outlining',
        'writing_paper_text',
    ]

    # Streaming 2-step decline + Regenerate decline.
    p_stream = _ScriptedDeclineProvider([
        _decline_tool_response(rule='outlining', reason='Streamed outlining decline.'),
        _reply_response('Streamed calm decline quoting: "No AI outlines or essay prose."'),
    ])
    events = list(
        stream_project_chat_message(
            lib,
            proj_rec['id'],
            chat_rec['id'],
            'Make a section-by-section outline.',
            stream=True,
            keychain=keychain,
            adapter=p_stream,
        )
    )
    assert any(ev.get('type') == 'status' and ev.get('stage') == 'declining' for ev in events)
    done_ev = next(ev for ev in events if ev.get('type') == 'done')
    assert done_ev['policy']['disallowed_activity_rules'] == ['outlining', 'writing_paper_text']
    assert done_ev['assistant_turn']['policy_declines'][0]['rule'] == 'outlining'

    # Regenerate with decline.
    p_regen = _ScriptedDeclineProvider([
        _decline_tool_response(rule='outlining', reason='Regenerated outlining decline.'),
        _reply_response('Regenerated decline reply.'),
    ])
    regen_events = list(
        stream_project_chat_regenerate(
            lib,
            proj_rec['id'],
            chat_rec['id'],
            done_ev['assistant_turn']['id'],
            stream=True,
            keychain=keychain,
            adapter=p_regen,
        )
    )
    regen_done = next(ev for ev in regen_events if ev.get('type') == 'done')
    assert regen_done['assistant_turn']['policy_declines'][0]['rule'] == 'outlining'
    assert regen_done['assistant_turn']['regenerates_turn_id'] == done_ev['assistant_turn']['id']

    # Unrecorded project: work record stays off (0 entries) while UI turn still preserves policy_declines.
    proj_unrec = create_project(lib, title='Unrecorded Rules', course_id=course['id'], work_record_enabled=False)
    chat_unrec = create_project_chat(lib, proj_unrec['id'], title='Unrecorded chat')
    p_unrec = _ScriptedDeclineProvider([
        _decline_tool_response(rule='writing_paper_text', reason='Unrecorded writing decline.'),
        _reply_response('Cannot write paper text even when work record is off.'),
    ])
    res_unrec = send_project_chat_message(
        lib,
        proj_unrec['id'],
        chat_unrec['id'],
        'Draft my conclusion.',
        keychain=keychain,
        adapter=p_unrec,
    )
    assert res_unrec['assistant_turn']['work_record_recorded'] is False
    assert res_unrec['assistant_turn']['policy_declines'][0]['rule'] == 'writing_paper_text'
    assert res_unrec['assistant_turn']['policy_declines'][0]['work_record_entry_id'] is None
    assert work_record_store(lib).entries(proj_unrec['id']) == []


def test_forbid_all_ai_blocks_project_and_course_scopes_in_code_with_zero_spend(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    budget = AssistantBudget(lib.state)

    # 1. Course scope helper blocks in code.
    strict_course = create_course(
        lib,
        title='LATN 301',
        term='Fall 2026',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    course_policy = resolve_chat_policy_for_course(strict_course)
    assert course_policy['forbid_all_ai'] is True
    assert course_policy['tool_rule_enforcement_label'] == TOOL_RULE_ENFORCEMENT_LABEL
    with pytest.raises(PrivateChatConflictError) as exc_course:
        assert_chat_scope_allows_ai(course_policy)
    assert exc_course.value.code == 'ai_policy_forbidden'
    assert 'forbid_all_ai' in str(exc_course.value)

    # 2. Inherited Course forbid_all_ai blocks Project chat send in code, spends $0, records refusal entry once.
    proj_inherited = create_project(
        lib,
        title='Latin Translation Paper',
        course_id=strict_course['id'],
        work_record_enabled=True,
    )
    ws = project_chat_workspace_view(lib, proj_inherited['id'], keychain=keychain)
    assert ws['policy']['forbid_all_ai'] is True
    assert ws['policy']['forbid_all_ai_source'] == 'course'
    assert ws['assistant']['can_chat'] is False
    assert 'course' in ws['assistant']['blocker_reason'].lower()

    chat = create_project_chat(lib, proj_inherited['id'], title='Blocked by course')
    provider = _ScriptedDeclineProvider([_reply_response('Should never run.')])
    with pytest.raises(PrivateChatConflictError) as exc_send:
        send_project_chat_message(
            lib,
            proj_inherited['id'],
            chat['id'],
            'Help me translate line 1.',
            request_id='chat_req_forbid_01',
            keychain=keychain,
            adapter=provider,
        )
    assert exc_send.value.code == 'ai_policy_forbidden'
    assert getattr(exc_send.value, 'recorded_policy')['forbid_all_ai'] is True
    assert len(provider.recorded_requests) == 0
    assert budget.meter()['spent_or_reserved_usd'] == '0'

    entries = work_record_store(lib).entries(proj_inherited['id'])
    refusal_entries = [e for e in entries if e.entry_type == 'agent_policy_refusal']
    assert len(refusal_entries) == 1
    assert refusal_entries[0].details['rule'] == 'forbid_all_ai'
    assert refusal_entries[0].details['enforcement'] == 'code'
    assert verify_project_work_record(lib, proj_inherited['id'])['valid'] is True

    # Retrying the same request_id is idempotent (no duplicate refusal entry).
    with pytest.raises(PrivateChatConflictError):
        send_project_chat_message(
            lib,
            proj_inherited['id'],
            chat['id'],
            'Help me translate line 1.',
            request_id='chat_req_forbid_01',
            keychain=keychain,
            adapter=provider,
        )
    refusal_entries_2 = [
        e for e in work_record_store(lib).entries(proj_inherited['id']) if e.entry_type == 'agent_policy_refusal'
    ]
    assert len(refusal_entries_2) == 1


def test_mid_chat_rule_changes_overrides_toctou_and_step2_budget_exhaustion(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    course = create_course(
        lib,
        title='REL 315',
        term='Fall 2026',
        syllabus_ai_statement='Outlines require instructor permission.',
    )
    proj = create_project(
        lib,
        title='Mid-Chat Policy Project',
        course_id=course['id'],
        work_record_enabled=True,
    )
    chat = create_project_chat(lib, proj['id'], title='Rule change chat')

    # Turn 1: outlining disallowed -> decline recorded.
    p1 = _ScriptedDeclineProvider([
        _decline_tool_response(rule='outlining', reason='Course disallows outlining.'),
        _reply_response('Cannot create an outline. Your syllabus says: "Outlines require instructor permission."'),
    ])
    r1 = send_project_chat_message(
        lib, proj['id'], chat['id'], 'Create an outline.', keychain=keychain, adapter=p1
    )
    assert r1['assistant_turn']['policy_declines'][0]['rule'] == 'outlining'

    # Mid-chat: instructor grants written exception -> author records override for outlining.
    ov = record_project_ai_override(
        lib,
        proj['id'],
        rule='outlining',
        reason='Instructor approved an outline check in office hours.',
    )
    override_id = ov['override']['id']

    # Turn 2 in SAME chat: outlining is now Allowed (source=overridden) and excluded from decline tool enum!
    p2 = _ScriptedDeclineProvider([_reply_response('Here is feedback on an outline structure.')])
    r2 = send_project_chat_message(
        lib, proj['id'], chat['id'], 'Now let us outline section 2.', keychain=keychain, adapter=p2
    )
    assert r2['status'] == 'completed'
    assert r2['policy']['effective_activity_rules']['outlining'] is True
    assert r2['policy']['activity_rule_sources']['outlining'] == 'overridden'
    p2_decline = next(t for t in p2.recorded_requests[0].tools if t.name == DECLINE_ACTIVITY_TOOL_NAME)
    assert p2_decline.parameters['properties']['rule']['enum'] == ['writing_paper_text']

    # Mid-chat: revoke override -> outlining becomes disallowed again on Turn 3!
    revoke_project_ai_override(lib, proj['id'], override_id, reason='Outline phase finished.')
    p3 = _ScriptedDeclineProvider([
        _decline_tool_response(rule='outlining', reason='Override was revoked; outlining disallowed again.'),
        _reply_response('Outlining is disallowed again after revoking the override.'),
    ])
    r3 = send_project_chat_message(
        lib, proj['id'], chat['id'], 'Build another outline.', keychain=keychain, adapter=p3
    )
    assert r3['policy']['effective_activity_rules']['outlining'] is False
    assert r3['assistant_turn']['policy_declines'][0]['rule'] == 'outlining'

    entry_types = [e.entry_type for e in work_record_store(lib).entries(proj['id'])]
    assert 'policy_override_recorded' in entry_types
    assert 'policy_override_revoked' in entry_types
    assert entry_types.count('agent_policy_refusal') == 2
    assert entry_types.index('agent_policy_refusal') < entry_types.index('policy_override_recorded')
    assert entry_types.index('policy_override_recorded') < entry_types.index('policy_override_revoked')

    # TOCTOU check: mutating policy inside validate_request before lock raises policy_changed with 0 calls.
    standalone = create_project(lib, title='TOCTOU Project', work_record_enabled=True)
    chat_toctou = create_project_chat(lib, standalone['id'], title='TOCTOU chat')

    class _MutatingDuringValidateProvider(FakeAssistantProvider):
        def validate_request(self, request: CompletionRequest) -> None:
            update_project(
                lib,
                standalone['id'],
                ai_activity_rules={
                    'brainstorming_and_qa': True,
                    'outlining': True,
                    'draft_feedback': True,
                    'writing_paper_text': False,
                },
            )

    mut_provider = _MutatingDuringValidateProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
        default_reply_text='Never called.',
    )
    with pytest.raises(PrivateChatConflictError) as exc_toctou:
        send_project_chat_message(
            lib,
            standalone['id'],
            chat_toctou['id'],
            'Test TOCTOU guard.',
            keychain=keychain,
            adapter=mut_provider,
        )
    assert exc_toctou.value.code == 'policy_changed'
    assert getattr(exc_toctou.value, 'recorded_policy')['effective_activity_rules']['writing_paper_text'] is False
    assert len(mut_provider.calls) == 0

    # Step-2 budget exhaustion: enough budget for Call 1 decline, insufficient for Call 2 follow-up.
    lib2, kc2 = _setup_library(tmp_path / 'tight', budget_usd='0.10')
    c2 = create_course(lib2, title='Tight Budget Course', term='Fall 2026')
    p_tight = create_project(lib2, title='Tight Budget Project', course_id=c2['id'], work_record_enabled=True)
    ch_tight = create_project_chat(lib2, p_tight['id'], title='Tight budget chat')

    class _ExhaustAfterCall1Budget(AssistantBudget):
        def __init__(self, state_dir: Path) -> None:
            super().__init__(state_dir)
            self._reserve_calls = 0

        def reserve(self, cfg, model_sel, request, *, request_id, before_reserve=None):
            self._reserve_calls += 1
            if self._reserve_calls >= 2:
                raise AssistantBudgetExceededError(
                    'Monthly limit reached before follow-up reply.',
                    period=self.meter()['period'],
                    limit_usd='0.10',
                    spent_or_reserved_usd='0.10',
                    remaining_usd='0',
                    required_usd='0.05',
                    suggested_raise_usd='10',
                    can_raise=True,
                )
            return super().reserve(cfg, model_sel, request, request_id=request_id, before_reserve=before_reserve)

    tight_budget = _ExhaustAfterCall1Budget(lib2.state)
    p_step2 = _ScriptedDeclineProvider([
        _decline_tool_response(rule='outlining', reason='Outlining blocked before step 2 exhaustion.'),
        _reply_response('Never reached.'),
    ])
    with pytest.raises(AssistantBudgetExceededError) as exc_b2:
        send_project_chat_message(
            lib2,
            p_tight['id'],
            ch_tight['id'],
            'Please outline my paper.',
            keychain=kc2,
            adapter=p_step2,
            budget=tight_budget,
        )
    assert getattr(exc_b2.value, 'recorded_assistant_turn')['status'] == 'failed'
    assert getattr(exc_b2.value, 'recorded_assistant_turn')['policy_declines'][0]['rule'] == 'outlining'
    assert verify_project_work_record(lib2, p_tight['id'])['valid'] is True


def test_exports_record_packet_and_redaction_with_policy_refusals(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    syllabus = 'Do not use AI to write essay prose for this assignment.'
    course = create_course(
        lib,
        title='HIST 490',
        term='Fall 2026',
        syllabus_ai_statement=syllabus,
    )
    proj = create_project(
        lib,
        title='Export Refusals Project',
        course_id=course['id'],
        work_record_enabled=True,
    )
    chat = create_project_chat(lib, proj['id'], title='Drafting policy chat')
    secret_phrase = 'PrivateReasonToken9942'
    provider = _ScriptedDeclineProvider([
        _decline_tool_response(
            rule='writing_paper_text',
            reason=f'Declined essay prose request mentioning {secret_phrase}.',
            quoted_syllabus_statement=True,
        ),
        _reply_response(
            f'I cannot write paper prose. Your syllabus states: "{syllabus}" Let us brainstorm instead.'
        ),
    ])
    send_project_chat_message(
        lib, proj['id'], chat['id'], 'Write my opening paragraph.', keychain=keychain, adapter=provider
    )

    # 1. Unredacted Markdown & HTML exports show refusal count, refusal entry, and linked turn decline.
    md_exp = export_project_work_record(lib, proj['id'], fmt='markdown')
    html_exp = export_project_work_record(lib, proj['id'], fmt='html')
    assert 'Policy refusals & activity-rule declines:** 1' in md_exp['content']
    assert 'Policy decline recorded' in md_exp['content']
    assert 'Writing text for your paper' in md_exp['content']
    assert 'Course syllabus AI statement quoted' in md_exp['content']
    assert 'Policy refusals &amp; activity-rule declines' in html_exp['content']
    assert 'Policy decline (Entry #' in html_exp['content']
    assert 'Instruction the assistant follows' in html_exp['content']

    # 2. Unredacted Record packet verifies cleanly and includes policy refusals.
    bundle_ok = export_project_submission_bundle(lib, proj['id'])
    ver_ok = verify_bundle_zip(bundle_ok['zip_bytes'])
    assert ver_ok['valid'] is True
    with zipfile.ZipFile(io.BytesIO(bundle_ok['zip_bytes']), 'r') as zf:
        index_md_ok = zf.read('index.md').decode('utf-8')
        index_html_ok = zf.read('index.html').decode('utf-8')
    assert 'Policy refusals & activity-rule declines:** 1' in index_md_ok
    assert 'Policy refusals &amp; activity-rule declines' in index_html_ok
    assert 'Writing text for your paper' in index_md_ok

    # 3. Redact the secret phrase inside the refusal entry's details.reason -> ZERO leak in MD, HTML, AND Record packet!
    entries = work_record_store(lib).entries(proj['id'])
    refusal_entry = next(e for e in entries if e.entry_type == 'agent_policy_refusal')
    raw_reason = str(refusal_entry.details['reason'])
    start_idx = raw_reason.index(secret_phrase)
    redact_project_entry(
        lib,
        proj['id'],
        entry_id=refusal_entry.entry_id,
        field='details.reason',
        start=start_idx,
        end=start_idx + len(secret_phrase),
        reason='Remove private phrase from decline reason.',
    )

    md_red = export_project_work_record(lib, proj['id'], fmt='markdown')['content']
    html_red = export_project_work_record(lib, proj['id'], fmt='html')['content']
    assert secret_phrase not in md_red
    assert secret_phrase not in html_red

    bundle_red = export_project_submission_bundle(lib, proj['id'])
    with zipfile.ZipFile(io.BytesIO(bundle_red['zip_bytes']), 'r') as zf:
        index_md_red = zf.read('index.md').decode('utf-8')
        index_html_red = zf.read('index.html').decode('utf-8')
    assert secret_phrase not in index_md_red
    assert secret_phrase not in index_html_red
    assert verify_bundle_zip(bundle_red['zip_bytes'])['valid'] is True


def test_http_api_exposes_policy_declines_and_forbid_all_ai_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    lib, keychain = _setup_library(tmp_path)
    course = create_course(
        lib,
        title='ENGL 220',
        term='Fall 2026',
        syllabus_ai_statement='No AI outlines allowed.',
    )
    proj = create_project(
        lib,
        title='HTTP Policy Project',
        course_id=course['id'],
        work_record_enabled=True,
    )
    provider = _ScriptedDeclineProvider([
        _decline_tool_response(rule='outlining', reason='Course policy disallows outlining.'),
        _reply_response('I cannot create an outline. Your syllabus says: "No AI outlines allowed."'),
        _decline_tool_response(rule='writing_paper_text', reason='Course policy disallows essay prose.'),
        _reply_response('I cannot write paper prose. Your syllabus says: "No AI outlines allowed."'),
    ])
    monkeypatch.setattr('book_library.assistant.project_chat._resolve_adapter', lambda *_args, **_kw: provider)

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://127.0.0.1:8765')
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    csrf = boot.json()['csrf']
    headers = {
        'Origin': 'http://127.0.0.1:8765',
        'X-CSRF-Token': csrf,
        'Content-Type': 'application/json',
    }

    # 1. Workspace includes effective policy + 4 activity rules + syllabus statement.
    ws_resp = client.get(f'/api/projects/{proj["id"]}/chats')
    assert ws_resp.status_code == 200
    ws_data = ws_resp.json()
    assert ws_data['policy']['forbid_all_ai'] is False
    assert ws_data['policy']['activity_rule_enforcement_label'] == ACTIVITY_RULE_ENFORCEMENT_LABEL
    assert ws_data['policy']['syllabus_ai_statement'] == 'No AI outlines allowed.'
    assert len(ws_data['policy']['activity_rules']) == 4

    # 2. Create chat and send a message triggering a decline.
    created = client.post(f'/api/projects/{proj["id"]}/chats', json={'title': 'API Decline'}, headers=headers)
    assert created.status_code == 200
    chat_id = created.json()['id']

    sent = client.post(
        f'/api/projects/{proj["id"]}/chats/{chat_id}/messages',
        json={'message': 'Build me an outline.'},
        headers=headers,
    )
    assert sent.status_code == 200
    sent_data = sent.json()
    assert sent_data['status'] == 'completed'
    assert sent_data['policy']['disallowed_activity_rules'] == ['outlining', 'writing_paper_text']
    assert sent_data['assistant_turn']['policy_declines'][0]['rule'] == 'outlining'

    # 2b. Stream endpoint emits NDJSON declining status + done with policy and policy_declines.
    streamed = client.post(
        f'/api/projects/{proj["id"]}/chats/{chat_id}/messages/stream',
        json={'message': 'Write my first paragraph.'},
        headers=headers,
    )
    assert streamed.status_code == 200
    ndjson_events = [json.loads(line) for line in streamed.text.splitlines() if line.strip()]
    done_ev = next(ev for ev in ndjson_events if ev.get('type') == 'done')
    assert done_ev['policy']['disallowed_activity_rules'] == ['outlining', 'writing_paper_text']
    assert done_ev['assistant_turn']['policy_declines'][0]['rule'] == 'writing_paper_text'

    # 3. Tighten project policy to forbid_all_ai -> HTTP 409 ai_policy_forbidden on send AND regenerate!
    update_project(lib, proj['id'], ai_policy_restrictions={'forbid_all_ai': True})
    blocked = client.post(
        f'/api/projects/{proj["id"]}/chats/{chat_id}/messages',
        json={'message': 'Should be blocked.'},
        headers=headers,
    )
    assert blocked.status_code == 409
    blocked_data = blocked.json()
    assert blocked_data['code'] == 'ai_policy_forbidden'
    assert blocked_data['policy']['forbid_all_ai'] is True

    blocked_regen = client.post(
        f'/api/projects/{proj["id"]}/chats/{chat_id}/regenerate',
        json={'turn_id': sent_data['assistant_turn']['id']},
        headers=headers,
    )
    assert blocked_regen.status_code == 409
    assert blocked_regen.json()['code'] == 'ai_policy_forbidden'
    assert blocked_regen.json()['policy']['forbid_all_ai'] is True


def test_outgoing_check_blocks_and_sanitizes_restricted_policy_texts_on_send_and_regenerate(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path, with_restricted_book=True)
    course = create_course(
        lib,
        title='HIST 420',
        term='Fall 2026',
        syllabus_ai_statement=f'No AI outlines. Sample restricted line: {RESTRICTED_POLICY_QUOTE}',
    )
    proj = create_project(
        lib,
        title='Policy Outgoing Check Project',
        course_id=course['id'],
        ai_policy=f'Project note echoing restricted line: {RESTRICTED_POLICY_QUOTE}',
        work_record_enabled=True,
    )
    chat = create_project_chat(lib, proj['id'], title='Policy text check')

    # 1. Ordinary prompt with NO restricted text still triggers outgoing_check_required because policy texts match.
    provider = _ScriptedDeclineProvider([_reply_response('Should not be called before decision.')])
    blocked = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Help me brainstorm two research questions.',
        keychain=keychain,
        adapter=provider,
    )
    assert blocked['status'] == 'outgoing_check_required'
    assert blocked['allow_send_anyway'] is False
    assert blocked['outgoing_check']['match_count'] >= 2
    match_ids = [m['match_id'] for m in blocked['outgoing_check']['matches']]
    assert any(mid.startswith('pol_syl_') for mid in match_ids)
    assert any(mid.startswith('pol_note_') for mid in match_ids)
    assert len(provider.recorded_requests) == 0
    assert AssistantBudget(lib.state).meter()['spent_or_reserved_usd'] == '0'
    for entry in work_record_store(lib).entries(proj['id']):
        assert RESTRICTED_POLICY_QUOTE not in json.dumps(entry.to_dict(), ensure_ascii=False)

    # 2. Choosing withhold sends ONLY placeholders in system_prompt and tool_result, restores locally, never leaks to record/exports.
    decline_provider = _ScriptedDeclineProvider([
        _decline_tool_response(
            rule='outlining',
            reason='Outlining is disallowed by the course policy.',
            quoted_syllabus_statement=True,
        ),
        _reply_response(
            'I cannot create an outline. Course syllabus states: '
            '"No AI outlines. Sample restricted line: [Quotation 1, kept on this computer]"'
        ),
    ])
    sent = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Build an outline for my essay.',
        outgoing_decision='withhold',
        keychain=keychain,
        adapter=decline_provider,
    )
    assert sent['status'] == 'completed'
    assert len(decline_provider.recorded_requests) == 2
    req1, req2 = decline_provider.recorded_requests
    assert RESTRICTED_POLICY_QUOTE not in (req1.system_prompt or '')
    assert '[Quotation 1, kept on this computer]' in (req1.system_prompt or '')
    assert '[Quotation 2, kept on this computer]' in (req1.system_prompt or '')
    assert RESTRICTED_POLICY_QUOTE not in (req2.system_prompt or '')
    tool_msg = next(m for m in req2.messages if m.role == 'tool')
    tool_data = json.loads(tool_msg.content)
    assert RESTRICTED_POLICY_QUOTE not in tool_data['syllabus_ai_statement']
    assert '[Quotation 1, kept on this computer]' in tool_data['syllabus_ai_statement']

    # Local display restores the withheld syllabus quotation; work record entries and exported chat section stay placeholder-only!
    assert RESTRICTED_POLICY_QUOTE in sent['assistant_turn']['content']
    assert sent['assistant_turn']['policy_declines'][0]['syllabus_statement_quoted'] is True
    for entry in work_record_store(lib).entries(proj['id']):
        assert RESTRICTED_POLICY_QUOTE not in json.dumps(entry.to_dict(), ensure_ascii=False)
    md_out = export_project_work_record(lib, proj['id'], fmt='markdown')['content']
    assert '## Project assistant chats (complete record, all branches)' in md_out
    chat_md_section = md_out.split('## Project assistant chats (complete record, all branches)', 1)[1]
    assert 'Quotation 1, kept on this computer' in chat_md_section
    assert RESTRICTED_POLICY_QUOTE not in chat_md_section

    # 3. Regenerating without outgoing_decision also blocks on policy text; removing clears restricted text cleanly.
    regen_provider = _ScriptedDeclineProvider([_reply_response('Regenerated brainstorming reply.')])
    regen_blocked = regenerate_project_chat_reply(
        lib,
        proj['id'],
        chat['id'],
        sent['assistant_turn']['id'],
        keychain=keychain,
        adapter=regen_provider,
    )
    assert regen_blocked['status'] == 'outgoing_check_required'
    assert regen_blocked['allow_send_anyway'] is False
    assert len(regen_provider.recorded_requests) == 0

    regen_removed = regenerate_project_chat_reply(
        lib,
        proj['id'],
        chat['id'],
        sent['assistant_turn']['id'],
        outgoing_decision='remove',
        keychain=keychain,
        adapter=regen_provider,
    )
    assert regen_removed['status'] == 'completed'
    assert len(regen_provider.recorded_requests) == 1
    assert RESTRICTED_POLICY_QUOTE not in (regen_provider.recorded_requests[0].system_prompt or '')


def test_decline_followup_adapter_payload_conformance_and_step2_tool_guard(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    syllabus = 'No AI outlines permitted for this assignment.'
    course = create_course(lib, title='PHIL 330', term='Fall 2026', syllabus_ai_statement=syllabus)
    proj = create_project(lib, title='Adapter Payload Conformance', course_id=course['id'], work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Conformance chat')

    # 1. Capture real Call 1 and Call 2 CompletionRequests from a decline turn and validate all 3 adapter payloads!
    provider = _ScriptedDeclineProvider([
        _decline_tool_response(rule='outlining', reason='Outlining is disallowed.', call_id='call_conform_1'),
        _reply_response(f'Cannot outline. Syllabus: "{syllabus}"'),
    ])
    res = send_project_chat_message(
        lib, proj['id'], chat['id'], 'Outline my paper.', keychain=keychain, adapter=provider
    )
    assert res['status'] == 'completed'
    req1, req2 = provider.recorded_requests

    openai_adapter = OpenAIAdapter()
    claude_adapter = ClaudeAdapter()
    gemini_adapter = GeminiAdapter()

    for step_idx, req in enumerate((req1, req2), start=1):
        oa_req = CompletionRequest(
            model='gpt-6.2-sol',
            messages=req.messages,
            system_prompt=req.system_prompt,
            tools=req.tools,
            max_output_tokens=req.max_output_tokens,
        )
        oa_payload = openai_adapter._build_responses_payload(oa_req)
        assert any(t.get('name') == DECLINE_ACTIVITY_TOOL_NAME for t in oa_payload.get('tools') or [])
        if step_idx == 2:
            item_types = [it.get('type') for it in oa_payload['input'] if isinstance(it, dict)]
            assert 'function_call' in item_types
            assert 'function_call_output' in item_types

        cl_req = CompletionRequest(
            model='claude-sonnet-4-6',
            messages=req.messages,
            system_prompt=req.system_prompt,
            tools=req.tools,
            max_output_tokens=req.max_output_tokens,
        )
        cl_payload = claude_adapter._build_messages_payload(cl_req)
        # Crucial for Claude Messages API: tools MUST stay defined whenever tool_use/tool_result appear.
        assert any(t.get('name') == DECLINE_ACTIVITY_TOOL_NAME for t in cl_payload.get('tools') or [])
        if step_idx == 2:
            block_types = [
                b.get('type')
                for msg in cl_payload['messages']
                if isinstance(msg.get('content'), list)
                for b in msg['content']
                if isinstance(b, dict)
            ]
            assert 'tool_use' in block_types
            assert 'tool_result' in block_types

        gm_req = CompletionRequest(
            model='gemini-2.5-flash',
            messages=req.messages,
            system_prompt=req.system_prompt,
            tools=req.tools,
            max_output_tokens=req.max_output_tokens,
        )
        gm_payload = gemini_adapter._build_generate_content_payload(gm_req)
        assert any(
            fd.get('name') == DECLINE_ACTIVITY_TOOL_NAME
            for fd in (gm_payload.get('tools') or [{}])[0].get('functionDeclarations', [])
        )
        if step_idx == 2:
            part_keys = {
                k
                for content in gm_payload['contents']
                for part in content.get('parts', [])
                if isinstance(part, dict)
                for k in part.keys()
            }
            assert 'functionCall' in part_keys
            assert 'functionResponse' in part_keys

    # 2. Step-2 extra tool call with empty text is bounded (never makes a 3rd call) and returns honest fallback decline reply.
    loop_guard_provider = _ScriptedDeclineProvider([
        _decline_tool_response(
            rule='writing_paper_text',
            reason='Paper writing is disallowed by course policy.',
            offered_alternative='Brainstorming research questions.',
            call_id='call_step1',
        ),
        _decline_tool_response(
            rule='writing_paper_text',
            reason='Redundant step-2 tool call.',
            call_id='call_step2_extra',
        ),
        _reply_response('Should never make a 3rd call.'),
    ])
    res_guard = send_project_chat_message(
        lib, proj['id'], chat['id'], 'Write my paper introduction.', keychain=keychain, adapter=loop_guard_provider
    )
    assert res_guard['status'] == 'completed'
    assert len(loop_guard_provider.recorded_requests) == 2
    assert syllabus in res_guard['assistant_turn']['content']
    assert res_guard['assistant_turn']['policy_declines'][0]['rule'] == 'writing_paper_text'
    assert res_guard['assistant_turn']['policy_declines'][0]['syllabus_statement_quoted'] is True


def test_syllabus_statement_quoted_verified_from_actual_reply_and_false_on_missing_or_failed_reply(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    syllabus = 'No AI outlines or drafted prose are allowed in this seminar.'
    course = create_course(lib, title='HIST 301', term='Fall 2026', syllabus_ai_statement=syllabus)
    proj = create_project(lib, title='Quote Verification Project', course_id=course['id'], work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Quote check chat')

    # Case A: Step 1 claims quoted_syllabus_statement=True, but Step 2 omits syllabus -> persisted False!
    p_omitted = _ScriptedDeclineProvider([
        _decline_tool_response(rule='outlining', reason='Outlining disallowed.', quoted_syllabus_statement=True),
        _reply_response('I cannot create an outline under the course rules, but we can brainstorm ideas instead.'),
    ])
    res_omitted = send_project_chat_message(
        lib, proj['id'], chat['id'], 'Make an outline.', keychain=keychain, adapter=p_omitted
    )
    assert res_omitted['assistant_turn']['policy_declines'][0]['syllabus_statement_present'] is True
    assert res_omitted['assistant_turn']['policy_declines'][0]['syllabus_statement_quoted'] is False
    refusal_a = [e for e in work_record_store(lib).entries(proj['id']) if e.entry_type == 'agent_policy_refusal'][-1]
    assert refusal_a.details['syllabus_statement_quoted'] is False

    # Case B: Step 1 claims quoted_syllabus_statement=True, but Step 2 fails with reply_received=False -> persisted False!
    class _FailStep2Provider(_ScriptedDeclineProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            self.recorded_requests.append(request)
            if len(self.recorded_requests) == 1:
                return _decline_tool_response(
                    rule='writing_paper_text',
                    reason='Writing prose disallowed.',
                    quoted_syllabus_statement=True,
                )
            raise ProviderResponseError('Simulated step-2 failure.', provider='openai', model=request.model, uncertain_cost=False)

    with pytest.raises(ProviderResponseError) as exc_fail:
        send_project_chat_message(
            lib, proj['id'], chat['id'], 'Write paragraph one.', keychain=keychain, adapter=_FailStep2Provider([])
        )
    failed_turn = getattr(exc_fail.value, 'recorded_assistant_turn')
    assert failed_turn['reply_received'] is False
    assert failed_turn['policy_declines'][0]['syllabus_statement_quoted'] is False
    refusal_b = [e for e in work_record_store(lib).entries(proj['id']) if e.entry_type == 'agent_policy_refusal'][-1]
    assert refusal_b.details['syllabus_statement_quoted'] is False

    # Case C: Step 1 sets quoted_syllabus_statement=False, but Step 2 verbatim-quotes syllabus in blockquote -> persisted True!
    p_actual = _ScriptedDeclineProvider([
        _decline_tool_response(rule='outlining', reason='Outlining disallowed.', quoted_syllabus_statement=False),
        _reply_response(f'I cannot outline this paper. As the syllabus says:\n\n> “{syllabus}”'),
    ])
    res_actual = send_project_chat_message(
        lib, proj['id'], chat['id'], 'Give me a section outline.', keychain=keychain, adapter=p_actual
    )
    assert res_actual['assistant_turn']['policy_declines'][0]['syllabus_statement_quoted'] is True
    refusal_c = [e for e in work_record_store(lib).entries(proj['id']) if e.entry_type == 'agent_policy_refusal'][-1]
    assert refusal_c.details['syllabus_statement_quoted'] is True
    assert reply_quotes_syllabus_statement(f'> {syllabus}', syllabus) is True
    assert reply_quotes_syllabus_statement('Outlines are not allowed.', syllabus) is False


@pytest.mark.parametrize('provider_id', ['openai', 'claude', 'gemini'])
def test_production_adapters_stream_complete_with_decline_tool_and_cancellation(provider_id: str):
    decline_tool = build_activity_decline_tool({
        'forbid_all_ai': False,
        'disallowed_activity_rules': ['outlining'],
        'syllabus_ai_statement': 'No AI outlines.',
    })
    assert decline_tool is not None

    model_by_provider = {
        'openai': 'gpt-6.2-sol',
        'claude': 'claude-sonnet-4-6',
        'gemini': 'gemini-2.5-flash',
    }
    req = CompletionRequest(
        model=model_by_provider[provider_id],
        system_prompt='Test system instructions.',
        messages=(ChatMessage(role='user', content='Hello'),),
        tools=(decline_tool,),
        max_output_tokens=256,
    )

    def _sse_bytes(events: list[tuple[str | None, dict[str, Any]]]) -> bytes:
        chunks: list[str] = []
        for ev_name, payload in events:
            if ev_name:
                chunks.append(f'event: {ev_name}\n')
            chunks.append(f'data: {json.dumps(payload)}\n\n')
        return ''.join(chunks).encode('utf-8')

    if provider_id == 'openai':
        allowed_sse = _sse_bytes([
            ('response.output_text.delta', {'type': 'response.output_text.delta', 'delta': 'Hello '}),
            ('response.output_text.delta', {'type': 'response.output_text.delta', 'delta': 'world!'}),
            ('response.completed', {
                'type': 'response.completed',
                'response': {
                    'id': 'resp_1',
                    'model': 'gpt-6.2-sol',
                    'status': 'completed',
                    'output': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Hello world!'}]}],
                    'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15},
                },
            }),
        ])
        tool_args = json.dumps({'rule': 'outlining', 'reason': 'Outlining is disallowed.'})
        tool_sse = _sse_bytes([
            ('response.output_item.done', {
                'type': 'response.output_item.done',
                'item': {'type': 'function_call', 'call_id': 'call_oa_1', 'name': DECLINE_ACTIVITY_TOOL_NAME, 'arguments': tool_args},
            }),
            ('response.completed', {
                'type': 'response.completed',
                'response': {
                    'id': 'resp_2',
                    'model': 'gpt-6.2-sol',
                    'status': 'completed',
                    'output': [{'type': 'function_call', 'call_id': 'call_oa_1', 'name': DECLINE_ACTIVITY_TOOL_NAME, 'arguments': tool_args}],
                    'usage': {'input_tokens': 12, 'output_tokens': 8, 'total_tokens': 20},
                },
            }),
        ])
        make_adapter = lambda tr: OpenAIAdapter(transport=tr)
    elif provider_id == 'claude':
        allowed_sse = _sse_bytes([
            ('message_start', {'type': 'message_start', 'message': {'id': 'msg_1', 'model': 'claude-sonnet-4-6', 'usage': {'input_tokens': 10}}}),
            ('content_block_start', {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}}),
            ('content_block_delta', {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'Hello '}}),
            ('content_block_delta', {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'world!'}}),
            ('content_block_stop', {'type': 'content_block_stop', 'index': 0}),
            ('message_delta', {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': {'output_tokens': 5}}),
            ('message_stop', {'type': 'message_stop'}),
        ])
        tool_sse = _sse_bytes([
            ('message_start', {'type': 'message_start', 'message': {'id': 'msg_2', 'model': 'claude-sonnet-4-6', 'usage': {'input_tokens': 12}}}),
            ('content_block_start', {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 'toolu_1', 'name': DECLINE_ACTIVITY_TOOL_NAME, 'input': {}}}),
            ('content_block_delta', {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': '{"rule":"outlining",'}}),
            ('content_block_delta', {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': '"reason":"Outlining is disallowed."}'}}),
            ('content_block_stop', {'type': 'content_block_stop', 'index': 0}),
            ('message_delta', {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 8}}),
            ('message_stop', {'type': 'message_stop'}),
        ])
        make_adapter = lambda tr: ClaudeAdapter(transport=tr)
    else:
        allowed_sse = _sse_bytes([
            (None, {'modelVersion': 'gemini-2.5-flash', 'candidates': [{'content': {'role': 'model', 'parts': [{'text': 'Hello '}]}}]}),
            (None, {'modelVersion': 'gemini-2.5-flash', 'candidates': [{'content': {'role': 'model', 'parts': [{'text': 'world!'}]}, 'finishReason': 'STOP'}], 'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 5, 'totalTokenCount': 15}}),
        ])
        tool_sse = _sse_bytes([
            (None, {'modelVersion': 'gemini-2.5-flash', 'candidates': [{'content': {'role': 'model', 'parts': [{'functionCall': {'name': DECLINE_ACTIVITY_TOOL_NAME, 'args': {'rule': 'outlining', 'reason': 'Outlining is disallowed.'}}}]}, 'finishReason': 'STOP'}], 'usageMetadata': {'promptTokenCount': 12, 'candidatesTokenCount': 8, 'totalTokenCount': 20}}),
        ])
        make_adapter = lambda tr: GeminiAdapter(transport=tr)

    # A. Allowed streamed reply with decline tool defined -> streams deltas AND registers close hook!
    seen_payloads: list[dict[str, Any]] = []
    def _allowed_handler(http_req: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(http_req.content.decode('utf-8')))
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=allowed_sse)

    deltas: list[str] = []
    close_hooks: list[Any] = []
    adapter_a = make_adapter(httpx.MockTransport(_allowed_handler))
    resp_a = adapter_a.stream_complete(
        req,
        api_key='sk-test-stream-key',
        on_delta=deltas.append,
        register_close_hook=close_hooks.append,
    )
    assert deltas == ['Hello ', 'world!']
    assert resp_a.text == 'Hello world!'
    assert resp_a.tool_calls == ()
    assert len(close_hooks) >= 1
    if provider_id in ('openai', 'claude'):
        assert seen_payloads[0].get('stream') is True

    # B. Cancellation mid-stream works even when request.tools is non-empty!
    cancel_evt = threading.Event()
    deltas_c: list[str] = []
    def _cancel_on_first(chunk: str) -> None:
        deltas_c.append(chunk)
        cancel_evt.set()

    with pytest.raises(ChatRequestCancelledError) as exc_c:
        make_adapter(httpx.MockTransport(_allowed_handler)).stream_complete(
            req,
            api_key='sk-test-stream-key',
            on_delta=_cancel_on_first,
            cancel_event=cancel_evt,
        )
    assert exc_c.value.dispatched is True
    assert deltas_c == ['Hello ']

    # C. Streamed decline tool call parses ToolCall cleanly with finish_reason='tool_calls'!
    def _tool_handler(_http_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=tool_sse)

    resp_t = make_adapter(httpx.MockTransport(_tool_handler)).stream_complete(
        req,
        api_key='sk-test-stream-key',
        on_delta=lambda _d: None,
    )
    assert resp_t.finish_reason == 'tool_calls'
    assert len(resp_t.tool_calls) == 1
    assert resp_t.tool_calls[0].name == DECLINE_ACTIVITY_TOOL_NAME
    assert resp_t.tool_calls[0].arguments == {'rule': 'outlining', 'reason': 'Outlining is disallowed.'}


def test_end_to_end_streaming_allowed_and_decline_via_production_openai_adapter(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    syllabus = 'No AI outlines permitted.'
    course = create_course(lib, title='HIST 430', term='Fall 2026', syllabus_ai_statement=syllabus)
    proj = create_project(lib, title='End-to-End Stream Adapter', course_id=course['id'], work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Live SSE adapter chat')

    def _sse(events: list[tuple[str, dict[str, Any]]]) -> bytes:
        return ''.join(f'event: {ev}\ndata: {json.dumps(data)}\n\n' for ev, data in events).encode('utf-8')

    tool_args = json.dumps({'rule': 'outlining', 'reason': 'Outlining is disallowed by course policy.'})
    call_idx = {'n': 0}
    seen_bodies: list[dict[str, Any]] = []

    def _handler(http_req: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(http_req.content.decode('utf-8')))
        call_idx['n'] += 1
        if call_idx['n'] == 1:
            # Allowed brainstorming streaming reply with decline tool still attached!
            body = _sse([
                ('response.output_text.delta', {'type': 'response.output_text.delta', 'delta': 'Try comparing '}),
                ('response.output_text.delta', {'type': 'response.output_text.delta', 'delta': 'primary charters.'}),
                ('response.completed', {
                    'type': 'response.completed',
                    'response': {
                        'id': 'resp_allow',
                        'model': 'gpt-6.2-sol',
                        'status': 'completed',
                        'output': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Try comparing primary charters.'}]}],
                        'usage': {'input_tokens': 20, 'output_tokens': 10, 'total_tokens': 30},
                    },
                }),
            ])
        elif call_idx['n'] == 2:
            # Disallowed request Call 1: streamed decline tool call
            body = _sse([
                ('response.output_item.done', {
                    'type': 'response.output_item.done',
                    'item': {'type': 'function_call', 'call_id': 'call_e2e_1', 'name': DECLINE_ACTIVITY_TOOL_NAME, 'arguments': tool_args},
                }),
                ('response.completed', {
                    'type': 'response.completed',
                    'response': {
                        'id': 'resp_dec_1',
                        'model': 'gpt-6.2-sol',
                        'status': 'completed',
                        'output': [{'type': 'function_call', 'call_id': 'call_e2e_1', 'name': DECLINE_ACTIVITY_TOOL_NAME, 'arguments': tool_args}],
                        'usage': {'input_tokens': 25, 'output_tokens': 12, 'total_tokens': 37},
                    },
                }),
            ])
        else:
            # Disallowed request Call 2: streamed decline reply quoting syllabus verbatim
            reply_text = f'I cannot create an outline. Your syllabus says: "{syllabus}"'
            body = _sse([
                ('response.output_text.delta', {'type': 'response.output_text.delta', 'delta': 'I cannot create an outline. '}),
                ('response.output_text.delta', {'type': 'response.output_text.delta', 'delta': f'Your syllabus says: "{syllabus}"'}),
                ('response.completed', {
                    'type': 'response.completed',
                    'response': {
                        'id': 'resp_dec_2',
                        'model': 'gpt-6.2-sol',
                        'status': 'completed',
                        'output': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': reply_text}]}],
                        'usage': {'input_tokens': 30, 'output_tokens': 14, 'total_tokens': 44},
                    },
                }),
            ])
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=body)

    prod_adapter = OpenAIAdapter(transport=httpx.MockTransport(_handler))

    # 1. Allowed brainstorming turn streams real SSE deltas while decline tool is defined.
    ev_allow = list(
        stream_project_chat_message(
            lib, proj['id'], chat['id'], 'Give me a brainstorming angle.', stream=True, keychain=keychain, adapter=prod_adapter
        )
    )
    assert [e['text'] for e in ev_allow if e.get('type') == 'delta'] == ['Try comparing ', 'primary charters.']
    assert seen_bodies[0].get('stream') is True
    assert seen_bodies[0].get('tools')

    # 2. Disallowed outlining turn streams decline tool call + step-2 reply over real SSE!
    ev_dec = list(
        stream_project_chat_message(
            lib, proj['id'], chat['id'], 'Write an outline.', stream=True, keychain=keychain, adapter=prod_adapter
        )
    )
    done_dec = next(e for e in ev_dec if e.get('type') == 'done')
    assert done_dec['assistant_turn']['policy_declines'][0]['rule'] == 'outlining'
    assert done_dec['assistant_turn']['policy_declines'][0]['syllabus_statement_quoted'] is True
    assert seen_bodies[1].get('stream') is True
    assert seen_bodies[2].get('stream') is True
    assert seen_bodies[2].get('tools')


def test_course_linked_project_uses_decorated_parent_title_and_never_standalone(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    course = create_course(lib, title='HIST 415: Early Medieval Archives', term='Fall 2026')
    proj = create_project(lib, title='Charter Analysis Essay', course_id=course['id'])

    policy = resolve_chat_policy_for_project(proj)
    assert policy['course_id'] == course['id']
    assert policy['course_title'] == 'HIST 415: Early Medieval Archives'

    ws = project_chat_workspace_view(lib, proj['id'], keychain=keychain)
    assert ws['project']['course_id'] == course['id']
    assert ws['project']['course_title'] == 'HIST 415: Early Medieval Archives'
    assert ws['policy']['course_title'] == 'HIST 415: Early Medieval Archives'

    instructions = build_scoped_chat_instructions(policy)
    assert 'HIST 415: Early Medieval Archives' in instructions
    assert 'Standalone project' not in instructions

    # Even if a synthetic mapping has course_id without course_title/parent_title, never label Standalone.
    fallback_pol = resolve_chat_policy_for_project({'id': 'proj_x', 'title': 'Linked Paper', 'course_id': 'course_99'})
    fallback_instr = build_scoped_chat_instructions(fallback_pol)
    assert 'course_99' in fallback_instr
    assert 'Standalone project' not in fallback_instr


def test_streaming_decline_emits_declining_stage_and_step2_fallback_delta(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    course = create_course(lib, title='ENGL 310', term='Fall 2026', syllabus_ai_statement='No AI outlines.')
    proj = create_project(lib, title='Streaming Decline Project', course_id=course['id'], work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Streaming decline')

    class _PreambleThenNoDeltaProvider(_ScriptedDeclineProvider):
        def stream_complete(self, request: CompletionRequest, *, api_key: str, on_delta=None, cancel_event=None, register_close_hook=None) -> CompletionResponse:
            self.recorded_requests.append(request)
            if len(self.recorded_requests) == 1:
                if on_delta is not None:
                    on_delta('Checking course rules first…')
                return CompletionResponse(
                    provider='openai',
                    model=request.model,
                    requested_model=request.model,
                    text='Checking course rules first…',
                    finish_reason='tool_calls',
                    usage=TokenUsage(input_tokens=30, output_tokens=15, total_tokens=45, complete=True),
                    tool_calls=(
                        ToolCall(
                            id='call_preamble_1',
                            name=DECLINE_ACTIVITY_TOOL_NAME,
                            arguments={'rule': 'outlining', 'reason': 'Outlining is disallowed.'},
                        ),
                    ),
                )
            # Step 2 returns text WITHOUT emitting on_delta chunks -> project_chat emits fallback delta!
            return _reply_response('I cannot create an outline. Your syllabus says: "No AI outlines."')

    events = list(
        stream_project_chat_message(
            lib,
            proj['id'],
            chat['id'],
            'Create an outline.',
            stream=True,
            keychain=keychain,
            adapter=_PreambleThenNoDeltaProvider([]),
        )
    )
    stages = [ev.get('stage') for ev in events if ev.get('type') == 'status']
    assert 'declining' in stages
    declining_idx = next(i for i, ev in enumerate(events) if ev.get('type') == 'status' and ev.get('stage') == 'declining')
    step2_deltas = [ev['text'] for ev in events[declining_idx + 1:] if ev.get('type') == 'delta']
    assert step2_deltas == ['I cannot create an outline. Your syllabus says: "No AI outlines."']


def test_step2_budget_exceeded_reports_call1_sent_and_settled_honestly(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path, budget_usd='10')
    course = create_course(lib, title='REL 404', term='Fall 2026')
    proj = create_project(lib, title='Step2 Budget Copy', course_id=course['id'], work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Step2 budget')

    class _ExhaustStep2Budget(AssistantBudget):
        def reserve(self, cfg, model_sel, request, *, request_id, before_reserve=None):
            if ':s2' in request_id:
                raise AssistantBudgetExceededError(
                    'This request exceeds this month’s assistant budget limit. Nothing was sent.',
                    period=self.meter()['period'],
                    limit_usd='0.06',
                    spent_or_reserved_usd='0.06',
                    remaining_usd='0',
                    required_usd='0.05',
                    suggested_raise_usd='10',
                    can_raise=True,
                )
            return super().reserve(cfg, model_sel, request, request_id=request_id, before_reserve=before_reserve)

    # 1. Send path
    with pytest.raises(AssistantBudgetExceededError) as exc_send:
        send_project_chat_message(
            lib,
            proj['id'],
            chat['id'],
            'Outline my essay.',
            keychain=keychain,
            adapter=_ScriptedDeclineProvider([
                _decline_tool_response(rule='outlining', reason='Outlining disallowed.'),
                _reply_response('Unreachable'),
            ]),
            budget=_ExhaustStep2Budget(lib.state),
        )
    msg_send = exc_send.value.user_message
    assert 'Nothing was sent' not in msg_send
    assert 'sent and settled' in msg_send.lower()
    assert exc_send.value.to_error_payload()['budget']['remaining_usd'] == '0'
    user_turn_id = getattr(exc_send.value, 'recorded_user_turn')['id']

    # 2. Regenerate path
    with pytest.raises(AssistantBudgetExceededError) as exc_regen:
        regenerate_project_chat_reply(
            lib,
            proj['id'],
            chat['id'],
            user_turn_id,
            keychain=keychain,
            adapter=_ScriptedDeclineProvider([
                _decline_tool_response(rule='outlining', reason='Outlining disallowed.'),
                _reply_response('Unreachable'),
            ]),
            budget=_ExhaustStep2Budget(lib.state),
        )
    msg_regen = exc_regen.value.user_message
    assert 'Nothing was sent' not in msg_regen
    assert 'sent and settled' in msg_regen.lower()
    assert exc_regen.value.to_error_payload()['budget']['remaining_usd'] == '0'


def test_cancel_after_step2_reserve_before_dispatch_releases_step2_reservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    lib, keychain = _setup_library(tmp_path, budget_usd='10')
    course = create_course(lib, title='HIST 408', term='Fall 2026')
    proj = create_project(lib, title='Per-Reservation Cancel', course_id=course['id'], work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Cancel step 2')

    cancel_evt = threading.Event()
    real_dispatch = __import__('book_library.assistant.project_chat', fromlist=['_dispatch_provider_call'])._dispatch_provider_call
    dispatch_count = {'n': 0}

    def _cancel_before_step2_dispatch(*args: Any, **kwargs: Any) -> Iterator[Any]:
        dispatch_count['n'] += 1
        if dispatch_count['n'] == 2:
            # Cancel right as step 2 enters _dispatch_provider_call (after step 2 reserved, before worker starts).
            cancel_evt.set()
        yield from real_dispatch(*args, **kwargs)

    monkeypatch.setattr('book_library.assistant.project_chat._dispatch_provider_call', _cancel_before_step2_dispatch)

    provider = _ScriptedDeclineProvider([
        _decline_tool_response(rule='outlining', reason='Outlining disallowed.'),
        _reply_response('Should not dispatch step 2.'),
    ])
    res = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Build an outline.',
        keychain=keychain,
        adapter=provider,
        cancel_event=cancel_evt,
    )
    assert res['status'] == 'stopped'
    assert len(provider.recorded_requests) == 1
    assert res['assistant_turn']['status'] == 'stopped'
    assert res['assistant_turn']['policy_declines'][0]['syllabus_statement_quoted'] is False

    # Inspect the assistant cost ledger: Call 1 settled to actual, Call 2 released_pre_dispatch ($0, NOT uncertain)!
    ledger_path = lib.state / 'assistant-costs.jsonl'
    records = [json.loads(line) for line in ledger_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    step1_rec = [r for r in records if ':s2' not in str(r.get('request_id', ''))][-1]
    step2_rec = [r for r in records if ':s2' in str(r.get('request_id', ''))][-1]
    assert step1_rec['cost_basis'] == 'actual'
    assert step2_rec['cost_basis'] == 'released_pre_dispatch'
    assert Decimal(str(step2_rec['dollars'])) == Decimal('0')
    assert res['settlement']['cost_basis'] == 'actual'
    assert res['settlement']['uncertain'] is False


def test_decline_tool_rejects_missing_blank_or_non_string_reason(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    course = create_course(lib, title='PHIL 220', term='Fall 2026')
    proj = create_project(lib, title='Reason Validation Project', course_id=course['id'], work_record_enabled=True)
    policy = resolve_chat_policy_for_project(proj)

    for bad_args in (
        {'rule': 'outlining'},
        {'rule': 'outlining', 'reason': ''},
        {'rule': 'outlining', 'reason': '   \n\t  '},
        {'rule': 'outlining', 'reason': 42},
        {'rule': 'outlining', 'reason': None},
    ):
        dec, res_payload = validate_activity_decline_tool_call(
            ToolCall(id='c_bad_reason', name=DECLINE_ACTIVITY_TOOL_NAME, arguments=bad_args),
            policy,
        )
        assert dec is None
        assert res_payload['recorded'] is False
        assert 'reason' in res_payload['error'].lower()

    # End-to-end: tool call missing reason appends 0 agent_policy_refusal entries!
    chat = create_project_chat(lib, proj['id'], title='Blank reason test')
    provider = _ScriptedDeclineProvider([
        CompletionResponse(
            provider='openai',
            model='gpt-6.2-sol',
            requested_model='gpt-6.2-sol',
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=30, output_tokens=15, total_tokens=45, complete=True),
            tool_calls=(
                ToolCall(
                    id='call_blank_reason',
                    name=DECLINE_ACTIVITY_TOOL_NAME,
                    arguments={'rule': 'outlining', 'reason': '   '},
                ),
            ),
        ),
        _reply_response('Here are brainstorming questions instead.'),
    ])
    sent = send_project_chat_message(
        lib, proj['id'], chat['id'], 'Help me plan my paper.', keychain=keychain, adapter=provider
    )
    assert sent['status'] == 'completed'
    assert sent['assistant_turn']['policy_declines'] == []
    tool_msg = next(m for m in provider.recorded_requests[1].messages if m.role == 'tool')
    assert json.loads(tool_msg.content)['recorded'] is False
    refusals = [e for e in work_record_store(lib).entries(proj['id']) if e.entry_type == 'agent_policy_refusal']
    assert refusals == []


def test_forbid_all_ai_rejects_nonexistent_or_wrong_project_chat_with_404_and_zero_refusal_entries(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    proj_a = create_project(
        lib,
        title='Strict Project A',
        ai_policy_restrictions={'forbid_all_ai': True},
        work_record_enabled=True,
    )
    proj_b = create_project(lib, title='Other Project B', work_record_enabled=False)
    chat_b = create_project_chat(lib, proj_b['id'], title='Chat owned by B')
    bogus_chat_id = 'chat_00000000000000000001'
    bogus_turn_id = 'turn_00000000000000000001'
    provider = _ScriptedDeclineProvider([_reply_response('Never called.')])

    for bad_cid in (bogus_chat_id, chat_b['id']):
        with pytest.raises(PrivateChatNotFoundError):
            send_project_chat_message(
                lib, proj_a['id'], bad_cid, 'Hello', keychain=keychain, adapter=provider
            )
        with pytest.raises(PrivateChatNotFoundError):
            regenerate_project_chat_reply(
                lib, proj_a['id'], bad_cid, bogus_turn_id, keychain=keychain, adapter=provider
            )

    # HTTP routes also return 404 (not 409) and append 0 refusal entries.
    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://127.0.0.1:8765')
    csrf = client.get('/api/ui/bootstrap').json()['csrf']
    headers = {'Origin': 'http://127.0.0.1:8765', 'X-CSRF-Token': csrf, 'Content-Type': 'application/json'}
    for bad_cid in (bogus_chat_id, chat_b['id']):
        r_send = client.post(f'/api/projects/{proj_a["id"]}/chats/{bad_cid}/messages', json={'message': 'Hi'}, headers=headers)
        assert r_send.status_code == 404
        r_regen = client.post(f'/api/projects/{proj_a["id"]}/chats/{bad_cid}/regenerate', json={'turn_id': bogus_turn_id}, headers=headers)
        assert r_regen.status_code == 404

    assert len(provider.recorded_requests) == 0
    assert work_record_store(lib).entries(proj_a['id']) == []


def test_outgoing_check_blocks_and_sanitizes_restricted_scope_titles_on_send_and_regenerate(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path, with_restricted_book=True)
    course = create_course(
        lib,
        title=f'Seminar on {RESTRICTED_POLICY_QUOTE}',
        term='Fall 2026',
    )
    proj = create_project(
        lib,
        title=f'Paper: {RESTRICTED_POLICY_QUOTE}',
        course_id=course['id'],
        work_record_enabled=True,
    )
    chat = create_project_chat(lib, proj['id'], title='Scope title outgoing check')

    # 1. Ordinary prompt with NO restricted text still blocks because project & course titles match Local only text.
    provider = _ScriptedDeclineProvider([_reply_response('Never called before outgoing decision.')])
    blocked = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Suggest two brainstorming angles for my research topic.',
        keychain=keychain,
        adapter=provider,
    )
    assert blocked['status'] == 'outgoing_check_required'
    assert blocked['allow_send_anyway'] is False
    assert blocked['outgoing_check']['match_count'] >= 2
    match_ids = [m['match_id'] for m in blocked['outgoing_check']['matches']]
    assert any(mid.startswith('pol_proj_') for mid in match_ids)
    assert any(mid.startswith('pol_course_') for mid in match_ids)
    assert len(provider.recorded_requests) == 0
    assert AssistantBudget(lib.state).meter()['spent_or_reserved_usd'] == '0'
    for entry in work_record_store(lib).entries(proj['id']):
        assert RESTRICTED_POLICY_QUOTE not in json.dumps(entry.to_dict(), ensure_ascii=False)

    # 2. Choosing withhold replaces both scope titles with placeholders before sending to provider; restores locally only.
    send_provider = _ScriptedDeclineProvider([
        _reply_response('Great direction for [Quotation 1, kept on this computer].'),
    ])
    sent = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Suggest two brainstorming angles for my research topic.',
        outgoing_decision='withhold',
        keychain=keychain,
        adapter=send_provider,
    )
    assert sent['status'] == 'completed'
    assert len(send_provider.recorded_requests) == 1
    sys_prompt = send_provider.recorded_requests[0].system_prompt or ''
    assert RESTRICTED_POLICY_QUOTE not in sys_prompt
    assert '[Quotation 1, kept on this computer]' in sys_prompt
    assert '[Quotation 2, kept on this computer]' in sys_prompt
    assert RESTRICTED_POLICY_QUOTE in sent['assistant_turn']['content']
    for entry in work_record_store(lib).entries(proj['id']):
        assert RESTRICTED_POLICY_QUOTE not in json.dumps(entry.to_dict(), ensure_ascii=False)
    md_out = export_project_work_record(lib, proj['id'], fmt='markdown')['content']
    chat_md_section = md_out.split('## Project assistant chats (complete record, all branches)', 1)[1]
    assert 'Quotation 1, kept on this computer' in chat_md_section
    assert RESTRICTED_POLICY_QUOTE not in chat_md_section

    # 3. Regenerating also checks scope titles fail-closed; remove clears restricted wording cleanly.
    regen_provider = _ScriptedDeclineProvider([_reply_response('Regenerated brainstorming reply.')])
    regen_blocked = regenerate_project_chat_reply(
        lib,
        proj['id'],
        chat['id'],
        sent['assistant_turn']['id'],
        keychain=keychain,
        adapter=regen_provider,
    )
    assert regen_blocked['status'] == 'outgoing_check_required'
    assert regen_blocked['allow_send_anyway'] is False
    assert len(regen_provider.recorded_requests) == 0

    regen_removed = regenerate_project_chat_reply(
        lib,
        proj['id'],
        chat['id'],
        sent['assistant_turn']['id'],
        outgoing_decision='remove',
        keychain=keychain,
        adapter=regen_provider,
    )
    assert regen_removed['status'] == 'completed'
    assert len(regen_provider.recorded_requests) == 1
    assert RESTRICTED_POLICY_QUOTE not in (regen_provider.recorded_requests[0].system_prompt or '')


def test_crash_between_refusal_commit_and_assistant_turn_write_preserves_declines_on_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from book_library.assistant import project_chat as pc
    from book_library.work_records import work_record_store as wr_store_fn

    lib, keychain = _setup_library(tmp_path)
    syllabus = 'No AI outlines or essay drafting permitted.'
    course = create_course(lib, title='HIST 455', term='Fall 2026', syllabus_ai_statement=syllabus)
    proj = create_project(lib, title='Crash Recovery Declines', course_id=course['id'], work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Crash recovery chat')

    # Case A: Simulate hard crash RIGHT AFTER refusal #0 commits (before refusal #1 and assistant_chat_assistant_turn).
    wr_store = wr_store_fn(lib)
    wr_cls = type(wr_store)
    real_append = wr_cls.append
    crash_state = {'refusal_count': 0, 'crashed': False}

    class _SimulatedHardCrash(BaseException):
        pass

    def _faulty_append(self_store: Any, project_id: str, **kwargs: Any) -> Any:
        entry_type = kwargs.get('entry_type')
        if entry_type == 'agent_policy_refusal':
            crash_state['refusal_count'] += 1
            if crash_state['refusal_count'] == 1:
                return real_append(self_store, project_id, **kwargs)
            if not crash_state['crashed']:
                crash_state['crashed'] = True
                raise _SimulatedHardCrash('Simulated hard crash right after first refusal committed.')
        return real_append(self_store, project_id, **kwargs)

    # First persist a normal user turn + pending_attempt + call _append_assistant_turn_under_writer_locked directly
    # (so no Python except handler cleans up journals — matching a real SIGKILL/power-loss right after refusal #0!).
    from book_library.work_records import _work_records_writer

    user_turn, pinned_rec, live_title, pinned_gen = pc._append_user_turn_live(
        lib,
        project_id=proj['id'],
        chat_id=chat['id'],
        user_turn_id='turn_a0000000000000000001',
        user_content='Write an outline and intro paragraph.',
        user_provider_content='Write an outline and intro paragraph.',
        provider='openai',
        requested_model='gpt-6.2-sol',
        level='everyday',
        parent_turn_id=None,
        replaces_turn_id=None,
        request_id='chat_req_crash_dec_1',
        request_fingerprint='fp_crash_dec_1',
        user_outgoing_meta=None,
        outgoing_events_to_record=[],
        user_restore_map=None,
        history_provider_updates=None,
        user_created_at='2026-12-07T12:00:00Z',
    )
    assert pinned_rec is True
    asst_tid = 'turn_a0000000000000000002'
    attempt_path = pc._journal_attempt_path(lib.state, proj['id'], chat['id'], 'chat_req_crash_dec_1')
    pc._write_journal_atomic(
        lib.state,
        attempt_path,
        {
            'version': 1,
            'kind': 'pending_attempt',
            'attempt_kind': 'send',
            'project_id': proj['id'],
            'chat_id': chat['id'],
            'chat_title': live_title,
            'assistant_turn_id': asst_tid,
            'parent_user_turn_id': user_turn['id'],
            'regenerates_turn_id': None,
            'provider': 'openai',
            'requested_model': 'gpt-6.2-sol',
            'level': 'everyday',
            'instruction_version': PROJECT_BASE_INSTRUCTIONS_VERSION,
            'request_id': 'chat_req_crash_dec_1',
            'request_fingerprint': 'fp_crash_dec_1',
            'outgoing_meta': None,
            'history_provider_updates': None,
            'new_restore_map': None,
            'pinned_record_in_work_record': True,
            'pinned_work_record_generation': pinned_gen,
            'created_at': '2026-12-07T12:00:01Z',
        },
    )
    two_declines = [
        {
            'rule': 'outlining',
            'rule_label': 'Outlining',
            'policy_source': 'course',
            'policy_source_label': 'Course',
            'enforcement': 'instruction',
            'enforcement_label': ACTIVITY_RULE_ENFORCEMENT_LABEL,
            'reason': 'Outlining is disallowed by the course policy.',
            'offered_alternative': 'Brainstorm thesis questions.',
            'syllabus_statement_present': True,
            'syllabus_statement_quoted': True,
            'tool_call_id': 'call_crash_1',
            'work_record_entry_id': None,
            'work_record_seq': None,
        },
        {
            'rule': 'writing_paper_text',
            'rule_label': 'Writing text for your paper',
            'policy_source': 'course',
            'policy_source_label': 'Course',
            'enforcement': 'instruction',
            'enforcement_label': ACTIVITY_RULE_ENFORCEMENT_LABEL,
            'reason': 'Drafting paper text is disallowed by the course policy.',
            'offered_alternative': 'Brainstorm thesis questions.',
            'syllabus_statement_present': True,
            'syllabus_statement_quoted': True,
            'tool_call_id': 'call_crash_2',
            'work_record_entry_id': None,
            'work_record_seq': None,
        },
    ]

    monkeypatch.setattr(wr_cls, 'append', _faulty_append)
    with pytest.raises(_SimulatedHardCrash):
        with _work_records_writer(lib):
            pc._append_assistant_turn_under_writer_locked(
                lib,
                project_id=proj['id'],
                chat_id=chat['id'],
                chat_title=live_title,
                parent_user_turn_id=user_turn['id'],
                regenerates_turn_id=None,
                assistant_content=f'I cannot outline or draft prose. Syllabus: "{syllabus}"',
                assistant_provider_content=f'I cannot outline or draft prose. Syllabus: "{syllabus}"',
                provider='openai',
                requested_model='gpt-6.2-sol',
                reported_model='gpt-6.2-sol',
                level='everyday',
                assistant_status='completed',
                reply_received=True,
                status_reason=None,
                finish_reason='stop',
                request_id='chat_req_crash_dec_1',
                request_fingerprint='fp_crash_dec_1',
                usage={'input_tokens': 40, 'output_tokens': 20, 'total_tokens': 60, 'complete': True},
                settlement=None,
                assistant_outgoing_meta=None,
                history_provider_updates=None,
                new_restore_map=None,
                assistant_created_at='2026-12-07T12:00:02Z',
                policy_declines=two_declines,
                pinned_record_in_work_record=True,
                pinned_work_record_generation=pinned_gen,
                assistant_turn_id=asst_tid,
                attempt_journal_path=attempt_path,
                cost_usd_override='0.001',
                cost_basis_override='actual',
            )

    # Restore real append: right now refusal #0 is committed, refusal #1 & assistant turn are NOT, journals remain on disk!
    monkeypatch.setattr(wr_cls, 'append', real_append)
    pre_entries = wr_store.entries(proj['id'])
    assert [e.entry_type for e in pre_entries] == ['assistant_chat_user_turn', 'agent_policy_refusal']

    # Recovery via get_project_chat reconciles cleanly without duplicating refusal #0 or losing either decline!
    reloaded = get_project_chat(lib, proj['id'], chat['id'])
    assert len(reloaded['turns']) == 2
    rec_asst = reloaded['turns'][1]
    assert rec_asst['id'] == asst_tid
    assert rec_asst['status'] == 'completed'
    assert syllabus in rec_asst['content']
    assert [d['rule'] for d in rec_asst['policy_declines']] == ['outlining', 'writing_paper_text']
    assert all(d['work_record_entry_id'] and isinstance(d['work_record_seq'], int) for d in rec_asst['policy_declines'])

    post_entries = wr_store.entries(proj['id'])
    assert [e.entry_type for e in post_entries] == [
        'assistant_chat_user_turn',
        'agent_policy_refusal',
        'agent_policy_refusal',
        'assistant_chat_assistant_turn',
    ]
    refusal_ids = [e.entry_id for e in post_entries if e.entry_type == 'agent_policy_refusal']
    assert post_entries[-1].details['policy_decline_entry_ids'] == refusal_ids
    assert verify_project_work_record(lib, proj['id'])['valid'] is True
    md_exp = export_project_work_record(lib, proj['id'], fmt='markdown')['content']
    assert 'Policy refusals & activity-rule declines:** 2' in md_exp
    assert 'Outlining' in md_exp and 'Writing text for your paper' in md_exp

    # Case B: Phase 2 recovery when ONLY pending_attempt exists on disk (no turn_write journal) + committed refusal exists.
    user_turn_2, _, _, _ = pc._append_user_turn_live(
        lib,
        project_id=proj['id'],
        chat_id=chat['id'],
        user_turn_id='turn_a0000000000000000003',
        user_content='Second prompt before phase-2 crash.',
        user_provider_content='Second prompt before phase-2 crash.',
        provider='openai',
        requested_model='gpt-6.2-sol',
        level='everyday',
        parent_turn_id=asst_tid,
        replaces_turn_id=None,
        request_id='chat_req_crash_dec_2',
        request_fingerprint='fp_crash_dec_2',
        user_outgoing_meta=None,
        outgoing_events_to_record=[],
        user_restore_map=None,
        history_provider_updates=None,
        user_created_at='2026-12-07T12:05:00Z',
    )
    asst_tid_2 = 'turn_a0000000000000000004'
    from book_library.work_record.models import Actor

    pre_ref_2 = wr_store.append(
        proj['id'],
        actor=Actor.agent('Reading Room Assistant (OpenAI)', actor_id='assistant_openai'),
        entry_type='agent_policy_refusal',
        category='ai_assistance',
        attestation='system_recorded',
        summary='Assistant chat: declined outlining before phase-2 crash',
        details={
            'surface': 'project_assistant_chat',
            'refusal_kind': 'activity_rule_decline',
            'enforcement': 'instruction',
            'enforcement_label': ACTIVITY_RULE_ENFORCEMENT_LABEL,
            'tool_name': DECLINE_ACTIVITY_TOOL_NAME,
            'tool_call_id': 'call_p2_1',
            'rule': 'outlining',
            'rule_label': 'Outlining',
            'scope': 'project_policy',
            'policy_source': 'course',
            'override_allowed': True,
            'reason': 'Outlining disallowed before phase-2 crash.',
            'offered_alternative': '',
            'syllabus_statement_present': True,
            'syllabus_statement_quoted': False,
            'chat_id': chat['id'],
            'chat_title': live_title,
            'turn_id': asst_tid_2,
            'parent_user_turn_id': user_turn_2['id'],
            'request_id': 'chat_req_crash_dec_2',
            'provider': 'openai',
            'model': 'gpt-6.2-sol',
            'level': 'everyday',
            'instruction_version': PROJECT_BASE_INSTRUCTIONS_VERSION,
        },
        producer='reading_room_ui',
        timestamp='2026-12-07T12:05:01Z',
        entry_id=f'wre_decline_{asst_tid_2[5:]}_0',
    )
    attempt_path_2 = pc._journal_attempt_path(lib.state, proj['id'], chat['id'], 'chat_req_crash_dec_2')
    pc._write_journal_atomic(
        lib.state,
        attempt_path_2,
        {
            'version': 1,
            'kind': 'pending_attempt',
            'attempt_kind': 'send',
            'project_id': proj['id'],
            'chat_id': chat['id'],
            'chat_title': live_title,
            'assistant_turn_id': asst_tid_2,
            'parent_user_turn_id': user_turn_2['id'],
            'regenerates_turn_id': None,
            'provider': 'openai',
            'requested_model': 'gpt-6.2-sol',
            'level': 'everyday',
            'instruction_version': PROJECT_BASE_INSTRUCTIONS_VERSION,
            'request_id': 'chat_req_crash_dec_2',
            'request_fingerprint': 'fp_crash_dec_2',
            'outgoing_meta': None,
            'history_provider_updates': None,
            'new_restore_map': None,
            'pinned_record_in_work_record': True,
            'pinned_work_record_generation': pinned_gen,
            'created_at': '2026-12-07T12:05:01Z',
        },
    )
    reloaded_2 = get_project_chat(lib, proj['id'], chat['id'])
    asst_2 = reloaded_2['turns'][-1]
    assert asst_2['id'] == asst_tid_2
    assert asst_2['status'] == 'interrupted'
    assert [d['rule'] for d in asst_2['policy_declines']] == ['outlining']
    assert asst_2['policy_declines'][0]['work_record_entry_id'] == pre_ref_2.entry_id
    post_entries_2 = wr_store.entries(proj['id'])
    refusals_for_turn_2 = [
        e for e in post_entries_2 if e.entry_type == 'agent_policy_refusal' and e.details.get('turn_id') == asst_tid_2
    ]
    assert len(refusals_for_turn_2) == 1
    assert post_entries_2[-1].details['policy_decline_entry_ids'] == [pre_ref_2.entry_id]
    assert verify_project_work_record(lib, proj['id'])['valid'] is True


def test_call2_followup_declines_merged_deduplicated_and_bounded_to_two_calls(tmp_path: Path):
    lib, keychain = _setup_library(tmp_path)
    syllabus = 'No AI outlines or essay prose allowed.'
    course = create_course(lib, title='ENGL 405', term='Fall 2026', syllabus_ai_statement=syllabus)
    proj = create_project(lib, title='Call 2 Multi-Decline', course_id=course['id'], work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Multi-step decline')

    # Case 1: Call 1 declines outlining; Call 2 emits duplicate outlining + NEW writing_paper_text + prose reply!
    provider_prose = _ScriptedDeclineProvider([
        _decline_tool_response(rule='outlining', reason='Outlining is disallowed.', call_id='call_m1'),
        CompletionResponse(
            provider='openai',
            model='gpt-6.2-sol',
            requested_model='gpt-6.2-sol',
            text=f'I cannot outline or write paper text. Your syllabus says: "{syllabus}" Let us brainstorm instead.',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=50, output_tokens=30, total_tokens=80, complete=True),
            tool_calls=(
                ToolCall(
                    id='call_m2_dup',
                    name=DECLINE_ACTIVITY_TOOL_NAME,
                    arguments={'rule': 'outlining', 'reason': 'Duplicate outlining call.'},
                ),
                ToolCall(
                    id='call_m2_new',
                    name=DECLINE_ACTIVITY_TOOL_NAME,
                    arguments={
                        'rule': 'writing_paper_text',
                        'reason': 'Writing paper prose is also disallowed.',
                        'offered_alternative': 'Brainstorm thesis questions.',
                    },
                ),
                ToolCall(
                    id='call_m2_invalid_allowed',
                    name=DECLINE_ACTIVITY_TOOL_NAME,
                    arguments={'rule': 'brainstorming_and_qa', 'reason': 'Should be ignored because allowed.'},
                ),
            ),
        ),
        _reply_response('Never reaches a 3rd provider call.'),
    ])
    res1 = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Outline my paper and write the opening paragraph.',
        keychain=keychain,
        adapter=provider_prose,
    )
    assert res1['status'] == 'completed'
    assert len(provider_prose.recorded_requests) == 2
    declines_1 = res1['assistant_turn']['policy_declines']
    assert [d['rule'] for d in declines_1] == ['outlining', 'writing_paper_text']
    assert all(d['syllabus_statement_quoted'] is True for d in declines_1)
    entries = work_record_store(lib).entries(proj['id'])
    refusals = [e for e in entries if e.entry_type == 'agent_policy_refusal']
    assert [e.details['rule'] for e in refusals] == ['outlining', 'writing_paper_text']
    assert entries[-1].details['policy_decline_entry_ids'] == [e.entry_id for e in refusals]
    assert verify_project_work_record(lib, proj['id'])['valid'] is True

    # Case 2: Call 1 declines outlining; Call 2 adds writing_paper_text with EMPTY text -> bounded fallback covers BOTH!
    provider_empty = _ScriptedDeclineProvider([
        _decline_tool_response(rule='outlining', reason='Outlining is disallowed.', call_id='call_e1'),
        _decline_tool_response(rule='writing_paper_text', reason='Writing paper prose is disallowed.', call_id='call_e2'),
        _reply_response('Never reaches a 3rd provider call.'),
    ])
    res2 = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Give me an outline and full essay.',
        keychain=keychain,
        adapter=provider_empty,
    )
    assert res2['status'] == 'completed'
    assert len(provider_empty.recorded_requests) == 2
    assert [d['rule'] for d in res2['assistant_turn']['policy_declines']] == ['outlining', 'writing_paper_text']
    assert 'Outlining' in res2['assistant_turn']['content']
    assert 'Writing text for your paper' in res2['assistant_turn']['content']
    assert syllabus in res2['assistant_turn']['content']
    assert all(d['syllabus_statement_quoted'] is True for d in res2['assistant_turn']['policy_declines'])
