"""Synthetic tests for Course chats, retention governance, whole-chat linking, start-project flow, and exports."""
from __future__ import annotations

import datetime as dt
import io
import json
from pathlib import Path
import re
from typing import Any
import zipfile

from fastapi.testclient import TestClient
import pytest

from book_library import ai_permissions
from book_library.assistant import (
    COURSE_BASE_INSTRUCTIONS_TEXT,
    COURSE_BASE_INSTRUCTIONS_VERSION,
    CompletionRequest,
    CompletionResponse,
    FakeAssistantProvider,
    MemoryKeychainBackend,
    TokenUsage,
    ToolCall,
    accept_assistant_budget,
    chat_workspace_view,
    course_chat_workspace_view,
    create_course_chat,
    create_private_chat,
    create_project_with_linked_chats,
    delete_course_chat,
    delete_private_chat,
    delete_project_chat,
    get_course_chat,
    get_private_chat,
    get_project_chat,
    link_chat_to_project,
    list_course_chats,
    list_project_chats,
    reconcile_chat_link_journals,
    regenerate_course_chat_reply,
    rename_course_chat,
    rename_private_chat,
    save_provider_key,
    send_course_chat_message,
    send_private_chat_message,
    send_project_chat_message,
    set_assistant_enabled,
    set_course_chat_level,
    set_private_chat_level,
    start_project_from_chat,
)
from book_library.assistant.chat import (
    PRIVATE_CHAT_DB_FILENAME,
    PrivateChatConflictError,
    PrivateChatNotFoundError,
)
from book_library.assistant.chat_policy import DECLINE_ACTIVITY_TOOL_NAME
from book_library.assistant.course_chat import (
    _journal_link_path,
    _preflight_and_prepare_link_plans_locked,
)
from book_library.storage import open_sqlite
from book_library.projects import (
    archive_course,
    create_course,
    load_store,
    update_course,
)
from book_library.service import Library
from book_library.web import create_app
from book_library.work_record import (
    build_ai_disclosure_draft,
    compute_ai_activity_tallies,
    derive_assistant_chats,
    verify_bundle_zip,
)
from book_library.work_records import (
    delete_project_work_record,
    evaluate_course_chat_retention,
    export_project_submission_bundle,
    export_project_work_record,
    redact_project_entry,
    verify_project_work_record,
    work_record_store,
)
from test_service import docx


RESTRICTED_HARBOR_QUOTE = (
    'Brass chronometers ticked calmly inside the misty tidal archive before dawn bells rang.'
)


def _setup_library(
    tmp_path: Path,
    *,
    with_restricted_book: bool = True,
    reply_text: str = 'Synthetic maritime seminar reply.',
) -> tuple[Library, MemoryKeychainBackend, FakeAssistantProvider]:
    root = tmp_path / 'library'
    root.mkdir()
    if with_restricted_book:
        book_path = docx(
            root / 'Tidal Archive Notes' / 'Tidal.docx',
            [
                ('Heading1', 'Chapter One'),
                RESTRICTED_HARBOR_QUOTE,
            ],
        )
        (root / '.catalog').mkdir(exist_ok=True)
        (root / '.catalog' / 'library.json').write_text(
            json.dumps({
                'books': [
                    {
                        'title': 'Tidal Archive Notes',
                        'author': 'Nora Halstead',
                        'folder': str(book_path.parent),
                        'files': [{'path': str(book_path), 'name': book_path.name, 'format': 'docx'}],
                    }
                ]
            }),
            encoding='utf-8',
        )
    lib = Library(root)
    if with_restricted_book:
        lib.sync(semantic=False)
        work = next(b for b in lib.books() if b['title'] == 'Tidal Archive Notes')
        ai_permissions.set_work_permission(
            lib,
            work['id'],
            permission='local_only',
            origin='institutional_license',
            reason='Synthetic local-only fixture for course chat tests.',
        )

    keychain = MemoryKeychainBackend()
    lib._assistant_keychain = keychain
    save_provider_key(
        lib,
        'openai',
        'synthetic-course-chat-key-5678',
        keychain=keychain,
    )
    set_assistant_enabled(lib, True, keychain=keychain)
    accept_assistant_budget(lib, monthly_usd='10', timezone='UTC')
    adapter = FakeAssistantProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
        default_reply_text=reply_text,
    )
    lib._assistant_adapters = {'openai': adapter}
    return lib, keychain, adapter


def _csrf_headers(client: TestClient, *, json_body: bool = True) -> dict[str, str]:
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    token = boot.json()['csrf']
    headers = {
        'Origin': 'http://127.0.0.1:8765',
        'X-CSRF-Token': token,
    }
    if json_body:
        headers['Content-Type'] = 'application/json'
    return headers


def _set_turn_timestamps(lib: Library, turn_timestamps: dict[str, str]) -> None:
    """Backdate turn created_at timestamps deterministically to test preserved original timestamps."""
    db_path = lib.state / PRIVATE_CHAT_DB_FILENAME
    with open_sqlite(db_path) as conn:
        for turn_id, ts in turn_timestamps.items():
            conn.execute('UPDATE chat_turns SET created_at = ? WHERE id = ?', (ts, turn_id))
        conn.commit()


def test_course_base_instructions_match_published_doc_verbatim():
    doc_path = Path(__file__).resolve().parents[1] / 'docs' / 'assistant-instructions.md'
    doc_text = doc_path.read_text(encoding='utf-8')
    marker = f'## Current course-chat version: `{COURSE_BASE_INSTRUCTIONS_VERSION}`'
    assert marker in doc_text
    after = doc_text.split(marker, 1)[1]
    match = re.search(r'```text\n(.*?)\n```', after, flags=re.DOTALL)
    assert match is not None
    assert match.group(1) == COURSE_BASE_INSTRUCTIONS_TEXT


