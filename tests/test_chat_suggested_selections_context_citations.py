"""Tests for suggested selections, project context tools, Chicago 18 citation drafts, and Zotero reuse in chat."""
from __future__ import annotations

from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any

from fastapi.testclient import TestClient
import pytest

from book_library import ai_permissions, unit_citations
from book_library.assistant import (
    ALL_CHAT_TOOL_NAMES,
    BASE_INSTRUCTIONS_VERSION,
    LIBRARY_RESEARCH_TOOL_DEFINITIONS,
    PROJECT_BASE_INSTRUCTIONS_VERSION,
    PROJECT_CHAT_TOOL_DEFINITIONS,
    TOOL_DRAFT_CITATION,
    TOOL_LIST_PROJECT_SELECTIONS,
    TOOL_LIST_PROJECT_WORK_NOTES,
    TOOL_SEARCH_LIBRARY,
    TOOL_SUGGEST_SELECTION,
    ChatRequestCancelledError,
    CompletionRequest,
    CompletionResponse,
    FakeAssistantProvider,
    MemoryKeychainBackend,
    PrivateChatConflictError,
    TokenUsage,
    ToolCall,
    accept_assistant_budget,
    confirm_chat_selection_suggestion,
    confirm_project_chat_selection_suggestion,
    configure_assistant_model,
    configure_tool_step_cap,
    continue_project_chat,
    create_private_chat,
    create_project_chat,
    dismiss_chat_selection_suggestion,
    dismiss_project_chat_selection_suggestion,
    get_base_instructions,
    get_private_chat,
    get_project_chat,
    save_provider_key,
    send_private_chat_message,
    send_project_chat_message,
    set_assistant_enabled,
)
from book_library.assistant.instructions import (
    BASE_INSTRUCTIONS_TEXT,
    BASE_INSTRUCTIONS_V1_TEXT,
    BASE_INSTRUCTIONS_V1_VERSION,
    BASE_INSTRUCTIONS_V2_TEXT,
    BASE_INSTRUCTIONS_V2_VERSION,
    PROJECT_BASE_INSTRUCTIONS_TEXT,
    PROJECT_BASE_INSTRUCTIONS_V1_TEXT,
    PROJECT_BASE_INSTRUCTIONS_V1_VERSION,
    PROJECT_BASE_INSTRUCTIONS_V2_TEXT,
    PROJECT_BASE_INSTRUCTIONS_V2_VERSION,
    PROJECT_BASE_INSTRUCTIONS_V3_TEXT,
    PROJECT_BASE_INSTRUCTIONS_V3_VERSION,
)
from book_library.service import Library
from book_library.web import create_app
from book_library.work_record.bundle import build_bundle_zip_bytes, verify_bundle_zip
from book_library.work_record.models import (
    SELECTION_SUGGESTED_ACCEPTED_PROVENANCE,
    Actor,
    WorkRecordIntegrityError,
)
from book_library.work_records import (
    add_work_note,
    dismiss_work_note,
    export_project_submission_bundle,
    export_project_work_record,
    verify_project_work_record,
    work_record_store,
)

from test_chat_research_tools import (
    EXTERNAL_PHRASE,
    LOCAL_CANARY,
    LOCAL_FOOTNOTE_CANARY,
    _ScriptedToolProvider,
    _last_tool_payload,
    _serialize_requests,
    _setup_research_library,
)


def _csrf_headers(client: TestClient) -> dict[str, str]:
    resp = client.get('/api/ui/bootstrap')
    assert resp.status_code == 200
    token = resp.json()['csrf']
    assert token
    return {
        'X-CSRF-Token': token,
        'Origin': 'http://127.0.0.1:8765',
        'Content-Type': 'application/json',
    }


def _add_bookshare_source_url(lib: Library, work_id: str, bookshare_url: str) -> None:
    """Attach a personal Bookshare URL to catalog metadata to prove citation drafts never emit it."""
    cat_path = lib.state / 'catalog.json'
    cat = json.loads(cat_path.read_text(encoding='utf-8'))
    work = cat['works'][work_id]
    meta = dict(work.get('metadata') or {})
    meta['source_url'] = bookshare_url
    meta['canonical_url'] = bookshare_url
    work['metadata'] = meta
    work['source_url'] = bookshare_url
    cat_path.write_text(json.dumps(cat, indent=2), encoding='utf-8')


# ---------------------------------------------------------------------------
# 1. Instruction versions immutability & verbatim doc parity
# ---------------------------------------------------------------------------


def test_instruction_versions_v1_through_v4_match_docs_verbatim() -> None:
    doc_path = Path(__file__).resolve().parents[1] / 'docs' / 'assistant-instructions.md'
    doc_text = doc_path.read_text(encoding='utf-8')

    assert BASE_INSTRUCTIONS_VERSION == 'reading-room-base-v3'
    assert PROJECT_BASE_INSTRUCTIONS_VERSION == 'reading-room-project-v4'

    checks = [
        (f'## Current private-chat version: `{BASE_INSTRUCTIONS_VERSION}`', BASE_INSTRUCTIONS_TEXT),
        (f'## Current project-chat version: `{PROJECT_BASE_INSTRUCTIONS_VERSION}`', PROJECT_BASE_INSTRUCTIONS_TEXT),
        (f'### `{BASE_INSTRUCTIONS_V2_VERSION}`', BASE_INSTRUCTIONS_V2_TEXT),
        (f'### `{BASE_INSTRUCTIONS_V1_VERSION}`', BASE_INSTRUCTIONS_V1_TEXT),
        (f'### `{PROJECT_BASE_INSTRUCTIONS_V3_VERSION}`', PROJECT_BASE_INSTRUCTIONS_V3_TEXT),
        (f'### `{PROJECT_BASE_INSTRUCTIONS_V2_VERSION}`', PROJECT_BASE_INSTRUCTIONS_V2_TEXT),
        (f'### `{PROJECT_BASE_INSTRUCTIONS_V1_VERSION}`', PROJECT_BASE_INSTRUCTIONS_V1_TEXT),
    ]
    for marker, expected_text in checks:
        assert marker in doc_text, f'Missing doc section {marker}'
        after = doc_text.split(marker, 1)[1]
        start = after.index('```text\n') + len('```text\n')
        end = after.index('\n```', start)
        assert after[start:end] == expected_text

    assert get_base_instructions('reading-room-base-v1')[1] == BASE_INSTRUCTIONS_V1_TEXT
    assert get_base_instructions('reading-room-base-v2')[1] == BASE_INSTRUCTIONS_V2_TEXT
    assert get_base_instructions('reading-room-base-v3')[1] == BASE_INSTRUCTIONS_TEXT
    assert get_base_instructions('reading-room-project-v1')[1] == PROJECT_BASE_INSTRUCTIONS_V1_TEXT
    assert get_base_instructions('reading-room-project-v2')[1] == PROJECT_BASE_INSTRUCTIONS_V2_TEXT
    assert get_base_instructions('reading-room-project-v3')[1] == PROJECT_BASE_INSTRUCTIONS_V3_TEXT
    assert get_base_instructions('reading-room-project-v4')[1] == PROJECT_BASE_INSTRUCTIONS_TEXT


# ---------------------------------------------------------------------------
# 2. Suggested selections: local preview (even Local only), confirm, dismiss
# ---------------------------------------------------------------------------


