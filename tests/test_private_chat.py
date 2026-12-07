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
import httpx
import pytest

from book_library import ai_permissions, storage_maintenance
from book_library.assistant import chat as chat_module
from book_library.assistant.claude_adapter import ClaudeAdapter
from book_library.assistant.gemini_adapter import GeminiAdapter
from book_library.assistant.openai_adapter import OpenAIAdapter
from book_library.budget import paid_requests_allowed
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
    ChatMessage,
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

    # Verify provider received the library research, suggestion, and citation tool definitions + exact base instructions.
    assert len(provider.received_requests) == 1
    sent_req = provider.received_requests[0]
    assert [t.name for t in sent_req.tools] == [
        'search_library',
        'read_passage',
        'get_book_contents',
        'lookup_scripture_passage',
        'suggest_selection',
        'draft_citation',
    ]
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


def test_history_rechecked_when_source_becomes_local_only_and_placeholders_stay_unique(
    tmp_path: Path,
) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib, monthly_usd='25')
    chat = create_private_chat(lib)

    # Turn 1 quotes an External AI allowed source cleanly (no outgoing prompt).
    turn1_msg = f'Compare this imagery: "{EXTERNAL_QUOTE}"'
    res1 = send_private_chat_message(lib, chat['id'], turn1_msg)
    assert res1['status'] == 'completed'
    assert EXTERNAL_QUOTE in res1['user_turn']['content']

    # Now reclassify that source to Local only before Turn 2!
    ext_work = next(b for b in lib.books() if b['title'] == 'Stone Terrace Sketches')
    lib.set_ai_permission(
        ext_work['id'],
        permission='local_only',
        origin='user_choice',
        reason='Switched to Local only after turn 1',
    )

    # Turn 2 sends an unrelated message -> history re-check MUST catch Turn 1 and prompt!
    calls_before = len(provider.calls)
    res2_prompt = send_private_chat_message(lib, chat['id'], 'Summarize our discussion.')
    assert res2_prompt['status'] == 'outgoing_check_required'
    assert res2_prompt['allow_send_anyway'] is False
    assert res2_prompt['outgoing_check']['match_count'] == 1
    assert res2_prompt['outgoing_check']['matches'][0]['match_id'].startswith('hist_0_')
    assert len(provider.calls) == calls_before

    # Confirm withhold -> outbound history uses [Quotation 1, ...], local Turn 1 stays intact.
    res2_sent = send_private_chat_message(
        lib,
        chat['id'],
        'Summarize our discussion.',
        outgoing_decision='withhold',
    )
    assert res2_sent['status'] == 'completed'
    sent_turn2_msgs = [m.content for m in provider.received_requests[-1].messages]
    assert all(EXTERNAL_QUOTE not in txt for txt in sent_turn2_msgs)
    assert any('[Quotation 1, kept on this computer]' in txt for txt in sent_turn2_msgs)

    # Turn 3 withholds a DIFFERENT Local only quote -> gets conversation-unique [Quotation 2, ...],
    # preserves local user wording on Withhold, and restores BOTH [Quotation 1] and [Quotation 2] accurately!
    provider.queue_response(
        CompletionResponse(
            provider='openai',
            model='gpt-6.2-sol',
            requested_model='gpt-6.2-sol',
            text='Link [Quotation 1, kept on this computer] with [Quotation 2, kept on this computer].',
            finish_reason='stop',
            usage=TokenUsage(input_tokens=110, output_tokens=30, total_tokens=140),
        )
    )
    turn3_msg = f'Now consider "{LOCAL_ONLY_QUOTE}" alongside the earlier quote.'
    res3 = send_private_chat_message(lib, chat['id'], turn3_msg, outgoing_decision='withhold')
    assert res3['status'] == 'completed'
    sent_turn3_msgs = [m.content for m in provider.received_requests[-1].messages]
    assert all(LOCAL_ONLY_QUOTE not in txt for txt in sent_turn3_msgs)
    assert all(EXTERNAL_QUOTE not in txt for txt in sent_turn3_msgs)
    assert any('[Quotation 2, kept on this computer]' in txt for txt in sent_turn3_msgs)
    # Local user turn preserves withheld wording verbatim (whereas Remove omits it).
    assert LOCAL_ONLY_QUOTE in res3['user_turn']['content']
    # Assistant local display restores BOTH placeholders to their distinct original quotes!
    assert EXTERNAL_QUOTE in res3['assistant_turn']['content']
    assert LOCAL_ONLY_QUOTE in res3['assistant_turn']['content']
    assert res3['assistant_turn']['has_restored_withheld'] is True

    # Turn 1 local transcript remained intact despite provider_content sanitization.
    loaded = get_private_chat(lib, chat['id'])
    assert EXTERNAL_QUOTE in loaded['turns'][0]['content']

    # Turn 4 choosing Remove omits matched text from local user turn as well as provider text.
    turn4_msg = f'Focus on the ending without "{LOCAL_ONLY_QUOTE}" please.'
    res4 = send_private_chat_message(lib, chat['id'], turn4_msg, outgoing_decision='remove')
    assert res4['status'] == 'completed'
    assert LOCAL_ONLY_QUOTE not in res4['user_turn']['content']
    assert 'Focus on the ending' in res4['user_turn']['content']