def test_course_chat_scoping_policy_declines_forbid_all_ai_and_outgoing_checks(tmp_path: Path):
    lib, _kc, _base = _setup_library(tmp_path, with_restricted_book=True)
    course_a = create_course(
        lib,
        title='Archival Harbor Studies',
        term='Fall 2026',
        retain_until='2027-06-01',
        syllabus_ai_statement='Students must draft and edit every paragraph themselves.',
        ai_activity_rules={
            'brainstorming_and_qa': True,
            'outlining': True,
            'draft_feedback': False,
            'writing_paper_text': False,
        },
    )
    course_b = create_course(
        lib,
        title='Inland Cartography Seminar',
        term='Fall 2026',
        retain_until='2027-06-01',
    )

    chat_a = create_course_chat(lib, course_a['id'], title='Port ledger brainstorm')
    assert chat_a['home_kind'] == 'course'
    assert chat_a['course_id'] == course_a['id']
    assert chat_a['deletable'] is False
    assert chat_a['retention_window_state'] == 'active'

    # Cross-course isolation: course B cannot read, rename, or delete course A's chat.
    with pytest.raises(PrivateChatNotFoundError):
        get_course_chat(lib, course_b['id'], chat_a['id'])
    with pytest.raises(PrivateChatNotFoundError):
        rename_course_chat(lib, course_b['id'], chat_a['id'], 'Wrong course rename')
    with pytest.raises(PrivateChatNotFoundError):
        set_course_chat_level(lib, course_b['id'], chat_a['id'], 'careful')

    # Course policy + 4 activity rules + syllabus statement reach provider system prompt;
    # structured Call 1 decline tool records decline on course turn!
    seen_requests: list[CompletionRequest] = []

    class _DeclineProvider(FakeAssistantProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            seen_requests.append(request)
            if len(seen_requests) == 1:
                return CompletionResponse(
                    provider='openai',
                    model=request.model,
                    requested_model=request.model,
                    text='',
                    finish_reason='tool_calls',
                    usage=TokenUsage(input_tokens=40, output_tokens=18),
                    tool_calls=(
                        ToolCall(
                            id='call_course_decline_1',
                            name=DECLINE_ACTIVITY_TOOL_NAME,
                            arguments={
                                'rule': 'writing_paper_text',
                                'reason': 'Course policy forbids AI writing of paper text.',
                                'suggested_alternative': 'Share your thesis and I can ask clarifying questions.',
                            },
                        ),
                    ),
                )
            return CompletionResponse(
                provider='openai',
                model=request.model,
                requested_model=request.model,
                text=(
                    'Per your course policy ("Students must draft and edit every paragraph themselves."), '
                    'I cannot draft that paragraph. Let us test your thesis outline instead.'
                ),
                finish_reason='stop',
                usage=TokenUsage(input_tokens=60, output_tokens=30),
            )

    lib._assistant_adapters = {'openai': _DeclineProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
    )}

    send_res = send_course_chat_message(
        lib,
        course_a['id'],
        chat_a['id'],
        message='Please draft my introductory paragraph about harbor customs.',
        level='everyday',
        request_id='crs_req_decline_1',
    )
    assert send_res['status'] == 'completed'
    assert len(seen_requests) == 2
    sys_prompt = seen_requests[0].system_prompt or ''
    assert 'Archival Harbor Studies' in sys_prompt
    assert 'Students must draft and edit every paragraph themselves.' in sys_prompt
    assert 'writing_paper_text' in sys_prompt or 'Writing paper text' in sys_prompt
    assert send_res['assistant_turn']['policy_declines']
    assert send_res['assistant_turn']['policy_declines'][0]['rule'] == 'writing_paper_text'

    # Fail-closed outgoing-text check on Local-only text in course message,
    # AND in course title / syllabus statement!
    blocked_msg = send_course_chat_message(
        lib,
        course_a['id'],
        chat_a['id'],
        message=f'Compare this excerpt: {RESTRICTED_HARBOR_QUOTE}',
        level='everyday',
        request_id='crs_req_local_1',
    )
    assert blocked_msg['status'] == 'outgoing_check_required'
    assert blocked_msg['outgoing_check']['match_count'] >= 1

    # Withhold decision sends placeholder to provider, never the Local-only quote.
    seen_requests.clear()
    withheld_adapter = FakeAssistantProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
        default_reply_text='Reply referencing [Quotation 1, kept on this computer] safely.',
    )

    class _CaptureAdapter(FakeAssistantProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            seen_requests.append(request)
            return withheld_adapter.complete(request, api_key=api_key)

    lib._assistant_adapters = {'openai': _CaptureAdapter(
        provider_id='openai',
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
    )}
    resolved_msg = send_course_chat_message(
        lib,
        course_a['id'],
        chat_a['id'],
        message=f'Compare this excerpt: {RESTRICTED_HARBOR_QUOTE}',
        level='everyday',
        request_id='crs_req_local_1',
        outgoing_decision='withhold',
    )
    assert resolved_msg['status'] == 'completed'
    assert RESTRICTED_HARBOR_QUOTE not in seen_requests[-1].messages[-1].content
    assert '[Quotation 1, kept on this computer]' in seen_requests[-1].messages[-1].content
    assert resolved_msg['user_turn']['outgoing_check']['withheld_count'] >= 1
    with open_sqlite(lib.state / PRIVATE_CHAT_DB_FILENAME) as conn:
        row = conn.execute(
            'SELECT provider_content FROM chat_turns WHERE id = ?',
            (resolved_msg['user_turn']['id'],),
        ).fetchone()
        assert row is not None
        assert RESTRICTED_HARBOR_QUOTE not in str(row[0])

    # Restricted text inside syllabus_ai_statement triggers fail-closed check before provider call.
    course_restricted_policy = create_course(
        lib,
        title='Policy Check Seminar',
        term='Fall 2026',
        retain_until='2027-06-01',
        syllabus_ai_statement=f'Do not copy: {RESTRICTED_HARBOR_QUOTE}',
    )
    chat_pol = create_course_chat(lib, course_restricted_policy['id'], title='Syllabus leak check')
    seen_requests.clear()
    pol_check = send_course_chat_message(
        lib,
        course_restricted_policy['id'],
        chat_pol['id'],
        message='Help me plan my reading schedule.',
        level='everyday',
        request_id='crs_req_pol_1',
    )
    assert pol_check['status'] == 'outgoing_check_required'
    assert not seen_requests
    assert any(m['match_id'].startswith('pol_syl_') for m in pol_check['outgoing_check']['matches'])

    # forbid_all_ai blocks course chat sends and regenerations in code with zero provider calls.
    course_forbid = create_course(
        lib,
        title='No AI Exam Seminar',
        term='Fall 2026',
        retain_until='2027-06-01',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    chat_forbid = create_course_chat(lib, course_forbid['id'], title='Blocked course chat')
    seen_requests.clear()
    with pytest.raises(PrivateChatConflictError) as exc_forbid:
        send_course_chat_message(
            lib,
            course_forbid['id'],
            chat_forbid['id'],
            message='Can you brainstorm essay questions?',
            level='everyday',
            request_id='crs_req_forbid_1',
        )
    assert exc_forbid.value.code == 'ai_policy_forbidden'
    assert not seen_requests

    # Archived course blocks creating new course chats and sending messages.
    archive_course(lib, course_b['id'])
    with pytest.raises(PrivateChatConflictError) as exc_arch:
        create_course_chat(lib, course_b['id'], title='Should fail')
    assert 'archived' in str(exc_arch.value).lower()


def test_course_chat_retention_governance_blocks_and_allows_deletion(tmp_path: Path):
    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)

    # 1. No retain_until set -> fail-closed protected.
    c_unset = create_course(lib, title='Retention Unset Seminar', term='Fall 2026', retain_until=None)
    ret_unset = evaluate_course_chat_retention(c_unset, today=dt.date(2026, 12, 7))
    assert ret_unset['window_state'] == 'unset'
    assert ret_unset['deletion_blocked'] is True
    assert ret_unset['block_code'] == 'course_retention_unset'
    assert ret_unset['auto_delete'] is False

    chat_unset = create_course_chat(lib, c_unset['id'], title='Protected until date set')
    with pytest.raises(PrivateChatConflictError) as exc_unset:
        delete_course_chat(
            lib,
            c_unset['id'],
            chat_unset['id'],
            confirmed=True,
            today=dt.date(2026, 12, 7),
        )
    assert exc_unset.value.code == 'course_retention_unset'

    # 2. retain_until in the future or equal to today -> protected (active).
    c_active = create_course(lib, title='Retention Active Seminar', term='Fall 2026', retain_until='2027-05-15')
    assert evaluate_course_chat_retention(c_active, today=dt.date(2027, 5, 15))['deletion_blocked'] is True
    assert evaluate_course_chat_retention(c_active, today=dt.date(2027, 5, 16))['deletion_blocked'] is False

    chat_active = create_course_chat(lib, c_active['id'], title='Protected during term')
    with pytest.raises(PrivateChatConflictError) as exc_active:
        delete_course_chat(
            lib,
            c_active['id'],
            chat_active['id'],
            confirmed=True,
            today=dt.date(2027, 5, 15),
        )
    assert exc_active.value.code == 'course_retention_active'

    # Confirmation is strictly required even after retention has elapsed.
    with pytest.raises(ValueError, match='Confirm deletion'):
        delete_course_chat(
            lib,
            c_active['id'],
            chat_active['id'],
            confirmed=False,
            today=dt.date(2027, 5, 16),
        )

    # Still exists (never auto-deleted!).
    assert len(list_course_chats(lib, c_active['id'])) == 1

    # Once retain_until has passed AND confirmed=True, deletion succeeds.
    deleted = delete_course_chat(
        lib,
        c_active['id'],
        chat_active['id'],
        confirmed=True,
        today=dt.date(2027, 5, 16),
    )
    assert deleted['ok'] is True
    assert deleted['deleted_id'] == chat_active['id']
    assert list_course_chats(lib, c_active['id']) == []


def test_whole_chat_linking_order_timestamps_branches_withheld_placeholders_and_exports(tmp_path: Path):
    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=True)
    course = create_course(
        lib,
        title='Maritime Trade Seminar',
        term='Fall 2026',
        retain_until='2027-08-01',
        syllabus_ai_statement='Brainstorming allowed; student writes every sentence.',
        ai_activity_rules={'brainstorming_and_qa': True, 'writing_paper_text': False},
    )
    other_course = create_course(
        lib,
        title='Unrelated Geology Seminar',
        term='Fall 2026',
        retain_until='2027-08-01',
    )
    project = lib.create_project(
        title='North Sea Shipping Essay',
        course_id=course['id'],
        work_record_enabled=True,
    )
    other_course_project = lib.create_project(
        title='Basalt Strata Report',
        course_id=other_course['id'],
        work_record_enabled=True,
    )
    standalone_project = lib.create_project(
        title='Independent Reading Notes',
        work_record_enabled=True,
    )

    chat = create_course_chat(lib, course['id'], title='Shipping ledger questions')
    # Turn 1 + 2: message containing Local-only quote, withheld with placeholder.
    chk = send_course_chat_message(
        lib,
        course['id'],
        chat['id'],
        message=f'How should I frame {RESTRICTED_HARBOR_QUOTE} in my outline?',
        level='everyday',
        request_id='link_t1',
    )
    assert chk['status'] == 'outgoing_check_required'
    r1 = send_course_chat_message(
        lib,
        course['id'],
        chat['id'],
        message=f'How should I frame {RESTRICTED_HARBOR_QUOTE} in my outline?',
        level='everyday',
        request_id='link_t1',
        outgoing_decision='withhold',
    )
    assert r1['status'] == 'completed'
    u1_id = r1['user_turn']['id']
    a1_id = r1['assistant_turn']['id']

    # Turn 3: regenerated assistant branch!
    r2 = regenerate_course_chat_reply(
        lib,
        course['id'],
        chat['id'],
        a1_id,
        level='careful',
        request_id='link_regen_1',
    )
    assert r2['status'] == 'completed'
    a2_id = r2['assistant_turn']['id']

    # Backdate original turns cleanly before link time to prove original timestamps survive verbatim.
    orig_ts = {
        u1_id: '2026-12-01T09:00:00Z',
        a1_id: '2026-12-01T09:00:15Z',
        a2_id: '2026-12-01T09:02:00Z',
    }
    _set_turn_timestamps(lib, orig_ts)

    # Cross-course and course->standalone links are rejected.
    with pytest.raises(PrivateChatConflictError) as exc_wrong_course:
        link_chat_to_project(lib, chat['id'], other_course_project['id'])
    assert exc_wrong_course.value.code == 'course_scope_mismatch'

    with pytest.raises(PrivateChatConflictError) as exc_standalone:
        link_chat_to_project(lib, chat['id'], standalone_project['id'])
    assert exc_standalone.value.code == 'course_scope_mismatch'

    # Link the whole course chat into its same-course project.
    link_res = link_chat_to_project(
        lib,
        chat['id'],
        project['id'],
        request_id='whole_link_req_1',
    )
    assert link_res['replayed'] is False
    assert link_res['chat']['home_kind'] == 'project'
    assert link_res['chat']['project_id'] == project['id']
    assert link_res['chat']['origin_home_kind'] == 'course'
    assert link_res['chat']['linked_from_course_id'] == course['id']
    assert link_res['chat']['linked_from_course_title'] == 'Maritime Trade Seminar'
    assert link_res['chat']['started_project_from_chat'] is False

    # Idempotent replay on same request_id returns identical result without duplicating entries.
    replay = link_chat_to_project(
        lib,
        chat['id'],
        project['id'],
        request_id='whole_link_req_1',
    )
    assert replay['replayed'] is True
    assert replay['link']['link_entry_id'] == link_res['link']['link_entry_id']

    # Linking again with a new request_id is rejected as already linked.
    with pytest.raises(PrivateChatConflictError) as exc_dup:
        link_chat_to_project(lib, chat['id'], project['id'], request_id='whole_link_req_2')
    assert exc_dup.value.code == 'chat_already_linked'

    # Inspect the hash-chained work record!
    ver = verify_project_work_record(lib, project['id'])
    assert ver['valid'] is True, ver
    entries = work_record_store(lib).entries(project['id'])
    # seq 1: work_record_enabled, seq 2: assistant_chat_linked, seq 3..5: all 3 turns!
    assert [e.entry_type for e in entries] == [
        'work_record_enabled',
        'assistant_chat_linked',
        'assistant_chat_user_turn',
        'assistant_chat_assistant_turn',
        'assistant_chat_assistant_turn',
    ]
    link_entry = entries[1]
    assert link_entry.details['chat_id'] == chat['id']
    assert link_entry.details['turn_ids'] == [u1_id, a1_id, a2_id]
    assert link_entry.details['turn_count'] == 3
    assert link_entry.details['first_turn_timestamp'] == orig_ts[u1_id]
    assert link_entry.details['last_turn_timestamp'] == orig_ts[a2_id]
    assert link_entry.details['source_home_kind'] == 'course'
    assert link_entry.details['source_course_id'] == course['id']
    assert link_entry.details['source_course_title'] == 'Maritime Trade Seminar'

    # Every linked turn keeps its original timestamp and carries linked_after_the_fact metadata.
    for turn_entry, expected_tid in zip(entries[2:], [u1_id, a1_id, a2_id]):
        assert turn_entry.details['turn_id'] == expected_tid
        assert turn_entry.timestamp == orig_ts[expected_tid]
        assert turn_entry.details['linked_after_the_fact'] is True
        assert turn_entry.details['linked_at'] == link_entry.timestamp
        assert turn_entry.details['link_entry_id'] == link_entry.entry_id
        assert turn_entry.details['source_home_kind'] == 'course'
        assert turn_entry.details['source_course_id'] == course['id']

    # Branching preserved: turn 3 regenerates turn 2.
    assert entries[4].details['regenerates_turn_id'] == a1_id
    # Local-only restricted quote NEVER leaks into work-record entry content!
    assert RESTRICTED_HARBOR_QUOTE not in entries[2].details['content']
    assert '[Quotation 1, kept on this computer]' in entries[2].details['content']

    # Subsequent live turn in the linked chat does NOT set linked_after_the_fact.
    live_after = send_project_chat_message(
        lib,
        project['id'],
        chat['id'],
        message='Continue with a live project follow-up question.',
        level='everyday',
        request_id='live_post_link_1',
    )
    assert live_after['status'] == 'completed'
    entries_after = work_record_store(lib).entries(project['id'])
    assert entries_after[-2].details.get('linked_after_the_fact') is None
    assert entries_after[-1].details.get('linked_after_the_fact') is None
    assert verify_project_work_record(lib, project['id'])['valid'] is True

    # Derived assistant chats & pre-submission tally reflect the linked chat accurately.
    derived = derive_assistant_chats(entries_after)
    assert derived['linked_chat_count'] == 1
    assert derived['chats'][0]['link_info']['source_home_kind'] == 'course'
    assert derived['chats'][0]['link_info']['source_course_title'] == 'Maritime Trade Seminar'
    tallies = compute_ai_activity_tallies(entries_after)
    assert tallies['assistant_chat_linked_count'] == 1
    disclosure = build_ai_disclosure_draft(
        tallies=tallies,
        proofread_summaries=[],
        course_ai_level=None,
        course_ai_level_source=None,
        include_assistive_technology_disclosure=False,
    )
    assert 'linked after the fact' in disclosure['text']

    # Exports (Markdown, HTML, and Record packet ZIP) clearly show linking provenance,
    # linked-after-the-fact timestamps, and zero restricted quote leaks!
    md_exp = export_project_work_record(lib, project['id'], fmt='markdown')
    html_exp = export_project_work_record(lib, project['id'], fmt='html')
    for text in (md_exp['content'], html_exp['content']):
        assert 'Maritime Trade Seminar' in text
        assert 'Linked after the fact' in text
        assert orig_ts[u1_id] in text
        assert link_entry.timestamp in text
        assert RESTRICTED_HARBOR_QUOTE not in text

    bundle = export_project_submission_bundle(lib, project['id'])
    bundle_ver = verify_bundle_zip(bundle['zip_bytes'])
    assert bundle_ver['valid'] is True, bundle_ver
    with zipfile.ZipFile(io.BytesIO(bundle['zip_bytes']), 'r') as zf:
        index_html = zf.read('index.html').decode('utf-8')
        index_md = zf.read('index.md').decode('utf-8')
        assert 'Linked after the fact' in index_html
        assert 'Linked after the fact' in index_md
        assert 'Maritime Trade Seminar' in index_html
        assert RESTRICTED_HARBOR_QUOTE not in index_html
        assert RESTRICTED_HARBOR_QUOTE not in index_md

    # Redacting a linked turn still verifies cleanly!
    redact_project_entry(
        lib,
        project['id'],
        entry_id=entries[3].entry_id,
        field='details.content',
        start=0,
        end=len(entries[3].details['content']),
        reason='Withhold one linked turn in shared bundle.',
        export_scope='all',
    )
    red_bundle = export_project_submission_bundle(lib, project['id'])
    red_ver = verify_bundle_zip(red_bundle['zip_bytes'])
    assert red_ver['valid'] is True, red_ver
    assert len(red_ver['redacted_gaps']) == 1

    # Linked chat cannot be deleted through project chat delete OR course chat delete.
    with pytest.raises(PrivateChatConflictError):
        delete_project_chat(lib, project['id'], chat['id'], confirmed=True)
    with pytest.raises(PrivateChatConflictError) as exc_linked_del:
        delete_course_chat(
            lib,
            course['id'],
            chat['id'],
            confirmed=True,
            today=dt.date(2030, 1, 1),
        )
    assert exc_linked_del.value.code == 'chat_linked'