def test_suggested_selection_local_only_preview_confirm_and_dismiss_in_project_chat(
    tmp_path: Path,
) -> None:
    """Assistant never creates Selections directly; suggests Local only passage with zero wording
    sent to provider; author previews locally and confirms (with exact provenance) or dismisses
    (recorded in work record + verified bundle/exports)."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    project = lib.create_project(title='Harbor Ethics Paper', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Selection suggestions')

    # Prove NO selections exist initially.
    assert unit_citations.list_project_selections(lib, project['id']) == []

    def step_1(req: CompletionRequest) -> CompletionResponse:
        tool_names = {t.name for t in req.tools}
        assert tool_names == set(ALL_CHAT_TOOL_NAMES)
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=60, output_tokens=20),
            tool_calls=(
                ToolCall(
                    id='call_find_local',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'watchkeeping'},
                ),
                ToolCall(
                    id='call_find_ext',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'civic deliberation'},
                ),
            ),
        )

    def step_2(req: CompletionRequest) -> CompletionResponse:
        # Grab handles from both tool results.
        tool_msgs = [m for m in req.messages if m.role == 'tool']
        local_payload = json.loads(tool_msgs[0].content)
        ext_payload = json.loads(tool_msgs[1].content)
        local_handle = local_payload['direct'][0]['passage_pointer']['handle']
        ext_handle = ext_payload['direct'][0]['passage_pointer']['handle']
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=110, output_tokens=30),
            tool_calls=(
                ToolCall(
                    id='call_sugg_local',
                    name=TOOL_SUGGEST_SELECTION,
                    arguments={
                        'handle': local_handle,
                        'reason': 'Key watchkeeping passage in Harbor Ethics.',
                    },
                ),
                ToolCall(
                    id='call_sugg_ext',
                    name=TOOL_SUGGEST_SELECTION,
                    arguments={
                        'handle': ext_handle,
                        'reason': 'Civic deliberation argument in Civic Rhetoric.',
                    },
                ),
            ),
        )

    def step_3(req: CompletionRequest) -> CompletionResponse:
        # Inspect BOTH suggest_selection tool outputs sent to the provider!
        sugg_msgs = [m for m in req.messages if m.role == 'tool' and m.tool_name == TOOL_SUGGEST_SELECTION]
        assert len(sugg_msgs) == 2
        for sm in sugg_msgs:
            body = json.loads(sm.content)
            assert body['suggested'] is True
            assert body['selection_created'] is False
            assert body['requires_author_confirmation'] is True
            assert 'preview_text' not in body
            assert 'quotation' not in body
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='I have suggested two passages below for you to preview locally and confirm or dismiss.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=150, output_tokens=30),
        )

    provider = _ScriptedToolProvider(
        [step_1, step_2, step_3],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    outcome = send_project_chat_message(
        lib,
        project['id'],
        pchat['id'],
        'Suggest key passages from Harbor Ethics and Civic Rhetoric.',
        keychain=keychain,
        adapter=provider,
    )
    assert outcome['status'] == 'completed'

    # Invariant 5: ZERO Local only canary wording ever entered any outbound provider request!
    serialized_outbound = _serialize_requests(provider.received_requests)
    assert LOCAL_CANARY not in serialized_outbound
    assert LOCAL_FOOTNOTE_CANARY not in serialized_outbound

    # Assistant NEVER creates selections directly!
    assert unit_citations.list_project_selections(lib, project['id']) == []
    sel_file = lib.state / 'selections.jsonl'
    assert not sel_file.exists() or sel_file.read_text(encoding='utf-8').strip() == ''

    asst = outcome['assistant_turn']
    suggs = asst['suggested_selections']
    assert len(suggs) == 2
    local_sugg = next(s for s in suggs if s['work_id'] == meta['local_work_id'])
    ext_sugg = next(s for s in suggs if s['work_id'] == meta['ext_work_id'])

    # Local preview works even for Local only source!
    assert local_sugg['status'] == 'pending'
    assert local_sugg['ai_permission'] == 'local_only'
    assert local_sugg['available_locally'] is True
    assert LOCAL_CANARY in local_sugg['preview_text']
    assert local_sugg['selection_id'] is None

    assert ext_sugg['status'] == 'pending'
    assert ext_sugg['available_locally'] is True
    assert EXTERNAL_PHRASE in ext_sugg['preview_text']

    # Work record recorded two selection_suggested entries (wording-free, agent-attributed).
    entries_before = list(work_record_store(lib).entries(project['id']))
    sugg_entries = [e for e in entries_before if e.entry_type == 'selection_suggested']
    assert len(sugg_entries) == 2
    for se in sugg_entries:
        assert se.actor.kind == 'agent'
        assert se.category == 'ai_assistance'
        assert LOCAL_CANARY not in json.dumps(se.details)
        assert LOCAL_CANARY not in se.summary

    # 1) Author confirms the Local only suggestion with one action!
    confirmed = confirm_project_chat_selection_suggestion(
        lib,
        project['id'],
        pchat['id'],
        local_sugg['id'],
    )
    assert confirmed['ok'] is True
    assert confirmed['status'] == 'confirmed'
    assert confirmed['already_decided'] is False
    assert confirmed['suggestion']['status'] == 'confirmed'
    assert confirmed['suggestion']['provenance'] == SELECTION_SUGGESTED_ACCEPTED_PROVENANCE
    sel = confirmed['selection']
    assert sel is not None
    sel_id = sel['id']
    assert sel['provenance']['label'] == 'suggested by the assistant, accepted by the author'
    assert sel['quotation_receipt']['provenance']['label'] == 'suggested by the assistant, accepted by the author'
    assert confirmed['suggestion']['selection_id'] == sel_id
    assert confirmed['suggestion']['selection_url'] == f'/selections/{sel_id}'
    assert confirmed['suggestion']['citation_url'] == f'/cite/selection/{sel_id}'

    # Selection created as author's (Actor.user(), category=author_work) with provenance in work record!
    entries_after_confirm = list(work_record_store(lib).entries(project['id']))
    sel_created_entries = [e for e in entries_after_confirm if e.entry_type == 'selection_created']
    assert len(sel_created_entries) == 1
    sc = sel_created_entries[0]
    assert sc.actor.kind == 'user'
    assert sc.category == 'author_work'
    assert sc.attestation == 'system_recorded'
    assert sc.details['selection_id'] == sel_id
    assert sc.details['provenance'] == 'suggested by the assistant, accepted by the author'
    assert sc.details['suggestion_id'] == local_sugg['id']
    assert 'suggested by the assistant, accepted by the author' in sc.summary

    # Idempotent re-confirm creates NO duplicate selection or work-record entry!
    reconfirmed = confirm_project_chat_selection_suggestion(
        lib,
        project['id'],
        pchat['id'],
        local_sugg['id'],
    )
    assert reconfirmed['already_decided'] is True
    assert reconfirmed['suggestion']['selection_id'] == sel_id
    assert len([e for e in work_record_store(lib).entries(project['id']) if e.entry_type == 'selection_created']) == 1

    # Dismissing an already-confirmed suggestion fails cleanly with 409 conflict.
    with pytest.raises(PrivateChatConflictError) as conflict_exc:
        dismiss_project_chat_selection_suggestion(lib, project['id'], pchat['id'], local_sugg['id'])
    assert conflict_exc.value.code == 'suggestion_already_confirmed'

    # 2) Author dismisses the second suggestion!
    dismissed = dismiss_project_chat_selection_suggestion(
        lib,
        project['id'],
        pchat['id'],
        ext_sugg['id'],
        reason='Not needed for this section.',
    )
    assert dismissed['ok'] is True
    assert dismissed['status'] == 'dismissed'
    assert dismissed['already_decided'] is False
    assert dismissed['selection'] is None
    assert dismissed['suggestion']['status'] == 'dismissed'
    assert dismissed['suggestion']['dismiss_reason'] == 'Not needed for this section.'
    assert dismissed['suggestion']['work_record_entry_id'] is not None

    # Only ONE selection exists in selections.jsonl (the confirmed one).
    proj_sels = unit_citations.list_project_selections(lib, project['id'])
    assert [s['id'] for s in proj_sels] == [sel_id]

    # Work record recorded selection_suggestion_dismissed cleanly (Actor.user(), record_event).
    all_entries = list(work_record_store(lib).entries(project['id']))
    dis_entries = [e for e in all_entries if e.entry_type == 'selection_suggestion_dismissed']
    assert len(dis_entries) == 1
    de = dis_entries[0]
    assert de.actor.kind == 'user'
    assert de.category == 'record_event'
    assert de.attestation == 'user_attested'
    assert de.details['suggestion_id'] == ext_sugg['id']
    assert de.details['dismissed_reason'] == 'Not needed for this section.'

    # Idempotent re-dismiss + conflict on confirm-after-dismiss.
    redismissed = dismiss_project_chat_selection_suggestion(lib, project['id'], pchat['id'], ext_sugg['id'])
    assert redismissed['already_decided'] is True
    assert len([e for e in work_record_store(lib).entries(project['id']) if e.entry_type == 'selection_suggestion_dismissed']) == 1

    with pytest.raises(PrivateChatConflictError) as conflict_exc2:
        confirm_project_chat_selection_suggestion(lib, project['id'], pchat['id'], ext_sugg['id'])
    assert conflict_exc2.value.code == 'suggestion_already_dismissed'

    # Full work record verification, Markdown/HTML export, and Record packet bundle verification!
    assert verify_project_work_record(lib, project['id'])['valid'] is True
    md = export_project_work_record(lib, project['id'], fmt='markdown')['content']
    html = export_project_work_record(lib, project['id'], fmt='html')['content']
    assert 'suggested by the assistant, accepted by the author' in md
    assert 'Dismissed assistant selection suggestion' in md
    assert 'suggested by the assistant, accepted by the author' in html
    assert 'Dismissed assistant selection suggestion' in html

    bundle_out = export_project_submission_bundle(lib, project['id'])
    bundle_zip = tmp_path / 'record-bundle.zip'
    bundle_zip.write_bytes(build_bundle_zip_bytes(bundle_out['files']))
    bundle_ver = verify_bundle_zip(bundle_zip)
    assert bundle_ver['valid'] is True

    # Reloading chat preserves confirmed and dismissed states cleanly!
    reloaded = get_project_chat(lib, project['id'], pchat['id'])
    reloaded_suggs = {s['id']: s for s in reloaded['turns'][-1]['suggested_selections']}
    assert reloaded_suggs[local_sugg['id']]['status'] == 'confirmed'
    assert reloaded_suggs[ext_sugg['id']]['status'] == 'dismissed'


def test_suggested_selection_in_private_chat_never_touches_work_records(tmp_path: Path) -> None:
    lib, keychain, meta = _setup_research_library(tmp_path)
    project = lib.create_project(title='Separate Project', work_record_enabled=True)
    before_wr = verify_project_work_record(lib, project['id'])
    chat = create_private_chat(lib, title='Private selection chat')

    def step_1(req: CompletionRequest) -> CompletionResponse:
        # Private chat MUST NOT expose project-context tools!
        names = {t.name for t in req.tools}
        assert TOOL_SUGGEST_SELECTION in names
        assert TOOL_DRAFT_CITATION in names
        assert TOOL_LIST_PROJECT_SELECTIONS not in names
        assert TOOL_LIST_PROJECT_WORK_NOTES not in names
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=40, output_tokens=15),
            tool_calls=(
                ToolCall(
                    id='call_p_sugg',
                    name=TOOL_SUGGEST_SELECTION,
                    arguments={'passage_id': meta['ext_passage_id'], 'reason': 'Useful quote.'},
                ),
            ),
        )

    def step_2(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Suggested a selection below.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=60, output_tokens=15),
        )

    provider = _ScriptedToolProvider([step_1, step_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    out = send_private_chat_message(lib, chat['id'], 'Suggest that passage.', keychain=keychain, adapter=provider)
    sugg = out['assistant_turn']['suggested_selections'][0]
    res = confirm_chat_selection_suggestion(lib, chat['id'], sugg['id'])
    assert res['status'] == 'confirmed'
    assert res['selection']['provenance']['label'] == 'suggested by the assistant, accepted by the author'

    # Private chat never writes to any project work record.
    after_wr = verify_project_work_record(lib, project['id'])
    assert after_wr['entry_count'] == before_wr['entry_count']


# ---------------------------------------------------------------------------
# 3. Project context: selections (pointer-only for Local only) & confirmed Work notes
# ---------------------------------------------------------------------------


def test_project_context_selections_pointer_only_isolation_and_policies(tmp_path: Path) -> None:
    """list_project_selections returns pointer-only with zero wording for Local only sources
    (and under require_local_only), bounded text for External AI allowed, enforces cross-project
    isolation, and respects forbid_reading."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    proj_a = lib.create_project(title='Project Alpha', work_record_enabled=True)
    proj_b = lib.create_project(title='Project Beta', work_record_enabled=True)

    # Create one Local only selection and one External AI allowed selection in Project Alpha,
    # and a distinct selection (different passage in Civic Rhetoric) ONLY in Project Beta.
    local_coords = unit_citations.resolve_passage_selection_coordinates(lib, passage_id=meta['local_passage_id'])
    ext_coords = unit_citations.resolve_passage_selection_coordinates(lib, passage_id=meta['ext_passage_id'])
    other_hits = lib.search('communal hope', limit=5)['direct']
    other_passage_id = next(h['id'] for h in other_hits if h['work_id'] == meta['ext_work_id'])
    other_coords = unit_citations.resolve_passage_selection_coordinates(lib, passage_id=other_passage_id)
    sel_local = lib.create_selection(local_coords['unit_id'], local_coords['source_ranges'], project_id=proj_a['id'])
    sel_ext = lib.create_selection(ext_coords['unit_id'], ext_coords['source_ranges'], project_id=proj_a['id'])
    sel_other = lib.create_selection(other_coords['unit_id'], other_coords['source_ranges'], project_id=proj_b['id'])
    assert sel_other['id'] not in {sel_local['id'], sel_ext['id']}

    chat_a = create_project_chat(lib, proj_a['id'], title='Project selections check')
    observed_list: dict[str, Any] = {}
    observed_cross: dict[str, Any] = {}

    def step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=50, output_tokens=20),
            tool_calls=(
                ToolCall(id='cs_1', name=TOOL_LIST_PROJECT_SELECTIONS, arguments={'limit': 10}),
                ToolCall(
                    id='cs_cross',
                    name=TOOL_LIST_PROJECT_SELECTIONS,
                    arguments={'selection_id': sel_other['id']},
                ),
            ),
        )

    def step_2(req: CompletionRequest) -> CompletionResponse:
        tool_msgs = [m for m in req.messages if m.role == 'tool']
        observed_list.update(json.loads(tool_msgs[0].content))
        observed_cross.update(json.loads(tool_msgs[1].content))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Checked your project selections.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=120, output_tokens=20),
        )

    provider = _ScriptedToolProvider([step_1, step_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    out = send_project_chat_message(
        lib, proj_a['id'], chat_a['id'], 'What selections are in this project?', keychain=keychain, adapter=provider
    )
    assert out['status'] == 'completed'
    assert LOCAL_CANARY not in _serialize_requests(provider.received_requests)
    assert LOCAL_FOOTNOTE_CANARY not in _serialize_requests(provider.received_requests)

    # Cross-project selection_id is NOT returned!
    assert observed_cross['selection_count'] == 0
    assert observed_cross['found'] is False

    by_id = {s['id']: s for s in observed_list['selections']}
    assert set(by_id.keys()) == {sel_local['id'], sel_ext['id']}
    assert by_id[sel_local['id']]['pointer_only'] is True
    assert by_id[sel_local['id']]['quotation'] == ''
    assert by_id[sel_ext['id']]['pointer_only'] is False
    assert EXTERNAL_PHRASE in by_id[sel_ext['id']]['quotation']

    # Under require_local_only, even External AI allowed selection becomes strictly pointer-only!
    lib.update_project(proj_a['id'], ai_policy_restrictions={'require_local_only': True})
    observed_rlo: dict[str, Any] = {}

    def rlo_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=50, output_tokens=20),
            tool_calls=(ToolCall(id='cs_rlo', name=TOOL_LIST_PROJECT_SELECTIONS, arguments={}),),
        )

    def rlo_2(req: CompletionRequest) -> CompletionResponse:
        observed_rlo.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Pointer-only selections checked.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=90, output_tokens=15),
        )

    prov_rlo = _ScriptedToolProvider([rlo_1, rlo_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    send_project_chat_message(
        lib, proj_a['id'], chat_a['id'], 'Check selections under local-only policy.', keychain=keychain, adapter=prov_rlo
    )
    assert all(s['pointer_only'] is True and s['quotation'] == '' for s in observed_rlo['selections'])
    assert EXTERNAL_PHRASE not in _serialize_requests(prov_rlo.received_requests)

    # Under forbid_reading, list_project_selections is hard-refused and logged!
    lib.update_project(proj_a['id'], ai_policy_restrictions={'forbid_reading': True})
    observed_refused: dict[str, Any] = {}

    def ref_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=50, output_tokens=20),
            tool_calls=(ToolCall(id='cs_ref', name=TOOL_LIST_PROJECT_SELECTIONS, arguments={}),),
        )

    def ref_2(req: CompletionRequest) -> CompletionResponse:
        observed_refused.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Reading selections is refused under forbid_reading.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=80, output_tokens=15),
        )

    prov_ref = _ScriptedToolProvider([ref_1, ref_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    ref_out = send_project_chat_message(
        lib, proj_a['id'], chat_a['id'], 'Try reading selections.', keychain=keychain, adapter=prov_ref
    )
    assert observed_refused['refused'] is True
    assert observed_refused['rule'] == 'forbid_reading'
    assert ref_out['assistant_turn']['tool_calls'][0]['status'] == 'refused'
    assert any(
        e.entry_type == 'agent_policy_refusal' and e.details.get('rule') == 'forbid_reading'
        for e in work_record_store(lib).entries(proj_a['id'])
    )


def test_project_context_work_notes_confirmed_only_and_outgoing_checked(tmp_path: Path) -> None:
    """list_project_work_notes returns ONLY confirmed Work notes (NEVER pending agent-dictated
    or dismissed notes), runs every note's text AND source through local outgoing_check, and
    withholds matched Local only quotations as placeholders before leaving this computer."""
    lib, keychain, _meta = _setup_research_library(tmp_path)
    project = lib.create_project(title='Work Notes Context Study', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Work notes context')

    pending_canary = 'PENDING_AGENT_DICTATED_SECRET_49102'
    dismissed_canary = 'DISMISSED_AGENT_NOTE_SECRET_88219'

    # 1) Confirmed author work note containing verbatim quotation-length Local only text!
    local_quote = f'Pilots remember the {LOCAL_CANARY} whenever autumn fog settles over the pier.'
    local_fn_quote = f'Archive note: {LOCAL_FOOTNOTE_CANARY}.'
    confirmed_note = add_work_note(
        lib,
        project['id'],
        note_date='2026-12-07',
        note_category='reading',
        text=f'My confirmed note quotes Harbor Ethics: "{local_quote}" and connects it to civic ethics.',
        source=f'Harbor Ethics — {local_fn_quote}',
        actor=Actor.user(),
    )
    # 2) Pending agent-dictated note (NOT confirmed — MUST NEVER be returned!).
    add_work_note(
        lib,
        project['id'],
        note_date='2026-12-07',
        note_category='research',
        text=f'Unconfirmed agent draft: {pending_canary}',
        source='Agent session',
        actor=Actor.agent('External Agent'),
    )
    # 3) Dismissed agent-dictated note (MUST NEVER be returned!).
    to_dismiss = add_work_note(
        lib,
        project['id'],
        note_date='2026-12-07',
        note_category='drafting',
        text=f'Dismissed agent draft: {dismissed_canary}',
        source='Agent session',
        actor=Actor.agent('External Agent'),
    )
    dismiss_work_note(lib, project['id'], to_dismiss['details']['note_id'], reason='Inaccurate')

    observed_notes: dict[str, Any] = {}

    def step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=50, output_tokens=20),
            tool_calls=(ToolCall(id='wn_1', name=TOOL_LIST_PROJECT_WORK_NOTES, arguments={'limit': 20}),),
        )

    def step_2(req: CompletionRequest) -> CompletionResponse:
        observed_notes.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Reviewed your confirmed reading note.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=110, output_tokens=20),
        )

    provider = _ScriptedToolProvider([step_1, step_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    out = send_project_chat_message(
        lib,
        project['id'],
        pchat['id'],
        'Summarize my confirmed work notes for this project.',
        keychain=keychain,
        adapter=provider,
    )
    assert out['status'] == 'completed'

    # ZERO Local only text, ZERO pending note text, ZERO dismissed note text left the computer!
    outbound = _serialize_requests(provider.received_requests)
    assert LOCAL_CANARY not in outbound
    assert LOCAL_FOOTNOTE_CANARY not in outbound
    assert pending_canary not in outbound
    assert dismissed_canary not in outbound

    assert observed_notes['confirmed_only'] is True
    assert observed_notes['excluded_unconfirmed_count'] == 1
    assert observed_notes['withheld_quote_count'] >= 2
    assert len(observed_notes['work_notes']) == 1
    returned = observed_notes['work_notes'][0]
    assert returned['note_id'] == confirmed_note['details']['note_id']
    assert '[Quotation 1, kept on this computer]' in returned['text']
    assert '[Quotation 2, kept on this computer]' in returned['source']

    # Work record logged outgoing-check withholding events + wording-free agent_read!
    entries = list(work_record_store(lib).entries(project['id']))
    assert any(e.entry_type == 'outgoing_text_withheld' for e in entries)
    read_entries = [
        e for e in entries
        if e.entry_type == 'agent_read' and e.details.get('cli_command') == 'project-work-notes'
    ]
    assert len(read_entries) == 1
    assert LOCAL_CANARY not in json.dumps(read_entries[0].details)
    assert verify_project_work_record(lib, project['id'])['valid'] is True


# ---------------------------------------------------------------------------
# 4. Citation drafts: Chicago 18, warnings, zero Bookshare links, forbid_citation_drafting
# ---------------------------------------------------------------------------


def test_draft_citation_chicago18_warnings_no_bookshare_links_and_policy_refusal(
    tmp_path: Path,
) -> None:
    """draft_citation uses the Chicago 18 drafter, carries verification warnings and missing/review
    fields, NEVER includes personal Bookshare links, keeps Local only sources wording-free, and
    hard-enforces forbid_citation_drafting."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    _add_bookshare_source_url(
        lib,
        meta['local_work_id'],
        'https://www.bookshare.org/browse/book/9876543',
    )
    project = lib.create_project(title='Citation Drafts Paper', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Chicago 18 citations')

    observed_cite_payload: dict[str, Any] = {}

    def step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=50, output_tokens=20),
            tool_calls=(
                ToolCall(
                    id='cite_1',
                    name=TOOL_DRAFT_CITATION,
                    arguments={'passage_id': meta['local_passage_id']},
                ),
            ),
        )

    def step_2(req: CompletionRequest) -> CompletionResponse:
        observed_cite_payload.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Here is a Chicago 18 citation draft with verification warnings to double-check.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=140, output_tokens=25),
        )

    provider = _ScriptedToolProvider([step_1, step_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    out = send_project_chat_message(
        lib,
        project['id'],
        pchat['id'],
        'Draft a Chicago 18 citation for the Harbor Ethics passage.',
        keychain=keychain,
        adapter=provider,
    )
    assert out['status'] == 'completed'

    outbound = _serialize_requests(provider.received_requests)
    assert LOCAL_CANARY not in outbound
    assert LOCAL_FOOTNOTE_CANARY not in outbound
    # Personal Bookshare links MUST NEVER appear in citation drafts or outbound citation tool output!
    assert 'bookshare.org' not in json.dumps(observed_cite_payload).lower()

    drafts = out['assistant_turn']['citation_drafts']
    assert len(drafts) == 1
    draft = drafts[0]
    assert draft['style'] == 'chicago-18-notes-bibliography'
    assert 'Harbor Ethics' in draft['full_note']
    assert draft['short_note']
    assert draft['bibliography']
    assert draft['warnings']  # Verification warnings carried!
    assert draft['pointer_only'] is True
    assert 'bookshare.org' not in json.dumps(draft).lower()
    assert draft['local_citation_url'] == f"/cite/{meta['local_passage_id']}"

    # Work record logged agent_citation entry!
    entries = list(work_record_store(lib).entries(project['id']))
    assert any(e.entry_type == 'agent_citation' for e in entries)

    # Hard-enforce forbid_citation_drafting!
    lib.update_project(project['id'], ai_policy_restrictions={'forbid_citation_drafting': True})
    observed_refusal: dict[str, Any] = {}

    def ref_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=50, output_tokens=20),
            tool_calls=(
                ToolCall(
                    id='cite_blocked',
                    name=TOOL_DRAFT_CITATION,
                    arguments={'passage_id': meta['ext_passage_id']},
                ),
            ),
        )

    def ref_2(req: CompletionRequest) -> CompletionResponse:
        observed_refusal.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Citation drafting is disallowed by project policy (forbid_citation_drafting).',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=90, output_tokens=20),
        )

    prov_ref = _ScriptedToolProvider([ref_1, ref_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    ref_out = send_project_chat_message(
        lib,
        project['id'],
        pchat['id'],
        'Draft another citation.',
        keychain=keychain,
        adapter=prov_ref,
    )
    assert observed_refusal['refused'] is True
    assert observed_refusal['rule'] == 'forbid_citation_drafting'
    assert ref_out['assistant_turn']['citation_drafts'] == []
    assert ref_out['assistant_turn']['tool_calls'][0]['status'] == 'refused'
    assert any(
        e.entry_type == 'agent_policy_refusal' and e.details.get('rule') == 'forbid_citation_drafting'
        for e in work_record_store(lib).entries(project['id'])
    )
    assert verify_project_work_record(lib, project['id'])['valid'] is True


# ---------------------------------------------------------------------------
# 5. HTTP/CSRF routes + Zotero loopback send + CSL-JSON export (CI-no-dist safe)
# ---------------------------------------------------------------------------


def test_http_suggestion_routes_csrf_conflicts_and_zotero_send_reuse(tmp_path: Path) -> None:
    """Tests JSON API routes for confirm/dismiss (CSRF, 409 conflicts, archived project) and
    reuses existing /api/zotero/send and /api/zotero/export routes against a loopback stub."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    _add_bookshare_source_url(lib, meta['local_work_id'], 'https://www.bookshare.org/browse/book/9876543')
    project = lib.create_project(title='HTTP API Study', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='HTTP suggestions')

    # Run one scripted turn producing two suggestions + one citation draft.
    def step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=50, output_tokens=20),
            tool_calls=(
                ToolCall(id='h_s1', name=TOOL_SUGGEST_SELECTION, arguments={'passage_id': meta['local_passage_id']}),
                ToolCall(id='h_s2', name=TOOL_SUGGEST_SELECTION, arguments={'passage_id': meta['ext_passage_id']}),
                ToolCall(id='h_c1', name=TOOL_DRAFT_CITATION, arguments={'passage_id': meta['local_passage_id']}),
            ),
        )

    def step_2(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Suggested two passages and drafted a Chicago 18 citation.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=120, output_tokens=20),
        )

    provider = _ScriptedToolProvider([step_1, step_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    out = send_project_chat_message(
        lib, project['id'], pchat['id'], 'Suggest and cite.', keychain=keychain, adapter=provider
    )
    suggs = out['assistant_turn']['suggested_selections']
    s1, s2 = suggs[0], suggs[1]

    # Spin up local loopback Zotero Connector stub (zero external network!).
    received_zotero: list[dict[str, Any]] = []

    class _ZoteroHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path.startswith('/connector/ping'):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'Zotero is running')
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get('Content-Length', '0') or '0')
            body = self.rfile.read(length) if length > 0 else b'{}'
            if self.path.startswith('/connector/saveItems'):
                received_zotero.append(json.loads(body.decode('utf-8')))
                self.send_response(201)
                self.end_headers()
                self.wfile.write(b'{"saved":true}')
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(('127.0.0.1', 0), _ZoteroHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        lib._zotero_url = f'http://127.0.0.1:{srv.server_address[1]}'
        app = create_app(lib)
        with TestClient(app, base_url='http://127.0.0.1:8765') as client:
            # Missing CSRF -> 403.
            no_csrf = client.post(
                f"/api/projects/{project['id']}/chats/{pchat['id']}/suggestions/{s1['id']}/confirm",
                json={},
                headers={'Origin': 'http://127.0.0.1:8765'},
            )
            assert no_csrf.status_code == 403

            headers = _csrf_headers(client)

            # Invalid suggestion ID -> 400.
            bad_id = client.post(
                f"/api/projects/{project['id']}/chats/{pchat['id']}/suggestions/not_valid/confirm",
                json={},
                headers=headers,
            )
            assert bad_id.status_code == 400

            # Confirm s1 -> 200 with provenance.
            c_resp = client.post(
                f"/api/projects/{project['id']}/chats/{pchat['id']}/suggestions/{s1['id']}/confirm",
                json={},
                headers=headers,
            )
            assert c_resp.status_code == 200
            c_data = c_resp.json()
            assert c_data['status'] == 'confirmed'
            assert c_data['suggestion']['provenance'] == SELECTION_SUGGESTED_ACCEPTED_PROVENANCE
            sel_id = c_data['suggestion']['selection_id']
            assert sel_id

            # Dismiss s1 after confirm -> 409.
            d_conflict = client.post(
                f"/api/projects/{project['id']}/chats/{pchat['id']}/suggestions/{s1['id']}/dismiss",
                json={'reason': 'Too late'},
                headers=headers,
            )
            assert d_conflict.status_code == 409

            # Dismiss s2 -> 200.
            d_resp = client.post(
                f"/api/projects/{project['id']}/chats/{pchat['id']}/suggestions/{s2['id']}/dismiss",
                json={'reason': 'Different focus'},
                headers=headers,
            )
            assert d_resp.status_code == 200
            assert d_resp.json()['status'] == 'dismissed'

            # GET JSON chat detail reflects both decisions + citation drafts!
            chat_get = client.get(f"/api/projects/{project['id']}/chats/{pchat['id']}")
            assert chat_get.status_code == 200
            turn_json = chat_get.json()['turns'][-1]
            assert len(turn_json['citation_drafts']) == 1
            assert 'bookshare.org' not in json.dumps(turn_json['citation_drafts']).lower()

            # Reuse existing /api/zotero/send/{target_id} for confirmed selection AND cited passage!
            z_resp = client.post(
                f'/api/zotero/send/{sel_id}',
                json={'fields': {'scope': 'selection'}},
                headers=headers,
            )
            assert z_resp.status_code == 200
            z_data = z_resp.json()
            assert z_data['sent'] is True
            assert len(received_zotero) == 1
            assert 'bookshare.org' not in json.dumps(received_zotero[0]).lower()

            # CSL-JSON export fallback also omits personal Bookshare links!
            csl_resp = client.post(
                f"/api/zotero/export/{meta['local_passage_id']}",
                json={'fields': {'scope': 'passage'}},
                headers=headers,
            )
            assert csl_resp.status_code == 200
            assert 'bookshare.org' not in csl_resp.text.lower()

            # Archived project returns 409 on confirm & dismiss!
            s3_turn = send_project_chat_message(
                lib,
                project['id'],
                pchat['id'],
                'Suggest one more before archiving.',
                keychain=keychain,
                adapter=_ScriptedToolProvider(
                    [
                        lambda req: CompletionResponse(
                            provider='openai',
                            model=req.model,
                            requested_model=req.model,
                            text='',
                            finish_reason='tool_calls',
                            usage=TokenUsage(input_tokens=40, output_tokens=15),
                            tool_calls=(
                                ToolCall(
                                    id='h_s3',
                                    name=TOOL_SUGGEST_SELECTION,
                                    arguments={'passage_id': meta['local_passage_id']},
                                ),
                            ),
                        ),
                        lambda req: CompletionResponse(
                            provider='openai',
                            model=req.model,
                            requested_model=req.model,
                            text='Suggested one more passage.',
                            finish_reason='stop',
                            usage=TokenUsage(input_tokens=80, output_tokens=15),
                        ),
                    ],
                    provider_id='openai',
                    available_models={'gpt-6.2-sol'},
                ),
            )
            s3 = s3_turn['assistant_turn']['suggested_selections'][0]
            lib.archive_project(project['id'])
            arch_confirm = client.post(
                f"/api/projects/{project['id']}/chats/{pchat['id']}/suggestions/{s3['id']}/confirm",
                json={},
                headers=headers,
            )
            assert arch_confirm.status_code == 409
            arch_dismiss = client.post(
                f"/api/projects/{project['id']}/chats/{pchat['id']}/suggestions/{s3['id']}/dismiss",
                json={'reason': 'Archived'},
                headers=headers,
            )
            assert arch_dismiss.status_code == 409

            # Private chat HTTP suggestion confirm & dismiss routes (CSRF + 200 + 409 conflict)!
            priv = create_private_chat(lib, title='Private HTTP Suggestions')
            priv_turn = send_private_chat_message(
                lib,
                priv['id'],
                'Suggest two passages privately.',
                keychain=keychain,
                adapter=_ScriptedToolProvider(
                    [
                        lambda req: CompletionResponse(
                            provider='openai',
                            model=req.model,
                            requested_model=req.model,
                            text='',
                            finish_reason='tool_calls',
                            usage=TokenUsage(input_tokens=40, output_tokens=15),
                            tool_calls=(
                                ToolCall(
                                    id='p_s1',
                                    name=TOOL_SUGGEST_SELECTION,
                                    arguments={'passage_id': meta['local_passage_id']},
                                ),
                                ToolCall(
                                    id='p_s2',
                                    name=TOOL_SUGGEST_SELECTION,
                                    arguments={'passage_id': meta['ext_passage_id']},
                                ),
                            ),
                        ),
                        lambda req: CompletionResponse(
                            provider='openai',
                            model=req.model,
                            requested_model=req.model,
                            text='Here are two private selection suggestions.',
                            finish_reason='stop',
                            usage=TokenUsage(input_tokens=90, output_tokens=15),
                        ),
                    ],
                    provider_id='openai',
                    available_models={'gpt-6.2-sol'},
                ),
            )
            ps1, ps2 = priv_turn['assistant_turn']['suggested_selections']
            priv_headers = _csrf_headers(client)
            priv_confirm = client.post(
                f"/api/chat/{priv['id']}/suggestions/{ps1['id']}/confirm",
                json={},
                headers=priv_headers,
            )
            assert priv_confirm.status_code == 200
            pc_data = priv_confirm.json()
            assert pc_data['status'] == 'confirmed'
            assert pc_data['suggestion']['provenance'] == SELECTION_SUGGESTED_ACCEPTED_PROVENANCE
            assert pc_data['selection']['id'] == pc_data['suggestion']['selection_id']

            priv_conflict = client.post(
                f"/api/chat/{priv['id']}/suggestions/{ps1['id']}/dismiss",
                json={'reason': 'Already confirmed'},
                headers=priv_headers,
            )
            assert priv_conflict.status_code == 409

            priv_dismiss = client.post(
                f"/api/chat/{priv['id']}/suggestions/{ps2['id']}/dismiss",
                json={'reason': 'Skip this one'},
                headers=priv_headers,
            )
            assert priv_dismiss.status_code == 200
            assert priv_dismiss.json()['status'] == 'dismissed'
    finally:
        srv.shutdown()
        srv.server_close()


def test_draft_citation_on_selection_and_unit_plus_work_notes_fail_closed_and_category(
    tmp_path: Path,
) -> None:
    """Covers draft_citation for saved selections and reading units, category filtering on
    list_project_work_notes, and fail-closed behavior on corrupted ai_permissions.json or
    tampered work records."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    project = lib.create_project(title='Selection & Unit Cite Study', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Selection/Unit cites')

    # Create a real selection and add two confirmed notes in different categories.
    coords = unit_citations.resolve_passage_selection_coordinates(lib, passage_id=meta['ext_passage_id'])
    sel = lib.create_selection(
        coords['unit_id'],
        coords['source_ranges'],
        project_id=project['id'],
    )
    add_work_note(
        lib,
        project['id'],
        note_date='2026-12-07',
        note_category='reading',
        text='Reading category note about coastal beacons.',
        source='Harbor journal',
        actor=Actor.user(),
    )
    add_work_note(
        lib,
        project['id'],
        note_date='2026-12-07',
        note_category='drafting',
        text='Drafting category note about essay structure.',
        source='Outline',
        actor=Actor.user(),
    )

    observed_filtered_notes: dict[str, Any] = {}

    def step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=60, output_tokens=20),
            tool_calls=(
                ToolCall(id='su_1', name=TOOL_DRAFT_CITATION, arguments={'selection_id': sel['id']}),
                ToolCall(id='su_2', name=TOOL_DRAFT_CITATION, arguments={'unit_id': coords['unit_id']}),
                ToolCall(
                    id='su_3',
                    name=TOOL_LIST_PROJECT_WORK_NOTES,
                    arguments={'category': 'drafting'},
                ),
            ),
        )

    def step_2(req: CompletionRequest) -> CompletionResponse:
        observed_filtered_notes.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Drafted citations for both the selection and reading unit, and checked drafting notes.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=150, output_tokens=25),
        )

    prov = _ScriptedToolProvider([step_1, step_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    out = send_project_chat_message(
        lib, project['id'], pchat['id'], 'Cite my selection and unit, and read drafting notes.', keychain=keychain, adapter=prov
    )
    assert out['status'] == 'completed'
    drafts = out['assistant_turn']['citation_drafts']
    assert len(drafts) == 2
    by_scope = {d['target_scope']: d for d in drafts}
    assert set(by_scope) == {'selection', 'unit'}
    assert by_scope['selection']['target_id'] == sel['id']
    assert by_scope['selection']['local_citation_url'] == f"/cite/selection/{sel['id']}"
    assert by_scope['unit']['target_id'] == coords['unit_id']
    assert by_scope['unit']['local_citation_url'] == f"/cite/unit/{coords['unit_id']}"
    assert len(observed_filtered_notes['work_notes']) == 1
    assert observed_filtered_notes['work_notes'][0]['note_category'] == 'drafting'

    # Corrupt ai-permissions.json -> BOTH send_project_chat_message AND mid-turn
    # list_project_work_notes fail closed with zero note leakage!
    from book_library.agent_checkpoint import PolicyStateError
    from book_library.outgoing_check import OutgoingCheckPermissionError

    perm_path = lib.state / 'ai-permissions.json'
    orig_perm = perm_path.read_text(encoding='utf-8')
    try:
        # Case A: corrupted before send -> send_project_chat_message fails closed immediately.
        perm_path.write_text('{corrupt-json', encoding='utf-8')
        with pytest.raises(OutgoingCheckPermissionError):
            send_project_chat_message(
                lib,
                project['id'],
                pchat['id'],
                'Read notes while permissions are broken.',
                keychain=keychain,
                adapter=_ScriptedToolProvider([], provider_id='openai', available_models={'gpt-6.2-sol'}),
            )

        # Case B: corrupted mid-turn right before list_project_work_notes runs -> fails closed!
        perm_path.write_text(orig_perm, encoding='utf-8')

        def corrupt_mid_turn(req: CompletionRequest) -> CompletionResponse:
            perm_path.write_text('{corrupt-json', encoding='utf-8')
            return CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=40, output_tokens=15),
                tool_calls=(ToolCall(id='bp_1', name=TOOL_LIST_PROJECT_WORK_NOTES, arguments={}),),
            )

        prov_bad_perm = _ScriptedToolProvider(
            [corrupt_mid_turn],
            provider_id='openai',
            available_models={'gpt-6.2-sol'},
        )
        with pytest.raises(PolicyStateError):
            send_project_chat_message(
                lib,
                project['id'],
                pchat['id'],
                'Read notes when permissions corrupt mid-turn.',
                keychain=keychain,
                adapter=prov_bad_perm,
            )
        assert 'coastal beacons' not in _serialize_requests(prov_bad_perm.received_requests)
        assert 'essay structure' not in _serialize_requests(prov_bad_perm.received_requests)
    finally:
        perm_path.write_text(orig_perm, encoding='utf-8')

    # Tamper the project work record -> send_project_chat_message fails closed on WorkRecordIntegrityError!
    from book_library.work_records import WORK_RECORDS_DIRNAME

    rec_file = lib.state / WORK_RECORDS_DIRNAME / project['id'] / 'entries.jsonl'
    rec_text = rec_file.read_text(encoding='utf-8')
    rec_file.write_text(rec_text.replace('coastal beacons', 'TAMPERED beacons', 1), encoding='utf-8')
    with pytest.raises(WorkRecordIntegrityError):
        send_project_chat_message(
            lib,
            project['id'],
            pchat['id'],
            'Read notes after tampering.',
            keychain=keychain,
            adapter=_ScriptedToolProvider([], provider_id='openai', available_models={'gpt-6.2-sol'}),
        )


def test_step_cap_pause_and_local_only_flip_fails_closed_for_project_selections(
    tmp_path: Path,
) -> None:
    """If list_project_selections returned wording from an External AI allowed selection before a
    step-cap pause and that source later flips to Local only, resuming fails closed."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    configure_tool_step_cap(lib, 1)
    project = lib.create_project(title='Pause Flip Study', work_record_enabled=True)
    ext_coords = unit_citations.resolve_passage_selection_coordinates(lib, passage_id=meta['ext_passage_id'])
    lib.create_selection(ext_coords['unit_id'], ext_coords['source_ranges'], project_id=project['id'])
    pchat = create_project_chat(lib, project['id'], title='Pause flip')

    def step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=50, output_tokens=20),
            tool_calls=(
                ToolCall(id='pf_1', name=TOOL_LIST_PROJECT_SELECTIONS, arguments={}),
                ToolCall(id='pf_2', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),
            ),
        )

    provider = _ScriptedToolProvider([step_1], provider_id='openai', available_models={'gpt-6.2-sol'})
    paused = send_project_chat_message(
        lib, project['id'], pchat['id'], 'Check selections and search.', keychain=keychain, adapter=provider
    )
    assert paused['status'] == 'ask_to_continue'

    # Flip the External AI allowed work to Local only while paused!
    ai_permissions.set_work_permission(
        lib,
        meta['ext_work_id'],
        permission='local_only',
        origin='user_choice',
        reason='Marked Local only mid-pause.',
    )

    with pytest.raises(PrivateChatConflictError) as exc_info:
        continue_project_chat(
            lib,
            project['id'],
            pchat['id'],
            continuation_id=paused['pending_continuation']['id'],
            action='continue',
            keychain=keychain,
            adapter=provider,
        )
    assert exc_info.value.code == 'local_only_changed_during_pause'


