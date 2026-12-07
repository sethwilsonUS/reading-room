"""Durable private chat storage and end-to-end private assistant conversation orchestration.

Invariants (ADRs 0017, 0018, 0019):
- Private chats live in private library state (``.library/assistant-chats.sqlite3``,
  mode 0o600, leaf-locked via ``.library/assistant-chats.lock``, ``O_NOFOLLOW``,
  ``open_sqlite`` only, ``PRAGMA journal_mode=DELETE; synchronous=FULL``).
- Private chats survive exact/semantic rebuilds, storage compaction, and backups,
  are never committed or exported publicly, and belong to zero courses, zero
  projects, and zero project work records.
- Every outgoing user message passes ``outgoing_check`` before any budget
  reservation or provider call. Matched Local only text requires explicit
  ``withhold`` or ``remove`` — never ``send anyway``.
- Conversation history sent to providers always uses ``provider_content``
  (placeholders intact, never locally restored Local only quotations).
- Every turn stores ``provider``, ``model``, ``requested_model``, ``level``,
  and ``instruction_version`` (matching ``docs/assistant-instructions.md``).
- Every billable turn checks explicit consent, reserves conservatively against
  ``AssistantBudget``, calls the configured provider without silent model
  substitution, and settles honestly (including on Stop/cancellation).
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
import contextvars
from dataclasses import dataclass, field
from decimal import Decimal
import errno
import fcntl
import hashlib
import inspect
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import stat
import threading
import time
from typing import Any, Literal

from ..ai_policy import (
    PolicyConfigurationError,
    _safe_os_error,
    assert_ordinary_path,
    reject_json_constant,
    validate_json_depth,
)
from ..budget import PaidRequestsDisabledError, require_paid_requests_allowed
from ..storage import fsync_dir, now, open_sqlite, stable, uid, writer
from .budget import (
    AssistantBudget,
    AssistantBudgetExceededError,
    AssistantBudgetReservation,
    AssistantBudgetSettlement,
    ResolvedRequestPricing,
    _is_confirmed_non_billed_provider_error,
    _read_ledger_events,
    assistant_budget_meter,
    resolve_request_pricing,
    unavailable_assistant_budget_meter,
    validate_sendable_completion_request,
)
from .catalog import (
    LEVELS,
    careful_cost_note_for_provider,
    get_curated_model,
    get_provider_info,
    load_catalog,
)
from .instructions import (
    BASE_INSTRUCTIONS_DOC_PATH,
    BASE_INSTRUCTIONS_TEXT,
    BASE_INSTRUCTIONS_VERSION,
)
from .keychain import KeychainBackend, KeychainError, resolve_provider_credential
from .provider import (
    AssistantBudgetRequiredError,
    AssistantDisabledError,
    ChatMessage,
    ChatRequestCancelledError,
    CompletionRequest,
    CompletionResponse,
    ProviderAdapter,
    ProviderAuthError,
    ProviderContextTooLongError,
    ProviderError,
    ProviderModelUnavailableError,
    ProviderNetworkError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    TokenUsage,
)
from .settings import (
    _resolve_adapter,
    _resolve_keychain,
    active_model_selection,
    read_assistant_config,
    require_assistant_allowed,
)

PRIVATE_CHAT_DB_FILENAME = 'assistant-chats.sqlite3'
PRIVATE_CHAT_LOCK_FILENAME = 'assistant-chats.lock'
PRIVATE_CHAT_JOURNAL_DIRNAME = 'assistant-private-chat-journal'
DEFAULT_PRIVATE_CHAT_TITLE = 'New private chat'
MAX_CHAT_TITLE_CHARS = 200
MAX_CHAT_MESSAGE_CHARS = 100_000
MAX_HISTORY_TURNS_FOR_PROVIDER = 60

_CHAT_ID_RE = re.compile(r'^chat_[0-9a-f]{20}$')
_CONTINUATION_ID_RE = re.compile(r'^cont_[0-9a-f]{20}$')
_SUGGESTION_ID_RE = re.compile(r'^sugs_[0-9a-f]{20}$')
_SAFE_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,160}$')
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)

ChatLevel = Literal['everyday', 'careful', 'custom']
ChatTurnRole = Literal['user', 'assistant']
ChatTurnStatus = Literal['completed', 'stopped', 'failed', 'interrupted', 'error']
ContinueAction = Literal['continue', 'finish_now', 'stop']

_SCHEMA_SQL = '''
PRAGMA journal_mode=DELETE;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS chats(
    id TEXT PRIMARY KEY,
    home_kind TEXT NOT NULL DEFAULT 'private',
    origin_home_kind TEXT,
    project_id TEXT,
    course_id TEXT,
    linked_from_course_id TEXT,
    linked_at TEXT,
    link_entry_id TEXT,
    linked_started_project INTEGER NOT NULL DEFAULT 0,
    created_with_work_record INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    title_custom INTEGER NOT NULL DEFAULT 0,
    level TEXT NOT NULL DEFAULT 'everyday',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chats_updated_idx ON chats(updated_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS chat_turns(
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
    parent_turn_id TEXT,
    replaces_turn_id TEXT,
    regenerates_turn_id TEXT,
    reply_received INTEGER NOT NULL DEFAULT 1,
    status_reason TEXT,
    work_record_entry_id TEXT,
    work_record_seq INTEGER,
    work_record_recorded INTEGER NOT NULL DEFAULT 0,
    linked_after_the_fact INTEGER NOT NULL DEFAULT 0,
    linked_at TEXT,
    link_entry_id TEXT,
    policy_declines_json TEXT,
    tool_calls_json TEXT,
    passage_pointers_json TEXT,
    citation_drafts_json TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(chat_id, turn_index)
);
CREATE INDEX IF NOT EXISTS chat_turns_chat_idx ON chat_turns(chat_id, turn_index);
CREATE INDEX IF NOT EXISTS chat_turns_request_idx ON chat_turns(request_id);
CREATE TABLE IF NOT EXISTS chat_continuations(
    id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL UNIQUE REFERENCES chats(id) ON DELETE CASCADE,
    home_kind TEXT NOT NULL,
    project_id TEXT,
    request_id TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    user_turn_id TEXT,
    parent_turn_id TEXT,
    regenerates_turn_id TEXT,
    user_content TEXT NOT NULL,
    user_provider_content TEXT NOT NULL,
    user_outgoing_check_json TEXT,
    user_restore_map_json TEXT,
    history_provider_updates_json TEXT,
    user_created_at TEXT NOT NULL,
    provider TEXT NOT NULL,
    requested_model TEXT NOT NULL,
    reported_model TEXT NOT NULL,
    level TEXT NOT NULL,
    instruction_version TEXT NOT NULL,
    state_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_continuations_chat_idx ON chat_continuations(chat_id);
CREATE TABLE IF NOT EXISTS chat_continue_receipts(
    continuation_id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    request_id TEXT NOT NULL,
    action TEXT NOT NULL,
    outcome_type TEXT NOT NULL,
    next_continuation_id TEXT,
    user_turn_id TEXT,
    assistant_turn_id TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_continue_receipts_chat_req_idx ON chat_continue_receipts(chat_id, request_id);
CREATE TABLE IF NOT EXISTS chat_selection_suggestions(
    id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    turn_id TEXT NOT NULL REFERENCES chat_turns(id) ON DELETE CASCADE,
    home_kind TEXT NOT NULL,
    project_id TEXT,
    work_id TEXT NOT NULL,
    unit_id TEXT NOT NULL,
    passage_id TEXT,
    source_ranges_json TEXT NOT NULL,
    block_count INTEGER NOT NULL DEFAULT 1,
    char_count INTEGER NOT NULL DEFAULT 0,
    pointer_handle TEXT,
    pointer_only INTEGER NOT NULL DEFAULT 1,
    source_permission TEXT NOT NULL DEFAULT 'local_only',
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    selection_id TEXT,
    receipt_id TEXT,
    dismiss_reason TEXT,
    suggested_by_provider TEXT NOT NULL DEFAULT '',
    suggested_by_model TEXT NOT NULL DEFAULT '',
    suggestion_work_record_entry_id TEXT,
    suggestion_work_record_seq INTEGER,
    decision_work_record_entry_id TEXT,
    decision_work_record_seq INTEGER,
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS chat_selection_suggestions_turn_idx ON chat_selection_suggestions(chat_id, turn_id, created_at);
CREATE INDEX IF NOT EXISTS chat_selection_suggestions_project_idx ON chat_selection_suggestions(project_id, status);
CREATE TABLE IF NOT EXISTS chat_project_links(
    id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    source_home_kind TEXT NOT NULL,
    source_course_id TEXT,
    linked_at TEXT NOT NULL,
    started_project_from_chat INTEGER NOT NULL DEFAULT 0,
    work_record_recorded INTEGER NOT NULL DEFAULT 0,
    link_entry_id TEXT,
    link_entry_seq INTEGER,
    linked_turn_count INTEGER NOT NULL DEFAULT 0,
    request_id TEXT,
    UNIQUE(chat_id, project_id)
);
CREATE INDEX IF NOT EXISTS chat_project_links_project_idx ON chat_project_links(project_id, linked_at DESC);
'''


class PrivateChatError(ValueError):
    """Base validation or state error for private assistant chats."""


class PrivateChatNotFoundError(LookupError):
    """Raised when a referenced private chat does not exist."""


class PrivateChatConflictError(RuntimeError):
    """Raised when a concurrent or conflicting request collides with chat state."""

    def __init__(self, message: str, *, code: str = 'chat_conflict') -> None:
        super().__init__(message)
        self.code = code


class PrivateChatStorageError(RuntimeError):
    """Raised when the private chat SQLite store cannot be safely opened or updated."""

    code = 'chat_storage_error'


@dataclass
class _ActiveChatRequest:
    request_id: str
    chat_id: str
    project_id: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    settlement_lock: threading.Lock = field(default_factory=threading.Lock)
    dispatched: bool = False
    reservation_settled: bool = False
    settled_reservation_ids: set[str] = field(default_factory=set)
    completed: bool = False
    close_hooks: list[Callable[[], None]] = field(default_factory=list)
    lease_fds: list[int] = field(default_factory=list)

    def add_close_hook(self, hook: Callable[[], None]) -> None:
        with self.settlement_lock:
            self.close_hooks.append(hook)
            already_cancelled = self.cancel_event.is_set()
        if already_cancelled:
            try:
                hook()
            except Exception:
                pass

    def cancel(self) -> None:
        self.cancel_event.set()
        with self.settlement_lock:
            hooks = list(self.close_hooks)
        for hook in hooks:
            try:
                hook()
            except Exception:
                pass


_ACTIVE_LOCK = threading.Lock()
_ACTIVE_BY_REQUEST: dict[str, _ActiveChatRequest] = {}
_ACTIVE_BY_CHAT: dict[str, str] = {}


_LEASE_DIR_NAME = 'assistant-chat-leases'


def _lease_filename(kind: str, entity_id: str) -> str:
    digest = hashlib.sha256(entity_id.encode('utf-8')).hexdigest()[:24]
    return f'{kind}_{digest}.lease'


def _open_chat_lease_fd(state_dir: Path, filename: str, *, create: bool) -> int | None:
    """Open a symlink-safe 0o600 lease file under ``.library/assistant-chat-leases/``."""
    if not _assert_safe_ancestors_and_state_dir(state_dir, create=create):
        return None
    lease_dir = state_dir / _LEASE_DIR_NAME
    if create:
        try:
            st = os.lstat(lease_dir)
        except FileNotFoundError:
            os.mkdir(lease_dir, 0o700)
            fsync_dir(state_dir)
        except OSError as exc:
            raise PrivateChatStorageError(
                f'Project chat active-lease directory could not be inspected: {_safe_os_error(exc)}'
            ) from None
        else:
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise PrivateChatStorageError(
                    'Project chat active-lease directory must be an ordinary directory, not a symlink.'
                )
    else:
        try:
            st = os.lstat(lease_dir)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise PrivateChatStorageError(
                f'Project chat active-lease directory could not be inspected: {_safe_os_error(exc)}'
            ) from None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise PrivateChatStorageError(
                'Project chat active-lease directory must be an ordinary directory, not a symlink.'
            )

    lease_path = lease_dir / filename
    flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(lease_path, flags, 0o600)
    except FileNotFoundError:
        if not create:
            return None
        raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, 'EMLINK', -1)):
            raise PrivateChatStorageError(
                'Project chat active-lease file must be an ordinary file, not a symlink.'
            ) from None
        raise PrivateChatStorageError(
            f'Project chat active-lease file could not be opened: {_safe_os_error(exc)}'
        ) from None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise PrivateChatStorageError(
                'Project chat active-lease file must be an ordinary regular file.'
            )
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return fd


def _release_lease_fds(fds: list[int]) -> None:
    while fds:
        fd = fds.pop()
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def _probe_lease_active(state_dir: Path, filename: str) -> bool:
    """Return True if another holder currently holds a shared or exclusive flock on ``filename``."""
    fd = _open_chat_lease_fd(state_dir, filename, create=False)
    if fd is None:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                return True
            raise PrivateChatStorageError(
                f'Project chat active-lease check failed: {_safe_os_error(exc)}'
            ) from None
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _register_active_request(
    chat_id: str,
    request_id: str,
    *,
    project_id: str | None = None,
    state_dir: Path | str | None = None,
) -> _ActiveChatRequest:
    with _ACTIVE_LOCK:
        existing_req_id = _ACTIVE_BY_CHAT.get(chat_id)
        if existing_req_id is not None:
            existing = _ACTIVE_BY_REQUEST.get(existing_req_id)
            if existing is not None and not existing.completed:
                raise PrivateChatConflictError(
                    'A reply is already in progress in this chat. Wait for it to finish or press Stop first.'
                )
        if request_id in _ACTIVE_BY_REQUEST:
            raise PrivateChatConflictError(
                'That message request is already in progress.'
            )
        active = _ActiveChatRequest(request_id=request_id, chat_id=chat_id, project_id=project_id)
        _ACTIVE_BY_REQUEST[request_id] = active
        _ACTIVE_BY_CHAT[chat_id] = request_id

    if state_dir is not None:
        resolved_state = Path(state_dir)
        acquired: list[int] = []
        try:
            chat_fd = _open_chat_lease_fd(resolved_state, _lease_filename('chat', chat_id), create=True)
            assert chat_fd is not None
            try:
                fcntl.flock(chat_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(chat_fd)
                raise PrivateChatConflictError(
                    'A reply is already in progress in this chat. Wait for it to finish or press Stop first.'
                ) from None
            except OSError as exc:
                os.close(chat_fd)
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    raise PrivateChatConflictError(
                        'A reply is already in progress in this chat. Wait for it to finish or press Stop first.'
                    ) from None
                raise PrivateChatStorageError(
                    f'Chat lease lock failed: {_safe_os_error(exc)}'
                ) from None
            acquired.append(chat_fd)

            if project_id is not None:
                proj_fd = _open_chat_lease_fd(resolved_state, _lease_filename('project', project_id), create=True)
                assert proj_fd is not None
                try:
                    fcntl.flock(proj_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(proj_fd)
                    raise PrivateChatConflictError(
                        'This project’s work record is currently being updated or deleted. Try again once it finishes.'
                    ) from None
                except OSError as exc:
                    os.close(proj_fd)
                    if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                        raise PrivateChatConflictError(
                            'This project’s work record is currently being updated or deleted. Try again once it finishes.'
                        ) from None
                    raise PrivateChatStorageError(
                        f'Project work-record lease lock failed: {_safe_os_error(exc)}'
                    ) from None
                acquired.append(proj_fd)
            active.lease_fds.extend(acquired)
        except BaseException:
            _release_lease_fds(acquired)
            _unregister_active_request(active)
            raise
    return active


def has_active_chat_request(chat_id: str, *, state_dir: Path | str | None = None) -> bool:
    """Return True if ``chat_id`` currently has an active in-flight request in this or another process."""
    with _ACTIVE_LOCK:
        req_id = _ACTIVE_BY_CHAT.get(chat_id)
        if req_id is not None:
            active = _ACTIVE_BY_REQUEST.get(req_id)
            if active is not None and not active.completed:
                return True
    if state_dir is not None:
        return _probe_lease_active(Path(state_dir), _lease_filename('chat', chat_id))
    return False


def has_active_project_chat_request(
    project_id: str,
    *,
    state_dir: Path | str | None = None,
) -> bool:
    """Return True if any chat in ``project_id`` currently has an active request in this or another process."""
    with _ACTIVE_LOCK:
        for active in _ACTIVE_BY_REQUEST.values():
            if not active.completed and active.project_id == project_id:
                return True
    if state_dir is not None:
        return _probe_lease_active(Path(state_dir), _lease_filename('project', project_id))
    return False


def _unregister_active_request(active: _ActiveChatRequest) -> None:
    with _ACTIVE_LOCK:
        active.completed = True
        if _ACTIVE_BY_REQUEST.get(active.request_id) is active:
            _ACTIVE_BY_REQUEST.pop(active.request_id, None)
        if _ACTIVE_BY_CHAT.get(active.chat_id) == active.request_id:
            _ACTIVE_BY_CHAT.pop(active.chat_id, None)
        fds = list(active.lease_fds)
        active.lease_fds.clear()
    _release_lease_fds(fds)


@contextlib.contextmanager
def chat_exclusive_mutation_lease(
    chat_ids: Sequence[str],
    *,
    state_dir: Path | str,
    conflict_message: str,
) -> Iterator[None]:
    """Acquire and hold exclusive in-process + cross-process leases (``LOCK_EX | LOCK_NB``) on ``chat_ids``."""
    ordered_ids = sorted({validate_chat_id(cid) for cid in chat_ids})
    if not ordered_ids:
        yield
        return
    resolved_state = Path(state_dir)
    sentinels: list[_ActiveChatRequest] = []
    acquired_fds: list[int] = []
    try:
        with _ACTIVE_LOCK:
            for cid in ordered_ids:
                existing_req_id = _ACTIVE_BY_CHAT.get(cid)
                if existing_req_id is not None:
                    existing = _ACTIVE_BY_REQUEST.get(existing_req_id)
                    if existing is not None and not existing.completed:
                        raise PrivateChatConflictError(conflict_message)
            for cid in ordered_ids:
                mut_id = f'__mut_{uid("lease")}_{cid}'
                sentinel = _ActiveChatRequest(request_id=mut_id, chat_id=cid, project_id=None)
                _ACTIVE_BY_REQUEST[mut_id] = sentinel
                _ACTIVE_BY_CHAT[cid] = mut_id
                sentinels.append(sentinel)
        for cid in ordered_ids:
            fd = _open_chat_lease_fd(resolved_state, _lease_filename('chat', cid), create=True)
            assert fd is not None
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise PrivateChatConflictError(conflict_message) from None
            except OSError as exc:
                os.close(fd)
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    raise PrivateChatConflictError(conflict_message) from None
                raise PrivateChatStorageError(
                    f'Chat lease lock failed: {_safe_os_error(exc)}'
                ) from None
            acquired_fds.append(fd)
        yield
    finally:
        _release_lease_fds(acquired_fds)
        with _ACTIVE_LOCK:
            for sentinel in sentinels:
                sentinel.completed = True
                if _ACTIVE_BY_REQUEST.get(sentinel.request_id) is sentinel:
                    _ACTIVE_BY_REQUEST.pop(sentinel.request_id, None)
                if _ACTIVE_BY_CHAT.get(sentinel.chat_id) == sentinel.request_id:
                    _ACTIVE_BY_CHAT.pop(sentinel.chat_id, None)


def cancel_chat_request(
    chat_id: str,
    request_id: str,
    *,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Signal cancellation for an active in-flight chat request."""
    clean_chat_id = validate_chat_id(chat_id)
    clean_req_id = validate_request_id(request_id)
    with _ACTIVE_LOCK:
        active = _ACTIVE_BY_REQUEST.get(clean_req_id)
    if (
        active is None
        or active.chat_id != clean_chat_id
        or active.project_id != project_id
    ):
        return {
            'ok': True,
            'found': False,
            'cancelled': False,
            'request_id': clean_req_id,
            'chat_id': clean_chat_id,
        }
    active.cancel()
    return {
        'ok': True,
        'found': True,
        'cancelled': True,
        'request_id': clean_req_id,
        'chat_id': clean_chat_id,
    }


def validate_chat_id(raw: Any) -> str:
    if not isinstance(raw, str) or _CHAT_ID_RE.fullmatch(raw) is None:
        raise PrivateChatError('Invalid private chat identifier.')
    return raw


def validate_continuation_id(raw: Any) -> str:
    if not isinstance(raw, str) or _CONTINUATION_ID_RE.fullmatch(raw) is None:
        raise PrivateChatError('Invalid continuation identifier.')
    return raw


def validate_suggestion_id(raw: Any) -> str:
    if not isinstance(raw, str) or _SUGGESTION_ID_RE.fullmatch(raw) is None:
        raise PrivateChatError('Invalid suggested selection identifier.')
    return raw


def validate_continue_action(raw: Any) -> ContinueAction:
    if not isinstance(raw, str) or raw.strip() not in ('continue', 'finish_now', 'stop'):
        raise PrivateChatError('Continue action must be "continue", "finish_now", or "stop".')
    cleaned = raw.strip()
    if cleaned == 'continue':
        return 'continue'
    if cleaned == 'finish_now':
        return 'finish_now'
    return 'stop'


def validate_request_id(raw: Any) -> str:
    if not isinstance(raw, str) or _SAFE_REQUEST_ID_RE.fullmatch(raw) is None:
        raise PrivateChatError('Invalid chat request identifier.')
    return raw


def _validate_utf8_no_controls(
    raw: Any,
    *,
    label: str,
    max_len: int,
    allow_newlines: bool = False,
) -> str:
    if not isinstance(raw, str):
        raise PrivateChatError(f'{label} must be text.')
    if len(raw) > max_len:
        raise PrivateChatError(f'{label} must be {max_len:,} characters or fewer.')
    for ch in raw:
        code = ord(ch)
        if allow_newlines and ch in ('\n', '\r', '\t'):
            continue
        if code < 32 or code == 127:
            raise PrivateChatError(f'{label} contains unsupported control characters.')
    try:
        raw.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise PrivateChatError(f'{label} contains invalid Unicode.') from exc
    return raw


def validate_chat_title(raw: Any) -> str:
    text_val = _validate_utf8_no_controls(
        raw,
        label='Chat title',
        max_len=MAX_CHAT_TITLE_CHARS,
        allow_newlines=False,
    )
    cleaned = ' '.join(text_val.split()).strip()
    if not cleaned:
        raise PrivateChatError('Enter a non-empty title for this private chat.')
    return cleaned


def validate_chat_message(raw: Any) -> str:
    text_val = _validate_utf8_no_controls(
        raw,
        label='Message',
        max_len=MAX_CHAT_MESSAGE_CHARS,
        allow_newlines=True,
    )
    if not text_val.strip():
        raise PrivateChatError('Write a message before sending.')
    return text_val


def validate_chat_level(raw: Any, *, cfg: Mapping[str, Any] | None = None) -> ChatLevel:
    if not isinstance(raw, str):
        raise PrivateChatError('Choose Everyday or Careful for the model level.')
    cleaned = raw.strip().lower()
    if cleaned == 'everyday':
        return 'everyday'
    if cleaned == 'careful':
        return 'careful'
    if cleaned == 'custom':
        if cfg is not None and not isinstance(cfg.get('custom_model'), Mapping):
            raise PrivateChatError(
                'No custom model is currently configured in AI assistant settings. '
                'Choose Everyday or Careful, or configure a custom model in settings.'
            )
        return 'custom'
    raise PrivateChatError('Choose Everyday or Careful for the model level.')


def _auto_title_from_text(prepared_text: str) -> str:
    """Build a calm short title strictly from sanitized outgoing text."""
    for line in prepared_text.splitlines():
        compact = ' '.join(line.split()).strip()
        if compact:
            if len(compact) <= 72:
                return compact
            cut = compact[:72].rsplit(' ', 1)[0].strip()
            return (cut if len(cut) >= 24 else compact[:71]).rstrip('.,;:!?-') + '…'
    return DEFAULT_PRIVATE_CHAT_TITLE