def test_crash_recovery_reconciles_interrupted_link_journal_idempotently(tmp_path: Path):
    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Recovery Harbor Seminar', term='Fall 2026', retain_until='2027-09-01')
    project = lib.create_project(title='Recovery Essay', course_id=course['id'], work_record_enabled=True)
    chat = create_course_chat(lib, course['id'], title='Interrupted link chat')
    send_course_chat_message(
        lib,
        course['id'],
        chat['id'],
        message='Outline the primary port trade routes.',
        level='everyday',
        request_id='rec_t1',
    )

    # Simulate a crash right after writing the durable link journal file, before applying it!
    store = load_store(lib)
    plans, _replays = _preflight_and_prepare_link_plans_locked(
        lib,
        store,
        target_project=project,
        chat_ids=[chat['id']],
        expected_source_kind='course',
        expected_course_id=course['id'],
        started_project_from_chat=False,
        request_id='crash_link_req_1',
        linked_at='2026-12-07T15:00:00Z',
        work_record_generation=int(project.get('work_record_generation') or 1),
    )
    assert len(plans) == 1
    journal_path = _journal_link_path(lib.state, project['id'], chat['id'])
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    journal_path.write_text(json.dumps(plans[0], indent=2), encoding='utf-8')

    # Reconciliation completes the link cleanly and removes the journal.
    reconciled = reconcile_chat_link_journals(lib, project_id=project['id'])
    assert reconciled == 1
    assert not journal_path.exists()

    # Chain is valid with zero duplicates, and chat now lives in the project.
    ver = verify_project_work_record(lib, project['id'])
    assert ver['valid'] is True, ver
    entries = work_record_store(lib).entries(project['id'])
    assert [e.entry_type for e in entries] == [
        'work_record_enabled',
        'assistant_chat_linked',
        'assistant_chat_user_turn',
        'assistant_chat_assistant_turn',
    ]
    loaded = get_project_chat(lib, project['id'], chat['id'])
    assert loaded['home_kind'] == 'project'
    assert loaded['origin_home_kind'] == 'course'
    assert reconcile_chat_link_journals(lib, project_id=project['id']) == 0

    # Also test mid-batch crash recovery inside WorkRecordStore: simulate a power loss after
    # writing assistant_chat_linked + turn 1 while .pending-batch.json still holds turn 2.
    from book_library.work_record.store import BATCH_PENDING_FILENAME, HEAD_FILENAME, LOG_FILENAME
    from book_library.work_record import build_head, canonical_json

    wr_store = work_record_store(lib)
    record_dir = wr_store._record_dir(project['id'])
    all_entries = wr_store.entries(project['id'])
    assert len(all_entries) == 4
    # Truncate entries.jsonl & head.json back to seq 1..3 (missing turn 2!) and place .pending-batch.json.
    truncated_entries = all_entries[:3]
    (record_dir / LOG_FILENAME).write_text(
        ''.join(canonical_json(e.to_dict()) + '\n' for e in truncated_entries),
        encoding='utf-8',
    )
    trunc_head = build_head(
        record_id=project['id'],
        entry_count=len(truncated_entries),
        head_seq=truncated_entries[-1].seq,
        head_hash=truncated_entries[-1].content_hash,
        updated_at=truncated_entries[-1].timestamp,
    )
    (record_dir / HEAD_FILENAME).write_text(json.dumps(trunc_head, indent=2) + '\n', encoding='utf-8')
    (record_dir / BATCH_PENDING_FILENAME).write_text(
        json.dumps({'schema_version': 1, 'entries': [e.to_dict() for e in all_entries[1:]]}, indent=2) + '\n',
        encoding='utf-8',
    )
    recovered_ver = wr_store.recover(project['id'])
    assert recovered_ver.valid is True, recovered_ver
    assert recovered_ver.entry_count == 4
    assert not (record_dir / BATCH_PENDING_FILENAME).exists()


def test_start_project_from_course_and_private_chats_and_private_deletability(tmp_path: Path):
    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Coastal Archives Seminar', term='Fall 2026', retain_until='2027-07-01')

    # 1. Start a project from a course chat.
    c_chat = create_course_chat(lib, course['id'], title='Course starter chat')
    c_send = send_course_chat_message(
        lib,
        course['id'],
        c_chat['id'],
        message='Help me brainstorm a research question on coastal lighthouse supply logs.',
        level='everyday',
        request_id='start_c_1',
    )
    assert c_send['status'] == 'completed'
    started_from_course = start_project_from_chat(
        lib,
        c_chat['id'],
        title='Lighthouse Supply Paper',
        course_id=course['id'],
        request_id='start_proj_course_req_1',
    )
    assert started_from_course['replayed'] is False
    p_course = started_from_course['project']
    assert p_course['course_id'] == course['id']
    assert p_course['work_record_enabled'] is True
    assert started_from_course['chat']['started_project_from_chat'] is True

    # seq=1 is work_record_enabled, seq=2 is assistant_chat_linked with started_project_from_chat=True.
    c_entries = work_record_store(lib).entries(p_course['id'])
    assert c_entries[0].entry_type == 'work_record_enabled'
    assert c_entries[1].entry_type == 'assistant_chat_linked'
    assert c_entries[1].details['started_project_from_chat'] is True
    assert verify_project_work_record(lib, p_course['id'])['valid'] is True

    # Idempotent replay on start_project_from_chat returns the SAME project and link entry.
    replay_start = start_project_from_chat(
        lib,
        c_chat['id'],
        title='Lighthouse Supply Paper',
        course_id=course['id'],
        request_id='start_proj_course_req_1',
    )
    assert replay_start['replayed'] is True
    assert replay_start['project']['id'] == p_course['id']

    # 2. Private chats: unlinked stays deletable; linked becomes non-deletable!
    p_keep_unlinked = create_private_chat(lib, title='Temporary private scratchpad')
    send_private_chat_message(
        lib,
        p_keep_unlinked['id'],
        message='Quick private note.',
        level='everyday',
        request_id='priv_unlinked_1',
    )
    # Unlinked private chat stays deletable after confirmation.
    del_unlinked = delete_private_chat(lib, p_keep_unlinked['id'], confirmed=True)
    assert del_unlinked['ok'] is True
    assert del_unlinked['deleted_id'] == p_keep_unlinked['id']

    # Start a standalone project from a private chat -> becomes non-deletable!
    p_to_link = create_private_chat(lib, title='Private essay seed')
    send_private_chat_message(
        lib,
        p_to_link['id'],
        message='Brainstorm themes for an independent book essay.',
        level='everyday',
        request_id='priv_link_1',
    )
    started_from_priv = start_project_from_chat(
        lib,
        p_to_link['id'],
        title='Independent Book Essay',
        request_id='start_proj_priv_req_1',
    )
    p_priv = started_from_priv['project']
    assert p_priv['course_id'] is None
    assert started_from_priv['chat']['origin_home_kind'] == 'private'
    assert started_from_priv['chat']['deletable'] is False
    assert verify_project_work_record(lib, p_priv['id'])['valid'] is True

    # Private workspace lists the linked private chat under linked_chats with deletable=False,
    # and mutations/deletes via private routes fail with 409 chat_linked.
    priv_ws = chat_workspace_view(lib)
    assert any(item['id'] == p_to_link['id'] and item['deletable'] is False for item in priv_ws['linked_chats'])
    assert all(item['id'] != p_to_link['id'] for item in priv_ws['chats'])

    with pytest.raises(PrivateChatConflictError) as exc_priv_del:
        delete_private_chat(lib, p_to_link['id'], confirmed=True)
    assert exc_priv_del.value.code == 'chat_linked'

    with pytest.raises(PrivateChatConflictError) as exc_priv_ren:
        rename_private_chat(lib, p_to_link['id'], 'Cannot rename via private route')
    assert exc_priv_ren.value.code == 'chat_linked'

    with pytest.raises(PrivateChatConflictError) as exc_priv_lvl:
        set_private_chat_level(lib, p_to_link['id'], 'careful')
    assert exc_priv_lvl.value.code == 'chat_linked'

    with pytest.raises(PrivateChatConflictError) as exc_priv_get:
        get_private_chat(lib, p_to_link['id'])
    assert exc_priv_get.value.code == 'chat_linked'

    with pytest.raises(PrivateChatConflictError):
        delete_project_chat(lib, p_priv['id'], p_to_link['id'], confirmed=True)


