"""Comprehensive tests for live-recorded project chats, branching, exports, and deletion safety."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import re
import threading
import zipfile

from fastapi.testclient import TestClient
import pytest

from book_library import ai_permissions
from book_library.assistant import (
    CompletionRequest,
    CompletionResponse,
    FakeAssistantProvider,
    MemoryKeychainBackend,
    PROJECT_BASE_INSTRUCTIONS_TEXT,
    PROJECT_BASE_INSTRUCTIONS_VERSION,
    ProviderModelUnavailableError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    TokenUsage,
    accept_assistant_budget,
    cancel_chat_request,
    create_project_chat,
    delete_project_chat,
    get_project_chat,
    list_project_chats,
    project_chat_workspace_view,
    regenerate_project_chat_reply,
    rename_project_chat,
    save_provider_key,
    send_project_chat_message,
    set_assistant_enabled,
    set_project_chat_level,
    stream_project_chat_message,
)
from book_library.assistant.chat import ChatRequestCancelledError, PrivateChatConflictError
from book_library.outgoing_check import OutgoingCheckBypassProhibitedError, OutgoingCheckError
from book_library.cli import main as cli_main
from book_library.service import Library
from book_library.web import create_app
from book_library.work_record import (
    Actor,
    verify_bundle_directory,
    verify_bundle_zip,
)
from book_library.work_records import (
    delete_project_work_record,
    export_project_submission_bundle,
    export_project_work_record,
    record_project_entry,
    redact_project_entry,
    verify_project_work_record,
    work_record_store,
)
from test_service import docx


RESTRICTED_QUOTE = (
    'Velvet lanterns drift slowly across the quiet northern canal before dawn breaks.'
)


def _setup_library(tmp_path: Path, *, with_restricted_book: bool = True) -> tuple[Library, MemoryKeychainBackend, FakeAssistantProvider]:
    root = tmp_path / 'library'
    root.mkdir()
    if with_restricted_book:
        book_path = docx(
            root / 'Quiet Canal Notes' / 'Canal.docx',
            [
                ('Heading1', 'Chapter One'),
                RESTRICTED_QUOTE,
            ],
        )
        (root / '.catalog').mkdir(exist_ok=True)
        (root / '.catalog' / 'library.json').write_text(
            json.dumps({
                'books': [
                    {
                        'title': 'Quiet Canal Notes',
                        'author': 'Mira Vance',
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
        work = next(b for b in lib.books() if b['title'] == 'Quiet Canal Notes')
        ai_permissions.set_work_permission(
            lib,
            work['id'],
            permission='local_only',
            origin='institutional_license',
            reason='Synthetic local-only fixture for project chat tests.',
        )

    keychain = MemoryKeychainBackend()
    lib._assistant_keychain = keychain
    save_provider_key(
        lib,
        'openai',
        'synthetic-project-chat-key-1234',
        keychain=keychain,
    )
    set_assistant_enabled(lib, True, keychain=keychain)
    accept_assistant_budget(lib, monthly_usd='10', timezone='UTC')
    adapter = FakeAssistantProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
        default_reply_text='Synthetic project reply paragraph one.',
    )
    lib._assistant_adapters = {'openai': adapter}
    return lib, keychain, adapter


def _create_project(lib: Library, *, title: str = 'Synthetic Seminar Paper', work_record_enabled: bool = True) -> dict:
    return lib.create_project(
        title=title,
        description='Synthetic project for live-recorded chat tests.',
        work_record_enabled=work_record_enabled,
    )


def _csrf_headers(client: TestClient) -> dict[str, str]:
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    token = boot.json()['csrf']
    return {
        'Origin': 'http://127.0.0.1:8765',
        'X-CSRF-Token': token,
        'Content-Type': 'application/json',
    }


def test_project_base_instructions_match_published_doc_verbatim():
    doc_path = Path(__file__).resolve().parents[1] / 'docs' / 'assistant-instructions.md'
    doc_text = doc_path.read_text(encoding='utf-8')
    marker = f'## Current project-chat version: `{PROJECT_BASE_INSTRUCTIONS_VERSION}`'
    assert marker in doc_text
    after = doc_text.split(marker, 1)[1]
    match = re.search(r'```text\n(.*?)\n```', after, flags=re.DOTALL)
    assert match is not None
    assert match.group(1) == PROJECT_BASE_INSTRUCTIONS_TEXT


def test_live_append_at_send_before_provider_io_and_crash_recovery(tmp_path: Path):
    lib, keychain, _base_adapter = _setup_library(tmp_path, with_restricted_book=False)
    proj = _create_project(lib, work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Live persistence check')

    observed_during_provider: dict = {}

    class _InspectingProvider(FakeAssistantProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            # Verify the author turn is ALREADY durably appended and hash-chained BEFORE provider returns!
            ver = work_record_store(lib).verify(proj['id'])
            entries = work_record_store(lib).entries(proj['id'])
            observed_during_provider['valid'] = ver.valid
            observed_during_provider['entry_types'] = [e.entry_type for e in entries]
            observed_during_provider['user_content'] = entries[-1].details['content']
            observed_during_provider['system_prompt'] = request.system_prompt
            return super().complete(request, api_key=api_key)

    inspect_adapter = _InspectingProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
        default_reply_text='Helpful clarifying questions for your thesis.',
    )

    res = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Help me stress-test my outline structure.',
        keychain=keychain,
        adapter=inspect_adapter,
    )
    assert res['status'] == 'completed'
    assert observed_during_provider['valid'] is True
    assert observed_during_provider['entry_types'] == [
        'work_record_enabled',
        'assistant_chat_user_turn',
    ]
    assert observed_during_provider['user_content'] == 'Help me stress-test my outline structure.'
    assert observed_during_provider['system_prompt'] == PROJECT_BASE_INSTRUCTIONS_TEXT

    # After completion, BOTH turns are chained, attributed, and verified.
    ver_after = verify_project_work_record(lib, proj['id'])
    assert ver_after['valid'] is True
    entries = work_record_store(lib).entries(proj['id'])
    assert [e.entry_type for e in entries] == [
        'work_record_enabled',
        'assistant_chat_user_turn',
        'assistant_chat_assistant_turn',
    ]
    assert entries[1].actor.kind == 'user'
    assert entries[1].category == 'ai_assistance'
    assert entries[1].attestation == 'system_recorded'
    assert entries[1].details['instruction_version'] == PROJECT_BASE_INSTRUCTIONS_VERSION
    assert entries[2].actor.kind == 'agent'
    assert entries[2].details['status'] == 'completed'
    assert entries[2].details['reply_received'] is True
    assert entries[2].details['parent_turn_id'] == entries[1].details['turn_id']

    # Simulate an abrupt mid-turn interruption (KeyboardInterrupt inside provider).
    class _CrashingProvider(FakeAssistantProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            raise KeyboardInterrupt('Simulated abrupt shutdown mid-reply')

    crash_adapter = _CrashingProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
    )
    with pytest.raises(KeyboardInterrupt):
        send_project_chat_message(
            lib,
            proj['id'],
            chat['id'],
            'Second prompt right before abrupt quit.',
            keychain=keychain,
            adapter=crash_adapter,
        )

    # Chain survives abrupt quit cleanly with honest interrupted record!
    ver_crash = verify_project_work_record(lib, proj['id'])
    assert ver_crash['valid'] is True
    entries_crash = work_record_store(lib).entries(proj['id'])
    assert len(entries_crash) == 5
    assert entries_crash[3].entry_type == 'assistant_chat_user_turn'
    assert entries_crash[4].entry_type == 'assistant_chat_assistant_turn'
    assert entries_crash[4].details['status'] == 'interrupted'
    assert entries_crash[4].details['reply_received'] is False
    assert entries_crash[4].details['content'] == ''
    assert 'interrupted' in entries_crash[4].details['status_reason'].lower()

    # Retrying/regenerating from that failed/interrupted prompt works without duplicating the prompt!
    retry_res = regenerate_project_chat_reply(
        lib,
        proj['id'],
        chat['id'],
        entries_crash[3].details['turn_id'],
        keychain=keychain,
        adapter=inspect_adapter,
    )
    assert retry_res['status'] == 'completed'
    assert retry_res['assistant_turn']['regenerates_turn_id'] == entries_crash[4].details['turn_id']
    assert verify_project_work_record(lib, proj['id'])['valid'] is True


def test_provider_errors_and_early_stop_recorded_honestly(tmp_path: Path):
    lib, keychain, base_adapter = _setup_library(tmp_path, with_restricted_book=False)
    proj = _create_project(lib, work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Failure & stop honesty')

    # 1. ProviderTimeoutError -> author turn + honest failed assistant turn (no reply, reason).
    class _TimeoutProvider(FakeAssistantProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            raise ProviderTimeoutError(
                'The OpenAI request timed out before a reply arrived.',
                provider='openai',
                model=request.model,
                uncertain_cost=True,
            )

    with pytest.raises(ProviderTimeoutError) as exc_info:
        send_project_chat_message(
            lib,
            proj['id'],
            chat['id'],
            'Prompt that times out.',
            keychain=keychain,
            adapter=_TimeoutProvider(provider_id='openai', available_models={'gpt-6.2-sol'}),
        )
    assert getattr(exc_info.value, 'recorded_chat', None) is not None
    assert getattr(exc_info.value, 'recorded_assistant_turn')['status'] == 'failed'
    assert getattr(exc_info.value, 'recorded_assistant_turn')['reply_received'] is False
    assert verify_project_work_record(lib, proj['id'])['valid'] is True

    # 2. ProviderRateLimitError -> recorded honestly as failed with no reply.
    class _RateLimitProvider(FakeAssistantProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            raise ProviderRateLimitError(
                'OpenAI rate-limited this request. Wait briefly and try again.',
                provider='openai',
                model=request.model,
            )

    with pytest.raises(ProviderRateLimitError):
        send_project_chat_message(
            lib,
            proj['id'],
            chat['id'],
            'Prompt that hits rate limit.',
            keychain=keychain,
            adapter=_RateLimitProvider(provider_id='openai', available_models={'gpt-6.2-sol'}),
        )
    assert verify_project_work_record(lib, proj['id'])['valid'] is True

    # 3. Empty provider reply -> treated as failed, never commits empty completed turn.
    empty_adapter = FakeAssistantProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
        default_reply_text='   ',
    )
    with pytest.raises(Exception):
        send_project_chat_message(
            lib,
            proj['id'],
            chat['id'],
            'Prompt receiving empty reply.',
            keychain=keychain,
            adapter=empty_adapter,
        )
    assert verify_project_work_record(lib, proj['id'])['valid'] is True

    # 4. Pre-dispatch Stop -> nothing recorded in work record!
    count_before_prestop = len(work_record_store(lib).entries(proj['id']))
    pre_cancel = threading.Event()
    pre_cancel.set()
    pre_res = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Cancelled before sending.',
        keychain=keychain,
        adapter=base_adapter,
        cancel_event=pre_cancel,
    )
    assert pre_res['status'] == 'stopped'
    assert pre_res['user_turn'] is None
    assert len(work_record_store(lib).entries(proj['id'])) == count_before_prestop

    # 5. Post-dispatch streaming Stop with partial text -> recorded honestly as stopped with partial text.
    class _PartialStopProvider(FakeAssistantProvider):
        def stream_complete(self, request, *, api_key, on_delta, cancel_event):
            on_delta('Partial thought before stop.')
            cancel_event.set()
            raise ChatRequestCancelledError(
                'Stopped mid-stream.',
                dispatched=True,
                partial_text='Partial thought before stop.',
                usage=None,
                reported_model=request.model,
            )

    events = list(
        stream_project_chat_message(
            lib,
            proj['id'],
            chat['id'],
            'Prompt stopped mid-stream.',
            stream=True,
            keychain=keychain,
            adapter=_PartialStopProvider(provider_id='openai', available_models={'gpt-6.2-sol'}),
        )
    )
    stopped_ev = next(ev for ev in events if ev['type'] == 'stopped')
    assert stopped_ev['dispatched'] is True
    assert stopped_ev['assistant_turn']['status'] == 'stopped'
    assert stopped_ev['assistant_turn']['reply_received'] is True
    assert 'Partial thought before stop.' in stopped_ev['assistant_turn']['content']
    assert verify_project_work_record(lib, proj['id'])['valid'] is True


def test_edit_and_resend_and_regenerate_branching_and_history_isolation(tmp_path: Path):
    lib, keychain, _ = _setup_library(tmp_path, with_restricted_book=False)
    proj = _create_project(lib, work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Branching test')

    seen_prompts: list[list[str]] = []
    replies = iter([
        'Reply A1 to original prompt.',
        'Reply A2 regenerated for original prompt.',
        'Reply B1 to edited prompt.',
        'Reply B2 follow-up on edited branch.',
    ])

    class _RecordingProvider(FakeAssistantProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            seen_prompts.append([m.content for m in request.messages])
            text = next(replies)
            return CompletionResponse(
                provider='openai',
                model=request.model,
                requested_model=request.model,
                text=text,
                finish_reason='stop',
                usage=TokenUsage(input_tokens=20, output_tokens=15, total_tokens=35, complete=True),
            )

    adapter = _RecordingProvider(provider_id='openai', available_models={'gpt-6.2-sol', 'gpt-6.2-astra'})

    # Turn 1 + 2: original prompt & reply A1
    r1 = send_project_chat_message(lib, proj['id'], chat['id'], 'Prompt A original', keychain=keychain, adapter=adapter)
    t_a1 = r1['user_turn']['id']
    t_a2 = r1['assistant_turn']['id']

    # Turn 3: Regenerate reply A1 -> A2 (keeps A1!)
    r2 = regenerate_project_chat_reply(lib, proj['id'], chat['id'], t_a2, keychain=keychain, adapter=adapter)
    t_a3 = r2['assistant_turn']['id']
    assert r2['assistant_turn']['regenerates_turn_id'] == t_a2
    assert r2['assistant_turn']['parent_turn_id'] == t_a1

    # Turn 4 + 5: Edit and resend Prompt A -> Prompt B (keeps Prompt A, A1, A2!)
    r3 = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Prompt B edited',
        replaces_turn_id=t_a1,
        keychain=keychain,
        adapter=adapter,
    )
    t_b1 = r3['user_turn']['id']
    t_b2 = r3['assistant_turn']['id']
    assert r3['user_turn']['replaces_turn_id'] == t_a1
    assert r3['user_turn']['parent_turn_id'] is None

    # Turn 6 + 7: Follow-up on latest branch -> provider sees ONLY Prompt B + Reply B1 (NOT abandoned Prompt A / A1 / A2)!
    r4 = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Follow-up on B',
        keychain=keychain,
        adapter=adapter,
    )
    assert r4['user_turn']['parent_turn_id'] == t_b2
    assert seen_prompts[-1] == ['Prompt B edited', 'Reply B1 to edited prompt.', 'Follow-up on B']

    # Chat detail shows latest path by default, while all_turns preserves all 7 turns!
    detail = get_project_chat(lib, proj['id'], chat['id'])
    assert [t['content'] for t in detail['turns']] == [
        'Prompt B edited',
        'Reply B1 to edited prompt.',
        'Follow-up on B',
        'Reply B2 follow-up on edited branch.',
    ]
    assert len(detail['all_turns']) == 7
    assert detail['branch_count'] == 2  # 1 edit-and-resend + 1 regenerate
    assert t_a3 in [t['id'] for t in detail['all_turns']]

    # Work record has work_record_enabled + all 7 chat turns = 8 entries chained and verified!
    ver = verify_project_work_record(lib, proj['id'])
    assert ver['valid'] is True
    assert ver['entry_count'] == 8


def test_outgoing_check_wording_free_in_work_record_and_exports(tmp_path: Path):
    lib, keychain, _ = _setup_library(tmp_path, with_restricted_book=True)
    proj = _create_project(lib, work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Outgoing check safety')

    sent_payloads: list[list[str]] = []

    class _EchoPlaceholderProvider(FakeAssistantProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            sent_payloads.append([m.content for m in request.messages])
            return CompletionResponse(
                provider='openai',
                model=request.model,
                requested_model=request.model,
                text='Considering [Quotation 1, kept on this computer], note the shift in tone.',
                finish_reason='stop',
                usage=TokenUsage(input_tokens=30, output_tokens=20, total_tokens=50, complete=True),
            )

    adapter = _EchoPlaceholderProvider(provider_id='openai', available_models={'gpt-6.2-sol'})

    # Step 1: Sending restricted quote without decision triggers outgoing_check_required and logs match_found wording-free.
    first = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        f'What imagery stands out in "{RESTRICTED_QUOTE}"?',
        keychain=keychain,
        adapter=adapter,
    )
    assert first['status'] == 'outgoing_check_required'
    assert first['allow_send_anyway'] is False
    assert sent_payloads == []

    # Step 2: Withhold sends placeholder only, restores locally for reading, and keeps restricted wording OUT of work record & exports!
    second = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        f'What imagery stands out in "{RESTRICTED_QUOTE}"?',
        outgoing_decision='withhold',
        keychain=keychain,
        adapter=adapter,
    )
    assert second['status'] == 'completed'
    # Local display restores the quotation for the author's reading:
    assert 'Velvet lanterns drift slowly' in second['assistant_turn']['content']
    assert second['assistant_turn']['has_restored_withheld'] is True
    # Provider NEVER saw restricted wording:
    assert all('Velvet lanterns drift slowly' not in m for batch in sent_payloads for m in batch)
    assert '[Quotation 1, kept on this computer]' in sent_payloads[0][0]

    # Work record entries contain outgoing check events + chat turns, ZERO restricted wording!
    entries = work_record_store(lib).entries(proj['id'])
    entry_types = [e.entry_type for e in entries]
    assert 'outgoing_check_match_found' in entry_types
    assert 'outgoing_text_withheld' in entry_types
    assert 'assistant_chat_user_turn' in entry_types
    assert 'assistant_chat_assistant_turn' in entry_types
    raw_log = (work_record_store(lib)._record_dir(proj['id']) / 'entries.jsonl').read_text(encoding='utf-8')
    assert 'Velvet lanterns drift slowly' not in raw_log
    assert '[Quotation 1, kept on this computer]' in raw_log

    # Exported HTML, Markdown, and Record packet also contain ZERO restricted wording!
    md_out = export_project_work_record(lib, proj['id'], fmt='markdown')['content']
    html_out = export_project_work_record(lib, proj['id'], fmt='html')['content']
    assert 'Velvet lanterns drift slowly' not in md_out
    assert 'Velvet lanterns drift slowly' not in html_out
    bundle = export_project_submission_bundle(lib, proj['id'], fmt='zip')
    with zipfile.ZipFile(io.BytesIO(bundle['zip_bytes']), 'r') as zf:
        for name in zf.namelist():
            assert 'Velvet lanterns drift slowly' not in zf.read(name).decode('utf-8', errors='replace')
    assert verify_bundle_zip(bundle['zip_bytes'])['valid'] is True


def test_deletion_safety_enabled_paused_and_disabled_records(tmp_path: Path):
    lib, keychain, adapter = _setup_library(tmp_path, with_restricted_book=False)

    # 1. Project with work record enabled: chats CANNOT be deleted individually.
    p_rec = _create_project(lib, title='Recorded Project', work_record_enabled=True)
    chat_rec = create_project_chat(lib, p_rec['id'], title='Recorded chat')
    send_project_chat_message(lib, p_rec['id'], chat_rec['id'], 'First recorded prompt', keychain=keychain, adapter=adapter)
    assert chat_rec['deletable'] is False
    with pytest.raises(PrivateChatConflictError, match='cannot be deleted while'):
        delete_project_chat(lib, p_rec['id'], chat_rec['id'], confirmed=True)

    # Even if work record is paused later, a chat with recorded turns STILL cannot be deleted individually.
    lib.update_project(p_rec['id'], work_record_enabled=False)
    paused_chat = get_project_chat(lib, p_rec['id'], chat_rec['id'])
    assert paused_chat['deletable'] is False
    with pytest.raises(PrivateChatConflictError, match='recorded in the project work record'):
        delete_project_chat(lib, p_rec['id'], chat_rec['id'], confirmed=True)

    # Explicit project work-record deletion removes recorded chats cleanly!
    lib.update_project(p_rec['id'], work_record_enabled=True)
    delete_project_work_record(lib, p_rec['id'], confirm=True, confirm_project_id=p_rec['id'])
    assert list_project_chats(lib, p_rec['id']) == []

    # 2. Project WITHOUT an enabled work record: chats stay with project, are unrecorded, say so plainly, and are deletable after confirmation.
    p_unrec = _create_project(lib, title='Unrecorded Project', work_record_enabled=False)
    ws = project_chat_workspace_view(lib, p_unrec['id'], keychain=keychain)
    assert ws['project']['work_record_enabled'] is False
    assert 'unrecorded' in ws['project']['recording_notice'].lower()
    assert 'deleted after confirmation' in ws['project']['recording_notice'].lower()

    chat_unrec = create_project_chat(lib, p_unrec['id'], title='Unrecorded scratchpad')
    assert chat_unrec['deletable'] is True
    assert chat_unrec['belongs_to_work_record'] is False
    res_unrec = send_project_chat_message(
        lib,
        p_unrec['id'],
        chat_unrec['id'],
        'Quick unrecorded question.',
        keychain=keychain,
        adapter=adapter,
    )
    assert res_unrec['user_turn']['work_record_recorded'] is False
    assert res_unrec['assistant_turn']['work_record_recorded'] is False
    assert work_record_store(lib).entries(p_unrec['id']) == []

    # Unconfirmed deletion is refused; confirmed deletion succeeds.
    with pytest.raises(Exception):
        delete_project_chat(lib, p_unrec['id'], chat_unrec['id'], confirmed=False)
    deleted = delete_project_chat(lib, p_unrec['id'], chat_unrec['id'], confirmed=True)
    assert deleted['ok'] is True
    assert list_project_chats(lib, p_unrec['id']) == []


def test_exports_ordering_and_existing_redaction_backend_and_cli(tmp_path: Path, monkeypatch, capsys):
    lib, keychain, _ = _setup_library(tmp_path, with_restricted_book=False)
    proj = _create_project(lib, title='Export & Redaction Essay', work_record_enabled=True)

    # Add an author work step FIRST
    record_project_entry(
        lib,
        proj['id'],
        actor=Actor.user(),
        entry_type='user_note',
        category='author_work',
        attestation='user_attested',
        summary='Author drafted thesis statement independently.',
        details={'note': 'Independent drafting note.'},
    )

    replies = iter([
        'Earlier branch answer alpha.',
        'Latest branch answer beta.',
    ])

    class _TwoReplyProvider(FakeAssistantProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            return CompletionResponse(
                provider='openai',
                model=request.model,
                requested_model=request.model,
                text=next(replies),
                finish_reason='stop',
                usage=TokenUsage(input_tokens=15, output_tokens=12, total_tokens=27, complete=True),
            )

    adapter = _TwoReplyProvider(provider_id='openai', available_models={'gpt-6.2-sol'})
    chat = create_project_chat(lib, proj['id'], title='Thesis clarification')
    r1 = send_project_chat_message(
        lib, proj['id'], chat['id'], 'Secret original phrasing: ask alpha.', keychain=keychain, adapter=adapter
    )
    send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Revised question beta.',
        replaces_turn_id=r1['user_turn']['id'],
        keychain=keychain,
        adapter=adapter,
    )

    # Check export ordering: Author's work FIRST -> AI assistance summary (latest path) -> Appendix (all branches) -> Timeline
    md = export_project_work_record(lib, proj['id'], fmt='markdown')['content']
    html = export_project_work_record(lib, proj['id'], fmt='html')['content']
    assert md.index("## Process summary: Author's work") < md.index('## AI assistance')
    assert md.index('## AI assistance') < md.index('## Project assistant chats (complete record, all branches)')
    assert md.index('## Project assistant chats (complete record, all branches)') < md.index('## Complete evidence timeline')
    # Summary section has latest path, while detailed appendix has BOTH earlier branch and latest branch!
    summary_slice = md.split('## AI assistance', 1)[1].split('## Project assistant chats (complete record, all branches)', 1)[0]
    appendix_slice = md.split('## Project assistant chats (complete record, all branches)', 1)[1].split('## Complete evidence timeline', 1)[0]
    assert 'Revised question beta.' in summary_slice
    assert 'Latest branch answer beta.' in summary_slice
    assert 'Earlier branch answer alpha.' not in summary_slice
    assert 'Secret original phrasing: ask alpha.' in appendix_slice
    assert 'Earlier branch answer alpha.' in appendix_slice
    assert 'Revised question beta.' in appendix_slice
    assert 'Latest branch answer beta.' in appendix_slice
    # Screen-reader HTML headings & badges present
    assert 'id="project-assistant-chats"' in html
    assert 'Latest path' in html
    assert 'Earlier branch' in html

    # Apply existing visible redaction via CLI `work-record redact` on the earlier prompt turn!
    user_entry_id = r1['user_turn']['work_record_entry_id']
    assert isinstance(user_entry_id, str)
    monkeypatch.setattr(
        'sys.argv',
        [
            'library',
            '--root',
            str(lib.root),
            'work-record',
            'redact',
            proj['id'],
            '--entry',
            user_entry_id,
            '--field',
            'details.content',
            '--start',
            '0',
            '--end',
            '24',
            '--reason',
            'Hide private drafting prefix for shared review.',
            '--json',
        ],
    )
    rc = cli_main()
    out = capsys.readouterr().out
    assert rc == 0, out
    red_payload = json.loads(out)
    assert red_payload['entry_type'] == 'redaction'
    assert red_payload['details']['entry_id'] == user_entry_id

    # Redacted phrase disappears from MD & HTML exports, replaced by visible redaction marker!
    md_red = export_project_work_record(lib, proj['id'], fmt='markdown')['content']
    html_red = export_project_work_record(lib, proj['id'], fmt='html')['content']
    assert 'Secret original phrasing' not in md_red
    assert 'Secret original phrasing' not in html_red
    assert 'Redacted' in md_red
    assert 'redaction-marker' in html_red

    # Record packet withholds the redacted chat turn as a hash-only gap AND verifies cleanly!
    bundle = export_project_submission_bundle(lib, proj['id'], fmt='dir')
    bundle_dir = tmp_path / 'exported_packet'
    for rel_path, raw_bytes in bundle['files'].items():
        target = bundle_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw_bytes)
    verified = verify_bundle_directory(bundle_dir)
    assert verified['valid'] is True, verified
    assert len(verified['redacted_gaps']) == 1
    assert 'Secret original phrasing' not in (bundle_dir / 'manifest.json').read_text(encoding='utf-8')
    assert 'Secret original phrasing' not in (bundle_dir / 'index.html').read_text(encoding='utf-8')
    assert 'Secret original phrasing' not in (bundle_dir / 'index.md').read_text(encoding='utf-8')


def test_http_routes_reject_off_the_record_and_enforce_deletion_and_csrf(tmp_path: Path):
    lib, _keychain, _adapter = _setup_library(tmp_path, with_restricted_book=False)
    proj = _create_project(lib, title='HTTP API Project', work_record_enabled=True)
    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://127.0.0.1:8765')
    headers = _csrf_headers(client)

    # Read-only workspace GET works
    ws_resp = client.get(f'/api/projects/{proj["id"]}/chats')
    assert ws_resp.status_code == 200
    assert ws_resp.json()['project']['work_record_enabled'] is True

    # Create chat requires CSRF
    no_csrf = client.post(f'/api/projects/{proj["id"]}/chats', json={'title': 'Blocked'})
    assert no_csrf.status_code == 403

    created = client.post(
        f'/api/projects/{proj["id"]}/chats',
        headers=headers,
        json={'title': 'API Project Chat'},
    )
    assert created.status_code == 200
    chat_id = created.json()['id']

    # Off-the-record key is strictly rejected with 400!
    otr = client.post(
        f'/api/projects/{proj["id"]}/chats/{chat_id}/messages',
        headers=headers,
        json={'message': 'Try skipping record', 'off_the_record': True},
    )
    assert otr.status_code == 400
    assert 'off-the-record' in otr.json()['error'].lower()

    # Normal send succeeds and appends live to work record
    sent = client.post(
        f'/api/projects/{proj["id"]}/chats/{chat_id}/messages',
        headers=headers,
        json={'message': 'Hello via HTTP project chat', 'request_id': 'chat_req_http_01'},
    )
    assert sent.status_code == 200
    body = sent.json()
    assert body['status'] == 'completed'
    assert body['user_turn']['work_record_recorded'] is True
    assert body['assistant_turn']['work_record_recorded'] is True

    # Idempotent replay with same request_id returns cached turns without adding new work-record entries
    replay = client.post(
        f'/api/projects/{proj["id"]}/chats/{chat_id}/messages',
        headers=headers,
        json={'message': 'Hello via HTTP project chat', 'request_id': 'chat_req_http_01'},
    )
    assert replay.status_code == 200
    assert len(work_record_store(lib).entries(proj['id'])) == 3

    # Regenerate via HTTP adds a new branch turn
    regen = client.post(
        f'/api/projects/{proj["id"]}/chats/{chat_id}/regenerate',
        headers=headers,
        json={'turn_id': body['assistant_turn']['id']},
    )
    assert regen.status_code == 200
    assert regen.json()['assistant_turn']['regenerates_turn_id'] == body['assistant_turn']['id']
    assert len(work_record_store(lib).entries(proj['id'])) == 4

    # Rename & level change work
    renamed = client.post(
        f'/api/projects/{proj["id"]}/chats/{chat_id}/rename',
        headers=headers,
        json={'title': 'Renamed API Project Chat'},
    )
    assert renamed.status_code == 200
    assert renamed.json()['title'] == 'Renamed API Project Chat'

    leveled = client.post(
        f'/api/projects/{proj["id"]}/chats/{chat_id}/level',
        headers=headers,
        json={'level': 'careful'},
    )
    assert leveled.status_code == 200
    assert leveled.json()['level'] == 'careful'

    # Deleting chat while work record is enabled returns 409!
    del_resp = client.post(
        f'/api/projects/{proj["id"]}/chats/{chat_id}/delete',
        headers=headers,
        json={'confirmed': True},
    )
    assert del_resp.status_code == 409

    # Tampering work record on disk causes preflight HTTP 409 work_record_tampered before sending!
    log_path = work_record_store(lib)._record_dir(proj['id']) / 'entries.jsonl'
    raw = log_path.read_text(encoding='utf-8')
    log_path.write_text(raw.replace('Hello via HTTP project chat', 'Tampered prompt text!'), encoding='utf-8')
    tampered_send = client.post(
        f'/api/projects/{proj["id"]}/chats/{chat_id}/messages',
        headers=headers,
        json={'message': 'Should be blocked by tampered chain'},
    )
    assert tampered_send.status_code == 409
    assert tampered_send.json()['code'] == 'work_record_tampered'

    # Project WITHOUT an enabled work record: HTTP create -> send -> confirmed delete all serialize cleanly!
    unrec_proj = _create_project(lib, title='HTTP Unrecorded Project', work_record_enabled=False)
    unrec_create = client.post(
        f'/api/projects/{unrec_proj["id"]}/chats',
        headers=headers,
        json={'title': 'Unrecorded HTTP Chat'},
    )
    assert unrec_create.status_code == 200, unrec_create.text
    unrec_chat = unrec_create.json()
    assert unrec_chat['deletable'] is True
    assert unrec_chat['delete_blocked_reason'] == ''
    unrec_send = client.post(
        f'/api/projects/{unrec_proj["id"]}/chats/{unrec_chat["id"]}/messages',
        headers=headers,
        json={'message': 'Hello unrecorded HTTP project chat'},
    )
    assert unrec_send.status_code == 200, unrec_send.text
    assert unrec_send.json()['user_turn']['work_record_recorded'] is False
    unrec_del = client.post(
        f'/api/projects/{unrec_proj["id"]}/chats/{unrec_chat["id"]}/delete',
        headers=headers,
        json={'confirmed': True},
    )
    assert unrec_del.status_code == 200, unrec_del.text
    assert unrec_del.json()['ok'] is True


def test_partial_match_decisions_rejected_and_record_delete_blocked_while_active(tmp_path: Path):
    lib, keychain, _ = _setup_library(tmp_path, with_restricted_book=True)
    proj = _create_project(lib, title='Guardrails Project', work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Guardrail chat')

    # 1. Unknown match_id is rejected, and partial match_decisions map fails closed with OutgoingCheckBypassProhibitedError
    adapter = FakeAssistantProvider(provider_id='openai', available_models={'gpt-6.2-sol'})
    with pytest.raises(OutgoingCheckError):
        send_project_chat_message(
            lib,
            proj['id'],
            chat['id'],
            f'Discuss "{RESTRICTED_QUOTE}".',
            match_decisions={'nonexistent_match_id': 'withhold'},
            keychain=keychain,
            adapter=adapter,
        )
    two_quote_msg = f'First "{RESTRICTED_QUOTE}" and second "{RESTRICTED_QUOTE}"'
    check_res = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        two_quote_msg,
        keychain=keychain,
        adapter=adapter,
    )
    assert check_res['status'] == 'outgoing_check_required'
    matches = check_res['outgoing_check']['matches']
    assert len(matches) >= 2
    with pytest.raises(OutgoingCheckBypassProhibitedError):
        send_project_chat_message(
            lib,
            proj['id'],
            chat['id'],
            two_quote_msg,
            match_decisions={matches[0]['match_id']: 'withhold'},
            keychain=keychain,
            adapter=adapter,
        )
    assert len(adapter.calls) == 0

    # 2. Deleting a project's work record while a project chat reply is actively in flight must be rejected
    entered = threading.Event()
    release = threading.Event()

    class _BlockingProvider(FakeAssistantProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            entered.set()
            release.wait(timeout=5.0)
            return super().complete(request, api_key=api_key)

    blocking_adapter = _BlockingProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
        default_reply_text='Completed after release.',
    )
    errors: list[BaseException] = []

    def _run_send() -> None:
        try:
            send_project_chat_message(
                lib,
                proj['id'],
                chat['id'],
                'Wait while active check runs.',
                keychain=keychain,
                adapter=blocking_adapter,
            )
        except BaseException as exc:
            errors.append(exc)

    t = threading.Thread(target=_run_send, daemon=True)
    t.start()
    assert entered.wait(timeout=5.0)
    try:
        with pytest.raises(ValueError, match='Stop the in-progress assistant chat reply'):
            delete_project_work_record(lib, proj['id'], confirm=True, confirm_project_id=proj['id'])
    finally:
        release.set()
        t.join(timeout=5.0)
    assert errors == []
    assert verify_project_work_record(lib, proj['id'])['valid'] is True


def test_legacy_private_chat_db_upgrades_cleanly_in_place(tmp_path: Path):
    from book_library.assistant.chat import create_private_chat, list_private_chats
    from book_library.storage import open_sqlite

    lib, keychain, adapter = _setup_library(tmp_path, with_restricted_book=False)
    db_path = lib.state / 'assistant-chats.sqlite3'
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Seed a pre-upgrade base-branch private chat DB (WITHOUT project_id / parent_turn_id columns).
    with open_sqlite(db_path) as conn:
        conn.executescript(
            '''
            PRAGMA journal_mode=DELETE;
            PRAGMA synchronous=FULL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE chats(
                id TEXT PRIMARY KEY,
                home_kind TEXT NOT NULL DEFAULT 'private',
                title TEXT NOT NULL,
                title_custom INTEGER NOT NULL DEFAULT 0,
                level TEXT NOT NULL DEFAULT 'everyday',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX chats_updated_idx ON chats(updated_at DESC, id DESC);
            CREATE TABLE chat_turns(
                id TEXT PRIMARY KEY,
                chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                turn_index INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                provider_content TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                requested_model TEXT NOT NULL,
                level TEXT NOT NULL,
                instruction_version TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'completed',
                finish_reason TEXT,
                request_id TEXT,
                request_fingerprint TEXT,
                usage_json TEXT,
                cost_usd TEXT,
                cost_basis TEXT,
                outgoing_check_json TEXT,
                restore_map_json TEXT,
                created_at TEXT NOT NULL,
                UNIQUE(chat_id, turn_index)
            );
            CREATE INDEX chat_turns_chat_idx ON chat_turns(chat_id, turn_index);
            CREATE INDEX chat_turns_request_idx ON chat_turns(request_id);
            INSERT INTO chats(id, home_kind, title, title_custom, level, created_at, updated_at)
            VALUES('chat_legacy00000000000001', 'private', 'Legacy private chat', 1, 'everyday',
                   '2026-12-01T10:00:00Z', '2026-12-01T10:00:00Z');
            '''
        )

    # Opening both private chats AND creating/sending a new project chat upgrades in place cleanly!
    new_priv = create_private_chat(lib, title='Post-upgrade private chat')
    assert any(c['id'] == 'chat_legacy00000000000001' for c in list_private_chats(lib))
    assert new_priv['title'] == 'Post-upgrade private chat'

    proj = _create_project(lib, title='Upgraded DB Project', work_record_enabled=True)
    pchat = create_project_chat(lib, proj['id'], title='Post-upgrade project chat')
    res = send_project_chat_message(
        lib, proj['id'], pchat['id'], 'Check upgraded schema.', keychain=keychain, adapter=adapter
    )
    assert res['status'] == 'completed'
    assert verify_project_work_record(lib, proj['id'])['valid'] is True


def test_unrecorded_turns_rejected_from_recorded_branches(tmp_path: Path):
    from book_library.work_records import set_project_work_record

    lib, keychain, adapter = _setup_library(tmp_path, with_restricted_book=False)
    proj = _create_project(lib, title='Toggle Later Project', work_record_enabled=False)

    # Empty chat created while work record is off CAN start cleanly once recording turns on.
    empty_chat = create_project_chat(lib, proj['id'], title='Empty before toggle')

    # Chat with unrecorded turns sent while work record is off.
    unrec_chat = create_project_chat(lib, proj['id'], title='Started unrecorded')
    first = send_project_chat_message(
        lib, proj['id'], unrec_chat['id'], 'Unrecorded opening prompt.', keychain=keychain, adapter=adapter
    )
    assert first['user_turn']['work_record_recorded'] is False

    # Enable project work record now.
    set_project_work_record(lib, proj['id'], enabled=True)

    # Continuing, editing, or regenerating the unrecorded chat must fail closed BEFORE calling provider!
    calls_before = len(adapter.calls)
    with pytest.raises(PrivateChatConflictError) as exc_cont:
        send_project_chat_message(
            lib, proj['id'], unrec_chat['id'], 'Follow-up after enable.', keychain=keychain, adapter=adapter
        )
    assert exc_cont.value.code == 'unrecorded_branch_reference'

    with pytest.raises(PrivateChatConflictError) as exc_edit:
        send_project_chat_message(
            lib,
            proj['id'],
            unrec_chat['id'],
            'Edited unrecorded prompt.',
            replaces_turn_id=first['user_turn']['id'],
            keychain=keychain,
            adapter=adapter,
        )
    assert exc_edit.value.code == 'unrecorded_branch_reference'

    with pytest.raises(PrivateChatConflictError) as exc_regen:
        regenerate_project_chat_reply(
            lib, proj['id'], unrec_chat['id'], first['assistant_turn']['id'], keychain=keychain, adapter=adapter
        )
    assert exc_regen.value.code == 'unrecorded_branch_reference'
    assert len(adapter.calls) == calls_before
    assert verify_project_work_record(lib, proj['id'])['valid'] is True

    # Empty chat created earlier works cleanly and keeps the chain valid.
    ok = send_project_chat_message(
        lib, proj['id'], empty_chat['id'], 'Clean recorded root.', keychain=keychain, adapter=adapter
    )
    assert ok['user_turn']['work_record_recorded'] is True
    assert verify_project_work_record(lib, proj['id'])['valid'] is True


def test_forbid_all_ai_policy_blocks_project_chat_workspace_send_and_regenerate(tmp_path: Path):
    from book_library.projects import create_course, create_project

    lib, keychain, adapter = _setup_library(tmp_path, with_restricted_book=False)

    # Direct project-level forbid_all_ai
    p_direct = create_project(
        lib,
        title='No AI Project',
        ai_policy_restrictions={'forbid_all_ai': True},
        work_record_enabled=True,
    )
    ws_direct = project_chat_workspace_view(lib, p_direct['id'], keychain=keychain)
    assert ws_direct['assistant']['can_chat'] is False
    assert 'forbid_all_ai' in (ws_direct['assistant']['blocker_reason'] or '')

    chat_direct = create_project_chat(lib, p_direct['id'], title='Blocked chat')
    with pytest.raises(PrivateChatConflictError) as exc_send:
        send_project_chat_message(
            lib, p_direct['id'], chat_direct['id'], 'Should be blocked.', keychain=keychain, adapter=adapter
        )
    assert exc_send.value.code == 'ai_policy_forbidden'
    assert len(adapter.calls) == 0

    # Inherited course-level forbid_all_ai also blocks send and regenerate
    course = create_course(
        lib,
        title='Strict Course',
        term='Spring 2027',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    p_course = create_project(lib, title='Course Essay', course_id=course['id'])
    ws_course = project_chat_workspace_view(lib, p_course['id'], keychain=keychain)
    assert ws_course['assistant']['can_chat'] is False
    assert 'course' in (ws_course['assistant']['blocker_reason'] or '').lower()

    # Create a turn before setting forbid_all_ai, then verify regenerate is also blocked!
    p_later = _create_project(lib, title='Policy Tightened Later', work_record_enabled=True)
    chat_later = create_project_chat(lib, p_later['id'], title='Later blocked')
    r1 = send_project_chat_message(
        lib, p_later['id'], chat_later['id'], 'Initial allowed turn.', keychain=keychain, adapter=adapter
    )
    lib.update_project(p_later['id'], ai_policy_restrictions={'forbid_all_ai': True})
    calls_before = len(adapter.calls)
    with pytest.raises(PrivateChatConflictError) as exc_regen:
        regenerate_project_chat_reply(
            lib, p_later['id'], chat_later['id'], r1['assistant_turn']['id'], keychain=keychain, adapter=adapter
        )
    assert exc_regen.value.code == 'ai_policy_forbidden'
    assert len(adapter.calls) == calls_before


def test_redaction_leak_prevention_untitled_chat_title_status_reason_and_model_headers(tmp_path: Path):
    lib, keychain, _ = _setup_library(tmp_path, with_restricted_book=False)
    proj = _create_project(lib, title='Redaction Deep Check', work_record_enabled=True)

    # 1. Untitled chat auto-title stays local; work-record uses neutral title so redacting turn 1 never leaks into turn 2!
    adapter_ok = FakeAssistantProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
        default_reply_text='Neutral assistant response.',
    )
    untitled = create_project_chat(lib, proj['id'])
    r1 = send_project_chat_message(
        lib, proj['id'], untitled['id'], 'TopSecretPhrase99 help me outline.', keychain=keychain, adapter=adapter_ok
    )
    assert 'TopSecretPhrase99' in r1['chat']['title']  # local sidebar auto-title works
    entries = work_record_store(lib).entries(proj['id'])
    assert entries[-2].details['chat_title'] == 'Project assistant chat'
    assert entries[-1].details['chat_title'] == 'Project assistant chat'
    assert 'TopSecretPhrase99' not in entries[-1].summary

    redact_project_entry(
        lib,
        proj['id'],
        entry_id=r1['user_turn']['work_record_entry_id'],
        field='details.content',
        start=0,
        end=len('TopSecretPhrase99'),
        reason='Hide private drafting phrase',
    )
    md_out = export_project_work_record(lib, proj['id'], fmt='markdown')['content']
    html_out = export_project_work_record(lib, proj['id'], fmt='html')['content']
    assert 'TopSecretPhrase99' not in md_out
    assert 'TopSecretPhrase99' not in html_out
    pkt = export_project_submission_bundle(lib, proj['id'], fmt='dir')
    assert 'TopSecretPhrase99' not in pkt['files']['index.md'].decode('utf-8')
    assert 'TopSecretPhrase99' not in pkt['files']['index.html'].decode('utf-8')

    # 2. Redacting details.status_reason applies to raw reason BEFORE outcome prefix (no shifted tail leak!)
    class _SecretReasonFailProvider(FakeAssistantProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            raise ProviderTimeoutError(
                'Upstream failed for SecretReasonToken77 right now.',
                provider='openai',
                model=request.model,
            )

    fail_adapter = _SecretReasonFailProvider(provider_id='openai', available_models={'gpt-6.2-sol'})
    with pytest.raises(ProviderTimeoutError) as fail_exc:
        send_project_chat_message(
            lib, proj['id'], untitled['id'], 'Trigger failure with secret reason.', keychain=keychain, adapter=fail_adapter
        )
    failed_turn = getattr(fail_exc.value, 'recorded_assistant_turn')
    raw_reason = str(failed_turn['status_reason'])
    idx = raw_reason.index('SecretReasonToken77')
    redact_project_entry(
        lib,
        proj['id'],
        entry_id=failed_turn['work_record_entry_id'],
        field='details.status_reason',
        start=idx,
        end=idx + len('SecretReasonToken77'),
        reason='Hide private token in failure reason',
    )
    md_reason = export_project_work_record(lib, proj['id'], fmt='markdown')['content']
    html_reason = export_project_work_record(lib, proj['id'], fmt='html')['content']
    assert 'SecretReasonToken77' not in md_reason
    assert 'SecretReasonToken77' not in html_reason

    # 3. Redacting details.model hides the model ID in ordinary export headers/headings/summaries AND Record packet headers!
    p_model = _create_project(lib, title='Model Redaction Project', work_record_enabled=True)
    c_model = create_project_chat(lib, p_model['id'], title='Model check')
    r_m = send_project_chat_message(
        lib, p_model['id'], c_model['id'], 'Single turn model redaction check.', keychain=keychain, adapter=adapter_ok
    )
    # Redact details.model on BOTH user and assistant entries so gpt-6.2-sol must not appear anywhere visible!
    for eid in (r_m['user_turn']['work_record_entry_id'], r_m['assistant_turn']['work_record_entry_id']):
        redact_project_entry(
            lib,
            p_model['id'],
            entry_id=eid,
            field='details.model',
            start=0,
            end=len('gpt-6.2-sol'),
            reason='Hide model identifier',
        )
    md_m = export_project_work_record(lib, p_model['id'], fmt='markdown')['content']
    html_m = export_project_work_record(lib, p_model['id'], fmt='html')['content']
    # Strip details.requested_model lines if checking headings/headers — assert chat header & turn heading redact model!
    chat_summary_md = md_m.split('### Project assistant chats (latest path summary)', 1)[1].split('## Complete evidence timeline', 1)[0]
    assert 'gpt-6.2-sol' not in chat_summary_md
    chat_summary_html = html_m.split('id="assistant-chats-summary-heading"', 1)[1].split('id="complete-timeline"', 1)[0]
    assert 'gpt-6.2-sol' not in chat_summary_html
    # In Record packet, withheld entries are excluded from chat headers AND timeline!
    pkt_m = export_project_submission_bundle(lib, p_model['id'], fmt='dir')
    assert 'gpt-6.2-sol' not in pkt_m['files']['index.md'].decode('utf-8')
    assert 'gpt-6.2-sol' not in pkt_m['files']['index.html'].decode('utf-8')


def test_stop_on_waiting_skips_provider_and_generator_exit_no_duplicate(tmp_path: Path):
    lib, keychain, adapter = _setup_library(tmp_path, with_restricted_book=False)
    proj = _create_project(lib, title='Stop & GeneratorExit Project', work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Cancel timing test')

    # 1. Cancelling right when 'waiting' is yielded skips provider call and releases pre-dispatch!
    cancel_evt = threading.Event()
    events: list[dict] = []
    for ev in stream_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        'Cancel right at waiting.',
        keychain=keychain,
        adapter=adapter,
        cancel_event=cancel_evt,
    ):
        events.append(ev)
        if ev.get('type') == 'status' and ev.get('stage') == 'waiting':
            cancel_evt.set()
    assert len(adapter.calls) == 0
    assert events[-1]['type'] == 'stopped'
    assert events[-1]['dispatched'] is False
    assert events[-1]['settlement']['cost_basis'] == 'released_pre_dispatch'
    assert events[-1]['assistant_turn']['status'] == 'stopped'
    assert events[-1]['assistant_turn']['reply_received'] is False
    assert events[-1]['assistant_turn']['content'] == ''
    assert verify_project_work_record(lib, proj['id'])['valid'] is True

    # 2. Breaking out of stream generator on 'done' (GeneratorExit) must NOT append a duplicate interrupted turn!
    chat2 = create_project_chat(lib, proj['id'], title='Break on done test')
    gen = stream_project_chat_message(
        lib, proj['id'], chat2['id'], 'Break cleanly on done.', keychain=keychain, adapter=adapter
    )
    done_ev = None
    for ev in gen:
        if ev.get('type') == 'done':
            done_ev = ev
            break
    gen.close()
    assert done_ev is not None
    after_send = get_project_chat(lib, proj['id'], chat2['id'])
    asst_turns = [t for t in after_send['all_turns'] if t['role'] == 'assistant']
    assert len(asst_turns) == 1
    assert [t['status'] for t in asst_turns] == ['completed']

    # Same for regenerate stream!
    from book_library.assistant.project_chat import stream_project_chat_regenerate

    regen_gen = stream_project_chat_regenerate(
        lib, proj['id'], chat2['id'], asst_turns[0]['id'], keychain=keychain, adapter=adapter
    )
    for ev in regen_gen:
        if ev.get('type') == 'done':
            break
    regen_gen.close()
    after_regen = get_project_chat(lib, proj['id'], chat2['id'])
    asst_after_regen = [t for t in after_regen['all_turns'] if t['role'] == 'assistant']
    assert len(asst_after_regen) == 2
    assert [t['status'] for t in asst_after_regen] == ['completed', 'completed']


def test_cross_process_lease_and_pinned_recording_state(tmp_path: Path):
    import fcntl
    from book_library.assistant.chat import _lease_filename, _open_chat_lease_fd
    from book_library.projects import archive_project
    from book_library.work_records import set_project_work_record

    lib, keychain, adapter = _setup_library(tmp_path, with_restricted_book=False)
    proj = _create_project(lib, title='Lease & Pinning Project', work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Lease test')

    # Simulate a SEPARATE PROCESS holding a project + chat flock lease (empty in-process _ACTIVE_BY_REQUEST!)
    p_fd = _open_chat_lease_fd(lib.state, _lease_filename('project', proj['id']), create=True)
    c_fd = _open_chat_lease_fd(lib.state, _lease_filename('chat', chat['id']), create=True)
    assert p_fd is not None and c_fd is not None
    try:
        fcntl.flock(p_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(c_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match='Stop the in-progress assistant chat reply'):
            delete_project_work_record(lib, proj['id'], confirm=True, confirm_project_id=proj['id'])
        with pytest.raises(ValueError, match='Stop the in-progress assistant chat reply'):
            set_project_work_record(lib, proj['id'], enabled=False)
        with pytest.raises(ValueError, match='Stop the in-progress assistant chat reply'):
            archive_project(lib, proj['id'])
        with pytest.raises(PrivateChatConflictError, match='Stop the in-progress reply'):
            delete_project_chat(lib, proj['id'], chat['id'], confirmed=True)
    finally:
        fcntl.flock(c_fd, fcntl.LOCK_UN)
        fcntl.flock(p_fd, fcntl.LOCK_UN)
        import os

        os.close(c_fd)
        os.close(p_fd)

    # Pinning recording state across mid-flight out-of-band projects.json edit keeps prompt & reply paired!
    class _MidFlightFlipProvider(FakeAssistantProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            raw_path = lib.state / 'projects.json'
            data = json.loads(raw_path.read_text(encoding='utf-8'))
            data['projects'][proj['id']]['work_record_enabled'] = False
            raw_path.write_text(json.dumps(data), encoding='utf-8')
            return super().complete(request, api_key=api_key)

    flip_adapter = _MidFlightFlipProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
        default_reply_text='Paired recorded reply despite out-of-band pause.',
    )
    res = send_project_chat_message(
        lib, proj['id'], chat['id'], 'Prompt recorded before out-of-band flip.', keychain=keychain, adapter=flip_adapter
    )
    assert res['user_turn']['work_record_recorded'] is True
    assert res['assistant_turn']['work_record_recorded'] is True
    assert verify_project_work_record(lib, proj['id'])['valid'] is True


def test_mixed_outgoing_decisions_and_160_char_request_id(tmp_path: Path):
    lib, keychain, adapter = _setup_library(tmp_path, with_restricted_book=True)
    proj = _create_project(lib, title='Mixed Outgoing Project', work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Mixed outgoing test')

    # 1. Valid 160-char request_id must NOT crash _record_match_found_events!
    long_req_id = 'req_' + ('a' * 156)
    assert len(long_req_id) == 160
    two_quote_msg = f'Compare "{RESTRICTED_QUOTE}" and again "{RESTRICTED_QUOTE}".'
    check_res = send_project_chat_message(
        lib, proj['id'], chat['id'], two_quote_msg, request_id=long_req_id, keychain=keychain, adapter=adapter
    )
    assert check_res['status'] == 'outgoing_check_required'
    matches = check_res['outgoing_check']['matches']
    assert len(matches) >= 2

    # 2. Mixed match_decisions (one withhold, one remove) MUST record BOTH outgoing_text_withheld AND outgoing_text_removed!
    mixed_res = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        two_quote_msg,
        match_decisions={
            matches[0]['match_id']: 'withhold',
            matches[1]['match_id']: 'remove',
        },
        keychain=keychain,
        adapter=adapter,
    )
    assert mixed_res['status'] == 'completed'
    entry_types = [e.entry_type for e in work_record_store(lib).entries(proj['id'])]
    assert 'outgoing_check_match_found' in entry_types
    assert 'outgoing_text_withheld' in entry_types
    assert 'outgoing_text_removed' in entry_types
    assert verify_project_work_record(lib, proj['id'])['valid'] is True


def test_partial_reply_summaries_whitespace_normalization_and_placeholder_restore(tmp_path: Path):
    lib, keychain, _ = _setup_library(tmp_path, with_restricted_book=True)
    proj = _create_project(lib, title='Partial Reply Edge Project', work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Partial test')

    # First establish a withheld quotation placeholder in the conversation.
    base_adapter = FakeAssistantProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol'},
        default_reply_text='Initial reply on [Quotation 1, kept on this computer].',
    )
    first = send_project_chat_message(
        lib,
        proj['id'],
        chat['id'],
        f'Examine "{RESTRICTED_QUOTE}"',
        outgoing_decision='withhold',
        keychain=keychain,
        adapter=base_adapter,
    )
    assert first['status'] == 'completed'

    # 1. Whitespace-only streamed delta on failure normalizes to reply_received=False and exact content=''!
    class _WhitespaceFailStreamProvider(FakeAssistantProvider):
        def stream_complete(self, request, *, api_key, on_delta, cancel_event=None, register_close_hook=None):
            on_delta('   \n\t  ')
            raise ProviderTimeoutError('Stream timed out after whitespace.', provider='openai', model=request.model)

    with pytest.raises(ProviderTimeoutError) as ws_exc:
        list(
            stream_project_chat_message(
                lib,
                proj['id'],
                chat['id'],
                'Prompt hitting whitespace-only failure.',
                stream=True,
                keychain=keychain,
                adapter=_WhitespaceFailStreamProvider(provider_id='openai', available_models={'gpt-6.2-sol'}),
            )
        )
    ws_turn = getattr(ws_exc.value, 'recorded_assistant_turn')
    assert ws_turn['reply_received'] is False
    assert ws_turn['content'] == ''
    assert verify_project_work_record(lib, proj['id'])['valid'] is True

    # 2. Partial streamed delta with placeholder on regenerate failure AND interruption restores locally & marks 'partial reply'!
    class _PartialPlaceholderFailProvider(FakeAssistantProvider):
        def stream_complete(self, request, *, api_key, on_delta, cancel_event=None, register_close_hook=None):
            on_delta('Partial on [Quotation 1, kept on this computer] before fail')
            raise ProviderTimeoutError('Dropped mid-stream.', provider='openai', model=request.model)

    from book_library.assistant.project_chat import stream_project_chat_regenerate

    with pytest.raises(ProviderTimeoutError) as reg_exc:
        list(
            stream_project_chat_regenerate(
                lib,
                proj['id'],
                chat['id'],
                first['assistant_turn']['id'],
                stream=True,
                keychain=keychain,
                adapter=_PartialPlaceholderFailProvider(provider_id='openai', available_models={'gpt-6.2-sol'}),
            )
        )
    reg_turn = getattr(reg_exc.value, 'recorded_assistant_turn')
    assert reg_turn['reply_received'] is True
    assert 'Velvet lanterns drift slowly' in reg_turn['content']
    assert 'partial reply' in work_record_store(lib).entries(proj['id'])[-1].summary.lower()
    assert 'Velvet lanterns drift slowly' not in work_record_store(lib).entries(proj['id'])[-1].details['content']
    assert verify_project_work_record(lib, proj['id'])['valid'] is True


def test_archived_project_rejects_rename_level_and_paid_disabled_skips_ledger(tmp_path: Path):
    from book_library.assistant.budget import AssistantBudget
    from book_library.budget import PaidRequestsDisabledError, paid_requests_allowed
    from book_library.projects import archive_project

    lib, keychain, adapter = _setup_library(tmp_path, with_restricted_book=False)
    proj = _create_project(lib, title='Archive & Paid Guard Project', work_record_enabled=True)
    chat = create_project_chat(lib, proj['id'], title='Guard test')

    # 1. Disabled paid mode fails BEFORE touching the assistant budget ledger!
    ledger_path = lib.state / 'assistant-costs.jsonl'
    ledger_before = AssistantBudget(lib.state).meter()
    lines_before = ledger_path.read_text(encoding='utf-8').splitlines() if ledger_path.exists() else []
    with paid_requests_allowed(False):
        with pytest.raises(PaidRequestsDisabledError):
            send_project_chat_message(
                lib, proj['id'], chat['id'], 'Blocked by paid guard.', keychain=keychain, adapter=adapter
            )
    ledger_after = AssistantBudget(lib.state).meter()
    lines_after = ledger_path.read_text(encoding='utf-8').splitlines() if ledger_path.exists() else []
    assert ledger_after == ledger_before
    assert lines_after == lines_before
    assert [
        e for e in work_record_store(lib).entries(proj['id']) if e.entry_type.startswith('assistant_chat')
    ] == []

    # 2. Archived project rejects rename and level switch cleanly!
    archive_project(lib, proj['id'])
    with pytest.raises(PrivateChatConflictError, match='archived'):
        rename_project_chat(lib, proj['id'], chat['id'], 'Cannot rename archived')
    with pytest.raises(PrivateChatConflictError, match='archived'):
        set_project_chat_level(lib, proj['id'], chat['id'], 'careful')