def _request_fingerprint(
    chat_id: str,
    message: str,
    level: str,
    outgoing_decision: str | None = None,
    match_decisions: Mapping[str, str] | None = None,
) -> str:
    payload = json.dumps(
        {
            'chat_id': chat_id,
            'message': message,
            'level': level,
            'outgoing_decision': outgoing_decision,
            'match_decisions': dict(sorted(match_decisions.items())) if match_decisions else None,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _assert_safe_ancestors_and_state_dir(state_dir: Path, *, create: bool) -> bool:
    """Validate ``state_dir`` without following symlinks; optionally create it safely."""
    path = Path(state_dir)
    # Walk existing ancestors to reject symlinked parents inside the library root.
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not create:
            return False
        parent = path.parent
        try:
            parent_info = parent.lstat()
        except OSError as exc:
            raise PrivateChatStorageError(
                f'Library directory is unavailable: {_safe_os_error(exc)}'
            ) from None
        if stat.S_ISLNK(parent_info.st_mode) or not stat.S_ISDIR(parent_info.st_mode):
            raise PrivateChatStorageError('Library directory must be an ordinary directory.')
        try:
            path.mkdir(mode=0o700, exist_ok=True)
            fsync_dir(parent)
        except OSError as exc:
            raise PrivateChatStorageError(
                f'Private chat storage directory could not be created: {_safe_os_error(exc)}'
            ) from None
        info = path.lstat()
    except OSError as exc:
        raise PrivateChatStorageError(
            f'Private chat storage directory could not be read: {_safe_os_error(exc)}'
        ) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise PrivateChatStorageError('Library state directory must be an ordinary directory.')
    return True


def _assert_chat_store_paths(state_dir: Path) -> Path:
    db_path = state_dir / PRIVATE_CHAT_DB_FILENAME
    try:
        assert_ordinary_path(db_path, 'Private chat database', expect_dir=False)
        for suffix in ('-journal', '-wal', '-shm'):
            assert_ordinary_path(
                state_dir / f'{PRIVATE_CHAT_DB_FILENAME}{suffix}',
                f'Private chat database sidecar ({suffix})',
                expect_dir=False,
            )
    except PolicyConfigurationError as exc:
        raise PrivateChatStorageError(str(exc)) from None
    return db_path


@contextlib.contextmanager
def _chat_store_lock(state_dir: Path):
    """Acquire a leaf-only exclusive lock on ``.library/assistant-chats.lock``."""
    _assert_safe_ancestors_and_state_dir(state_dir, create=True)
    lock_path = state_dir / PRIVATE_CHAT_LOCK_FILENAME
    try:
        assert_ordinary_path(lock_path, 'Private chat lock', expect_dir=False)
    except PolicyConfigurationError as exc:
        raise PrivateChatStorageError(str(exc)) from None
    flags = os.O_CREAT | os.O_RDWR | os.O_APPEND | _NOFOLLOW
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, 'EMLINK', -1)):
            raise PrivateChatStorageError('Private chat lock must be an ordinary file, not a symlink.') from None
        raise PrivateChatStorageError(
            f'Private chat lock could not be opened: {_safe_os_error(exc)}'
        ) from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PrivateChatStorageError('Private chat lock must be an ordinary file.')
    except Exception:
        os.close(fd)
        raise
    with os.fdopen(fd, 'a+') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _open_chat_db_rw(state_dir: Path):
    """Open or safely create ``.library/assistant-chats.sqlite3`` (caller holds leaf lock)."""
    db_path = _assert_chat_store_paths(state_dir)
    try:
        existed = assert_ordinary_path(db_path, 'Private chat database', expect_dir=False)
    except PolicyConfigurationError as exc:
        raise PrivateChatStorageError(str(exc)) from None
    if not existed:
        try:
            create_fd = os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_RDWR | _NOFOLLOW, 0o600)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, getattr(errno, 'EMLINK', -1)):
                raise PrivateChatStorageError(
                    'Private chat database must be an ordinary file, not a symlink.'
                ) from None
            raise PrivateChatStorageError(
                f'Private chat database could not be created: {_safe_os_error(exc)}'
            ) from None
        try:
            os.close(create_fd)
        finally:
            fsync_dir(state_dir)
    try:
        conn = open_sqlite(db_path)
    except (sqlite3.Error, OSError) as exc:
        detail = _safe_os_error(exc) if isinstance(exc, OSError) else str(exc)
        raise PrivateChatStorageError(f'Private chat database could not be opened: {detail}') from None
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(_SCHEMA_SQL)
        chat_cols = {
            str(r['name'])
            for r in conn.execute('PRAGMA table_info(chats)').fetchall()
        }
        for col_name, col_def in (
            ('origin_home_kind', 'TEXT'),
            ('project_id', 'TEXT'),
            ('course_id', 'TEXT'),
            ('linked_from_course_id', 'TEXT'),
            ('linked_at', 'TEXT'),
            ('link_entry_id', 'TEXT'),
            ('linked_started_project', 'INTEGER NOT NULL DEFAULT 0'),
            ('created_with_work_record', 'INTEGER NOT NULL DEFAULT 0'),
        ):
            if col_name not in chat_cols:
                conn.execute(f'ALTER TABLE chats ADD COLUMN {col_name} {col_def}')
        conn.execute('CREATE INDEX IF NOT EXISTS chats_project_idx ON chats(home_kind, project_id, updated_at DESC, id DESC)')
        conn.execute('CREATE INDEX IF NOT EXISTS chats_course_idx ON chats(home_kind, course_id, updated_at DESC, id DESC)')

        cols = {
            str(r['name'])
            for r in conn.execute('PRAGMA table_info(chat_turns)').fetchall()
        }
        for col_name, col_def in (
            ('restore_map_json', 'TEXT'),
            ('parent_turn_id', 'TEXT'),
            ('replaces_turn_id', 'TEXT'),
            ('regenerates_turn_id', 'TEXT'),
            ('reply_received', 'INTEGER NOT NULL DEFAULT 1'),
            ('status_reason', 'TEXT'),
            ('work_record_entry_id', 'TEXT'),
            ('work_record_seq', 'INTEGER'),
            ('work_record_recorded', 'INTEGER NOT NULL DEFAULT 0'),
            ('linked_after_the_fact', 'INTEGER NOT NULL DEFAULT 0'),
            ('linked_at', 'TEXT'),
            ('link_entry_id', 'TEXT'),
            ('policy_declines_json', 'TEXT'),
            ('tool_calls_json', 'TEXT'),
            ('passage_pointers_json', 'TEXT'),
            ('citation_drafts_json', 'TEXT'),
        ):
            if col_name not in cols:
                conn.execute(f'ALTER TABLE chat_turns ADD COLUMN {col_name} {col_def}')
        conn.execute('CREATE INDEX IF NOT EXISTS chat_turns_parent_idx ON chat_turns(chat_id, parent_turn_id)')
        conn.execute('PRAGMA foreign_keys=ON')
        return conn
    except (sqlite3.Error, OSError) as exc:
        conn.close()
        detail = _safe_os_error(exc) if isinstance(exc, OSError) else str(exc)
        raise PrivateChatStorageError(f'Private chat database schema could not be verified: {detail}') from None


def _open_chat_db_ro(state_dir: Path):
    """Open ``.library/assistant-chats.sqlite3`` read-only, or return None if absent."""
    if not _assert_safe_ancestors_and_state_dir(state_dir, create=False):
        return None
    db_path = _assert_chat_store_paths(state_dir)
    try:
        if not assert_ordinary_path(db_path, 'Private chat database', expect_dir=False):
            return None
    except PolicyConfigurationError as exc:
        raise PrivateChatStorageError(str(exc)) from None
    try:
        uri = db_path.resolve().as_uri() + '?mode=ro'
        conn = open_sqlite(uri, uri=True)
        conn.row_factory = sqlite3.Row
        return conn
    except (sqlite3.Error, OSError) as exc:
        detail = _safe_os_error(exc) if isinstance(exc, OSError) else str(exc)
        raise PrivateChatStorageError(f'Private chat database could not be read: {detail}') from None


def _parse_optional_json_dict(raw: Any, label: str) -> dict[str, Any] | None:
    if raw is None or raw == '':
        return None
    if not isinstance(raw, str):
        raise PrivateChatStorageError(f'Stored {label} metadata is corrupted.')
    try:
        parsed = json.loads(raw, parse_constant=reject_json_constant)
        validate_json_depth(parsed, label)
    except (ValueError, PolicyConfigurationError, RecursionError):
        raise PrivateChatStorageError(f'Stored {label} metadata is corrupted.') from None
    if not isinstance(parsed, dict):
        raise PrivateChatStorageError(f'Stored {label} metadata must be a JSON object.')
    return parsed


def _parse_optional_json_list(raw: Any, label: str) -> list[dict[str, Any]]:
    if raw is None or raw == '':
        return []
    if not isinstance(raw, str):
        raise PrivateChatStorageError(f'Stored {label} metadata is corrupted.')
    try:
        parsed = json.loads(raw, parse_constant=reject_json_constant)
        validate_json_depth(parsed, label)
    except (ValueError, PolicyConfigurationError, RecursionError):
        raise PrivateChatStorageError(f'Stored {label} metadata is corrupted.') from None
    if not isinstance(parsed, list):
        raise PrivateChatStorageError(f'Stored {label} metadata must be a JSON list.')
    return [dict(item) for item in parsed if isinstance(item, dict)]


def _select_private_turn_rows_ro(conn: sqlite3.Connection, chat_id: str) -> list[sqlite3.Row]:
    cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chat_turns)').fetchall()}
    wanted = [
        'id',
        'chat_id',
        'turn_index',
        'role',
        'content',
        'provider_content',
        'provider',
        'model',
        'requested_model',
        'level',
        'instruction_version',
        'status',
        'finish_reason',
        'request_id',
        'request_fingerprint',
        'usage_json',
        'cost_usd',
        'cost_basis',
        'outgoing_check_json',
        'tool_calls_json',
        'passage_pointers_json',
        'citation_drafts_json',
        'created_at',
    ]
    select_exprs = [c if c in cols else f'NULL AS {c}' for c in wanted]
    return conn.execute(
        f'SELECT {", ".join(select_exprs)} FROM chat_turns WHERE chat_id = ? ORDER BY turn_index ASC',
        (chat_id,),
    ).fetchall()


def _serialize_continuation_row(
    lib: Any,
    row: sqlite3.Row,
    *,
    resolved_cache: dict[str, dict[str, Any]] | None = None,
    preview_cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from .research_tools import format_step_cap_decision, resolve_turn_passage_pointers
    from .step_cap import ToolStepCap

    state_obj = _parse_optional_json_dict(row['state_json'], 'chat continuation') or {}
    step_cap_raw = state_obj.get('step_cap')
    try:
        cap = ToolStepCap.from_dict(step_cap_raw)
        decision = format_step_cap_decision(cap.check_next_step())
    except ValueError:
        raise PrivateChatStorageError('Stored chat continuation step-cap state is corrupted.') from None
    if state_obj.get('pause_reason') == 'budget_exceeded':
        decision = {
            **decision,
            'ask_to_continue': True,
            'can_continue': True,
            'prompt_message': (
                'Earlier library research steps for this question already settled, '
                'and the next step would exceed this month’s assistant budget limit. '
                'Raise this month’s limit and choose Continue, or choose Answer with what you have or Stop.'
            ),
        }
    raw_tools = state_obj.get('tool_calls')
    tool_calls = [dict(t) for t in raw_tools if isinstance(t, dict)] if isinstance(raw_tools, list) else []
    raw_ptrs = state_obj.get('passage_pointers')
    resolved_ptrs = resolve_turn_passage_pointers(
        lib,
        raw_ptrs if isinstance(raw_ptrs, list) else [],
        resolved_cache=resolved_cache,
    )
    raw_drafts = state_obj.get('citation_drafts')
    citation_drafts = [dict(c) for c in raw_drafts if isinstance(c, dict)] if isinstance(raw_drafts, list) else []
    raw_suggs = state_obj.get('suggested_selections')
    pending_suggs: list[dict[str, Any]] = []
    if isinstance(raw_suggs, list):
        for raw_s in raw_suggs:
            if not isinstance(raw_s, Mapping) or not raw_s.get('id'):
                continue
            pending_suggs.append(
                _serialize_suggestion_mapping(
                    lib,
                    {
                        'id': str(raw_s['id']),
                        'chat_id': str(row['chat_id']),
                        'turn_id': '',
                        'home_kind': str(row['home_kind']),
                        'project_id': str(row['project_id']) if row['project_id'] is not None else None,
                        'work_id': str(raw_s.get('work_id') or ''),
                        'unit_id': str(raw_s.get('unit_id') or ''),
                        'passage_id': str(raw_s['passage_id']) if raw_s.get('passage_id') else None,
                        'source_ranges': raw_s.get('source_ranges') or [],
                        'block_count': int(raw_s.get('block_count') or 0),
                        'char_count': int(raw_s.get('char_count') or 0),
                        'pointer_handle': raw_s.get('pointer_handle'),
                        'pointer_only': bool(raw_s.get('pointer_only', True)),
                        'source_permission': str(raw_s.get('source_permission') or 'local_only'),
                        'reason': str(raw_s.get('reason') or ''),
                        'status': 'pending',
                        'selection_id': None,
                        'receipt_id': None,
                        'dismiss_reason': None,
                        'suggested_by_provider': str(raw_s.get('suggested_by_provider') or row['provider']),
                        'suggested_by_model': str(raw_s.get('suggested_by_model') or row['reported_model']),
                        'suggestion_work_record_entry_id': raw_s.get('work_record_entry_id'),
                        'suggestion_work_record_seq': raw_s.get('work_record_seq'),
                        'decision_work_record_entry_id': None,
                        'decision_work_record_seq': None,
                        'created_at': str(row['created_at']),
                        'decided_at': None,
                    },
                    resolved_cache=resolved_cache,
                    preview_cache=preview_cache,
                )
            )
    level = str(row['level'])
    return {
        'id': str(row['id']),
        'chat_id': str(row['chat_id']),
        'home_kind': str(row['home_kind']),
        'project_id': str(row['project_id']) if row['project_id'] is not None else None,
        'user_turn_id': str(row['user_turn_id']) if row['user_turn_id'] is not None else None,
        'request_id': str(row['request_id']),
        'user_message': str(row['user_content']),
        'provider': str(row['provider']),
        'requested_model': str(row['requested_model']),
        'reported_model': str(row['reported_model']),
        'level': level,
        'level_label': _level_label(level),
        'steps_taken': cap.steps_taken,
        'decision': decision,
        'tool_calls': tool_calls,
        'passage_pointers': resolved_ptrs,
        'suggested_selections': pending_suggs,
        'citation_drafts': citation_drafts,
        'created_at': str(row['created_at']),
        'updated_at': str(row['updated_at']),
    }


def _load_pending_continuation_ro(
    lib: Any,
    conn: sqlite3.Connection,
    chat_id: str,
    *,
    home_kind: str,
    project_id: str | None = None,
    resolved_cache: dict[str, dict[str, Any]] | None = None,
    preview_cache: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, sqlite3.Row | None]:
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_continuations'"
    ).fetchone()
    if has_table is None:
        return None, None
    if project_id is not None:
        row = conn.execute(
            'SELECT * FROM chat_continuations WHERE chat_id = ? AND home_kind = ? AND project_id = ?',
            (chat_id, home_kind, project_id),
        ).fetchone()
    else:
        row = conn.execute(
            'SELECT * FROM chat_continuations WHERE chat_id = ? AND home_kind = ? AND project_id IS NULL',
            (chat_id, home_kind),
        ).fetchone()
    if row is None:
        return None, None
    return (
        _serialize_continuation_row(
            lib,
            row,
            resolved_cache=resolved_cache,
            preview_cache=preview_cache,
        ),
        row,
    )


def _lookup_continue_receipt_ro(
    conn: sqlite3.Connection,
    chat_id: str,
    continuation_id: str,
) -> sqlite3.Row | None:
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_continue_receipts'"
    ).fetchone()
    if has_table is None:
        return None
    return conn.execute(
        'SELECT * FROM chat_continue_receipts WHERE chat_id = ? AND continuation_id = ?',
        (chat_id, continuation_id),
    ).fetchone()


def _record_continue_receipt_in_conn(
    conn: sqlite3.Connection,
    *,
    continuation_id: str,
    chat_id: str,
    request_id: str,
    action: str,
    outcome_type: str,
    next_continuation_id: str | None = None,
    user_turn_id: str | None = None,
    assistant_turn_id: str | None = None,
    error_message: str | None = None,
    created_at: str | None = None,
) -> None:
    conn.execute(
        'INSERT OR REPLACE INTO chat_continue_receipts('
        'continuation_id, chat_id, request_id, action, outcome_type, '
        'next_continuation_id, user_turn_id, assistant_turn_id, error_message, created_at'
        ') VALUES(?,?,?,?,?,?,?,?,?,?)',
        (
            continuation_id,
            chat_id,
            request_id,
            action,
            outcome_type,
            next_continuation_id,
            user_turn_id,
            assistant_turn_id,
            error_message,
            created_at or now(),
        ),
    )


def _save_pending_continuation(
    state_dir: Path,
    *,
    continuation_id: str | None = None,
    replace_continuation_id: str | None = None,
    continue_request_id: str | None = None,
    continue_action: str | None = None,
    chat_id: str,
    home_kind: Literal['private', 'project'],
    project_id: str | None,
    request_id: str,
    request_fingerprint: str,
    user_turn_id: str | None,
    parent_turn_id: str | None,
    regenerates_turn_id: str | None,
    user_content: str,
    user_provider_content: str,
    user_outgoing_meta: Mapping[str, Any] | None,
    user_restore_map: Mapping[str, str] | None,
    history_provider_updates: Mapping[str, str] | None,
    user_created_at: str,
    provider: str,
    requested_model: str,
    reported_model: str,
    level: ChatLevel,
    instruction_version: str,
    state_payload: Mapping[str, Any],
) -> str:
    cont_id = continuation_id if continuation_id is not None else uid('cont')
    if replace_continuation_id is not None and cont_id == replace_continuation_id:
        cont_id = uid('cont')
    ts = now()
    state_json = json.dumps(state_payload, ensure_ascii=False)
    og_json = json.dumps(dict(user_outgoing_meta), ensure_ascii=False) if user_outgoing_meta else None
    rm_json = json.dumps(dict(user_restore_map), ensure_ascii=False) if user_restore_map else None
    hu_json = json.dumps(dict(history_provider_updates), ensure_ascii=False) if history_provider_updates else None
    with _chat_store_lock(state_dir):
        with _open_chat_db_rw(state_dir) as conn:
            if replace_continuation_id is not None:
                cur = conn.execute(
                    'DELETE FROM chat_continuations WHERE chat_id = ? AND id = ?',
                    (chat_id, replace_continuation_id),
                )
                if cur.rowcount == 0:
                    raise PrivateChatNotFoundError(
                        'That paused tool-step continuation was already used or finished.'
                    )
            else:
                conn.execute('DELETE FROM chat_continuations WHERE chat_id = ?', (chat_id,))
            conn.execute(
                'INSERT INTO chat_continuations('
                'id, chat_id, home_kind, project_id, request_id, request_fingerprint, '
                'user_turn_id, parent_turn_id, regenerates_turn_id, user_content, '
                'user_provider_content, user_outgoing_check_json, user_restore_map_json, '
                'history_provider_updates_json, user_created_at, provider, requested_model, '
                'reported_model, level, instruction_version, state_json, created_at, updated_at'
                ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    cont_id,
                    chat_id,
                    home_kind,
                    project_id,
                    request_id,
                    request_fingerprint,
                    user_turn_id,
                    parent_turn_id,
                    regenerates_turn_id,
                    user_content,
                    user_provider_content,
                    og_json,
                    rm_json,
                    hu_json,
                    user_created_at,
                    provider,
                    requested_model,
                    reported_model,
                    level,
                    instruction_version,
                    state_json,
                    ts,
                    ts,
                ),
            )
            if replace_continuation_id is not None and continue_request_id is not None:
                _record_continue_receipt_in_conn(
                    conn,
                    continuation_id=replace_continuation_id,
                    chat_id=chat_id,
                    request_id=continue_request_id,
                    action=str(continue_action or 'continue'),
                    outcome_type='ask_to_continue',
                    next_continuation_id=cont_id,
                    user_turn_id=user_turn_id,
                    created_at=ts,
                )
            conn.execute('UPDATE chats SET updated_at = ? WHERE id = ?', (ts, chat_id))
    return cont_id


def _clear_pending_continuation(
    state_dir: Path,
    chat_id: str,
    *,
    continuation_id: str | None = None,
) -> None:
    if not _db_exists_for_update(state_dir):
        return
    with _chat_store_lock(state_dir):
        with _open_chat_db_rw(state_dir) as conn:
            if continuation_id is not None:
                conn.execute(
                    'DELETE FROM chat_continuations WHERE chat_id = ? AND id = ?',
                    (chat_id, continuation_id),
                )
            else:
                conn.execute('DELETE FROM chat_continuations WHERE chat_id = ?', (chat_id,))


def _check_continuation_messages_outgoing_safe(
    lib: Any,
    messages: list[ChatMessage],
) -> None:
    """Fail closed if any source referenced in paused continuation messages became Local only."""
    from ..outgoing_check import OutgoingCheckError, check_outgoing_text

    for msg in messages:
        if not msg.content or not msg.content.strip():
            continue
        chk = check_outgoing_text(
            lib,
            text=msg.content,
            input_kind='chat_message',
            project_id=None,
            record_events=False,
            producer='reading_room_ui',
        )
        if chk['coverage'].get('incomplete') or chk['truncated']:
            raise OutgoingCheckError(
                'Could not verify paused research steps against current Local only permissions. '
                'Stop this paused step and start a fresh prompt.'
            )
        if chk['match_count'] > 0:
            raise PrivateChatConflictError(
                'A source referenced in earlier research steps is now marked Local only. '
                'Choose Stop here and send a new message so no Local only text leaves this computer.',
                code='local_only_changed_during_pause',
            )


def _level_label(level: str) -> str:
    if level == 'everyday':
        return 'Everyday'
    if level == 'careful':
        return 'Careful'
    if level == 'custom':
        return 'Custom model'
    return level.title()


def _serialize_chat_row(row: sqlite3.Row, *, turn_count: int = 0) -> dict[str, Any]:
    level = str(row['level'])
    return {
        'id': str(row['id']),
        'home_kind': 'private',
        'title': str(row['title']),
        'title_custom': bool(row['title_custom']),
        'level': level,
        'level_label': _level_label(level),
        'turn_count': int(turn_count),
        'belongs_to_work_record': False,
        'deletable': True,
        'created_at': str(row['created_at']),
        'updated_at': str(row['updated_at']),
    }


def _insert_turn_suggestions_in_conn(
    conn: sqlite3.Connection,
    *,
    chat_id: str,
    turn_id: str,
    home_kind: Literal['private', 'project'],
    project_id: str | None,
    suggestions: list[dict[str, Any]] | None,
    created_at: str,
) -> None:
    """Persist wording-free suggested-selection records attached to an assistant turn."""
    if not suggestions:
        return
    for item in suggestions:
        if not isinstance(item, Mapping):
            continue
        raw_id = item.get('id')
        if not isinstance(raw_id, str) or _SUGGESTION_ID_RE.fullmatch(raw_id) is None:
            continue
        work_id = str(item.get('work_id') or '').strip()
        unit_id = str(item.get('unit_id') or '').strip()
        raw_ranges = item.get('source_ranges')
        if not work_id or not unit_id or not isinstance(raw_ranges, list) or not raw_ranges:
            continue
        conn.execute(
            'INSERT OR IGNORE INTO chat_selection_suggestions('
            'id, chat_id, turn_id, home_kind, project_id, work_id, unit_id, passage_id, '
            'source_ranges_json, block_count, char_count, pointer_handle, pointer_only, '
            'source_permission, reason, status, suggested_by_provider, suggested_by_model, '
            'suggestion_work_record_entry_id, suggestion_work_record_seq, created_at'
            ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                raw_id,
                chat_id,
                turn_id,
                home_kind,
                project_id,
                work_id,
                unit_id,
                str(item['passage_id']) if item.get('passage_id') else None,
                json.dumps(raw_ranges, ensure_ascii=False),
                int(item.get('block_count') or len(raw_ranges)),
                int(item.get('char_count') or 0),
                str(item['pointer_handle']) if item.get('pointer_handle') else None,
                1 if bool(item.get('pointer_only', True)) else 0,
                str(item.get('source_permission') or 'local_only'),
                str(item.get('reason') or ''),
                'pending',
                str(item.get('suggested_by_provider') or ''),
                str(item.get('suggested_by_model') or ''),
                str(item['work_record_entry_id']) if item.get('work_record_entry_id') else None,
                int(item['work_record_seq']) if isinstance(item.get('work_record_seq'), int) else None,
                created_at,
            ),
        )


def _load_chat_suggestions_by_turn_ro(
    conn: sqlite3.Connection,
    chat_id: str,
) -> dict[str, list[sqlite3.Row]]:
    """Load persisted suggested-selection rows for ``chat_id`` grouped by ``turn_id``."""
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_selection_suggestions'"
    ).fetchone()
    if has_table is None:
        return {}
    rows = conn.execute(
        'SELECT * FROM chat_selection_suggestions WHERE chat_id = ? ORDER BY created_at ASC, rowid ASC',
        (chat_id,),
    ).fetchall()
    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        tid = str(row['turn_id'])
        grouped.setdefault(tid, []).append(row)
    return grouped


