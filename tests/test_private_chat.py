"""Tests for durable private chats, versioned base instructions, outgoing-text check,
assistant budget settlement, streaming, Stop cancellation, and HTTP/CSRF routes."""
from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import re
import stat
import threading
from typing import Any

from fastapi.testclient import TestClient
import pytest

from book_library import ai_permissions, storage_maintenance
from book_library.assistant import (
    ASSISTANT_COSTS_FILENAME,
    BASE_INSTRUCTIONS_DOC_PATH,
    BASE_INSTRUCTIONS_TEXT,
    BASE_INSTRUCTIONS_VERSION,
    PRIVATE_CHAT_DB_FILENAME,
    PRIVATE_CHAT_LOCK_FILENAME,
    AssistantBudget,
    AssistantBudgetExceededError,
    AssistantBudgetRequiredError,
    AssistantDisabledError,
    ChatRequestCancelledError,
    CompletionRequest,
    CompletionResponse,
    FakeAssistantProvider,
    MemoryKeychainBackend,
    PrivateChatConflictError,
    PrivateChatError,
    PrivateChatNotFoundError,
    PrivateChatStorageError,
    ProviderAuthError,
    ProviderModelUnavailableError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    TokenUsage,
    accept_assistant_budget,
    cancel_chat_request,
    chat_workspace_view,
    configure_assistant_model,
    create_private_chat,
    delete_private_chat,
    get_base_instructions,
    get_private_chat,
    list_private_chats,
    raise_assistant_monthly_limit,
    rename_private_chat,
    save_provider_key,
    send_private_chat_message,
    set_assistant_enabled,
    set_private_chat_level,
    stream_private_chat_message,
)
from book_library.outgoing_check import (
    OutgoingCheckBypassProhibitedError,
    OutgoingCheckPermissionError,
)
from book_library.service import Library
from book_library.storage import open_sqlite
from book_library.web import create_app
from test_service import docx

SYNTHETIC_KEY = 'synthetic-private-chat-test-key-4321'
LOCAL_ONLY_QUOTE = (
    'Velvet lanterns drift slowly across the quiet northern canal before dawn breaks.'
)
EXTERNAL_QUOTE = (
    'Golden sparrows gather along the stone terrace whenever autumn wind arrives.'
)