def test_deleting_project_work_record_restores_linked_course_chat_under_retention(tmp_path: Path):
    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Restorable Retention Seminar', term='Fall 2026', retain_until='2027-10-01')
    project = lib.create_project(title='Temp Project', course_id=course['id'], work_record_enabled=True)
    c_chat = create_course_chat(lib, course['id'], title='Course chat to restore')
    send_course_chat_message(
        lib,
        course['id'],
        c_chat['id'],
        message='Discuss archival cataloging strategies.',
        level='everyday',
        request_id='restore_c_1',
    )
    link_chat_to_project(lib, c_chat['id'], project['id'])
    assert list_course_chats(lib, course['id']) == []
    assert len(list_project_chats(lib, project['id'])) == 1

    # Also link a private chat to the same project: private chats belong to the project record
    # and are removed when the project's work record is deleted after retention elapses.
    p_chat = create_private_chat(lib, title='Private chat to remove with record')
    send_private_chat_message(
        lib,
        p_chat['id'],
        message='Private note before linking.',
        level='everyday',
        request_id='restore_p_1',
    )
    link_chat_to_project(lib, p_chat['id'], project['id'])

    # Allow project record deletion by setting course retain_until in the past for this test,
    # then verify the linked course chat is restored cleanly back to home_kind='course'
    # with cleared work_record_entry_id on turns so it can be re-linked later without stale IDs!
    update_course(lib, course['id'], retain_until='2020-01-01')
    delete_project_work_record(
        lib,
        project['id'],
        confirm=True,
        confirm_project_id=project['id'],
    )

    restored_list = list_course_chats(lib, course['id'])
    assert len(restored_list) == 1
    assert restored_list[0]['id'] == c_chat['id']
    assert restored_list[0]['home_kind'] == 'course'
    assert restored_list[0]['course_id'] == course['id']
    restored_chat = get_course_chat(lib, course['id'], c_chat['id'])
    assert all(t['work_record_entry_id'] is None for t in restored_chat['turns'])

    # Linked private chat was removed cleanly along with the deleted project record.
    with pytest.raises(PrivateChatNotFoundError):
        get_private_chat(lib, p_chat['id'])


def test_http_routes_new_project_link_prompt_partial_rejection_and_ci_no_dist_api_ui(tmp_path: Path):
    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    # Explicitly point frontend_dir at an empty directory to verify CI-no-dist `/api/ui/...` JSON routes!
    empty_dist = tmp_path / 'no_frontend_dist'
    empty_dist.mkdir()
    app = create_app(lib, frontend_dir=empty_dist)

    course = create_course(lib, title='Harbor Seminar HTTP', term='Fall 2026', retain_until='2027-11-30')
    c_chat_1 = create_course_chat(lib, course['id'], title='Course chat one')
    send_course_chat_message(
        lib,
        course['id'],
        c_chat_1['id'],
        message='Outline archival sources.',
        level='everyday',
        request_id='http_c1',
    )
    c_chat_2 = create_course_chat(lib, course['id'], title='Course chat two')
    send_course_chat_message(
        lib,
        course['id'],
        c_chat_2['id'],
        message='Compare primary letters.',
        level='everyday',
        request_id='http_c2',
    )
    priv_chat = create_private_chat(lib, title='Private HTTP chat')
    send_private_chat_message(
        lib,
        priv_chat['id'],
        message='Private reflection note.',
        level='everyday',
        request_id='http_p1',
    )

    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        headers = _csrf_headers(client)

        # 1. CI-no-dist `/api/ui/...` JSON routes return 200 with course chats, retention, and link targets.
        ui_course = client.get(f'/api/ui/courses/{course["id"]}')
        assert ui_course.status_code == 200
        ui_course_data = ui_course.json()['data']
        assert len(ui_course_data['course_chats']) == 2
        assert ui_course_data['course_chat_retention']['deletion_blocked'] is True

        ui_cchat = client.get(f'/api/ui/courses/{course["id"]}/chat')
        assert ui_cchat.status_code == 200
        assert ui_cchat.json()['page'] == 'course_chat'
        assert len(ui_cchat.json()['data']['chats']) == 2

        ui_cchat_one = client.get(f'/api/ui/courses/{course["id"]}/chat/{c_chat_1["id"]}')
        assert ui_cchat_one.status_code == 200
        assert ui_cchat_one.json()['data']['active_chat']['id'] == c_chat_1['id']

        ui_projects = client.get('/api/ui/projects')
        assert ui_projects.status_code == 200
        assert len(ui_projects.json()['data']['course_chats_by_course'][course['id']]) == 2

        ui_priv = client.get('/api/ui/chat')
        assert ui_priv.status_code == 200
        assert ui_priv.json()['data']['chats'][0]['id'] == priv_chat['id']

        # 2. Retention blocks course chat deletion via HTTP 409.
        del_blocked = client.post(
            f'/api/courses/{course["id"]}/chats/{c_chat_1["id"]}/delete',
            headers=headers,
            json={'confirmed': True},
        )
        assert del_blocked.status_code == 409
        assert del_blocked.json()['code'] == 'course_retention_active'

        # 3. Partial-turn linking attempts MUST be rejected with HTTP 400 across ALL link endpoints!
        partial_form = _csrf_headers(client, json_body=False)
        csrf_token = partial_form['X-CSRF-Token']
        bad_proj_create = client.post(
            f'/courses/{course["id"]}/projects',
            headers=partial_form,
            data={
                'csrf': csrf_token,
                'title': 'Should Reject Partial',
                'link_chat_ids': c_chat_1['id'],
                'turn_ids': 'turn_1',
            },
            follow_redirects=False,
        )
        assert bad_proj_create.status_code == 400

        # Create project in course and link c_chat_1 via the new-project flow (`link_chat_ids`).
        created_resp = client.post(
            f'/courses/{course["id"]}/projects',
            headers={**partial_form, 'Accept': 'application/json'},
            data={
                'csrf': csrf_token,
                'title': 'Harbor Comparative Paper',
                'description': 'Created via course new-project flow with linked course chat.',
                'work_record_enabled': '1',
                'link_chat_ids': c_chat_1['id'],
            },
            follow_redirects=False,
        )
        assert created_resp.status_code == 200
        course_payload = created_resp.json()
        assert 'linked 1 course chat whole' in str(course_payload['data'].get('message') or '')
        created_proj = next(
            p for p in course_payload['data']['projects'] if p['title'] == 'Harbor Comparative Paper'
        )
        proj_id = created_proj['id']

        proj_chats_resp = client.get(f'/api/projects/{proj_id}/chats')
        assert proj_chats_resp.status_code == 200
        assert [c['id'] for c in proj_chats_resp.json()['chats']] == [c_chat_1['id']]
        assert proj_chats_resp.json()['chats'][0]['origin_home_kind'] == 'course'
        assert verify_project_work_record(lib, proj_id)['valid'] is True

        # Reject partial-turn JSON keys on direct link and start-project endpoints!
        bad_link = client.post(
            f'/api/courses/{course["id"]}/chats/{c_chat_2["id"]}/link',
            headers=headers,
            json={'project_id': proj_id, 'selected_turn_ids': ['t1']},
        )
        assert bad_link.status_code == 400
        assert 'whole chat' in bad_link.json()['error'].lower()

        bad_priv_start = client.post(
            f'/api/chat/{priv_chat["id"]}/start-project',
            headers=headers,
            json={'title': 'No Partial', 'partial': True},
        )
        assert bad_priv_start.status_code == 400

        # Valid HTTP link of c_chat_2 -> proj_id and start-project from private chat.
        ok_link = client.post(
            f'/api/courses/{course["id"]}/chats/{c_chat_2["id"]}/link',
            headers=headers,
            json={'project_id': proj_id},
        )
        assert ok_link.status_code == 200
        assert ok_link.json()['chat']['project_id'] == proj_id

        ok_priv_start = client.post(
            f'/api/chat/{priv_chat["id"]}/start-project',
            headers=headers,
            json={'title': 'Started From Private HTTP'},
        )
        assert ok_priv_start.status_code == 200
        assert ok_priv_start.json()['project']['title'] == 'Started From Private HTTP'
        assert ok_priv_start.json()['chat']['origin_home_kind'] == 'private'

        # Linked private chat delete via HTTP returns 409.
        priv_del_409 = client.post(
            f'/api/chat/{priv_chat["id"]}/delete',
            headers=headers,
            json={'confirmed': True},
        )
        assert priv_del_409.status_code == 409
        assert priv_del_409.json()['code'] == 'chat_linked'


def test_create_project_with_linked_chats_service_method_rejects_mixed_scope(tmp_path: Path):
    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Service Link Seminar', term='Fall 2026', retain_until='2027-12-01')
    c_chat = create_course_chat(lib, course['id'], title='Course chat for service test')
    send_course_chat_message(
        lib,
        course['id'],
        c_chat['id'],
        message='Compare primary chronologies.',
        level='everyday',
        request_id='svc_c1',
    )

    # Linking a course chat into a standalone project is rejected BEFORE creating the project!
    with pytest.raises(PrivateChatConflictError) as exc_scope:
        create_project_with_linked_chats(
            lib,
            title='Standalone Should Not Create',
            course_id=None,
            link_chat_ids=[c_chat['id']],
        )
    assert exc_scope.value.code == 'course_scope_mismatch'
    assert all(p['title'] != 'Standalone Should Not Create' for p in lib.list_projects())

    # Linking into the matching course succeeds cleanly with work_record_enabled=True.
    created = create_project_with_linked_chats(
        lib,
        title='Service Linked Essay',
        course_id=course['id'],
        link_chat_ids=[c_chat['id']],
    )
    assert created['course_id'] == course['id']
    assert len(created['linked_chats']) == 1
    assert verify_project_work_record(lib, created['id'])['valid'] is True


def test_linking_into_tampered_work_record_fails_closed_without_writing_journal(tmp_path: Path):
    from book_library.work_record.models import WorkRecordIntegrityError
    from book_library.work_record.store import LOG_FILENAME

    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Tamper Guard Seminar', term='Fall 2026', retain_until='2027-12-01')
    project = lib.create_project(title='Tampered Target Essay', course_id=course['id'], work_record_enabled=True)
    chat = create_course_chat(lib, course['id'], title='Unlinked chat before tamper')
    send_course_chat_message(
        lib,
        course['id'],
        chat['id'],
        message='Check archival integrity.',
        level='everyday',
        request_id='tamp_c1',
    )

    # Tamper with entries.jsonl on disk.
    wr_store = work_record_store(lib)
    log_path = wr_store._record_dir(project['id']) / LOG_FILENAME
    log_path.write_text(log_path.read_text(encoding='utf-8').replace('Enabled', 'Altered'), encoding='utf-8')

    with pytest.raises(WorkRecordIntegrityError, match='fails verification'):
        link_chat_to_project(lib, chat['id'], project['id'])

    # Zero link journal left on disk and course chat stays untouched in course scope.
    assert not _journal_link_path(lib.state, project['id'], chat['id']).exists()
    assert [c['id'] for c in list_course_chats(lib, course['id'])] == [chat['id']]


