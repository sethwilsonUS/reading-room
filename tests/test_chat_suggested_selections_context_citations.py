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