def test_stop_during_preflight_cancels_before_reservation_and_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)
    chat = create_private_chat(lib)
    req_id = 'chat_req_stop_preflight'

    entered_check = threading.Event()
    release_check = threading.Event()
    from book_library import outgoing_check as og_mod

    orig_check = og_mod.check_outgoing_text

    def _slow_check(*args: Any, **kwargs: Any) -> dict[str, Any]:
        entered_check.set()
        release_check.wait(timeout=5.0)
        return orig_check(*args, **kwargs)

    monkeypatch.setattr(og_mod, 'check_outgoing_text', _slow_check)
    result_box: dict[str, Any] = {}

    def _run() -> None:
        result_box['outcome'] = send_private_chat_message(
            lib,
            chat['id'],
            'Stop me during preflight.',
            request_id=req_id,
        )

    worker = threading.Thread(target=_run)
    worker.start()
    assert entered_check.wait(timeout=5.0)
    # Active request MUST already be registered during preflight!
    cancel_res = cancel_chat_request(chat['id'], req_id)
    assert cancel_res['found'] is True
    assert cancel_res['cancelled'] is True
    release_check.set()
    worker.join(timeout=5.0)
    assert not worker.is_alive()

    outcome = result_box['outcome']
    assert outcome['status'] == 'stopped'
    assert outcome['assistant_turn'] is None
    assert provider.calls == []
    assert AssistantBudget(lib.state).spent_or_reserved() == Decimal('0')
    assert chat['id'] not in chat_module._ACTIVE_BY_CHAT


def test_streaming_endpoint_preserves_paid_requests_disabled_contextvar(tmp_path: Path) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)
    app = create_app(lib, enable_intake_worker=False)
    client, headers = _csrf_client(app)
    chat_id = client.post('/api/chat', headers=headers, json={}).json()['id']

    with paid_requests_allowed(False):
        resp = client.post(
            f'/api/chat/{chat_id}/messages/stream',
            headers=headers,
            json={'message': 'Must be blocked under no-paid context'},
        )
    assert resp.status_code == 200
    events = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    error_events = [ev for ev in events if ev.get('type') == 'error']
    assert len(error_events) == 1
    assert error_events[0]['code'] == 'paid_requests_disabled'
    assert error_events[0]['status_code'] == 409
    assert provider.calls == []
    assert AssistantBudget(lib.state).spent_or_reserved() == Decimal('0')


def test_busy_ownership_held_until_persist_commits_and_level_not_overwritten(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)
    chat = create_private_chat(lib, level='everyday')

    entered_persist = threading.Event()
    release_persist = threading.Event()
    orig_persist = chat_module._persist_exchange

    def _holding_persist(*args: Any, **kwargs: Any) -> Any:
        entered_persist.set()
        release_persist.wait(timeout=5.0)
        return orig_persist(*args, **kwargs)

    monkeypatch.setattr(chat_module, '_persist_exchange', _holding_persist)
    result_box: dict[str, Any] = {}

    def _run() -> None:
        result_box['outcome'] = send_private_chat_message(
            lib,
            chat['id'],
            'Hold inside persist after budget settlement.',
        )

    worker = threading.Thread(target=_run)
    worker.start()
    assert entered_persist.wait(timeout=5.0)

    # Budget is already settled, yet chat MUST still be busy until _persist_exchange commits!
    with pytest.raises(PrivateChatConflictError):
        delete_private_chat(lib, chat['id'], confirmed=True)
    with pytest.raises(PrivateChatConflictError):
        send_private_chat_message(lib, chat['id'], 'Concurrent turn should conflict')

    # Switching chat level concurrently MUST NOT be overwritten when earlier Everyday turn commits!
    set_private_chat_level(lib, chat['id'], 'careful')

    release_persist.set()
    worker.join(timeout=5.0)
    assert not worker.is_alive()

    outcome = result_box['outcome']
    assert outcome['status'] == 'completed'
    assert outcome['assistant_turn']['level'] == 'everyday'
    reloaded = get_private_chat(lib, chat['id'])
    assert reloaded['level'] == 'careful'