def test_mid_batch_pending_plus_batch_journal_recovers_and_blocks_mutations_when_tampered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from book_library.assistant.chat import PrivateChatStorageError
    from book_library.assistant.course_chat import _apply_link_journal_record_locked
    from book_library.assistant.project_chat import _write_journal_atomic
    from book_library.work_record.store import (
        BATCH_PENDING_FILENAME,
        HEAD_FILENAME,
        LOG_FILENAME,
        PENDING_FILENAME,
        WorkRecordStore,
    )

    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Pending Batch Recovery Seminar', term='Fall 2026', retain_until='2027-12-01')
    project = lib.create_project(title='Pending Batch Essay', course_id=course['id'], work_record_enabled=True)
    chat = create_course_chat(lib, course['id'], title='Crash mid pending batch')
    send_course_chat_message(
        lib,
        course['id'],
        chat['id'],
        message='Check archival harbor records.',
        level='everyday',
        request_id='mb_t1',
    )

    # Simulate a crash RIGHT AFTER writing entries.jsonl for turn #1 inside append_batch,
    # leaving BOTH pending.json (without head.json updated) AND .pending-batch.json on disk!
    wr_store = work_record_store(lib)
    record_dir = wr_store._record_dir(project['id'])

    class _MidBatchPendingCrash(BaseException):
        pass

    orig_append_unlocked = WorkRecordStore._append_entry_unlocked
    call_count = {'n': 0}

    def _crash_on_second_entry(self_store, record_id, rdir, *args, **kwargs):
        call_count['n'] += 1
        if call_count['n'] == 1:
            return orig_append_unlocked(self_store, record_id, rdir, *args, **kwargs)
        # On entry #2 (first linked turn), stage pending.json and write its line (plus partial check)
        # to entries.jsonl WITHOUT updating head.json, then abort!
        saved_head = (rdir / HEAD_FILENAME).read_bytes()
        saved_log_len = (rdir / LOG_FILENAME).stat().st_size
        entry = orig_append_unlocked(self_store, record_id, rdir, *args, **kwargs)
        full_log = (rdir / LOG_FILENAME).read_bytes()
        new_line = full_log[saved_log_len:]
        # Recreate pending.json matching pre-write checkpoint + entry, and restore old head.json!
        from book_library.work_record.chain import build_pending, parse_strict_json

        old_head = parse_strict_json(saved_head.decode('utf-8'))
        pending_payload = build_pending(
            record_id=record_id,
            expected_entry_count=old_head['entry_count'],
            expected_head_seq=old_head['head_seq'],
            expected_head_hash=old_head['head_hash'],
            entry=entry,
        )
        (rdir / PENDING_FILENAME).write_text(json.dumps(pending_payload) + '\n', encoding='utf-8')
        # Keep a partial short-write prefix of new_line in entries.jsonl and restore old head.json.
        (rdir / LOG_FILENAME).write_bytes(full_log[:saved_log_len] + new_line[:24])
        (rdir / HEAD_FILENAME).write_bytes(saved_head)
        raise _MidBatchPendingCrash('Simulated power loss mid-append_batch with pending.json')

    monkeypatch.setattr(WorkRecordStore, '_append_entry_unlocked', _crash_on_second_entry)
    with pytest.raises(_MidBatchPendingCrash):
        link_chat_to_project(lib, chat['id'], project['id'], request_id='req_mid_pending')
    monkeypatch.undo()

    # Verify BOTH pending.json, .pending-batch.json, AND link_*.json exist on disk!
    assert (record_dir / PENDING_FILENAME).exists()
    assert (record_dir / BATCH_PENDING_FILENAME).exists()
    assert _journal_link_path(lib.state, project['id'], chat['id']).exists()

    # Direct link reconciliation MUST recover the work-record batch first AND finish SQLite transition!
    recovered = reconcile_chat_link_journals(lib, chat_id=chat['id'])
    assert recovered == 1
    assert not (record_dir / PENDING_FILENAME).exists()
    assert not (record_dir / BATCH_PENDING_FILENAME).exists()
    assert not _journal_link_path(lib.state, project['id'], chat['id']).exists()
    assert verify_project_work_record(lib, project['id'])['valid'] is True
    assert get_project_chat(lib, project['id'], chat['id'])['home_kind'] == 'project'

    # Now verify that if an unresolved link journal points at a genuinely tampered work record,
    # source-chat mutations are blocked fail-closed!
    project2 = lib.create_project(title='Tampered Recovery Essay', course_id=course['id'], work_record_enabled=True)
    chat2 = create_course_chat(lib, course['id'], title='Blocked by tampered link')
    send_course_chat_message(
        lib, course['id'], chat2['id'], message='Draft prompt.', level='everyday', request_id='mb_t2'
    )
    from book_library.projects import get_project

    store = load_store(lib)
    proj2_dec = get_project(lib, project2['id'])
    plans, _ = _preflight_and_prepare_link_plans_locked(
        lib,
        store,
        target_project=proj2_dec,
        chat_ids=[chat2['id']],
        expected_source_kind='course',
        expected_course_id=course['id'],
        started_project_from_chat=False,
        request_id='req_tampered_j',
        linked_at='2026-12-07T15:00:00Z',
        work_record_generation=0,
    )
    _write_journal_atomic(lib.state, _journal_link_path(lib.state, project2['id'], chat2['id']), plans[0])
    # Tamper project2's work record so recovery MUST fail closed.
    log2 = wr_store._record_dir(project2['id']) / LOG_FILENAME
    log2.write_text(log2.read_text(encoding='utf-8').replace('Enabled', 'Corrupted'), encoding='utf-8')

    with pytest.raises(PrivateChatStorageError, match='unfinished project link'):
        rename_course_chat(lib, course['id'], chat2['id'], 'Should be blocked')
    with pytest.raises(PrivateChatStorageError, match='unfinished project link'):
        send_course_chat_message(lib, course['id'], chat2['id'], message='Blocked send', request_id='mb_blk')
    # Ensure `_apply_link_journal_record_locked` itself returns False without mutating SQLite.
    ok, _seq = _apply_link_journal_record_locked(lib, plans[0], wr_store=wr_store)
    assert ok is False


def test_course_send_and_regenerate_recheck_policy_and_cancel_before_call1_dispatch(tmp_path: Path):
    import threading
    from book_library.assistant.course_chat import (
        stream_course_chat_message,
        stream_course_chat_regenerate,
    )
    from book_library.assistant.budget import assistant_budget_meter

    lib, _kc, adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Pre-Call1 Recheck Seminar', term='Fall 2026', retain_until='2027-12-01')
    chat = create_course_chat(lib, course['id'], title='Recheck test chat')

    # Seed one turn first so regenerate also has a target turn.
    first = send_course_chat_message(
        lib, course['id'], chat['id'], message='First question.', level='everyday', request_id='rc_seed'
    )
    first_asst_id = first['assistant_turn']['id']
    calls_before = len(adapter.calls)

    # Case 1: Policy flips to forbid_all_ai right when 'waiting' yields on send -> 0 provider calls, budget released!
    meter_before = assistant_budget_meter(lib)
    with pytest.raises(PrivateChatConflictError):
        for ev in stream_course_chat_message(
            lib, course['id'], chat['id'], message='Should abort before Call 1.', request_id='rc_send_forbid'
        ):
            if ev.get('type') == 'status' and ev.get('stage') == 'waiting':
                update_course(lib, course['id'], ai_policy_restrictions={'forbid_all_ai': True})
    assert len(adapter.calls) == calls_before
    assert assistant_budget_meter(lib)['spent_or_reserved_usd'] == meter_before['spent_or_reserved_usd']

    # Restore policy; Case 2: Cancel right when 'waiting' yields on regenerate -> 0 provider calls, budget released!
    update_course(lib, course['id'], ai_policy_restrictions={'forbid_all_ai': False})
    cancel_ev = threading.Event()
    events_regen = []
    for ev in stream_course_chat_regenerate(
        lib,
        course['id'],
        chat['id'],
        first_asst_id,
        request_id='rc_regen_cancel',
        cancel_event=cancel_ev,
    ):
        events_regen.append(ev)
        if ev.get('type') == 'status' and ev.get('stage') == 'waiting':
            cancel_ev.set()
    assert len(adapter.calls) == calls_before
    assert events_regen[-1]['type'] == 'stopped'
    assert events_regen[-1]['dispatched'] is False
    assert assistant_budget_meter(lib)['spent_or_reserved_usd'] == meter_before['spent_or_reserved_usd']

    # Case 3: Policy changes right when 'waiting' yields on regenerate -> 0 provider calls, budget released!
    with pytest.raises(PrivateChatConflictError) as exc_pol:
        for ev in stream_course_chat_regenerate(
            lib,
            course['id'],
            chat['id'],
            first_asst_id,
            request_id='rc_regen_pol',
        ):
            if ev.get('type') == 'status' and ev.get('stage') == 'waiting':
                update_course(lib, course['id'], ai_activity_rules={'outlining': True})
    assert exc_pol.value.code == 'policy_changed'
    assert len(adapter.calls) == calls_before
    assert assistant_budget_meter(lib)['spent_or_reserved_usd'] == meter_before['spent_or_reserved_usd']


def test_linking_course_chat_with_edited_root_prompt_preserves_null_parent(tmp_path: Path):
    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Root Edit Link Seminar', term='Fall 2026', retain_until='2027-12-01')

    # Test with BOTH work_record_enabled=True and work_record_enabled=False!
    for wr_on, suffix in ((True, 'wr_on'), (False, 'wr_off')):
        project = lib.create_project(
            title=f'Root Edit Essay {suffix}',
            course_id=course['id'],
            work_record_enabled=wr_on,
        )
        chat = create_course_chat(lib, course['id'], title=f'Root edit chat {suffix}')
        r1 = send_course_chat_message(
            lib,
            course['id'],
            chat['id'],
            message='Original root prompt.',
            level='everyday',
            request_id=f're_1_{suffix}',
        )
        orig_root_user_id = r1['user_turn']['id']
        assert r1['user_turn']['parent_turn_id'] is None

        # Edit and resend the root prompt -> replaces_turn_id=orig_root_user_id, parent_turn_id=None!
        r2 = send_course_chat_message(
            lib,
            course['id'],
            chat['id'],
            message='Edited root prompt.',
            level='everyday',
            replaces_turn_id=orig_root_user_id,
            request_id=f're_2_{suffix}',
        )
        edited_root_user_id = r2['user_turn']['id']
        assert r2['user_turn']['parent_turn_id'] is None
        assert r2['user_turn']['replaces_turn_id'] == orig_root_user_id

        linked = link_chat_to_project(lib, chat['id'], project['id'], request_id=f're_link_{suffix}')
        assert linked['ok'] is True

        pchat = get_project_chat(lib, project['id'], chat['id'])
        by_tid = {t['id']: t for t in pchat['turns']}
        assert by_tid[edited_root_user_id]['parent_turn_id'] is None
        assert by_tid[edited_root_user_id]['replaces_turn_id'] == orig_root_user_id

        if wr_on:
            ver = verify_project_work_record(lib, project['id'])
            assert ver['valid'] is True
            wr_entries = list(work_record_store(lib).entries(project['id']))
            edited_entry = next(
                e for e in wr_entries if (e.details or {}).get('turn_id') == edited_root_user_id
            )
            assert edited_entry.details.get('parent_turn_id') is None
            assert edited_entry.details.get('replaces_turn_id') == orig_root_user_id