def _serialize_suggestion_mapping(
    lib: Any,
    raw: Mapping[str, Any],
    *,
    resolved_cache: dict[str, dict[str, Any]] | None = None,
    preview_cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialize one suggested-selection record with live local preview (localhost UI only)."""
    from urllib.parse import quote

    from .. import unit_citations
    from ..passage_pointers import POINTER_HANDLE_RE, resolve_passage_pointer
    from ..work_record.models import SELECTION_SUGGESTED_ACCEPTED_PROVENANCE

    work_id = str(raw.get('work_id') or '')
    unit_id = str(raw.get('unit_id') or '')
    passage_id = str(raw['passage_id']) if raw.get('passage_id') else None
    source_ranges = raw.get('source_ranges') if isinstance(raw.get('source_ranges'), list) else []
    pointer_handle = str(raw['pointer_handle']) if raw.get('pointer_handle') else None
    status = str(raw.get('status') or 'pending')
    if status not in ('pending', 'confirmed', 'dismissed'):
        status = 'pending'

    preview: dict[str, Any] = {
        'available': False,
        'error': 'Source passage preview is unavailable.',
        'work_title': '',
        'unit_title': '',
        'preview_text': '',
        'char_count': int(raw.get('char_count') or 0),
        'block_count': int(raw.get('block_count') or len(source_ranges)),
        'locator': None,
        'attribution': '',
        'warnings': [],
    }
    if lib is not None and unit_id and source_ranges:
        try:
            preview = unit_citations.preview_selection_ranges(
                lib,
                unit_id,
                list(source_ranges),
                preview_cache=preview_cache,
            )
        except Exception as exc:
            preview = {**preview, 'available': False, 'error': str(exc)}

    live_perm = str(raw.get('source_permission') or 'local_only')
    if lib is not None and work_id:
        perm_cache = preview_cache.setdefault('permissions', {}) if preview_cache is not None else None
        cached_perm = perm_cache.get(work_id) if perm_cache is not None else None
        if cached_perm in ('local_only', 'external_allowed'):
            live_perm = cached_perm
        else:
            try:
                perm_info = lib.ai_permission(work_id)
                cand_perm = (
                    str(perm_info.get('permission') or '')
                    if isinstance(perm_info, Mapping)
                    else str(perm_info or '')
                )
                if cand_perm in ('local_only', 'external_allowed'):
                    live_perm = cand_perm
                    if perm_cache is not None:
                        perm_cache[work_id] = cand_perm
            except Exception:
                pass
    if live_perm not in ('local_only', 'external_allowed'):
        live_perm = 'local_only'

    read_url: str | None = None
    bookshare_reader_url: str | None = None
    bookshare_id: str | None = None
    ptr_title = ''
    ptr_loc = None
    if lib is not None and pointer_handle and POINTER_HANDLE_RE.fullmatch(pointer_handle):
        cache = resolved_cache if resolved_cache is not None else {}
        live_ptr = cache.get(pointer_handle)
        if live_ptr is None:
            try:
                live_ptr = resolve_passage_pointer(lib, pointer_handle)
                cache[pointer_handle] = live_ptr
            except Exception:
                live_ptr = None
        if isinstance(live_ptr, Mapping):
            read_url = str(live_ptr['read_url']) if live_ptr.get('read_url') else None
            bookshare_reader_url = (
                str(live_ptr['bookshare_reader_url']) if live_ptr.get('bookshare_reader_url') else None
            )
            bookshare_id = str(live_ptr['bookshare_id']) if live_ptr.get('bookshare_id') else None
            ptr_title = str(live_ptr.get('source_title') or '')
            ptr_loc = live_ptr.get('locator') if isinstance(live_ptr.get('locator'), Mapping) else None

    if not read_url and passage_id:
        read_url = f'/read/{quote(passage_id, safe="")}'
    elif not read_url and unit_id:
        read_url = f'/units/{quote(unit_id, safe="")}'

    raw_loc = preview.get('locator') if isinstance(preview.get('locator'), Mapping) else ptr_loc
    wire_locator = (
        {
            'kind': str(raw_loc.get('rung') or raw_loc.get('type') or ''),
            'value': str(raw_loc.get('value') or ''),
            'display': str(raw_loc.get('display') or raw_loc.get('value') or ''),
        }
        if isinstance(raw_loc, Mapping)
        and str(raw_loc.get('rung') or raw_loc.get('type') or '') not in ('', 'unavailable')
        else None
    )

    sel_id = str(raw['selection_id']) if raw.get('selection_id') else None
    receipt_id = str(raw['receipt_id']) if raw.get('receipt_id') else None
    selection_url = f'/selections/{quote(sel_id, safe="")}' if sel_id else None
    citation_url = f'/cite/selection/{quote(sel_id, safe="")}' if sel_id else None
    provenance_label = SELECTION_SUGGESTED_ACCEPTED_PROVENANCE if status == 'confirmed' else None
    sugg_wr_entry_id = (
        str(raw['suggestion_work_record_entry_id'])
        if raw.get('suggestion_work_record_entry_id')
        else None
    )
    sugg_wr_seq = (
        int(raw['suggestion_work_record_seq'])
        if raw.get('suggestion_work_record_seq') is not None
        else None
    )
    dec_wr_entry_id = (
        str(raw['decision_work_record_entry_id'])
        if raw.get('decision_work_record_entry_id')
        else None
    )
    dec_wr_seq = (
        int(raw['decision_work_record_seq'])
        if raw.get('decision_work_record_seq') is not None
        else None
    )
    # Keep decision-time vs suggestion-time work-record metadata distinct: once decided,
    # work_record_entry_id/work_record_seq reflect ONLY whether a decision entry was written.
    if status == 'pending':
        wr_entry_id = sugg_wr_entry_id
        wr_seq = sugg_wr_seq
    else:
        wr_entry_id = dec_wr_entry_id
        wr_seq = dec_wr_seq

    return {
        'id': str(raw['id']),
        'chat_id': str(raw['chat_id']),
        'turn_id': str(raw['turn_id']),
        'home_kind': str(raw.get('home_kind') or 'private'),
        'project_id': str(raw['project_id']) if raw.get('project_id') else None,
        'status': status,
        'work_id': work_id,
        'work_title': str(preview.get('work_title') or ptr_title or 'Untitled source'),
        'unit_id': unit_id,
        'unit_title': str(preview.get('unit_title') or ''),
        'passage_id': passage_id,
        'pointer_handle': pointer_handle,
        'ai_permission': live_perm,
        'pointer_only': bool(raw.get('pointer_only', True) or live_perm == 'local_only'),
        'reason': str(raw.get('reason') or ''),
        'available_locally': bool(preview.get('available', False)),
        'unavailable_reason': str(preview['error']) if preview.get('error') else None,
        'preview_text': str(preview.get('preview_text') or ''),
        'char_count': int(preview.get('char_count') or raw.get('char_count') or 0),
        'block_count': int(preview.get('block_count') or raw.get('block_count') or 0),
        'locator': wire_locator,
        'attribution': str(preview.get('attribution') or ''),
        'warnings': [str(w) for w in (preview.get('warnings') or []) if isinstance(w, str) and w.strip()],
        'read_url': read_url,
        'bookshare_reader_url': bookshare_reader_url,
        'bookshare_id': bookshare_id,
        'selection_id': sel_id,
        'receipt_id': receipt_id,
        'selection_url': selection_url,
        'citation_url': citation_url,
        'provenance': provenance_label,
        'dismiss_reason': str(raw['dismiss_reason']) if raw.get('dismiss_reason') else None,
        'suggestion_work_record_entry_id': sugg_wr_entry_id,
        'suggestion_work_record_seq': sugg_wr_seq,
        'decision_work_record_entry_id': dec_wr_entry_id,
        'decision_work_record_seq': dec_wr_seq,
        'work_record_entry_id': wr_entry_id,
        'work_record_seq': wr_seq,
        'created_at': str(raw.get('created_at') or ''),
        'decided_at': str(raw['decided_at']) if raw.get('decided_at') else None,
    }


def _serialize_suggestion_row(
    lib: Any,
    row: sqlite3.Row,
    *,
    resolved_cache: dict[str, dict[str, Any]] | None = None,
    preview_cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw_ranges = _parse_optional_json_list(row['source_ranges_json'], 'suggested selection source_ranges')
    return _serialize_suggestion_mapping(
        lib,
        {
            'id': str(row['id']),
            'chat_id': str(row['chat_id']),
            'turn_id': str(row['turn_id']),
            'home_kind': str(row['home_kind']),
            'project_id': str(row['project_id']) if row['project_id'] is not None else None,
            'work_id': str(row['work_id']),
            'unit_id': str(row['unit_id']),
            'passage_id': str(row['passage_id']) if row['passage_id'] is not None else None,
            'source_ranges': raw_ranges,
            'block_count': int(row['block_count']),
            'char_count': int(row['char_count']),
            'pointer_handle': str(row['pointer_handle']) if row['pointer_handle'] is not None else None,
            'pointer_only': bool(row['pointer_only']),
            'source_permission': str(row['source_permission']),
            'reason': str(row['reason'] or ''),
            'status': str(row['status']),
            'selection_id': str(row['selection_id']) if row['selection_id'] is not None else None,
            'receipt_id': str(row['receipt_id']) if row['receipt_id'] is not None else None,
            'dismiss_reason': str(row['dismiss_reason']) if row['dismiss_reason'] is not None else None,
            'suggested_by_provider': str(row['suggested_by_provider'] or ''),
            'suggested_by_model': str(row['suggested_by_model'] or ''),
            'suggestion_work_record_entry_id': (
                str(row['suggestion_work_record_entry_id'])
                if row['suggestion_work_record_entry_id'] is not None
                else None
            ),
            'suggestion_work_record_seq': (
                int(row['suggestion_work_record_seq']) if row['suggestion_work_record_seq'] is not None else None
            ),
            'decision_work_record_entry_id': (
                str(row['decision_work_record_entry_id'])
                if row['decision_work_record_entry_id'] is not None
                else None
            ),
            'decision_work_record_seq': (
                int(row['decision_work_record_seq']) if row['decision_work_record_seq'] is not None else None
            ),
            'created_at': str(row['created_at']),
            'decided_at': str(row['decided_at']) if row['decided_at'] is not None else None,
        },
        resolved_cache=resolved_cache,
        preview_cache=preview_cache,
    )


def _serialize_turn_row(
    row: sqlite3.Row,
    *,
    lib: Any = None,
    resolved_cache: dict[str, dict[str, Any]] | None = None,
    preview_cache: dict[str, Any] | None = None,
    suggestion_rows: list[sqlite3.Row] | None = None,
) -> dict[str, Any]:
    from .research_tools import resolve_turn_passage_pointers

    usage = _parse_optional_json_dict(row['usage_json'], 'turn usage')
    outgoing = _parse_optional_json_dict(row['outgoing_check_json'], 'turn outgoing check')
    keys = set(row.keys())
    tool_calls = (
        _parse_optional_json_list(row['tool_calls_json'], 'turn tool calls')
        if 'tool_calls_json' in keys
        else []
    )
    raw_pointers = (
        _parse_optional_json_list(row['passage_pointers_json'], 'turn passage pointers')
        if 'passage_pointers_json' in keys
        else []
    )
    citation_drafts = (
        _parse_optional_json_list(row['citation_drafts_json'], 'turn citation drafts')
        if 'citation_drafts_json' in keys
        else []
    )
    suggested_selections = [
        _serialize_suggestion_row(
            lib,
            srow,
            resolved_cache=resolved_cache,
            preview_cache=preview_cache,
        )
        for srow in (suggestion_rows or [])
    ]
    content = str(row['content'])
    resolved_pointers = (
        resolve_turn_passage_pointers(
            lib,
            raw_pointers,
            reply_text=content if str(row['role']) == 'assistant' else '',
            resolved_cache=resolved_cache,
        )
        if lib is not None and (raw_pointers or (str(row['role']) == 'assistant' and '[pp_' in content))
        else raw_pointers
    )
    level = str(row['level'])
    has_restored_withheld = bool(outgoing and outgoing.get('restored_withheld_count', 0) > 0)
    return {
        'id': str(row['id']),
        'chat_id': str(row['chat_id']),
        'turn_index': int(row['turn_index']),
        'role': str(row['role']),
        'content': content,
        'provider': str(row['provider']),
        'model': str(row['model']),
        'requested_model': str(row['requested_model']),
        'level': level,
        'level_label': _level_label(level),
        'instruction_version': str(row['instruction_version']),
        'status': str(row['status']),
        'finish_reason': str(row['finish_reason']) if row['finish_reason'] is not None else None,
        'request_id': str(row['request_id']) if row['request_id'] is not None else None,
        'usage': usage,
        'cost_usd': str(row['cost_usd']) if row['cost_usd'] is not None else None,
        'cost_basis': str(row['cost_basis']) if row['cost_basis'] is not None else None,
        'outgoing_check': outgoing,
        'has_restored_withheld': has_restored_withheld,
        'tool_calls': tool_calls,
        'passage_pointers': resolved_pointers,
        'suggested_selections': suggested_selections,
        'citation_drafts': citation_drafts,
        'created_at': str(row['created_at']),
    }


def _raise_if_linked_private_chat(conn: sqlite3.Connection, chat_id: str, *, action: str) -> None:
    """Raise 409 Conflict when ``chat_id`` was originally a private chat that has been linked to a project."""
    cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
    if 'origin_home_kind' not in cols:
        return
    row = conn.execute(
        'SELECT id, home_kind, origin_home_kind, project_id, linked_at FROM chats WHERE id = ?',
        (chat_id,),
    ).fetchone()
    if row is None:
        return
    if str(row['origin_home_kind'] or '') == 'private' and (
        str(row['home_kind'] or '') == 'project' or row['linked_at'] is not None
    ):
        linked_at = str(row['linked_at'] or '').strip()
        date_suffix = f' on {linked_at}' if linked_at else ''
        raise PrivateChatConflictError(
            f'This private chat was linked to a project{date_suffix} and can no longer be {action} as a private chat. '
            'Open it in its linked project instead.',
            code='chat_linked',
        )


def list_linked_private_chats(
    lib: Any,
    *,
    project_titles: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """List previously private chats that have been linked to projects (read-only, non-deletable)."""
    state_dir = Path(lib.state)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        return []
    try:
        with conn:
            cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
            if 'origin_home_kind' not in cols or 'linked_at' not in cols:
                return []
            rows = conn.execute(
                'SELECT c.id, c.title, c.title_custom, c.level, c.project_id, c.linked_at, '
                'c.link_entry_id, c.linked_started_project, c.created_with_work_record, '
                'c.created_at, c.updated_at, COUNT(t.id) AS turn_count '
                'FROM chats c LEFT JOIN chat_turns t ON t.chat_id = c.id '
                "WHERE c.origin_home_kind = 'private' AND c.home_kind = 'project' AND c.project_id IS NOT NULL "
                'GROUP BY c.id '
                'ORDER BY COALESCE(c.linked_at, c.updated_at) DESC, c.id DESC'
            ).fetchall()
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Linked private chats could not be read: {exc}') from None

    titles_map = dict(project_titles or {})
    results: list[dict[str, Any]] = []
    for row in rows:
        pid = str(row['project_id'] or '')
        level = str(row['level'])
        results.append({
            'id': str(row['id']),
            'origin_home_kind': 'private',
            'title': str(row['title']),
            'level': level,
            'level_label': _level_label(level),
            'turn_count': int(row['turn_count']),
            'linked_project_id': pid,
            'linked_project_title': titles_map.get(pid, pid),
            'linked_at': str(row['linked_at'] or row['updated_at']),
            'link_entry_id': str(row['link_entry_id']) if row['link_entry_id'] is not None else None,
            'started_project_from_chat': bool(row['linked_started_project']),
            'work_record_recorded': bool(row['link_entry_id'] or row['created_with_work_record']),
            'deletable': False,
            'delete_blocked_reason': (
                'This chat was linked to a project and can no longer be deleted as a private chat.'
            ),
            'created_at': str(row['created_at']),
            'updated_at': str(row['updated_at']),
        })
    return results


def list_private_chats(lib: Any) -> list[dict[str, Any]]:
    """List all unlinked private chats ordered by most recently updated first (read-only)."""
    from .course_chat import reconcile_chat_link_journals

    reconcile_chat_link_journals(lib)
    state_dir = Path(lib.state)
    reconcile_private_chat_journal(lib)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        return []
    try:
        with conn:
            rows = conn.execute(
                'SELECT c.id, c.home_kind, c.title, c.title_custom, c.level, c.created_at, c.updated_at, '
                'COUNT(t.id) AS turn_count '
                'FROM chats c LEFT JOIN chat_turns t ON t.chat_id = c.id '
                "WHERE c.home_kind = 'private' "
                'GROUP BY c.id '
                'ORDER BY c.updated_at DESC, c.id DESC'
            ).fetchall()
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Private chats could not be read: {exc}') from None
    return [_serialize_chat_row(row, turn_count=int(row['turn_count'])) for row in rows]


def get_private_chat(lib: Any, chat_id: str) -> dict[str, Any]:
    """Return one unlinked private chat and its ordered turns (read-only)."""
    from .course_chat import reconcile_chat_link_journals

    clean_id = validate_chat_id(chat_id)
    reconcile_chat_link_journals(lib, chat_id=clean_id)
    state_dir = Path(lib.state)
    reconcile_private_chat_journal(lib, clean_id)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        raise PrivateChatNotFoundError('That private chat was not found.')
    try:
        with conn:
            chat_row = conn.execute(
                'SELECT id, home_kind, title, title_custom, level, created_at, updated_at '
                "FROM chats WHERE id = ? AND home_kind = 'private'",
                (clean_id,),
            ).fetchone()
            if chat_row is None:
                _raise_if_linked_private_chat(conn, clean_id, action='opened')
                raise PrivateChatNotFoundError('That private chat was not found.')
            turn_rows = _select_private_turn_rows_ro(conn, clean_id)
            suggestions_by_turn = _load_chat_suggestions_by_turn_ro(conn, clean_id)
            shared_ptr_cache: dict[str, dict[str, Any]] = {}
            shared_preview_cache: dict[str, Any] = {}
            pending_cont, _ = _load_pending_continuation_ro(
                lib,
                conn,
                clean_id,
                home_kind='private',
                resolved_cache=shared_ptr_cache,
                preview_cache=shared_preview_cache,
            )
    except (PrivateChatNotFoundError, PrivateChatConflictError):
        raise
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Private chat could not be read: {exc}') from None
    turns = [
        _serialize_turn_row(
            row,
            lib=lib,
            resolved_cache=shared_ptr_cache,
            preview_cache=shared_preview_cache,
            suggestion_rows=suggestions_by_turn.get(str(row['id'])),
        )
        for row in turn_rows
    ]
    return {
        **_serialize_chat_row(chat_row, turn_count=len(turns)),
        'turns': turns,
        'pending_continuation': pending_cont,
    }


def _default_level_for_new_chat(lib: Any) -> ChatLevel:
    try:
        cfg = read_assistant_config(Path(lib.state))
        active = active_model_selection(cfg)
        lvl = active['level']
        if lvl in ('everyday', 'careful', 'custom'):
            return lvl
    except (ValueError, OSError):
        pass
    return 'everyday'


def create_private_chat(
    lib: Any,
    *,
    title: str | None = None,
    level: str | None = None,
) -> dict[str, Any]:
    """Create a new durable private chat in ``.library/assistant-chats.sqlite3``."""
    state_dir = Path(lib.state)
    cfg = read_assistant_config(state_dir)
    if level is not None and str(level).strip():
        chosen_level = validate_chat_level(level, cfg=cfg)
    else:
        chosen_level = _default_level_for_new_chat(lib)
    if title is not None and str(title).strip():
        clean_title = validate_chat_title(title)
        title_custom = 1
    else:
        clean_title = DEFAULT_PRIVATE_CHAT_TITLE
        title_custom = 0
    chat_id = uid('chat')
    ts = now()
    with _chat_store_lock(state_dir):
        with _open_chat_db_rw(state_dir) as conn:
            conn.execute(
                'INSERT INTO chats(id, home_kind, origin_home_kind, title, title_custom, level, created_at, updated_at) '
                "VALUES(?, 'private', 'private', ?, ?, ?, ?, ?)",
                (chat_id, clean_title, title_custom, chosen_level, ts, ts),
            )
    return {
        'id': chat_id,
        'home_kind': 'private',
        'title': clean_title,
        'title_custom': bool(title_custom),
        'level': chosen_level,
        'level_label': _level_label(chosen_level),
        'turn_count': 0,
        'belongs_to_work_record': False,
        'deletable': True,
        'created_at': ts,
        'updated_at': ts,
        'turns': [],
        'pending_continuation': None,
    }


def _db_exists_for_update(state_dir: Path) -> bool:
    db_path = _assert_chat_store_paths(state_dir)
    try:
        return assert_ordinary_path(db_path, 'Private chat database', expect_dir=False)
    except PolicyConfigurationError as exc:
        raise PrivateChatStorageError(str(exc)) from None


def rename_private_chat(lib: Any, chat_id: str, title: str) -> dict[str, Any]:
    """Rename an existing unlinked private chat."""
    from .course_chat import reconcile_chat_link_journals

    clean_id = validate_chat_id(chat_id)
    clean_title = validate_chat_title(title)
    reconcile_chat_link_journals(lib, chat_id=clean_id, raise_on_incomplete=True)
    state_dir = Path(lib.state)
    ts = now()
    with _chat_store_lock(state_dir):
        if not _db_exists_for_update(state_dir):
            raise PrivateChatNotFoundError('That private chat was not found.')
        with _open_chat_db_rw(state_dir) as conn:
            cursor = conn.execute(
                'UPDATE chats SET title = ?, title_custom = 1, updated_at = ? '
                "WHERE id = ? AND home_kind = 'private'",
                (clean_title, ts, clean_id),
            )
            if cursor.rowcount == 0:
                _raise_if_linked_private_chat(conn, clean_id, action='renamed')
                raise PrivateChatNotFoundError('That private chat was not found.')
    return get_private_chat(lib, clean_id)


def set_private_chat_level(lib: Any, chat_id: str, level: str) -> dict[str, Any]:
    """Switch the model level for one unlinked private chat (Everyday, Careful, or configured Custom)."""
    from .course_chat import reconcile_chat_link_journals

    clean_id = validate_chat_id(chat_id)
    reconcile_chat_link_journals(lib, chat_id=clean_id, raise_on_incomplete=True)
    state_dir = Path(lib.state)
    cfg = read_assistant_config(state_dir)
    chosen_level = validate_chat_level(level, cfg=cfg)
    ts = now()
    with _chat_store_lock(state_dir):
        if not _db_exists_for_update(state_dir):
            raise PrivateChatNotFoundError('That private chat was not found.')
        with _open_chat_db_rw(state_dir) as conn:
            cursor = conn.execute(
                'UPDATE chats SET level = ?, updated_at = ? '
                "WHERE id = ? AND home_kind = 'private'",
                (chosen_level, ts, clean_id),
            )
            if cursor.rowcount == 0:
                _raise_if_linked_private_chat(conn, clean_id, action='updated')
                raise PrivateChatNotFoundError('That private chat was not found.')
    return get_private_chat(lib, clean_id)


def delete_private_chat(lib: Any, chat_id: str, *, confirmed: bool = False) -> dict[str, Any]:
    """Delete an unlinked private chat strictly after explicit confirmation; refuse once linked to a project."""
    from ..work_records import _work_records_writer
    from .course_chat import _reconcile_chat_link_journals_locked

    clean_id = validate_chat_id(chat_id)
    if confirmed is not True:
        raise PrivateChatError(
            'Confirm deletion before removing this private chat.'
        )
    state_dir = Path(lib.state)
    with _work_records_writer(lib):
        with chat_exclusive_mutation_lease(
            [clean_id],
            state_dir=state_dir,
            conflict_message='Stop the in-progress reply before deleting this private chat.',
        ):
            _reconcile_chat_link_journals_locked(lib, chat_id=clean_id, raise_on_incomplete=True)
            with _chat_store_lock(state_dir):
                if not _db_exists_for_update(state_dir):
                    raise PrivateChatNotFoundError('That private chat was not found.')
                with _open_chat_db_rw(state_dir) as conn:
                    row = conn.execute(
                        "SELECT id, title FROM chats WHERE id = ? AND home_kind = 'private'",
                        (clean_id,),
                    ).fetchone()
                    if row is None:
                        _raise_if_linked_private_chat(conn, clean_id, action='deleted')
                        raise PrivateChatNotFoundError('That private chat was not found.')
                    link_row = conn.execute(
                        'SELECT project_id, linked_at FROM chat_project_links WHERE chat_id = ? LIMIT 1',
                        (clean_id,),
                    ).fetchone()
                    if link_row is not None:
                        raise PrivateChatConflictError(
                            'This private chat has been linked to a project and can no longer be deleted.',
                            code='chat_linked',
                        )
                    deleted_title = str(row['title'])
                    conn.execute('DELETE FROM chat_continue_receipts WHERE chat_id = ?', (clean_id,))
                    conn.execute('DELETE FROM chat_continuations WHERE chat_id = ?', (clean_id,))
                    conn.execute('DELETE FROM chat_selection_suggestions WHERE chat_id = ?', (clean_id,))
                    conn.execute('DELETE FROM chat_turns WHERE chat_id = ?', (clean_id,))
                    conn.execute("DELETE FROM chats WHERE id = ? AND home_kind = 'private'", (clean_id,))
            _purge_private_journal_files(state_dir, chat_id=clean_id)
    return {
        'ok': True,
        'deleted_id': clean_id,
        'deleted_title': deleted_title,
        'message': f'Deleted private chat “{deleted_title}”.',
    }


def _resolve_chat_model(
    cfg: Mapping[str, Any],
    level: ChatLevel,
) -> dict[str, Any]:
    """Resolve exact model metadata for ``level`` without silent substitution."""
    provider_id = str(cfg['provider'])
    provider_info = get_provider_info(provider_id)
    if level == 'custom':
        custom = cfg.get('custom_model')
        if not isinstance(custom, Mapping):
            raise PrivateChatError(
                'This chat is set to a custom model, but no custom model is currently configured '
                'in AI assistant settings. Switch this chat to Everyday or Careful, or configure a custom model in settings.'
            )
        return {
            'provider': provider_id,
            'provider_display_name': provider_info.display_name,
            'level': 'custom',
            'level_label': 'Custom model',
            'model_id': str(custom['model_id']),
            'display_name': str(custom['model_id']),
            'default_max_output_tokens': 4096,
            'is_custom': True,
            'pricing_mode': str(custom['pricing_mode']),
            'input_usd_per_million': custom.get('input_usd_per_million'),
            'output_usd_per_million': custom.get('output_usd_per_million'),
            'conservative_hold_usd': custom.get('conservative_hold_usd'),
        }
    curated = get_curated_model(provider_id, level)
    return {
        'provider': provider_id,
        'provider_display_name': provider_info.display_name,
        'level': curated.level,
        'level_label': curated.label,
        'model_id': curated.model_id,
        'display_name': curated.display_name,
        'default_max_output_tokens': curated.default_max_output_tokens,
        'is_custom': False,
        'pricing_mode': 'curated',
        'input_usd_per_million': format(curated.input_usd_per_million, 'f'),
        'output_usd_per_million': format(curated.output_usd_per_million, 'f'),
        'conservative_hold_usd': None,
    }


def chat_workspace_view(
    lib: Any,
    *,
    chat_id: str | None = None,
    keychain: KeychainBackend | None = None,
) -> dict[str, Any]:
    """Read-only workspace snapshot for ``/chat`` and ``/api/chat``."""
    state_dir = Path(lib.state)
    config_error = ''
    try:
        cfg = read_assistant_config(state_dir)
    except ValueError as exc:
        cfg = None
        config_error = str(exc)

    catalog = load_catalog()
    provider_id = cfg['provider'] if cfg is not None else 'openai'
    provider_info = get_provider_info(provider_id)
    backend = _resolve_keychain(lib, keychain)
    cred = resolve_provider_credential(provider_id, state_dir, keychain=backend)

    try:
        budget_meter = assistant_budget_meter(lib)
    except (ValueError, OSError) as exc:
        budget_meter = unavailable_assistant_budget_meter(str(exc), provider=provider_id)

    projects_unavailable = False
    projects_error = ''
    linkable_projects: list[dict[str, Any]] = []
    linkable_courses: list[dict[str, Any]] = []
    project_titles: dict[str, str] = {}
    try:
        from ..projects import list_courses, list_projects

        all_projects = list_projects(lib, include_archived=True)
        for proj in all_projects:
            pid = str(proj.get('id') or '')
            if pid:
                project_titles[pid] = str(proj.get('title') or pid)
            if not proj.get('archived'):
                linkable_projects.append({
                    'id': pid,
                    'title': str(proj.get('title') or pid),
                    'course_id': str(proj['course_id']) if proj.get('course_id') else None,
                    'course_title': str(proj.get('parent_title') or '') or None,
                    'work_record_enabled': bool(proj.get('work_record_enabled')),
                })
        active_courses = list_courses(lib, include_archived=False)
        for crs in active_courses:
            cid = str(crs.get('id') or '')
            if cid:
                linkable_courses.append({
                    'id': cid,
                    'title': str(crs.get('title') or cid),
                    'term': str(crs.get('term') or ''),
                })
    except (ValueError, OSError) as exc:
        projects_unavailable = True
        projects_error = str(exc)

    chats_unavailable = False
    chats_error = ''
    chats: list[dict[str, Any]] = []
    linked_chats: list[dict[str, Any]] = []
    active_chat: dict[str, Any] | None = None
    try:
        chats = list_private_chats(lib)
        linked_chats = list_linked_private_chats(lib, project_titles=project_titles)
        if chat_id is not None:
            active_chat = get_private_chat(lib, chat_id)
    except (PrivateChatNotFoundError, PrivateChatConflictError):
        raise
    except PrivateChatStorageError as exc:
        chats_unavailable = True
        chats_error = str(exc)

    level_options: list[dict[str, Any]] = []
    for lvl in LEVELS:
        cm = provider_info.levels[lvl]
        level_options.append({
            'level': lvl,
            'label': cm.label,
            'description': cm.description,
            'model_id': cm.model_id,
            'display_name': cm.display_name,
            'input_usd_per_million': format(cm.input_usd_per_million, 'f'),
            'output_usd_per_million': format(cm.output_usd_per_million, 'f'),
            'cost_note': careful_cost_note_for_provider(provider_info) if lvl == 'careful' else None,
        })
    if cfg is not None and isinstance(cfg.get('custom_model'), Mapping):
        cm_custom = cfg['custom_model']
        level_options.append({
            'level': 'custom',
            'label': 'Custom model',
            'description': 'Your configured advanced custom model from AI assistant settings.',
            'model_id': str(cm_custom['model_id']),
            'display_name': str(cm_custom['model_id']),
            'input_usd_per_million': cm_custom.get('input_usd_per_million'),
            'output_usd_per_million': cm_custom.get('output_usd_per_million'),
            'cost_note': (
                f"Uses ${cm_custom['conservative_hold_usd']} conservative hold per request"
                if cm_custom.get('pricing_mode') == 'conservative_hold'
                else None
            ),
        })

    enabled = bool(cfg is not None and cfg['enabled'] is True)
    can_chat = bool(
        enabled
        and cred.present
        and budget_meter.get('accepted') is True
        and budget_meter.get('unavailable') is not True
        and budget_meter.get('at_limit') is not True
        and not config_error
        and not chats_unavailable
    )
    blocker_reason = ''
    if config_error:
        blocker_reason = config_error
    elif chats_unavailable:
        blocker_reason = chats_error
    elif not enabled:
        blocker_reason = (
            'The optional in-app AI assistant is currently off. '
            'Turn it on in AI assistant settings to start chatting.'
        )
    elif not cred.present:
        if cred.keychain_error:
            blocker_reason = cred.keychain_error
        else:
            blocker_reason = (
                f'No {provider_info.display_name} API key is configured. '
                'Add your key in AI assistant settings before sending messages.'
            )
    elif budget_meter.get('unavailable') is True:
        blocker_reason = str(budget_meter.get('paused_reason') or 'Assistant budget ledger is unavailable.')
    elif budget_meter.get('accepted') is not True:
        blocker_reason = (
            'Accept the separate AI assistant monthly budget (suggested $10 per month) '
            'in AI assistant settings before sending messages.'
        )
    elif budget_meter.get('at_limit') is True:
        blocker_reason = str(
            budget_meter.get('paused_reason')
            or "AI assistant requests are paused because this month's budget limit has been reached."
        )

    return {
        'chats': chats,
        'linked_chats': linked_chats,
        'linkable_projects': linkable_projects,
        'linkable_courses': linkable_courses,
        'projects_unavailable': projects_unavailable,
        'projects_error': projects_error,
        'active_chat': active_chat,
        'chats_unavailable': chats_unavailable,
        'chats_error': chats_error,
        'assistant': {
            'enabled': enabled,
            'provider': provider_id,
            'provider_display_name': provider_info.display_name,
            'default_level': (
                active_model_selection(cfg)['level'] if cfg is not None else 'everyday'
            ),
            'credential_present': bool(cred.present),
            'credential_source_label': cred.active_source_label,
            'keychain_error': cred.keychain_error,
            'can_chat': can_chat,
            'blocker_reason': blocker_reason,
            'careful_cost_note': careful_cost_note_for_provider(provider_info),
            'level_options': level_options,
            'instruction_version': BASE_INSTRUCTIONS_VERSION,
            'instruction_doc_path': BASE_INSTRUCTIONS_DOC_PATH,
            'catalog_version': catalog.catalog_version,
        },
        'budget': budget_meter,
    }


_PLACEHOLDER_NUM_RE = re.compile(r'\[Quotation (\d+), kept on this computer\]')
_MAX_RESTORED_REPLY_BYTES = 16 * 1024 * 1024


def _merge_placeholder_entries(
    target: dict[str, str | None],
    entries: Any,
) -> int:
    """Merge ``placeholder -> original_text`` pairs into ``target`` (marking collisions None)."""
    max_num = 0
    if isinstance(entries, Mapping):
        raw_list = entries.get('entries')
        if isinstance(raw_list, list):
            for entry in raw_list:
                if not isinstance(entry, Mapping):
                    continue
                ph = entry.get('placeholder')
                orig = entry.get('original_text')
                num = entry.get('number')
                if isinstance(num, int) and not isinstance(num, bool) and num > max_num:
                    max_num = num
                if isinstance(ph, str) and ph and isinstance(orig, str) and orig:
                    if ph not in target:
                        target[ph] = orig
                    elif target[ph] != orig:
                        target[ph] = None
        else:
            for ph, orig in entries.items():
                if isinstance(ph, str) and ph and isinstance(orig, str) and orig:
                    m = _PLACEHOLDER_NUM_RE.fullmatch(ph)
                    if m:
                        max_num = max(max_num, int(m.group(1)))
                    if ph not in target:
                        target[ph] = orig
                    elif target[ph] != orig:
                        target[ph] = None
    return max_num


def _compact_restore_map_payload(restore_map: Mapping[str, Any] | None) -> dict[str, str] | None:
    """Extract a minimal private placeholder -> original_text map for SQLite storage only."""
    if not isinstance(restore_map, Mapping):
        return None
    raw_entries = restore_map.get('entries')
    if not isinstance(raw_entries, list):
        return None
    compact: dict[str, str] = {}
    for entry in raw_entries:
        if not isinstance(entry, Mapping):
            continue
        ph = entry.get('placeholder')
        orig = entry.get('original_text')
        if isinstance(ph, str) and ph and isinstance(orig, str) and orig:
            compact[ph] = orig
    return compact or None


def _restore_conversation_placeholders(
    text: str,
    placeholder_map: Mapping[str, str | None],
) -> tuple[str, int]:
    """Single-pass unambiguous placeholder restoration for local assistant reply display."""
    if not text or not placeholder_map:
        return text, 0
    valid = {
        ph: orig
        for ph, orig in placeholder_map.items()
        if isinstance(ph, str) and ph and isinstance(orig, str) and orig
    }
    if not valid:
        return text, 0
    pattern = re.compile('|'.join(re.escape(ph) for ph in valid))
    restored_count = 0
    out_bytes = 0
    parts: list[str] = []
    cursor = 0
    for match in pattern.finditer(text):
        prefix = text[cursor:match.start()]
        repl = valid[match.group(0)]
        out_bytes += len(prefix.encode('utf-8')) + len(repl.encode('utf-8'))
        if out_bytes > _MAX_RESTORED_REPLY_BYTES:
            return text, 0
        parts.append(prefix)
        parts.append(repl)
        restored_count += 1
        cursor = match.end()
    if restored_count == 0:
        return text, 0
    tail = text[cursor:]
    if out_bytes + len(tail.encode('utf-8')) > _MAX_RESTORED_REPLY_BYTES:
        return text, 0
    parts.append(tail)
    return ''.join(parts), restored_count


def _load_provider_history(
    lib: Any,
    chat_id: str,
) -> tuple[dict[str, Any], list[tuple[str, ChatMessage]], int, dict[str, str | None]]:
    """Load chat metadata, sanitized provider history with turn IDs, next placeholder number, and restore map."""
    state_dir = Path(lib.state)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        raise PrivateChatNotFoundError('That private chat was not found.')
    try:
        with conn:
            chat_row = conn.execute(
                'SELECT id, home_kind, title, title_custom, level, created_at, updated_at '
                "FROM chats WHERE id = ? AND home_kind = 'private'",
                (chat_id,),
            ).fetchone()
            if chat_row is None:
                _raise_if_linked_private_chat(conn, chat_id, action='continued')
                raise PrivateChatNotFoundError('That private chat was not found.')
            cols = {
                str(r['name'])
                for r in conn.execute('PRAGMA table_info(chat_turns)').fetchall()
            }
            has_restore_col = 'restore_map_json' in cols
            select_cols = (
                'id, role, content, provider_content, status, request_id, request_fingerprint, restore_map_json'
                if has_restore_col
                else 'id, role, content, provider_content, status, request_id, request_fingerprint'
            )
            turn_rows = conn.execute(
                f'SELECT {select_cols} FROM chat_turns WHERE chat_id = ? ORDER BY turn_index ASC',
                (chat_id,),
            ).fetchall()
    except (PrivateChatNotFoundError, PrivateChatConflictError):
        raise
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Private chat history could not be read: {exc}') from None

    max_placeholder_num = 0
    conversation_restore: dict[str, str | None] = {}
    for row in turn_rows:
        for txt_field in (row['provider_content'], row['content']):
            if isinstance(txt_field, str):
                for m in _PLACEHOLDER_NUM_RE.finditer(txt_field):
                    max_placeholder_num = max(max_placeholder_num, int(m.group(1)))
        if has_restore_col and row['restore_map_json']:
            parsed_rm = _parse_optional_json_dict(row['restore_map_json'], 'Turn restore map')
            if isinstance(parsed_rm, Mapping):
                rm_max = _merge_placeholder_entries(conversation_restore, parsed_rm)
                max_placeholder_num = max(max_placeholder_num, rm_max)

    # Build alternating user/assistant history from completed or non-empty stopped turns.
    pairs: list[tuple[tuple[str, ChatMessage], tuple[str, ChatMessage]]] = []
    pending_user: tuple[str, ChatMessage] | None = None
    for row in turn_rows:
        turn_id = str(row['id'])
        role = str(row['role'])
        pcontent = str(row['provider_content'])
        if role == 'user':
            if pcontent.strip():
                pending_user = (turn_id, ChatMessage(role='user', content=pcontent))
            else:
                pending_user = None
        elif role == 'assistant':
            if pending_user is not None and pcontent.strip():
                pairs.append((pending_user, (turn_id, ChatMessage(role='assistant', content=pcontent))))
            pending_user = None

    max_pairs = MAX_HISTORY_TURNS_FOR_PROVIDER // 2
    history: list[tuple[str, ChatMessage]] = []
    for user_entry, asst_entry in pairs[-max_pairs:]:
        history.append(user_entry)
        history.append(asst_entry)

    chat_meta = _serialize_chat_row(chat_row, turn_count=len(turn_rows))
    return chat_meta, history, max_placeholder_num + 1, conversation_restore


def _lookup_existing_request_turns(
    lib: Any,
    chat_id: str,
    request_id: str,
    fingerprint: str,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return already-persisted (user_turn, assistant_turn) for an idempotent request_id replay."""
    state_dir = Path(lib.state)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        return None
    try:
        with conn:
            cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chat_turns)').fetchall()}
            wanted = [
                'id', 'chat_id', 'turn_index', 'role', 'content', 'provider_content', 'provider',
                'model', 'requested_model', 'level', 'instruction_version', 'status', 'finish_reason',
                'request_id', 'request_fingerprint', 'usage_json', 'cost_usd', 'cost_basis',
                'outgoing_check_json', 'tool_calls_json', 'passage_pointers_json', 'citation_drafts_json', 'created_at',
            ]
            exprs = [c if c in cols else f'NULL AS {c}' for c in wanted]
            rows = conn.execute(
                f'SELECT {", ".join(exprs)} FROM chat_turns WHERE request_id = ? ORDER BY turn_index ASC',
                (request_id,),
            ).fetchall()
            suggestions_by_turn = _load_chat_suggestions_by_turn_ro(conn, chat_id)
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Private chat replay lookup failed: {exc}') from None
    if not rows:
        return None
    for row in rows:
        if str(row['chat_id']) != chat_id or str(row['request_fingerprint'] or '') != fingerprint:
            raise PrivateChatConflictError(
                'That request identifier was already used for a different message.'
            )
    user_row = next((r for r in rows if str(r['role']) == 'user'), None)
    asst_row = next((r for r in rows if str(r['role']) == 'assistant'), None)
    if user_row is not None and asst_row is not None:
        return (
            _serialize_turn_row(user_row, lib=lib),
            _serialize_turn_row(asst_row, lib=lib, suggestion_rows=suggestions_by_turn.get(str(asst_row['id']))),
        )
    return None