def test_idempotent_replay_preserves_stopped_status(tmp_path: Path) -> None:
    lib, _, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)

    entered = threading.Event()
    release = threading.Event()

    class _SlowAdapter(_RecordingFakeProvider):
        def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
            entered.set()
            release.wait(timeout=5.0)
            return super().complete(request, api_key=api_key)

    slow = _SlowAdapter(available_models={'gpt-6.2-sol'})
    lib._assistant_adapters = {'openai': slow}
    chat = create_private_chat(lib)
    req_id = 'chat_req_stopped_replay'
    box: dict[str, Any] = {}

    def _run() -> None:
        box['first'] = send_private_chat_message(lib, chat['id'], 'Stop then replay', request_id=req_id)

    t = threading.Thread(target=_run)
    t.start()
    assert entered.wait(timeout=5.0)
    cancel_chat_request(chat['id'], req_id)
    t.join(timeout=5.0)
    release.set()
    assert box['first']['status'] == 'stopped'

    # Replaying the exact same request_id MUST preserve stopped status (never flip to completed/done)!
    replayed_events = list(
        stream_private_chat_message(lib, chat['id'], 'Stop then replay', request_id=req_id, stream=True)
    )
    assert len(replayed_events) == 1
    assert replayed_events[0]['type'] == 'stopped'
    assert replayed_events[0]['replayed'] is True
    assert replayed_events[0]['assistant_turn']['status'] == 'stopped'

    replayed_sync = send_private_chat_message(lib, chat['id'], 'Stop then replay', request_id=req_id)
    assert replayed_sync['status'] == 'stopped'
    assert replayed_sync['assistant_turn']['status'] == 'stopped'


def test_overlapping_local_only_additional_sources_preserved(tmp_path: Path) -> None:
    lib, _, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)
    # Add a second Local only book containing the exact same quotation.
    second_doc = docx(
        lib.root / 'Second Canal' / 'Anthology.docx',
        [
            ('Heading1', 'Publication'),
            'Second Canal Anthology',
            'Clara Reed',
            'Harbor Press, 2026',
            ('Heading1', 'Second Essay'),
            f'Reprint note: {LOCAL_ONLY_QUOTE}',
        ],
    )
    catalog_path = lib.root / '.catalog' / 'library.json'
    catalog_data = json.loads(catalog_path.read_text(encoding='utf-8'))
    catalog_data['books'].append(
        {
            'title': 'Second Canal Anthology',
            'author': 'Clara Reed',
            'folder': str(second_doc.parent),
            'files': [{'path': str(second_doc), 'name': second_doc.name, 'format': 'docx'}],
        }
    )
    catalog_path.write_text(json.dumps(catalog_data), encoding='utf-8')
    lib.sync(semantic=False)
    second_work = next(b for b in lib.books() if b['title'] == 'Second Canal Anthology')
    lib.set_ai_permission(
        second_work['id'],
        permission='local_only',
        origin='institutional_license',
        reason='Second licensed anthology',
    )

    chat = create_private_chat(lib)
    msg = f'Examine this shared quote: "{LOCAL_ONLY_QUOTE}"'
    prompted = send_private_chat_message(lib, chat['id'], msg)
    assert prompted['status'] == 'outgoing_check_required'
    match0 = prompted['outgoing_check']['matches'][0]
    all_prompt_titles = {match0['source']['work_title']} | {
        extra['source']['work_title'] for extra in match0.get('additional_sources', [])
    }
    assert all_prompt_titles == {'Northern Canal Chronicles', 'Second Canal Anthology'}

    sent = send_private_chat_message(lib, chat['id'], msg, outgoing_decision='withhold')
    assert sent['status'] == 'completed'
    audit_titles = {s['work_title'] for s in sent['user_turn']['outgoing_check']['sources']}
    assert audit_titles == {'Northern Canal Chronicles', 'Second Canal Anthology'}