# ---------------------------------------------------------------------------
# 6. Targeted security, concurrency, budget, and provenance regression tests
# ---------------------------------------------------------------------------


def test_draft_citation_strips_source_wording_under_forbid_reading(tmp_path: Path) -> None:
    """draft_citation on a saved Selection must strip quotation/excerpt/evidence wording from
    the tool output sent to the provider so forbid_reading cannot be bypassed."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    project = lib.create_project(
        title='No Reading Citation Study',
        work_record_enabled=True,
        ai_policy_restrictions={'forbid_reading': True},
    )
    ext_coords = unit_citations.resolve_passage_selection_coordinates(
        lib, passage_id=meta['ext_passage_id']
    )
    sel = lib.create_selection(
        ext_coords['unit_id'], ext_coords['source_ranges'], project_id=project['id']
    )
    pchat = create_project_chat(lib, project['id'], title='No reading cite')
    observed_payload: dict[str, Any] = {}

    def step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=50, output_tokens=20),
            tool_calls=(
                ToolCall(
                    id='cite_sel_no_read',
                    name=TOOL_DRAFT_CITATION,
                    arguments={'selection_id': sel['id'], 'locator': 'chap. 2, sec. 4'},
                ),
            ),
        )

    def step_2(req: CompletionRequest) -> CompletionResponse:
        observed_payload.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Drafted a wording-free Chicago 18 citation for your selection.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=100, output_tokens=20),
        )

    provider = _ScriptedToolProvider([step_1, step_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    out = send_project_chat_message(
        lib, project['id'], pchat['id'], 'Cite my saved selection.', keychain=keychain, adapter=provider
    )
    assert out['assistant_turn']['tool_calls'][0]['status'] == 'completed'
    assert len(out['assistant_turn']['citation_drafts']) == 1
    draft = out['assistant_turn']['citation_drafts'][0]
    assert draft['supplied_locator'] == 'chap. 2, sec. 4'

    # Provider payload must contain zero source wording or quotation/evidence fields.
    serialized = _serialize_requests(provider.received_requests)
    assert EXTERNAL_PHRASE not in serialized
    for forbidden_key in ('quotation', 'excerpt', 'segment_notes', 'text', 'content', 'snippet', 'blocks'):
        assert forbidden_key not in observed_payload
    receipt = observed_payload.get('quotation_receipt')
    if isinstance(receipt, dict):
        for forbidden_key in ('quotation', 'excerpt', 'text', 'snippet'):
            assert forbidden_key not in receipt
    loc = observed_payload.get('locator')
    if isinstance(loc, dict):
        assert 'evidence' not in loc
    for prov_val in (observed_payload.get('provenance') or {}).values():
        if isinstance(prov_val, dict):
            assert 'evidence' not in prov_val


def test_work_notes_respect_require_local_only_and_recheck_mid_pause(tmp_path: Path) -> None:
    """Confirmed Work notes quoting External AI allowed books are withheld under project
    require_local_only=True, and cached work-note tool outputs fail closed if a quoted book
    flips to Local only or project require_local_only activates during a pause."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    ext_passage = lib.read(meta['ext_passage_id'])['passage']
    ext_excerpt = ' '.join(ext_passage['text'].split()[:9])
    assert len(ext_excerpt.split()) >= 6

    # 1. Under project require_local_only=True, list_project_work_notes withholds external-allowed quotes
    #    in both note text and note source.
    proj_local = lib.create_project(
        title='Require Local Only Work Notes',
        work_record_enabled=True,
        ai_policy_restrictions={'require_local_only': True},
    )
    add_work_note(
        lib,
        proj_local['id'],
        note_date='2026-12-07',
        note_category='drafting',
        actor=Actor.user(),
        text=f'Remember this exact phrasing: {ext_excerpt}.',
        source=f'Quoted from {ext_excerpt}',
    )
    pchat_local = create_project_chat(lib, proj_local['id'], title='Local-only notes')
    observed_notes: dict[str, Any] = {}

    def ln_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=40, output_tokens=15),
            tool_calls=(ToolCall(id='wn_loc_1', name=TOOL_LIST_PROJECT_WORK_NOTES, arguments={}),),
        )

    def ln_2(req: CompletionRequest) -> CompletionResponse:
        observed_notes.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Reviewed your work notes.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=80, output_tokens=15),
        )

    prov_local = _ScriptedToolProvider([ln_1, ln_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    send_project_chat_message(
        lib, proj_local['id'], pchat_local['id'], 'Check work notes.', keychain=keychain, adapter=prov_local
    )
    serialized_local = _serialize_requests(prov_local.received_requests)
    assert ext_excerpt not in serialized_local
    assert observed_notes['work_notes'][0]['withheld_quote_count'] >= 2
    assert 'kept on this computer' in observed_notes['work_notes'][0]['text']
    assert 'kept on this computer' in observed_notes['work_notes'][0]['source']

    # 2. Mid-pause recheck when project flips to require_local_only=True.
    configure_tool_step_cap(lib, 1)
    proj_pause_policy = lib.create_project(title='Work Note Pause Policy', work_record_enabled=True)
    add_work_note(
        lib,
        proj_pause_policy['id'],
        note_date='2026-12-07',
        note_category='drafting',
        actor=Actor.user(),
        text=f'Working paragraph quote: {ext_excerpt}.',
        source='Civic Rhetoric',
    )
    pchat_pp = create_project_chat(lib, proj_pause_policy['id'], title='Pause policy flip')

    def pause_step(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=40, output_tokens=15),
            tool_calls=(
                ToolCall(id='wn_pp_1', name=TOOL_LIST_PROJECT_WORK_NOTES, arguments={}),
                ToolCall(id='wn_pp_2', name=TOOL_SEARCH_LIBRARY, arguments={'query': 'watchkeeping'}),
            ),
        )

    prov_pp = _ScriptedToolProvider([pause_step], provider_id='openai', available_models={'gpt-6.2-sol'})
    paused_pp = send_project_chat_message(
        lib, proj_pause_policy['id'], pchat_pp['id'], 'Check notes and search.', keychain=keychain, adapter=prov_pp
    )
    assert paused_pp['status'] == 'ask_to_continue'
    lib.update_project(proj_pause_policy['id'], ai_policy_restrictions={'require_local_only': True})
    with pytest.raises(PrivateChatConflictError) as exc_pp:
        continue_project_chat(
            lib,
            proj_pause_policy['id'],
            pchat_pp['id'],
            continuation_id=paused_pp['pending_continuation']['id'],
            action='continue',
            keychain=keychain,
            adapter=prov_pp,
        )
    assert exc_pp.value.code == 'local_only_changed_during_pause'

    # 3. Mid-pause recheck when quoted External AI allowed book flips to Local only.
    proj_pause_book = lib.create_project(title='Work Note Pause Book Flip', work_record_enabled=True)
    add_work_note(
        lib,
        proj_pause_book['id'],
        note_date='2026-12-07',
        note_category='drafting',
        actor=Actor.user(),
        text=f'Book quote in note: {ext_excerpt}.',
        source='Civic Rhetoric',
    )
    pchat_pb = create_project_chat(lib, proj_pause_book['id'], title='Pause book flip')
    prov_pb = _ScriptedToolProvider([pause_step], provider_id='openai', available_models={'gpt-6.2-sol'})
    paused_pb = send_project_chat_message(
        lib, proj_pause_book['id'], pchat_pb['id'], 'Check notes and search.', keychain=keychain, adapter=prov_pb
    )
    assert paused_pb['status'] == 'ask_to_continue'
    ai_permissions.set_work_permission(
        lib,
        meta['ext_work_id'],
        permission='local_only',
        origin='user_choice',
        reason='Marked Local only while paused.',
    )
    with pytest.raises(PrivateChatConflictError) as exc_pb:
        continue_project_chat(
            lib,
            proj_pause_book['id'],
            pchat_pb['id'],
            continuation_id=paused_pb['pending_continuation']['id'],
            action='continue',
            keychain=keychain,
            adapter=prov_pb,
        )
    assert exc_pb.value.code == 'local_only_changed_during_pause'


def test_list_project_selections_enforces_cumulative_char_and_block_budgets(tmp_path: Path) -> None:
    """list_project_selections shares max_excerpt_chars and max_excerpt_blocks cumulatively
    across all returned selections and strips wording from receipt/locator evidence."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    ext_passage_2_id = lib.search('endurance', engine='exact')['direct'][0]['id']
    ext_coords_1 = unit_citations.resolve_passage_selection_coordinates(
        lib, passage_id=meta['ext_passage_id']
    )
    ext_coords_2 = unit_citations.resolve_passage_selection_coordinates(
        lib, passage_id=ext_passage_2_id
    )

    # 1. Cumulative max_excerpt_chars across two selections on the External AI allowed work.
    proj_chars = lib.create_project(
        title='Cumulative Char Budget Study',
        work_record_enabled=True,
        ai_policy_restrictions={'max_excerpt_chars': 100},
    )
    # Create the shorter selection first and the >100-char selection second so newest-first
    # listing exhausts the entire 100-char cumulative budget on the first returned item, forcing
    # the second item to pointer-only.
    lib.create_selection(ext_coords_2['unit_id'], ext_coords_2['source_ranges'], project_id=proj_chars['id'])
    lib.create_selection(ext_coords_1['unit_id'], ext_coords_1['source_ranges'], project_id=proj_chars['id'])
    pchat_chars = create_project_chat(lib, proj_chars['id'], title='Char budget')
    observed_chars: dict[str, Any] = {}

    def cs_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=40, output_tokens=15),
            tool_calls=(ToolCall(id='sel_char_1', name=TOOL_LIST_PROJECT_SELECTIONS, arguments={}),),
        )

    def cs_2(req: CompletionRequest) -> CompletionResponse:
        observed_chars.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Checked selections within char budget.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=80, output_tokens=15),
        )

    prov_chars = _ScriptedToolProvider([cs_1, cs_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    send_project_chat_message(
        lib, proj_chars['id'], pchat_chars['id'], 'List selections.', keychain=keychain, adapter=prov_chars
    )
    sels_chars = observed_chars['selections']
    assert len(sels_chars) == 2
    total_chars = sum(len(item.get('quotation') or '') for item in sels_chars)
    assert total_chars <= 100
    assert sels_chars[1]['pointer_only'] is True
    assert sels_chars[1]['quotation'] == ''
    for item in sels_chars:
        if isinstance(item.get('quotation_receipt'), dict):
            assert 'quotation' not in item['quotation_receipt']
            assert 'text' not in item['quotation_receipt']
        if isinstance(item.get('locator'), dict):
            assert 'evidence' not in item['locator']

    # 2. Cumulative max_excerpt_blocks=1 across two selections.
    proj_blocks = lib.create_project(
        title='Cumulative Block Budget Study',
        work_record_enabled=True,
        ai_policy_restrictions={'max_excerpt_blocks': 1},
    )
    lib.create_selection(ext_coords_1['unit_id'], ext_coords_1['source_ranges'], project_id=proj_blocks['id'])
    lib.create_selection(ext_coords_2['unit_id'], ext_coords_2['source_ranges'], project_id=proj_blocks['id'])
    pchat_blocks = create_project_chat(lib, proj_blocks['id'], title='Block budget')
    observed_blocks: dict[str, Any] = {}

    def bs_2(req: CompletionRequest) -> CompletionResponse:
        observed_blocks.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Checked selections within block budget.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=80, output_tokens=15),
        )

    prov_blocks = _ScriptedToolProvider([cs_1, bs_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    send_project_chat_message(
        lib, proj_blocks['id'], pchat_blocks['id'], 'List selections.', keychain=keychain, adapter=prov_blocks
    )
    sels_blocks = observed_blocks['selections']
    assert len(sels_blocks) == 2
    assert sels_blocks[0]['pointer_only'] is False
    assert sels_blocks[1]['pointer_only'] is True
    assert sels_blocks[1]['quotation'] == ''


def test_suggestion_confirm_and_dismiss_flush_pending_delete_without_deadlock(tmp_path: Path) -> None:
    """Confirming or dismissing a suggestion when work_record_pending_delete is staged must flush
    the pending delete before acquiring the chat store lock (no lock-order self-deadlock)."""
    from book_library.assistant import PrivateChatNotFoundError

    lib, keychain, meta = _setup_research_library(tmp_path)

    def _make_pending_suggestion(title: str) -> tuple[str, str, str]:
        project = lib.create_project(title=title, work_record_enabled=True)
        pchat = create_project_chat(lib, project['id'], title=f'{title} chat')
        provider = _ScriptedToolProvider(
            [
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='',
                    finish_reason='tool_calls',
                    usage=TokenUsage(input_tokens=40, output_tokens=15),
                    tool_calls=(
                        ToolCall(
                            id='pd_s1',
                            name=TOOL_SUGGEST_SELECTION,
                            arguments={'passage_id': meta['local_passage_id']},
                        ),
                    ),
                ),
                lambda req: CompletionResponse(
                    provider='openai',
                    model=req.model,
                    requested_model=req.model,
                    text='Suggested a passage.',
                    finish_reason='stop',
                    usage=TokenUsage(input_tokens=70, output_tokens=15),
                ),
            ],
            provider_id='openai',
            available_models={'gpt-6.2-sol'},
        )
        out = send_project_chat_message(
            lib, project['id'], pchat['id'], 'Suggest.', keychain=keychain, adapter=provider
        )
        return project['id'], pchat['id'], out['assistant_turn']['suggested_selections'][0]['id']

    projects_path = lib.state / 'projects.json'

    pid_c, cid_c, sid_c = _make_pending_suggestion('Pending Delete Confirm')
    raw = json.loads(projects_path.read_text(encoding='utf-8'))
    raw['projects'][pid_c]['work_record_pending_delete'] = {'target_generation': 1}
    projects_path.write_text(json.dumps(raw, indent=2), encoding='utf-8')
    with pytest.raises(PrivateChatNotFoundError):
        confirm_project_chat_selection_suggestion(lib, pid_c, cid_c, sid_c)
    raw_after_c = json.loads(projects_path.read_text(encoding='utf-8'))
    assert raw_after_c['projects'][pid_c]['work_record_pending_delete'] is None

    pid_d, cid_d, sid_d = _make_pending_suggestion('Pending Delete Dismiss')
    raw2 = json.loads(projects_path.read_text(encoding='utf-8'))
    raw2['projects'][pid_d]['work_record_pending_delete'] = {'target_generation': 1}
    projects_path.write_text(json.dumps(raw2, indent=2), encoding='utf-8')
    with pytest.raises(PrivateChatNotFoundError):
        dismiss_project_chat_selection_suggestion(lib, pid_d, cid_d, sid_d)
    raw_after_d = json.loads(projects_path.read_text(encoding='utf-8'))
    assert raw_after_d['projects'][pid_d]['work_record_pending_delete'] is None


def test_suggestion_decision_work_record_metadata_when_work_record_disabled(tmp_path: Path) -> None:
    """Confirming or dismissing a previously recorded suggestion after disabling the project work
    record must not misreport the earlier suggestion entry as a recorded decision."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    project = lib.create_project(title='Paused WR Suggestion Study', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Paused WR decisions')
    provider = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=40, output_tokens=15),
                tool_calls=(
                    ToolCall(id='pwr_1', name=TOOL_SUGGEST_SELECTION, arguments={'passage_id': meta['local_passage_id']}),
                    ToolCall(id='pwr_2', name=TOOL_SUGGEST_SELECTION, arguments={'passage_id': meta['ext_passage_id']}),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Two suggestions ready.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=80, output_tokens=15),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    out = send_project_chat_message(
        lib, project['id'], pchat['id'], 'Suggest two passages.', keychain=keychain, adapter=provider
    )
    s1, s2 = out['assistant_turn']['suggested_selections']
    assert s1['suggestion_work_record_seq'] is not None
    assert s1['decision_work_record_seq'] is None
    assert s1['work_record_seq'] == s1['suggestion_work_record_seq']

    # Disable project work record BEFORE deciding s1 & s2!
    lib.update_project(project['id'], work_record_enabled=False)
    entries_before = len(list(work_record_store(lib).entries(project['id'])))

    dis = dismiss_project_chat_selection_suggestion(lib, project['id'], pchat['id'], s1['id'])
    assert dis['status'] == 'dismissed'
    assert dis['message'] == 'Dismissed suggested selection without creating a Selection.'
    assert dis['suggestion']['suggestion_work_record_seq'] == s1['suggestion_work_record_seq']
    assert dis['suggestion']['decision_work_record_entry_id'] is None
    assert dis['suggestion']['decision_work_record_seq'] is None
    assert dis['suggestion']['work_record_entry_id'] is None
    assert dis['suggestion']['work_record_seq'] is None

    conf = confirm_project_chat_selection_suggestion(lib, project['id'], pchat['id'], s2['id'])
    assert conf['status'] == 'confirmed'
    assert conf['suggestion']['suggestion_work_record_seq'] == s2['suggestion_work_record_seq']
    assert conf['suggestion']['decision_work_record_entry_id'] is None
    assert conf['suggestion']['decision_work_record_seq'] is None
    assert conf['suggestion']['work_record_entry_id'] is None
    assert conf['suggestion']['work_record_seq'] is None
    assert len(list(work_record_store(lib).entries(project['id']))) == entries_before