def _reject_if_private_journal_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PrivateChatStorageError(f'{label} could not be inspected: {_safe_os_error(exc)}') from None
    if stat.S_ISLNK(st.st_mode):
        raise PrivateChatStorageError(f'{label} cannot be a symbolic link.')


def _private_journal_dir(state_dir: Path) -> Path:
    return state_dir / PRIVATE_CHAT_JOURNAL_DIRNAME


def _ensure_private_journal_dir(state_dir: Path) -> Path:
    _assert_safe_ancestors_and_state_dir(state_dir, create=True)
    jdir = _private_journal_dir(state_dir)
    _reject_if_private_journal_symlink(jdir, 'Private chat journal directory')
    try:
        jdir.mkdir(mode=0o700, exist_ok=True)
        _reject_if_private_journal_symlink(jdir, 'Private chat journal directory')
        os.chmod(jdir, 0o700)
        fsync_dir(state_dir)
    except OSError as exc:
        raise PrivateChatStorageError(
            f'Private chat journal directory could not be prepared: {_safe_os_error(exc)}'
        ) from None
    return jdir


def _has_any_private_journal_files(state_dir: Path) -> bool:
    jdir = _private_journal_dir(state_dir)
    try:
        st = os.lstat(jdir)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return True
    try:
        with os.scandir(jdir) as it:
            for entry in it:
                if not entry.name.startswith('.') and entry.name.endswith('.json'):
                    return True
    except OSError:
        return True
    return False


def _private_continue_journal_path(state_dir: Path, chat_id: str, continue_request_id: str) -> Path:
    digest = hashlib.sha256(f'private_continue:{chat_id}:{continue_request_id}'.encode('utf-8')).hexdigest()[:24]
    return _private_journal_dir(state_dir) / f'private_continue_{digest}.json'


def _write_private_journal_atomic(state_dir: Path, path: Path, payload: Mapping[str, Any]) -> None:
    jdir = _ensure_private_journal_dir(state_dir)
    _reject_if_private_journal_symlink(path, 'Private chat journal file')
    raw = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True).encode('utf-8')
    tmp = jdir / f'.{path.name}.{uid("tmp")}'
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW
    try:
        fd = os.open(tmp, flags, 0o600)
    except OSError as exc:
        raise PrivateChatStorageError(
            f'Private chat journal could not be written: {_safe_os_error(exc)}'
        ) from None
    try:
        try:
            view = memoryview(raw)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        _reject_if_private_journal_symlink(path, 'Private chat journal file')
        os.replace(tmp, path)
        fsync_dir(jdir)
    except Exception as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, PrivateChatStorageError):
            raise
        raise PrivateChatStorageError(
            f'Private chat journal could not be persisted: {_safe_os_error(exc) if isinstance(exc, OSError) else exc}'
        ) from None


def _read_private_journal_file(path: Path) -> dict[str, Any] | None:
    _reject_if_private_journal_symlink(path, 'Private chat journal file')
    flags = os.O_RDONLY | _NOFOLLOW
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, 'EMLINK', -1)):
            raise PrivateChatStorageError('Private chat journal file cannot be a symbolic link.') from None
        raise PrivateChatStorageError(
            f'Private chat journal could not be read: {_safe_os_error(exc)}'
        ) from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PrivateChatStorageError('Private chat journal entry must be an ordinary regular file.')
        with os.fdopen(fd, 'r', encoding='utf-8') as handle:
            fd = -1
            parsed = json.load(handle, parse_constant=reject_json_constant)
    except (OSError, ValueError) as exc:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if isinstance(exc, PrivateChatStorageError):
            raise
        raise PrivateChatStorageError(f'Private chat journal is unreadable: {exc}') from None
    if not isinstance(parsed, dict):
        raise PrivateChatStorageError('Private chat journal entry must be a JSON object.')
    return parsed


def _delete_private_journal_file(path: Path) -> None:
    _reject_if_private_journal_symlink(path, 'Private chat journal file')
    try:
        path.unlink(missing_ok=True)
        if path.parent.exists():
            fsync_dir(path.parent)
    except OSError:
        pass


def _purge_private_journal_files(state_dir: Path, *, chat_id: str) -> None:
    if not _has_any_private_journal_files(state_dir):
        return
    jdir = _private_journal_dir(state_dir)
    _reject_if_private_journal_symlink(jdir, 'Private chat journal directory')
    for path in sorted(jdir.glob('*.json')):
        if path.name.startswith('.'):
            continue
        try:
            rec = _read_private_journal_file(path)
        except PrivateChatStorageError:
            continue
        if rec is None:
            continue
        if str(rec.get('chat_id') or '') == chat_id:
            _delete_private_journal_file(path)


def _persist_exchange_in_conn(
    conn: sqlite3.Connection,
    *,
    chat_id: str,
    user_content: str,
    user_provider_content: str,
    assistant_content: str,
    assistant_provider_content: str,
    provider: str,
    requested_model: str,
    reported_model: str,
    level: ChatLevel,
    assistant_status: ChatTurnStatus,
    finish_reason: str | None,
    request_id: str,
    request_fingerprint: str,
    usage: dict[str, Any] | None,
    settlement: AssistantBudgetSettlement | None,
    user_outgoing_meta: dict[str, Any] | None,
    assistant_outgoing_meta: dict[str, Any] | None,
    user_created_at: str,
    assistant_created_at: str,
    user_restore_map: Mapping[str, str] | None = None,
    history_provider_updates: Mapping[str, str] | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    passage_pointers: list[dict[str, Any]] | None = None,
    suggested_selections: list[dict[str, Any]] | None = None,
    citation_drafts: list[dict[str, Any]] | None = None,
    cost_usd_override: str | None = None,
    cost_basis_override: str | None = None,
    clear_continuation_id: str | None = None,
    continue_request_id: str | None = None,
    continue_action: str | None = None,
    continue_outcome_type: str | None = None,
    continue_error_message: str | None = None,
) -> tuple[sqlite3.Row, sqlite3.Row]:
    """Insert user + assistant turn pair inside an open RW connection (caller holds ``_chat_store_lock``)."""
    user_turn_id = uid('turn')
    asst_turn_id = uid('turn')
    usage_json = json.dumps(usage, ensure_ascii=False) if usage is not None else None
    user_og_json = json.dumps(user_outgoing_meta, ensure_ascii=False) if user_outgoing_meta is not None else None
    asst_og_json = json.dumps(assistant_outgoing_meta, ensure_ascii=False) if assistant_outgoing_meta is not None else None
    user_rm_json = json.dumps(dict(user_restore_map), ensure_ascii=False) if user_restore_map else None
    tool_calls_json = json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None
    pointers_json = json.dumps(passage_pointers, ensure_ascii=False) if passage_pointers else None
    citation_drafts_json = json.dumps(citation_drafts, ensure_ascii=False) if citation_drafts else None
    cost_usd = (
        cost_usd_override
        if cost_usd_override is not None
        else (format(settlement.dollars, 'f') if settlement is not None else None)
    )
    cost_basis = (
        cost_basis_override
        if cost_basis_override is not None
        else (settlement.cost_basis if settlement is not None else None)
    )

    chat_row = conn.execute(
        "SELECT id, title, title_custom, level FROM chats WHERE id = ? AND home_kind = 'private'",
        (chat_id,),
    ).fetchone()
    if chat_row is None:
        _raise_if_linked_private_chat(conn, chat_id, action='continued')
        raise PrivateChatNotFoundError('That private chat was deleted before the reply finished.')
    if history_provider_updates:
        for prev_turn_id, sanitized_text in history_provider_updates.items():
            conn.execute(
                'UPDATE chat_turns SET provider_content = ? WHERE id = ? AND chat_id = ?',
                (sanitized_text, prev_turn_id, chat_id),
            )
    max_row = conn.execute(
        'SELECT COALESCE(MAX(turn_index), 0) AS max_idx FROM chat_turns WHERE chat_id = ?',
        (chat_id,),
    ).fetchone()
    base_idx = int(max_row['max_idx']) if max_row is not None else 0
    prev_asst_row = conn.execute(
        "SELECT id FROM chat_turns WHERE chat_id = ? AND role = 'assistant' ORDER BY turn_index DESC LIMIT 1",
        (chat_id,),
    ).fetchone()
    prev_asst_id = str(prev_asst_row['id']) if prev_asst_row is not None else None

    conn.execute(
        'INSERT INTO chat_turns('
        'id, chat_id, turn_index, role, content, provider_content, provider, model, '
        'requested_model, level, instruction_version, status, finish_reason, request_id, '
        'request_fingerprint, usage_json, cost_usd, cost_basis, outgoing_check_json, '
        'restore_map_json, parent_turn_id, tool_calls_json, passage_pointers_json, citation_drafts_json, created_at'
        ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (
            user_turn_id,
            chat_id,
            base_idx + 1,
            'user',
            user_content,
            user_provider_content,
            provider,
            requested_model,
            requested_model,
            level,
            BASE_INSTRUCTIONS_VERSION,
            'completed',
            None,
            request_id,
            request_fingerprint,
            None,
            None,
            None,
            user_og_json,
            user_rm_json,
            prev_asst_id,
            None,
            None,
            None,
            user_created_at,
        ),
    )
    conn.execute(
        'INSERT INTO chat_turns('
        'id, chat_id, turn_index, role, content, provider_content, provider, model, '
        'requested_model, level, instruction_version, status, finish_reason, request_id, '
        'request_fingerprint, usage_json, cost_usd, cost_basis, outgoing_check_json, '
        'restore_map_json, parent_turn_id, tool_calls_json, passage_pointers_json, citation_drafts_json, created_at'
        ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (
            asst_turn_id,
            chat_id,
            base_idx + 2,
            'assistant',
            assistant_content,
            assistant_provider_content,
            provider,
            reported_model,
            requested_model,
            level,
            BASE_INSTRUCTIONS_VERSION,
            assistant_status,
            finish_reason,
            request_id,
            request_fingerprint,
            usage_json,
            cost_usd,
            cost_basis,
            asst_og_json,
            None,
            user_turn_id,
            tool_calls_json,
            pointers_json,
            citation_drafts_json,
            assistant_created_at,
        ),
    )
    _insert_turn_suggestions_in_conn(
        conn,
        chat_id=chat_id,
        turn_id=asst_turn_id,
        home_kind='private',
        project_id=None,
        suggestions=suggested_selections,
        created_at=assistant_created_at,
    )

    if clear_continuation_id is not None:
        conn.execute(
            'DELETE FROM chat_continuations WHERE chat_id = ? AND id = ?',
            (chat_id, clear_continuation_id),
        )
        if continue_request_id is not None and continue_outcome_type is not None:
            _record_continue_receipt_in_conn(
                conn,
                continuation_id=clear_continuation_id,
                chat_id=chat_id,
                request_id=continue_request_id,
                action=str(continue_action or 'continue'),
                outcome_type=continue_outcome_type,
                user_turn_id=user_turn_id,
                assistant_turn_id=asst_turn_id,
                error_message=continue_error_message,
                created_at=assistant_created_at,
            )
    else:
        conn.execute('DELETE FROM chat_continuations WHERE chat_id = ?', (chat_id,))

    next_title = str(chat_row['title'])
    if base_idx == 0 and not bool(chat_row['title_custom']) and next_title == DEFAULT_PRIVATE_CHAT_TITLE:
        next_title = _auto_title_from_text(user_provider_content)
    conn.execute(
        'UPDATE chats SET title = ?, updated_at = ? WHERE id = ?',
        (next_title, assistant_created_at, chat_id),
    )
    saved_user = conn.execute(
        'SELECT * FROM chat_turns WHERE id = ?',
        (user_turn_id,),
    ).fetchone()
    saved_asst = conn.execute(
        'SELECT * FROM chat_turns WHERE id = ?',
        (asst_turn_id,),
    ).fetchone()
    assert saved_user is not None and saved_asst is not None
    return saved_user, saved_asst


def reconcile_private_chat_journal(
    lib: Any,
    chat_id: str | None = None,
    *,
    tolerate_sqlite_error: bool = False,
    _assume_lease_held: bool = False,
) -> int:
    """Recover crashed mid-flight private chat continuations into honest interrupted turns.

    Fast O(1) no-op when no private journal files exist.
    """
    state_dir = Path(lib.state)
    if not _has_any_private_journal_files(state_dir):
        return 0
    jdir = _private_journal_dir(state_dir)
    _reject_if_private_journal_symlink(jdir, 'Private chat journal directory')
    try:
        st = os.lstat(jdir)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        raise PrivateChatStorageError(
            f'Private chat journal directory could not be inspected: {_safe_os_error(exc)}'
        ) from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise PrivateChatStorageError('Private chat journal directory must be an ordinary directory.')

    items: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(jdir.glob('*.json')):
        if path.name.startswith('.'):
            continue
        rec = _read_private_journal_file(path)
        if rec is None:
            continue
        if chat_id is not None and str(rec.get('chat_id') or '') != chat_id:
            continue
        items.append((path, rec))

    if not items:
        return 0

    items.sort(key=lambda item: str(item[1].get('created_at') or ''))
    recovered = 0
    interrupt_reason = 'Continued library research was interrupted when the app closed before a reply arrived.'
    for path, rec in items:
        if not path.exists():
            continue
        cid = str(rec.get('chat_id') or '').strip()
        cont_id = str(rec.get('continuation_id') or '').strip()
        cont_req_id = str(rec.get('continue_request_id') or '').strip()
        orig_req_id = str(rec.get('request_id') or '').strip()
        if not cid or not cont_id or not cont_req_id or not orig_req_id:
            _delete_private_journal_file(path)
            continue
        skip_active = _assume_lease_held and chat_id is not None and cid == chat_id
        if not skip_active and has_active_chat_request(cid, state_dir=state_dir):
            continue

        should_delete = False
        did_recover = False
        try:
            with _chat_store_lock(state_dir):
                if not skip_active and has_active_chat_request(cid, state_dir=state_dir):
                    continue
                if not _db_exists_for_update(state_dir):
                    should_delete = True
                else:
                    with _open_chat_db_rw(state_dir) as conn:
                        chat_row = conn.execute(
                            "SELECT id FROM chats WHERE id = ? AND home_kind = 'private'",
                            (cid,),
                        ).fetchone()
                        if chat_row is None:
                            should_delete = True
                        else:
                            asst_row = conn.execute(
                                "SELECT id FROM chat_turns WHERE chat_id = ? AND role = 'assistant' AND request_id = ?",
                                (cid, orig_req_id),
                            ).fetchone()
                            cont_row = conn.execute(
                                "SELECT * FROM chat_continuations WHERE chat_id = ? AND id = ? AND home_kind = 'private'",
                                (cid, cont_id),
                            ).fetchone()
                            if asst_row is not None or cont_row is None:
                                should_delete = True
                            else:
                                raw_level = str(cont_row['level'] or 'everyday')
                                lvl: ChatLevel = (
                                    raw_level if raw_level in ('everyday', 'careful', 'custom') else 'everyday'
                                )
                                user_og = _parse_optional_json_dict(
                                    cont_row['user_outgoing_check_json'], 'continuation outgoing'
                                )
                                user_rm_raw = _parse_optional_json_dict(
                                    cont_row['user_restore_map_json'], 'continuation restore map'
                                )
                                user_rm = (
                                    {str(k): str(v) for k, v in user_rm_raw.items()}
                                    if isinstance(user_rm_raw, dict)
                                    else None
                                )
                                hist_raw = _parse_optional_json_dict(
                                    cont_row['history_provider_updates_json'], 'continuation history updates'
                                )
                                hist_updates = (
                                    {str(k): str(v) for k, v in hist_raw.items()}
                                    if isinstance(hist_raw, dict)
                                    else None
                                )
                                rec_tools = (
                                    [dict(t) for t in rec['tool_calls'] if isinstance(t, Mapping)]
                                    if isinstance(rec.get('tool_calls'), list)
                                    else None
                                )
                                rec_ptrs = (
                                    [dict(p) for p in rec['passage_pointers'] if isinstance(p, Mapping)]
                                    if isinstance(rec.get('passage_pointers'), list)
                                    else None
                                )
                                rec_usage = rec.get('usage') if isinstance(rec.get('usage'), dict) else None
                                rec_cost_usd = (
                                    str(rec['cost_usd']) if isinstance(rec.get('cost_usd'), str) and rec['cost_usd'] else None
                                )
                                rec_cost_basis = (
                                    str(rec['cost_basis'])
                                    if isinstance(rec.get('cost_basis'), str) and rec['cost_basis']
                                    else None
                                )
                                rec_reported_model = str(
                                    rec.get('reported_model')
                                    or cont_row['reported_model']
                                    or cont_row['requested_model']
                                )
                                _persist_exchange_in_conn(
                                    conn,
                                    chat_id=cid,
                                    user_content=str(cont_row['user_content']),
                                    user_provider_content=str(cont_row['user_provider_content']),
                                    assistant_content=interrupt_reason,
                                    assistant_provider_content='',
                                    provider=str(cont_row['provider']),
                                    requested_model=str(cont_row['requested_model']),
                                    reported_model=rec_reported_model,
                                    level=lvl,
                                    assistant_status='error',
                                    finish_reason='interrupted',
                                    request_id=orig_req_id,
                                    request_fingerprint=str(cont_row['request_fingerprint']),
                                    usage=rec_usage,
                                    settlement=None,
                                    user_outgoing_meta=user_og,
                                    assistant_outgoing_meta=None,
                                    user_created_at=str(cont_row['user_created_at']),
                                    assistant_created_at=now(),
                                    user_restore_map=user_rm,
                                    history_provider_updates=hist_updates,
                                    tool_calls=rec_tools or None,
                                    passage_pointers=rec_ptrs or None,
                                    cost_usd_override=rec_cost_usd,
                                    cost_basis_override=rec_cost_basis,
                                    clear_continuation_id=cont_id,
                                    continue_request_id=cont_req_id,
                                    continue_action=str(rec.get('continue_action') or 'continue'),
                                    continue_outcome_type='failed',
                                    continue_error_message=interrupt_reason,
                                )
                                did_recover = True
                                should_delete = True
        except (sqlite3.Error, PrivateChatStorageError) as exc:
            if tolerate_sqlite_error:
                continue
            if isinstance(exc, PrivateChatStorageError):
                raise
            raise PrivateChatStorageError(f'Private chat journal recovery failed: {exc}') from None

        if should_delete:
            _delete_private_journal_file(path)
        if did_recover:
            recovered += 1

    return recovered