def test_real_sse_stream_complete_across_openai_claude_and_gemini_and_cancellation(
    tmp_path: Path,
) -> None:
    lib, _, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib, monthly_usd='25')

    # 1. OpenAI Responses API SSE fixture
    openai_sse = (
        'event: response.created\n'
        'data: {"type":"response.created","response":{"model":"gpt-6.2-sol-2026-12"}}\n\n'
        'event: response.output_text.delta\n'
        'data: {"type":"response.output_text.delta","delta":"OpenAI live "}\n\n'
        'event: response.output_text.delta\n'
        'data: {"type":"response.output_text.delta","delta":"SSE reply."}\n\n'
        'event: response.completed\n'
        'data: {"type":"response.completed","response":{"model":"gpt-6.2-sol-2026-12","status":"completed",'
        '"usage":{"input_tokens":50,"output_tokens":20,"total_tokens":70,"input_tokens_details":{"cached_tokens":0},'
        '"output_tokens_details":{"reasoning_tokens":0}}}}\n\n'
    ).encode('utf-8')
    openai_adapter = OpenAIAdapter(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=openai_sse)
        )
    )
    oai_deltas: list[str] = []
    oai_resp = openai_adapter.stream_complete(
        CompletionRequest(model='gpt-6.2-sol', messages=(ChatMessage(role='user', content='Hi'),)),
        api_key='synthetic-oai-key',
        on_delta=oai_deltas.append,
    )
    assert oai_deltas == ['OpenAI live ', 'SSE reply.']
    assert oai_resp.text == 'OpenAI live SSE reply.'
    assert oai_resp.usage.complete is True
    assert oai_resp.usage.input_tokens == 50 and oai_resp.usage.output_tokens == 20

    # 2. Claude Messages API SSE fixture (including message_start + message_delta usage merge)
    claude_sse = (
        'event: message_start\n'
        'data: {"type":"message_start","message":{"model":"claude-sonnet-5-5-20261001",'
        '"usage":{"input_tokens":60,"cache_creation_input_tokens":0,"cache_read_input_tokens":0}}}\n\n'
        'event: content_block_delta\n'
        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Claude live "}}\n\n'
        'event: content_block_delta\n'
        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"SSE reply."}}\n\n'
        'event: message_delta\n'
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":25}}\n\n'
        'event: message_stop\n'
        'data: {"type":"message_stop"}\n\n'
    ).encode('utf-8')
    claude_adapter = ClaudeAdapter(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=claude_sse)
        )
    )
    claude_deltas: list[str] = []
    claude_resp = claude_adapter.stream_complete(
        CompletionRequest(model='claude-sonnet-5-5', messages=(ChatMessage(role='user', content='Hi'),)),
        api_key='synthetic-claude-key',
        on_delta=claude_deltas.append,
    )
    assert claude_deltas == ['Claude live ', 'SSE reply.']
    assert claude_resp.text == 'Claude live SSE reply.'
    assert claude_resp.usage.complete is True
    assert claude_resp.usage.input_tokens == 60 and claude_resp.usage.output_tokens == 25

    # 3. Gemini streamGenerateContent?alt=sse fixture
    gemini_sse = (
        'data: {"modelVersion":"gemini-4-hydrogen-001","candidates":[{"content":{"parts":[{"text":"Gemini live "}]}}]}\n\n'
        'data: {"modelVersion":"gemini-4-hydrogen-001","candidates":[{"content":{"parts":[{"text":"SSE reply."}]},"finishReason":"STOP"}],'
        '"usageMetadata":{"promptTokenCount":40,"candidatesTokenCount":15,"totalTokenCount":55}}\n\n'
    ).encode('utf-8')
    gemini_adapter = GeminiAdapter(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=gemini_sse)
        )
    )
    gemini_deltas: list[str] = []
    gemini_resp = gemini_adapter.stream_complete(
        CompletionRequest(model='gemini-4-hydrogen', messages=(ChatMessage(role='user', content='Hi'),)),
        api_key='synthetic-gemini-key',
        on_delta=gemini_deltas.append,
    )
    assert gemini_deltas == ['Gemini live ', 'SSE reply.']
    assert gemini_resp.text == 'Gemini live SSE reply.'
    assert gemini_resp.usage.complete is True
    assert gemini_resp.usage.input_tokens == 40 and gemini_resp.usage.output_tokens == 15

    # 4. Mid-stream cancel_event on OpenAI SSE raises ChatRequestCancelledError with partial text
    #    and settles honestly as conservative hold through stream_private_chat_message!
    cancel_evt = threading.Event()
    hook_called = [False]

    def _cancelling_delta(chunk: str) -> None:
        if chunk == 'OpenAI live ':
            cancel_evt.set()

    with pytest.raises(ChatRequestCancelledError) as exc_info:
        openai_adapter.stream_complete(
            CompletionRequest(model='gpt-6.2-sol', messages=(ChatMessage(role='user', content='Hi'),)),
            api_key='synthetic-oai-key',
            on_delta=_cancelling_delta,
            cancel_event=cancel_evt,
            register_close_hook=lambda fn: hook_called.__setitem__(0, callable(fn)),
        )
    assert hook_called[0] is True
    assert exc_info.value.dispatched is True
    assert exc_info.value.partial_text == 'OpenAI live '
    assert exc_info.value.usage is None

    # End-to-end streaming via real OpenAIAdapter + MockTransport settles actual usage!
    lib._assistant_adapters = {'openai': openai_adapter}
    chat = create_private_chat(lib)
    events = list(stream_private_chat_message(lib, chat['id'], 'Stream over real SSE adapter', stream=True))
    deltas = [ev['text'] for ev in events if ev.get('type') == 'delta']
    assert deltas == ['OpenAI live ', 'SSE reply.']
    done_ev = next(ev for ev in events if ev.get('type') == 'done')
    assert done_ev['assistant_turn']['content'] == 'OpenAI live SSE reply.'
    assert done_ev['assistant_turn']['cost_basis'] == 'actual'