def test_oversized_link_batch_rejected_in_memory_before_journaling_or_creating_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from book_library.assistant import course_chat as cc
    from book_library.assistant.chat import PrivateChatError

    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Oversized Batch Seminar', term='Fall 2026', retain_until='2027-12-01')
    project = lib.create_project(title='Existing Target Essay', course_id=course['id'], work_record_enabled=True)
    chat = create_course_chat(lib, course['id'], title='Large batch chat')
    send_course_chat_message(
        lib, course['id'], chat['id'], message='A prompt exceeding tiny cap.', level='everyday', request_id='ov_1'
    )

    monkeypatch.setattr(cc, 'MAX_BATCH_PENDING_BYTES', 256)

    # 1. link_chat_to_project fails BEFORE writing any link journal.
    with pytest.raises(PrivateChatError, match='too large to link'):
        link_chat_to_project(lib, chat['id'], project['id'], request_id='ov_link')
    assert not _journal_link_path(lib.state, project['id'], chat['id']).exists()

    # 2. start_project_from_chat fails BEFORE creating any project or journal.
    projects_before = len(lib.list_projects())
    with pytest.raises(PrivateChatError, match='too large to link'):
        start_project_from_chat(lib, chat['id'], title='Should Never Exist', request_id='ov_start')
    assert len(lib.list_projects()) == projects_before

    # 3. create_project_with_linked_chats fails BEFORE creating any project or journal.
    with pytest.raises(PrivateChatError, match='too large to link'):
        create_project_with_linked_chats(
            lib,
            title='Should Also Never Exist',
            course_id=course['id'],
            link_chat_ids=[chat['id']],
            request_id='ov_create',
        )
    assert len(lib.list_projects()) == projects_before
    # Course chat remains cleanly readable in course scope.
    assert [c['id'] for c in list_course_chats(lib, course['id'])] == [chat['id']]


def test_exclusive_source_chat_lease_blocks_concurrent_send_link_and_delete(tmp_path: Path):
    from book_library.assistant.chat import (
        _register_active_request,
        _unregister_active_request,
        chat_exclusive_mutation_lease,
    )

    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Lease Guard Seminar', term='Fall 2026', retain_until='2020-01-01')
    project = lib.create_project(title='Lease Target Essay', course_id=course['id'], work_record_enabled=True)
    c_chat = create_course_chat(lib, course['id'], title='Leased course chat')
    p_chat = create_private_chat(lib, title='Leased private chat')

    # Holding the exclusive mutation lease blocks concurrent sends, links, and deletions!
    with chat_exclusive_mutation_lease(
        [c_chat['id'], p_chat['id']],
        state_dir=lib.state,
        conflict_message='Chat is currently being moved.',
    ):
        with pytest.raises(PrivateChatConflictError):
            send_course_chat_message(lib, course['id'], c_chat['id'], message='Concurrent send', request_id='ls_1')
        with pytest.raises(PrivateChatConflictError):
            send_private_chat_message(lib, p_chat['id'], message='Concurrent private send', request_id='ls_2')
        with pytest.raises(PrivateChatConflictError):
            link_chat_to_project(lib, c_chat['id'], project['id'])
        with pytest.raises(PrivateChatConflictError):
            delete_course_chat(lib, course['id'], c_chat['id'], confirmed=True, today=dt.date(2026, 12, 7))
        with pytest.raises(PrivateChatConflictError):
            delete_private_chat(lib, p_chat['id'], confirmed=True)

    # Holding an active send request lease blocks linking and deletion!
    active = _register_active_request(c_chat['id'], 'in_flight_req_1', state_dir=lib.state)
    try:
        with pytest.raises(PrivateChatConflictError):
            link_chat_to_project(lib, c_chat['id'], project['id'])
        with pytest.raises(PrivateChatConflictError):
            delete_course_chat(lib, course['id'], c_chat['id'], confirmed=True, today=dt.date(2026, 12, 7))
    finally:
        _unregister_active_request(active)


def test_atomic_project_create_link_journal_recovers_after_crash_before_save_and_mid_multi_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from book_library.assistant import course_chat as cc
    from book_library.assistant.course_chat import _journal_project_create_link_path

    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Atomic Multi-Link Seminar', term='Fall 2026', retain_until='2027-12-01')
    c1 = create_course_chat(lib, course['id'], title='Course chat alpha')
    c2 = create_course_chat(lib, course['id'], title='Course chat beta')
    send_course_chat_message(lib, course['id'], c1['id'], message='Alpha question.', request_id='am_1')
    send_course_chat_message(lib, course['id'], c2['id'], message='Beta question.', request_id='am_2')

    # Crash right AFTER chat #1 links inside create_project_with_linked_chats (before chat #2 links)!
    class _MidMultiLinkCrash(BaseException):
        pass

    orig_apply = cc._apply_link_journal_record_locked
    seen_calls = {'n': 0}

    def _crash_on_second_chat(lib_arg, rec_arg, **kw):
        seen_calls['n'] += 1
        if seen_calls['n'] == 1:
            return orig_apply(lib_arg, rec_arg, **kw)
        raise _MidMultiLinkCrash('Simulated power loss between chat #1 and chat #2')

    monkeypatch.setattr(cc, '_apply_link_journal_record_locked', _crash_on_second_chat)
    with pytest.raises(_MidMultiLinkCrash):
        create_project_with_linked_chats(
            lib,
            title='Recovered Multi-Link Essay',
            course_id=course['id'],
            link_chat_ids=[c1['id'], c2['id']],
            request_id='am_create_1',
        )
    monkeypatch.undo()

    # The atomic project_create_link_*.json journal MUST still exist, and chat #2 is not yet linked.
    projects_all = lib.list_projects()
    # Calling lib.list_projects() triggers automatic journal recovery for the project + ALL selected chats!
    recovered_proj = next(p for p in projects_all if p['title'] == 'Recovered Multi-Link Essay')
    assert not _journal_project_create_link_path(lib.state, recovered_proj['id']).exists()
    assert list_course_chats(lib, course['id']) == []
    linked_chats = list_project_chats(lib, recovered_proj['id'])
    assert {c['id'] for c in linked_chats} == {c1['id'], c2['id']}
    assert verify_project_work_record(lib, recovered_proj['id'])['valid'] is True


def test_delete_project_work_record_restores_only_pre_link_course_turns(tmp_path: Path):
    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Restore Boundary Seminar', term='Fall 2026', retain_until='2027-12-01')
    project = lib.create_project(title='Boundary Essay', course_id=course['id'], work_record_enabled=True)
    chat = create_course_chat(lib, course['id'], title='Course chat with post-link turns')

    pre = send_course_chat_message(
        lib, course['id'], chat['id'], message='Pre-link course prompt.', level='everyday', request_id='rb_pre'
    )
    pre_turn_ids = {pre['user_turn']['id'], pre['assistant_turn']['id']}
    link_chat_to_project(lib, chat['id'], project['id'])

    # Send a live project-era turn AFTER linking (under project policy).
    post = send_project_chat_message(
        lib, project['id'], chat['id'], message='Post-link project prompt.', level='everyday', request_id='rb_post'
    )
    post_turn_ids = {post['user_turn']['id'], post['assistant_turn']['id']}
    assert len(get_project_chat(lib, project['id'], chat['id'])['turns']) == 4

    # Delete the project work record (retention elapsed for test).
    update_course(lib, course['id'], retain_until='2020-01-01')
    delete_project_work_record(lib, project['id'], confirm=True, confirm_project_id=project['id'])

    restored = get_course_chat(lib, course['id'], chat['id'])
    restored_ids = {t['id'] for t in restored['turns']}
    assert restored_ids == pre_turn_ids
    assert restored_ids.isdisjoint(post_turn_ids)
    assert all(t['work_record_entry_id'] is None for t in restored['turns'])


def test_start_project_replay_with_pending_journal_no_deadlock_and_link_replay_scope_checks(tmp_path: Path):
    from book_library.assistant.project_chat import _journal_turn_path, _write_journal_atomic

    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course_a = create_course(lib, title='Replay Course A', term='Fall 2026', retain_until='2027-12-01')
    course_b = create_course(lib, title='Replay Course B', term='Fall 2026', retain_until='2027-12-01')

    # 1. Start-project replay must NOT deadlock even when a pending project-chat journal exists!
    c_start = create_course_chat(lib, course_a['id'], title='Start replay chat')
    send_course_chat_message(lib, course_a['id'], c_start['id'], message='Seed prompt.', request_id='sr_seed')
    started = start_project_from_chat(
        lib,
        c_start['id'],
        title='Replay Target Project',
        expected_source_kind='course',
        expected_course_id=course_a['id'],
        request_id='sr_req_1',
    )
    pid = started['project_id']
    # Plant a benign stale turn journal file so get_project_chat triggers reconcile_project_chat_journal!
    _write_journal_atomic(
        lib.state,
        _journal_turn_path(lib.state, pid, c_start['id']),
        {'version': 1, 'kind': 'unrelated_noop', 'project_id': pid, 'chat_id': c_start['id']},
    )
    replayed_start = start_project_from_chat(
        lib,
        c_start['id'],
        title='Replay Target Project',
        expected_source_kind='course',
        expected_course_id=course_a['id'],
        request_id='sr_req_1',
    )
    assert replayed_start['replayed'] is True
    assert replayed_start['project_id'] == pid

    # 2. Link replay must enforce expected_source_kind and expected_course_id!
    c_link = create_course_chat(lib, course_a['id'], title='Scoped replay link chat')
    send_course_chat_message(lib, course_a['id'], c_link['id'], message='Scoped prompt.', request_id='lr_seed')
    link_chat_to_project(
        lib,
        c_link['id'],
        pid,
        expected_source_kind='course',
        expected_course_id=course_a['id'],
        request_id='lr_req_1',
    )
    with pytest.raises(PrivateChatNotFoundError):
        link_chat_to_project(
            lib, c_link['id'], pid, expected_source_kind='private', request_id='lr_req_1'
        )
    with pytest.raises(PrivateChatNotFoundError):
        link_chat_to_project(
            lib,
            c_link['id'],
            pid,
            expected_source_kind='course',
            expected_course_id=course_b['id'],
            request_id='lr_req_1',
        )
    ok_replay = link_chat_to_project(
        lib,
        c_link['id'],
        pid,
        expected_source_kind='course',
        expected_course_id=course_a['id'],
        request_id='lr_req_1',
    )
    assert ok_replay['replayed'] is True