def _persist_exchange(
    lib: Any,
    *,
    chat_id: str,
    user_content: str,
    user_provider_content: str,
    assistant_content: str,
    assistant_provider_content: str,
    provider: str,
    requested_model: str,
    reported_model: str,
    level: ChatLevel,
    assistant_status: ChatTurnStatus,
    finish_reason: str | None,
    request_id: str,
    request_fingerprint: str,
    usage: dict[str, Any] | None,
    settlement: AssistantBudgetSettlement | None,
    user_outgoing_meta: dict[str, Any] | None,
    assistant_outgoing_meta: dict[str, Any] | None,
    user_created_at: str,
    assistant_created_at: str,
    user_restore_map: Mapping[str, str] | None = None,
    history_provider_updates: Mapping[str, str] | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    passage_pointers: list[dict[str, Any]] | None = None,
    suggested_selections: list[dict[str, Any]] | None = None,
    citation_drafts: list[dict[str, Any]] | None = None,
    cost_usd_override: str | None = None,
    cost_basis_override: str | None = None,
    clear_continuation_id: str | None = None,
    continue_request_id: str | None = None,
    continue_action: str | None = None,
    continue_outcome_type: str | None = None,
    continue_error_message: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Atomically append the user + assistant turn pair and auto-title if still untitled.

    Never overwrites ``chats.level`` so a concurrent level switch for subsequent turns
    is preserved while the saved turns accurately record the dispatched level.
    """
    state_dir = Path(lib.state)
    with _chat_store_lock(state_dir):
        with _open_chat_db_rw(state_dir) as conn:
            saved_user, saved_asst = _persist_exchange_in_conn(
                conn,
                chat_id=chat_id,
                user_content=user_content,
                user_provider_content=user_provider_content,
                assistant_content=assistant_content,
                assistant_provider_content=assistant_provider_content,
                provider=provider,
                requested_model=requested_model,
                reported_model=reported_model,
                level=level,
                assistant_status=assistant_status,
                finish_reason=finish_reason,
                request_id=request_id,
                request_fingerprint=request_fingerprint,
                usage=usage,
                settlement=settlement,
                user_outgoing_meta=user_outgoing_meta,
                assistant_outgoing_meta=assistant_outgoing_meta,
                user_created_at=user_created_at,
                assistant_created_at=assistant_created_at,
                user_restore_map=user_restore_map,
                history_provider_updates=history_provider_updates,
                tool_calls=tool_calls,
                passage_pointers=passage_pointers,
                suggested_selections=suggested_selections,
                citation_drafts=citation_drafts,
                cost_usd_override=cost_usd_override,
                cost_basis_override=cost_basis_override,
                clear_continuation_id=clear_continuation_id,
                continue_request_id=continue_request_id,
                continue_action=continue_action,
                continue_outcome_type=continue_outcome_type,
                continue_error_message=continue_error_message,
            )

    chat_full = get_private_chat(lib, chat_id)
    turns_by_id = {str(t['id']): t for t in chat_full.get('turns') or [] if isinstance(t, Mapping)}
    out_user = turns_by_id.get(str(saved_user['id'])) or _serialize_turn_row(saved_user, lib=lib)
    out_asst = turns_by_id.get(str(saved_asst['id'])) or _serialize_turn_row(saved_asst, lib=lib)
    return chat_full, out_user, out_asst


def _collect_match_source_pointers(matches: Any) -> list[dict[str, str]]:
    """Collect wording-free primary and overlapping ``additional_sources`` pointers."""
    sources: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    if not isinstance(matches, list):
        return sources
    for item in matches:
        if not isinstance(item, Mapping):
            continue
        candidates: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
        src = item.get('source') if isinstance(item.get('source'), Mapping) else {}
        loc = item.get('locator') if isinstance(item.get('locator'), Mapping) else {}
        candidates.append((src, loc))
        additional = item.get('additional_sources')
        if isinstance(additional, list):
            for extra in additional:
                if not isinstance(extra, Mapping):
                    continue
                esrc = extra.get('source') if isinstance(extra.get('source'), Mapping) else {}
                eloc = extra.get('locator') if isinstance(extra.get('locator'), Mapping) else {}
                candidates.append((esrc, eloc))
        for s_obj, l_obj in candidates:
            entry = {
                'work_title': str(s_obj.get('work_title') or ''),
                'author': str(s_obj.get('author') or ''),
                'locator': str(l_obj.get('display') or ''),
            }
            key = (entry['work_title'], entry['author'], entry['locator'])
            if key not in seen:
                seen.add(key)
                sources.append(entry)
    return sources


def _summarize_outgoing_for_turn(
    *,
    check_id: str,
    decision: str,
    matches: list[dict[str, Any]],
    withheld_count: int,
    removed_count: int,
) -> dict[str, Any] | None:
    """Build wording-free outgoing-check audit metadata stored on a private chat turn."""
    if not matches:
        return None
    return {
        'check_id': check_id,
        'decision': decision,
        'match_count': len(matches),
        'withheld_count': int(withheld_count),
        'removed_count': int(removed_count),
        'sources': _collect_match_source_pointers(matches),
    }


def _outgoing_prompt_payload_from_matches(
    *,
    check_id: str,
    matches: list[dict[str, Any]],
    coverage: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the outgoing-check prompt payload (zero added Local only source wording, no send anyway)."""
    from ..outgoing_check import OUTGOING_DECISIONS

    return {
        'check_id': check_id,
        'match_count': len(matches),
        'matches': matches,
        'allowed_decisions': list(OUTGOING_DECISIONS),
        'allow_send_anyway': False,
        'scope_note': str(coverage.get('scope_note') or ''),
        'coverage': dict(coverage),
    }


def error_payload_from_exception(
    exc: Exception,
    *,
    lib: Any,
    provider_id: str | None = None,
) -> dict[str, Any]:
    """Translate typed backend errors into plain-language structured error payloads."""
    resolved_provider = provider_id
    if resolved_provider is None:
        try:
            resolved_provider = read_assistant_config(Path(lib.state))['provider']
        except (ValueError, OSError):
            resolved_provider = 'openai'
    try:
        meter = assistant_budget_meter(lib)
    except (ValueError, OSError) as meter_exc:
        meter = unavailable_assistant_budget_meter(str(meter_exc), provider=resolved_provider)

    from ..work_record.models import WorkRecordIntegrityError

    recorded_extras: dict[str, Any] = {}
    if getattr(exc, 'recorded_chat', None) is not None:
        recorded_extras['chat'] = getattr(exc, 'recorded_chat')
    if getattr(exc, 'recorded_user_turn', None) is not None:
        recorded_extras['user_turn'] = getattr(exc, 'recorded_user_turn')
    if getattr(exc, 'recorded_assistant_turn', None) is not None:
        recorded_extras['assistant_turn'] = getattr(exc, 'recorded_assistant_turn')
    if getattr(exc, 'recorded_policy', None) is not None:
        recorded_extras['policy'] = getattr(exc, 'recorded_policy')
    if getattr(exc, 'pending_continuation', None) is not None:
        recorded_extras['pending_continuation'] = getattr(exc, 'pending_continuation')

    if isinstance(exc, WorkRecordIntegrityError):
        return {
            'type': 'error',
            'status_code': 409,
            'code': 'work_record_tampered',
            'error': str(exc),
            'budget': meter,
            **recorded_extras,
        }
    if isinstance(exc, AssistantBudgetExceededError):
        return {
            'type': 'error',
            'status_code': 409,
            'code': exc.code,
            'error': exc.user_message,
            'budget_exceeded': exc.to_error_payload()['budget'],
            'budget': meter,
            **recorded_extras,
        }
    if isinstance(exc, AssistantBudgetRequiredError):
        return {
            'type': 'error',
            'status_code': 409,
            'code': exc.code,
            'error': str(exc),
            'budget': meter,
            **recorded_extras,
        }
    if isinstance(exc, AssistantDisabledError):
        return {
            'type': 'error',
            'status_code': 409,
            'code': exc.code,
            'error': str(exc),
            'budget': meter,
            **recorded_extras,
        }
    if isinstance(exc, PaidRequestsDisabledError):
        return {
            'type': 'error',
            'status_code': 409,
            'code': 'paid_requests_disabled',
            'error': str(exc),
            'budget': meter,
            **recorded_extras,
        }
    if isinstance(exc, KeychainError):
        return {
            'type': 'error',
            'status_code': 503,
            'code': 'keychain_error',
            'error': str(exc),
            'budget': meter,
        }
    from ..outgoing_check import (
        OutgoingCheckBypassProhibitedError,
        OutgoingCheckError,
        OutgoingCheckPermissionError,
    )

    if isinstance(exc, OutgoingCheckPermissionError):
        return {
            'type': 'error',
            'status_code': 409,
            'code': 'outgoing_check_permission_error',
            'error': str(exc),
            'budget': meter,
        }
    if isinstance(exc, OutgoingCheckBypassProhibitedError):
        return {
            'type': 'error',
            'status_code': 400,
            'code': 'outgoing_check_bypass_prohibited',
            'error': str(exc),
            'budget': meter,
        }
    if isinstance(exc, ProviderModelUnavailableError):
        return {
            'type': 'error',
            'status_code': 424,
            'code': exc.code,
            'error': exc.user_message,
            'requested_model': exc.requested_model,
            'suggested_level': exc.suggested_level,
            'suggested_model_id': exc.suggested_model_id,
            'suggested_model_label': exc.suggested_model_label,
            'budget': meter,
            **recorded_extras,
        }
    if isinstance(exc, ProviderAuthError):
        return {
            'type': 'error',
            'status_code': 502,
            'code': exc.code,
            'error': exc.user_message,
            'budget': meter,
            **recorded_extras,
        }
    if isinstance(exc, ProviderRateLimitError):
        return {
            'type': 'error',
            'status_code': 429,
            'code': exc.code,
            'error': exc.user_message,
            'retry_after_seconds': exc.retry_after_seconds,
            'budget': meter,
            **recorded_extras,
        }
    if isinstance(exc, ProviderContextTooLongError):
        return {
            'type': 'error',
            'status_code': 400,
            'code': exc.code,
            'error': exc.user_message,
            'budget': meter,
            **recorded_extras,
        }
    if isinstance(exc, (ProviderTimeoutError, ProviderNetworkError, ProviderResponseError, ProviderError)):
        return {
            'type': 'error',
            'status_code': 502,
            'code': exc.code,
            'error': exc.user_message,
            'uncertain_cost': exc.uncertain_cost,
            'budget': meter,
            **recorded_extras,
        }
    if isinstance(exc, PrivateChatNotFoundError):
        return {
            'type': 'error',
            'status_code': 404,
            'code': 'chat_not_found',
            'error': str(exc),
            'budget': meter,
        }
    from ..agent_checkpoint import PolicyStateError

    if isinstance(exc, PolicyStateError):
        return {
            'type': 'error',
            'status_code': 409,
            'code': 'policy_state_error',
            'error': str(exc),
            'budget': meter,
            **recorded_extras,
        }
    if isinstance(exc, PrivateChatConflictError):
        return {
            'type': 'error',
            'status_code': 409,
            'code': exc.code,
            'error': str(exc),
            'budget': meter,
            **recorded_extras,
        }
    if isinstance(exc, PrivateChatStorageError):
        return {
            'type': 'error',
            'status_code': 500,
            'code': exc.code,
            'error': str(exc),
            'budget': meter,
        }
    if isinstance(exc, (OutgoingCheckError, PrivateChatError, ValueError)):
        return {
            'type': 'error',
            'status_code': 400,
            'code': 'invalid_request',
            'error': str(exc),
            'budget': meter,
        }
    return {
        'type': 'error',
        'status_code': 500,
        'code': 'unexpected_error',
        'error': 'The assistant request could not finish. Check AI assistant settings and try again.',
        'budget': meter,
        **recorded_extras,
    }


def _finalize_reservation_once(
    active: _ActiveChatRequest,
    budget: AssistantBudget,
    reservation: AssistantBudgetReservation,
    pricing: ResolvedRequestPricing,
    *,
    action: Literal['settle', 'release', 'uncertain'],
    usage: TokenUsage | None = None,
    cost_basis: Any = 'uncertain_error',
    note: str = '',
) -> AssistantBudgetSettlement | None:
    """Guarantee a single atomic settlement per ``reservation`` without releasing chat busy ownership."""
    res_key = str(getattr(reservation, 'request_id', '') or id(reservation))
    with active.settlement_lock:
        if res_key in active.settled_reservation_ids:
            return None
        active.settled_reservation_ids.add(res_key)
        active.reservation_settled = True
    if action == 'settle' and usage is not None:
        return budget.settle(reservation, pricing, usage)
    if action == 'release':
        return budget.release(reservation, cost_basis=cost_basis, note=note)
    return budget.mark_uncertain(reservation, cost_basis=cost_basis, note=note)


def _accepts_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg:
            return True
    return False


def _retry_ledger_prefix(request_id: str) -> str:
    if len(request_id) <= 140:
        return f'{request_id}:r'
    digest = hashlib.sha256(request_id.encode('utf-8')).hexdigest()[:24]
    return f'chat_retry_{digest}:r'


def _inspect_prior_ledger_request(state_dir: Path, request_id: str) -> tuple[str | None, int]:
    """Return ``(status, next_attempt)`` for an earlier ledger reservation without saved turns."""
    try:
        events = _read_ledger_events(state_dir)
    except (ValueError, OSError):
        return None, 1
    retry_prefix = _retry_ledger_prefix(request_id)
    matching = [
        ev
        for ev in events
        if isinstance(ev.get('request_id'), str)
        and (ev['request_id'] == request_id or ev['request_id'].startswith(retry_prefix))
    ]
    if not matching:
        return None, 1
    by_rid: dict[str, list[dict[str, Any]]] = {}
    for ev in matching:
        by_rid.setdefault(str(ev['request_id']), []).append(ev)
    for rid_events in by_rid.values():
        settles = [ev for ev in rid_events if ev.get('kind') == 'settle']
        if not settles:
            if any(ev.get('kind') == 'reserve' for ev in rid_events):
                return 'uncertain', len(by_rid) + 1
            continue
        last_basis = str(settles[-1].get('cost_basis') or '')
        if not last_basis.startswith('released_'):
            return 'uncertain', len(by_rid) + 1
    return 'released', len(by_rid) + 1


def _dispatch_chat_provider_call(
    *,
    provider_adapter: ProviderAdapter,
    completion_request: CompletionRequest,
    secret: str,
    stream: bool,
    active_req: _ActiveChatRequest,
    is_cancelled: Callable[[], bool],
    streamed_parts: list[str],
    level_label: str,
    clean_req_id: str,
    provider_id: str,
    requested_model_id: str,
) -> Iterator[dict[str, Any] | tuple[str, CompletionResponse]]:
    """Run one provider completion round (streaming or complete) with ContextVar & cancellation safety."""
    if is_cancelled():
        raise ChatRequestCancelledError(
            'Stopped before sending to provider.',
            dispatched=False,
            partial_text='',
        )
    active_req.dispatched = True
    stream_fn = getattr(provider_adapter, 'stream_complete', None)
    response: CompletionResponse | None = None

    if stream and callable(stream_fn):
        event_q: queue.Queue[tuple[str, Any]] = queue.Queue()
        supports_close_hook = _accepts_kwarg(stream_fn, 'register_close_hook')

        def _on_delta(delta_text: str) -> None:
            if isinstance(delta_text, str) and delta_text:
                event_q.put(('delta', delta_text))

        def _run_stream_worker() -> None:
            try:
                kwargs: dict[str, Any] = {
                    'api_key': secret,
                    'on_delta': _on_delta,
                    'cancel_event': active_req.cancel_event,
                }
                if supports_close_hook:
                    kwargs['register_close_hook'] = active_req.add_close_hook
                res = stream_fn(completion_request, **kwargs)
                event_q.put(('done', res))
            except BaseException as worker_exc:
                event_q.put(('error', worker_exc))

        stream_ctx = contextvars.copy_context()
        worker = threading.Thread(target=stream_ctx.run, args=(_run_stream_worker,), daemon=True)
        worker.start()
        announced_receiving = False
        cancelled_at: float | None = None
        while True:
            if is_cancelled():
                if not active_req.cancel_event.is_set():
                    active_req.cancel()
                if cancelled_at is None:
                    cancelled_at = time.monotonic()
            try:
                ev_kind, ev_val = event_q.get(timeout=0.05)
            except queue.Empty:
                if not worker.is_alive():
                    break
                if cancelled_at is not None and (time.monotonic() - cancelled_at) >= 0.25:
                    raise ChatRequestCancelledError(
                        'Stopped while waiting for the assistant reply.',
                        dispatched=True,
                        partial_text=''.join(streamed_parts),
                        usage=None,
                        reported_model=requested_model_id,
                    )
                continue
            if ev_kind == 'delta':
                streamed_parts.append(ev_val)
                if not announced_receiving:
                    announced_receiving = True
                    yield {
                        'type': 'status',
                        'stage': 'receiving',
                        'message': f'Receiving reply from Assistant ({level_label})…',
                        'request_id': clean_req_id,
                    }
                yield {'type': 'delta', 'text': ev_val}
            elif ev_kind == 'done':
                response = ev_val
                break
            elif ev_kind == 'error':
                if isinstance(ev_val, Exception):
                    raise ev_val
                raise RuntimeError('Provider stream stopped unexpectedly.') from ev_val
        worker.join(timeout=0.5)
    else:
        result_box: dict[str, Any] = {}
        done_evt = threading.Event()

        def _run_complete_worker() -> None:
            try:
                result_box['response'] = provider_adapter.complete(
                    completion_request,
                    api_key=secret,
                )
            except BaseException as worker_exc:
                result_box['error'] = worker_exc
            finally:
                done_evt.set()

        complete_ctx = contextvars.copy_context()
        worker = threading.Thread(target=complete_ctx.run, args=(_run_complete_worker,), daemon=True)
        worker.start()
        while not done_evt.wait(timeout=0.05):
            if is_cancelled():
                raise ChatRequestCancelledError(
                    'Stopped while waiting for the assistant reply.',
                    dispatched=True,
                    partial_text='',
                )
        if is_cancelled():
            early_resp = result_box.get('response')
            raise ChatRequestCancelledError(
                'Stopped while waiting for the assistant reply.',
                dispatched=True,
                partial_text='',
                usage=early_resp.usage if isinstance(early_resp, CompletionResponse) else None,
                reported_model=early_resp.model if isinstance(early_resp, CompletionResponse) else requested_model_id,
            )
        if 'error' in result_box:
            err_val = result_box['error']
            if isinstance(err_val, Exception):
                raise err_val
            raise RuntimeError('Provider completion failed unexpectedly.') from err_val
        response = result_box.get('response')

    if not isinstance(response, CompletionResponse):
        raise ProviderResponseError(
            'The provider returned an unreadable reply.',
            provider=provider_id,
            model=requested_model_id,
            uncertain_cost=True,
        )
    yield ('__response__', response)


def stream_private_chat_message(
    lib: Any,
    chat_id: str,
    message: str,
    *,
    level: str | None = None,
    outgoing_decision: str | None = None,
    match_decisions: Mapping[str, str] | None = None,
    stream: bool = True,
    request_id: str | None = None,
    keychain: KeychainBackend | None = None,
    adapter: ProviderAdapter | None = None,
    budget: AssistantBudget | None = None,
    cancel_event: threading.Event | None = None,
) -> Iterator[dict[str, Any]]:
    """Run one private chat turn end-to-end, yielding structured progress/delta/result events.

    Always enforces:
    1. Early active-request registration BEFORE loading history, replay lookup, or preflight
       so overlapping sends serialize cleanly, Stop works immediately, and busy ownership
       stays held until SQLite persistence commits.
    2. Outgoing-text check on BOTH provider-bound history and the new message
       (remove or withhold on every match; zero ``send anyway`` bypass; conversation-unique placeholders).
    3. Explicit assistant consent + Keychain/fallback credential resolution.
    4. Conservative budget reservation via ``AssistantBudget``.
    5. Exact configured provider & level call (no silent substitution, no tools),
       preserving execution ``ContextVar``s into worker threads and true SSE streaming.
    6. Honest budget settlement on completion, provider error, or Stop cancellation.
    """
    from ..outgoing_check import (
        OUTGOING_DECISIONS,
        OutgoingCheckBypassProhibitedError,
        OutgoingCheckError,
        apply_outgoing_decisions,
        check_outgoing_text,
    )

    clean_chat_id = validate_chat_id(chat_id)
    clean_message = validate_chat_message(message)
    clean_req_id = validate_request_id(request_id) if request_id is not None else uid('chat_req')

    # Reject prohibited bypass decisions immediately before touching storage or provider.
    normalized_decision: str | None = None
    if outgoing_decision is not None:
        if not isinstance(outgoing_decision, str) or outgoing_decision.strip().lower() not in OUTGOING_DECISIONS:
            raise OutgoingCheckBypassProhibitedError(
                "Matched Local only text cannot be sent as-is. Choose 'withhold' to replace "
                "matched quotations with placeholders, or 'remove' to remove the matched text before sending."
            )
        normalized_decision = outgoing_decision.strip().lower()
    normalized_match_decisions: dict[str, str] | None = None
    if match_decisions is not None:
        if not isinstance(match_decisions, Mapping):
            raise OutgoingCheckError('match_decisions must map match identifiers to withhold or remove.')
        normalized_match_decisions = {}
        for k, val in match_decisions.items():
            if not isinstance(val, str) or val.strip().lower() not in OUTGOING_DECISIONS:
                raise OutgoingCheckBypassProhibitedError(
                    "Matched Local only text cannot be sent as-is. Choose 'withhold' to replace "
                    "matched quotations with placeholders, or 'remove' to remove the matched text before sending."
                )
            normalized_match_decisions[str(k)] = val.strip().lower()

    # Reconcile any crashed mid-flight continuation, then register active request FIRST
    # (before history load, replay lookup, or preflight) so overlapping tabs never read
    # stale history or allocate colliding quotation numbers, Stop works immediately, and
    # busy ownership stays held until SQLite persistence commits.
    state_dir = Path(lib.state)
    reconcile_private_chat_journal(lib, clean_chat_id)
    active_req = _register_active_request(clean_chat_id, clean_req_id, state_dir=state_dir)
    if cancel_event is not None and cancel_event.is_set():
        active_req.cancel()

    def _is_cancelled() -> bool:
        return active_req.cancel_event.is_set() or (cancel_event is not None and cancel_event.is_set())

    active_budget = budget if budget is not None else AssistantBudget(state_dir)
    reservation: AssistantBudgetReservation | None = None
    pricing: ResolvedRequestPricing | None = None
    streamed_parts: list[str] = []
    user_created_at = now()

    # Track prepared/local values so cancellation after dispatch can still persist accurately.
    prepared_text = clean_message
    local_user_content = clean_message
    user_outgoing_meta: dict[str, Any] | None = None
    user_restore_map_compact: dict[str, str] | None = None
    history_provider_updates: dict[str, str] = {}
    provider_id = 'openai'
    requested_model_id = ''
    level_label = 'Everyday'
    target_level: ChatLevel = 'everyday'
    fingerprint = ''
    conversation_restore: dict[str, str | None] = {}

    def _stopped_pre_dispatch_event(
        settlement_obj: AssistantBudgetSettlement | None = None,
    ) -> dict[str, Any]:
        return {
            'type': 'stopped',
            'dispatched': False,
            'request_id': clean_req_id,
            'message': 'Stopped before sending. Nothing was sent or charged.',
            'chat': get_private_chat(lib, clean_chat_id),
            'user_turn': None,
            'assistant_turn': None,
            'budget': assistant_budget_meter(lib),
            'settlement': settlement_obj.to_dict() if settlement_obj is not None else None,
        }

    try:
        from .course_chat import reconcile_chat_link_journals

        reconcile_chat_link_journals(lib, chat_id=clean_chat_id, raise_on_incomplete=True)
        chat_meta, history_entries, next_placeholder_num, conversation_restore = _load_provider_history(
            lib, clean_chat_id
        )
        conn_check = _open_chat_db_ro(state_dir)
        if conn_check is not None:
            with conn_check:
                existing_cont, _ = _load_pending_continuation_ro(lib, conn_check, clean_chat_id, home_kind='private')
            if existing_cont is not None:
                raise PrivateChatConflictError(
                    'This chat is paused at the tool-step limit. Choose Continue, Answer with what you have, '
                    'or Stop here before sending a new message.',
                    code='continuation_pending',
                )
        raw_cfg = read_assistant_config(state_dir)
        provider_id = str(raw_cfg['provider'])
        target_level = (
            validate_chat_level(level, cfg=raw_cfg)
            if level is not None and str(level).strip()
            else validate_chat_level(chat_meta['level'], cfg=raw_cfg)
        )
        fingerprint = _request_fingerprint(
            clean_chat_id,
            clean_message,
            target_level,
            outgoing_decision=normalized_decision,
            match_decisions=normalized_match_decisions,
        )

        # Idempotent replay check (serialized under active_req ownership).
        replayed = _lookup_existing_request_turns(lib, clean_chat_id, clean_req_id, fingerprint)
        if replayed is not None:
            user_turn, asst_turn = replayed
            meter = assistant_budget_meter(lib)
            if asst_turn.get('status') == 'stopped':
                yield {
                    'type': 'stopped',
                    'dispatched': True,
                    'replayed': True,
                    'request_id': clean_req_id,
                    'message': 'Stopped early. Budget settlement was already recorded for this request.',
                    'chat': get_private_chat(lib, clean_chat_id),
                    'user_turn': user_turn,
                    'assistant_turn': asst_turn,
                    'budget': meter,
                    'settlement': None,
                }
                return
            yield {
                'type': 'done',
                'replayed': True,
                'request_id': clean_req_id,
                'chat': get_private_chat(lib, clean_chat_id),
                'user_turn': user_turn,
                'assistant_turn': asst_turn,
                'budget': meter,
                'settlement': None,
            }
            return

        # Check whether this request_id already hit the budget ledger without saving turns
        # (for example, a prior provider timeout or network failure).
        prior_ledger_outcome, next_attempt = _inspect_prior_ledger_request(state_dir, clean_req_id)
        budget_request_id = clean_req_id
        if prior_ledger_outcome == 'released':
            # Prior attempt failed cleanly before billing ($0); derive a bounded retry ledger ID.
            budget_request_id = f'{_retry_ledger_prefix(clean_req_id)}{next_attempt}'
        elif prior_ledger_outcome == 'uncertain':
            raise PrivateChatConflictError(
                'The previous attempt for this message did not finish and retained its conservative '
                'budget reservation. Send again to start a new attempt.',
                code='previous_attempt_uncertain',
            )

        if _is_cancelled():
            yield _stopped_pre_dispatch_event()
            return

        yield {
            'type': 'status',
            'stage': 'checking',
            'message': 'Checking message and conversation history against indexed Local only sources…',
            'request_id': clean_req_id,
        }

        # Step 1: Outgoing-text check on BOTH provider-bound history and the new message.
        # Prior turns are re-checked against current permissions so a source later marked
        # Local only can never leave the computer on a follow-up turn.
        history_checks: list[tuple[int, str, ChatMessage, dict[str, Any]]] = []
        for hist_idx, (turn_id, hist_msg) in enumerate(history_entries):
            if _is_cancelled():
                yield _stopped_pre_dispatch_event()
                return
            h_check = check_outgoing_text(
                lib,
                text=hist_msg.content,
                input_kind='chat_message',
                project_id=None,
                record_events=False,
                producer='reading_room_ui',
            )
            if h_check['coverage'].get('incomplete') or h_check['truncated']:
                raise OutgoingCheckError(
                    'This outgoing-text check hit a safety limit while re-checking earlier conversation history. '
                    'Start a new private chat before sending.'
                )
            if h_check['match_count'] > 0:
                history_checks.append((hist_idx, turn_id, hist_msg, h_check))

        if _is_cancelled():
            yield _stopped_pre_dispatch_event()
            return

        msg_check = check_outgoing_text(
            lib,
            text=clean_message,
            input_kind='chat_message',
            project_id=None,
            record_events=False,
            producer='reading_room_ui',
        )
        if msg_check['coverage'].get('incomplete') or msg_check['truncated']:
            raise OutgoingCheckError(
                'This outgoing-text check hit a safety limit and could not verify every candidate passage. '
                'Split the message into smaller parts and try again.'
            )

        if _is_cancelled():
            yield _stopped_pre_dispatch_event()
            return

        combined_prompt_matches: list[dict[str, Any]] = []
        history_match_prefix_map: dict[int, str] = {}
        for hist_idx, _turn_id, _hist_msg, h_check in history_checks:
            prefix = f'hist_{hist_idx}_'
            history_match_prefix_map[hist_idx] = prefix
            for m in h_check['matches']:
                cloned = dict(m)
                cloned['match_id'] = f'{prefix}{m["match_id"]}'
                if isinstance(m.get('span'), Mapping):
                    cloned_span = dict(m['span'])
                    cloned_span['draft_location'] = f'Earlier turn {hist_idx + 1}'
                    cloned['span'] = cloned_span
                combined_prompt_matches.append(cloned)
        for m in msg_check['matches']:
            combined_prompt_matches.append(dict(m))

        outbound_history: list[ChatMessage] = [msg for _tid, msg in history_entries]
        new_restore_compact: dict[str, str] = {}

        if combined_prompt_matches:
            if normalized_decision is None and not normalized_match_decisions:
                yield {
                    'type': 'outgoing_check_required',
                    'allow_send_anyway': False,
                    'outgoing_check': _outgoing_prompt_payload_from_matches(
                        check_id=msg_check['check_id'],
                        matches=combined_prompt_matches,
                        coverage=msg_check['coverage'],
                    ),
                    'request_id': clean_req_id,
                }
                return

            if normalized_match_decisions is not None:
                valid_combined_ids = {str(m['match_id']) for m in combined_prompt_matches}
                unknown_ids = sorted(set(normalized_match_decisions.keys()) - valid_combined_ids)
                if unknown_ids:
                    raise OutgoingCheckError(
                        f"Unknown match_id(s) in match_decisions: {', '.join(unknown_ids)}."
                    )
                if normalized_decision is None:
                    missing_ids = [
                        str(m['match_id'])
                        for m in combined_prompt_matches
                        if str(m['match_id']) not in normalized_match_decisions
                    ]
                    if missing_ids:
                        raise OutgoingCheckBypassProhibitedError(
                            'Every matched Local only span must be either withheld or removed '
                            f"(unhandled: {', '.join(missing_ids)})."
                        )

            cursor_placeholder = next_placeholder_num
            total_withheld = 0
            total_removed = 0
            decisions_seen: set[str] = set()

            for hist_idx, turn_id, hist_msg, h_check in history_checks:
                prefix = history_match_prefix_map[hist_idx]
                h_match_decisions: dict[str, str] | None = None
                if normalized_match_decisions is not None:
                    scoped = {
                        k[len(prefix):]: v
                        for k, v in normalized_match_decisions.items()
                        if k.startswith(prefix)
                    }
                    if scoped:
                        h_match_decisions = scoped
                applied_h = apply_outgoing_decisions(
                    h_check['extracted_text'],
                    h_check['matches'],
                    check_id=h_check['check_id'],
                    decision=normalized_decision,
                    match_decisions=h_match_decisions,
                    min_placeholder_number=cursor_placeholder,
                )
                if applied_h['action_required'] or applied_h['prepared_text'] is None:
                    raise OutgoingCheckBypassProhibitedError(
                        'Every matched Local only span in earlier conversation turns must be either '
                        'withheld or removed before sending.'
                    )
                sanitized_h = str(applied_h['prepared_text']).strip()
                if not sanitized_h:
                    sanitized_h = '[Earlier turn text removed before sending]'
                outbound_history[hist_idx] = ChatMessage(role=hist_msg.role, content=sanitized_h)
                history_provider_updates[turn_id] = sanitized_h
                total_withheld += int(applied_h['withheld_count'])
                total_removed += int(applied_h['removed_count'])
                if applied_h['decision'] in ('withhold', 'remove', 'mixed'):
                    decisions_seen.add(str(applied_h['decision']))
                h_compact = _compact_restore_map_payload(applied_h.get('restore_map'))
                if h_compact:
                    new_restore_compact.update(h_compact)
                    max_used = _merge_placeholder_entries(conversation_restore, h_compact)
                    cursor_placeholder = max(cursor_placeholder, max_used + 1)

            if msg_check['match_count'] > 0:
                msg_match_decisions: dict[str, str] | None = None
                if normalized_match_decisions is not None:
                    msg_ids = {str(m['match_id']) for m in msg_check['matches']}
                    scoped_msg = {
                        k: v for k, v in normalized_match_decisions.items() if k in msg_ids
                    }
                    if scoped_msg:
                        msg_match_decisions = scoped_msg
                applied_msg = apply_outgoing_decisions(
                    msg_check['extracted_text'],
                    msg_check['matches'],
                    check_id=msg_check['check_id'],
                    decision=normalized_decision,
                    match_decisions=msg_match_decisions,
                    min_placeholder_number=cursor_placeholder,
                )
                prepared_text = str(applied_msg['prepared_text'] or '')
                local_user_content = str(applied_msg['baseline_text'] or '')
                total_withheld += int(applied_msg['withheld_count'])
                total_removed += int(applied_msg['removed_count'])
                if applied_msg['decision'] in ('withhold', 'remove', 'mixed'):
                    decisions_seen.add(str(applied_msg['decision']))
                m_compact = _compact_restore_map_payload(applied_msg.get('restore_map'))
                if m_compact:
                    new_restore_compact.update(m_compact)
                    max_used = _merge_placeholder_entries(conversation_restore, m_compact)
                    cursor_placeholder = max(cursor_placeholder, max_used + 1)
            else:
                prepared_text = clean_message
                local_user_content = clean_message

            if not prepared_text.strip():
                raise PrivateChatError(
                    'Removing the matched Local only text left nothing to send. '
                    'Edit your message before trying again.'
                )

            if new_restore_compact:
                user_restore_map_compact = new_restore_compact
            overall_decision = (
                'mixed'
                if (total_withheld > 0 and total_removed > 0) or 'mixed' in decisions_seen
                else ('withhold' if total_withheld > 0 else 'remove')
            )
            user_outgoing_meta = _summarize_outgoing_for_turn(
                check_id=msg_check['check_id'],
                decision=overall_decision,
                matches=combined_prompt_matches,
                withheld_count=total_withheld,
                removed_count=total_removed,
            )

        if _is_cancelled():
            yield _stopped_pre_dispatch_event()
            return

        # Step 2: Fail-closed consent, credential, and exact model resolution.
        cfg, active_settings_model, secret = require_assistant_allowed(lib, keychain=keychain)
        target_level = (
            validate_chat_level(level, cfg=cfg)
            if level is not None and str(level).strip()
            else validate_chat_level(chat_meta['level'], cfg=cfg)
        )
        model_info = _resolve_chat_model(cfg, target_level)
        provider_id = model_info['provider']
        requested_model_id = model_info['model_id']
        level_label = model_info['level_label']

        from .research_tools import LIBRARY_RESEARCH_TOOL_DEFINITIONS, run_research_tool_loop
        from .step_cap import ToolStepCap

        completion_messages = (*outbound_history, ChatMessage(role='user', content=prepared_text))
        completion_request = CompletionRequest(
            model=requested_model_id,
            messages=completion_messages,
            system_prompt=BASE_INSTRUCTIONS_TEXT,
            tools=LIBRARY_RESEARCH_TOOL_DEFINITIONS,
            structured_output=None,
            max_output_tokens=int(model_info['default_max_output_tokens']),
        )

        provider_adapter = _resolve_adapter(lib, provider_id, adapter)
        validate_fn = getattr(provider_adapter, 'validate_request', None)
        if callable(validate_fn):
            validate_fn(completion_request)
        validate_sendable_completion_request(completion_request)

        expected_pricing = resolve_request_pricing(cfg, active_settings_model, completion_request)

        def _recheck_under_lock() -> None:
            if _is_cancelled():
                raise ChatRequestCancelledError('Stopped before sending.', dispatched=False)
            latest_cfg = read_assistant_config(state_dir)
            if latest_cfg['enabled'] is not True:
                raise AssistantDisabledError(
                    'The in-app AI assistant is turned off. Turn it on in AI assistant settings '
                    'before sending assistant requests.'
                )
            if latest_cfg['provider'] != cfg['provider']:
                raise PrivateChatError(
                    'AI assistant provider settings changed while preparing this message. Please try again.'
                )
            latest_pricing = resolve_request_pricing(
                latest_cfg,
                active_model_selection(latest_cfg),
                completion_request,
            )
            if latest_pricing != expected_pricing:
                raise PrivateChatError(
                    'AI assistant model pricing changed while preparing this message. Please try again.'
                )

        if _is_cancelled():
            yield _stopped_pre_dispatch_event()
            return

        # Step 3: Reserve conservatively against the separate assistant monthly budget.
        reservation, pricing = active_budget.reserve(
            cfg,
            active_settings_model,
            completion_request,
            request_id=budget_request_id,
            before_reserve=_recheck_under_lock,
        )

        # Re-check consent & cancellation right before dispatching to the provider.
        if _is_cancelled():
            settlement = _finalize_reservation_once(
                active_req,
                active_budget,
                reservation,
                pricing,
                action='release',
                cost_basis='released_pre_dispatch',
                note='Stopped by user before sending to provider.',
            )
            yield _stopped_pre_dispatch_event(settlement)
            return

        latest_cfg = read_assistant_config(state_dir)
        if latest_cfg['enabled'] is not True:
            raise AssistantDisabledError(
                'The in-app AI assistant is turned off. Turn it on in AI assistant settings '
                'before sending assistant requests.'
            )
        require_paid_requests_allowed('In-app AI assistant request')

        yield {
            'type': 'status',
            'stage': 'waiting',
            'message': f'Waiting for Assistant ({level_label})…',
            'request_id': clean_req_id,
            'provider': provider_id,
            'model': requested_model_id,
            'level': target_level,
            'level_label': level_label,
        }

        def _track_active_res(
            next_res: AssistantBudgetReservation | None,
            next_prc: ResolvedRequestPricing | None,
        ) -> None:
            nonlocal reservation, pricing
            reservation = next_res
            pricing = next_prc

        # Step 4: Multi-step pointer-only research tool loop under configured ToolStepCap.
        step_cap = ToolStepCap.for_library(lib)
        loop_outcome_kind: str | None = None
        loop_outcome: dict[str, Any] | None = None
        for item in run_research_tool_loop(
            lib,
            chat_id=clean_chat_id,
            project_id=None,
            parent_turn_id=None,
            request_id=clean_req_id,
            budget_request_id=budget_request_id,
            provider_id=provider_id,
            requested_model_id=requested_model_id,
            level_label=level_label,
            target_level=target_level,
            system_prompt=BASE_INSTRUCTIONS_TEXT,
            max_output_tokens=int(model_info['default_max_output_tokens']),
            messages=list(completion_messages),
            pending_tool_calls=[],
            step_cap=step_cap,
            provider_adapter=provider_adapter,
            secret=secret,
            cfg=cfg,
            active_settings_model=active_settings_model,
            active_budget=active_budget,
            dispatch_fn=_dispatch_chat_provider_call,
            active_req=active_req,
            is_cancelled=_is_cancelled,
            stream=stream,
            streamed_parts=streamed_parts,
            initial_reservation=reservation,
            initial_pricing=pricing,
            starting_round=0,
            on_active_reservation_change=_track_active_res,
        ):
            if isinstance(item, tuple) and item[0] in ('__completed__', '__ask_to_continue__'):
                loop_outcome_kind, loop_outcome = item[0], item[1]
            else:
                assert isinstance(item, dict)
                yield item

        if loop_outcome_kind == '__ask_to_continue__' and loop_outcome is not None:
            cont_id = _save_pending_continuation(
                state_dir,
                chat_id=clean_chat_id,
                home_kind='private',
                project_id=None,
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                user_turn_id=None,
                parent_turn_id=None,
                regenerates_turn_id=None,
                user_content=local_user_content,
                user_provider_content=prepared_text,
                user_outgoing_meta=user_outgoing_meta,
                user_restore_map=user_restore_map_compact,
                history_provider_updates=history_provider_updates or None,
                user_created_at=user_created_at,
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=str(loop_outcome.get('reported_model') or requested_model_id),
                level=target_level,
                instruction_version=BASE_INSTRUCTIONS_VERSION,
                state_payload=loop_outcome['continuation_state'],
            )
            chat_full = get_private_chat(lib, clean_chat_id)
            meter = assistant_budget_meter(lib)
            yield {
                'type': 'ask_to_continue',
                'request_id': clean_req_id,
                'continuation_id': cont_id,
                'decision': loop_outcome['decision'],
                'pending_continuation': chat_full.get('pending_continuation'),
                'chat': chat_full,
                'budget': meter,
                'message': str(loop_outcome['decision'].get('prompt_message') or 'Tool-step limit reached.'),
            }
            return

        if loop_outcome_kind != '__completed__' or loop_outcome is None:
            raise PrivateChatError('The private chat request ended without producing a reply.')

        response = loop_outcome['response']
        settlement = loop_outcome.get('settlement')
        provider_reply_text = str(loop_outcome['provider_reply_text'])
        tool_calls_saved = list(loop_outcome.get('tool_calls') or [])
        pointers_saved = list(loop_outcome.get('passage_pointers') or [])
        suggestions_saved = list(loop_outcome.get('suggested_selections') or [])
        citation_drafts_saved = list(loop_outcome.get('citation_drafts') or [])

        # Locally restore unambiguous conversation-wide withheld quotation placeholders
        # ONLY in display text, keeping ``provider_content`` sanitized across turns.
        display_reply_text = provider_reply_text
        assistant_outgoing_meta: dict[str, Any] | None = None
        if conversation_restore and provider_reply_text:
            restored_text, restored_count = _restore_conversation_placeholders(
                provider_reply_text,
                conversation_restore,
            )
            if restored_count > 0:
                display_reply_text = restored_text
                assistant_outgoing_meta = {
                    'restored_withheld_count': restored_count,
                }

        assistant_created_at = now()
        chat_full, user_turn, asst_turn = _persist_exchange(
            lib,
            chat_id=clean_chat_id,
            user_content=local_user_content,
            user_provider_content=prepared_text,
            assistant_content=display_reply_text,
            assistant_provider_content=provider_reply_text,
            provider=response.provider or provider_id,
            requested_model=requested_model_id,
            reported_model=str(loop_outcome.get('reported_model') or requested_model_id),
            level=target_level,
            assistant_status='completed',
            finish_reason=loop_outcome.get('finish_reason'),
            request_id=clean_req_id,
            request_fingerprint=fingerprint,
            usage=loop_outcome.get('usage'),
            settlement=settlement,
            user_outgoing_meta=user_outgoing_meta,
            assistant_outgoing_meta=assistant_outgoing_meta,
            user_created_at=user_created_at,
            assistant_created_at=assistant_created_at,
            user_restore_map=user_restore_map_compact,
            history_provider_updates=history_provider_updates or None,
            tool_calls=tool_calls_saved or None,
            passage_pointers=pointers_saved or None,
            suggested_selections=suggestions_saved or None,
            citation_drafts=citation_drafts_saved or None,
            cost_usd_override=loop_outcome.get('cost_usd'),
            cost_basis_override=loop_outcome.get('cost_basis'),
        )
        meter = assistant_budget_meter(lib)
        yield {
            'type': 'done',
            'replayed': False,
            'request_id': clean_req_id,
            'chat': chat_full,
            'user_turn': user_turn,
            'assistant_turn': asst_turn,
            'budget': meter,
            'settlement': settlement.to_dict() if settlement is not None else None,
        }

    except ChatRequestCancelledError as exc:
        settlement: AssistantBudgetSettlement | None = getattr(exc, 'last_settlement', None)
        if reservation is not None and pricing is not None:
            if not exc.dispatched and not active_req.dispatched:
                settlement = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    reservation,
                    pricing,
                    action='release',
                    cost_basis='released_pre_dispatch',
                    note='Stopped by user before sending to provider.',
                )
            elif isinstance(exc.usage, TokenUsage) and exc.usage.complete:
                settlement = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    reservation,
                    pricing,
                    action='settle',
                    usage=exc.usage,
                )
            else:
                settlement = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    reservation,
                    pricing,
                    action='uncertain',
                    cost_basis='uncertain_error',
                    note='Stopped by user during generation; conservative reservation retained.',
                )
        dispatched = bool(exc.dispatched or active_req.dispatched)
        if dispatched:
            partial_provider = exc.partial_text or ''.join(streamed_parts)
            display_partial = partial_provider
            asst_og_meta: dict[str, Any] | None = None
            if conversation_restore and partial_provider:
                restored_text, restored_count = _restore_conversation_placeholders(
                    partial_provider,
                    conversation_restore,
                )
                if restored_count > 0:
                    display_partial = restored_text
                    asst_og_meta = {'restored_withheld_count': restored_count}
            if not display_partial.strip():
                display_partial = 'Stopped before a reply arrived.'
            acc_tools = getattr(exc, 'accumulated_tool_calls', None)
            acc_ptrs = getattr(exc, 'accumulated_pointers', None)
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None)
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None)
            acc_usage = getattr(exc, 'accumulated_usage', None)
            usage_dict = (
                acc_usage.to_dict()
                if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0
                else (exc.usage.to_dict() if isinstance(exc.usage, TokenUsage) else None)
            )
            chat_full, user_turn, asst_turn = _persist_exchange(
                lib,
                chat_id=clean_chat_id,
                user_content=local_user_content,
                user_provider_content=prepared_text,
                assistant_content=display_partial,
                assistant_provider_content=partial_provider,
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=exc.reported_model or requested_model_id,
                level=target_level,
                assistant_status='stopped',
                finish_reason='cancelled',
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                usage=usage_dict,
                settlement=settlement,
                user_outgoing_meta=user_outgoing_meta,
                assistant_outgoing_meta=asst_og_meta,
                user_created_at=user_created_at,
                assistant_created_at=now(),
                user_restore_map=user_restore_map_compact,
                history_provider_updates=history_provider_updates or None,
                tool_calls=list(acc_tools) if acc_tools else None,
                passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                suggested_selections=list(acc_suggs) if acc_suggs else None,
                citation_drafts=list(acc_drafts) if acc_drafts else None,
                cost_usd_override=getattr(exc, 'accumulated_cost_usd', None),
                cost_basis_override=getattr(exc, 'accumulated_cost_basis', None),
            )
            honest_note = (
                'Stopped early. Budget settled to provider-reported usage.'
                if settlement is not None and settlement.cost_basis == 'actual'
                else 'Stopped early. Because the request had already been sent, the conservative budget reservation was retained.'
            )
            yield {
                'type': 'stopped',
                'dispatched': True,
                'request_id': clean_req_id,
                'message': honest_note,
                'chat': chat_full,
                'user_turn': user_turn,
                'assistant_turn': asst_turn,
                'budget': assistant_budget_meter(lib),
                'settlement': settlement.to_dict() if settlement is not None else None,
            }
        else:
            yield _stopped_pre_dispatch_event(settlement)

    except AssistantBudgetExceededError as exc:
        if reservation is not None and pricing is not None:
            _finalize_reservation_once(
                active_req,
                active_budget,
                reservation,
                pricing,
                action='release',
                cost_basis='released_pre_dispatch',
                note=str(exc),
            )
        resumable_state = getattr(exc, 'resumable_continuation_state', None)
        if isinstance(resumable_state, Mapping):
            _save_pending_continuation(
                state_dir,
                chat_id=clean_chat_id,
                home_kind='private',
                project_id=None,
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                user_turn_id=None,
                parent_turn_id=None,
                regenerates_turn_id=None,
                user_content=local_user_content,
                user_provider_content=prepared_text,
                user_outgoing_meta=user_outgoing_meta,
                user_restore_map=user_restore_map_compact,
                history_provider_updates=history_provider_updates or None,
                user_created_at=user_created_at,
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=str(resumable_state.get('reported_model') or requested_model_id),
                level=target_level,
                instruction_version=BASE_INSTRUCTIONS_VERSION,
                state_payload=dict(resumable_state),
            )
            chat_full = get_private_chat(lib, clean_chat_id)
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'pending_continuation', chat_full.get('pending_continuation'))
        raise

    except (AssistantDisabledError, PaidRequestsDisabledError) as exc:
        if reservation is not None and pricing is not None:
            _finalize_reservation_once(
                active_req,
                active_budget,
                reservation,
                pricing,
                action='release',
                cost_basis='released_pre_dispatch',
                note=str(exc),
            )
        raise

    except ProviderError as exc:
        if reservation is not None and pricing is not None:
            confirmed_free, basis = _is_confirmed_non_billed_provider_error(exc)
            if confirmed_free:
                _finalize_reservation_once(
                    active_req,
                    active_budget,
                    reservation,
                    pricing,
                    action='release',
                    cost_basis=basis,
                    note=str(exc),
                )
            elif (
                isinstance(exc.usage, TokenUsage)
                and exc.usage.complete
                and not exc.uncertain_cost
            ):
                _finalize_reservation_once(
                    active_req,
                    active_budget,
                    reservation,
                    pricing,
                    action='settle',
                    usage=exc.usage,
                )
            else:
                _finalize_reservation_once(
                    active_req,
                    active_budget,
                    reservation,
                    pricing,
                    action='uncertain',
                    cost_basis=basis,
                    note=str(exc),
                )
        raise

    except BaseException as exc:
        if reservation is not None and pricing is not None:
            if not active_req.dispatched:
                _finalize_reservation_once(
                    active_req,
                    active_budget,
                    reservation,
                    pricing,
                    action='release',
                    cost_basis='released_pre_dispatch',
                    note=f'Interrupted before dispatch ({type(exc).__name__}); reservation released.',
                )
            else:
                _finalize_reservation_once(
                    active_req,
                    active_budget,
                    reservation,
                    pricing,
                    action='uncertain',
                    cost_basis='uncertain_error',
                    note=f'Interrupted ({type(exc).__name__}); conservative reservation retained.',
                )
        raise

    finally:
        _unregister_active_request(active_req)