def test_failed_request_retry_handles_released_and_uncertain_ledger_outcomes(tmp_path: Path) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib, monthly_usd='25')
    chat = create_private_chat(lib)

    # 1. Confirmed non-billed error (auth rejection -> released_rejected) lets same request_id retry cleanly.
    provider.reject_all_keys = True
    with pytest.raises(ProviderAuthError):
        send_private_chat_message(lib, chat['id'], 'Retry after auth fix', request_id='chat_req_retry_rel')
    provider.reject_all_keys = False
    retried_ok = send_private_chat_message(lib, chat['id'], 'Retry after auth fix', request_id='chat_req_retry_rel')
    assert retried_ok['status'] == 'completed'

    # 2. Uncertain timeout retains conservative hold; reusing the SAME request_id surfaces explicit
    #    previous_attempt_uncertain conflict (never cryptic 400 "already been reserved"), and a fresh request_id succeeds!
    provider.timeout_on_connect = True
    with pytest.raises(ProviderTimeoutError):
        send_private_chat_message(lib, chat['id'], 'Retry after timeout', request_id='chat_req_retry_unc')
    provider.timeout_on_connect = False
    with pytest.raises(PrivateChatConflictError) as exc_info:
        send_private_chat_message(lib, chat['id'], 'Retry after timeout', request_id='chat_req_retry_unc')
    assert exc_info.value.code == 'previous_attempt_uncertain'

    fresh_ok = send_private_chat_message(lib, chat['id'], 'Retry after timeout', request_id='chat_req_retry_fresh')
    assert fresh_ok['status'] == 'completed'