def test_resolve_passage_selection_coordinates_rejects_foreign_block_ids(tmp_path: Path) -> None:
    """Supplying a block_id from another passage in the same reading unit must raise ValueError."""
    from test_chat_research_tools import _make_rich_epub

    root = tmp_path / 'multi_passage_lib'
    root.mkdir()
    epub = root / 'TwoPassages.epub'
    long_p1 = ' '.join([f'alpha{i}' for i in range(420)])
    long_p2 = ' '.join([f'beta{i}' for i in range(420)])
    _make_rich_epub(
        epub,
        title='Two Passages in One Chapter',
        author='A. Tester',
        chapters=[
            {
                'heading': 'Chapter 1: Long Section',
                'page': '1',
                'paragraphs': [long_p1, long_p2],
            }
        ],
    )
    lib = Library(root)
    lib.sync(semantic=False)
    p1_hits = lib.search('alpha0', engine='exact')['direct']
    p2_hits = lib.search('beta0', engine='exact')['direct']
    p1_id = p1_hits[0]['id']
    p2_id = p2_hits[0]['id']
    assert p1_id != p2_id
    c1 = unit_citations.resolve_passage_selection_coordinates(lib, passage_id=p1_id)
    c2 = unit_citations.resolve_passage_selection_coordinates(lib, passage_id=p2_id)
    assert c1['unit_id'] == c2['unit_id']
    c1_block_ids = {r['block_id'] for r in c1['source_ranges']}
    foreign_block_id = c2['source_ranges'][0]['block_id']
    assert foreign_block_id not in c1_block_ids

    with pytest.raises(ValueError, match='does not belong to passage'):
        unit_citations.resolve_passage_selection_coordinates(
            lib,
            passage_id=p1_id,
            block_ids=[foreign_block_id],
        )


