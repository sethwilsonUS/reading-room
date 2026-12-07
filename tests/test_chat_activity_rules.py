"""Tests for chat-activity rules, Course syllabus instructions, structured declines, and forbid_all_ai."""
from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
import io
import json
from pathlib import Path
from typing import Any
import zipfile

from fastapi.testclient import TestClient
import pytest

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
from book_library.assistant.chat import PrivateChatConflictError
from book_library.assistant.chat_policy import (
    DECLINE_ACTIVITY_TOOL_NAME,
    assert_chat_scope_allows_ai,
    build_activity_decline_tool,
    build_scoped_chat_instructions,
    resolve_chat_policy_for_course,
    resolve_chat_policy_for_project,
    validate_activity_decline_tool_call,
)
from book_library.assistant.fake_provider import FakeAssistantProvider
from book_library.assistant.instructions import (
    BASE_INSTRUCTIONS_VERSION,
    PROJECT_BASE_INSTRUCTIONS_TEXT,
    PROJECT_BASE_INSTRUCTIONS_V1_TEXT,
    PROJECT_BASE_INSTRUCTIONS_V1_VERSION,
    PROJECT_BASE_INSTRUCTIONS_VERSION,
    get_base_instructions,
)
from book_library.assistant.keychain import MemoryKeychainBackend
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
    CompletionRequest,
    CompletionResponse,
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


def _setup_library(tmp_path: Path, *, budget_usd: str = '10') -> tuple[Library, MemoryKeychainBackend]:
    books_dir = tmp_path / 'books'
    books_dir.mkdir(parents=True, exist_ok=True)
    lib = Library(books_dir)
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
    doc_path = Path(__file__).resolve().parents[1] / 'docs' / 'assistant-instructions.md'
    doc_text = doc_path.read_text(encoding='utf-8')

    assert PROJECT_BASE_INSTRUCTIONS_VERSION == 'reading-room-project-v2'
    assert get_base_instructions(PROJECT_BASE_INSTRUCTIONS_VERSION) == (
        'reading-room-project-v2',
        PROJECT_BASE_INSTRUCTIONS_TEXT,
    )
    assert get_base_instructions(PROJECT_BASE_INSTRUCTIONS_V1_VERSION) == (
        'reading-room-project-v1',
        PROJECT_BASE_INSTRUCTIONS_V1_TEXT,
    )
    assert get_base_instructions(BASE_INSTRUCTIONS_VERSION)[0] == 'reading-room-base-v1'

    marker_v2 = f'## Current project-chat version: `{PROJECT_BASE_INSTRUCTIONS_VERSION}`'
    assert marker_v2 in doc_text
    after_v2 = doc_text.split(marker_v2, 1)[1]
    start = after_v2.index('```text\n') + len('```text\n')
    end = after_v2.index('\n```', start)
    assert after_v2[start:end] == PROJECT_BASE_INSTRUCTIONS_TEXT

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

    # Call 1 carried scoped system prompt and decline tool restricted strictly to [rule_key].
    req1 = provider.recorded_requests[0]
    assert req1.system_prompt is not None
    assert req1.system_prompt.startswith(PROJECT_BASE_INSTRUCTIONS_TEXT)
    assert f'> {syllabus_text}' in req1.system_prompt
    assert len(req1.tools) == 1
    assert req1.tools[0].name == DECLINE_ACTIVITY_TOOL_NAME
    assert req1.tools[0].parameters['properties']['rule']['enum'] == [rule_key]

    # Call 2 carried the tool result (including exact syllabus_ai_statement) and tools=() to prevent loops.
    req2 = provider.recorded_requests[1]
    assert req2.tools == ()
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
    assert p2.recorded_requests[0].tools[0].parameters['properties']['rule']['enum'] == ['writing_paper_text']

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
    lib2, kc2 = _setup_library(tmp_path / 'tight', budget_usd='0.06')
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
                    limit_usd='0.06',
                    spent_or_reserved_usd='0.06',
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