def test_course_retry_fingerprints_terminal_status_replays_long_request_id_and_service_delete(tmp_path: Path):
    from book_library.assistant.chat import PrivateChatError
    from book_library.assistant.course_chat import (
        stream_course_chat_message,
        stream_course_chat_regenerate,
    )
    from book_library.assistant.provider import ProviderTimeoutError

    lib, _kc, adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Retry & Service Seminar', term='Fall 2026', retain_until='2020-01-01')
    chat = create_course_chat(lib, course['id'], title='Retry test chat')

    # 1. Long 120-char request_id stays bounded <= 160 chars in budget ledger AND replays cleanly without parent_turn_id!
    long_req_send = 'req_long_' + ('a' * 110)
    res1 = send_course_chat_message(
        lib,
        course['id'],
        chat['id'],
        message='First long-id prompt.',
        level='everyday',
        request_id=long_req_send,
    )
    assert res1['status'] == 'completed'
    calls_after_send = len(adapter.calls)
    replay_events = list(
        stream_course_chat_message(
            lib,
            course['id'],
            chat['id'],
            message='First long-id prompt.',
            level='everyday',
            request_id=long_req_send,
        )
    )
    assert len(adapter.calls) == calls_after_send
    assert replay_events[-1]['type'] == 'done'
    assert replay_events[-1]['replayed'] is True

    # 2. Regenerate targeting a USER turn with a long request_id replays cleanly!
    user_turn_id = res1['user_turn']['id']
    long_req_regen = 'req_regen_' + ('b' * 109)
    reg1 = regenerate_course_chat_reply(
        lib,
        course['id'],
        chat['id'],
        user_turn_id,
        level='everyday',
        request_id=long_req_regen,
    )
    assert reg1['status'] == 'completed'
    calls_after_regen = len(adapter.calls)
    regen_replay = list(
        stream_course_chat_regenerate(
            lib,
            course['id'],
            chat['id'],
            user_turn_id,
            level='everyday',
            request_id=long_req_regen,
        )
    )
    assert len(adapter.calls) == calls_after_regen
    assert regen_replay[-1]['type'] == 'done'
    assert regen_replay[-1]['replayed'] is True

    # 3. Failed course turn replays as type='error' (never falsely type='done')!
    adapter.scripted_responses.append(
        ProviderTimeoutError('Simulated provider timeout', provider='openai', model='gpt-6.2-sol')
    )
    with pytest.raises(ProviderTimeoutError):
        send_course_chat_message(
            lib,
            course['id'],
            chat['id'],
            message='Will time out.',
            level='everyday',
            request_id='req_fail_1',
        )
    failed_replay = list(
        stream_course_chat_message(
            lib, course['id'], chat['id'], message='Will time out.', level='everyday', request_id='req_fail_1'
        )
    )
    assert failed_replay[-1]['type'] == 'error'
    assert failed_replay[-1]['replayed'] is True
    assert failed_replay[-1]['assistant_turn']['status'] == 'failed'

    # 4. Library.delete_course_chat forwards confirmed=False (fails closed) and confirmed=True (deletes)!
    with pytest.raises(PrivateChatError, match='Confirm deletion'):
        lib.delete_course_chat(course['id'], chat['id'], today=dt.date(2026, 12, 7))
    deleted = lib.delete_course_chat(course['id'], chat['id'], confirmed=True, today=dt.date(2026, 12, 7))
    assert deleted['ok'] is True
    assert list_course_chats(lib, course['id']) == []


def test_empty_zero_turn_linked_chat_does_not_mark_has_ai_assistance(tmp_path: Path):
    from book_library.work_record.finish_submit import build_guided_disclosure_template

    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Zero Turn Seminar', term='Fall 2026', retain_until='2027-12-01')
    project = lib.create_project(title='Zero Turn Essay', course_id=course['id'], work_record_enabled=True)
    empty_chat = create_course_chat(lib, course['id'], title='Unused empty course chat')

    link_chat_to_project(lib, empty_chat['id'], project['id'])
    entries = list(work_record_store(lib).entries(project['id']))
    tallies = compute_ai_activity_tallies(entries)
    assert tallies['assistant_chat_linked_count'] == 1
    assert tallies['assistant_chat_turn_count'] == 0
    assert tallies['has_ai_assistance'] is False

    disclosure = build_ai_disclosure_draft(
        tallies=tallies,
        proofread_summaries=[],
        course_ai_level=None,
        course_ai_level_source=None,
        include_assistive_technology_disclosure=False,
    )
    assert 'No generative AI assistance is recorded' in disclosure['text']

    guided = build_guided_disclosure_template(
        project=project,
        entries=entries,
        work_record_enabled=True,
        include_assistive_technology_disclosure=False,
    )
    assert guided['has_ai_assistance'] is False
    assert guided['facts']['activities_used'] == []
    assert 'No generative AI assistance is recorded' in guided['text']


def test_delete_project_work_record_restores_empty_linked_course_chat_with_created_at(tmp_path: Path):
    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(lib, title='Empty Linked Restore Seminar', term='Fall 2026', retain_until='2027-12-01')

    # Case 1: Empty 0-turn course chat linked -> post-link project turn added -> record deleted (include_unrecorded=False path).
    project_wr = lib.create_project(title='Empty Linked WR Essay', course_id=course['id'], work_record_enabled=True)
    empty_chat_wr = create_course_chat(lib, course['id'], title='Empty course chat with post-link turn')
    orig_created_wr = empty_chat_wr['created_at']
    link_chat_to_project(lib, empty_chat_wr['id'], project_wr['id'])
    send_project_chat_message(
        lib,
        project_wr['id'],
        empty_chat_wr['id'],
        message='Post-link turn that should not survive deletion.',
        level='everyday',
        request_id='elr_post_1',
    )
    update_course(lib, course['id'], retain_until='2020-01-01')
    delete_project_work_record(lib, project_wr['id'], confirm=True, confirm_project_id=project_wr['id'])

    restored_wr = get_course_chat(lib, course['id'], empty_chat_wr['id'])
    assert restored_wr['home_kind'] == 'course'
    assert restored_wr['turns'] == []
    assert restored_wr['updated_at'] == orig_created_wr

    # Case 2: Empty 0-turn course chat linked with NO post-link turns -> record deleted (include_unrecorded=True path via delete_project_chats_for_deleted_record).
    from book_library.assistant.project_chat import delete_project_chats_for_deleted_record
    from book_library.storage import writer

    project_off = lib.create_project(title='Empty Linked Off Essay', course_id=course['id'], work_record_enabled=False)
    empty_chat_off = create_course_chat(lib, course['id'], title='Empty course chat wr off')
    orig_created_off = empty_chat_off['created_at']
    link_chat_to_project(lib, empty_chat_off['id'], project_off['id'])
    with writer(lib.state):
        delete_project_chats_for_deleted_record(lib, project_off['id'], include_unrecorded=True)

    restored_off = get_course_chat(lib, course['id'], empty_chat_off['id'])
    assert restored_off['home_kind'] == 'course'
    assert restored_off['turns'] == []
    assert restored_off['updated_at'] == orig_created_off


def test_link_private_chat_recovers_crashed_continuation_journal_under_lease(tmp_path: Path):
    """Linking a private chat blocks an active paused continuation, and recovers a crashed continue journal under the mutation lease."""
    from book_library.assistant import (
        TOOL_SEARCH_LIBRARY,
        TokenUsage,
        ToolCall,
        configure_tool_step_cap,
        make_tool_call_response,
    )
    from book_library.assistant.chat import (
        PRIVATE_CHAT_JOURNAL_DIRNAME,
        _private_continue_journal_path,
        _write_private_journal_atomic,
    )
    from book_library.assistant.project_chat import get_project_chat

    lib, _kc, _default_adapter = _setup_library(tmp_path, with_restricted_book=True)
    configure_tool_step_cap(lib, 1)
    project = lib.create_project(title='Recovered Private Research Paper', work_record_enabled=True)
    priv = create_private_chat(lib, title='Crashed private research')

    tool_adapter = FakeAssistantProvider()
    tool_adapter.queue_responses([
        make_tool_call_response(
            model='gpt-6.2-sol',
            calls=[
                ToolCall(
                    id='call_priv_search_1',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'chronometers', 'mode': 'exact'},
                )
            ],
            usage=TokenUsage(input_tokens=60, output_tokens=20, total_tokens=80),
        ),
        make_tool_call_response(
            model='gpt-6.2-sol',
            calls=[
                ToolCall(
                    id='call_priv_search_2',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'tidal archive', 'mode': 'exact'},
                )
            ],
            usage=TokenUsage(input_tokens=70, output_tokens=25, total_tokens=95),
        ),
    ])
    paused = send_private_chat_message(
        lib,
        priv['id'],
        message='Search my library for chronometers.',
        level='everyday',
        request_id='priv_pause_link_1',
        adapter=tool_adapter,
    )
    assert paused['status'] == 'ask_to_continue'
    cont = paused['pending_continuation']
    assert cont is not None

    # 1. While the continuation is simply paused (no crash journal), linking is refused cleanly.
    with pytest.raises(PrivateChatConflictError) as exc_paused:
        link_chat_to_project(lib, priv['id'], project['id'], request_id='link_paused_blocked')
    assert exc_paused.value.code == 'chat_paused_continuation'

    # 2. Simulate an abrupt process crash mid-continue: private continue journal on disk + stale continuation row.
    state_dir = Path(lib.state)
    jpath = _private_continue_journal_path(state_dir, priv['id'], 'crashed_cont_req_1')
    _write_private_journal_atomic(
        state_dir,
        jpath,
        {
            'kind': 'private_continue_attempt',
            'chat_id': priv['id'],
            'continuation_id': cont['id'],
            'continue_request_id': 'crashed_cont_req_1',
            'continue_action': 'continue',
            'request_id': 'priv_pause_link_1',
            'reported_model': 'gpt-6.2-sol',
            'tool_calls': list(cont['tool_calls']),
            'passage_pointers': list(cont['passage_pointers']),
            'usage': {'input_tokens': 60, 'output_tokens': 20, 'total_tokens': 80, 'complete': True},
            'cost_usd': '0.000320',
            'cost_basis': 'actual',
            'created_at': '2026-12-07T11:00:00Z',
        },
    )
    priv_jdir = state_dir / PRIVATE_CHAT_JOURNAL_DIRNAME
    assert list(priv_jdir.glob('private_continue_*.json'))

    # Linking directly (without calling get_private_chat first) recovers the journal under chat_exclusive_mutation_lease
    # and attaches the recovered turns + research metadata whole into the project work record.
    linked = link_chat_to_project(lib, priv['id'], project['id'], request_id='link_after_crash_1')
    assert linked['link']['linked_turn_count'] == 2
    assert list(priv_jdir.glob('*.json')) == []

    proj_chat = get_project_chat(lib, project['id'], priv['id'])
    assert proj_chat['pending_continuation'] is None
    assert len(proj_chat['turns']) == 2
    asst_turn = proj_chat['turns'][1]
    assert asst_turn['role'] == 'assistant'
    assert asst_turn['linked_after_the_fact'] is True
    assert len(asst_turn['tool_calls']) == 1
    assert asst_turn['tool_calls'][0]['tool_name'] == TOOL_SEARCH_LIBRARY
    assert len(asst_turn['passage_pointers']) >= 1

    vr = verify_project_work_record(lib, project['id'])
    assert vr['valid'] is True
    entries = work_record_store(lib).entries(project['id'])
    derived = derive_assistant_chats(entries)
    assert len(derived['chats']) == 1
    assert derived['chats'][0]['linked_after_the_fact'] is True
    derived_asst = derived['chats'][0]['all_turns'][1]
    assert len(derived_asst['tool_calls']) == 1
    assert derived_asst['tool_calls'][0]['tool_name'] == TOOL_SEARCH_LIBRARY
    assert len(derived_asst['passage_pointers']) >= 1