def send_private_chat_message(
    lib: Any,
    chat_id: str,
    message: str,
    *,
    level: str | None = None,
    outgoing_decision: str | None = None,
    match_decisions: Mapping[str, str] | None = None,
    request_id: str | None = None,
    keychain: KeychainBackend | None = None,
    adapter: ProviderAdapter | None = None,
    budget: AssistantBudget | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Run one private chat turn all-at-once and return the final structured response."""
    final_event: dict[str, Any] | None = None
    for event in stream_private_chat_message(
        lib,
        chat_id,
        message,
        level=level,
        outgoing_decision=outgoing_decision,
        match_decisions=match_decisions,
        stream=False,
        request_id=request_id,
        keychain=keychain,
        adapter=adapter,
        budget=budget,
        cancel_event=cancel_event,
    ):
        ev_type = event.get('type')
        if ev_type in ('outgoing_check_required', 'ask_to_continue', 'done', 'stopped'):
            final_event = event
    if final_event is None:
        raise PrivateChatError('The private chat request ended without producing a result.')
    if final_event['type'] == 'outgoing_check_required':
        return {
            'status': 'outgoing_check_required',
            'allow_send_anyway': False,
            'outgoing_check': final_event['outgoing_check'],
            'pending_continuation': None,
            'request_id': final_event['request_id'],
            'chat': None,
            'user_turn': None,
            'assistant_turn': None,
            'budget': None,
            'settlement': None,
            'message': 'Review matched Local only text before sending.',
        }
    if final_event['type'] == 'ask_to_continue':
        return {
            'status': 'ask_to_continue',
            'allow_send_anyway': False,
            'outgoing_check': None,
            'pending_continuation': final_event['pending_continuation'],
            'request_id': final_event.get('request_id') or request_id or '',
            'chat': final_event['chat'],
            'user_turn': None,
            'assistant_turn': None,
            'budget': final_event['budget'],
            'settlement': None,
            'message': final_event['message'],
        }
    if final_event['type'] == 'stopped':
        return {
            'status': 'stopped',
            'allow_send_anyway': False,
            'outgoing_check': None,
            'pending_continuation': None,
            'request_id': final_event.get('request_id') or request_id or '',
            'chat': final_event['chat'],
            'user_turn': final_event['user_turn'],
            'assistant_turn': final_event['assistant_turn'],
            'budget': final_event['budget'],
            'settlement': final_event['settlement'],
            'message': final_event['message'],
        }
    return {
        'status': 'completed',
        'allow_send_anyway': False,
        'outgoing_check': None,
        'pending_continuation': None,
        'request_id': final_event.get('request_id') or final_event['assistant_turn']['request_id'] or '',
        'chat': final_event['chat'],
        'user_turn': final_event['user_turn'],
        'assistant_turn': final_event['assistant_turn'],
        'budget': final_event['budget'],
        'settlement': final_event['settlement'],
        'message': 'Assistant replied.',
    }

def stream_continue_private_chat(
    lib: Any,
    chat_id: str,
    continuation_id: str,
    *,
    action: str = 'continue',
    stream: bool = True,
    request_id: str | None = None,
    keychain: KeychainBackend | None = None,
    adapter: ProviderAdapter | None = None,
    budget: AssistantBudget | None = None,
    cancel_event: threading.Event | None = None,
) -> Iterator[dict[str, Any]]:
    """Resume, finish-now, or stop a private chat paused at the tool-step cap."""
    from ..agent_checkpoint import PolicyStateError
    from .research_tools import (
        _combine_cost_basis,
        assert_wording_sources_still_allowed,
        deserialize_chat_messages,
        deserialize_tool_calls,
        run_research_tool_loop,
    )
    from .step_cap import ToolStepCap

    clean_chat_id = validate_chat_id(chat_id)
    clean_cont_id = validate_continuation_id(continuation_id)
    clean_action = validate_continue_action(action)
    clean_req_id = validate_request_id(request_id) if request_id is not None else uid('chat_cont')

    state_dir = Path(lib.state)
    reconcile_private_chat_journal(lib, clean_chat_id)
    active_req = _register_active_request(clean_chat_id, clean_req_id, state_dir=state_dir)
    if cancel_event is not None and cancel_event.is_set():
        active_req.cancel()

    def _is_cancelled() -> bool:
        return active_req.cancel_event.is_set() or (cancel_event is not None and cancel_event.is_set())

    active_budget = budget if budget is not None else AssistantBudget(state_dir)
    reservation: AssistantBudgetReservation | None = None
    pricing: ResolvedRequestPricing | None = None
    streamed_parts: list[str] = []
    resumed_progress = False
    terminal_turn_committed = False
    paused_again = False
    cont_loaded = False
    attempt_journal_path = _private_continue_journal_path(state_dir, clean_chat_id, clean_req_id)
    attempt_written = False
    attempt_payload: dict[str, Any] = {}

    # Placeholders initialized before try so error handlers can safely read them after cont_loaded=True.
    prior_tools: list[dict[str, Any]] = []
    prior_ptrs: list[dict[str, Any]] = []
    prior_suggs: list[dict[str, Any]] = []
    prior_drafts: list[dict[str, Any]] = []
    prior_usage = TokenUsage(input_tokens=0, output_tokens=0, total_tokens=0, complete=True)
    prior_cost_usd = Decimal('0')
    prior_cost_bases: list[str] = []
    provider_id = 'openai'
    requested_model_id = ''
    reported_model_id = ''
    target_level: ChatLevel = 'everyday'
    orig_req_id = ''
    orig_fp = ''
    local_user_content = ''
    prepared_text = ''
    user_outgoing_meta: dict[str, Any] | None = None
    user_restore_map: dict[str, str] | None = None
    history_provider_updates: dict[str, str] | None = None
    user_created_at = now()
    conversation_restore: dict[str, str | None] = {}

    try:
        conn = _open_chat_db_ro(state_dir)
        if conn is None:
            raise PrivateChatNotFoundError('That private chat was not found.')
        receipt_row: sqlite3.Row | None = None
        with conn:
            _, cont_row = _load_pending_continuation_ro(lib, conn, clean_chat_id, home_kind='private')
            if cont_row is None or str(cont_row['id']) != clean_cont_id:
                receipt_row = _lookup_continue_receipt_ro(conn, clean_chat_id, clean_cont_id)
        if cont_row is None or str(cont_row['id']) != clean_cont_id:
            if receipt_row is not None and str(receipt_row['request_id']) == clean_req_id:
                if str(receipt_row['action']) != clean_action:
                    raise PrivateChatConflictError(
                        'That continue request ID was already used for a different action.',
                        code='continue_request_conflict',
                    )
                rec_outcome = str(receipt_row['outcome_type'])
                chat_now = get_private_chat(lib, clean_chat_id)
                meter = assistant_budget_meter(lib)
                if rec_outcome == 'ask_to_continue':
                    next_cid = str(receipt_row['next_continuation_id'] or '')
                    pending_now = chat_now.get('pending_continuation')
                    if isinstance(pending_now, Mapping) and str(pending_now.get('id') or '') == next_cid:
                        yield {
                            'type': 'ask_to_continue',
                            'replayed': True,
                            'request_id': clean_req_id,
                            'continuation_id': next_cid,
                            'decision': pending_now['decision'],
                            'pending_continuation': pending_now,
                            'chat': chat_now,
                            'budget': meter,
                            'message': str(pending_now['decision'].get('prompt_message') or 'Tool-step limit reached.'),
                        }
                        return
                elif rec_outcome in ('done', 'stopped'):
                    u_tid = str(receipt_row['user_turn_id'] or '')
                    a_tid = str(receipt_row['assistant_turn_id'] or '')
                    u_turn = next((t for t in chat_now['turns'] if t['id'] == u_tid), None)
                    a_turn = next((t for t in chat_now['turns'] if t['id'] == a_tid), None)
                    if a_turn is not None:
                        if rec_outcome == 'stopped':
                            yield {
                                'type': 'stopped',
                                'replayed': True,
                                'dispatched': True,
                                'request_id': clean_req_id,
                                'message': 'Stopped at the tool-step limit. Earlier completed steps were already settled.',
                                'chat': chat_now,
                                'user_turn': u_turn,
                                'assistant_turn': a_turn,
                                'budget': meter,
                                'settlement': None,
                            }
                        else:
                            yield {
                                'type': 'done',
                                'replayed': True,
                                'request_id': clean_req_id,
                                'chat': chat_now,
                                'user_turn': u_turn,
                                'assistant_turn': a_turn,
                                'budget': meter,
                                'settlement': None,
                            }
                        return
                elif rec_outcome == 'failed':
                    raise PrivateChatConflictError(
                        str(
                            receipt_row['error_message']
                            or 'That continued research request already failed. Send a fresh message to try again.'
                        ),
                        code='continue_already_failed',
                    )
            raise PrivateChatNotFoundError('That paused tool-step continuation was not found or already finished.')
        if _is_cancelled():
            yield {
                'type': 'stopped',
                'dispatched': False,
                'request_id': clean_req_id,
                'message': 'Stopped before continuing. Paused research steps were kept.',
                'chat': get_private_chat(lib, clean_chat_id),
                'user_turn': None,
                'assistant_turn': None,
                'budget': assistant_budget_meter(lib),
                'settlement': None,
            }
            return

        state_obj = _parse_optional_json_dict(cont_row['state_json'], 'chat continuation') or {}
        step_cap = ToolStepCap.from_dict(state_obj.get('step_cap'))
        pause_reason = str(state_obj.get('pause_reason') or 'step_cap')
        messages = deserialize_chat_messages(state_obj.get('messages'))
        pending_calls = deserialize_tool_calls(state_obj.get('pending_tool_calls'))
        prior_tools = list(state_obj.get('tool_calls') or [])
        prior_ptrs = list(state_obj.get('passage_pointers') or [])
        prior_suggs = list(state_obj.get('suggested_selections') or [])
        prior_drafts = list(state_obj.get('citation_drafts') or [])
        prior_wording_work_ids = [
            str(w).strip()
            for w in (state_obj.get('wording_source_work_ids') or [])
            if isinstance(w, str) and w.strip()
        ]
        usage_raw = state_obj.get('usage_totals') if isinstance(state_obj.get('usage_totals'), dict) else {}
        prior_usage = TokenUsage(
            input_tokens=int(usage_raw.get('input_tokens') or 0),
            output_tokens=int(usage_raw.get('output_tokens') or 0),
            total_tokens=int(usage_raw.get('total_tokens') or 0),
            cached_input_tokens=int(usage_raw.get('cached_input_tokens') or 0),
            cache_creation_input_tokens=int(usage_raw.get('cache_creation_input_tokens') or 0),
            reasoning_tokens=int(usage_raw.get('reasoning_tokens') or 0),
            complete=bool(usage_raw.get('complete', True)),
        )
        prior_cost_usd = Decimal(str(state_obj.get('cost_usd_total') or '0'))
        prior_cost_bases = list(state_obj.get('cost_bases') or [])
        starting_round = int(state_obj.get('provider_round') or 1)
        provider_id = str(cont_row['provider'])
        requested_model_id = str(cont_row['requested_model'])
        reported_model_id = str(cont_row['reported_model'] or requested_model_id)
        target_level = str(cont_row['level'])  # type: ignore[assignment]
        level_label = _level_label(target_level)
        orig_req_id = str(cont_row['request_id'])
        orig_fp = str(cont_row['request_fingerprint'])
        local_user_content = str(cont_row['user_content'])
        prepared_text = str(cont_row['user_provider_content'])
        user_outgoing_meta = _parse_optional_json_dict(cont_row['user_outgoing_check_json'], 'continuation outgoing')
        user_restore_map_raw = _parse_optional_json_dict(cont_row['user_restore_map_json'], 'continuation restore map')
        user_restore_map = (
            {str(k): str(v) for k, v in user_restore_map_raw.items()}
            if isinstance(user_restore_map_raw, dict)
            else None
        )
        hist_updates_raw = _parse_optional_json_dict(
            cont_row['history_provider_updates_json'], 'continuation history updates'
        )
        history_provider_updates = (
            {str(k): str(v) for k, v in hist_updates_raw.items()}
            if isinstance(hist_updates_raw, dict)
            else None
        )
        user_created_at = str(cont_row['user_created_at'])
        _, _, _, conversation_restore = _load_provider_history(lib, clean_chat_id)
        if user_restore_map:
            _merge_placeholder_entries(conversation_restore, user_restore_map)
        cont_loaded = True

        if clean_action == 'stop':
            chat_full, user_turn, asst_turn = _persist_exchange(
                lib,
                chat_id=clean_chat_id,
                user_content=local_user_content,
                user_provider_content=prepared_text,
                assistant_content='Stopped at the tool-step limit by user.',
                assistant_provider_content='',
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=reported_model_id,
                level=target_level,
                assistant_status='stopped',
                finish_reason='step_cap_stopped',
                request_id=orig_req_id,
                request_fingerprint=orig_fp,
                usage=prior_usage.to_dict() if prior_usage.total_tokens > 0 else None,
                settlement=None,
                user_outgoing_meta=user_outgoing_meta,
                assistant_outgoing_meta=None,
                user_created_at=user_created_at,
                assistant_created_at=now(),
                user_restore_map=user_restore_map,
                history_provider_updates=history_provider_updates,
                tool_calls=prior_tools or None,
                passage_pointers=prior_ptrs or None,
                suggested_selections=prior_suggs or None,
                citation_drafts=prior_drafts or None,
                cost_usd_override=format(prior_cost_usd, 'f') if prior_cost_bases else None,
                cost_basis_override=_combine_cost_basis(prior_cost_bases),
                clear_continuation_id=clean_cont_id,
                continue_request_id=clean_req_id,
                continue_action=clean_action,
                continue_outcome_type='stopped',
            )
            terminal_turn_committed = True
            yield {
                'type': 'stopped',
                'dispatched': True,
                'request_id': clean_req_id,
                'message': 'Stopped at the tool-step limit. Earlier completed steps were already settled.',
                'chat': chat_full,
                'user_turn': user_turn,
                'assistant_turn': asst_turn,
                'budget': assistant_budget_meter(lib),
                'settlement': None,
            }
            return

        if clean_action == 'continue':
            cur_decision = step_cap.check_next_step()
            if pause_reason == 'budget_exceeded' and not cur_decision.ask_to_continue:
                pass
            else:
                if not cur_decision.can_continue:
                    raise PrivateChatConflictError(
                        str(cur_decision.prompt_message or 'The maximum tool-step limit for one question was reached.'),
                        code='step_cap_hard_limit',
                    )
                step_cap.grant_continuation()

        # Invariant 5: fail closed if ANY source read during earlier tool calls became Local only
        # (both structured source-permission revalidation AND outgoing-text check).
        assert_wording_sources_still_allowed(
            lib,
            prior_wording_work_ids,
            messages=messages,
            project_id=None,
        )
        _check_continuation_messages_outgoing_safe(lib, messages)

        cfg, active_settings_model, secret = require_assistant_allowed(lib, keychain=keychain)
        if cfg['provider'] != provider_id:
            raise PrivateChatConflictError(
                'The active AI provider changed while this chat was paused. Stop here and send a fresh message.',
                code='provider_changed_during_pause',
            )
        model_info = _resolve_chat_model(cfg, target_level)
        if model_info['model_id'] != requested_model_id:
            raise PrivateChatConflictError(
                'The configured model for this level changed while this chat was paused. Stop here and send a fresh message.',
                code='model_changed_during_pause',
            )
        provider_adapter = _resolve_adapter(lib, provider_id, adapter)

        def _track_active_res(
            next_res: AssistantBudgetReservation | None,
            next_prc: ResolvedRequestPricing | None,
        ) -> None:
            nonlocal reservation, pricing
            reservation = next_res
            pricing = next_prc

        # Persist a pending-continue journal BEFORE paid research / tool execution so an
        # abrupt crash/quit recovers honestly as interrupted and clears the stranded continuation.
        attempt_payload = {
            'version': 1,
            'kind': 'pending_private_continue',
            'chat_id': clean_chat_id,
            'continuation_id': clean_cont_id,
            'continue_request_id': clean_req_id,
            'continue_action': clean_action,
            'request_id': orig_req_id,
            'reported_model': reported_model_id,
            'tool_calls': [dict(t) for t in prior_tools],
            'passage_pointers': [dict(p) for p in prior_ptrs],
            'usage': prior_usage.to_dict() if prior_usage.total_tokens > 0 else None,
            'cost_usd': format(prior_cost_usd, 'f') if prior_cost_bases else None,
            'cost_basis': _combine_cost_basis(prior_cost_bases),
            'created_at': now(),
        }
        _write_private_journal_atomic(state_dir, attempt_journal_path, attempt_payload)
        attempt_written = True

        def _refresh_private_attempt_journal(snapshot: dict[str, Any]) -> None:
            attempt_payload['tool_calls'] = list(snapshot.get('tool_calls') or [])
            attempt_payload['passage_pointers'] = list(snapshot.get('passage_pointers') or [])
            attempt_payload['usage'] = snapshot.get('usage')
            attempt_payload['cost_usd'] = snapshot.get('cost_usd')
            attempt_payload['cost_basis'] = snapshot.get('cost_basis')
            if snapshot.get('reported_model'):
                attempt_payload['reported_model'] = str(snapshot['reported_model'])
            _write_private_journal_atomic(state_dir, attempt_journal_path, attempt_payload)

        yield {
            'type': 'status',
            'stage': 'waiting',
            'message': (
                f'Writing reply from gathered sources with Assistant ({level_label})…'
                if clean_action == 'finish_now'
                else f'Continuing library research with Assistant ({level_label})…'
            ),
            'request_id': clean_req_id,
            'provider': provider_id,
            'model': requested_model_id,
            'level': target_level,
            'level_label': level_label,
        }

        loop_outcome_kind: str | None = None
        loop_outcome: dict[str, Any] | None = None
        for item in run_research_tool_loop(
            lib,
            chat_id=clean_chat_id,
            project_id=None,
            parent_turn_id=None,
            request_id=clean_req_id,
            budget_request_id=orig_req_id,
            provider_id=provider_id,
            requested_model_id=requested_model_id,
            level_label=level_label,
            target_level=target_level,
            system_prompt=BASE_INSTRUCTIONS_TEXT,
            max_output_tokens=int(model_info['default_max_output_tokens']),
            messages=messages,
            pending_tool_calls=pending_calls,
            step_cap=step_cap,
            provider_adapter=provider_adapter,
            secret=secret,
            cfg=cfg,
            active_settings_model=active_settings_model,
            active_budget=active_budget,
            dispatch_fn=_dispatch_chat_provider_call,
            active_req=active_req,
            is_cancelled=_is_cancelled,
            stream=stream,
            streamed_parts=streamed_parts,
            initial_reservation=None,
            initial_pricing=None,
            starting_round=starting_round,
            finish_without_more_tools=(clean_action == 'finish_now'),
            prior_tool_calls=prior_tools,
            prior_pointers=prior_ptrs,
            prior_suggested_selections=prior_suggs,
            prior_citation_drafts=prior_drafts,
            prior_wording_work_ids=prior_wording_work_ids,
            prior_usage=prior_usage,
            prior_cost_usd=prior_cost_usd,
            prior_cost_bases=prior_cost_bases,
            on_active_reservation_change=_track_active_res,
            on_state_checkpoint=_refresh_private_attempt_journal,
        ):
            if isinstance(item, tuple) and item[0] in ('__completed__', '__ask_to_continue__'):
                loop_outcome_kind, loop_outcome = item[0], item[1]
            else:
                assert isinstance(item, dict)
                if item.get('type') in ('tool_step', 'tool_result', 'delta'):
                    resumed_progress = True
                yield item

        if loop_outcome_kind == '__ask_to_continue__' and loop_outcome is not None:
            new_cont_id = _save_pending_continuation(
                state_dir,
                continuation_id=None,
                replace_continuation_id=clean_cont_id,
                continue_request_id=clean_req_id,
                continue_action=clean_action,
                chat_id=clean_chat_id,
                home_kind='private',
                project_id=None,
                request_id=orig_req_id,
                request_fingerprint=orig_fp,
                user_turn_id=None,
                parent_turn_id=None,
                regenerates_turn_id=None,
                user_content=local_user_content,
                user_provider_content=prepared_text,
                user_outgoing_meta=user_outgoing_meta,
                user_restore_map=user_restore_map,
                history_provider_updates=history_provider_updates,
                user_created_at=user_created_at,
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=str(loop_outcome.get('reported_model') or reported_model_id),
                level=target_level,
                instruction_version=BASE_INSTRUCTIONS_VERSION,
                state_payload=loop_outcome['continuation_state'],
            )
            paused_again = True
            if attempt_written:
                _delete_private_journal_file(attempt_journal_path)
                attempt_written = False
            chat_full = get_private_chat(lib, clean_chat_id)
            meter = assistant_budget_meter(lib)
            yield {
                'type': 'ask_to_continue',
                'request_id': clean_req_id,
                'continuation_id': new_cont_id,
                'decision': loop_outcome['decision'],
                'pending_continuation': chat_full.get('pending_continuation'),
                'chat': chat_full,
                'budget': meter,
                'message': str(loop_outcome['decision'].get('prompt_message') or 'Tool-step limit reached.'),
            }
            return

        if loop_outcome_kind != '__completed__' or loop_outcome is None:
            raise PrivateChatError('The continued private chat request ended without producing a reply.')

        response = loop_outcome['response']
        settlement = loop_outcome.get('settlement')
        provider_reply_text = str(loop_outcome['provider_reply_text'])
        display_reply_text = provider_reply_text
        assistant_outgoing_meta: dict[str, Any] | None = None
        if conversation_restore and provider_reply_text:
            restored_text, restored_count = _restore_conversation_placeholders(
                provider_reply_text,
                conversation_restore,
            )
            if restored_count > 0:
                display_reply_text = restored_text
                assistant_outgoing_meta = {'restored_withheld_count': restored_count}

        chat_full, user_turn, asst_turn = _persist_exchange(
            lib,
            chat_id=clean_chat_id,
            user_content=local_user_content,
            user_provider_content=prepared_text,
            assistant_content=display_reply_text,
            assistant_provider_content=provider_reply_text,
            provider=response.provider or provider_id,
            requested_model=requested_model_id,
            reported_model=str(loop_outcome.get('reported_model') or requested_model_id),
            level=target_level,
            assistant_status='completed',
            finish_reason=loop_outcome.get('finish_reason'),
            request_id=orig_req_id,
            request_fingerprint=orig_fp,
            usage=loop_outcome.get('usage'),
            settlement=settlement,
            user_outgoing_meta=user_outgoing_meta,
            assistant_outgoing_meta=assistant_outgoing_meta,
            user_created_at=user_created_at,
            assistant_created_at=now(),
            user_restore_map=user_restore_map,
            history_provider_updates=history_provider_updates,
            tool_calls=list(loop_outcome.get('tool_calls') or []) or None,
            passage_pointers=list(loop_outcome.get('passage_pointers') or []) or None,
            suggested_selections=list(loop_outcome.get('suggested_selections') or []) or None,
            citation_drafts=list(loop_outcome.get('citation_drafts') or []) or None,
            cost_usd_override=loop_outcome.get('cost_usd'),
            cost_basis_override=loop_outcome.get('cost_basis'),
            clear_continuation_id=clean_cont_id,
            continue_request_id=clean_req_id,
            continue_action=clean_action,
            continue_outcome_type='done',
        )
        terminal_turn_committed = True
        if attempt_written:
            _delete_private_journal_file(attempt_journal_path)
            attempt_written = False
        yield {
            'type': 'done',
            'replayed': False,
            'request_id': clean_req_id,
            'chat': chat_full,
            'user_turn': user_turn,
            'assistant_turn': asst_turn,
            'budget': assistant_budget_meter(lib),
            'settlement': settlement.to_dict() if settlement is not None else None,
        }

    except ChatRequestCancelledError as exc:
        settlement = getattr(exc, 'last_settlement', None)
        if reservation is not None and pricing is not None:
            settlement = _finalize_reservation_once(
                active_req,
                active_budget,
                reservation,
                pricing,
                action='uncertain' if active_req.dispatched else 'release',
                cost_basis='uncertain_error' if active_req.dispatched else 'released_pre_dispatch',
                note='Stopped by user during continued research.',
            )
        partial_provider = exc.partial_text or ''.join(streamed_parts)
        display_partial = partial_provider
        asst_og_meta: dict[str, Any] | None = None
        if conversation_restore and partial_provider:
            restored_text, restored_count = _restore_conversation_placeholders(
                partial_provider,
                conversation_restore,
            )
            if restored_count > 0:
                display_partial = restored_text
                asst_og_meta = {'restored_withheld_count': restored_count}
        if not display_partial.strip():
            display_partial = 'Stopped during continued research.'
        acc_tools = getattr(exc, 'accumulated_tool_calls', None) or prior_tools
        acc_ptrs = getattr(exc, 'accumulated_pointers', None) or prior_ptrs
        acc_suggs = getattr(exc, 'accumulated_suggested_selections', None) or prior_suggs
        acc_drafts = getattr(exc, 'accumulated_citation_drafts', None) or prior_drafts
        acc_usage = getattr(exc, 'accumulated_usage', None) or prior_usage
        acc_cost_usd = getattr(exc, 'accumulated_cost_usd', None) or (
            format(prior_cost_usd, 'f') if prior_cost_bases else None
        )
        acc_cost_basis = getattr(exc, 'accumulated_cost_basis', None) or _combine_cost_basis(prior_cost_bases)
        chat_full, user_turn, asst_turn = _persist_exchange(
            lib,
            chat_id=clean_chat_id,
            user_content=local_user_content,
            user_provider_content=prepared_text,
            assistant_content=display_partial,
            assistant_provider_content=partial_provider,
            provider=provider_id,
            requested_model=requested_model_id,
            reported_model=exc.reported_model or reported_model_id,
            level=target_level,
            assistant_status='stopped',
            finish_reason='cancelled',
            request_id=orig_req_id,
            request_fingerprint=orig_fp,
            usage=acc_usage.to_dict() if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0 else None,
            settlement=settlement,
            user_outgoing_meta=user_outgoing_meta,
            assistant_outgoing_meta=asst_og_meta,
            user_created_at=user_created_at,
            assistant_created_at=now(),
            user_restore_map=user_restore_map,
            history_provider_updates=history_provider_updates,
            tool_calls=list(acc_tools) if acc_tools else None,
            passage_pointers=list(acc_ptrs) if acc_ptrs else None,
            suggested_selections=list(acc_suggs) if acc_suggs else None,
            citation_drafts=list(acc_drafts) if acc_drafts else None,
            cost_usd_override=acc_cost_usd,
            cost_basis_override=acc_cost_basis,
            clear_continuation_id=clean_cont_id,
            continue_request_id=clean_req_id,
            continue_action=clean_action,
            continue_outcome_type='stopped',
        )
        terminal_turn_committed = True
        if attempt_written:
            _delete_private_journal_file(attempt_journal_path)
            attempt_written = False
        yield {
            'type': 'stopped',
            'dispatched': True,
            'request_id': clean_req_id,
            'message': 'Stopped during continued research.',
            'chat': chat_full,
            'user_turn': user_turn,
            'assistant_turn': asst_turn,
            'budget': assistant_budget_meter(lib),
            'settlement': settlement.to_dict() if settlement is not None else None,
        }

    except AssistantBudgetExceededError as exc:
        if reservation is not None and pricing is not None:
            _finalize_reservation_once(
                active_req,
                active_budget,
                reservation,
                pricing,
                action='release',
                cost_basis='released_pre_dispatch',
                note=str(exc),
            )
        resumable_state = getattr(exc, 'resumable_continuation_state', None)
        if cont_loaded and isinstance(resumable_state, Mapping):
            _save_pending_continuation(
                state_dir,
                continuation_id=None,
                replace_continuation_id=clean_cont_id,
                continue_request_id=clean_req_id,
                continue_action=clean_action,
                chat_id=clean_chat_id,
                home_kind='private',
                project_id=None,
                request_id=orig_req_id,
                request_fingerprint=orig_fp,
                user_turn_id=None,
                parent_turn_id=None,
                regenerates_turn_id=None,
                user_content=local_user_content,
                user_provider_content=prepared_text,
                user_outgoing_meta=user_outgoing_meta,
                user_restore_map=user_restore_map,
                history_provider_updates=history_provider_updates,
                user_created_at=user_created_at,
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=str(resumable_state.get('reported_model') or reported_model_id),
                level=target_level,
                instruction_version=BASE_INSTRUCTIONS_VERSION,
                state_payload=dict(resumable_state),
            )
            paused_again = True
            if attempt_written:
                _delete_private_journal_file(attempt_journal_path)
                attempt_written = False
            chat_full = get_private_chat(lib, clean_chat_id)
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'pending_continuation', chat_full.get('pending_continuation'))
        elif attempt_written and not resumed_progress and not active_req.dispatched:
            _delete_private_journal_file(attempt_journal_path)
            attempt_written = False
        raise

    except ProviderError as exc:
        settlement = getattr(exc, 'last_settlement', None)
        if reservation is not None and pricing is not None:
            confirmed_free, basis = _is_confirmed_non_billed_provider_error(exc)
            if confirmed_free:
                settlement = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    reservation,
                    pricing,
                    action='release',
                    cost_basis=basis,
                    note=str(exc),
                )
            elif isinstance(exc.usage, TokenUsage) and exc.usage.complete and not exc.uncertain_cost:
                settlement = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    reservation,
                    pricing,
                    action='settle',
                    usage=exc.usage,
                )
            else:
                settlement = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    reservation,
                    pricing,
                    action='uncertain',
                    cost_basis=basis,
                    note=str(exc),
                )
        if cont_loaded:
            partial_provider = ''.join(streamed_parts)
            display_partial = partial_provider
            asst_og_meta = None
            if conversation_restore and partial_provider:
                restored_text, restored_count = _restore_conversation_placeholders(
                    partial_provider,
                    conversation_restore,
                )
                if restored_count > 0:
                    display_partial = restored_text
                    asst_og_meta = {'restored_withheld_count': restored_count}
            if not display_partial.strip():
                display_partial = exc.user_message
            acc_tools = getattr(exc, 'accumulated_tool_calls', None) or prior_tools
            acc_ptrs = getattr(exc, 'accumulated_pointers', None) or prior_ptrs
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None) or prior_suggs
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None) or prior_drafts
            acc_usage = getattr(exc, 'accumulated_usage', None) or prior_usage
            acc_cost_usd = getattr(exc, 'accumulated_cost_usd', None) or (
                format(prior_cost_usd, 'f') if prior_cost_bases else None
            )
            acc_cost_basis = getattr(exc, 'accumulated_cost_basis', None) or _combine_cost_basis(prior_cost_bases)
            chat_full, user_turn, asst_turn = _persist_exchange(
                lib,
                chat_id=clean_chat_id,
                user_content=local_user_content,
                user_provider_content=prepared_text,
                assistant_content=display_partial,
                assistant_provider_content=partial_provider if partial_provider.strip() else '',
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=reported_model_id,
                level=target_level,
                assistant_status='error',
                finish_reason=exc.code,
                request_id=orig_req_id,
                request_fingerprint=orig_fp,
                usage=acc_usage.to_dict() if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0 else None,
                settlement=settlement,
                user_outgoing_meta=user_outgoing_meta,
                assistant_outgoing_meta=asst_og_meta,
                user_created_at=user_created_at,
                assistant_created_at=now(),
                user_restore_map=user_restore_map,
                history_provider_updates=history_provider_updates,
                tool_calls=list(acc_tools) if acc_tools else None,
                passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                suggested_selections=list(acc_suggs) if acc_suggs else None,
                citation_drafts=list(acc_drafts) if acc_drafts else None,
                cost_usd_override=acc_cost_usd,
                cost_basis_override=acc_cost_basis,
                clear_continuation_id=clean_cont_id,
                continue_request_id=clean_req_id,
                continue_action=clean_action,
                continue_outcome_type='failed',
                continue_error_message=exc.user_message,
            )
            terminal_turn_committed = True
            if attempt_written:
                _delete_private_journal_file(attempt_journal_path)
                attempt_written = False
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', user_turn)
            setattr(exc, 'recorded_assistant_turn', asst_turn)
        raise

    except (AssistantDisabledError, PaidRequestsDisabledError, PrivateChatConflictError, PolicyStateError) as exc:
        if reservation is not None and pricing is not None:
            _finalize_reservation_once(
                active_req,
                active_budget,
                reservation,
                pricing,
                action='release',
                cost_basis='released_pre_dispatch',
                note=str(exc),
            )
        if cont_loaded and (resumed_progress or active_req.dispatched):
            acc_tools = getattr(exc, 'accumulated_tool_calls', None) or prior_tools
            acc_ptrs = getattr(exc, 'accumulated_pointers', None) or prior_ptrs
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None) or prior_suggs
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None) or prior_drafts
            acc_usage = getattr(exc, 'accumulated_usage', None) or prior_usage
            acc_cost_usd = getattr(exc, 'accumulated_cost_usd', None) or (
                format(prior_cost_usd, 'f') if prior_cost_bases else None
            )
            acc_cost_basis = getattr(exc, 'accumulated_cost_basis', None) or _combine_cost_basis(prior_cost_bases)
            finish_code = getattr(exc, 'code', None) or type(exc).__name__.lower()
            chat_full, user_turn, asst_turn = _persist_exchange(
                lib,
                chat_id=clean_chat_id,
                user_content=local_user_content,
                user_provider_content=prepared_text,
                assistant_content=str(exc),
                assistant_provider_content='',
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=reported_model_id,
                level=target_level,
                assistant_status='error',
                finish_reason=str(finish_code),
                request_id=orig_req_id,
                request_fingerprint=orig_fp,
                usage=acc_usage.to_dict() if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0 else None,
                settlement=getattr(exc, 'last_settlement', None),
                user_outgoing_meta=user_outgoing_meta,
                assistant_outgoing_meta=None,
                user_created_at=user_created_at,
                assistant_created_at=now(),
                user_restore_map=user_restore_map,
                history_provider_updates=history_provider_updates,
                tool_calls=list(acc_tools) if acc_tools else None,
                passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                suggested_selections=list(acc_suggs) if acc_suggs else None,
                citation_drafts=list(acc_drafts) if acc_drafts else None,
                cost_usd_override=acc_cost_usd,
                cost_basis_override=acc_cost_basis,
                clear_continuation_id=clean_cont_id,
                continue_request_id=clean_req_id,
                continue_action=clean_action,
                continue_outcome_type='failed',
                continue_error_message=str(exc),
            )
            terminal_turn_committed = True
            if attempt_written:
                _delete_private_journal_file(attempt_journal_path)
                attempt_written = False
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', user_turn)
            setattr(exc, 'recorded_assistant_turn', asst_turn)
        elif attempt_written and not resumed_progress and not active_req.dispatched:
            _delete_private_journal_file(attempt_journal_path)
            attempt_written = False
        raise

    except BaseException as exc:
        if terminal_turn_committed or paused_again:
            raise
        settlement = getattr(exc, 'last_settlement', None)
        if reservation is not None and pricing is not None:
            settlement = _finalize_reservation_once(
                active_req,
                active_budget,
                reservation,
                pricing,
                action='uncertain' if active_req.dispatched else 'release',
                cost_basis='uncertain_error' if active_req.dispatched else 'released_pre_dispatch',
                note=f'Interrupted during continued research ({type(exc).__name__}).',
            )
        settled_non_release = (
            settlement is not None and not str(settlement.cost_basis).startswith('released_')
        )
        if cont_loaded and (resumed_progress or active_req.dispatched or settled_non_release):
            partial_provider = ''.join(streamed_parts)
            display_partial = partial_provider
            asst_og_meta = None
            if conversation_restore and partial_provider:
                restored_text, restored_count = _restore_conversation_placeholders(
                    partial_provider,
                    conversation_restore,
                )
                if restored_count > 0:
                    display_partial = restored_text
                    asst_og_meta = {'restored_withheld_count': restored_count}
            if not display_partial.strip():
                display_partial = 'Continued research was interrupted before the reply finished.'
            acc_tools = getattr(exc, 'accumulated_tool_calls', None) or prior_tools
            acc_ptrs = getattr(exc, 'accumulated_pointers', None) or prior_ptrs
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None) or prior_suggs
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None) or prior_drafts
            acc_usage = getattr(exc, 'accumulated_usage', None) or prior_usage
            acc_cost_usd = getattr(exc, 'accumulated_cost_usd', None) or (
                format(prior_cost_usd, 'f') if prior_cost_bases else None
            )
            acc_cost_basis = getattr(exc, 'accumulated_cost_basis', None) or _combine_cost_basis(prior_cost_bases)
            try:
                chat_full, user_turn, asst_turn = _persist_exchange(
                    lib,
                    chat_id=clean_chat_id,
                    user_content=local_user_content,
                    user_provider_content=prepared_text,
                    assistant_content=display_partial,
                    assistant_provider_content=partial_provider if partial_provider.strip() else '',
                    provider=provider_id,
                    requested_model=requested_model_id,
                    reported_model=reported_model_id,
                    level=target_level,
                    assistant_status='error',
                    finish_reason='interrupted',
                    request_id=orig_req_id,
                    request_fingerprint=orig_fp,
                    usage=acc_usage.to_dict() if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0 else None,
                    settlement=settlement,
                    user_outgoing_meta=user_outgoing_meta,
                    assistant_outgoing_meta=asst_og_meta,
                    user_created_at=user_created_at,
                    assistant_created_at=now(),
                    user_restore_map=user_restore_map,
                    history_provider_updates=history_provider_updates,
                    tool_calls=list(acc_tools) if acc_tools else None,
                    passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                    suggested_selections=list(acc_suggs) if acc_suggs else None,
                    citation_drafts=list(acc_drafts) if acc_drafts else None,
                    cost_usd_override=acc_cost_usd,
                    cost_basis_override=acc_cost_basis,
                    clear_continuation_id=clean_cont_id,
                    continue_request_id=clean_req_id,
                    continue_action=clean_action,
                    continue_outcome_type='failed',
                    continue_error_message=f'Interrupted during continued research ({type(exc).__name__}).',
                )
                terminal_turn_committed = True
                if attempt_written:
                    _delete_private_journal_file(attempt_journal_path)
                    attempt_written = False
                setattr(exc, 'recorded_chat', chat_full)
                setattr(exc, 'recorded_user_turn', user_turn)
                setattr(exc, 'recorded_assistant_turn', asst_turn)
            except Exception:
                pass
        elif attempt_written:
            _delete_private_journal_file(attempt_journal_path)
            attempt_written = False
        raise
    finally:
        if attempt_written and (terminal_turn_committed or paused_again):
            _delete_private_journal_file(attempt_journal_path)
            attempt_written = False
        _unregister_active_request(active_req)


def continue_private_chat(
    lib: Any,
    chat_id: str,
    continuation_id: str,
    *,
    action: str = 'continue',
    request_id: str | None = None,
    keychain: KeychainBackend | None = None,
    adapter: ProviderAdapter | None = None,
    budget: AssistantBudget | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Resume, finish-now, or stop a paused private chat all-at-once."""
    final_event: dict[str, Any] | None = None
    for event in stream_continue_private_chat(
        lib,
        chat_id,
        continuation_id,
        action=action,
        stream=False,
        request_id=request_id,
        keychain=keychain,
        adapter=adapter,
        budget=budget,
        cancel_event=cancel_event,
    ):
        ev_type = event.get('type')
        if ev_type in ('ask_to_continue', 'done', 'stopped'):
            final_event = event
    if final_event is None:
        raise PrivateChatError('The continued private chat request ended without producing a result.')
    if final_event['type'] == 'ask_to_continue':
        return {
            'status': 'ask_to_continue',
            'allow_send_anyway': False,
            'outgoing_check': None,
            'pending_continuation': final_event['pending_continuation'],
            'request_id': final_event.get('request_id') or request_id or '',
            'chat': final_event['chat'],
            'user_turn': None,
            'assistant_turn': None,
            'budget': final_event['budget'],
            'settlement': None,
            'message': final_event['message'],
        }
    if final_event['type'] == 'stopped':
        return {
            'status': 'stopped',
            'allow_send_anyway': False,
            'outgoing_check': None,
            'pending_continuation': None,
            'request_id': final_event.get('request_id') or request_id or '',
            'chat': final_event['chat'],
            'user_turn': final_event['user_turn'],
            'assistant_turn': final_event['assistant_turn'],
            'budget': final_event['budget'],
            'settlement': final_event['settlement'],
            'message': final_event['message'],
        }
    return {
        'status': 'completed',
        'allow_send_anyway': False,
        'outgoing_check': None,
        'pending_continuation': None,
        'request_id': final_event.get('request_id') or request_id or '',
        'chat': final_event['chat'],
        'user_turn': final_event['user_turn'],
        'assistant_turn': final_event['assistant_turn'],
        'budget': final_event['budget'],
        'settlement': final_event['settlement'],
        'message': 'Assistant replied.',
    }


def _find_suggestion_in_chat(chat_full: Mapping[str, Any], suggestion_id: str) -> dict[str, Any] | None:
    for turn in chat_full.get('turns') or []:
        if not isinstance(turn, Mapping):
            continue
        for sugg in turn.get('suggested_selections') or []:
            if isinstance(sugg, Mapping) and str(sugg.get('id') or '') == suggestion_id:
                return dict(sugg)
    return None


def confirm_chat_selection_suggestion(
    lib: Any,
    chat_id: str,
    suggestion_id: str,
    *,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Confirm one assistant-suggested selection as the author's Selection (one action, idempotent).

    Creates the Selection as ``Actor.user()`` with explicit provenance
    ``"suggested by the assistant, accepted by the author"``.
    Strict lock order: ``writer(lib.state)`` -> ``_chat_store_lock(state_dir)``.
    """
    from .. import unit_citations
    from ..projects import get_project
    from ..work_record.models import SELECTION_SUGGESTED_ACCEPTED_PROVENANCE, Actor

    clean_chat_id = validate_chat_id(chat_id)
    clean_sugg_id = validate_suggestion_id(suggestion_id)
    cleaned_pid: str | None = None
    if project_id is not None:
        cleaned_pid = str(project_id).strip()
        if not cleaned_pid:
            raise PrivateChatError('Provide a valid project identifier.')
        proj = get_project(lib, cleaned_pid)
        if proj.get('archived'):
            raise PrivateChatConflictError(
                'This project is archived. Restore the project before confirming suggested selections.',
                code='project_archived',
            )

    state_dir = Path(lib.state)
    already_decided = False
    created_selection: dict[str, Any] | None = None

    with writer(lib.state):
        if cleaned_pid is not None:
            from ..work_records import _preflight_project_activity_locked, work_record_store

            proj_live = get_project(lib, cleaned_pid)
            if proj_live.get('archived'):
                raise PrivateChatConflictError(
                    'This project is archived. Restore the project before confirming suggested selections.',
                    code='project_archived',
                )
            # Flush pending governance (including work_record_pending_delete, which acquires
            # _chat_store_lock to delete recorded chats) BEFORE acquiring _chat_store_lock here.
            wr_store = work_record_store(lib)
            _preflight_project_activity_locked(
                lib,
                cleaned_pid,
                wr_store,
                require_enabled=False,
                return_disabled=True,
            )
        with _chat_store_lock(state_dir):
            with _open_chat_db_rw(state_dir) as conn:
                if cleaned_pid is not None:
                    chat_row = conn.execute(
                        "SELECT id FROM chats WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                        (clean_chat_id, cleaned_pid),
                    ).fetchone()
                else:
                    chat_row = conn.execute(
                        "SELECT id FROM chats WHERE id = ? AND home_kind = 'private'",
                        (clean_chat_id,),
                    ).fetchone()
                if chat_row is None:
                    if cleaned_pid is None:
                        _raise_if_linked_private_chat(conn, clean_chat_id, action='updated')
                    raise PrivateChatNotFoundError('That chat was not found.')

                sugg_row = conn.execute(
                    'SELECT * FROM chat_selection_suggestions WHERE id = ? AND chat_id = ?',
                    (clean_sugg_id, clean_chat_id),
                ).fetchone()
                if sugg_row is None:
                    raise PrivateChatNotFoundError('That suggested selection was not found.')

                status = str(sugg_row['status'])
                if status == 'confirmed':
                    already_decided = True
                    existing_sel_id = str(sugg_row['selection_id'] or '')
                    if existing_sel_id:
                        try:
                            created_selection = unit_citations.selection(lib, existing_sel_id)
                        except ValueError:
                            created_selection = None
                elif status == 'dismissed':
                    raise PrivateChatConflictError(
                        'This suggested selection was already dismissed and cannot be confirmed.',
                        code='suggestion_already_dismissed',
                    )
                else:
                    raw_ranges = _parse_optional_json_list(
                        sugg_row['source_ranges_json'],
                        'suggested selection source_ranges',
                    )
                    if not raw_ranges:
                        raise PrivateChatError('Suggested selection has no valid source ranges.')
                    provenance = {
                        'label': SELECTION_SUGGESTED_ACCEPTED_PROVENANCE,
                        'origin': 'assistant_suggested_author_accepted',
                        'suggestion_id': clean_sugg_id,
                        'chat_id': clean_chat_id,
                        'turn_id': str(sugg_row['turn_id']),
                        'suggested_by_provider': str(sugg_row['suggested_by_provider'] or ''),
                        'suggested_by_model': str(sugg_row['suggested_by_model'] or ''),
                    }
                    created_selection = unit_citations.create_selection(
                        lib,
                        str(sugg_row['unit_id']),
                        raw_ranges,
                        project_id=cleaned_pid,
                        actor=Actor.user(),
                        producer='reading_room',
                        provenance=provenance,
                        _writer_held=True,
                    )
                    decided_at = now()
                    sel_id = str(created_selection['id'])
                    rcpt = created_selection.get('quotation_receipt')
                    receipt_id = str(rcpt['receipt_id']) if isinstance(rcpt, Mapping) and rcpt.get('receipt_id') else None
                    wr_entry = created_selection.get('work_record_entry')
                    dec_wr_id = (
                        str(wr_entry['entry_id'])
                        if isinstance(wr_entry, Mapping) and wr_entry.get('entry_id')
                        else None
                    )
                    dec_wr_seq = (
                        int(wr_entry['seq'])
                        if isinstance(wr_entry, Mapping) and isinstance(wr_entry.get('seq'), int)
                        else None
                    )
                    conn.execute(
                        'UPDATE chat_selection_suggestions '
                        "SET status = 'confirmed', selection_id = ?, receipt_id = ?, "
                        'decision_work_record_entry_id = ?, decision_work_record_seq = ?, decided_at = ? '
                        'WHERE id = ? AND chat_id = ?',
                        (sel_id, receipt_id, dec_wr_id, dec_wr_seq, decided_at, clean_sugg_id, clean_chat_id),
                    )
                    conn.execute(
                        'UPDATE chats SET updated_at = ? WHERE id = ?',
                        (decided_at, clean_chat_id),
                    )

    if cleaned_pid is not None:
        from .project_chat import get_project_chat

        chat_full = get_project_chat(lib, cleaned_pid, clean_chat_id)
    else:
        chat_full = get_private_chat(lib, clean_chat_id)
    serialized_sugg = _find_suggestion_in_chat(chat_full, clean_sugg_id)
    if serialized_sugg is None:
        raise PrivateChatNotFoundError('Confirmed suggested selection could not be reloaded.')
    sel_id_display = serialized_sugg.get('selection_id') or (created_selection['id'] if created_selection else '')
    return {
        'ok': True,
        'status': 'confirmed',
        'already_decided': already_decided,
        'suggestion': serialized_sugg,
        'selection': created_selection,
        'chat': chat_full,
        'message': (
            f'Selection ({sel_id_display}) was already confirmed.'
            if already_decided
            else f'Saved Selection ({sel_id_display}) as yours ({SELECTION_SUGGESTED_ACCEPTED_PROVENANCE}).'
        ),
    }


def dismiss_chat_selection_suggestion(
    lib: Any,
    chat_id: str,
    suggestion_id: str,
    *,
    project_id: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Dismiss an assistant-suggested selection without creating a Selection (idempotent).

    In project chats with work record enabled, records a wording-free
    ``selection_suggestion_dismissed`` entry attributed to ``Actor.user()``.
    Strict lock order: ``writer(lib.state)`` -> ``_chat_store_lock(state_dir)``.
    """
    from ..passage_pointers import POINTER_HANDLE_RE, resolve_passage_pointer
    from ..projects import get_project
    from ..work_record.models import MAX_SUMMARY, Actor
    from ..work_records import _preflight_project_activity_locked, work_record_store

    clean_chat_id = validate_chat_id(chat_id)
    clean_sugg_id = validate_suggestion_id(suggestion_id)
    clean_reason = ''
    if reason is not None and str(reason).strip():
        clean_reason = ' '.join(
            _validate_utf8_no_controls(
                str(reason),
                label='Dismissal reason',
                max_len=1000,
                allow_newlines=False,
            ).split()
        ).strip()

    cleaned_pid: str | None = None
    if project_id is not None:
        cleaned_pid = str(project_id).strip()
        if not cleaned_pid:
            raise PrivateChatError('Provide a valid project identifier.')
        proj = get_project(lib, cleaned_pid)
        if proj.get('archived'):
            raise PrivateChatConflictError(
                'This project is archived. Restore the project before dismissing suggested selections.',
                code='project_archived',
            )

    state_dir = Path(lib.state)
    already_decided = False

    with writer(lib.state):
        wr_store_preflight = None
        decorated_project: dict[str, Any] | None = None
        if cleaned_pid is not None:
            proj_live = get_project(lib, cleaned_pid)
            if proj_live.get('archived'):
                raise PrivateChatConflictError(
                    'This project is archived. Restore the project before dismissing suggested selections.',
                    code='project_archived',
                )
            # Flush pending governance (including work_record_pending_delete, which acquires
            # _chat_store_lock to delete recorded chats) BEFORE acquiring _chat_store_lock here.
            wr_store_preflight = work_record_store(lib)
            decorated_project = _preflight_project_activity_locked(
                lib,
                cleaned_pid,
                wr_store_preflight,
                require_enabled=False,
                return_disabled=True,
            )
        with _chat_store_lock(state_dir):
            with _open_chat_db_rw(state_dir) as conn:
                if cleaned_pid is not None:
                    chat_row = conn.execute(
                        "SELECT id FROM chats WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                        (clean_chat_id, cleaned_pid),
                    ).fetchone()
                else:
                    chat_row = conn.execute(
                        "SELECT id FROM chats WHERE id = ? AND home_kind = 'private'",
                        (clean_chat_id,),
                    ).fetchone()
                if chat_row is None:
                    if cleaned_pid is None:
                        _raise_if_linked_private_chat(conn, clean_chat_id, action='updated')
                    raise PrivateChatNotFoundError('That chat was not found.')

                sugg_row = conn.execute(
                    'SELECT * FROM chat_selection_suggestions WHERE id = ? AND chat_id = ?',
                    (clean_sugg_id, clean_chat_id),
                ).fetchone()
                if sugg_row is None:
                    raise PrivateChatNotFoundError('That suggested selection was not found.')

                status = str(sugg_row['status'])
                if status == 'dismissed':
                    already_decided = True
                elif status == 'confirmed':
                    raise PrivateChatConflictError(
                        'This suggested selection was already confirmed and saved.',
                        code='suggestion_already_confirmed',
                    )
                else:
                    decided_at = now()
                    dec_wr_id: str | None = None
                    dec_wr_seq: int | None = None
                    if cleaned_pid is not None:
                        wr_store = wr_store_preflight or work_record_store(lib)
                        decorated = decorated_project
                        if decorated is not None and decorated.get('work_record_enabled'):
                            det_entry_id = stable('wre_sugs_dis', cleaned_pid, clean_sugg_id)
                            existing_entry = next(
                                (e for e in wr_store.entries(cleaned_pid) if e.entry_id == det_entry_id),
                                None,
                            )
                            if existing_entry is not None:
                                dec_wr_id = existing_entry.entry_id
                                dec_wr_seq = existing_entry.seq
                            else:
                                ptr_handle = str(sugg_row['pointer_handle'] or '')
                                safe_unit_title = str(sugg_row['unit_id'])
                                safe_work_title = str(sugg_row['work_id'])
                                safe_loc_display = ''
                                if ptr_handle and POINTER_HANDLE_RE.fullmatch(ptr_handle):
                                    try:
                                        live_ptr = resolve_passage_pointer(lib, ptr_handle)
                                        if live_ptr.get('source_title'):
                                            safe_work_title = str(live_ptr['source_title'])[:240]
                                        if live_ptr.get('heading') and not live_ptr.get('heading_withheld'):
                                            safe_unit_title = str(live_ptr['heading'])[:240]
                                        loc_obj = live_ptr.get('locator')
                                        if (
                                            isinstance(loc_obj, Mapping)
                                            and str(loc_obj.get('rung') or '') not in ('', 'unavailable')
                                            and loc_obj.get('display')
                                        ):
                                            safe_loc_display = str(loc_obj['display'])[:160]
                                    except Exception:
                                        pass
                                loc_part = f' at {safe_loc_display}' if safe_loc_display else ''
                                summary = (
                                    f'Dismissed assistant selection suggestion for “{safe_unit_title}” '
                                    f'({safe_work_title}){loc_part}.'
                                )[:MAX_SUMMARY]
                                details: dict[str, Any] = {
                                    'suggestion_id': clean_sugg_id,
                                    'chat_id': clean_chat_id,
                                    'turn_id': str(sugg_row['turn_id']),
                                    'work_id': str(sugg_row['work_id']),
                                    'unit_id': str(sugg_row['unit_id']),
                                    'passage_id': str(sugg_row['passage_id']) if sugg_row['passage_id'] else None,
                                    'unit_title': safe_unit_title,
                                    'work_title': safe_work_title,
                                    'locator_display': safe_loc_display,
                                    'pointer_handle': ptr_handle or None,
                                    'suggested_by_provider': str(sugg_row['suggested_by_provider'] or ''),
                                    'suggested_by_model': str(sugg_row['suggested_by_model'] or ''),
                                    'dismissed_reason': clean_reason,
                                }
                                entry = wr_store.append(
                                    cleaned_pid,
                                    actor=Actor.user(),
                                    entry_type='selection_suggestion_dismissed',
                                    category='record_event',
                                    attestation='user_attested',
                                    summary=summary,
                                    details=details,
                                    producer='reading_room',
                                    timestamp=decided_at,
                                    entry_id=det_entry_id,
                                )
                                dec_wr_id = entry.entry_id
                                dec_wr_seq = entry.seq

                    conn.execute(
                        'UPDATE chat_selection_suggestions '
                        "SET status = 'dismissed', dismiss_reason = ?, "
                        'decision_work_record_entry_id = ?, decision_work_record_seq = ?, decided_at = ? '
                        'WHERE id = ? AND chat_id = ?',
                        (
                            clean_reason or None,
                            dec_wr_id,
                            dec_wr_seq,
                            decided_at,
                            clean_sugg_id,
                            clean_chat_id,
                        ),
                    )
                    conn.execute(
                        'UPDATE chats SET updated_at = ? WHERE id = ?',
                        (decided_at, clean_chat_id),
                    )

    if cleaned_pid is not None:
        from .project_chat import get_project_chat

        chat_full = get_project_chat(lib, cleaned_pid, clean_chat_id)
    else:
        chat_full = get_private_chat(lib, clean_chat_id)
    serialized_sugg = _find_suggestion_in_chat(chat_full, clean_sugg_id)
    if serialized_sugg is None:
        raise PrivateChatNotFoundError('Dismissed suggested selection could not be reloaded.')
    return {
        'ok': True,
        'status': 'dismissed',
        'already_decided': already_decided,
        'suggestion': serialized_sugg,
        'selection': None,
        'chat': chat_full,
        'message': (
            'Suggested selection was already dismissed.'
            if already_decided
            else (
                'Dismissed suggested selection and recorded the dismissal in the project work record.'
                if serialized_sugg.get('decision_work_record_entry_id') and cleaned_pid is not None
                else 'Dismissed suggested selection without creating a Selection.'
            )
        ),
    }