class _RecordingFakeProvider(FakeAssistantProvider):
    """FakeAssistantProvider subclass that also records exact outgoing CompletionRequest payloads."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.received_requests: list[CompletionRequest] = []

    def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
        self.received_requests.append(request)
        return super().complete(request, api_key=api_key)


class _StreamingFakeProvider(_RecordingFakeProvider):
    """Deterministic streaming provider for testing live chunks and mid-stream Stop."""

    def __init__(
        self,
        *,
        chunks: list[str],
        hold_after_chunk: int | None = None,
        cancel_usage: TokenUsage | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.chunks = list(chunks)
        self.hold_after_chunk = hold_after_chunk
        self.cancel_usage = cancel_usage
        self.chunk_emitted_event = threading.Event()
        self.release_hold_event = threading.Event()

    def stream_complete(
        self,
        request: CompletionRequest,
        *,
        api_key: str,
        on_delta: Any,
        cancel_event: threading.Event,
    ) -> CompletionResponse:
        self.received_requests.append(request)
        self.calls.append({'kind': 'stream_complete', 'model': request.model})
        collected: list[str] = []
        for idx, chunk in enumerate(self.chunks):
            if cancel_event.is_set():
                raise ChatRequestCancelledError(
                    'Stopped mid-stream.',
                    dispatched=True,
                    partial_text=''.join(collected),
                    usage=self.cancel_usage,
                    reported_model=request.model,
                )
            collected.append(chunk)
            on_delta(chunk)
            if self.hold_after_chunk is not None and idx == self.hold_after_chunk:
                self.chunk_emitted_event.set()
                while not cancel_event.is_set() and not self.release_hold_event.is_set():
                    cancel_event.wait(timeout=0.02)
                if cancel_event.is_set():
                    raise ChatRequestCancelledError(
                        'Stopped mid-stream.',
                        dispatched=True,
                        partial_text=''.join(collected),
                        usage=self.cancel_usage,
                        reported_model=request.model,
                    )
        return CompletionResponse(
            provider=self.provider_id,
            model=request.model,
            requested_model=request.model,
            text=''.join(collected),
            finish_reason='stop',
            usage=self.default_usage,
        )


def _build_synthetic_library(tmp_path: Path, *, with_local_only: bool = True) -> tuple[Library, _RecordingFakeProvider, MemoryKeychainBackend]:
    restricted_doc = docx(
        tmp_path / 'Northern Canal' / 'Canal.docx',
        [
            ('Heading1', 'Publication'),
            'Northern Canal Chronicles',
            'Mira Vance',
            'Harbor Press, 2025',
            ('Heading1', 'Chapter One'),
            LOCAL_ONLY_QUOTE,
        ],
    )
    open_doc = docx(
        tmp_path / 'Stone Terrace' / 'Terrace.docx',
        [
            ('Heading1', 'Publication'),
            'Stone Terrace Sketches',
            'Owen Brooks',
            'Meadow Press, 2025',
            ('Heading1', 'Opening'),
            EXTERNAL_QUOTE,
        ],
    )
    (tmp_path / '.catalog').mkdir(parents=True, exist_ok=True)
    (tmp_path / '.catalog' / 'library.json').write_text(
        json.dumps(
            {
                'books': [
                    {
                        'title': 'Northern Canal Chronicles',
                        'author': 'Mira Vance',
                        'folder': str(restricted_doc.parent),
                        'files': [{'path': str(restricted_doc), 'name': restricted_doc.name, 'format': 'docx'}],
                    },
                    {
                        'title': 'Stone Terrace Sketches',
                        'author': 'Owen Brooks',
                        'folder': str(open_doc.parent),
                        'files': [{'path': str(open_doc), 'name': open_doc.name, 'format': 'docx'}],
                    },
                ]
            }
        ),
        encoding='utf-8',
    )
    lib = Library(tmp_path)
    lib.sync(semantic=False)
    if with_local_only:
        canal_work = next(b for b in lib.books() if b['title'] == 'Northern Canal Chronicles')
        ai_permissions.set_work_permission(
            lib,
            canal_work['id'],
            permission='local_only',
            origin='institutional_license',
            reason='Synthetic licensed copy for outgoing-text check tests.',
        )

    keychain = MemoryKeychainBackend()
    provider = _RecordingFakeProvider(
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
        default_reply_text='First synthetic paragraph.\n\nSecond synthetic paragraph.',
        default_usage=TokenUsage(input_tokens=120, output_tokens=45, total_tokens=165),
    )
    lib._assistant_keychain = keychain
    lib._assistant_adapters = {'openai': provider}
    return lib, provider, keychain


def _enable_assistant(lib: Library, *, monthly_usd: str = '10') -> None:
    save_provider_key(lib, 'openai', SYNTHETIC_KEY)
    set_assistant_enabled(lib, True, consent_evidence='Synthetic unit test consent')
    accept_assistant_budget(
        lib,
        monthly_usd=monthly_usd,
        timezone='UTC',
        approval_evidence='Synthetic unit test budget',
    )


def _csrf_client(app: Any) -> tuple[TestClient, dict[str, str]]:
    client = TestClient(app, base_url='http://127.0.0.1:18765')
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    csrf = boot.json()['csrf']
    headers = {
        'Origin': 'http://127.0.0.1:18765',
        'X-CSRF-Token': csrf,
        'Content-Type': 'application/json',
    }
    return client, headers


def test_versioned_base_instructions_match_published_docs() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    doc_path = repo_root / BASE_INSTRUCTIONS_DOC_PATH
    assert doc_path.is_file(), f'Missing published instructions doc at {doc_path}'
    doc_text = doc_path.read_text(encoding='utf-8')
    assert BASE_INSTRUCTIONS_VERSION in doc_text
    blocks = re.findall(r'```text\n(.*?)\n```', doc_text, flags=re.S)
    assert blocks, 'Expected a fenced ```text block with the exact base instructions.'
    assert blocks[0] == BASE_INSTRUCTIONS_TEXT
    ver, text = get_base_instructions(BASE_INSTRUCTIONS_VERSION)
    assert ver == BASE_INSTRUCTIONS_VERSION
    assert text == BASE_INSTRUCTIONS_TEXT
    with pytest.raises(ValueError, match='Unknown assistant base instruction version'):
        get_base_instructions('reading-room-base-unknown')


def test_durable_storage_permissions_rebuild_compaction_and_zero_work_records(tmp_path: Path) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)

    # Create a project with work record enabled to prove private chats stay strictly separate.
    project = lib.create_project(title='Seminar Paper', work_record_enabled=True)
    record_before = lib.verify_work_record(project['id'])

    # Read-only listing before any chat exists must NOT create DB files on disk.
    assert list_private_chats(lib) == []
    db_path = lib.state / PRIVATE_CHAT_DB_FILENAME
    assert not db_path.exists()

    chat = create_private_chat(lib)
    assert chat['home_kind'] == 'private'
    assert chat['belongs_to_work_record'] is False
    assert chat['deletable'] is True
    assert db_path.is_file()
    assert stat.S_IMODE(db_path.lstat().st_mode) == 0o600
    lock_path = lib.state / PRIVATE_CHAT_LOCK_FILENAME
    assert stat.S_IMODE(lock_path.lstat().st_mode) == 0o600

    with open_sqlite(db_path) as conn:
        mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
        assert str(mode).lower() == 'delete'

    outcome = send_private_chat_message(lib, chat['id'], 'Help me brainstorm outline questions.')
    assert outcome['status'] == 'completed'
    user_turn = outcome['user_turn']
    asst_turn = outcome['assistant_turn']
    assert user_turn['provider'] == 'openai'
    assert user_turn['model'] == 'gpt-6.2-sol'
    assert user_turn['level'] == 'everyday'
    assert user_turn['instruction_version'] == BASE_INSTRUCTIONS_VERSION
    assert asst_turn['provider'] == 'openai'
    assert asst_turn['model'] == 'gpt-6.2-sol'
    assert asst_turn['requested_model'] == 'gpt-6.2-sol'
    assert asst_turn['level'] == 'everyday'
    assert asst_turn['instruction_version'] == BASE_INSTRUCTIONS_VERSION
    assert asst_turn['cost_basis'] == 'actual'
    assert Decimal(asst_turn['cost_usd']) > 0
    assert outcome['chat']['title'] == 'Help me brainstorm outline questions.'

    # Verify provider received plain conversation only (zero tools) + exact base instructions.
    assert len(provider.received_requests) == 1
    sent_req = provider.received_requests[0]
    assert sent_req.tools == ()
    assert sent_req.system_prompt == BASE_INSTRUCTIONS_TEXT

    # Private chat must survive full exact rebuild AND storage compaction.
    lib.sync(semantic=False, rebuild=True)
    storage_maintenance.storage(lib, compact=True)
    reloaded = get_private_chat(lib, chat['id'])
    assert len(reloaded['turns']) == 2
    assert reloaded['turns'][1]['content'] == 'First synthetic paragraph.\n\nSecond synthetic paragraph.'

    # Zero project work record entries created by private chat.
    record_after = lib.verify_work_record(project['id'])
    assert record_after['entry_count'] == record_before['entry_count']


def test_list_rename_level_switch_delete_confirmation_and_symlink_guards(tmp_path: Path) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)

    # Operations on missing chat before DB creation must NOT create DB file.
    missing_id = 'chat_' + '0' * 20
    with pytest.raises(PrivateChatNotFoundError):
        rename_private_chat(lib, missing_id, 'Nope')
    with pytest.raises(PrivateChatNotFoundError):
        delete_private_chat(lib, missing_id, confirmed=True)
    assert not (lib.state / PRIVATE_CHAT_DB_FILENAME).exists()

    first = create_private_chat(lib, title='Morning notes')
    second = create_private_chat(lib)
    listed = list_private_chats(lib)
    assert {c['id'] for c in listed} == {first['id'], second['id']}

    renamed = rename_private_chat(lib, first['id'], 'Renamed study chat')
    assert renamed['title'] == 'Renamed study chat'
    assert renamed['title_custom'] is True

    # Switching level to Careful uses gpt-6.2-astra for this chat without changing global default.
    switched = set_private_chat_level(lib, first['id'], 'careful')
    assert switched['level'] == 'careful'
    sent = send_private_chat_message(lib, first['id'], 'Summarize two approaches to hermeneutics.')
    assert sent['assistant_turn']['level'] == 'careful'
    assert sent['assistant_turn']['model'] == 'gpt-6.2-astra'
    assert provider.received_requests[-1].model == 'gpt-6.2-astra'
    # Custom title is preserved after first message.
    assert sent['chat']['title'] == 'Renamed study chat'

    # Delete requires explicit confirmed=True.
    with pytest.raises(PrivateChatError, match='Confirm deletion'):
        delete_private_chat(lib, first['id'], confirmed=False)
    assert get_private_chat(lib, first['id'])['id'] == first['id']

    deleted = delete_private_chat(lib, first['id'], confirmed=True)
    assert deleted['ok'] is True
    assert deleted['deleted_id'] == first['id']
    with pytest.raises(PrivateChatNotFoundError):
        get_private_chat(lib, first['id'])

    # Symlink rejection on DB sidecar and DB file itself.
    wal_link = lib.state / f'{PRIVATE_CHAT_DB_FILENAME}-wal'
    target_file = tmp_path / 'outside.txt'
    target_file.write_text('outside', encoding='utf-8')
    wal_link.symlink_to(target_file)
    with pytest.raises(PrivateChatStorageError):
        list_private_chats(lib)
    wal_link.unlink()

    db_path = lib.state / PRIVATE_CHAT_DB_FILENAME
    db_path.unlink()
    db_path.symlink_to(target_file)
    with pytest.raises(PrivateChatStorageError):
        list_private_chats(lib)


def test_outgoing_check_enforces_withhold_or_remove_and_protects_turn_two(tmp_path: Path) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)
    chat = create_private_chat(lib)
    prompt_with_restricted = f'Please reflect on this line: "{LOCAL_ONLY_QUOTE}" What image stands out?'

    # 1. Undecided send with Local only quote -> prompts user, zero provider calls, zero spend.
    res = send_private_chat_message(lib, chat['id'], prompt_with_restricted)
    assert res['status'] == 'outgoing_check_required'
    assert res['allow_send_anyway'] is False
    assert res['outgoing_check']['match_count'] == 1
    assert res['outgoing_check']['matches'][0]['source']['work_title'] == 'Northern Canal Chronicles'
    assert provider.calls == []
    assert AssistantBudget(lib.state).spent_or_reserved() == Decimal('0')
    assert get_private_chat(lib, chat['id'])['turns'] == []

    # 2. Bypass attempt ("send_anyway") is strictly rejected.
    with pytest.raises(OutgoingCheckBypassProhibitedError):
        send_private_chat_message(
            lib,
            chat['id'],
            prompt_with_restricted,
            outgoing_decision='send_anyway',
        )
    assert provider.calls == []

    # 3. Withhold -> sends placeholder only, restores locally in assistant reply, keeps placeholder on turn 2!
    provider.queue_response(
        CompletionResponse(
            provider='openai',
            model='gpt-6.2-sol',
            requested_model='gpt-6.2-sol',
            text='Notice the stillness in [Quotation 1, kept on this computer].',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=80, output_tokens=20, total_tokens=100),
        )
    )
    withheld = send_private_chat_message(
        lib,
        chat['id'],
        prompt_with_restricted,
        outgoing_decision='withhold',
    )
    assert withheld['status'] == 'completed'
    # Canary check: restricted source text NEVER reached provider on Turn 1.
    req1_texts = [m.content for m in provider.received_requests[0].messages]
    assert all('Velvet lanterns drift slowly' not in txt for txt in req1_texts)
    assert any('[Quotation 1, kept on this computer]' in txt for txt in req1_texts)
    # Assistant displayed text restores placeholder locally and marks has_restored_withheld=True.
    assert LOCAL_ONLY_QUOTE in withheld['assistant_turn']['content']
    assert withheld['assistant_turn']['has_restored_withheld'] is True
    assert withheld['user_turn']['outgoing_check']['withheld_count'] == 1

    # Turn 2 follow-up: conversation history sent to provider MUST keep placeholder, NEVER restored text!
    follow = send_private_chat_message(lib, chat['id'], 'Say a bit more about dawn imagery.')
    assert follow['status'] == 'completed'
    req2_texts = [m.content for m in provider.received_requests[1].messages]
    assert all('Velvet lanterns drift slowly' not in txt for txt in req2_texts)
    assert any('[Quotation 1, kept on this computer]' in txt for txt in req2_texts)

    # 4. Remove -> removes matched text cleanly; removing everything refuses cleanly without charging.
    chat2 = create_private_chat(lib)
    with pytest.raises(PrivateChatError, match='left nothing to send'):
        send_private_chat_message(lib, chat2['id'], LOCAL_ONLY_QUOTE, outgoing_decision='remove')
    calls_before = len(provider.received_requests)
    removed = send_private_chat_message(
        lib,
        chat2['id'],
        f'Discuss the tone after removing this: {LOCAL_ONLY_QUOTE}',
        outgoing_decision='remove',
    )
    assert removed['status'] == 'completed'
    assert len(provider.received_requests) == calls_before + 1
    assert 'Velvet lanterns drift slowly' not in provider.received_requests[-1].messages[-1].content
    assert removed['user_turn']['outgoing_check']['removed_count'] == 1


def test_budget_pause_provider_errors_and_no_silent_model_substitution(tmp_path: Path) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    chat = create_private_chat(lib)

    # 1. Assistant turned off -> AssistantDisabledError, zero calls.
    with pytest.raises(AssistantDisabledError):
        send_private_chat_message(lib, chat['id'], 'Hello')
    assert provider.calls == []

    # 2. Key + consent enabled, but assistant budget NOT accepted -> AssistantBudgetRequiredError.
    save_provider_key(lib, 'openai', SYNTHETIC_KEY)
    set_assistant_enabled(lib, True, consent_evidence='Test consent')
    with pytest.raises(AssistantBudgetRequiredError):
        send_private_chat_message(lib, chat['id'], 'Hello')
    assert provider.calls == []

    # 3. Budget set to $0 -> AssistantBudgetExceededError before provider call.
    accept_assistant_budget(lib, monthly_usd='0', timezone='UTC', approval_evidence='Zero budget test')
    with pytest.raises(AssistantBudgetExceededError) as exc_info:
        send_private_chat_message(lib, chat['id'], 'Hello')
    assert 'paused' in exc_info.value.user_message.lower()
    assert provider.calls == []

    # Raising limit explicitly unblocks sending.
    raise_assistant_monthly_limit(lib, amount_usd='5', reason='Test raise')

    # 4. Model unavailable -> plain error, suggested alternative, $0 charged, NEVER silently retried!
    provider.available_models = {'gpt-6.2-astra'}
    with pytest.raises(ProviderModelUnavailableError) as unavail:
        send_private_chat_message(lib, chat['id'], 'Check model availability')
    assert unavail.value.suggested_level == 'careful'
    assert unavail.value.suggested_model_id == 'gpt-6.2-astra'
    assert len(provider.calls) == 1
    assert AssistantBudget(lib.state).spent_or_reserved() == Decimal('0')

    # 5. Auth error and rate limit -> reservation released ($0 charged).
    provider.available_models = {'gpt-6.2-sol', 'gpt-6.2-astra'}
    provider.reject_all_keys = True
    with pytest.raises(ProviderAuthError):
        send_private_chat_message(lib, chat['id'], 'Auth test')
    assert AssistantBudget(lib.state).spent_or_reserved() == Decimal('0')
    provider.reject_all_keys = False

    provider.rate_limited = True
    with pytest.raises(ProviderRateLimitError):
        send_private_chat_message(lib, chat['id'], 'Rate limit test')
    assert AssistantBudget(lib.state).spent_or_reserved() == Decimal('0')
    provider.rate_limited = False

    # 6. Timeout -> conservative reservation retained honestly as uncertain cost!
    provider.timeout_on_connect = True
    with pytest.raises(ProviderTimeoutError):
        send_private_chat_message(lib, chat['id'], 'Timeout test')
    meter_after_timeout = AssistantBudget(lib.state).meter()
    assert Decimal(meter_after_timeout['spent_or_reserved_usd']) > 0
    assert meter_after_timeout['uncertain_reservations'] == 1
    provider.timeout_on_connect = False

    # 7. Idempotent request_id replay does not charge twice or call provider twice.
    calls_before = len(provider.calls)
    first_send = send_private_chat_message(lib, chat['id'], 'Replay safe question', request_id='chat_req_idem_1')
    second_send = send_private_chat_message(lib, chat['id'], 'Replay safe question', request_id='chat_req_idem_1')
    assert first_send['assistant_turn']['id'] == second_send['assistant_turn']['id']
    assert len(provider.calls) == calls_before + 1
    with pytest.raises(PrivateChatConflictError):
        send_private_chat_message(lib, chat['id'], 'Different question', request_id='chat_req_idem_1')


def test_streaming_and_stop_cancellation_honest_settlement(tmp_path: Path) -> None:
    lib, _, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)

    # 1. Pre-dispatch cancellation releases reservation ($0) and writes zero turns.
    chat_pre = create_private_chat(lib)
    pre_cancel = threading.Event()
    pre_cancel.set()
    pre_events = list(
        stream_private_chat_message(
            lib,
            chat_pre['id'],
            'Cancelled before dispatch',
            stream=True,
            cancel_event=pre_cancel,
        )
    )
    assert pre_events[-1]['type'] == 'stopped'
    assert pre_events[-1]['dispatched'] is False
    assert AssistantBudget(lib.state).spent_or_reserved() == Decimal('0')
    assert get_private_chat(lib, chat_pre['id'])['turns'] == []

    # 2. Live streaming completion emits chunks in order and settles actual cost.
    streamer = _StreamingFakeProvider(
        chunks=['Alpha ', 'beta ', 'gamma.'],
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
        default_usage=TokenUsage(input_tokens=50, output_tokens=15, total_tokens=65),
    )
    lib._assistant_adapters = {'openai': streamer}
    chat_stream = create_private_chat(lib)
    events = list(stream_private_chat_message(lib, chat_stream['id'], 'Stream this reply', stream=True))
    deltas = [ev['text'] for ev in events if ev['type'] == 'delta']
    assert deltas == ['Alpha ', 'beta ', 'gamma.']
    assert events[-1]['type'] == 'done'
    assert events[-1]['assistant_turn']['content'] == 'Alpha beta gamma.'
    assert events[-1]['assistant_turn']['cost_basis'] == 'actual'

    # 3. Stop mid-stream without provider usage -> persists partial text & retains conservative hold!
    held_streamer = _StreamingFakeProvider(
        chunks=['First chunk. ', 'Second chunk never sent.'],
        hold_after_chunk=0,
        cancel_usage=None,
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
    )
    lib._assistant_adapters = {'openai': held_streamer}
    chat_stop = create_private_chat(lib)
    req_id = 'chat_req_stop_mid_stream'
    received: list[dict[str, Any]] = []

    def _consume() -> None:
        for ev in stream_private_chat_message(
            lib,
            chat_stop['id'],
            'Stop me halfway',
            stream=True,
            request_id=req_id,
        ):
            received.append(ev)

    t = threading.Thread(target=_consume)
    t.start()
    assert held_streamer.chunk_emitted_event.wait(timeout=5.0)
    cancel_res = cancel_chat_request(chat_stop['id'], req_id)
    assert cancel_res['found'] is True
    assert cancel_res['cancelled'] is True
    t.join(timeout=5.0)
    assert not t.is_alive()

    assert received[-1]['type'] == 'stopped'
    assert received[-1]['dispatched'] is True
    assert received[-1]['assistant_turn']['status'] == 'stopped'
    assert received[-1]['assistant_turn']['content'] == 'First chunk. '
    assert received[-1]['assistant_turn']['cost_basis'] == 'uncertain_error'
    assert AssistantBudget(lib.state).meter()['uncertain_reservations'] == 1


def test_http_routes_csrf_outgoing_check_streaming_and_errors(tmp_path: Path) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)
    app = create_app(lib, enable_intake_worker=False)
    client, headers = _csrf_client(app)

    # Read-only GET /api/chat and /api/ui/chat work without mutating disk.
    ws = client.get('/api/chat')
    assert ws.status_code == 200
    assert ws.json()['assistant']['can_chat'] is True
    assert ws.json()['assistant']['instruction_version'] == BASE_INSTRUCTIONS_VERSION
    assert not (lib.state / PRIVATE_CHAT_DB_FILENAME).exists()

    ui_chat = client.get('/api/ui/chat')
    assert ui_chat.status_code == 200
    assert ui_chat.json()['page'] == 'chat'

    # Rejects missing CSRF and wrong content-type.
    assert client.post('/api/chat', headers={'Origin': headers['Origin']}, json={}).status_code == 403
    assert client.post(
        '/api/chat',
        headers={'Origin': headers['Origin'], 'X-CSRF-Token': headers['X-CSRF-Token'], 'Content-Type': 'text/plain'},
        content='{}',
    ).status_code == 415

    # Create, rename, switch level via HTTP.
    created = client.post('/api/chat', headers=headers, json={})
    assert created.status_code == 200
    chat_id = created.json()['id']

    renamed = client.post(f'/api/chat/{chat_id}/rename', headers=headers, json={'title': 'HTTP Study Chat'})
    assert renamed.status_code == 200
    assert renamed.json()['title'] == 'HTTP Study Chat'

    leveled = client.post(f'/api/chat/{chat_id}/level', headers=headers, json={'level': 'careful'})
    assert leveled.status_code == 200
    assert leveled.json()['level'] == 'careful'

    # Rejects raw send_anyway bypass at HTTP boundary.
    bypass = client.post(
        f'/api/chat/{chat_id}/messages',
        headers=headers,
        json={'message': LOCAL_ONLY_QUOTE, 'outgoing_decision': 'send_anyway'},
    )
    assert bypass.status_code == 400
    assert 'withhold' in bypass.json()['error'].lower()

    # Outgoing check prompt via HTTP, then withhold via HTTP.
    prompted = client.post(
        f'/api/chat/{chat_id}/messages',
        headers=headers,
        json={'message': f'Examine this: {LOCAL_ONLY_QUOTE}'},
    )
    assert prompted.status_code == 200
    assert prompted.json()['status'] == 'outgoing_check_required'
    assert prompted.json()['allow_send_anyway'] is False

    sent = client.post(
        f'/api/chat/{chat_id}/messages',
        headers=headers,
        json={'message': f'Examine this: {LOCAL_ONLY_QUOTE}', 'outgoing_decision': 'withhold'},
    )
    assert sent.status_code == 200
    assert sent.json()['status'] == 'completed'
    assert sent.json()['assistant_turn']['model'] == 'gpt-6.2-astra'

    # Streaming NDJSON endpoint returns status -> delta -> done lines cleanly.
    stream_resp = client.post(
        f'/api/chat/{chat_id}/messages/stream',
        headers=headers,
        json={'message': 'Follow-up streaming question'},
    )
    assert stream_resp.status_code == 200
    assert stream_resp.headers['content-type'].startswith('application/x-ndjson')
    lines = [json.loads(line) for line in stream_resp.text.splitlines() if line.strip()]
    event_types = [ev['type'] for ev in lines]
    assert 'delta' in event_types
    assert event_types[-1] == 'done'

    # Delete requires confirmed: true.
    assert client.post(f'/api/chat/{chat_id}/delete', headers=headers, json={'confirmed': False}).status_code == 400
    deleted = client.post(f'/api/chat/{chat_id}/delete', headers=headers, json={'confirmed': True})
    assert deleted.status_code == 200
    assert deleted.json()['deleted_id'] == chat_id
    assert client.get(f'/api/chat/{chat_id}').status_code == 404


def test_outgoing_check_permission_error_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)
    chat = create_private_chat(lib)

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise OSError('Simulated unreadable permissions file')

    monkeypatch.setattr(ai_permissions, 'local_only_work_ids', _boom)
    with pytest.raises(OutgoingCheckPermissionError):
        send_private_chat_message(lib, chat['id'], 'Ordinary question')
    assert provider.calls == []
    assert AssistantBudget(lib.state).spent_or_reserved() == Decimal('0')


def test_stop_while_waiting_on_non_streaming_adapter_settles_once(tmp_path: Path) -> None:
    lib, _, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)

    entered = threading.Event()
    release = threading.Event()

    class _BlockingProvider(_RecordingFakeProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            entered.set()
            release.wait(timeout=5.0)
            return super().complete(request, api_key=api_key)

    blocking = _BlockingProvider(available_models={'gpt-6.2-sol', 'gpt-6.2-astra'})
    lib._assistant_adapters = {'openai': blocking}
    chat = create_private_chat(lib)
    req_id = 'chat_req_stop_blocking'
    result_box: dict[str, Any] = {}

    def _run() -> None:
        result_box['outcome'] = send_private_chat_message(
            lib,
            chat['id'],
            'Hold this reply',
            request_id=req_id,
        )

    worker = threading.Thread(target=_run)
    worker.start()
    assert entered.wait(timeout=5.0)
    cancelled = cancel_chat_request(chat['id'], req_id)
    assert cancelled['cancelled'] is True
    worker.join(timeout=5.0)
    assert not worker.is_alive()
    release.set()

    outcome = result_box['outcome']
    assert outcome['status'] == 'stopped'
    assert outcome['assistant_turn']['status'] == 'stopped'
    assert outcome['assistant_turn']['cost_basis'] == 'uncertain_error'
    # Verify single settlement in ledger with uncertain reservation retained.
    meter = AssistantBudget(lib.state).meter()
    assert meter['requests'] == 1
    assert meter['uncertain_reservations'] == 1


def test_http_model_unavailable_and_budget_pause_error_shapes(tmp_path: Path) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib, monthly_usd='0')
    app = create_app(lib, enable_intake_worker=False)
    client, headers = _csrf_client(app)

    chat_id = client.post('/api/chat', headers=headers, json={}).json()['id']

    # Budget limit pause returns structured 409 with budget_exceeded and meter.
    paused = client.post(
        f'/api/chat/{chat_id}/messages',
        headers=headers,
        json={'message': 'Blocked by budget limit'},
    )
    assert paused.status_code == 409
    body = paused.json()
    assert body['code'] == 'assistant_budget_exceeded'
    assert body['budget']['at_limit'] is True
    assert body['budget_exceeded']['can_raise'] is True

    # Raise budget via API and verify model unavailable returns 424 without silent fallback.
    raised = client.post(
        '/api/assistant/budget/raise',
        headers=headers,
        json={'fields': {'amount_usd': '5', 'reason': 'Resume test'}},
    )
    assert raised.status_code == 200
    provider.available_models = {'gpt-6.2-astra'}
    unavail = client.post(
        f'/api/chat/{chat_id}/messages',
        headers=headers,
        json={'message': 'Try unavailable Everyday model'},
    )
    assert unavail.status_code == 424
    ubody = unavail.json()
    assert ubody['code'] == 'model_unavailable'
    assert ubody['suggested_level'] == 'careful'
    assert ubody['suggested_model_id'] == 'gpt-6.2-astra'
    assert len(provider.calls) == 1


def test_private_chat_works_across_openai_claude_and_gemini_providers(tmp_path: Path) -> None:
    lib, openai_provider, _ = _build_synthetic_library(tmp_path)
    claude_provider = _RecordingFakeProvider(
        provider_id='claude',
        available_models={'claude-sonnet-5-5', 'claude-opus-5-5'},
        default_reply_text='Claude synthetic reply.',
    )
    gemini_provider = _RecordingFakeProvider(
        provider_id='gemini',
        available_models={'gemini-4-hydrogen', 'gemini-4-carbon'},
        default_reply_text='Gemini synthetic reply.',
    )
    lib._assistant_adapters = {
        'openai': openai_provider,
        'claude': claude_provider,
        'gemini': gemini_provider,
    }
    _enable_assistant(lib, monthly_usd='25')

    chat = create_private_chat(lib, title='Multi-provider check')
    # Turn 1 on OpenAI Everyday
    res_oai = send_private_chat_message(lib, chat['id'], 'First question on OpenAI.')
    assert res_oai['assistant_turn']['provider'] == 'openai'
    assert res_oai['assistant_turn']['model'] == 'gpt-6.2-sol'
    assert res_oai['assistant_turn']['instruction_version'] == BASE_INSTRUCTIONS_VERSION

    # Switch to Claude Careful (switching provider disables assistant until re-enabled)
    save_provider_key(lib, 'claude', 'synthetic-claude-key-9876')
    configure_assistant_model(lib, provider='claude', default_level='everyday')
    set_assistant_enabled(lib, True, consent_evidence='Claude synthetic test consent')
    ws_claude = chat_workspace_view(lib)
    careful_claude = next(opt for opt in ws_claude['assistant']['level_options'] if opt['level'] == 'careful')
    assert '2×' in (careful_claude['cost_note'] or '')

    res_claude = send_private_chat_message(lib, chat['id'], 'Second question on Claude.', level='careful')
    assert res_claude['assistant_turn']['provider'] == 'claude'
    assert res_claude['assistant_turn']['model'] == 'claude-opus-5-5'
    assert res_claude['assistant_turn']['level'] == 'careful'
    assert res_claude['assistant_turn']['instruction_version'] == BASE_INSTRUCTIONS_VERSION

    # Switch to Gemini Everyday
    save_provider_key(lib, 'gemini', 'synthetic-gemini-key-5555')
    configure_assistant_model(lib, provider='gemini', default_level='everyday')
    set_assistant_enabled(lib, True, consent_evidence='Gemini synthetic test consent')
    ws_gemini = chat_workspace_view(lib)
    careful_gemini = next(opt for opt in ws_gemini['assistant']['level_options'] if opt['level'] == 'careful')
    assert '2.7×' in (careful_gemini['cost_note'] or '')

    res_gemini = send_private_chat_message(lib, chat['id'], 'Third question on Gemini.', level='everyday')
    assert res_gemini['assistant_turn']['provider'] == 'gemini'
    assert res_gemini['assistant_turn']['model'] == 'gemini-4-hydrogen'
    assert res_gemini['assistant_turn']['level'] == 'everyday'

    # Full chat preserves per-turn provider/model/level/instruction_version honestly.
    loaded = get_private_chat(lib, chat['id'])
    asst_turns = [t for t in loaded['turns'] if t['role'] == 'assistant']
    assert [(t['provider'], t['model'], t['level']) for t in asst_turns] == [
        ('openai', 'gpt-6.2-sol', 'everyday'),
        ('claude', 'claude-opus-5-5', 'careful'),
        ('gemini', 'gemini-4-hydrogen', 'everyday'),
    ]
    assert AssistantBudget(lib.state).meter()['requests'] == 3