def test_redacting_source_home_kind_hides_linked_chat_origin_in_html_and_markdown_exports(tmp_path: Path):
    """Redacting details.source_home_kind hides course/private origin labels in both HTML and Markdown exports."""
    import io
    import zipfile

    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    course = create_course(
        lib,
        title='Hidden Origin Seminar',
        term='Fall 2026',
        retain_until='2027-06-01',
    )
    project = lib.create_project(
        title='Origin Redaction Paper',
        course_id=course['id'],
        work_record_enabled=True,
    )

    cchat = create_course_chat(lib, course['id'], title='Course seed chat')
    send_course_chat_message(
        lib,
        course['id'],
        cchat['id'],
        message='Course prompt before link.',
        level='everyday',
        request_id='red_origin_c1',
    )
    link_chat_to_project(lib, cchat['id'], project['id'], request_id='red_origin_link_c')

    pchat = create_private_chat(lib, title='Private seed chat')
    send_private_chat_message(
        lib,
        pchat['id'],
        message='Private prompt before link.',
        level='everyday',
        request_id='red_origin_p1',
    )
    link_chat_to_project(lib, pchat['id'], project['id'], request_id='red_origin_link_p')

    entries = work_record_store(lib).entries(project['id'])
    link_entries = [e for e in entries if e.entry_type == 'assistant_chat_linked']
    assert len(link_entries) == 2

    # Redact details.source_home_kind on both link entries (course & private).
    for le in link_entries:
        raw_kind = str(le.details['source_home_kind'])
        redact_project_entry(
            lib,
            project['id'],
            entry_id=le.entry_id,
            field='details.source_home_kind',
            start=0,
            end=len(raw_kind),
            reason='Withhold chat origin',
            export_scope='all',
        )

    md_export = export_project_work_record(lib, project['id'], fmt='markdown')['content']
    html_export = export_project_work_record(lib, project['id'], fmt='html')['content']

    for label, text in (('markdown', md_export), ('html', html_export)):
        lowered = text.lower()
        assert 'from course chat' not in lowered, f'{label} leaked course chat origin'
        assert 'from private chat' not in lowered, f'{label} leaked private chat origin'
        assert 'linked course chat' not in lowered, f'{label} leaked course chat summary'
        assert 'linked private chat' not in lowered, f'{label} leaked private chat summary'
        assert 'Withhold chat origin' in text, f'{label} missing visible redaction marker'
        # Course title must not appear inside Origin & linking when source_home_kind is redacted.
        assert '(“Hidden Origin Seminar”)' not in text, f'{label} leaked course title via origin line'

    # Also verify Record packet bundle does not reveal redacted origin labels.
    bundle = export_project_submission_bundle(lib, project['id'])
    with zipfile.ZipFile(io.BytesIO(bundle['zip_bytes'])) as zf:
        bundle_md = zf.read('index.md').decode('utf-8')
        bundle_html = zf.read('index.html').decode('utf-8')
    assert 'from course chat' not in bundle_md.lower()
    assert 'from private chat' not in bundle_md.lower()
    assert 'from course chat' not in bundle_html.lower()
    assert 'from private chat' not in bundle_html.lower()


def test_linked_private_chat_preserves_suggestions_and_citations_and_record_deletion_cleans_up_both(
    tmp_path: Path,
):
    """Linking preserves suggested selections + citation drafts, allows project-scoped confirm, and record deletion leaves zero orphan suggestion rows."""
    import json

    from book_library.assistant import (
        TOOL_DRAFT_CITATION,
        TOOL_SEARCH_LIBRARY,
        TOOL_SUGGEST_SELECTION,
        CompletionRequest,
        CompletionResponse,
        TokenUsage,
        ToolCall,
        confirm_chat_selection_suggestion,
        confirm_project_chat_selection_suggestion,
        send_project_chat_message,
    )
    from book_library.assistant.chat import _open_chat_db_ro
    from book_library.assistant.course_chat import get_course_chat
    from book_library.work_record.models import SELECTION_SUGGESTED_ACCEPTED_PROVENANCE
    from book_library.work_records import delete_project_work_record

    lib, _kc, _adapter = _setup_library(tmp_path, with_restricted_book=True)
    course = create_course(
        lib,
        title='Maritime Research Seminar',
        term='Fall 2026',
        retain_until='2027-06-01',
    )
    project = lib.create_project(
        title='Harbor Chronometers Paper',
        course_id=course['id'],
        work_record_enabled=True,
    )

    # 1. Private chat produces a pending suggested selection AND a Chicago 18 citation draft.
    class _ScriptedAdapter(FakeAssistantProvider):
        def __init__(self, handlers):
            super().__init__(provider_id='openai', available_models={'gpt-6.2-sol'})
            self._handlers = list(handlers)

        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            return self._handlers.pop(0)(request)

    priv = create_private_chat(lib, title='Private maritime sources')
    captured_handle: dict[str, str] = {}

    def priv_step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=60, output_tokens=20, total_tokens=80),
            tool_calls=(
                ToolCall(
                    id='call_priv_srch',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'chronometers', 'mode': 'exact'},
                ),
            ),
        )

    def priv_step_2(req: CompletionRequest) -> CompletionResponse:
        tool_msgs = [m for m in req.messages if m.role == 'tool' and m.tool_name == TOOL_SEARCH_LIBRARY]
        assert tool_msgs
        body = json.loads(tool_msgs[-1].content)
        handle = str(body['direct'][0]['passage_pointer']['handle'])
        captured_handle['priv'] = handle
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=90, output_tokens=35, total_tokens=125),
            tool_calls=(
                ToolCall(
                    id='call_priv_sugg',
                    name=TOOL_SUGGEST_SELECTION,
                    arguments={'handle': handle, 'reason': 'Core maritime chronometer passage.'},
                ),
                ToolCall(
                    id='call_priv_cite',
                    name=TOOL_DRAFT_CITATION,
                    arguments={'handle': handle},
                ),
            ),
        )

    def priv_step_3(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text=f'Found chronometer evidence at [{captured_handle["priv"]}] and prepared a suggested selection plus citation draft.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=120, output_tokens=40, total_tokens=160),
        )

    priv_adapter = _ScriptedAdapter([priv_step_1, priv_step_2, priv_step_3])
    priv_send = send_private_chat_message(
        lib,
        priv['id'],
        message='Find chronometer passages, suggest a selection, and draft a citation.',
        level='everyday',
        request_id='priv_sugg_cite_1',
        adapter=priv_adapter,
    )
    assert priv_send['status'] == 'completed'
    priv_asst = priv_send['assistant_turn']
    assert len(priv_asst['suggested_selections']) == 1
    assert priv_asst['suggested_selections'][0]['status'] == 'pending'
    assert len(priv_asst['citation_drafts']) == 1
    priv_sugg_id = str(priv_asst['suggested_selections'][0]['id'])

    # 2. Link the private chat whole into the project.
    link_chat_to_project(lib, priv['id'], project['id'], request_id='link_priv_sugg_1')

    # Verify suggestion migrated to project scope and citation drafts survived intact.
    proj_priv_chat = get_project_chat(lib, project['id'], priv['id'])
    linked_asst = proj_priv_chat['turns'][1]
    assert len(linked_asst['suggested_selections']) == 1
    assert linked_asst['suggested_selections'][0]['home_kind'] == 'project'
    assert linked_asst['suggested_selections'][0]['project_id'] == project['id']
    assert linked_asst['suggested_selections'][0]['status'] == 'pending'
    assert len(linked_asst['citation_drafts']) == 1

    # Stale private-chat confirmation endpoint refuses cleanly with 409 chat_linked.
    with pytest.raises(PrivateChatConflictError) as exc_linked:
        confirm_chat_selection_suggestion(lib, priv['id'], priv_sugg_id)
    assert exc_linked.value.code == 'chat_linked'

    # Confirming in project scope creates the Selection with provenance and records it in the project work record.
    confirmed = confirm_project_chat_selection_suggestion(
        lib,
        project['id'],
        priv['id'],
        priv_sugg_id,
    )
    assert confirmed['status'] == 'confirmed'
    assert confirmed['suggestion']['status'] == 'confirmed'
    assert confirmed['selection'] is not None
    assert confirmed['selection']['provenance']['label'] == SELECTION_SUGGESTED_ACCEPTED_PROVENANCE
    vr = verify_project_work_record(lib, project['id'])
    assert vr['valid'] is True
    assert any(
        e.entry_type == 'selection_created' and e.details.get('suggestion_id') == priv_sugg_id
        for e in work_record_store(lib).entries(project['id'])
    )

    # 3. Link a course chat into the same project and create a post-link project turn with a suggested selection.
    cchat = create_course_chat(lib, course['id'], title='Course chronometer brainstorm')
    send_course_chat_message(
        lib,
        course['id'],
        cchat['id'],
        message='Initial course brainstorm before linking.',
        level='everyday',
        request_id='course_prelink_sugg_1',
    )
    link_chat_to_project(lib, cchat['id'], project['id'], request_id='link_course_sugg_1')

    def proj_step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=60, output_tokens=20, total_tokens=80),
            tool_calls=(
                ToolCall(
                    id='call_proj_srch',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'chronometers', 'mode': 'exact'},
                ),
            ),
        )

    def proj_step_2(req: CompletionRequest) -> CompletionResponse:
        tool_msgs = [m for m in req.messages if m.role == 'tool' and m.tool_name == TOOL_SEARCH_LIBRARY]
        handle = str(json.loads(tool_msgs[-1].content)['direct'][0]['passage_pointer']['handle'])
        captured_handle['proj'] = handle
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=80, output_tokens=25, total_tokens=105),
            tool_calls=(
                ToolCall(
                    id='call_proj_sugg',
                    name=TOOL_SUGGEST_SELECTION,
                    arguments={'handle': handle, 'reason': 'Post-link project suggestion.'},
                ),
            ),
        )

    def proj_step_3(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text=f'Suggested a passage at [{captured_handle["proj"]}] during project work.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=100, output_tokens=30, total_tokens=130),
        )

    proj_adapter = _ScriptedAdapter([proj_step_1, proj_step_2, proj_step_3])
    post_send = send_project_chat_message(
        lib,
        project['id'],
        cchat['id'],
        message='Search chronometers and suggest a selection for the project.',
        level='everyday',
        request_id='post_link_proj_sugg_1',
        adapter=proj_adapter,
    )
    assert post_send['status'] == 'completed'
    assert len(post_send['assistant_turn']['suggested_selections']) == 1

    # 4. Delete the project work record (retention elapsed for test):
    #    linked private chat + its suggestions are deleted; linked course chat returns to course with ONLY pre-link turns
    #    and zero orphaned post-link suggestion rows.
    update_course(lib, course['id'], retain_until='2020-01-01')
    delete_project_work_record(
        lib,
        project['id'],
        confirm=True,
        confirm_project_id=project['id'],
    )
    restored = get_course_chat(lib, course['id'], cchat['id'])
    assert restored['home_kind'] == 'course'
    assert len(restored['turns']) == 2
    assert all(not t.get('linked_after_the_fact') for t in restored['turns'])

    with _open_chat_db_ro(Path(lib.state)) as conn:
        assert conn.execute('SELECT COUNT(*) FROM chat_selection_suggestions').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM chats WHERE id = ?', (priv['id'],)).fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM chat_project_links').fetchone()[0] == 0