def test_partial_match_decisions_omitting_history_match_fails_closed_without_erasing_history(
    tmp_path: Path,
) -> None:
    lib, provider, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib, monthly_usd='25')
    chat = create_private_chat(lib)

    # Turn 1 quotes External book cleanly.
    turn1_msg = f'Opening line: "{EXTERNAL_QUOTE}"'
    res1 = send_private_chat_message(lib, chat['id'], turn1_msg)
    assert res1['status'] == 'completed'

    # Reclassify Stone Terrace Sketches to Local only before Turn 2.
    ext_work = next(b for b in lib.books() if b['title'] == 'Stone Terrace Sketches')
    lib.set_ai_permission(
        ext_work['id'],
        permission='local_only',
        origin='user_choice',
        reason='Now local only',
    )

    # Turn 2 also contains a Local only quote. Prompt returns BOTH hist_0_... and new-message match!
    turn2_msg = f'Second line: "{LOCAL_ONLY_QUOTE}"'
    prompt = send_private_chat_message(lib, chat['id'], turn2_msg)
    assert prompt['status'] == 'outgoing_check_required'
    matches = prompt['outgoing_check']['matches']
    hist_match = next(m for m in matches if m['match_id'].startswith('hist_0_'))
    new_match = next(m for m in matches if not m['match_id'].startswith('hist_0_'))
    assert hist_match and new_match

    # Supplying match_decisions for ONLY new_match MUST raise OutgoingCheckBypassProhibitedError
    # and MUST NOT modify Turn 1's provider_content or call provider!
    calls_before = len(provider.calls)
    with pytest.raises(OutgoingCheckBypassProhibitedError):
        send_private_chat_message(
            lib,
            chat['id'],
            turn2_msg,
            match_decisions={new_match['match_id']: 'withhold'},
        )
    assert len(provider.calls) == calls_before
    with open_sqlite(lib.state / PRIVATE_CHAT_DB_FILENAME) as conn:
        row = conn.execute(
            "SELECT provider_content FROM chat_turns WHERE chat_id = ? AND role = 'user' ORDER BY turn_index ASC LIMIT 1",
            (chat['id'],),
        ).fetchone()
        assert row is not None
        assert EXTERNAL_QUOTE in str(row[0])


def test_overlapping_send_conflicts_before_loading_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, _, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib)
    chat = create_private_chat(lib)

    entered_load = threading.Event()
    release_load = threading.Event()
    load_calls = [0]
    orig_load = chat_module._load_provider_history

    def _holding_load(*args: Any, **kwargs: Any) -> Any:
        load_calls[0] += 1
        if load_calls[0] == 1:
            entered_load.set()
            release_load.wait(timeout=5.0)
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(chat_module, '_load_provider_history', _holding_load)
    box: dict[str, Any] = {}

    def _run_first() -> None:
        box['first'] = send_private_chat_message(lib, chat['id'], 'First concurrent turn')

    t = threading.Thread(target=_run_first)
    t.start()
    assert entered_load.wait(timeout=5.0)

    # Second overlapping send MUST conflict immediately BEFORE calling _load_provider_history!
    with pytest.raises(PrivateChatConflictError):
        send_private_chat_message(lib, chat['id'], 'Second overlapping turn')
    assert load_calls[0] == 1

    release_load.set()
    t.join(timeout=5.0)
    assert box['first']['status'] == 'completed'


def test_stop_unblocks_streaming_request_waiting_before_response_headers(tmp_path: Path) -> None:
    import time

    lib, _, _ = _build_synthetic_library(tmp_path)
    _enable_assistant(lib, monthly_usd='25')
    chat = create_private_chat(lib)

    entered_transport = threading.Event()
    release_transport = threading.Event()

    def _stalling_before_headers(request: httpx.Request) -> httpx.Response:
        del request
        entered_transport.set()
        release_transport.wait(timeout=10.0)
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=b'')

    stalling_adapter = OpenAIAdapter(transport=httpx.MockTransport(_stalling_before_headers))
    lib._assistant_adapters = {'openai': stalling_adapter}

    req_id = 'chat_req_stop_pre_headers'
    events_box: list[dict[str, Any]] = []

    def _run_stream() -> None:
        events_box.extend(
            stream_private_chat_message(
                lib,
                chat['id'],
                'Stall before response headers',
                stream=True,
                request_id=req_id,
            )
        )

    worker = threading.Thread(target=_run_stream)
    worker.start()
    assert entered_transport.wait(timeout=5.0)

    t0 = time.monotonic()
    cancelled = cancel_chat_request(chat['id'], req_id)
    assert cancelled['found'] is True and cancelled['cancelled'] is True
    worker.join(timeout=2.5)
    elapsed = time.monotonic() - t0
    release_transport.set()

    assert not worker.is_alive(), 'Stop must not hang waiting for response headers'
    assert elapsed < 2.0
    stopped_ev = next(ev for ev in events_box if ev.get('type') == 'stopped')
    assert stopped_ev['dispatched'] is True
    assert stopped_ev['assistant_turn']['status'] == 'stopped'
    assert AssistantBudget(lib.state).meter()['uncertain_reservations'] == 1