def test_list_project_selections_direct_selection_id_lookup_avoids_cap_and_n_plus_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Filtering list_project_selections by selection_id locates selections beyond the 100-item
    cap and loads only that single selection instead of scanning all project selections."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    project = lib.create_project(title='Direct Selection Lookup Study', work_record_enabled=True)
    ext_passage_2_id = lib.search('endurance', engine='exact')['direct'][0]['id']
    ext_coords_1 = unit_citations.resolve_passage_selection_coordinates(
        lib, passage_id=meta['ext_passage_id']
    )
    ext_coords_2 = unit_citations.resolve_passage_selection_coordinates(
        lib, passage_id=ext_passage_2_id
    )
    s_first = lib.create_selection(
        ext_coords_1['unit_id'], ext_coords_1['source_ranges'], project_id=project['id']
    )
    s_target = lib.create_selection(
        ext_coords_2['unit_id'], ext_coords_2['source_ranges'], project_id=project['id']
    )
    assert s_first['id'] != s_target['id']

    # Simulate >100 selection IDs in project metadata placing s_target past position 100.
    projects_path = lib.state / 'projects.json'
    raw = json.loads(projects_path.read_text(encoding='utf-8'))
    padded_ids = [s_first['id']] + [f'sel_placeholder_{i:03d}' for i in range(110)] + [s_target['id']]
    raw['projects'][project['id']]['selection_ids'] = padded_ids
    projects_path.write_text(json.dumps(raw, indent=2), encoding='utf-8')

    loaded_ids: list[str] = []
    orig_selection = unit_citations.selection

    def _spy_selection(library_arg, sid: str):
        loaded_ids.append(sid)
        return orig_selection(library_arg, sid)

    monkeypatch.setattr(unit_citations, 'selection', _spy_selection)

    pchat = create_project_chat(lib, project['id'], title='Direct lookup')
    observed: dict[str, Any] = {}

    def step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=40, output_tokens=15),
            tool_calls=(
                ToolCall(
                    id='sel_direct_1',
                    name=TOOL_LIST_PROJECT_SELECTIONS,
                    arguments={'selection_id': s_target['id']},
                ),
            ),
        )

    def step_2(req: CompletionRequest) -> CompletionResponse:
        observed.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Located the requested selection.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=80, output_tokens=15),
        )

    provider = _ScriptedToolProvider([step_1, step_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    send_project_chat_message(
        lib, project['id'], pchat['id'], 'Check my specific selection.', keychain=keychain, adapter=provider
    )
    assert len(observed['selections']) == 1
    assert observed['selections'][0]['id'] == s_target['id']
    assert s_first['id'] not in loaded_ids
    assert set(loaded_ids) == {s_target['id']}


def test_per_turn_caps_enforced_before_work_record_logging_and_component_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exceeding per-turn suggestion or citation-draft caps returns a clean cap_reached error
    without logging extra work-record entries; mixed citations expose truncation metadata."""
    from book_library.assistant import research_tools

    monkeypatch.setattr(research_tools, 'MAX_SUGGESTED_SELECTIONS_PER_TURN', 2)
    monkeypatch.setattr(research_tools, 'MAX_CITATION_DRAFTS_PER_TURN', 2)

    lib, keychain, meta = _setup_research_library(tmp_path)
    project = lib.create_project(title='Cap Enforcement Study', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Cap enforcement')
    observed_tool_results: list[dict[str, Any]] = []

    def step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=60, output_tokens=30),
            tool_calls=(
                ToolCall(id='cap_s1', name=TOOL_SUGGEST_SELECTION, arguments={'passage_id': meta['local_passage_id']}),
                ToolCall(id='cap_s2', name=TOOL_SUGGEST_SELECTION, arguments={'passage_id': meta['ext_passage_id']}),
                ToolCall(id='cap_s3', name=TOOL_SUGGEST_SELECTION, arguments={'passage_id': meta['local_passage_id']}),
                ToolCall(id='cap_c1', name=TOOL_DRAFT_CITATION, arguments={'passage_id': meta['local_passage_id']}),
                ToolCall(id='cap_c2', name=TOOL_DRAFT_CITATION, arguments={'passage_id': meta['ext_passage_id']}),
                ToolCall(id='cap_c3', name=TOOL_DRAFT_CITATION, arguments={'passage_id': meta['local_passage_id']}),
            ),
        )

    def step_2(req: CompletionRequest) -> CompletionResponse:
        for msg in req.messages:
            if msg.role == 'tool' and msg.content:
                observed_tool_results.append(json.loads(msg.content))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Reached per-turn limits cleanly.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=120, output_tokens=20),
        )

    provider = _ScriptedToolProvider([step_1, step_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    out = send_project_chat_message(
        lib, project['id'], pchat['id'], 'Suggest and cite three each.', keychain=keychain, adapter=provider
    )
    assert len(out['assistant_turn']['suggested_selections']) == 2
    assert len(out['assistant_turn']['citation_drafts']) == 2
    cap_errors = [r for r in observed_tool_results if r.get('cap_reached') is True]
    assert len(cap_errors) == 2

    entries = list(work_record_store(lib).entries(project['id']))
    assert sum(1 for e in entries if e.entry_type == 'selection_suggested') == 2
    assert sum(1 for e in entries if e.entry_type == 'agent_citation') == 2

    # Mixed citation component truncation metadata.
    many_components = [
        {
            'citation_id': f'comp_{i}',
            'segment_id': f'seg_{i}',
            'full_note': f'Author {i}, Source {i}, p. {i}.',
            'short_note': f'Author {i}, {i}.',
            'bibliography': f'Author {i}. Source {i}.',
            'ready': False,
            'needs_review': True,
            'missing_fields': ['publisher'],
            'review_fields': ['year'],
            'warnings': [f'Check component {i}.'],
        }
        for i in range(15)
    ]
    extracted = research_tools._extract_citation_draft_record(
        {
            'citation_id': 'cit_mixed',
            'work_id': meta['local_work_id'],
            'work_title': 'Harbor Ethics',
            'full_note': 'Combined note.',
            'short_note': 'Combined short.',
            'bibliography': 'Combined bib.',
            'component_citations': many_components,
        },
        target_scope='passage',
        target_id=meta['local_passage_id'],
    )
    assert extracted['total_component_count'] == 15
    assert extracted['components_truncated'] is True
    assert len(extracted['components']) == 12
    assert extracted['supplied_locator'] is None


def test_chat_load_reuses_source_file_verification_cache_while_confirm_hashes_freshly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loading a chat with multiple suggestions in the same file verifies that source file
    at most once per chat load, while confirming a suggestion still verifies freshly."""
    lib, keychain, meta = _setup_research_library(tmp_path)
    project = lib.create_project(title='Preview Cache Study', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Preview cache')

    provider = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=50, output_tokens=20),
                tool_calls=(
                    ToolCall(id='pc_1', name=TOOL_SUGGEST_SELECTION, arguments={'passage_id': meta['local_passage_id']}),
                    ToolCall(id='pc_2', name=TOOL_SUGGEST_SELECTION, arguments={'passage_id': meta['local_passage_id']}),
                    ToolCall(id='pc_3', name=TOOL_SUGGEST_SELECTION, arguments={'passage_id': meta['local_passage_id']}),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Three suggestions in one source.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=90, output_tokens=20),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    out = send_project_chat_message(
        lib, project['id'], pchat['id'], 'Suggest three.', keychain=keychain, adapter=provider
    )
    s1 = out['assistant_turn']['suggested_selections'][0]

    digest_calls: list[Path] = []
    orig_digest = unit_citations.digest

    def _counting_digest(path: Path) -> str:
        digest_calls.append(Path(path))
        return orig_digest(path)

    monkeypatch.setattr(unit_citations, 'digest', _counting_digest)

    loaded = get_project_chat(lib, project['id'], pchat['id'])
    assert len(loaded['turns'][-1]['suggested_selections']) == 3
    assert all(s['available_locally'] and s['preview_text'] for s in loaded['turns'][-1]['suggested_selections'])
    assert len(digest_calls) == 1

    # Confirming still hashes the source file freshly (never trusting a stale read cache).
    digest_calls.clear()
    confirmed = confirm_project_chat_selection_suggestion(lib, project['id'], pchat['id'], s1['id'])
    assert confirmed['status'] == 'confirmed'
    assert len(digest_calls) >= 1


def test_confirming_suggestion_reusing_existing_selection_persists_provenance_on_reload(
    tmp_path: Path,
) -> None:
    """When an identical Selection already exists without provenance, accepting a chat
    suggestion must persist the accepted provenance into selections.jsonl without duplicating
    rows or corrupting existing fields, so reload and receipt verification retain it."""
    from book_library.storage import jsonl

    lib, keychain, meta = _setup_research_library(tmp_path)
    project = lib.create_project(title='Reuse Selection Provenance Study', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Reuse provenance')

    # Pre-create an unrelated selection AND an identical selection (with no suggestion provenance).
    ext_coords = unit_citations.resolve_passage_selection_coordinates(
        lib, passage_id=meta['ext_passage_id']
    )
    local_coords = unit_citations.resolve_passage_selection_coordinates(
        lib, passage_id=meta['local_passage_id']
    )
    unrelated_sel = lib.create_selection(
        ext_coords['unit_id'], ext_coords['source_ranges'], project_id=project['id']
    )
    existing_sel = lib.create_selection(
        local_coords['unit_id'], local_coords['source_ranges'], project_id=project['id']
    )
    assert existing_sel.get('provenance') is None
    raw_before = list(jsonl(lib.state / 'selections.jsonl'))
    assert len(raw_before) == 2
    orig_existing_row = next(r for r in raw_before if r['id'] == existing_sel['id'])
    orig_unrelated_row = next(r for r in raw_before if r['id'] == unrelated_sel['id'])

    # Suggest the exact same passage twice in chat.
    provider = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=50, output_tokens=20),
                tool_calls=(
                    ToolCall(id='rp_1', name=TOOL_SUGGEST_SELECTION, arguments={'passage_id': meta['local_passage_id']}),
                    ToolCall(id='rp_2', name=TOOL_SUGGEST_SELECTION, arguments={'passage_id': meta['local_passage_id']}),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Two suggestions for the passage.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=80, output_tokens=20),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    out = send_project_chat_message(
        lib, project['id'], pchat['id'], 'Suggest the local passage.', keychain=keychain, adapter=provider
    )
    s1, s2 = out['assistant_turn']['suggested_selections']

    confirmed_1 = confirm_project_chat_selection_suggestion(lib, project['id'], pchat['id'], s1['id'])
    assert confirmed_1['status'] == 'confirmed'
    assert confirmed_1['suggestion']['selection_id'] == existing_sel['id']

    # selections.jsonl must still have exactly 2 rows (no duplicates) with untouched sibling row
    # and preserved original fields plus persisted provenance on the reused selection.
    raw_after_1 = list(jsonl(lib.state / 'selections.jsonl'))
    assert len(raw_after_1) == 2
    reloaded_unrelated_row = next(r for r in raw_after_1 if r['id'] == unrelated_sel['id'])
    assert reloaded_unrelated_row == orig_unrelated_row
    reloaded_existing_row = next(r for r in raw_after_1 if r['id'] == existing_sel['id'])
    for preserved_key in ('id', 'receipt_id', 'created_at', 'source_ranges', 'quotation_sha256'):
        assert reloaded_existing_row[preserved_key] == orig_existing_row[preserved_key]
    if 'selection_operation_id' in orig_existing_row:
        assert reloaded_existing_row.get('selection_operation_id') == orig_existing_row['selection_operation_id']
    assert reloaded_existing_row['provenance']['label'] == SELECTION_SUGGESTED_ACCEPTED_PROVENANCE
    assert reloaded_existing_row['provenance']['suggestion_id'] == s1['id']

    # Fresh reload from disk and receipt resolution must retain the accepted provenance!
    reloaded_sel = unit_citations.selection(lib, existing_sel['id'])
    assert reloaded_sel['provenance']['label'] == SELECTION_SUGGESTED_ACCEPTED_PROVENANCE
    assert reloaded_sel['provenance']['suggestion_id'] == s1['id']
    assert reloaded_sel['quotation_receipt']['provenance']['label'] == SELECTION_SUGGESTED_ACCEPTED_PROVENANCE
    resolved_rcpt = unit_citations.resolve_selection_receipt(lib, reloaded_sel['quotation_receipt'])
    assert resolved_rcpt['resolved'] is True
    assert resolved_rcpt['quotation_receipt']['provenance']['label'] == SELECTION_SUGGESTED_ACCEPTED_PROVENANCE

    # Confirming a second suggestion for the same selection must NOT overwrite or duplicate
    # the already-persisted provenance row.
    confirmed_2 = confirm_project_chat_selection_suggestion(lib, project['id'], pchat['id'], s2['id'])
    assert confirmed_2['status'] == 'confirmed'
    assert confirmed_2['suggestion']['selection_id'] == existing_sel['id']
    raw_after_2 = list(jsonl(lib.state / 'selections.jsonl'))
    assert len(raw_after_2) == 2
    reloaded_after_2 = unit_citations.selection(lib, existing_sel['id'])
    assert reloaded_after_2['provenance']['suggestion_id'] == s1['id']


def test_persist_selection_provenance_preserves_unicode_line_separators_in_selections_jsonl(
    tmp_path: Path,
) -> None:
    """Rewriting selections.jsonl when persisting accepted provenance must split strictly on
    physical LF bytes so sibling rows containing literal U+2028, U+2029, or U+0085 stay valid
    single JSONL lines and remain readable by strict JSONL loaders."""
    from book_library.agent_checkpoint import _load_selection_records_map
    from book_library.storage import append_jsonl, jsonl

    lib, keychain, meta = _setup_research_library(tmp_path)
    project = lib.create_project(title='Unicode Separator JSONL Study', work_record_enabled=True)
    pchat = create_project_chat(lib, project['id'], title='Unicode JSONL')

    local_coords = unit_citations.resolve_passage_selection_coordinates(
        lib, passage_id=meta['local_passage_id']
    )
    existing_sel = lib.create_selection(
        local_coords['unit_id'], local_coords['source_ranges'], project_id=project['id']
    )

    # Append a sibling selection row whose JSON text contains literal U+2028, U+2029, and U+0085.
    unicode_sibling = {
        'id': 'selection_unicode_sibling_01',
        'receipt_id': 'receipt_unicode_sibling_01',
        'target_scope': 'selection',
        'work_id': meta['ext_work_id'],
        'unit_id': 'unit_unicode_sibling_01',
        'title': 'Line\u2028Break\u2029And\u0085Nel',
        'work_title': 'Civic Rhetoric',
        'quotation': 'First\u2028Second\u2029Third\u0085Fourth',
        'quotation_sha256': '0' * 64,
        'source_ranges': [],
        'source_files': [],
        'source_identity': {},
        'source_anchors': [],
        'created_at': '2026-12-07T12:00:00+00:00',
    }
    append_jsonl(lib.state / 'selections.jsonl', unicode_sibling)

    provider = _ScriptedToolProvider(
        [
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='',
                finish_reason='tool_calls',
                usage=TokenUsage(input_tokens=40, output_tokens=15),
                tool_calls=(
                    ToolCall(
                        id='uni_s1',
                        name=TOOL_SUGGEST_SELECTION,
                        arguments={'passage_id': meta['local_passage_id']},
                    ),
                ),
            ),
            lambda req: CompletionResponse(
                provider='openai',
                model=req.model,
                requested_model=req.model,
                text='Suggested passage.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=70, output_tokens=15),
            ),
        ],
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
    )
    out = send_project_chat_message(
        lib, project['id'], pchat['id'], 'Suggest the passage.', keychain=keychain, adapter=provider
    )
    s1 = out['assistant_turn']['suggested_selections'][0]

    confirmed = confirm_project_chat_selection_suggestion(lib, project['id'], pchat['id'], s1['id'])
    assert confirmed['status'] == 'confirmed'

    # Physical LF lines must equal 2 valid JSON rows, and strict checkpoint JSONL loader must
    # parse both rows intact without raising PolicyStateError!
    raw_physical_lines = [
        ln for ln in (lib.state / 'selections.jsonl').read_text(encoding='utf-8').split('\n') if ln.strip()
    ]
    assert len(raw_physical_lines) == 2
    rows = list(jsonl(lib.state / 'selections.jsonl'))
    assert len(rows) == 2
    sibling_after = next(r for r in rows if r['id'] == 'selection_unicode_sibling_01')
    assert sibling_after == unicode_sibling
    strict_map = _load_selection_records_map(lib)
    assert strict_map['selection_unicode_sibling_01']['quotation'] == 'First\u2028Second\u2029Third\u0085Fourth'
    assert strict_map[existing_sel['id']]['provenance']['label'] == SELECTION_SUGGESTED_ACCEPTED_PROVENANCE


def test_draft_citation_strips_nested_locator_evidence_and_witness_notes_under_forbid_reading(
    tmp_path: Path,
) -> None:
    """Under forbid_reading=True on an External AI allowed selection with a recorded page
    witness, draft_citation must strip evidence, edition_evidence, notes, and wording fields
    recursively across locator, metadata.locator, source_identity.locator, quotation_receipt,
    and witness payloads."""
    from test_chat_research_tools import _make_rich_epub

    lib, keychain, _meta = _setup_research_library(tmp_path)
    # Add an unpaginated External AI allowed EPUB so the recorded page witness is the active
    # Rung 1 locator embedded across locator, metadata.locator, source_identity.locator, and receipt.
    unpaginated_epub = lib.root / 'Unpaginated Essays' / 'UnpaginatedEssays.epub'
    _make_rich_epub(
        unpaginated_epub,
        title='Unpaginated Essays',
        author='Clara Reed',
        chapters=[
            {
                'heading': 'Chapter 1: Civic Bridges',
                'paragraphs': [
                    f'Archivists documented the {EXTERNAL_PHRASE} in an unpaginated trade edition.',
                ],
            }
        ],
    )
    cat_path = lib.root / '.catalog' / 'library.json'
    cat_data = json.loads(cat_path.read_text(encoding='utf-8'))
    cat_data['books'].append(
        {
            'title': 'Unpaginated Essays',
            'author': 'Clara Reed',
            'folder': str(unpaginated_epub.parent),
            'files': [{'path': str(unpaginated_epub), 'name': unpaginated_epub.name, 'format': 'epub'}],
        }
    )
    cat_path.write_text(json.dumps(cat_data), encoding='utf-8')
    lib.sync(semantic=False)
    unpaginated_work = next(b for b in lib.books() if b['title'] == 'Unpaginated Essays')
    ai_permissions.set_work_permission(
        lib,
        unpaginated_work['id'],
        permission='external_allowed',
        origin='user_choice',
        reason='Synthetic External AI allowed unpaginated copy.',
    )
    unpaginated_passage_id = lib.search('Archivists documented', engine='exact')['direct'][0]['id']

    project = lib.create_project(
        title='Nested Citation Evidence Study',
        work_record_enabled=True,
        ai_policy_restrictions={'forbid_reading': True},
    )
    ext_coords = unit_citations.resolve_passage_selection_coordinates(
        lib, passage_id=unpaginated_passage_id
    )
    sel = lib.create_selection(
        ext_coords['unit_id'], ext_coords['source_ranges'], project_id=project['id']
    )
    witness_ev_canary = f'WITNESS_ED_CANARY {EXTERNAL_PHRASE} verified on print page'
    witness_note_canary = 'WITNESS_NOTE_CANARY_PRIVATE_PROSE'
    lib.record_page_witness(
        {
            'target_scope': 'selection',
            'target_id': sel['id'],
            'page': '42',
            'witness_identity': 'Synthetic Print Copy',
            'witness_kind': 'print_copy',
            'edition_evidence': witness_ev_canary,
            'notes': witness_note_canary,
            'same_edition': True,
            'checked_by': 'Author',
            'checked_at': '2026-12-07',
        }
    )

    # Confirm the raw drafter indeed embeds nested witness/locator evidence before sanitization.
    raw_citation = lib.cite_selection(sel['id'])
    raw_dump = json.dumps(raw_citation, ensure_ascii=False)
    assert witness_ev_canary in raw_dump
    assert witness_note_canary in raw_dump

    pchat = create_project_chat(lib, project['id'], title='Witness forbid reading')
    observed_payload: dict[str, Any] = {}

    def step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=50, output_tokens=20),
            tool_calls=(
                ToolCall(
                    id='cite_witness_no_read',
                    name=TOOL_DRAFT_CITATION,
                    arguments={'selection_id': sel['id']},
                ),
            ),
        )

    def step_2(req: CompletionRequest) -> CompletionResponse:
        observed_payload.update(_last_tool_payload(req))
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='Drafted citation without leaking witness evidence or notes.',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=90, output_tokens=20),
        )

    provider = _ScriptedToolProvider([step_1, step_2], provider_id='openai', available_models={'gpt-6.2-sol'})
    out = send_project_chat_message(
        lib, project['id'], pchat['id'], 'Cite my witnessed selection.', keychain=keychain, adapter=provider
    )
    assert out['assistant_turn']['tool_calls'][0]['status'] == 'completed'
    assert len(out['assistant_turn']['citation_drafts']) == 1

    # Neither the provider request stream nor any nested dict in observed_payload may contain
    # witness evidence, witness notes, locator evidence, or source wording.
    serialized = _serialize_requests(provider.received_requests)
    assert EXTERNAL_PHRASE not in serialized
    assert witness_ev_canary not in serialized
    assert witness_note_canary not in serialized

    forbidden_keys = {
        'quotation',
        'excerpt',
        'segment_notes',
        '_segment_warning_notes',
        'text',
        'content',
        'snippet',
        'blocks',
        'evidence',
        'edition_evidence',
        'notes',
    }

    def _assert_no_forbidden_keys(node: Any, path: str = 'root') -> None:
        if isinstance(node, list):
            for idx, item in enumerate(node):
                _assert_no_forbidden_keys(item, f'{path}[{idx}]')
            return
        if isinstance(node, dict):
            for k, v in node.items():
                assert k not in forbidden_keys, f'Found forbidden key {k!r} at {path}.{k}'
                _assert_no_forbidden_keys(v, f'{path}.{k}')

    _assert_no_forbidden_keys(observed_payload)
