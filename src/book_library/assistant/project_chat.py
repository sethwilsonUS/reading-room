"""Live-recorded project assistant chats with append-only Edit-and-resend and Regenerate branches.

Invariants (ADRs 0011, 0017, 0018, 0019):
- Project chats live in durable private library state (``.library/assistant-chats.sqlite3``)
  with ``home_kind = 'project'`` and ``project_id``.
- When a project's work record is enabled:
  - Every author prompt is appended to the hash-chained work record at send (BEFORE provider
    network I/O) as an ``assistant_chat_user_turn`` entry (``actor.kind = 'user'``).
  - Every assistant reply, early Stop, provider error, or interruption is appended at
    completion as an ``assistant_chat_assistant_turn`` entry (``actor.kind = 'agent'``)
    recording provider, model, level, instruction version, outgoing-check metadata,
    branch references, and honest failure/stop reason.
  - Outgoing-text check events (``outgoing_check_match_found``, ``outgoing_text_withheld``,
    ``outgoing_text_removed``) are recorded wording-free in the same hash chain.
  - Project chats CANNOT be deleted individually while the project has an enabled work record
    (or recorded turns); removal happens only through explicit project work-record deletion.
  - No off-the-record mode exists inside a project.
- When a project's work record is disabled:
  - Project chats stay with the project, are unrecorded and deletable after explicit
    confirmation, and say so plainly.
- Edit-and-resend and Regenerate NEVER mutate or delete prior turns in place; they append
  new turns with explicit ``parent_turn_id``, ``replaces_turn_id``, or ``regenerates_turn_id``
  references. The default view shows the latest path; the work record and detailed exports
  preserve every branch.
- Strict lock ordering (prevents deadlock across concurrent calls):
  ``writer(lib.state)`` -> (record lock acquired/released) -> ``_chat_store_lock(state_dir)``.
  Zero file locks are ever held across provider network calls.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
import contextvars
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import stat
import threading
import time
from typing import Any

from ..agent_checkpoint import PolicyStateError
from ..ai_policy import TOOL_RULE_ENFORCEMENT_LABEL
from ..budget import PaidRequestsDisabledError, require_paid_requests_allowed
from ..projects import get_project
from ..storage import fsync_dir, now, stable, uid
from ..work_record.assistant_chats import resolve_latest_turn_path
from ..work_record.models import (
    MAX_ASSISTANT_CHAT_DETAILS_BYTES,
    MAX_ASSISTANT_CHAT_REASON,
    MAX_SUMMARY,
    Actor,
    WorkRecordIntegrityError,
    validate_details,
)
from .budget import (
    AssistantBudget,
    AssistantBudgetExceededError,
    AssistantBudgetReservation,
    AssistantBudgetSettlement,
    ResolvedRequestPricing,
    _is_confirmed_non_billed_provider_error,
    assistant_budget_meter,
    resolve_request_pricing,
    unavailable_assistant_budget_meter,
    validate_sendable_completion_request,
)
from .catalog import (
    LEVELS,
    careful_cost_note_for_provider,
    get_provider_info,
    load_catalog,
)
from .chat import (
    MAX_HISTORY_TURNS_FOR_PROVIDER,
    ChatLevel,
    ChatTurnStatus,
    PrivateChatConflictError,
    PrivateChatError,
    PrivateChatNotFoundError,
    PrivateChatStorageError,
    _ACTIVE_BY_CHAT,
    _ACTIVE_BY_REQUEST,
    _ACTIVE_LOCK,
    _PLACEHOLDER_NUM_RE,
    _accepts_kwarg,
    _auto_title_from_text,
    _chat_store_lock,
    _check_continuation_messages_outgoing_safe,
    _clear_pending_continuation,
    _compact_restore_map_payload,
    _db_exists_for_update,
    _default_level_for_new_chat,
    _finalize_reservation_once,
    _insert_turn_suggestions_in_conn,
    _inspect_prior_ledger_request,
    _level_label,
    _load_chat_suggestions_by_turn_ro,
    _load_pending_continuation_ro,
    _lookup_continue_receipt_ro,
    _merge_placeholder_entries,
    _open_chat_db_ro,
    _open_chat_db_rw,
    _outgoing_prompt_payload_from_matches,
    _parse_optional_json_dict,
    _parse_optional_json_list,
    _record_continue_receipt_in_conn,
    _register_active_request,
    _resolve_chat_model,
    _restore_conversation_placeholders,
    _retry_ledger_prefix,
    _save_pending_continuation,
    _serialize_suggestion_row,
    _summarize_outgoing_for_turn,
    _unregister_active_request,
    confirm_chat_selection_suggestion,
    dismiss_chat_selection_suggestion,
    has_active_chat_request,
    validate_chat_id,
    validate_chat_level,
    validate_chat_message,
    validate_chat_title,
    validate_continuation_id,
    validate_continue_action,
    validate_request_id,
)
from .chat_policy import (
    DECLINE_ACTIVITY_TOOL_NAME,
    assert_chat_scope_allows_ai,
    build_activity_decline_tool,
    build_fallback_decline_reply,
    build_scoped_chat_instructions,
    finalize_decline_syllabus_quoting,
    policy_instruction_fingerprint,
    policy_source_display_label,
    resolve_chat_policy_for_project,
    validate_activity_decline_tool_call,
)
from .instructions import (
    BASE_INSTRUCTIONS_DOC_PATH,
    PROJECT_BASE_INSTRUCTIONS_TEXT,
    PROJECT_BASE_INSTRUCTIONS_VERSION,
)
from .keychain import KeychainBackend, resolve_provider_credential
from .provider import (
    AssistantDisabledError,
    ChatMessage,
    ChatRequestCancelledError,
    CompletionRequest,
    CompletionResponse,
    ProviderAdapter,
    ProviderError,
    ProviderResponseError,
    TokenUsage,
    ToolDefinition,
)
from .research_tools import (
    PROJECT_CHAT_TOOL_DEFINITIONS,
    _combine_cost_basis,
    assert_wording_sources_still_allowed,
    deserialize_chat_messages,
    deserialize_tool_calls,
    fit_assistant_turn_research_details,
    resolve_turn_passage_pointers,
    run_research_tool_loop,
)
from .settings import (
    _resolve_adapter,
    _resolve_keychain,
    active_model_selection,
    read_assistant_config,
    require_assistant_allowed,
)
from .step_cap import ToolStepCap

DEFAULT_PROJECT_CHAT_TITLE = 'New project chat'
PROJECT_CHAT_JOURNAL_DIRNAME = 'assistant-chat-journal'
_TURN_ID_RE = re.compile(r'^turn_[0-9a-f]{20}$')
_PROJECT_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$')


def _reject_if_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PrivateChatStorageError(f'{label} could not be inspected: {exc}') from None
    if stat.S_ISLNK(st.st_mode):
        raise PrivateChatStorageError(f'{label} cannot be a symbolic link.')


def _journal_dir(state_dir: Path) -> Path:
    return state_dir / PROJECT_CHAT_JOURNAL_DIRNAME


def _ensure_journal_dir(state_dir: Path) -> Path:
    _reject_if_symlink(state_dir, 'Library state directory')
    jdir = _journal_dir(state_dir)
    _reject_if_symlink(jdir, 'Project chat journal directory')
    try:
        jdir.mkdir(mode=0o700, exist_ok=True)
        _reject_if_symlink(jdir, 'Project chat journal directory')
        os.chmod(jdir, 0o700)
    except OSError as exc:
        raise PrivateChatStorageError(f'Project chat journal directory could not be prepared: {exc}') from None
    return jdir


def _has_any_journal_files(state_dir: Path) -> bool:
    jdir = _journal_dir(state_dir)
    try:
        st = os.lstat(jdir)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    try:
        with os.scandir(jdir) as it:
            for entry in it:
                if not entry.name.startswith('.') and entry.name.endswith('.json'):
                    return True
    except OSError:
        return True
    return False


def _journal_turn_path(state_dir: Path, project_id: str, turn_id: str) -> Path:
    digest = hashlib.sha256(f'turn:{project_id}:{turn_id}'.encode('utf-8')).hexdigest()[:24]
    return _journal_dir(state_dir) / f'turn_{digest}.json'


def _journal_attempt_path(state_dir: Path, project_id: str, chat_id: str, request_id: str) -> Path:
    digest = hashlib.sha256(f'attempt:{project_id}:{chat_id}:{request_id}'.encode('utf-8')).hexdigest()[:24]
    return _journal_dir(state_dir) / f'attempt_{digest}.json'


def _write_journal_atomic(state_dir: Path, path: Path, payload: Mapping[str, Any]) -> None:
    jdir = _ensure_journal_dir(state_dir)
    _reject_if_symlink(path, 'Project chat journal file')
    raw = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True).encode('utf-8')
    tmp = jdir / f'.{path.name}.{uid("tmp")}'
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(tmp, flags, 0o600)
    except OSError as exc:
        raise PrivateChatStorageError(f'Project chat journal could not be written: {exc}') from None
    try:
        try:
            view = memoryview(raw)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        _reject_if_symlink(path, 'Project chat journal file')
        os.replace(tmp, path)
        fsync_dir(jdir)
    except Exception as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, PrivateChatStorageError):
            raise
        raise PrivateChatStorageError(f'Project chat journal could not be persisted: {exc}') from None


def _read_journal_file(path: Path) -> dict[str, Any] | None:
    _reject_if_symlink(path, 'Project chat journal file')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PrivateChatStorageError(f'Project chat journal could not be read: {exc}') from None
    try:
        with os.fdopen(fd, 'r', encoding='utf-8') as handle:
            parsed = json.load(handle)
    except (OSError, ValueError) as exc:
        raise PrivateChatStorageError(f'Project chat journal is unreadable: {exc}') from None
    if not isinstance(parsed, dict):
        raise PrivateChatStorageError('Project chat journal entry must be a JSON object.')
    return parsed


def _delete_journal_file(path: Path) -> None:
    _reject_if_symlink(path, 'Project chat journal file')
    try:
        path.unlink(missing_ok=True)
        if path.parent.exists():
            fsync_dir(path.parent)
    except OSError:
        pass


def _purge_journal_files_locked(
    state_dir: Path,
    *,
    project_id: str | None = None,
    chat_ids: set[str] | None = None,
) -> None:
    if not _has_any_journal_files(state_dir):
        return
    jdir = _journal_dir(state_dir)
    _reject_if_symlink(jdir, 'Project chat journal directory')
    for path in sorted(jdir.glob('*.json')):
        if path.name.startswith('.'):
            continue
        try:
            rec = _read_journal_file(path)
        except PrivateChatStorageError:
            continue
        if rec is None:
            continue
        rec_pid = str(rec.get('project_id') or '')
        rec_cid = str(rec.get('chat_id') or '')
        if project_id is not None and rec_pid != project_id:
            continue
        if chat_ids is not None and rec_cid not in chat_ids:
            continue
        _delete_journal_file(path)


def _upsert_chat_turn_sqlite(conn: sqlite3.Connection, rec: Mapping[str, Any]) -> sqlite3.Row:
    """Idempotently persist one project chat turn (user or assistant) into SQLite."""
    turn_id = str(rec['turn_id'])
    chat_id = str(rec['chat_id'])
    role = str(rec['role'])
    created_at = str(rec['created_at'])
    wr_entry_id = rec.get('work_record_entry_id')
    wr_seq = rec.get('work_record_seq')
    wr_recorded = 1 if rec.get('work_record_recorded') else 0

    history_updates = rec.get('history_provider_updates')
    if isinstance(history_updates, Mapping):
        for prev_tid, sanitized_text in history_updates.items():
            if isinstance(prev_tid, str) and isinstance(sanitized_text, str):
                conn.execute(
                    'UPDATE chat_turns SET provider_content = ? WHERE id = ? AND chat_id = ?',
                    (sanitized_text, prev_tid, chat_id),
                )

    existing = conn.execute(
        'SELECT id, work_record_entry_id, work_record_seq, work_record_recorded, policy_declines_json '
        'FROM chat_turns WHERE id = ?',
        (turn_id,),
    ).fetchone()
    policy_declines_json = rec.get('policy_declines_json')
    if existing is not None:
        if wr_recorded and (
            existing['work_record_entry_id'] != wr_entry_id
            or existing['work_record_seq'] != wr_seq
            or int(existing['work_record_recorded'] or 0) != 1
            or (policy_declines_json and existing['policy_declines_json'] != policy_declines_json)
        ):
            conn.execute(
                'UPDATE chat_turns SET work_record_entry_id = ?, work_record_seq = ?, work_record_recorded = 1, '
                'policy_declines_json = COALESCE(?, policy_declines_json) '
                'WHERE id = ?',
                (wr_entry_id, wr_seq, policy_declines_json, turn_id),
            )
    else:
        desired_index = int(rec['turn_index'])
        collision = conn.execute(
            'SELECT id FROM chat_turns WHERE chat_id = ? AND turn_index = ?',
            (chat_id, desired_index),
        ).fetchone()
        if collision is not None:
            max_row = conn.execute(
                'SELECT COALESCE(MAX(turn_index), 0) AS max_idx FROM chat_turns WHERE chat_id = ?',
                (chat_id,),
            ).fetchone()
            desired_index = (int(max_row['max_idx']) if max_row is not None else 0) + 1
        conn.execute(
            'INSERT INTO chat_turns('
            'id, chat_id, turn_index, role, content, provider_content, provider, model, '
            'requested_model, level, instruction_version, status, finish_reason, request_id, '
            'request_fingerprint, usage_json, cost_usd, cost_basis, outgoing_check_json, '
            'restore_map_json, parent_turn_id, replaces_turn_id, regenerates_turn_id, '
            'reply_received, status_reason, work_record_entry_id, work_record_seq, '
            'work_record_recorded, policy_declines_json, tool_calls_json, passage_pointers_json, '
            'citation_drafts_json, created_at'
            ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                turn_id,
                chat_id,
                desired_index,
                role,
                str(rec['content']),
                str(rec['provider_content']),
                str(rec['provider']),
                str(rec['model']),
                str(rec['requested_model']),
                str(rec['level']),
                str(rec.get('instruction_version') or PROJECT_BASE_INSTRUCTIONS_VERSION),
                str(rec['status']),
                rec.get('finish_reason'),
                rec.get('request_id'),
                rec.get('request_fingerprint'),
                rec.get('usage_json'),
                rec.get('cost_usd'),
                rec.get('cost_basis'),
                rec.get('outgoing_check_json'),
                rec.get('restore_map_json'),
                rec.get('parent_turn_id'),
                rec.get('replaces_turn_id'),
                rec.get('regenerates_turn_id'),
                1 if rec.get('reply_received') else 0,
                rec.get('status_reason'),
                wr_entry_id,
                wr_seq,
                wr_recorded,
                policy_declines_json,
                rec.get('tool_calls_json'),
                rec.get('passage_pointers_json'),
                rec.get('citation_drafts_json'),
                created_at,
            ),
        )
    if role == 'assistant' and isinstance(rec.get('suggested_selections'), list) and rec['suggested_selections']:
        _insert_turn_suggestions_in_conn(
            conn,
            chat_id=chat_id,
            turn_id=turn_id,
            home_kind='project',
            project_id=str(rec.get('project_id') or '') or None,
            suggestions=rec['suggested_selections'],
            created_at=created_at,
        )

    clear_cont_id = rec.get('clear_continuation_id')
    if isinstance(clear_cont_id, str) and clear_cont_id:
        conn.execute(
            'DELETE FROM chat_continuations WHERE chat_id = ? AND id = ?',
            (chat_id, clear_cont_id),
        )
        cont_req_id = rec.get('continue_request_id')
        cont_outcome = rec.get('continue_outcome_type')
        if isinstance(cont_req_id, str) and cont_req_id and isinstance(cont_outcome, str) and cont_outcome:
            _record_continue_receipt_in_conn(
                conn,
                continuation_id=clear_cont_id,
                chat_id=chat_id,
                request_id=cont_req_id,
                action=str(rec.get('continue_action') or 'continue'),
                outcome_type=cont_outcome,
                user_turn_id=str(rec.get('parent_turn_id') or '') or None,
                assistant_turn_id=turn_id,
                error_message=str(rec.get('continue_error_message') or '') or None,
                created_at=created_at,
            )

    next_title = rec.get('next_title')
    if role == 'user' and isinstance(next_title, str) and next_title.strip():
        conn.execute(
            'UPDATE chats SET title = CASE WHEN title_custom = 0 AND title = ? THEN ? ELSE title END, '
            'updated_at = CASE WHEN updated_at < ? THEN ? ELSE updated_at END WHERE id = ?',
            (DEFAULT_PROJECT_CHAT_TITLE, next_title, created_at, created_at, chat_id),
        )
    else:
        conn.execute(
            'UPDATE chats SET updated_at = CASE WHEN updated_at < ? THEN ? ELSE updated_at END WHERE id = ?',
            (created_at, created_at, chat_id),
        )
    saved = conn.execute('SELECT * FROM chat_turns WHERE id = ?', (turn_id,)).fetchone()
    assert saved is not None
    return saved


def validate_turn_id(raw: Any, label: str = 'turn') -> str:
    if not isinstance(raw, str) or _TURN_ID_RE.fullmatch(raw) is None:
        raise PrivateChatError(f'Invalid {label} identifier.')
    return raw


def validate_project_id(raw: Any) -> str:
    if not isinstance(raw, str) or _PROJECT_ID_RE.fullmatch(raw) is None or '..' in raw:
        raise PrivateChatError('Invalid project identifier.')
    return raw


def _resolve_project(lib: Any, project_id: str) -> dict[str, Any]:
    clean_pid = validate_project_id(project_id)
    try:
        return get_project(lib, clean_pid)
    except KeyError:
        raise PrivateChatNotFoundError('That project was not found.') from None
    except ValueError as exc:
        raise PrivateChatError(str(exc)) from None


def _clip_entry_summary(text: str) -> str:
    compact = ' '.join(text.split()).strip()
    if len(compact) <= MAX_SUMMARY:
        return compact
    return compact[: MAX_SUMMARY - 1].rstrip() + '…'


def _clip_status_reason(text: str) -> str:
    compact = ' '.join(text.split()).strip()
    if not compact:
        return 'Request did not complete.'
    if len(compact) <= MAX_ASSISTANT_CHAT_REASON:
        return compact
    return compact[: MAX_ASSISTANT_CHAT_REASON - 1].rstrip() + '…'


def _project_recording_notice(work_record_enabled: bool, archived: bool) -> str:
    if archived:
        return 'This project is archived. Restore it on the project page before starting or continuing project chats.'
    if work_record_enabled:
        return (
            'Work record is on: every turn is recorded live in this project’s work record as it happens '
            '(including edited prompts, regenerated replies, and interrupted requests). '
            'Project chats cannot be deleted individually while the work record is on; '
            'they are removed only through explicit work-record deletion on the project page. '
            'There is no off-the-record mode inside a project.'
        )
    return (
        'Work record is off: chats in this project stay with this project, are unrecorded, '
        'and can be deleted after confirmation. Enable the project work record on the project page '
        'if you want future turns recorded.'
    )


def _record_forbid_all_ai_block_if_enabled(
    lib: Any,
    *,
    project_id: str,
    chat_id: str,
    request_id: str,
    policy: Mapping[str, Any],
) -> None:
    """Record a code-enforced ``agent_policy_refusal`` when ``forbid_all_ai`` blocks chat on an enabled record."""
    from ..work_records import (
        _preflight_project_activity_locked,
        _work_records_writer,
        work_record_store,
    )

    if not policy.get('forbid_all_ai'):
        return
    reason = str(policy.get('forbid_all_ai_reason') or 'Assistant chat is unavailable under forbid_all_ai.')
    source = str(policy.get('forbid_all_ai_source') or 'project')
    if source not in ('course', 'project', 'course_and_project'):
        source = 'project'
    entry_id = stable('wre_chat_forbid', project_id, chat_id, request_id)
    wr_store = work_record_store(lib)
    try:
        with _work_records_writer(lib):
            decorated = _preflight_project_activity_locked(
                lib,
                project_id,
                wr_store,
                require_enabled=False,
                return_disabled=True,
            )
            if decorated is None or decorated.get('archived') or not decorated.get('work_record_enabled'):
                return
            live_policy = resolve_chat_policy_for_project(decorated)
            if not live_policy.get('forbid_all_ai'):
                return
            existing_entries = wr_store.entries(project_id)
            if any(e.entry_id == entry_id for e in existing_entries):
                return
            wr_store.append(
                project_id,
                actor=Actor.agent('Reading Room Assistant', actor_id='reading_room_assistant'),
                entry_type='agent_policy_refusal',
                category='ai_assistance',
                attestation='system_recorded',
                summary=_clip_entry_summary(f'Assistant chat blocked under forbid_all_ai: {reason}'),
                details={
                    'surface': 'project_assistant_chat',
                    'refusal_kind': 'code_enforced_block',
                    'enforcement': 'code',
                    'enforcement_label': TOOL_RULE_ENFORCEMENT_LABEL,
                    'rule': 'forbid_all_ai',
                    'rule_label': 'No AI assistance permitted',
                    'scope': 'project_policy',
                    'policy_source': source,
                    'override_allowed': True,
                    'reason': reason,
                    'chat_id': chat_id,
                    'request_id': request_id,
                },
                producer='reading_room_ui',
                timestamp=now(),
                entry_id=entry_id,
            )
    except (WorkRecordIntegrityError, ValueError, KeyError, OSError):
        # Never mask the code-enforced 409 policy block if work-record logging cannot run.
        return


def _combine_token_usage(usages: list[TokenUsage]) -> TokenUsage | None:
    if not usages:
        return None
    if len(usages) == 1:
        return usages[0]
    return TokenUsage(
        input_tokens=sum(u.input_tokens for u in usages),
        output_tokens=sum(u.output_tokens for u in usages),
        total_tokens=sum(u.total_tokens for u in usages),
        cached_input_tokens=sum(u.cached_input_tokens for u in usages),
        cache_creation_input_tokens=sum(u.cache_creation_input_tokens for u in usages),
        reasoning_tokens=sum(u.reasoning_tokens for u in usages),
        complete=all(u.complete for u in usages),
    )


def _combine_settlements(
    settlements: list[AssistantBudgetSettlement],
    *,
    combined_usage: TokenUsage | None = None,
) -> AssistantBudgetSettlement | None:
    if not settlements:
        return None
    if len(settlements) == 1:
        return settlements[0]
    last = settlements[-1]
    total_dollars = sum((s.dollars for s in settlements), Decimal('0'))
    total_reserved = sum((s.reserved_dollars for s in settlements), Decimal('0'))
    total_tokens = sum(int(s.tokens) for s in settlements)
    uncertain_item = next((s for s in settlements if s.uncertain), None)
    estimated_item = next((s for s in settlements if s.estimated), None)
    if uncertain_item is not None:
        basis = uncertain_item.cost_basis
    elif estimated_item is not None:
        basis = estimated_item.cost_basis
    elif all(s.cost_basis == 'actual' for s in settlements):
        basis = 'actual'
    else:
        non_released = [s for s in settlements if not str(s.cost_basis).startswith('released_')]
        basis = non_released[-1].cost_basis if non_released else last.cost_basis
    notes = [s.note for s in settlements if s.note]
    return AssistantBudgetSettlement(
        request_id=settlements[0].request_id,
        period=last.period,
        dollars=total_dollars,
        reserved_dollars=total_reserved,
        cost_basis=basis,
        uncertain=any(s.uncertain for s in settlements),
        estimated=any(s.estimated for s in settlements),
        tokens=total_tokens,
        usage=combined_usage.to_dict() if combined_usage is not None else last.usage,
        created_at=last.created_at,
        note=' '.join(notes),
    )


def _parse_policy_declines_json(raw: Any) -> list[dict[str, Any]]:
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, Mapping):
            continue
        rule = str(item.get('rule') or '').strip()
        if not rule:
            continue
        src = str(item.get('policy_source') or 'project').strip() or 'project'
        raw_seq = item.get('work_record_seq')
        wr_seq = int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
        cleaned.append({
            'rule': rule,
            'rule_label': str(item.get('rule_label') or rule),
            'policy_source': src,
            'policy_source_label': str(item.get('policy_source_label') or policy_source_display_label(src)),
            'enforcement': 'code' if item.get('enforcement') == 'code' else 'instruction',
            'enforcement_label': str(item.get('enforcement_label') or 'Instruction the assistant follows'),
            'reason': str(item.get('reason') or ''),
            'offered_alternative': str(item.get('offered_alternative') or ''),
            'syllabus_statement_present': bool(item.get('syllabus_statement_present')),
            'syllabus_statement_quoted': bool(item.get('syllabus_statement_quoted')),
            'tool_call_id': str(item['tool_call_id']) if isinstance(item.get('tool_call_id'), str) else None,
            'work_record_entry_id': (
                str(item['work_record_entry_id']) if isinstance(item.get('work_record_entry_id'), str) else None
            ),
            'work_record_seq': wr_seq,
        })
    return cleaned


def _recorded_work_record_title(title: str, title_custom: bool) -> str:
    """Use a neutral recorded title unless the author explicitly named the chat (prevents prompt leakage)."""
    cleaned = str(title or '').strip()
    if title_custom and cleaned:
        return cleaned
    return 'Project assistant chat'


def _bounded_outgoing_request_id(prefix: str, request_id: str, idx: int) -> str:
    """Build a valid <=160-char identifier for derived outgoing-check work-record entries."""
    candidate = f'{prefix}_{request_id}_{idx}'
    if len(candidate) <= 160:
        return candidate
    digest = hashlib.sha256(f'{prefix}:{request_id}:{idx}'.encode('utf-8')).hexdigest()[:32]
    return f'{prefix}_{digest}_{idx}'


def _validate_recorded_ancestry(
    row_by_id: Mapping[str, sqlite3.Row],
    *,
    parent_turn_id: str | None = None,
    replaces_turn_id: str | None = None,
    regenerates_turn_id: str | None = None,
    target_user_turn_id: str | None = None,
) -> None:
    """Refuse appending recorded work-record turns that reference unrecorded SQLite-only turns."""
    unrecorded_msg = (
        'This chat contains unrecorded turns from when the project work record was off. '
        'Start a new project chat so recorded turns keep a complete, verifiable work-record chain.'
    )
    for ref_id in (replaces_turn_id, regenerates_turn_id, target_user_turn_id):
        if ref_id is None:
            continue
        row = row_by_id.get(ref_id)
        if row is not None and not bool(row['work_record_recorded']):
            raise PrivateChatConflictError(unrecorded_msg, code='unrecorded_branch_reference')

    seen: set[str] = set()
    cur = parent_turn_id
    while cur is not None and cur not in seen:
        seen.add(cur)
        row = row_by_id.get(cur)
        if row is None:
            break
        if not bool(row['work_record_recorded']):
            raise PrivateChatConflictError(unrecorded_msg, code='unrecorded_branch_reference')
        raw_parent = row['parent_turn_id']
        cur = str(raw_parent) if isinstance(raw_parent, str) and raw_parent else None


def _chat_deletability(
    *,
    work_record_enabled: bool,
    recorded_turn_count: int,
    origin_home_kind: str = 'project',
    linked_at: str | None = None,
) -> tuple[bool, bool, str]:
    has_recorded = recorded_turn_count > 0
    is_linked = bool(linked_at) or origin_home_kind in ('private', 'course')
    belongs_to_work_record = bool(work_record_enabled or has_recorded)
    if work_record_enabled:
        return (
            belongs_to_work_record,
            False,
            'Project chats cannot be deleted while this project’s work record is on. '
            'Deletion happens only through explicit work-record deletion on the project page.',
        )
    if has_recorded:
        return (
            belongs_to_work_record,
            False,
            'This chat has turns recorded in the project work record (currently paused). '
            'Recorded chats are removed only through explicit work-record deletion on the project page.',
        )
    if is_linked:
        origin_word = 'course' if origin_home_kind == 'course' else 'private'
        return (
            belongs_to_work_record,
            False,
            f'This chat was linked to this project from a {origin_word} chat and can no longer be deleted individually.',
        )
    return (False, True, '')


def _select_project_turn_rows_ro(conn: sqlite3.Connection, chat_id: str) -> list[sqlite3.Row]:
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
        'restore_map_json',
        'parent_turn_id',
        'replaces_turn_id',
        'regenerates_turn_id',
        'reply_received',
        'status_reason',
        'work_record_entry_id',
        'work_record_seq',
        'work_record_recorded',
        'linked_after_the_fact',
        'linked_at',
        'link_entry_id',
        'policy_declines_json',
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


def _serialize_project_turn_row(
    row: sqlite3.Row,
    *,
    lib: Any = None,
    resolved_cache: dict[str, dict[str, Any]] | None = None,
    preview_cache: dict[str, Any] | None = None,
    suggestion_rows: list[sqlite3.Row] | None = None,
) -> dict[str, Any]:
    usage = _parse_optional_json_dict(row['usage_json'], 'turn usage')
    outgoing = _parse_optional_json_dict(row['outgoing_check_json'], 'turn outgoing check')
    row_keys = set(row.keys())
    raw_tool_calls = (
        _parse_optional_json_list(row['tool_calls_json'], 'turn tool calls')
        if 'tool_calls_json' in row_keys
        else None
    )
    raw_pointers = (
        _parse_optional_json_list(row['passage_pointers_json'], 'turn passage pointers')
        if 'passage_pointers_json' in row_keys
        else None
    )
    citation_drafts = (
        _parse_optional_json_list(row['citation_drafts_json'], 'turn citation drafts')
        if 'citation_drafts_json' in row_keys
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
    is_assistant = str(row['role']) == 'assistant'
    resolved_pointers = (
        resolve_turn_passage_pointers(
            lib,
            raw_pointers,
            reply_text=content if is_assistant else '',
            resolved_cache=resolved_cache,
        )
        if lib is not None and (raw_pointers or (is_assistant and '[pp_' in content))
        else (raw_pointers or [])
    )
    level = str(row['level'])
    has_restored_withheld = bool(outgoing and outgoing.get('restored_withheld_count', 0) > 0)
    raw_reply_received = row['reply_received']
    reply_received = (
        bool(raw_reply_received)
        if raw_reply_received is not None
        else (str(row['role']) == 'user' or bool(str(row['content'] or '').strip()))
    )
    raw_wr_seq = row['work_record_seq']
    wr_seq = int(raw_wr_seq) if isinstance(raw_wr_seq, int) and not isinstance(raw_wr_seq, bool) else None
    keys = set(row.keys())
    linked_after = bool(row['linked_after_the_fact']) if 'linked_after_the_fact' in keys else False
    raw_linked_at = row['linked_at'] if 'linked_at' in keys else None
    raw_link_eid = row['link_entry_id'] if 'link_entry_id' in keys else None
    return {
        'id': str(row['id']),
        'chat_id': str(row['chat_id']),
        'turn_index': int(row['turn_index']),
        'role': str(row['role']),
        'content': str(row['content']),
        'provider': str(row['provider']),
        'model': str(row['model']),
        'requested_model': str(row['requested_model']),
        'level': level,
        'level_label': _level_label(level),
        'instruction_version': str(row['instruction_version']),
        'status': str(row['status']),
        'reply_received': reply_received,
        'status_reason': str(row['status_reason']) if row['status_reason'] is not None else None,
        'finish_reason': str(row['finish_reason']) if row['finish_reason'] is not None else None,
        'request_id': str(row['request_id']) if row['request_id'] is not None else None,
        'usage': usage,
        'cost_usd': str(row['cost_usd']) if row['cost_usd'] is not None else None,
        'cost_basis': str(row['cost_basis']) if row['cost_basis'] is not None else None,
        'outgoing_check': outgoing,
        'has_restored_withheld': has_restored_withheld,
        'parent_turn_id': str(row['parent_turn_id']) if row['parent_turn_id'] is not None else None,
        'replaces_turn_id': str(row['replaces_turn_id']) if row['replaces_turn_id'] is not None else None,
        'regenerates_turn_id': str(row['regenerates_turn_id']) if row['regenerates_turn_id'] is not None else None,
        'work_record_entry_id': str(row['work_record_entry_id']) if row['work_record_entry_id'] is not None else None,
        'work_record_seq': wr_seq,
        'work_record_recorded': bool(row['work_record_recorded']),
        'linked_after_the_fact': linked_after,
        'linked_at': str(raw_linked_at) if raw_linked_at is not None else None,
        'link_entry_id': str(raw_link_eid) if raw_link_eid is not None else None,
        'policy_declines': _parse_policy_declines_json(row['policy_declines_json']),
        'tool_calls': raw_tool_calls or [],
        'passage_pointers': resolved_pointers,
        'suggested_selections': suggested_selections,
        'citation_drafts': citation_drafts,
        'created_at': str(row['created_at']),
    }


def _annotate_project_turns(
    raw_turns: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], int, int]:
    """Annotate every turn with sibling branch indices and compute the default latest path."""
    if not raw_turns:
        return [], [], [], 0, 0

    latest_ids = resolve_latest_turn_path(raw_turns)
    latest_set = set(latest_ids)
    siblings_by_key: dict[tuple[str, str], list[str]] = {}
    answered_user_ids: set[str] = set()
    branch_events = 0
    recorded_count = 0

    for t in raw_turns:
        key = (str(t['role']), str(t.get('parent_turn_id') or ''))
        siblings_by_key.setdefault(key, []).append(str(t['id']))
        if t['role'] == 'assistant' and t.get('parent_turn_id'):
            answered_user_ids.add(str(t['parent_turn_id']))
        if t.get('replaces_turn_id') or t.get('regenerates_turn_id'):
            branch_events += 1
        if t.get('work_record_recorded'):
            recorded_count += 1

    annotated_all: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for t in raw_turns:
        key = (str(t['role']), str(t.get('parent_turn_id') or ''))
        sibs = siblings_by_key.get(key, [str(t['id'])])
        idx = sibs.index(str(t['id'])) + 1 if str(t['id']) in sibs else 1
        enriched = {
            **t,
            'branch_index': idx,
            'branch_count': len(sibs),
            'sibling_turn_ids': list(sibs),
            'on_latest_path': str(t['id']) in latest_set,
            'has_assistant_reply': (str(t['id']) in answered_user_ids) if t['role'] == 'user' else True,
        }
        annotated_all.append(enriched)
        by_id[str(t['id'])] = enriched

    latest_path = [by_id[tid] for tid in latest_ids if tid in by_id]
    return latest_path, annotated_all, latest_ids, branch_events, recorded_count


def _select_project_chat_cols_expr(chat_cols: set[str]) -> str:
    wanted = [
        'id',
        'home_kind',
        'origin_home_kind',
        'project_id',
        'course_id',
        'linked_from_course_id',
        'linked_at',
        'link_entry_id',
        'linked_started_project',
        'title',
        'title_custom',
        'level',
        'created_at',
        'updated_at',
    ]
    return ', '.join(c if c in chat_cols else f'NULL AS {c}' for c in wanted)


def _serialize_project_chat_summary(
    row: sqlite3.Row,
    *,
    project: Mapping[str, Any],
    turn_count: int,
    latest_path_turn_count: int,
    recorded_turn_count: int,
    branch_count: int,
) -> dict[str, Any]:
    level = str(row['level'])
    work_record_enabled = bool(project.get('work_record_enabled'))
    keys = set(row.keys())
    raw_origin = row['origin_home_kind'] if 'origin_home_kind' in keys else None
    origin_home_kind = (
        str(raw_origin)
        if isinstance(raw_origin, str) and raw_origin in ('project', 'course', 'private')
        else 'project'
    )
    raw_linked_at = row['linked_at'] if 'linked_at' in keys else None
    linked_at = str(raw_linked_at) if raw_linked_at is not None else None
    raw_linked_course_id = row['linked_from_course_id'] if 'linked_from_course_id' in keys else None
    linked_from_course_id = str(raw_linked_course_id) if raw_linked_course_id is not None else None
    raw_link_eid = row['link_entry_id'] if 'link_entry_id' in keys else None
    link_entry_id = str(raw_link_eid) if raw_link_eid is not None else None
    linked_started = bool(row['linked_started_project']) if 'linked_started_project' in keys else False
    linked_from_course_title = (
        str(project['parent_title'])
        if linked_from_course_id
        and linked_from_course_id == project.get('course_id')
        and project.get('parent_title')
        else None
    )
    belongs, deletable, blocked_reason = _chat_deletability(
        work_record_enabled=work_record_enabled,
        recorded_turn_count=recorded_turn_count,
        origin_home_kind=origin_home_kind,
        linked_at=linked_at,
    )
    return {
        'id': str(row['id']),
        'home_kind': 'project',
        'origin_home_kind': origin_home_kind,
        'project_id': str(project['id']),
        'linked_from_course_id': linked_from_course_id,
        'linked_from_course_title': linked_from_course_title,
        'linked_at': linked_at,
        'link_entry_id': link_entry_id,
        'started_project_from_chat': linked_started,
        'title': str(row['title']),
        'title_custom': bool(row['title_custom']),
        'level': level,
        'level_label': _level_label(level),
        'turn_count': int(turn_count),
        'latest_path_turn_count': int(latest_path_turn_count),
        'recorded_turn_count': int(recorded_turn_count),
        'branch_count': int(branch_count),
        'work_record_enabled': work_record_enabled,
        'belongs_to_work_record': belongs,
        'deletable': deletable,
        'delete_blocked_reason': blocked_reason,
        'created_at': str(row['created_at']),
        'updated_at': str(row['updated_at']),
    }


def list_project_chats(lib: Any, project_id: str) -> list[dict[str, Any]]:
    """List all chats belonging to ``project_id`` ordered by most recently updated first."""
    project = _resolve_project(lib, project_id)
    reconcile_project_chat_journal(lib, project['id'])
    state_dir = Path(lib.state)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        return []
    try:
        with conn:
            chat_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
            if 'project_id' not in chat_cols:
                return []
            select_expr = _select_project_chat_cols_expr(chat_cols)
            chat_rows = conn.execute(
                f'SELECT {select_expr} '
                "FROM chats WHERE home_kind = 'project' AND project_id = ? "
                'ORDER BY updated_at DESC, id DESC',
                (project['id'],),
            ).fetchall()
            summaries: list[dict[str, Any]] = []
            for crow in chat_rows:
                trows = _select_project_turn_rows_ro(conn, str(crow['id']))
                raw_turns = [_serialize_project_turn_row(r) for r in trows]
                latest_path, _all_turns, _latest_ids, branch_count, recorded_count = _annotate_project_turns(raw_turns)
                summaries.append(
                    _serialize_project_chat_summary(
                        crow,
                        project=project,
                        turn_count=len(raw_turns),
                        latest_path_turn_count=len(latest_path),
                        recorded_turn_count=recorded_count,
                        branch_count=branch_count,
                    )
                )
            return summaries
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Project chats could not be read: {exc}') from None


def get_project_chat(lib: Any, project_id: str, chat_id: str) -> dict[str, Any]:
    """Return one project chat with its default latest path AND complete branch turns."""
    project = _resolve_project(lib, project_id)
    clean_chat_id = validate_chat_id(chat_id)
    reconcile_project_chat_journal(lib, project['id'])
    state_dir = Path(lib.state)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        raise PrivateChatNotFoundError('That project chat was not found.')
    try:
        with conn:
            chat_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
            if 'project_id' not in chat_cols:
                raise PrivateChatNotFoundError('That project chat was not found.')
            select_expr = _select_project_chat_cols_expr(chat_cols)
            chat_row = conn.execute(
                f'SELECT {select_expr} '
                "FROM chats WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                (clean_chat_id, project['id']),
            ).fetchone()
            if chat_row is None:
                raise PrivateChatNotFoundError('That project chat was not found.')
            turn_rows = _select_project_turn_rows_ro(conn, clean_chat_id)
            suggestions_by_turn = _load_chat_suggestions_by_turn_ro(conn, clean_chat_id)
            shared_ptr_cache: dict[str, dict[str, Any]] = {}
            shared_preview_cache: dict[str, Any] = {}
            pending_cont, _ = _load_pending_continuation_ro(
                lib,
                conn,
                clean_chat_id,
                home_kind='project',
                project_id=str(project['id']),
                resolved_cache=shared_ptr_cache,
                preview_cache=shared_preview_cache,
            )
    except PrivateChatNotFoundError:
        raise
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Project chat could not be read: {exc}') from None

    raw_turns = [
        _serialize_project_turn_row(
            r,
            lib=lib,
            resolved_cache=shared_ptr_cache,
            preview_cache=shared_preview_cache,
            suggestion_rows=suggestions_by_turn.get(str(r['id'])),
        )
        for r in turn_rows
    ]
    latest_path, all_turns, latest_ids, branch_count, recorded_count = _annotate_project_turns(raw_turns)
    summary = _serialize_project_chat_summary(
        chat_row,
        project=project,
        turn_count=len(all_turns),
        latest_path_turn_count=len(latest_path),
        recorded_turn_count=recorded_count,
        branch_count=branch_count,
    )
    return {
        **summary,
        'turns': latest_path,
        'all_turns': all_turns,
        'latest_path_turn_ids': latest_ids,
        'pending_continuation': pending_cont,
    }


def _assert_project_chat_exists(lib: Any, project_id: str, chat_id: str) -> None:
    """Verify ``chat_id`` exists and belongs to ``project_id`` (read-only)."""
    state_dir = Path(lib.state)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        raise PrivateChatNotFoundError('That project chat was not found.')
    try:
        with conn:
            chat_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
            if 'project_id' not in chat_cols:
                raise PrivateChatNotFoundError('That project chat was not found.')
            row = conn.execute(
                "SELECT 1 FROM chats WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                (chat_id, project_id),
            ).fetchone()
            if row is None:
                raise PrivateChatNotFoundError('That project chat was not found.')
    except PrivateChatNotFoundError:
        raise
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Project chat could not be read: {exc}') from None


def create_project_chat(
    lib: Any,
    project_id: str,
    *,
    title: str | None = None,
    level: str | None = None,
) -> dict[str, Any]:
    """Create a new durable project chat (never off the record)."""
    project = _resolve_project(lib, project_id)
    if project.get('archived'):
        raise PrivateChatConflictError(
            'This project is archived. Restore the project before starting a new project chat.'
        )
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
        clean_title = DEFAULT_PROJECT_CHAT_TITLE
        title_custom = 0
    chat_id = uid('chat')
    ts = now()
    created_with_wr = 1 if project.get('work_record_enabled') else 0
    with _chat_store_lock(state_dir):
        with _open_chat_db_rw(state_dir) as conn:
            conn.execute(
                'INSERT INTO chats('
                'id, home_kind, origin_home_kind, project_id, course_id, created_with_work_record, '
                'title, title_custom, level, created_at, updated_at'
                ") VALUES(?, 'project', 'project', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    chat_id,
                    project['id'],
                    project.get('course_id'),
                    created_with_wr,
                    clean_title,
                    title_custom,
                    chosen_level,
                    ts,
                    ts,
                ),
            )
    return get_project_chat(lib, project['id'], chat_id)


def rename_project_chat(lib: Any, project_id: str, chat_id: str, title: str) -> dict[str, Any]:
    """Rename an existing project chat label (historical work-record entries stay unchanged)."""
    project = _resolve_project(lib, project_id)
    if project.get('archived'):
        raise PrivateChatConflictError(
            'This project is archived. Restore the project before renaming project chats.'
        )
    clean_chat_id = validate_chat_id(chat_id)
    clean_title = validate_chat_title(title)
    state_dir = Path(lib.state)
    ts = now()
    with _chat_store_lock(state_dir):
        if not _db_exists_for_update(state_dir):
            raise PrivateChatNotFoundError('That project chat was not found.')
        with _open_chat_db_rw(state_dir) as conn:
            cursor = conn.execute(
                'UPDATE chats SET title = ?, title_custom = 1, updated_at = ? '
                "WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                (clean_title, ts, clean_chat_id, project['id']),
            )
            if cursor.rowcount == 0:
                raise PrivateChatNotFoundError('That project chat was not found.')
    return get_project_chat(lib, project['id'], clean_chat_id)


def set_project_chat_level(lib: Any, project_id: str, chat_id: str, level: str) -> dict[str, Any]:
    """Switch the model level for one project chat (Everyday, Careful, or configured Custom)."""
    project = _resolve_project(lib, project_id)
    if project.get('archived'):
        raise PrivateChatConflictError(
            'This project is archived. Restore the project before changing the model level.'
        )
    clean_chat_id = validate_chat_id(chat_id)
    state_dir = Path(lib.state)
    cfg = read_assistant_config(state_dir)
    chosen_level = validate_chat_level(level, cfg=cfg)
    ts = now()
    with _chat_store_lock(state_dir):
        if not _db_exists_for_update(state_dir):
            raise PrivateChatNotFoundError('That project chat was not found.')
        with _open_chat_db_rw(state_dir) as conn:
            cursor = conn.execute(
                'UPDATE chats SET level = ?, updated_at = ? '
                "WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                (chosen_level, ts, clean_chat_id, project['id']),
            )
            if cursor.rowcount == 0:
                raise PrivateChatNotFoundError('That project chat was not found.')
    return get_project_chat(lib, project['id'], clean_chat_id)


def delete_project_chat(
    lib: Any,
    project_id: str,
    chat_id: str,
    *,
    confirmed: bool = False,
) -> dict[str, Any]:
    """Delete an unrecorded project chat after confirmation; strictly refused if work record is enabled or turns were recorded."""
    from ..projects import _decorate_project, _require_project, load_store
    from ..work_records import _overlay_pending_target_updates, _work_records_writer

    clean_pid = validate_project_id(project_id)
    clean_chat_id = validate_chat_id(chat_id)
    if confirmed is not True:
        raise PrivateChatError('Confirm deletion before removing this project chat.')

    state_dir = Path(lib.state)
    if has_active_chat_request(clean_chat_id, state_dir=state_dir):
        raise PrivateChatConflictError(
            'Stop the in-progress reply before deleting this project chat.'
        )

    # Acquire writer(lib.state) BEFORE _chat_store_lock so enabling the work record cannot race with deletion.
    with _work_records_writer(lib):
        if has_active_chat_request(clean_chat_id, state_dir=state_dir):
            raise PrivateChatConflictError(
                'Stop the in-progress reply before deleting this project chat.'
            )
        _reconcile_project_chat_journal_locked(lib, project_id=clean_pid)
        store = load_store(lib)
        try:
            raw_project = _require_project(store, clean_pid)
        except KeyError:
            raise PrivateChatNotFoundError('That project was not found.') from None
        effective_project = _decorate_project(store, _overlay_pending_target_updates(raw_project))
        work_record_enabled = bool(effective_project.get('work_record_enabled'))
        if work_record_enabled:
            raise PrivateChatConflictError(
                'Project chats cannot be deleted while this project’s work record is on. '
                'Deletion happens only through explicit work-record deletion on the project page.'
            )
        with _chat_store_lock(state_dir):
            if not _db_exists_for_update(state_dir):
                raise PrivateChatNotFoundError('That project chat was not found.')
            with _open_chat_db_rw(state_dir) as conn:
                row = conn.execute(
                    'SELECT id, title, origin_home_kind, linked_at '
                    "FROM chats WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                    (clean_chat_id, clean_pid),
                ).fetchone()
                if row is None:
                    raise PrivateChatNotFoundError('That project chat was not found.')
                origin_kind = str(row['origin_home_kind'] or 'project')
                if row['linked_at'] is not None or origin_kind in ('private', 'course'):
                    origin_word = 'course' if origin_kind == 'course' else 'private'
                    raise PrivateChatConflictError(
                        f'This chat was linked to this project from a {origin_word} chat and can no longer be deleted individually.',
                        code='chat_linked',
                    )
                rec_row = conn.execute(
                    'SELECT COUNT(*) AS cnt FROM chat_turns WHERE chat_id = ? AND work_record_recorded = 1',
                    (clean_chat_id,),
                ).fetchone()
                recorded_cnt = int(rec_row['cnt']) if rec_row is not None else 0
                if recorded_cnt > 0:
                    raise PrivateChatConflictError(
                        'This chat contains turns recorded in the project work record (currently paused). '
                        'Recorded chats are removed only through explicit work-record deletion on the project page.'
                    )
                deleted_title = str(row['title'])
                conn.execute('DELETE FROM chat_continue_receipts WHERE chat_id = ?', (clean_chat_id,))
                conn.execute('DELETE FROM chat_continuations WHERE chat_id = ?', (clean_chat_id,))
                conn.execute('DELETE FROM chat_selection_suggestions WHERE chat_id = ?', (clean_chat_id,))
                conn.execute('DELETE FROM chat_turns WHERE chat_id = ?', (clean_chat_id,))
                conn.execute(
                    "DELETE FROM chats WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                    (clean_chat_id, clean_pid),
                )
        _purge_journal_files_locked(state_dir, project_id=clean_pid, chat_ids={clean_chat_id})
    return {
        'ok': True,
        'deleted_id': clean_chat_id,
        'deleted_title': deleted_title,
        'message': f'Deleted unrecorded project chat “{deleted_title}”.',
    }


def delete_project_chats_for_deleted_record(
    lib: Any,
    project_id: str,
    *,
    include_unrecorded: bool = False,
) -> int:
    """Remove project chats owned by a deleted project work record (caller holds ``writer(lib.state)``)."""
    clean_pid = validate_project_id(project_id)
    state_dir = Path(lib.state)
    with _chat_store_lock(state_dir):
        if not _db_exists_for_update(state_dir):
            return 0
        with _open_chat_db_rw(state_dir) as conn:
            if include_unrecorded:
                rows = conn.execute(
                    'SELECT id, origin_home_kind, linked_from_course_id, created_at '
                    "FROM chats WHERE home_kind = 'project' AND project_id = ?",
                    (clean_pid,),
                ).fetchall()
            else:
                rows = conn.execute(
                    'SELECT DISTINCT c.id, c.origin_home_kind, c.linked_from_course_id, c.created_at FROM chats c '
                    'LEFT JOIN chat_turns t ON t.chat_id = c.id '
                    "WHERE c.home_kind = 'project' AND c.project_id = ? "
                    'AND (c.created_with_work_record = 1 OR t.work_record_recorded = 1)',
                    (clean_pid,),
                ).fetchall()
            if not rows:
                return 0
            deleted_ids: list[str] = []
            handled_ids: list[str] = []
            for r in rows:
                cid = str(r['id'])
                handled_ids.append(cid)
                orig_kind = str(r['origin_home_kind'] or 'project')
                orig_course_id = str(r['linked_from_course_id'] or '').strip()
                conn.execute('DELETE FROM chat_continue_receipts WHERE chat_id = ?', (cid,))
                conn.execute('DELETE FROM chat_continuations WHERE chat_id = ?', (cid,))
                if orig_kind == 'course' and orig_course_id:
                    # Course chats can outlive a deleted project work record: keep ONLY the original
                    # pre-link course turns (linked_after_the_fact = 1) and remove post-link project turns.
                    conn.execute(
                        'DELETE FROM chat_selection_suggestions WHERE chat_id = ? '
                        'AND turn_id IN (SELECT id FROM chat_turns WHERE chat_id = ? AND COALESCE(linked_after_the_fact, 0) = 0)',
                        (cid, cid),
                    )
                    conn.execute(
                        'DELETE FROM chat_turns WHERE chat_id = ? AND COALESCE(linked_after_the_fact, 0) = 0',
                        (cid,),
                    )
                    conn.execute(
                        "UPDATE chat_selection_suggestions SET home_kind = 'course', project_id = NULL, "
                        'suggestion_work_record_entry_id = NULL, suggestion_work_record_seq = NULL, '
                        'decision_work_record_entry_id = NULL, decision_work_record_seq = NULL '
                        'WHERE chat_id = ?',
                        (cid,),
                    )
                    conn.execute(
                        'UPDATE chat_turns SET work_record_entry_id = NULL, work_record_seq = NULL, '
                        'work_record_recorded = 0, linked_after_the_fact = 0, linked_at = NULL, '
                        'link_entry_id = NULL WHERE chat_id = ?',
                        (cid,),
                    )
                    latest_turn_row = conn.execute(
                        'SELECT created_at FROM chat_turns WHERE chat_id = ? ORDER BY turn_index DESC LIMIT 1',
                        (cid,),
                    ).fetchone()
                    restored_updated_at = (
                        str(latest_turn_row['created_at'])
                        if latest_turn_row is not None and latest_turn_row['created_at']
                        else str(r['created_at'])
                    )
                    conn.execute(
                        "UPDATE chats SET home_kind = 'course', project_id = NULL, course_id = ?, "
                        'linked_at = NULL, link_entry_id = NULL, linked_started_project = 0, '
                        'created_with_work_record = 0, updated_at = ? WHERE id = ?',
                        (orig_course_id, restored_updated_at, cid),
                    )
                    decline_rows = conn.execute(
                        'SELECT id, policy_declines_json FROM chat_turns '
                        'WHERE chat_id = ? AND policy_declines_json IS NOT NULL',
                        (cid,),
                    ).fetchall()
                    for drow in decline_rows:
                        cleaned_declines = [
                            {**d, 'work_record_entry_id': None, 'work_record_seq': None}
                            for d in _parse_policy_declines_json(drow['policy_declines_json'])
                        ]
                        conn.execute(
                            'UPDATE chat_turns SET policy_declines_json = ? WHERE id = ?',
                            (json.dumps(cleaned_declines, ensure_ascii=False), str(drow['id'])),
                        )
                    conn.execute(
                        'DELETE FROM chat_project_links WHERE chat_id = ? AND project_id = ?',
                        (cid, clean_pid),
                    )
                else:
                    deleted_ids.append(cid)
                    conn.execute('DELETE FROM chat_project_links WHERE chat_id = ?', (cid,))
                    conn.execute('DELETE FROM chat_selection_suggestions WHERE chat_id = ?', (cid,))
                    conn.execute('DELETE FROM chat_turns WHERE chat_id = ?', (cid,))
                    conn.execute('DELETE FROM chats WHERE id = ?', (cid,))
            _purge_journal_files_locked(
                state_dir,
                project_id=clean_pid,
                chat_ids=None if include_unrecorded else set(handled_ids),
            )
            return len(deleted_ids)


def project_chat_workspace_view(
    lib: Any,
    project_id: str,
    *,
    chat_id: str | None = None,
    keychain: KeychainBackend | None = None,
) -> dict[str, Any]:
    """Read-only workspace snapshot for ``/projects/{project_id}/chat`` and JSON API."""
    from ..work_records import work_record_store

    project = _resolve_project(lib, project_id)
    state_dir = Path(lib.state)
    reconcile_error = ''
    try:
        reconcile_project_chat_journal(lib, project['id'])
    except PrivateChatStorageError as exc:
        reconcile_error = str(exc)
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

    work_record_enabled = bool(project.get('work_record_enabled'))
    archived = bool(project.get('archived'))
    wr_valid = True
    wr_status = 'empty'
    wr_entry_count = 0
    wr_error = ''
    try:
        ver = work_record_store(lib).verify(project['id'])
        wr_valid = bool(ver.valid)
        wr_status = str(ver.status)
        wr_entry_count = int(ver.entry_count)
        if not wr_valid:
            wr_error = (
                ver.issues[0].message
                if ver.issues
                else 'Project work record failed integrity verification.'
            )
    except (OSError, ValueError) as exc:
        wr_valid = False
        wr_status = 'tampered'
        wr_error = str(exc)

    chats_unavailable = bool(reconcile_error)
    chats_error = reconcile_error
    chats: list[dict[str, Any]] = []
    active_chat: dict[str, Any] | None = None
    if not chats_unavailable:
        try:
            chats = list_project_chats(lib, project['id'])
            if chat_id is not None:
                active_chat = get_project_chat(lib, project['id'], chat_id)
        except PrivateChatNotFoundError:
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

    policy = resolve_chat_policy_for_project(project)
    forbid_all_ai_reason = policy['forbid_all_ai_reason']
    enabled = bool(cfg is not None and cfg['enabled'] is True)
    can_chat = bool(
        enabled
        and cred.present
        and budget_meter.get('accepted') is True
        and budget_meter.get('unavailable') is not True
        and budget_meter.get('at_limit') is not True
        and not config_error
        and not chats_unavailable
        and not archived
        and forbid_all_ai_reason is None
        and (not work_record_enabled or wr_valid)
    )
    blocker_reason = ''
    if archived:
        blocker_reason = 'This project is archived. Restore it on the project page before sending messages.'
    elif forbid_all_ai_reason is not None:
        blocker_reason = forbid_all_ai_reason
    elif work_record_enabled and not wr_valid:
        blocker_reason = (
            f'This project’s work record failed integrity verification ({wr_error}). '
            'Project chats cannot append new turns until the work record issue is resolved.'
        )
    elif config_error:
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
        'project': {
            'id': str(project['id']),
            'title': str(project.get('title') or project['id']),
            'archived': archived,
            'course_id': policy['course_id'],
            'course_title': policy['course_title'],
            'work_record_enabled': work_record_enabled,
            'work_record_valid': wr_valid,
            'work_record_status': wr_status,
            'work_record_entry_count': wr_entry_count,
            'work_record_error': wr_error,
            'recording_notice': _project_recording_notice(work_record_enabled, archived),
        },
        'policy': policy,
        'chats': chats,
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
            'instruction_version': PROJECT_BASE_INSTRUCTIONS_VERSION,
            'instruction_doc_path': BASE_INSTRUCTIONS_DOC_PATH,
            'catalog_version': catalog.catalog_version,
        },
        'budget': budget_meter,
    }


def _project_request_fingerprint(
    *,
    kind: str,
    project_id: str,
    chat_id: str,
    level: str,
    message: str | None = None,
    parent_turn_id: str | None = None,
    replaces_turn_id: str | None = None,
    target_turn_id: str | None = None,
    outgoing_decision: str | None = None,
    match_decisions: Mapping[str, str] | None = None,
) -> str:
    payload = json.dumps(
        {
            'kind': kind,
            'project_id': project_id,
            'chat_id': chat_id,
            'level': level,
            'message': message,
            'parent_turn_id': parent_turn_id,
            'replaces_turn_id': replaces_turn_id,
            'target_turn_id': target_turn_id,
            'outgoing_decision': outgoing_decision,
            'match_decisions': dict(sorted(match_decisions.items())) if match_decisions else None,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _lookup_project_request_turns(
    lib: Any,
    chat_id: str,
    request_id: str,
    fingerprint: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    state_dir = Path(lib.state)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        return None, None
    try:
        with conn:
            cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chat_turns)').fetchall()}
            wanted = [
                'id', 'chat_id', 'turn_index', 'role', 'content', 'provider_content',
                'provider', 'model', 'requested_model', 'level', 'instruction_version',
                'status', 'finish_reason', 'request_id', 'request_fingerprint',
                'usage_json', 'cost_usd', 'cost_basis', 'outgoing_check_json',
                'restore_map_json', 'parent_turn_id', 'replaces_turn_id',
                'regenerates_turn_id', 'reply_received', 'status_reason',
                'work_record_entry_id', 'work_record_seq', 'work_record_recorded',
                'policy_declines_json', 'tool_calls_json', 'passage_pointers_json', 'citation_drafts_json', 'created_at',
            ]
            select_exprs = [c if c in cols else f'NULL AS {c}' for c in wanted]
            rows = conn.execute(
                f'SELECT {", ".join(select_exprs)} FROM chat_turns WHERE request_id = ? ORDER BY turn_index ASC',
                (request_id,),
            ).fetchall()
            suggestions_by_turn = _load_chat_suggestions_by_turn_ro(conn, chat_id)
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Project chat replay lookup failed: {exc}') from None
    if not rows:
        return None, None
    for row in rows:
        if str(row['chat_id']) != chat_id or str(row['request_fingerprint'] or '') != fingerprint:
            raise PrivateChatConflictError(
                'That request identifier was already used for a different message.'
            )
    user_row = next((r for r in rows if str(r['role']) == 'user'), None)
    asst_row = next((r for r in rows if str(r['role']) == 'assistant'), None)
    return (
        _serialize_project_turn_row(user_row, lib=lib) if user_row is not None else None,
        (
            _serialize_project_turn_row(
                asst_row,
                lib=lib,
                suggestion_rows=suggestions_by_turn.get(str(asst_row['id'])),
            )
            if asst_row is not None
            else None
        ),
    )


def _load_project_chat_tree(
    lib: Any,
    project_id: str,
    chat_id: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, sqlite3.Row], int, dict[str, str | None]]:
    """Load chat metadata, all raw turn rows, next placeholder number, and conversation restore map."""
    project = _resolve_project(lib, project_id)
    state_dir = Path(lib.state)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        raise PrivateChatNotFoundError('That project chat was not found.')
    try:
        with conn:
            chat_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
            if 'project_id' not in chat_cols:
                raise PrivateChatNotFoundError('That project chat was not found.')
            chat_row = conn.execute(
                'SELECT id, home_kind, project_id, title, title_custom, level, created_at, updated_at '
                "FROM chats WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                (chat_id, project['id']),
            ).fetchone()
            if chat_row is None:
                raise PrivateChatNotFoundError('That project chat was not found.')
            turn_rows = _select_project_turn_rows_ro(conn, chat_id)
    except PrivateChatNotFoundError:
        raise
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Project chat history could not be read: {exc}') from None

    max_placeholder_num = 0
    conversation_restore: dict[str, str | None] = {}
    row_by_id: dict[str, sqlite3.Row] = {}
    serialized_turns: list[dict[str, Any]] = []
    for row in turn_rows:
        tid = str(row['id'])
        row_by_id[tid] = row
        serialized_turns.append(_serialize_project_turn_row(row))
        for txt_field in (row['provider_content'], row['content']):
            if isinstance(txt_field, str):
                for m in _PLACEHOLDER_NUM_RE.finditer(txt_field):
                    max_placeholder_num = max(max_placeholder_num, int(m.group(1)))
        if row['restore_map_json']:
            parsed_rm = _parse_optional_json_dict(row['restore_map_json'], 'Turn restore map')
            if isinstance(parsed_rm, Mapping):
                rm_max = _merge_placeholder_entries(conversation_restore, parsed_rm)
                max_placeholder_num = max(max_placeholder_num, rm_max)

    latest_path, all_turns, _latest_ids, branch_count, recorded_count = _annotate_project_turns(serialized_turns)
    chat_meta = _serialize_project_chat_summary(
        chat_row,
        project=project,
        turn_count=len(all_turns),
        latest_path_turn_count=len(latest_path),
        recorded_turn_count=recorded_count,
        branch_count=branch_count,
    )
    return chat_meta, all_turns, row_by_id, max_placeholder_num + 1, conversation_restore


def _ancestor_provider_history(
    row_by_id: Mapping[str, sqlite3.Row],
    tip_turn_id: str | None,
) -> list[tuple[str, ChatMessage]]:
    """Build alternating sanitized provider history strictly along the ancestor branch ending at ``tip_turn_id``."""
    if not tip_turn_id:
        return []
    chain: list[sqlite3.Row] = []
    seen: set[str] = set()
    cur: str | None = tip_turn_id
    while cur is not None and cur not in seen:
        row = row_by_id.get(cur)
        if row is None:
            break
        seen.add(cur)
        chain.append(row)
        raw_p = row['parent_turn_id']
        cur = str(raw_p) if isinstance(raw_p, str) and raw_p else None
    chain.reverse()

    pairs: list[tuple[tuple[str, ChatMessage], tuple[str, ChatMessage]]] = []
    pending_user: tuple[str, ChatMessage] | None = None
    for row in chain:
        tid = str(row['id'])
        role = str(row['role'])
        pcontent = str(row['provider_content'])
        if role == 'user':
            if pcontent.strip():
                pending_user = (tid, ChatMessage(role='user', content=pcontent))
            else:
                pending_user = None
        elif role == 'assistant':
            if pending_user is not None and pcontent.strip():
                pairs.append((pending_user, (tid, ChatMessage(role='assistant', content=pcontent))))
            pending_user = None

    max_pairs = MAX_HISTORY_TURNS_FOR_PROVIDER // 2
    history: list[tuple[str, ChatMessage]] = []
    for user_entry, asst_entry in pairs[-max_pairs:]:
        history.append(user_entry)
        history.append(asst_entry)
    return history


def _build_outgoing_events_from_applied(
    *,
    check_id: str,
    matches: list[dict[str, Any]],
    applied: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Build zero-source-text outgoing-check event dicts for work-record logging."""
    from ..outgoing_check import (
        EVENT_MATCH_FOUND,
        EVENT_TEXT_REMOVED,
        EVENT_TEXT_WITHHELD,
        build_outgoing_event,
    )

    if not matches:
        return []
    events: list[dict[str, Any]] = []
    events.append(
        build_outgoing_event(
            event_type=EVENT_MATCH_FOUND,
            check_id=check_id,
            input_kind='chat_message',
            matches=matches,
            total_match_count=len(matches),
        )
    )
    restore_entries = (
        applied.get('restore_map', {}).get('entries', [])
        if isinstance(applied.get('restore_map'), Mapping)
        else []
    )
    placeholder_by_span: dict[tuple[int, int], str] = {}
    for re_item in restore_entries:
        if isinstance(re_item, Mapping) and isinstance(re_item.get('original_span'), Mapping):
            sp = re_item['original_span']
            if isinstance(sp.get('start'), int) and isinstance(sp.get('end'), int):
                ph = re_item.get('placeholder')
                if isinstance(ph, str) and ph:
                    placeholder_by_span[(sp['start'], sp['end'])] = ph

    raw_withheld = applied.get('withheld_matches')
    raw_removed = applied.get('removed_matches')
    withheld_matches: list[dict[str, Any]] = []
    removed_matches: list[dict[str, Any]] = []
    if isinstance(raw_withheld, list) or isinstance(raw_removed, list):
        for m in (raw_withheld or []):
            if not isinstance(m, Mapping):
                continue
            cloned = dict(m)
            sp = m.get('span') if isinstance(m.get('span'), Mapping) else {}
            if isinstance(sp.get('start'), int) and isinstance(sp.get('end'), int):
                ph_override = placeholder_by_span.get((sp['start'], sp['end']))
                if ph_override:
                    cloned['placeholder'] = ph_override
            withheld_matches.append(cloned)
        for m in (raw_removed or []):
            if isinstance(m, Mapping):
                removed_matches.append(dict(m))
    else:
        decisions_map = applied.get('match_decisions') if isinstance(applied.get('match_decisions'), Mapping) else {}
        for m in matches:
            mid = str(m.get('match_id') or '')
            dec = str(decisions_map.get(mid) or applied.get('decision') or '')
            cloned = dict(m)
            if dec == 'withhold':
                sp = m.get('span') if isinstance(m.get('span'), Mapping) else {}
                if isinstance(sp.get('start'), int) and isinstance(sp.get('end'), int):
                    ph_override = placeholder_by_span.get((sp['start'], sp['end']))
                    if ph_override:
                        cloned['placeholder'] = ph_override
                withheld_matches.append(cloned)
            elif dec == 'remove':
                removed_matches.append(cloned)

    if withheld_matches:
        events.append(
            build_outgoing_event(
                event_type=EVENT_TEXT_WITHHELD,
                check_id=check_id,
                input_kind='chat_message',
                matches=withheld_matches,
                total_match_count=len(matches),
                handled_count=len(withheld_matches),
            )
        )
    if removed_matches:
        events.append(
            build_outgoing_event(
                event_type=EVENT_TEXT_REMOVED,
                check_id=check_id,
                input_kind='chat_message',
                matches=removed_matches,
                total_match_count=len(matches),
                handled_count=len(removed_matches),
            )
        )
    return events


def _record_match_found_events(
    lib: Any,
    project_id: str,
    checks: list[dict[str, Any]],
    *,
    request_id: str,
) -> list[str]:
    """Record wording-free ``outgoing_check_match_found`` events when the project's work record is enabled."""
    from ..outgoing_check import EVENT_MATCH_FOUND, record_outgoing_check_event

    recorded_ids: list[str] = []
    for idx, chk in enumerate(checks):
        matches = chk.get('matches') or []
        if not matches:
            continue
        res = record_outgoing_check_event(
            lib,
            project_id,
            event_type=EVENT_MATCH_FOUND,
            check_id=str(chk['check_id']),
            input_kind='chat_message',
            matches=matches,
            total_match_count=len(matches),
            request_id=_bounded_outgoing_request_id('og_found', request_id, idx),
            producer='reading_room_ui',
            require_enabled=False,
        )
        entry = res.get('entry')
        if isinstance(entry, Mapping) and isinstance(entry.get('entry_id'), str):
            recorded_ids.append(entry['entry_id'])
    return recorded_ids


def _append_outgoing_events_under_writer_locked(
    wr_store: Any,
    project_id: str,
    outgoing_events: list[dict[str, Any]],
    *,
    existing_entry_ids: set[str],
    timestamp: str,
) -> list[str]:
    """Append prepared outgoing-check events under ``_work_records_writer`` without duplicating match_found."""
    recorded_ids: list[str] = []
    for ev in outgoing_events:
        ev_type = str(ev['event_type'])
        details = dict(ev['details'])
        entry = wr_store.append(
            project_id,
            actor=Actor.user(),
            entry_type=ev_type,
            category='record_event',
            attestation='system_recorded',
            summary=str(ev['summary']),
            details=details,
            producer='reading_room_ui',
            timestamp=timestamp,
        )
        recorded_ids.append(entry.entry_id)
        existing_entry_ids.add(entry.entry_id)
    return recorded_ids


def _build_user_turn_work_record_details(
    *,
    chat_id: str,
    chat_title: str,
    turn_id: str,
    turn_index: int,
    provider_content: str,
    provider: str,
    requested_model: str,
    level: ChatLevel,
    parent_turn_id: str | None,
    replaces_turn_id: str | None,
    request_id: str,
    outgoing_meta: dict[str, Any] | None,
) -> dict[str, Any]:
    details: dict[str, Any] = {
        'chat_id': chat_id,
        'chat_title': chat_title,
        'turn_id': turn_id,
        'turn_index': int(turn_index),
        'role': 'user',
        'content': provider_content,
        'provider': provider,
        'model': requested_model,
        'requested_model': requested_model,
        'level': level,
        'instruction_version': PROJECT_BASE_INSTRUCTIONS_VERSION,
        'status': 'sent',
        'parent_turn_id': parent_turn_id,
        'replaces_turn_id': replaces_turn_id,
        'request_id': request_id,
    }
    if outgoing_meta is not None:
        details['outgoing_check'] = outgoing_meta
    return details


def _append_user_turn_live(
    lib: Any,
    *,
    project_id: str,
    chat_id: str,
    user_turn_id: str,
    user_content: str,
    user_provider_content: str,
    provider: str,
    requested_model: str,
    level: ChatLevel,
    parent_turn_id: str | None,
    replaces_turn_id: str | None,
    request_id: str,
    request_fingerprint: str,
    user_outgoing_meta: dict[str, Any] | None,
    outgoing_events_to_record: list[dict[str, Any]],
    user_restore_map: Mapping[str, str] | None,
    history_provider_updates: Mapping[str, str] | None,
    user_created_at: str,
) -> tuple[dict[str, Any], bool, str, int]:
    """Durably persist the author turn in the work record (when enabled) AND SQLite BEFORE calling the provider."""
    from ..work_records import (
        _preflight_project_activity_locked,
        _work_records_writer,
        project_work_record_generation_locked,
        work_record_store,
    )

    state_dir = Path(lib.state)
    wr_store = work_record_store(lib)
    wr_entry_id: str | None = None
    wr_seq: int | None = None
    wr_recorded = False
    resolved_outgoing_meta = dict(user_outgoing_meta) if user_outgoing_meta is not None else None

    with _work_records_writer(lib):
        decorated = _preflight_project_activity_locked(
            lib,
            project_id,
            wr_store,
            require_enabled=False,
            return_disabled=True,
        )
        assert decorated is not None
        should_record = bool(decorated.get('work_record_enabled'))
        pinned_generation = project_work_record_generation_locked(lib, project_id)

        # Read current chat title and next turn_index under _chat_store_lock while holding writer.lock.
        with _chat_store_lock(state_dir):
            with _open_chat_db_rw(state_dir) as conn:
                chat_row = conn.execute(
                    "SELECT id, title, title_custom FROM chats WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                    (chat_id, project_id),
                ).fetchone()
                if chat_row is None:
                    raise PrivateChatNotFoundError('That project chat was not found.')
                if should_record and (parent_turn_id is not None or replaces_turn_id is not None):
                    live_rows = conn.execute(
                        'SELECT id, parent_turn_id, work_record_recorded FROM chat_turns WHERE chat_id = ?',
                        (chat_id,),
                    ).fetchall()
                    live_row_by_id = {str(r['id']): r for r in live_rows}
                    _validate_recorded_ancestry(
                        live_row_by_id,
                        parent_turn_id=parent_turn_id,
                        replaces_turn_id=replaces_turn_id,
                    )
                max_row = conn.execute(
                    'SELECT COALESCE(MAX(turn_index), 0) AS max_idx FROM chat_turns WHERE chat_id = ?',
                    (chat_id,),
                ).fetchone()
                next_turn_index = (int(max_row['max_idx']) if max_row is not None else 0) + 1
                title_is_custom = bool(chat_row['title_custom'])
                next_title = str(chat_row['title'])
                if (
                    next_turn_index == 1
                    and not title_is_custom
                    and next_title == DEFAULT_PROJECT_CHAT_TITLE
                ):
                    next_title = _auto_title_from_text(user_provider_content)

        if should_record:
            # Record outgoing-check events first so their entry_ids can be linked on the author turn entry.
            event_entry_ids: list[str] = []
            if outgoing_events_to_record:
                event_entry_ids = _append_outgoing_events_under_writer_locked(
                    wr_store,
                    project_id,
                    outgoing_events_to_record,
                    existing_entry_ids=set(),
                    timestamp=user_created_at,
                )
            if resolved_outgoing_meta is not None and event_entry_ids:
                resolved_outgoing_meta['event_entry_ids'] = event_entry_ids

        user_og_json = json.dumps(resolved_outgoing_meta, ensure_ascii=False) if resolved_outgoing_meta is not None else None
        user_rm_json = json.dumps(dict(user_restore_map), ensure_ascii=False) if user_restore_map else None
        expected_wr_entry_id = f'wre_chat_{user_turn_id[5:]}' if should_record else None

        turn_journal_path = _journal_turn_path(state_dir, project_id, user_turn_id)
        turn_record: dict[str, Any] = {
            'version': 1,
            'kind': 'turn_write',
            'stage': 'before_work_record',
            'project_id': project_id,
            'chat_id': chat_id,
            'turn_id': user_turn_id,
            'turn_index': next_turn_index,
            'role': 'user',
            'content': user_content,
            'provider_content': user_provider_content,
            'provider': provider,
            'model': requested_model,
            'requested_model': requested_model,
            'level': level,
            'instruction_version': PROJECT_BASE_INSTRUCTIONS_VERSION,
            'status': 'completed',
            'finish_reason': None,
            'request_id': request_id,
            'request_fingerprint': request_fingerprint,
            'usage_json': None,
            'cost_usd': None,
            'cost_basis': None,
            'outgoing_check_json': user_og_json,
            'restore_map_json': user_rm_json,
            'parent_turn_id': parent_turn_id,
            'replaces_turn_id': replaces_turn_id,
            'regenerates_turn_id': None,
            'reply_received': True,
            'status_reason': None,
            'work_record_entry_id': None,
            'work_record_seq': None,
            'work_record_recorded': False,
            'should_record': should_record,
            'expected_work_record_entry_id': expected_wr_entry_id,
            'pinned_work_record_generation': pinned_generation,
            'next_title': next_title,
            'title_is_custom': title_is_custom,
            'history_provider_updates': dict(history_provider_updates) if history_provider_updates else None,
            'created_at': user_created_at,
        }
        _write_journal_atomic(state_dir, turn_journal_path, turn_record)

        if should_record:
            wr_chat_title = _recorded_work_record_title(next_title, title_is_custom)
            details = _build_user_turn_work_record_details(
                chat_id=chat_id,
                chat_title=wr_chat_title,
                turn_id=user_turn_id,
                turn_index=next_turn_index,
                provider_content=user_provider_content,
                provider=provider,
                requested_model=requested_model,
                level=level,
                parent_turn_id=parent_turn_id,
                replaces_turn_id=replaces_turn_id,
                request_id=request_id,
                outgoing_meta=resolved_outgoing_meta,
            )
            summary = _clip_entry_summary(
                f'Assistant chat “{wr_chat_title}”: author prompt edited and resent (turn {next_turn_index}).'
                if replaces_turn_id
                else f'Assistant chat “{wr_chat_title}”: author prompt sent (turn {next_turn_index}).'
            )
            wr_entry = wr_store.append(
                project_id,
                actor=Actor.user(),
                entry_type='assistant_chat_user_turn',
                category='ai_assistance',
                attestation='system_recorded',
                summary=summary,
                details=details,
                producer='reading_room_ui',
                timestamp=user_created_at,
                entry_id=expected_wr_entry_id,
            )
            wr_entry_id = wr_entry.entry_id
            wr_seq = wr_entry.seq
            wr_recorded = True
            turn_record['stage'] = 'work_record_committed'
            turn_record['work_record_entry_id'] = wr_entry_id
            turn_record['work_record_seq'] = wr_seq
            turn_record['work_record_recorded'] = True
            _write_journal_atomic(state_dir, turn_journal_path, turn_record)

        try:
            with _chat_store_lock(state_dir):
                with _open_chat_db_rw(state_dir) as conn:
                    saved_user = _upsert_chat_turn_sqlite(conn, turn_record)
        except (sqlite3.Error, PrivateChatStorageError) as exc:
            err = (
                exc
                if isinstance(exc, PrivateChatStorageError)
                else PrivateChatStorageError(f'Project chat turn could not be saved locally: {exc}')
            )
            setattr(err, 'work_record_committed', wr_recorded)
            setattr(err, 'recorded_turn_id', user_turn_id)
            raise err from None

        _delete_journal_file(turn_journal_path)

    return _serialize_project_turn_row(saved_user, lib=lib), wr_recorded, next_title, pinned_generation


def _decline_record_from_wr_entry(entry: Any) -> dict[str, Any]:
    """Reconstruct a normalized structured policy-decline dict from a committed ``agent_policy_refusal`` entry."""
    wd = entry.details if isinstance(entry.details, dict) else {}
    p_src = str(wd.get('policy_source') or 'project')
    return {
        'rule': str(wd.get('rule') or ''),
        'rule_label': str(wd.get('rule_label') or wd.get('rule') or ''),
        'policy_source': p_src,
        'policy_source_label': policy_source_display_label(p_src),
        'enforcement': str(wd.get('enforcement') or 'instruction'),
        'enforcement_label': str(wd.get('enforcement_label') or 'Instruction the assistant follows'),
        'reason': str(wd.get('reason') or ''),
        'offered_alternative': str(wd.get('offered_alternative') or ''),
        'syllabus_statement_present': bool(wd.get('syllabus_statement_present')),
        'syllabus_statement_quoted': bool(wd.get('syllabus_statement_quoted')),
        'tool_call_id': wd.get('tool_call_id'),
        'work_record_entry_id': entry.entry_id,
        'work_record_seq': entry.seq,
    }


def _committed_refusals_for_turn(
    wr_entries: list[Any],
    turn_id: str,
    *,
    entry_ids: list[str] | None = None,
) -> list[Any]:
    """Return committed ``agent_policy_refusal`` entries belonging to ``turn_id`` in ledger order."""
    id_set = {str(eid) for eid in (entry_ids or []) if isinstance(eid, str) and eid}
    id_prefix = f'wre_decline_{turn_id[5:]}_' if len(turn_id) > 5 else ''
    matched: list[Any] = []
    seen_eids: set[str] = set()
    for ent in wr_entries:
        if ent.entry_type != 'agent_policy_refusal':
            continue
        ent_id = str(ent.entry_id)
        if ent_id in seen_eids:
            continue
        wd = ent.details if isinstance(ent.details, dict) else {}
        if (
            (id_set and ent_id in id_set)
            or wd.get('turn_id') == turn_id
            or (id_prefix and ent_id.startswith(id_prefix))
        ):
            seen_eids.add(ent_id)
            matched.append(ent)
    return matched


def _append_assistant_turn_under_writer_locked(
    lib: Any,
    *,
    project_id: str,
    chat_id: str,
    chat_title: str,
    parent_user_turn_id: str,
    regenerates_turn_id: str | None,
    assistant_content: str,
    assistant_provider_content: str,
    provider: str,
    requested_model: str,
    reported_model: str,
    level: ChatLevel,
    assistant_status: ChatTurnStatus,
    reply_received: bool,
    status_reason: str | None,
    finish_reason: str | None,
    request_id: str,
    request_fingerprint: str,
    usage: dict[str, Any] | None,
    settlement: AssistantBudgetSettlement | None,
    assistant_outgoing_meta: dict[str, Any] | None,
    history_provider_updates: Mapping[str, str] | None,
    new_restore_map: Mapping[str, str] | None,
    assistant_created_at: str,
    policy_declines: list[dict[str, Any]] | None = None,
    pinned_record_in_work_record: bool | None = None,
    pinned_work_record_generation: int | None = None,
    assistant_turn_id: str | None = None,
    attempt_journal_path: Path | None = None,
    fallback_turn_index: int | None = None,
    fallback_wr_chat_title: str | None = None,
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
) -> sqlite3.Row:
    """Append an assistant turn to work record AND SQLite while caller already holds ``_work_records_writer(lib)``."""
    from ..work_records import (
        _preflight_project_activity_locked,
        project_work_record_generation_locked,
        work_record_store,
    )

    state_dir = Path(lib.state)
    wr_store = work_record_store(lib)
    asst_turn_id = validate_turn_id(assistant_turn_id, 'assistant turn') if assistant_turn_id else uid('turn')
    provider_display = get_provider_info(provider).display_name if provider in ('openai', 'claude', 'gemini') else provider
    level_lbl = _level_label(level)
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
    cleaned_reason = _clip_status_reason(status_reason) if status_reason is not None else (
        _clip_status_reason('Request did not complete.') if assistant_status != 'completed' else None
    )
    if not reply_received:
        assistant_content = ''
        assistant_provider_content = ''

    declines_to_save: list[dict[str, Any]] = [dict(d) for d in (policy_declines or [])]
    wr_entry_id: str | None = None
    wr_seq: int | None = None
    wr_recorded = False

    should_record = False
    current_gen = project_work_record_generation_locked(lib, project_id)
    if pinned_record_in_work_record is False:
        should_record = False
    else:
        try:
            decorated = _preflight_project_activity_locked(
                lib,
                project_id,
                wr_store,
                require_enabled=False,
                return_disabled=True,
            )
            same_generation = (
                pinned_work_record_generation is None
                or current_gen == pinned_work_record_generation
            )
            if pinned_record_in_work_record is True:
                # Pair reply with its already-recorded prompt even if recording/archive state changed mid-flight.
                should_record = bool(decorated is not None and same_generation)
            else:
                should_record = bool(
                    decorated is not None
                    and decorated.get('work_record_enabled')
                    and same_generation
                )
        except WorkRecordIntegrityError:
            if assistant_status == 'completed':
                raise
            should_record = False
        except (ValueError, KeyError):
            should_record = False

    try:
        with _chat_store_lock(state_dir):
            with _open_chat_db_rw(state_dir) as conn:
                chat_row = conn.execute(
                    "SELECT id, title, title_custom FROM chats WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                    (chat_id, project_id),
                ).fetchone()
                if chat_row is None:
                    raise PrivateChatNotFoundError('That project chat was removed before the reply finished.')
                live_title = str(chat_row['title'] or chat_title or DEFAULT_PROJECT_CHAT_TITLE)
                wr_chat_title = _recorded_work_record_title(live_title, bool(chat_row['title_custom']))
                max_row = conn.execute(
                    'SELECT COALESCE(MAX(turn_index), 0) AS max_idx FROM chat_turns WHERE chat_id = ?',
                    (chat_id,),
                ).fetchone()
                next_turn_index = (int(max_row['max_idx']) if max_row is not None else 0) + 1
    except (sqlite3.Error, PrivateChatStorageError):
        if fallback_turn_index is None or not should_record:
            raise
        wr_chat_title = fallback_wr_chat_title or _recorded_work_record_title(chat_title, False)
        next_turn_index = fallback_turn_index

    usage_json = json.dumps(usage, ensure_ascii=False) if usage is not None else None
    asst_og_json = json.dumps(assistant_outgoing_meta, ensure_ascii=False) if assistant_outgoing_meta is not None else None
    asst_rm_json = json.dumps(dict(new_restore_map), ensure_ascii=False) if new_restore_map else None
    policy_declines_json = json.dumps(declines_to_save, ensure_ascii=False) if declines_to_save else None
    tool_calls_json = json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None
    passage_pointers_json = json.dumps(passage_pointers, ensure_ascii=False) if passage_pointers else None
    citation_drafts_json = json.dumps(citation_drafts, ensure_ascii=False) if citation_drafts else None
    expected_wr_entry_id = f'wre_chat_{asst_turn_id[5:]}' if should_record else None

    turn_journal_path = _journal_turn_path(state_dir, project_id, asst_turn_id)
    turn_record: dict[str, Any] = {
        'version': 1,
        'kind': 'turn_write',
        'stage': 'before_work_record',
        'project_id': project_id,
        'chat_id': chat_id,
        'turn_id': asst_turn_id,
        'turn_index': next_turn_index,
        'role': 'assistant',
        'content': assistant_content,
        'provider_content': assistant_provider_content,
        'provider': provider,
        'model': reported_model,
        'requested_model': requested_model,
        'level': level,
        'instruction_version': PROJECT_BASE_INSTRUCTIONS_VERSION,
        'status': assistant_status,
        'finish_reason': finish_reason,
        'request_id': request_id,
        'request_fingerprint': request_fingerprint,
        'usage_json': usage_json,
        'cost_usd': cost_usd,
        'cost_basis': cost_basis,
        'outgoing_check_json': asst_og_json,
        'restore_map_json': asst_rm_json,
        'parent_turn_id': parent_user_turn_id,
        'replaces_turn_id': None,
        'regenerates_turn_id': regenerates_turn_id,
        'reply_received': bool(reply_received),
        'status_reason': cleaned_reason,
        'work_record_entry_id': None,
        'work_record_seq': None,
        'work_record_recorded': False,
        'policy_declines_json': policy_declines_json,
        'should_record': should_record,
        'expected_work_record_entry_id': expected_wr_entry_id,
        'pinned_work_record_generation': (
            pinned_work_record_generation if pinned_work_record_generation is not None else current_gen
        ),
        'history_provider_updates': dict(history_provider_updates) if history_provider_updates else None,
        'tool_calls_json': tool_calls_json,
        'passage_pointers_json': passage_pointers_json,
        'citation_drafts_json': citation_drafts_json,
        'suggested_selections': list(suggested_selections) if suggested_selections else None,
        'clear_continuation_id': clear_continuation_id,
        'continue_request_id': continue_request_id,
        'continue_action': continue_action,
        'continue_outcome_type': continue_outcome_type,
        'continue_error_message': continue_error_message,
        'created_at': assistant_created_at,
    }
    _write_journal_atomic(state_dir, turn_journal_path, turn_record)

    if should_record:
        assistant_actor = Actor.agent(
            f'Reading Room Assistant ({provider_display})',
            actor_id=f'assistant_{provider}',
        )
        existing_entries_now = list(wr_store.entries(project_id))
        prior_refusals = _committed_refusals_for_turn(existing_entries_now, asst_turn_id)
        prior_by_eid = {str(ent.entry_id): ent for ent in prior_refusals}
        prior_by_rule: dict[str, Any] = {}
        for ent in prior_refusals:
            r_key = str((ent.details or {}).get('rule') or '')
            if r_key and r_key not in prior_by_rule:
                prior_by_rule[r_key] = ent

        recorded_decline_entry_ids: list[str] = []
        adopted_eids: set[str] = set()
        for d_idx, dec in enumerate(declines_to_save):
            dec_rule = str(dec['rule'])
            dec_label = str(dec['rule_label'])
            dec_reason = str(dec['reason'])
            dec_source = str(dec['policy_source'])
            expected_dec_id = f'wre_decline_{asst_turn_id[5:]}_{d_idx}'
            existing_ref = prior_by_eid.get(expected_dec_id) or prior_by_rule.get(dec_rule)
            if existing_ref is not None:
                ref_entry = existing_ref
            else:
                refusal_details: dict[str, Any] = {
                    'surface': 'project_assistant_chat',
                    'refusal_kind': 'activity_rule_decline',
                    'enforcement': 'instruction',
                    'enforcement_label': str(dec['enforcement_label']),
                    'tool_name': DECLINE_ACTIVITY_TOOL_NAME,
                    'tool_call_id': dec.get('tool_call_id'),
                    'rule': dec_rule,
                    'rule_label': dec_label,
                    'scope': 'project_policy',
                    'policy_source': dec_source,
                    'override_allowed': True,
                    'reason': dec_reason,
                    'offered_alternative': str(dec.get('offered_alternative') or ''),
                    'syllabus_statement_present': bool(dec.get('syllabus_statement_present')),
                    'syllabus_statement_quoted': bool(dec.get('syllabus_statement_quoted')),
                    'chat_id': chat_id,
                    'chat_title': wr_chat_title,
                    'turn_id': asst_turn_id,
                    'parent_user_turn_id': parent_user_turn_id,
                    'request_id': request_id,
                    'provider': provider,
                    'model': reported_model,
                    'level': level,
                    'instruction_version': PROJECT_BASE_INSTRUCTIONS_VERSION,
                }
                refusal_summary = _clip_entry_summary(
                    f'Assistant chat “{wr_chat_title}”: declined request under {dec_label} ({dec_rule}) — {dec_reason}'
                )
                ref_entry = wr_store.append(
                    project_id,
                    actor=assistant_actor,
                    entry_type='agent_policy_refusal',
                    category='ai_assistance',
                    attestation='system_recorded',
                    summary=refusal_summary,
                    details=refusal_details,
                    producer='reading_room_ui',
                    timestamp=assistant_created_at,
                    entry_id=expected_dec_id,
                )
            dec['work_record_entry_id'] = ref_entry.entry_id
            dec['work_record_seq'] = ref_entry.seq
            if ref_entry.entry_id not in adopted_eids:
                adopted_eids.add(ref_entry.entry_id)
                recorded_decline_entry_ids.append(ref_entry.entry_id)

        # Adopt any already-committed refusal entries for this turn (e.g. crash recovery after refusal commit).
        for ent in prior_refusals:
            if ent.entry_id not in adopted_eids:
                adopted_eids.add(ent.entry_id)
                recorded_decline_entry_ids.append(ent.entry_id)
                declines_to_save.append(_decline_record_from_wr_entry(ent))

        existing_turn_entry = next(
            (
                ent
                for ent in existing_entries_now
                if ent.entry_type == 'assistant_chat_assistant_turn'
                and (
                    ent.details.get('turn_id') == asst_turn_id
                    or (expected_wr_entry_id and ent.entry_id == expected_wr_entry_id)
                )
            ),
            None,
        )
        if existing_turn_entry is not None:
            wr_entry = existing_turn_entry
        else:
            details: dict[str, Any] = {
                'chat_id': chat_id,
                'chat_title': wr_chat_title,
                'turn_id': asst_turn_id,
                'turn_index': next_turn_index,
                'role': 'assistant',
                'content': assistant_provider_content,
                'provider': provider,
                'model': reported_model,
                'requested_model': requested_model,
                'level': level,
                'instruction_version': PROJECT_BASE_INSTRUCTIONS_VERSION,
                'status': assistant_status,
                'reply_received': bool(reply_received),
                'status_reason': cleaned_reason,
                'finish_reason': finish_reason,
                'parent_turn_id': parent_user_turn_id,
                'regenerates_turn_id': regenerates_turn_id,
                'request_id': request_id,
                'cost_usd': cost_usd,
                'cost_basis': cost_basis,
            }
            if usage is not None:
                details['usage'] = usage
            if assistant_outgoing_meta is not None:
                details['outgoing_check'] = assistant_outgoing_meta
            if recorded_decline_entry_ids:
                details['policy_decline_entry_ids'] = recorded_decline_entry_ids
            if tool_calls or passage_pointers:
                fit_assistant_turn_research_details(
                    details,
                    tool_calls,
                    passage_pointers,
                    max_bytes=MAX_ASSISTANT_CHAT_DETAILS_BYTES,
                )

            if assistant_status == 'completed':
                action_phrase = 'regenerated reply' if regenerates_turn_id else 'assistant reply'
                summary = _clip_entry_summary(
                    f'Assistant chat “{wr_chat_title}”: {action_phrase} ({level_lbl}, {reported_model}, turn {next_turn_index}).'
                )
            elif assistant_status == 'stopped':
                outcome_phrase = 'stopped early with partial reply' if reply_received else 'stopped before a reply arrived'
                summary = _clip_entry_summary(
                    f'Assistant chat “{wr_chat_title}”: {outcome_phrase} ({level_lbl}, {reported_model}, turn {next_turn_index}).'
                )
            elif assistant_status == 'failed':
                outcome_phrase = 'request failed with partial reply' if reply_received else 'request failed, no reply'
                summary = _clip_entry_summary(
                    f'Assistant chat “{wr_chat_title}”: {outcome_phrase} ({level_lbl}, {reported_model}, turn {next_turn_index}).'
                )
            else:
                outcome_phrase = 'request interrupted with partial reply' if reply_received else 'request interrupted before reply'
                summary = _clip_entry_summary(
                    f'Assistant chat “{wr_chat_title}”: {outcome_phrase} ({level_lbl}, {reported_model}, turn {next_turn_index}).'
                )

            wr_entry = wr_store.append(
                project_id,
                actor=assistant_actor,
                entry_type='assistant_chat_assistant_turn',
                category='ai_assistance',
                attestation='system_recorded',
                summary=summary,
                details=details,
                producer='reading_room_ui',
                timestamp=assistant_created_at,
                entry_id=expected_wr_entry_id,
            )
        wr_entry_id = wr_entry.entry_id
        wr_seq = wr_entry.seq
        wr_recorded = True
        turn_record['stage'] = 'work_record_committed'
        turn_record['work_record_entry_id'] = wr_entry_id
        turn_record['work_record_seq'] = wr_seq
        turn_record['work_record_recorded'] = True
        turn_record['policy_declines_json'] = json.dumps(declines_to_save, ensure_ascii=False) if declines_to_save else None
        _write_journal_atomic(state_dir, turn_journal_path, turn_record)
        # Once the terminal assistant turn is durably committed to the work record and turn journal,
        # remove any pending-attempt file so recovery replays the exact committed turn rather than an interruption.
        if attempt_journal_path is not None:
            _delete_journal_file(attempt_journal_path)

    try:
        with _chat_store_lock(state_dir):
            with _open_chat_db_rw(state_dir) as conn:
                saved_asst = _upsert_chat_turn_sqlite(conn, turn_record)
    except (sqlite3.Error, PrivateChatStorageError) as exc:
        err = (
            exc
            if isinstance(exc, PrivateChatStorageError)
            else PrivateChatStorageError(f'Project chat reply could not be saved locally: {exc}')
        )
        setattr(err, 'work_record_committed', wr_recorded)
        setattr(err, 'recorded_turn_id', asst_turn_id)
        raise err from None

    _delete_journal_file(turn_journal_path)
    if attempt_journal_path is not None:
        _delete_journal_file(attempt_journal_path)
    return saved_asst


def _append_assistant_turn_live(
    lib: Any,
    *,
    project_id: str,
    chat_id: str,
    chat_title: str,
    parent_user_turn_id: str,
    regenerates_turn_id: str | None,
    assistant_content: str,
    assistant_provider_content: str,
    provider: str,
    requested_model: str,
    reported_model: str,
    level: ChatLevel,
    assistant_status: ChatTurnStatus,
    reply_received: bool,
    status_reason: str | None,
    finish_reason: str | None,
    request_id: str,
    request_fingerprint: str,
    usage: dict[str, Any] | None,
    settlement: AssistantBudgetSettlement | None,
    assistant_outgoing_meta: dict[str, Any] | None,
    history_provider_updates: Mapping[str, str] | None,
    new_restore_map: Mapping[str, str] | None,
    assistant_created_at: str,
    policy_declines: list[dict[str, Any]] | None = None,
    pinned_record_in_work_record: bool | None = None,
    pinned_work_record_generation: int | None = None,
    assistant_turn_id: str | None = None,
    attempt_journal_path: Path | None = None,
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
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Durably append the assistant turn (completed, stopped, failed, or interrupted) to work record AND SQLite."""
    from ..work_records import _work_records_writer

    with _work_records_writer(lib):
        saved_asst = _append_assistant_turn_under_writer_locked(
            lib,
            project_id=project_id,
            chat_id=chat_id,
            chat_title=chat_title,
            parent_user_turn_id=parent_user_turn_id,
            regenerates_turn_id=regenerates_turn_id,
            assistant_content=assistant_content,
            assistant_provider_content=assistant_provider_content,
            provider=provider,
            requested_model=requested_model,
            reported_model=reported_model,
            level=level,
            assistant_status=assistant_status,
            reply_received=reply_received,
            status_reason=status_reason,
            finish_reason=finish_reason,
            request_id=request_id,
            request_fingerprint=request_fingerprint,
            usage=usage,
            settlement=settlement,
            assistant_outgoing_meta=assistant_outgoing_meta,
            history_provider_updates=history_provider_updates,
            new_restore_map=new_restore_map,
            assistant_created_at=assistant_created_at,
            policy_declines=policy_declines,
            pinned_record_in_work_record=pinned_record_in_work_record,
            pinned_work_record_generation=pinned_work_record_generation,
            assistant_turn_id=assistant_turn_id,
            attempt_journal_path=attempt_journal_path,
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

    chat_full = get_project_chat(lib, project_id, chat_id)
    turns_by_id = {str(t['id']): t for t in chat_full.get('all_turns') or [] if isinstance(t, Mapping)}
    out_asst = turns_by_id.get(str(saved_asst['id'])) or _serialize_project_turn_row(saved_asst, lib=lib)
    return chat_full, out_asst


def _reconcile_project_chat_journal_locked(
    lib: Any,
    *,
    project_id: str | None = None,
    tolerate_sqlite_error: bool = False,
) -> int:
    """Reconcile uncommitted link, turn-write, and crashed pending-attempt journals while holding ``_work_records_writer``."""
    from ..work_records import project_work_record_generation_locked, work_record_store
    from .course_chat import _reconcile_chat_link_journals_locked

    recovered = _reconcile_chat_link_journals_locked(
        lib,
        project_id=project_id,
        tolerate_sqlite_error=tolerate_sqlite_error,
    )
    state_dir = Path(lib.state)
    if not _has_any_journal_files(state_dir):
        return recovered
    jdir = _journal_dir(state_dir)
    _reject_if_symlink(jdir, 'Project chat journal directory')
    wr_store = work_record_store(lib)

    turn_items: list[tuple[Path, dict[str, Any]]] = []
    attempt_items: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(jdir.glob('*.json')):
        if path.name.startswith('.'):
            continue
        rec = _read_journal_file(path)
        if rec is None:
            continue
        rec_pid = str(rec.get('project_id') or '')
        if project_id is not None and rec_pid != project_id:
            continue
        kind = rec.get('kind')
        if kind == 'turn_write':
            turn_items.append((path, rec))
        elif kind == 'pending_attempt':
            attempt_items.append((path, rec))

    if not turn_items and not attempt_items:
        return recovered

    wr_entries_cache: dict[str, list[Any] | None] = {}

    def _entries_for(pid: str) -> list[Any] | None:
        if pid not in wr_entries_cache:
            try:
                wr_entries_cache[pid] = list(wr_store.entries(pid))
            except (OSError, ValueError, KeyError, WorkRecordIntegrityError):
                # Never treat an unreadable or failed work record as empty; preserve journals intact.
                wr_entries_cache[pid] = None
        return wr_entries_cache[pid]

    # Phase 1: Reconcile dual-store turn writes (work record committed, SQLite write failed or crashed).
    turn_items.sort(
        key=lambda item: (
            str(item[1].get('created_at') or ''),
            int(item[1].get('turn_index') or 0),
            0 if item[1].get('role') == 'user' else 1,
        )
    )
    for path, rec in turn_items:
        pid = str(rec.get('project_id') or '')
        cid = str(rec.get('chat_id') or '')
        tid = str(rec.get('turn_id') or '')
        if not pid or not cid or not tid:
            _delete_journal_file(path)
            continue

        should_record = bool(rec.get('should_record'))
        expected_eid = rec.get('expected_work_record_entry_id')
        matched_entry = None
        wr_entries_phase1: list[Any] | None = None
        committed_turn_refusals: list[Any] = []
        if should_record:
            wr_entries_phase1 = _entries_for(pid)
            if wr_entries_phase1 is None:
                # Work record could not be read/verified: keep recovery journal intact on disk.
                continue
            for entry in wr_entries_phase1:
                if entry.entry_type not in ('assistant_chat_user_turn', 'assistant_chat_assistant_turn'):
                    continue
                if entry.details.get('turn_id') == tid or (expected_eid and entry.entry_id == expected_eid):
                    matched_entry = entry
                    break
            if rec.get('role') == 'assistant':
                raw_dec_ids_m = (
                    matched_entry.details.get('policy_decline_entry_ids')
                    if matched_entry is not None and isinstance(matched_entry.details, dict)
                    else None
                )
                committed_turn_refusals = _committed_refusals_for_turn(
                    wr_entries_phase1,
                    tid,
                    entry_ids=raw_dec_ids_m if isinstance(raw_dec_ids_m, list) else None,
                )

        if matched_entry is not None:
            rec_copy = dict(rec)
            rec_copy['work_record_entry_id'] = matched_entry.entry_id
            rec_copy['work_record_seq'] = matched_entry.seq
            rec_copy['work_record_recorded'] = True
            if isinstance(matched_entry.details.get('turn_index'), int):
                rec_copy['turn_index'] = int(matched_entry.details['turn_index'])
            if committed_turn_refusals:
                hydrated_declines = [_decline_record_from_wr_entry(ent) for ent in committed_turn_refusals]
                rec_copy['policy_declines_json'] = json.dumps(hydrated_declines, ensure_ascii=False)
            try:
                with _chat_store_lock(state_dir):
                    with _open_chat_db_rw(state_dir) as conn:
                        chat_row = conn.execute(
                            "SELECT id FROM chats WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                            (cid, pid),
                        ).fetchone()
                        if chat_row is None:
                            current_gen = project_work_record_generation_locked(lib, pid)
                            if rec.get('pinned_work_record_generation') is not None and current_gen != rec.get('pinned_work_record_generation'):
                                _delete_journal_file(path)
                                continue
                            # Re-create minimal chat shell so SQLite and the committed work record stay aligned.
                            ts = str(rec_copy.get('created_at') or now())
                            conn.execute(
                                'INSERT OR IGNORE INTO chats('
                                'id, home_kind, project_id, course_id, created_with_work_record, '
                                'title, title_custom, level, created_at, updated_at'
                                ") VALUES(?, 'project', ?, NULL, 1, ?, ?, ?, ?, ?)",
                                (
                                    cid,
                                    pid,
                                    str(rec_copy.get('next_title') or DEFAULT_PROJECT_CHAT_TITLE),
                                    1 if rec_copy.get('title_is_custom') else 0,
                                    str(rec_copy.get('level') or 'everyday'),
                                    ts,
                                    ts,
                                ),
                            )
                        _upsert_chat_turn_sqlite(conn, rec_copy)
            except (sqlite3.Error, PrivateChatStorageError) as exc:
                # Keep the journal file intact until SQLite is healthy again.
                if tolerate_sqlite_error:
                    continue
                if isinstance(exc, PrivateChatStorageError):
                    raise
                raise PrivateChatStorageError(f'Project chat journal recovery failed: {exc}') from None
            _delete_journal_file(path)
            recovered += 1
        elif should_record and rec.get('role') == 'assistant' and committed_turn_refusals:
            # Crash happened AFTER one or more agent_policy_refusal entries committed but BEFORE
            # assistant_chat_assistant_turn committed. Complete the assistant turn idempotently so
            # committed declines and policy_decline_entry_ids are never lost or duplicated.
            pinned_gen_p1 = rec.get('pinned_work_record_generation')
            if isinstance(pinned_gen_p1, int):
                if project_work_record_generation_locked(lib, pid) != pinned_gen_p1:
                    _delete_journal_file(path)
                    continue
            parsed_declines = _parse_policy_declines_json(rec.get('policy_declines_json'))
            if not parsed_declines:
                parsed_declines = [_decline_record_from_wr_entry(ent) for ent in committed_turn_refusals]
            raw_lvl_p1 = str(rec.get('level') or 'everyday')
            lvl_p1: ChatLevel = raw_lvl_p1 if raw_lvl_p1 in ('everyday', 'careful', 'custom') else 'everyday'
            raw_st_p1 = str(rec.get('status') or 'completed')
            st_p1: ChatTurnStatus = (
                raw_st_p1 if raw_st_p1 in ('completed', 'stopped', 'failed', 'interrupted') else 'interrupted'
            )
            matching_attempt_path = next(
                (
                    ap
                    for ap, arec in attempt_items
                    if str(arec.get('project_id') or '') == pid
                    and str(arec.get('chat_id') or '') == cid
                    and (
                        str(arec.get('assistant_turn_id') or '') == tid
                        or (rec.get('request_id') and str(arec.get('request_id') or '') == str(rec.get('request_id')))
                    )
                ),
                None,
            )
            fb_idx_p1: int | None = None
            fb_title_p1: str | None = None
            if wr_entries_phase1 is not None:
                wr_chat_turns_p1 = [
                    e
                    for e in wr_entries_phase1
                    if e.entry_type in ('assistant_chat_user_turn', 'assistant_chat_assistant_turn')
                    and e.details.get('chat_id') == cid
                ]
                raw_ti = rec.get('turn_index')
                fb_idx_p1 = (
                    int(raw_ti)
                    if isinstance(raw_ti, int) and raw_ti > 0
                    else (max((int(e.details.get('turn_index') or 0) for e in wr_chat_turns_p1), default=0) + 1)
                )
                ref_title = str((committed_turn_refusals[0].details or {}).get('chat_title') or '')
                fb_title_p1 = (
                    ref_title
                    or (str(wr_chat_turns_p1[-1].details.get('chat_title') or '') if wr_chat_turns_p1 else '')
                    or DEFAULT_PROJECT_CHAT_TITLE
                )
            try:
                p1_tools = _parse_optional_json_list(rec.get('tool_calls_json'), 'turn tool calls') or None
                p1_ptrs = _parse_optional_json_list(rec.get('passage_pointers_json'), 'turn passage pointers') or None
                p1_clear_cont = (
                    str(rec['clear_continuation_id'])
                    if isinstance(rec.get('clear_continuation_id'), str) and rec['clear_continuation_id']
                    else None
                )
                p1_cont_req = (
                    str(rec['continue_request_id'])
                    if isinstance(rec.get('continue_request_id'), str) and rec['continue_request_id']
                    else None
                )
                p1_cont_action = (
                    str(rec['continue_action'])
                    if isinstance(rec.get('continue_action'), str) and rec['continue_action']
                    else None
                )
                p1_cont_outcome = (
                    str(rec['continue_outcome_type'])
                    if isinstance(rec.get('continue_outcome_type'), str) and rec['continue_outcome_type']
                    else None
                )
                p1_cont_err = (
                    str(rec['continue_error_message'])
                    if isinstance(rec.get('continue_error_message'), str) and rec['continue_error_message']
                    else None
                )
                _append_assistant_turn_under_writer_locked(
                    lib,
                    project_id=pid,
                    chat_id=cid,
                    chat_title=fb_title_p1 or DEFAULT_PROJECT_CHAT_TITLE,
                    parent_user_turn_id=str(rec.get('parent_turn_id') or ''),
                    regenerates_turn_id=rec.get('regenerates_turn_id'),
                    assistant_content=str(rec.get('content') or ''),
                    assistant_provider_content=str(rec.get('provider_content') or ''),
                    provider=str(rec.get('provider') or 'openai'),
                    requested_model=str(rec.get('requested_model') or ''),
                    reported_model=str(rec.get('model') or rec.get('requested_model') or ''),
                    level=lvl_p1,
                    assistant_status=st_p1,
                    reply_received=bool(rec.get('reply_received')),
                    status_reason=rec.get('status_reason'),
                    finish_reason=rec.get('finish_reason'),
                    request_id=str(rec.get('request_id') or ''),
                    request_fingerprint=str(rec.get('request_fingerprint') or ''),
                    usage=_parse_optional_json_dict(rec.get('usage_json'), 'usage'),
                    settlement=None,
                    assistant_outgoing_meta=_parse_optional_json_dict(rec.get('outgoing_check_json'), 'outgoing_check'),
                    history_provider_updates=(
                        rec.get('history_provider_updates')
                        if isinstance(rec.get('history_provider_updates'), dict)
                        else None
                    ),
                    new_restore_map=_parse_optional_json_dict(rec.get('restore_map_json'), 'restore_map'),
                    assistant_created_at=str(rec.get('created_at') or now()),
                    policy_declines=parsed_declines,
                    pinned_record_in_work_record=True,
                    pinned_work_record_generation=pinned_gen_p1 if isinstance(pinned_gen_p1, int) else None,
                    assistant_turn_id=tid,
                    attempt_journal_path=matching_attempt_path,
                    fallback_turn_index=fb_idx_p1,
                    fallback_wr_chat_title=fb_title_p1,
                    tool_calls=p1_tools,
                    passage_pointers=p1_ptrs,
                    cost_usd_override=rec.get('cost_usd'),
                    cost_basis_override=rec.get('cost_basis'),
                    clear_continuation_id=p1_clear_cont,
                    continue_request_id=p1_cont_req,
                    continue_action=p1_cont_action,
                    continue_outcome_type=p1_cont_outcome,
                    continue_error_message=p1_cont_err,
                )
            except (sqlite3.Error, PrivateChatStorageError) as exc:
                if not tolerate_sqlite_error:
                    raise
                wr_entries_cache.pop(pid, None)
                if getattr(exc, 'work_record_committed', False):
                    recovered += 1
                continue
            wr_entries_cache.pop(pid, None)
            recovered += 1
        elif should_record:
            # Crash happened before work-record append committed; neither store has a committed recorded turn.
            _delete_journal_file(path)
        else:
            # Unrecorded turn: either already in SQLite or aborted before commit.
            _delete_journal_file(path)

    # Phase 2: Reconcile crashed mid-flight attempts (send, regenerate, or continue where process died before terminal turn).
    attempt_items.sort(key=lambda item: str(item[1].get('created_at') or ''))
    for path, rec in attempt_items:
        if not path.exists():
            continue
        pid = str(rec.get('project_id') or '')
        cid = str(rec.get('chat_id') or '')
        req_id = str(rec.get('request_id') or '')
        asst_tid = str(rec.get('assistant_turn_id') or '')
        parent_user_tid = str(rec.get('parent_user_turn_id') or '')
        attempt_kind = str(rec.get('attempt_kind') or 'send')
        cont_id = str(rec.get('continuation_id') or '').strip()
        if (
            not pid
            or not cid
            or not req_id
            or not asst_tid
            or not parent_user_tid
            or (attempt_kind == 'continue' and not cont_id)
        ):
            _delete_journal_file(path)
            continue
        if has_active_chat_request(cid, state_dir=state_dir):
            continue

        sqlite_available = True
        already_in_sqlite = False
        chat_exists = False
        parent_exists = False
        active_now = False
        try:
            with _chat_store_lock(state_dir):
                if has_active_chat_request(cid, state_dir=state_dir):
                    active_now = True
                elif _db_exists_for_update(state_dir):
                    with _open_chat_db_rw(state_dir) as conn:
                        chat_row = conn.execute(
                            "SELECT id FROM chats WHERE id = ? AND home_kind = 'project' AND project_id = ?",
                            (cid, pid),
                        ).fetchone()
                        chat_exists = chat_row is not None
                        if chat_exists:
                            parent_row = conn.execute(
                                'SELECT id FROM chat_turns WHERE id = ? AND chat_id = ?',
                                (parent_user_tid, cid),
                            ).fetchone()
                            parent_exists = parent_row is not None
                            asst_row = conn.execute(
                                "SELECT id FROM chat_turns WHERE chat_id = ? AND role = 'assistant' "
                                'AND (id = ? OR request_id = ?)',
                                (cid, asst_tid, req_id),
                            ).fetchone()
                            cont_row = conn.execute(
                                'SELECT id FROM chat_continuations WHERE chat_id = ? AND request_id = ?',
                                (cid, req_id),
                            ).fetchone()
                            if attempt_kind == 'continue':
                                # A crashed continue leaves the exact paused continuation row stranded in SQLite.
                                # Treat it as already handled only if the assistant turn committed, the continuation
                                # was cleared, or a newer pause replaced it with a different continuation_id.
                                already_in_sqlite = (
                                    asst_row is not None
                                    or cont_row is None
                                    or str(cont_row['id']) != cont_id
                                )
                            else:
                                already_in_sqlite = asst_row is not None or cont_row is not None
        except (sqlite3.Error, PrivateChatStorageError) as exc:
            if not tolerate_sqlite_error:
                if isinstance(exc, PrivateChatStorageError):
                    raise
                raise PrivateChatStorageError(f'Project chat journal recovery failed: {exc}') from None
            sqlite_available = False

        if active_now:
            continue
        if sqlite_available and (already_in_sqlite or not chat_exists or not parent_exists):
            _delete_journal_file(path)
            continue

        pinned_record = rec.get('pinned_record_in_work_record')
        pinned_gen = rec.get('pinned_work_record_generation')
        if pinned_record is True and pinned_gen is not None:
            current_gen = project_work_record_generation_locked(lib, pid)
            if current_gen != pinned_gen:
                _delete_journal_file(path)
                continue

        # Check if work record already committed an assistant turn for this attempt (without a turn journal).
        wr_entries: list[Any] | None = None
        existing_wr_asst = None
        if pinned_record is not False:
            wr_entries = _entries_for(pid)
            if wr_entries is None:
                # Work record unreadable/unverified: preserve attempt journal intact on disk.
                continue
            for entry in wr_entries:
                if entry.entry_type != 'assistant_chat_assistant_turn':
                    continue
                if entry.details.get('turn_id') == asst_tid or (
                    entry.details.get('chat_id') == cid and entry.details.get('request_id') == req_id
                ):
                    existing_wr_asst = entry
                    break
        if existing_wr_asst is not None:
            if not sqlite_available:
                # Keep journal intact on disk until SQLite is healthy and can be reconciled.
                continue
            d = existing_wr_asst.details
            rec_declines: list[dict[str, Any]] = []
            raw_dec_ids = d.get('policy_decline_entry_ids')
            if wr_entries is not None:
                matched_refusals = _committed_refusals_for_turn(
                    wr_entries,
                    str(d.get('turn_id') or asst_tid),
                    entry_ids=raw_dec_ids if isinstance(raw_dec_ids, list) else None,
                )
                rec_declines = [_decline_record_from_wr_entry(w_ent) for w_ent in matched_refusals]
            recovered_tool_calls: list[dict[str, Any]] | None = None
            if isinstance(d.get('tool_calls'), list) and d['tool_calls']:
                wr_by_id = {e.entry_id: e for e in (wr_entries or ())}
                recovered_tool_calls = []
                for raw_tc in d['tool_calls']:
                    if not isinstance(raw_tc, dict):
                        continue
                    tc_item = dict(raw_tc)
                    tc_eid = str(tc_item.get('work_record_entry_id') or '').strip()
                    linked = wr_by_id.get(tc_eid) if tc_eid else None
                    if linked is not None and linked.summary:
                        tc_item.setdefault('summary', linked.summary)
                        tc_item.setdefault('status_line', linked.summary)
                    recovered_tool_calls.append(tc_item)
            reconstructed: dict[str, Any] = {
                'turn_id': str(d.get('turn_id') or asst_tid),
                'chat_id': cid,
                'turn_index': int(d.get('turn_index') or 1),
                'role': 'assistant',
                'content': str(d.get('content') or ''),
                'provider_content': str(d.get('content') or ''),
                'provider': str(d.get('provider') or rec.get('provider') or 'openai'),
                'model': str(d.get('model') or rec.get('requested_model') or ''),
                'requested_model': str(d.get('requested_model') or rec.get('requested_model') or ''),
                'level': str(d.get('level') or rec.get('level') or 'everyday'),
                'instruction_version': str(d.get('instruction_version') or PROJECT_BASE_INSTRUCTIONS_VERSION),
                'status': str(d.get('status') or 'interrupted'),
                'finish_reason': d.get('finish_reason'),
                'request_id': req_id,
                'request_fingerprint': str(rec.get('request_fingerprint') or ''),
                'usage_json': json.dumps(d['usage'], ensure_ascii=False) if isinstance(d.get('usage'), dict) else None,
                'cost_usd': d.get('cost_usd'),
                'cost_basis': d.get('cost_basis'),
                'outgoing_check_json': (
                    json.dumps(d['outgoing_check'], ensure_ascii=False)
                    if isinstance(d.get('outgoing_check'), dict)
                    else None
                ),
                'restore_map_json': None,
                'parent_turn_id': str(d.get('parent_turn_id') or parent_user_tid),
                'replaces_turn_id': None,
                'regenerates_turn_id': d.get('regenerates_turn_id'),
                'reply_received': bool(d.get('reply_received')),
                'status_reason': d.get('status_reason'),
                'work_record_entry_id': existing_wr_asst.entry_id,
                'work_record_seq': existing_wr_asst.seq,
                'work_record_recorded': True,
                'policy_declines_json': json.dumps(rec_declines, ensure_ascii=False) if rec_declines else None,
                'tool_calls_json': (
                    json.dumps(recovered_tool_calls, ensure_ascii=False)
                    if recovered_tool_calls
                    else None
                ),
                'passage_pointers_json': (
                    json.dumps(d['passage_pointers'], ensure_ascii=False)
                    if isinstance(d.get('passage_pointers'), list) and d['passage_pointers']
                    else None
                ),
                'created_at': str(existing_wr_asst.timestamp),
            }
            if attempt_kind == 'continue' and cont_id:
                reconstructed['clear_continuation_id'] = cont_id
                cont_req_id = str(rec.get('continue_request_id') or '').strip()
                if cont_req_id:
                    reconstructed['continue_request_id'] = cont_req_id
                    reconstructed['continue_action'] = str(rec.get('continue_action') or 'continue')
                    wr_status = str(d.get('status') or 'interrupted')
                    reconstructed['continue_outcome_type'] = (
                        'done'
                        if wr_status == 'completed'
                        else ('stopped' if wr_status == 'stopped' else 'failed')
                    )
                    if reconstructed['continue_outcome_type'] == 'failed':
                        reconstructed['continue_error_message'] = str(
                            d.get('status_reason')
                            or 'Continued library research was interrupted when the app closed before a reply arrived.'
                        )
            try:
                with _chat_store_lock(state_dir):
                    with _open_chat_db_rw(state_dir) as conn:
                        _upsert_chat_turn_sqlite(conn, reconstructed)
            except (sqlite3.Error, PrivateChatStorageError) as exc:
                if tolerate_sqlite_error:
                    # Keep journal intact until SQLite is writable again.
                    continue
                if isinstance(exc, PrivateChatStorageError):
                    raise
                raise PrivateChatStorageError(f'Project chat journal recovery failed: {exc}') from None
            _delete_journal_file(path)
            recovered += 1
            continue

        fallback_turn_index: int | None = None
        fallback_wr_chat_title: str | None = None
        if not sqlite_available:
            if pinned_record is not True or wr_entries is None:
                # Unrecorded attempt or unreadable work record while SQLite is down: keep journal intact.
                continue
            wr_chat_turns = [
                e
                for e in wr_entries
                if e.entry_type in ('assistant_chat_user_turn', 'assistant_chat_assistant_turn')
                and e.details.get('chat_id') == cid
            ]
            parent_in_wr = any(
                e.entry_type == 'assistant_chat_user_turn' and e.details.get('turn_id') == parent_user_tid
                for e in wr_chat_turns
            )
            regen_tid = rec.get('regenerates_turn_id')
            regen_in_wr = (
                True
                if not regen_tid
                else any(
                    e.entry_type == 'assistant_chat_assistant_turn' and e.details.get('turn_id') == regen_tid
                    for e in wr_chat_turns
                )
            )
            if not parent_in_wr or not regen_in_wr:
                # Cannot verify parent/target turn while SQLite is unavailable: keep journal intact.
                continue
            fallback_turn_index = max((int(e.details.get('turn_index') or 0) for e in wr_chat_turns), default=0) + 1
            fallback_wr_chat_title = str(
                wr_chat_turns[-1].details.get('chat_title')
                or _recorded_work_record_title(str(rec.get('chat_title') or DEFAULT_PROJECT_CHAT_TITLE), False)
            )

        # Unfinished attempt after abrupt crash/quit: record honest interrupted outcome in both stores.
        if attempt_kind == 'continue':
            interrupt_reason = 'Continued library research was interrupted when the app closed before a reply arrived.'
        elif attempt_kind == 'regenerate':
            interrupt_reason = 'Regenerate request was interrupted when the app closed before a reply arrived.'
        else:
            interrupt_reason = 'Assistant request was interrupted when the app closed before a reply arrived.'
        raw_level = str(rec.get('level') or 'everyday')
        lvl: ChatLevel = raw_level if raw_level in ('everyday', 'careful', 'custom') else 'everyday'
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
        rec_declines = (
            [
                dict(d)
                for d in rec['policy_declines']
                if isinstance(d, Mapping)
                and d.get('rule')
                and d.get('rule_label')
                and d.get('reason')
                and d.get('policy_source')
                and d.get('enforcement_label')
            ]
            if isinstance(rec.get('policy_declines'), list)
            else None
        )
        rec_usage = rec.get('usage') if isinstance(rec.get('usage'), dict) else None
        rec_cost_usd = str(rec['cost_usd']) if isinstance(rec.get('cost_usd'), str) and rec['cost_usd'] else None
        rec_cost_basis = str(rec['cost_basis']) if isinstance(rec.get('cost_basis'), str) and rec['cost_basis'] else None
        rec_reported_model = str(rec.get('reported_model') or rec.get('requested_model') or '')
        rec_cont_req_id = str(rec.get('continue_request_id') or '').strip() or None
        rec_cont_action = str(rec.get('continue_action') or 'continue') if attempt_kind == 'continue' else None
        try:
            _append_assistant_turn_under_writer_locked(
                lib,
                project_id=pid,
                chat_id=cid,
                chat_title=str(rec.get('chat_title') or DEFAULT_PROJECT_CHAT_TITLE),
                parent_user_turn_id=parent_user_tid,
                regenerates_turn_id=rec.get('regenerates_turn_id'),
                assistant_content='',
                assistant_provider_content='',
                provider=str(rec.get('provider') or 'openai'),
                requested_model=str(rec.get('requested_model') or ''),
                reported_model=rec_reported_model,
                level=lvl,
                assistant_status='interrupted',
                reply_received=False,
                status_reason=interrupt_reason,
                finish_reason='interrupted',
                request_id=req_id,
                request_fingerprint=str(rec.get('request_fingerprint') or ''),
                usage=rec_usage,
                settlement=None,
                assistant_outgoing_meta=rec.get('outgoing_meta') if isinstance(rec.get('outgoing_meta'), dict) else None,
                history_provider_updates=(
                    rec.get('history_provider_updates') if isinstance(rec.get('history_provider_updates'), dict) else None
                ),
                new_restore_map=rec.get('new_restore_map') if isinstance(rec.get('new_restore_map'), dict) else None,
                assistant_created_at=now(),
                policy_declines=rec_declines or None,
                pinned_record_in_work_record=bool(pinned_record) if isinstance(pinned_record, bool) else None,
                pinned_work_record_generation=pinned_gen if isinstance(pinned_gen, int) else None,
                assistant_turn_id=asst_tid,
                attempt_journal_path=path,
                fallback_turn_index=fallback_turn_index,
                fallback_wr_chat_title=fallback_wr_chat_title,
                tool_calls=rec_tools or None,
                passage_pointers=rec_ptrs or None,
                cost_usd_override=rec_cost_usd,
                cost_basis_override=rec_cost_basis,
                clear_continuation_id=cont_id if attempt_kind == 'continue' else None,
                continue_request_id=rec_cont_req_id if attempt_kind == 'continue' else None,
                continue_action=rec_cont_action,
                continue_outcome_type='failed' if attempt_kind == 'continue' else None,
                continue_error_message=interrupt_reason if attempt_kind == 'continue' else None,
            )
        except (sqlite3.Error, PrivateChatStorageError) as exc:
            if not tolerate_sqlite_error:
                raise
            wr_entries_cache.pop(pid, None)
            if getattr(exc, 'work_record_committed', False):
                recovered += 1
            continue
        wr_entries_cache.pop(pid, None)
        recovered += 1

    return recovered


def reconcile_project_chat_journal(
    lib: Any,
    project_id: str | None = None,
    *,
    tolerate_sqlite_error: bool = False,
) -> int:
    """Recover any uncommitted turn writes or crashed mid-flight project chat attempts.

    Fast O(1) no-op when no journal files exist.
    """
    state_dir = Path(lib.state)
    if not _has_any_journal_files(state_dir):
        return 0
    from ..work_records import _work_records_writer

    clean_pid = validate_project_id(project_id) if project_id is not None else None
    with _work_records_writer(lib):
        return _reconcile_project_chat_journal_locked(
            lib,
            project_id=clean_pid,
            tolerate_sqlite_error=tolerate_sqlite_error,
        )


def _record_regenerate_outgoing_events_live(
    lib: Any,
    project_id: str,
    outgoing_events: list[dict[str, Any]],
    *,
    timestamp: str,
    pinned_record_in_work_record: bool | None = None,
    pinned_work_record_generation: int | None = None,
) -> list[str]:
    from ..work_records import (
        _preflight_project_activity_locked,
        _work_records_writer,
        project_work_record_generation_locked,
        work_record_store,
    )

    if not outgoing_events or pinned_record_in_work_record is False:
        return []
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        decorated = _preflight_project_activity_locked(
            lib,
            project_id,
            wr_store,
            require_enabled=False,
            return_disabled=True,
        )
        current_gen = project_work_record_generation_locked(lib, project_id)
        if pinned_work_record_generation is not None and current_gen != pinned_work_record_generation:
            return []
        if decorated is None:
            return []
        if pinned_record_in_work_record is None and not decorated.get('work_record_enabled'):
            return []
        return _append_outgoing_events_under_writer_locked(
            wr_store,
            project_id,
            outgoing_events,
            existing_entry_ids=set(),
            timestamp=timestamp,
        )


def _validate_user_turn_details_size(details: dict[str, Any]) -> None:
    try:
        validate_details(details, max_bytes=MAX_ASSISTANT_CHAT_DETAILS_BYTES)
    except ValueError as exc:
        raise PrivateChatError(
            f'This message is too large to record in a single project work-record entry ({exc}). '
            'Split it into shorter messages and try again.'
        ) from None


def _dispatch_provider_call(
    *,
    provider_adapter: ProviderAdapter,
    completion_request: CompletionRequest,
    secret: str,
    stream: bool,
    active_req: Any,
    is_cancelled: Any,
    streamed_parts: list[str],
    level_label: str,
    clean_req_id: str,
    provider_id: str,
    requested_model_id: str,
    turn_state: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any] | tuple[str, CompletionResponse]]:
    """Run provider completion or streaming while holding zero file locks."""
    if is_cancelled():
        raise ChatRequestCancelledError(
            'Stopped before sending to provider.',
            dispatched=False,
            partial_text='',
        )
    active_req.dispatched = True
    if turn_state is not None:
        turn_state['current_reservation_dispatched'] = True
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
                if isinstance(ev_val, BaseException):
                    raise ev_val
                raise RuntimeError('Provider stream stopped unexpectedly.')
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
            if isinstance(err_val, BaseException):
                raise err_val
            raise RuntimeError('Provider completion failed unexpectedly.')
        response = result_box.get('response')

    if not isinstance(response, CompletionResponse):
        raise ProviderResponseError(
            'The provider returned an unreadable reply.',
            provider=provider_id,
            model=requested_model_id,
            uncertain_cost=True,
        )
    yield ('__response__', response)


def _bounded_step_budget_request_id(budget_request_id: str, step_num: int) -> str:
    candidate = f'{budget_request_id}:s{step_num}'
    if len(candidate) <= 160:
        return candidate
    digest = hashlib.sha256(f'{budget_request_id}:s{step_num}'.encode('utf-8')).hexdigest()[:32]
    return f'chat_step_{digest}:s{step_num}'


def _run_provider_turn_with_declines(
    *,
    lib: Any,
    clean_pid: str,
    state_dir: Path,
    cfg: Mapping[str, Any],
    active_settings_model: Mapping[str, Any],
    provider_adapter: ProviderAdapter,
    completion_request: CompletionRequest,
    secret: str,
    stream: bool,
    active_req: Any,
    active_budget: AssistantBudget,
    is_cancelled: Any,
    streamed_parts: list[str],
    level_label: str,
    clean_req_id: str,
    budget_request_id: str,
    provider_id: str,
    requested_model_id: str,
    policy: Mapping[str, Any],
    turn_state: dict[str, Any],
    recheck_scope: Any | None = None,
) -> Iterator[dict[str, Any] | tuple[str, dict[str, Any]]]:
    """Execute Call 1 and (when a decline tool call is emitted) one bounded tool-result follow-up."""
    response: CompletionResponse | None = None
    for item in _dispatch_provider_call(
        provider_adapter=provider_adapter,
        completion_request=completion_request,
        secret=secret,
        stream=stream,
        active_req=active_req,
        is_cancelled=is_cancelled,
        streamed_parts=streamed_parts,
        level_label=level_label,
        clean_req_id=clean_req_id,
        provider_id=provider_id,
        requested_model_id=requested_model_id,
        turn_state=turn_state,
    ):
        if isinstance(item, tuple) and item[0] == '__response__':
            response = item[1]
        else:
            assert isinstance(item, dict)
            yield item

    assert response is not None

    first_res = turn_state.get('current_reservation')
    first_pricing = turn_state.get('current_pricing')
    if first_res is not None and first_pricing is not None:
        settled_1 = _finalize_reservation_once(
            active_req,
            active_budget,
            first_res,
            first_pricing,
            action='settle',
            usage=response.usage,
        )
        if settled_1 is not None:
            turn_state['settlements'].append(settled_1)
    turn_state['usages'].append(response.usage)
    turn_state['current_reservation'] = None
    turn_state['current_pricing'] = None
    turn_state['current_reservation_dispatched'] = False

    if not response.tool_calls:
        provider_reply_text = response.text
        if not provider_reply_text.strip() and response.refusal:
            provider_reply_text = response.refusal
        if not provider_reply_text.strip():
            raise ProviderResponseError(
                'The provider returned an empty reply.',
                provider=response.provider or provider_id,
                model=response.model or requested_model_id,
                uncertain_cost=False,
                usage=response.usage,
            )
        if stream and not streamed_parts and provider_reply_text:
            streamed_parts.append(provider_reply_text)
            yield {
                'type': 'status',
                'stage': 'receiving',
                'message': f'Receiving reply from Assistant ({level_label})…',
                'request_id': clean_req_id,
            }
            yield {'type': 'delta', 'text': provider_reply_text}
        yield ('__turn_result__', {'response': response, 'provider_reply_text': provider_reply_text})
        return

    # Process every tool call structurally against the turn's effective policy.
    fallback_text = response.text
    tool_result_messages: list[ChatMessage] = []
    seen_rules: set[str] = set()
    all_calls_valid_declines = True
    for tc in response.tool_calls:
        decline_rec, tool_result_payload = validate_activity_decline_tool_call(tc, policy)
        if decline_rec is not None:
            rule_key = str(decline_rec['rule'])
            if rule_key not in seen_rules:
                seen_rules.add(rule_key)
                turn_state['recorded_declines'].append(decline_rec)
            else:
                tool_result_payload = {**tool_result_payload, 'duplicate': True}
        else:
            all_calls_valid_declines = False
        tool_result_messages.append(
            ChatMessage(
                role='tool',
                tool_call_id=tc.id,
                tool_name=tc.name,
                content=json.dumps(tool_result_payload, ensure_ascii=False),
            )
        )

    # Single-turn completion shortcut: model already emitted valid decline tool call(s) AND its final reply with finish_reason != 'tool_calls'.
    if (
        all_calls_valid_declines
        and turn_state['recorded_declines']
        and fallback_text.strip()
        and response.finish_reason != 'tool_calls'
    ):
        if stream and not streamed_parts:
            streamed_parts.append(fallback_text)
            yield {
                'type': 'status',
                'stage': 'receiving',
                'message': f'Receiving reply from Assistant ({level_label})…',
                'request_id': clean_req_id,
            }
            yield {'type': 'delta', 'text': fallback_text}
        yield ('__turn_result__', {'response': response, 'provider_reply_text': fallback_text})
        return

    if is_cancelled():
        raise ChatRequestCancelledError(
            'Stopped after recording decline tool call.',
            dispatched=True,
            partial_text=fallback_text,
            usage=None,
            reported_model=response.model or requested_model_id,
        )

    yield {
        'type': 'status',
        'stage': 'declining',
        'message': (
            'Recording activity-rule decline and preparing reply…'
            if turn_state['recorded_declines']
            else 'Checking policy rules and preparing reply…'
        ),
        'request_id': clean_req_id,
    }

    followup_messages = (
        *completion_request.messages,
        response.to_assistant_message(),
        *tool_result_messages,
    )
    followup_request = CompletionRequest(
        model=completion_request.model,
        messages=followup_messages,
        system_prompt=completion_request.system_prompt,
        tools=completion_request.tools,
        structured_output=None,
        max_output_tokens=completion_request.max_output_tokens,
    )
    validate_fn = getattr(provider_adapter, 'validate_request', None)
    if callable(validate_fn):
        validate_fn(followup_request)
    validate_sendable_completion_request(followup_request)

    expected_pricing_2 = resolve_request_pricing(cfg, active_settings_model, followup_request)

    def _recheck_followup_under_lock() -> None:
        if is_cancelled():
            raise ChatRequestCancelledError('Stopped before follow-up reply.', dispatched=True, partial_text=fallback_text)
        require_paid_requests_allowed('In-app AI assistant request')
        if callable(recheck_scope):
            recheck_scope()
        else:
            latest_project = _resolve_project(lib, clean_pid)
            if latest_project.get('archived'):
                raise PrivateChatConflictError(
                    'This project is archived. Restore the project before sending messages.'
                )
            latest_policy = resolve_chat_policy_for_project(latest_project)
            if latest_policy['forbid_all_ai']:
                forbid_err = PrivateChatConflictError(
                    str(latest_policy['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
                    code='ai_policy_forbidden',
                )
                setattr(forbid_err, 'recorded_policy', latest_policy)
                setattr(forbid_err, '_log_forbid_refusal', True)
                raise forbid_err
        latest_cfg = read_assistant_config(state_dir)
        if latest_cfg['enabled'] is not True:
            raise AssistantDisabledError(
                'The in-app AI assistant is turned off. Turn it on in AI assistant settings '
                'before sending assistant requests.'
            )
        if latest_cfg['provider'] != cfg['provider']:
            raise PrivateChatError(
                'AI assistant provider settings changed while preparing this reply. Please try again.'
            )
        latest_pricing_2 = resolve_request_pricing(
            latest_cfg,
            active_model_selection(latest_cfg),
            followup_request,
        )
        if latest_pricing_2 != expected_pricing_2:
            raise PrivateChatError(
                'AI assistant model pricing changed while preparing this reply. Please try again.'
            )

    require_paid_requests_allowed('In-app AI assistant request')
    try:
        res_2, pricing_2 = active_budget.reserve(
            cfg,
            active_settings_model,
            followup_request,
            request_id=_bounded_step_budget_request_id(budget_request_id, 2),
            before_reserve=_recheck_followup_under_lock,
        )
    except AssistantBudgetExceededError as exc_step2:
        raise AssistantBudgetExceededError(
            (
                'The initial assistant step was sent and settled, but the follow-up decline reply '
                'exceeded this month’s assistant budget limit. Raise this month’s limit or try again next month.'
            ),
            period=exc_step2.period,
            limit_usd=exc_step2.limit_usd,
            spent_or_reserved_usd=exc_step2.spent_or_reserved_usd,
            remaining_usd=exc_step2.remaining_usd,
            required_usd=exc_step2.required_usd,
            suggested_raise_usd=exc_step2.suggested_raise_usd,
            can_raise=exc_step2.can_raise,
            raise_endpoint=exc_step2.raise_endpoint,
        ) from exc_step2
    turn_state['current_reservation'] = res_2
    turn_state['current_pricing'] = pricing_2
    turn_state['current_reservation_dispatched'] = False

    if is_cancelled():
        rel_2 = _finalize_reservation_once(
            active_req,
            active_budget,
            res_2,
            pricing_2,
            action='release',
            cost_basis='released_pre_dispatch',
            note='Stopped by user before follow-up reply was sent.',
        )
        if rel_2 is not None:
            turn_state['settlements'].append(rel_2)
        turn_state['current_reservation'] = None
        turn_state['current_pricing'] = None
        turn_state['current_reservation_dispatched'] = False
        raise ChatRequestCancelledError(
            'Stopped before sending follow-up reply.',
            dispatched=True,
            partial_text=fallback_text,
            usage=None,
            reported_model=response.model or requested_model_id,
        )

    latest_cfg = read_assistant_config(state_dir)
    if latest_cfg['enabled'] is not True:
        rel_2 = _finalize_reservation_once(
            active_req,
            active_budget,
            res_2,
            pricing_2,
            action='release',
            cost_basis='released_pre_dispatch',
            note='Assistant turned off before follow-up reply.',
        )
        if rel_2 is not None:
            turn_state['settlements'].append(rel_2)
        turn_state['current_reservation'] = None
        turn_state['current_pricing'] = None
        turn_state['current_reservation_dispatched'] = False
        raise AssistantDisabledError(
            'The in-app AI assistant is turned off. Turn it on in AI assistant settings '
            'before sending assistant requests.'
        )

    streamed_parts.clear()
    response_2: CompletionResponse | None = None
    for item in _dispatch_provider_call(
        provider_adapter=provider_adapter,
        completion_request=followup_request,
        secret=secret,
        stream=stream,
        active_req=active_req,
        is_cancelled=is_cancelled,
        streamed_parts=streamed_parts,
        level_label=level_label,
        clean_req_id=clean_req_id,
        provider_id=provider_id,
        requested_model_id=requested_model_id,
        turn_state=turn_state,
    ):
        if isinstance(item, tuple) and item[0] == '__response__':
            response_2 = item[1]
        else:
            assert isinstance(item, dict)
            yield item

    assert response_2 is not None
    settled_2 = _finalize_reservation_once(
        active_req,
        active_budget,
        res_2,
        pricing_2,
        action='settle',
        usage=response_2.usage,
    )
    if settled_2 is not None:
        turn_state['settlements'].append(settled_2)
    turn_state['usages'].append(response_2.usage)
    turn_state['current_reservation'] = None
    turn_state['current_pricing'] = None
    turn_state['current_reservation_dispatched'] = False

    # Validate and merge any valid decline tool calls emitted on Call 2 (still bounded to 2 provider calls total).
    if response_2.tool_calls:
        seen_rules_step2 = {
            str(d['rule'])
            for d in turn_state['recorded_declines']
            if isinstance(d, Mapping) and isinstance(d.get('rule'), str)
        }
        for tc2 in response_2.tool_calls:
            decline_rec_2, _tool_res_2 = validate_activity_decline_tool_call(tc2, policy)
            if decline_rec_2 is not None:
                rule_key_2 = str(decline_rec_2['rule'])
                if rule_key_2 not in seen_rules_step2:
                    seen_rules_step2.add(rule_key_2)
                    turn_state['recorded_declines'].append(decline_rec_2)

    final_reply_text = response_2.text
    if not final_reply_text.strip() and response_2.refusal:
        final_reply_text = response_2.refusal
    if not final_reply_text.strip() and fallback_text.strip():
        final_reply_text = fallback_text
    if not final_reply_text.strip() and response_2.tool_calls and turn_state['recorded_declines']:
        final_reply_text = build_fallback_decline_reply(turn_state['recorded_declines'], policy)
    if not final_reply_text.strip():
        err_msg = (
            'The provider returned another tool call without a reply after the decline tool call.'
            if response_2.tool_calls
            else 'The provider returned an empty reply after the decline tool call.'
        )
        raise ProviderResponseError(
            err_msg,
            provider=response_2.provider or provider_id,
            model=response_2.model or requested_model_id,
            uncertain_cost=False,
            usage=_combine_token_usage(turn_state['usages']),
        )

    if stream and not streamed_parts and final_reply_text.strip():
        streamed_parts.append(final_reply_text)
        yield {
            'type': 'status',
            'stage': 'receiving',
            'message': f'Receiving reply from Assistant ({level_label})…',
            'request_id': clean_req_id,
        }
        yield {'type': 'delta', 'text': final_reply_text}

    yield ('__turn_result__', {'response': response_2, 'provider_reply_text': final_reply_text})


def _normalize_outgoing_decision_inputs(
    outgoing_decision: str | None,
    match_decisions: Mapping[str, str] | None,
) -> tuple[str | None, dict[str, str] | None]:
    from ..outgoing_check import (
        OUTGOING_DECISIONS,
        OutgoingCheckBypassProhibitedError,
        OutgoingCheckError,
    )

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
    return normalized_decision, normalized_match_decisions


def stream_project_chat_message(
    lib: Any,
    project_id: str,
    chat_id: str,
    message: str,
    *,
    level: str | None = None,
    parent_turn_id: str | None = None,
    replaces_turn_id: str | None = None,
    outgoing_decision: str | None = None,
    match_decisions: Mapping[str, str] | None = None,
    stream: bool = True,
    request_id: str | None = None,
    keychain: KeychainBackend | None = None,
    adapter: ProviderAdapter | None = None,
    budget: AssistantBudget | None = None,
    cancel_event: threading.Event | None = None,
) -> Iterator[dict[str, Any]]:
    """Send a new prompt or Edit-and-resend a prompt in a project chat with live work-record persistence."""
    from ..outgoing_check import (
        OutgoingCheckBypassProhibitedError,
        OutgoingCheckError,
        apply_outgoing_decisions,
        check_outgoing_text,
    )
    from ..work_records import preflight_project_activity

    project = _resolve_project(lib, project_id)
    clean_pid = str(project['id'])
    clean_chat_id = validate_chat_id(chat_id)
    clean_message = validate_chat_message(message)
    clean_req_id = validate_request_id(request_id) if request_id is not None else uid('chat_req')
    clean_parent_arg = validate_turn_id(parent_turn_id, 'parent turn') if parent_turn_id is not None else None
    clean_replaces_arg = validate_turn_id(replaces_turn_id, 'replaced turn') if replaces_turn_id is not None else None
    normalized_decision, normalized_match_decisions = _normalize_outgoing_decision_inputs(
        outgoing_decision,
        match_decisions,
    )

    if project.get('archived'):
        raise PrivateChatConflictError(
            'This project is archived. Restore the project before sending messages.'
        )
    state_dir = Path(lib.state)
    reconcile_project_chat_journal(lib, clean_pid)
    _assert_project_chat_exists(lib, clean_pid, clean_chat_id)
    policy = resolve_chat_policy_for_project(project)
    if policy['forbid_all_ai']:
        _record_forbid_all_ai_block_if_enabled(
            lib,
            project_id=clean_pid,
            chat_id=clean_chat_id,
            request_id=clean_req_id,
            policy=policy,
        )
        forbid_err = PrivateChatConflictError(
            str(policy['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
            code='ai_policy_forbidden',
        )
        setattr(forbid_err, 'recorded_policy', policy)
        raise forbid_err

    active_req = _register_active_request(
        clean_chat_id,
        clean_req_id,
        project_id=clean_pid,
        state_dir=state_dir,
    )
    if cancel_event is not None and cancel_event.is_set():
        active_req.cancel()

    def _is_cancelled() -> bool:
        return active_req.cancel_event.is_set() or (cancel_event is not None and cancel_event.is_set())

    def _current_policy_snapshot() -> dict[str, Any]:
        try:
            return resolve_chat_policy_for_project(_resolve_project(lib, clean_pid))
        except Exception:
            return policy

    def _stopped_pre_dispatch_event(
        settlement_obj: AssistantBudgetSettlement | None = None,
    ) -> dict[str, Any]:
        return {
            'type': 'stopped',
            'dispatched': False,
            'request_id': clean_req_id,
            'message': 'Stopped before sending. Nothing was sent, recorded, or charged.',
            'chat': get_project_chat(lib, clean_pid, clean_chat_id),
            'user_turn': None,
            'assistant_turn': None,
            'budget': assistant_budget_meter(lib),
            'policy': _current_policy_snapshot(),
            'settlement': settlement_obj.to_dict() if settlement_obj is not None else None,
        }

    active_budget = budget if budget is not None else AssistantBudget(state_dir)
    outbound_policy: dict[str, Any] = dict(policy)
    turn_state: dict[str, Any] = {
        'current_reservation': None,
        'current_pricing': None,
        'current_reservation_dispatched': False,
        'settlements': [],
        'usages': [],
        'recorded_declines': [],
    }

    def _finalized_declines(*, reply_text: str, reply_received: bool) -> list[dict[str, Any]] | None:
        if not turn_state['recorded_declines']:
            return None
        return finalize_decline_syllabus_quoting(
            turn_state['recorded_declines'],
            reply_text=reply_text,
            reply_received=reply_received,
            syllabus_statement=str(outbound_policy.get('syllabus_ai_statement') or ''),
        )

    streamed_parts: list[str] = []
    user_created_at = now()
    user_turn_id = uid('turn')
    asst_turn_id = uid('turn')
    attempt_journal_path = _journal_attempt_path(state_dir, clean_pid, clean_chat_id, clean_req_id)
    attempt_written = False
    user_turn_persisted: dict[str, Any] | None = None
    pinned_record_in_work_record: bool | None = None
    pinned_wr_generation: int | None = None
    terminal_turn_committed = False
    paused_at_step_cap = False
    live_chat_title = DEFAULT_PROJECT_CHAT_TITLE

    prepared_text = clean_message
    local_user_content = clean_message
    user_outgoing_meta: dict[str, Any] | None = None
    user_restore_map_compact: dict[str, str] | None = None
    history_provider_updates: dict[str, str] = {}
    outgoing_events_to_record: list[dict[str, Any]] = []
    provider_id = 'openai'
    requested_model_id = ''
    level_label = 'Everyday'
    target_level: ChatLevel = 'everyday'
    fingerprint = ''
    conversation_restore: dict[str, str | None] = {}

    try:
        chat_meta, all_turns, row_by_id, next_placeholder_num, conversation_restore = _load_project_chat_tree(
            lib, clean_pid, clean_chat_id
        )
        live_chat_title = str(chat_meta['title'])
        raw_cfg = read_assistant_config(state_dir)
        provider_id = str(raw_cfg['provider'])
        target_level = (
            validate_chat_level(level, cfg=raw_cfg)
            if level is not None and str(level).strip()
            else validate_chat_level(chat_meta['level'], cfg=raw_cfg)
        )

        # Resolve branch parent strictly BEFORE fingerprinting/replay check.
        effective_parent_id: str | None
        if clean_replaces_arg is not None:
            replaced_row = row_by_id.get(clean_replaces_arg)
            if replaced_row is None:
                raise PrivateChatError('The turn you tried to edit was not found in this project chat.')
            if str(replaced_row['role']) != 'user':
                raise PrivateChatError('Edit and resend can only replace an author prompt turn.')
            raw_rep_parent = replaced_row['parent_turn_id']
            effective_parent_id = str(raw_rep_parent) if isinstance(raw_rep_parent, str) and raw_rep_parent else None
            if clean_parent_arg is not None and clean_parent_arg != effective_parent_id:
                raise PrivateChatError('parent_turn_id does not match the edited turn’s parent.')
        elif clean_parent_arg is not None:
            p_row = row_by_id.get(clean_parent_arg)
            if p_row is None:
                raise PrivateChatError('The referenced parent turn was not found in this project chat.')
            if str(p_row['role']) != 'assistant':
                raise PrivateChatError('A new prompt must follow an assistant turn (or start a new branch).')
            effective_parent_id = clean_parent_arg
        else:
            latest_ids = resolve_latest_turn_path(all_turns)
            if not latest_ids:
                effective_parent_id = None
            else:
                tip_row = row_by_id.get(latest_ids[-1])
                if tip_row is not None and str(tip_row['role']) == 'assistant':
                    effective_parent_id = str(tip_row['id'])
                elif tip_row is not None:
                    # Tip is an unanswered user turn (e.g. crash mid-turn): attach as sibling at its parent
                    # so the alternating user -> assistant tree invariant stays strictly valid.
                    raw_tp = tip_row['parent_turn_id']
                    effective_parent_id = str(raw_tp) if isinstance(raw_tp, str) and raw_tp else None
                else:
                    effective_parent_id = None

        if project.get('work_record_enabled'):
            _validate_recorded_ancestry(
                row_by_id,
                parent_turn_id=effective_parent_id,
                replaces_turn_id=clean_replaces_arg,
            )

        fingerprint = _project_request_fingerprint(
            kind='edit_resend' if clean_replaces_arg else 'send',
            project_id=clean_pid,
            chat_id=clean_chat_id,
            level=target_level,
            message=clean_message,
            parent_turn_id=clean_parent_arg,
            replaces_turn_id=clean_replaces_arg,
            outgoing_decision=normalized_decision,
            match_decisions=normalized_match_decisions,
        )

        replayed_user, replayed_asst = _lookup_project_request_turns(lib, clean_chat_id, clean_req_id, fingerprint)
        pending_cont_conn = _open_chat_db_ro(state_dir)
        pending_cont_view: dict[str, Any] | None = None
        pending_cont_row: sqlite3.Row | None = None
        if pending_cont_conn is not None:
            with pending_cont_conn:
                pending_cont_view, pending_cont_row = _load_pending_continuation_ro(
                    lib,
                    pending_cont_conn,
                    clean_chat_id,
                    home_kind='project',
                    project_id=clean_pid,
                )
        if replayed_user is not None:
            if replayed_asst is None:
                if (
                    pending_cont_row is not None
                    and pending_cont_view is not None
                    and str(pending_cont_row['request_id']) == clean_req_id
                    and str(pending_cont_row['request_fingerprint']) == fingerprint
                ):
                    chat_now = get_project_chat(lib, clean_pid, clean_chat_id)
                    yield {
                        'type': 'ask_to_continue',
                        'replayed': True,
                        'request_id': clean_req_id,
                        'continuation_id': str(pending_cont_row['id']),
                        'decision': pending_cont_view['decision'],
                        'pending_continuation': pending_cont_view,
                        'chat': chat_now,
                        'user_turn': replayed_user,
                        'budget': assistant_budget_meter(lib),
                        'message': str(pending_cont_view['decision'].get('prompt_message') or 'Tool-step limit reached.'),
                    }
                    return
                raise PrivateChatConflictError(
                    'That message was already sent and interrupted before a reply arrived. '
                    'Use Try again on that turn to request a reply without duplicating your prompt.'
                )
            meter = assistant_budget_meter(lib)
            chat_now = get_project_chat(lib, clean_pid, clean_chat_id)
            if replayed_asst.get('status') == 'stopped':
                yield {
                    'type': 'stopped',
                    'dispatched': True,
                    'replayed': True,
                    'request_id': clean_req_id,
                    'message': 'Stopped early. Budget settlement was already recorded for this request.',
                    'chat': chat_now,
                    'user_turn': replayed_user,
                    'assistant_turn': replayed_asst,
                    'budget': meter,
                    'policy': _current_policy_snapshot(),
                    'settlement': None,
                }
                return
            if replayed_asst.get('status') in ('failed', 'interrupted'):
                yield {
                    'type': 'error',
                    'status_code': 502,
                    'code': 'request_failed',
                    'error': str(replayed_asst.get('status_reason') or 'The earlier assistant request did not receive a reply.'),
                    'replayed': True,
                    'request_id': clean_req_id,
                    'chat': chat_now,
                    'user_turn': replayed_user,
                    'assistant_turn': replayed_asst,
                    'budget': meter,
                    'policy': _current_policy_snapshot(),
                }
                return
            yield {
                'type': 'done',
                'replayed': True,
                'request_id': clean_req_id,
                'chat': chat_now,
                'user_turn': replayed_user,
                'assistant_turn': replayed_asst,
                'budget': meter,
                'policy': _current_policy_snapshot(),
                'settlement': None,
            }
            return

        if pending_cont_row is not None:
            raise PrivateChatConflictError(
                'This project chat is paused at the tool-step limit. Choose Continue, Answer with what you have, '
                'or Stop before sending another message.',
                code='continuation_pending',
            )

        prior_ledger_outcome, next_attempt = _inspect_prior_ledger_request(state_dir, clean_req_id)
        budget_request_id = clean_req_id
        if prior_ledger_outcome == 'released':
            budget_request_id = f'{_retry_ledger_prefix(clean_req_id)}{next_attempt}'
        elif prior_ledger_outcome == 'uncertain':
            raise PrivateChatConflictError(
                'The previous attempt for this message did not finish and retained its conservative '
                'budget reservation. Send again to start a new attempt.',
                code='previous_attempt_uncertain',
            )

        # Preflight project work record integrity BEFORE outgoing check / spending if enabled.
        preflight_project_activity(
            lib,
            clean_pid,
            actor=Actor.user(),
            producer='reading_room_ui',
            require_enabled=False,
            return_disabled=True,
        )

        history_entries = _ancestor_provider_history(row_by_id, effective_parent_id)
        if _is_cancelled():
            yield _stopped_pre_dispatch_event()
            return

        policy = resolve_chat_policy_for_project(_resolve_project(lib, clean_pid))
        if policy['forbid_all_ai']:
            _record_forbid_all_ai_block_if_enabled(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                request_id=clean_req_id,
                policy=policy,
            )
            forbid_err = PrivateChatConflictError(
                str(policy['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
                code='ai_policy_forbidden',
            )
            setattr(forbid_err, 'recorded_policy', policy)
            raise forbid_err
        expected_policy_fp = policy_instruction_fingerprint(policy)
        outbound_policy = dict(policy)

        yield {
            'type': 'status',
            'stage': 'checking',
            'message': 'Checking message, conversation history, and scope policy text against indexed Local only sources…',
            'request_id': clean_req_id,
        }

        history_checks: list[tuple[int, str, ChatMessage, dict[str, Any]]] = []
        for hist_idx, (tid, hist_msg) in enumerate(history_entries):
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
                    'Start a new project chat before sending.'
                )
            if h_check['match_count'] > 0:
                history_checks.append((hist_idx, tid, hist_msg, h_check))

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

        policy_checks: list[tuple[str, str, str, dict[str, Any]]] = []
        for field_key, prefix, loc_label in (
            ('scope_title', 'pol_proj_', 'Project title'),
            ('course_title', 'pol_course_', 'Course title'),
            ('syllabus_ai_statement', 'pol_syl_', 'Course syllabus AI statement'),
            ('project_ai_policy_text', 'pol_note_', 'Project AI policy note'),
        ):
            raw_pol_text = str(policy.get(field_key) or '').strip()
            if not raw_pol_text:
                continue
            if _is_cancelled():
                yield _stopped_pre_dispatch_event()
                return
            p_check = check_outgoing_text(
                lib,
                text=raw_pol_text,
                input_kind='chat_message',
                project_id=None,
                record_events=False,
                producer='reading_room_ui',
            )
            if p_check['coverage'].get('incomplete') or p_check['truncated']:
                raise OutgoingCheckError(
                    f'This outgoing-text check hit a safety limit while checking the {loc_label.lower()}. '
                    'Shorten the policy text before sending.'
                )
            if p_check['match_count'] > 0:
                policy_checks.append((field_key, prefix, loc_label, p_check))

        if _is_cancelled():
            yield _stopped_pre_dispatch_event()
            return

        combined_prompt_matches: list[dict[str, Any]] = []
        history_match_prefix_map: dict[int, str] = {}
        matching_checks_for_log: list[dict[str, Any]] = []
        for hist_idx, _tid, _hist_msg, h_check in history_checks:
            matching_checks_for_log.append(h_check)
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
        if msg_check['match_count'] > 0:
            matching_checks_for_log.append(msg_check)
            for m in msg_check['matches']:
                combined_prompt_matches.append(dict(m))
        for _field_key, prefix, loc_label, p_check in policy_checks:
            matching_checks_for_log.append(p_check)
            for m in p_check['matches']:
                cloned = dict(m)
                cloned['match_id'] = f'{prefix}{m["match_id"]}'
                if isinstance(m.get('span'), Mapping):
                    cloned_span = dict(m['span'])
                    cloned_span['draft_location'] = loc_label
                    cloned['span'] = cloned_span
                combined_prompt_matches.append(cloned)

        outbound_history: list[ChatMessage] = [msg for _tid, msg in history_entries]
        new_restore_compact: dict[str, str] = {}

        if combined_prompt_matches:
            if normalized_decision is None and not normalized_match_decisions:
                if project.get('work_record_enabled'):
                    _record_match_found_events(
                        lib,
                        clean_pid,
                        matching_checks_for_log,
                        request_id=clean_req_id,
                    )
                yield {
                    'type': 'outgoing_check_required',
                    'allow_send_anyway': False,
                    'outgoing_check': _outgoing_prompt_payload_from_matches(
                        check_id=msg_check['check_id'],
                        matches=combined_prompt_matches,
                        coverage=msg_check['coverage'],
                    ),
                    'policy': _current_policy_snapshot(),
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

            for hist_idx, tid, hist_msg, h_check in history_checks:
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
                outgoing_events_to_record.extend(
                    _build_outgoing_events_from_applied(
                        check_id=h_check['check_id'],
                        matches=h_check['matches'],
                        applied=applied_h,
                    )
                )
                sanitized_h = str(applied_h['prepared_text']).strip()
                if not sanitized_h:
                    sanitized_h = '[Earlier turn text removed before sending]'
                outbound_history[hist_idx] = ChatMessage(role=hist_msg.role, content=sanitized_h)
                history_provider_updates[tid] = sanitized_h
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
                if applied_msg['action_required'] or applied_msg['prepared_text'] is None:
                    raise OutgoingCheckBypassProhibitedError(
                        'Every matched Local only span in this message must be either withheld or removed '
                        'before sending.'
                    )
                outgoing_events_to_record.extend(
                    _build_outgoing_events_from_applied(
                        check_id=msg_check['check_id'],
                        matches=msg_check['matches'],
                        applied=applied_msg,
                    )
                )
                prepared_text = str(applied_msg['prepared_text'])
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

            for field_key, prefix, loc_label, p_check in policy_checks:
                p_match_decisions: dict[str, str] | None = None
                if normalized_match_decisions is not None:
                    scoped_p = {
                        k[len(prefix):]: v
                        for k, v in normalized_match_decisions.items()
                        if k.startswith(prefix)
                    }
                    if scoped_p:
                        p_match_decisions = scoped_p
                applied_p = apply_outgoing_decisions(
                    p_check['extracted_text'],
                    p_check['matches'],
                    check_id=p_check['check_id'],
                    decision=normalized_decision,
                    match_decisions=p_match_decisions,
                    min_placeholder_number=cursor_placeholder,
                )
                if applied_p['action_required'] or applied_p['prepared_text'] is None:
                    raise OutgoingCheckBypassProhibitedError(
                        f'Every matched Local only span in the {loc_label.lower()} must be either '
                        'withheld or removed before sending.'
                    )
                outgoing_events_to_record.extend(
                    _build_outgoing_events_from_applied(
                        check_id=p_check['check_id'],
                        matches=p_check['matches'],
                        applied=applied_p,
                    )
                )
                outbound_policy[field_key] = str(applied_p['prepared_text']).strip()
                total_withheld += int(applied_p['withheld_count'])
                total_removed += int(applied_p['removed_count'])
                if applied_p['decision'] in ('withhold', 'remove', 'mixed'):
                    decisions_seen.add(str(applied_p['decision']))
                p_compact = _compact_restore_map_payload(applied_p.get('restore_map'))
                if p_compact:
                    new_restore_compact.update(p_compact)
                    max_used = _merge_placeholder_entries(conversation_restore, p_compact)
                    cursor_placeholder = max(cursor_placeholder, max_used + 1)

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

        # Pre-validate entry size before reserving budget so oversized messages never charge or partially write.
        _validate_user_turn_details_size(
            _build_user_turn_work_record_details(
                chat_id=clean_chat_id,
                chat_title=_recorded_work_record_title(live_chat_title, bool(chat_meta.get('title_custom'))),
                turn_id=user_turn_id,
                turn_index=len(all_turns) + 1,
                provider_content=prepared_text,
                provider=provider_id,
                requested_model=requested_model_id,
                level=target_level,
                parent_turn_id=effective_parent_id,
                replaces_turn_id=clean_replaces_arg,
                request_id=clean_req_id,
                outgoing_meta=user_outgoing_meta,
            )
        )

        completion_messages = (*outbound_history, ChatMessage(role='user', content=prepared_text))
        latest_policy_pre_build = resolve_chat_policy_for_project(_resolve_project(lib, clean_pid))
        if latest_policy_pre_build['forbid_all_ai']:
            _record_forbid_all_ai_block_if_enabled(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                request_id=clean_req_id,
                policy=latest_policy_pre_build,
            )
            forbid_err = PrivateChatConflictError(
                str(latest_policy_pre_build['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
                code='ai_policy_forbidden',
            )
            setattr(forbid_err, 'recorded_policy', latest_policy_pre_build)
            raise forbid_err
        if policy_instruction_fingerprint(latest_policy_pre_build) != expected_policy_fp:
            changed_err = PrivateChatConflictError(
                'This project’s AI policy changed while preparing your message. '
                'Review the updated rules and send again.',
                code='policy_changed',
            )
            setattr(changed_err, 'recorded_policy', latest_policy_pre_build)
            raise changed_err

        scoped_system_prompt = build_scoped_chat_instructions(outbound_policy)
        decline_tool = build_activity_decline_tool(outbound_policy)
        completion_request = CompletionRequest(
            model=requested_model_id,
            messages=completion_messages,
            system_prompt=scoped_system_prompt,
            tools=(*PROJECT_CHAT_TOOL_DEFINITIONS, *((decline_tool,) if decline_tool is not None else ())),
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
            require_paid_requests_allowed('In-app AI assistant request')
            latest_project = _resolve_project(lib, clean_pid)
            if latest_project.get('archived'):
                raise PrivateChatConflictError(
                    'This project is archived. Restore the project before sending messages.'
                )
            latest_policy = resolve_chat_policy_for_project(latest_project)
            if latest_policy['forbid_all_ai']:
                forbid_err = PrivateChatConflictError(
                    str(latest_policy['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
                    code='ai_policy_forbidden',
                )
                setattr(forbid_err, 'recorded_policy', latest_policy)
                setattr(forbid_err, '_log_forbid_refusal', True)
                raise forbid_err
            if policy_instruction_fingerprint(latest_policy) != expected_policy_fp:
                changed_err = PrivateChatConflictError(
                    'This project’s AI policy changed while preparing your message. '
                    'Review the updated rules and send again.',
                    code='policy_changed',
                )
                setattr(changed_err, 'recorded_policy', latest_policy)
                raise changed_err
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

        require_paid_requests_allowed('In-app AI assistant request')

        # Step 3: Reserve conservatively against the separate assistant monthly budget.
        reservation, pricing = active_budget.reserve(
            cfg,
            active_settings_model,
            completion_request,
            request_id=budget_request_id,
            before_reserve=_recheck_under_lock,
        )
        turn_state['current_reservation'] = reservation
        turn_state['current_pricing'] = pricing
        turn_state['current_reservation_dispatched'] = False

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
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
            yield _stopped_pre_dispatch_event(settlement)
            return

        latest_cfg = read_assistant_config(state_dir)
        if latest_cfg['enabled'] is not True:
            raise AssistantDisabledError(
                'The in-app AI assistant is turned off. Turn it on in AI assistant settings '
                'before sending assistant requests.'
            )
        require_paid_requests_allowed('In-app AI assistant request')

        # Step 4 (LIVE APPEND AT SEND): Persist author turn to work record (when enabled) & SQLite BEFORE provider I/O!
        user_turn_persisted, pinned_record_in_work_record, live_chat_title, pinned_wr_generation = _append_user_turn_live(
            lib,
            project_id=clean_pid,
            chat_id=clean_chat_id,
            user_turn_id=user_turn_id,
            user_content=local_user_content,
            user_provider_content=prepared_text,
            provider=provider_id,
            requested_model=requested_model_id,
            level=target_level,
            parent_turn_id=effective_parent_id,
            replaces_turn_id=clean_replaces_arg,
            request_id=clean_req_id,
            request_fingerprint=fingerprint,
            user_outgoing_meta=user_outgoing_meta,
            outgoing_events_to_record=outgoing_events_to_record,
            user_restore_map=user_restore_map_compact,
            history_provider_updates=history_provider_updates or None,
            user_created_at=user_created_at,
        )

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

        if _is_cancelled():
            raise ChatRequestCancelledError(
                'Stopped before sending to provider.',
                dispatched=False,
                partial_text='',
            )

        # Persist pending attempt BEFORE provider I/O so an abrupt quit/crash recovers honestly as interrupted.
        send_attempt_payload: dict[str, Any] = {
            'version': 1,
            'kind': 'pending_attempt',
            'attempt_kind': 'send',
            'project_id': clean_pid,
            'chat_id': clean_chat_id,
            'chat_title': live_chat_title,
            'assistant_turn_id': asst_turn_id,
            'parent_user_turn_id': user_turn_id,
            'regenerates_turn_id': None,
            'provider': provider_id,
            'requested_model': requested_model_id,
            'reported_model': requested_model_id,
            'level': target_level,
            'instruction_version': PROJECT_BASE_INSTRUCTIONS_VERSION,
            'request_id': clean_req_id,
            'request_fingerprint': fingerprint,
            'outgoing_meta': None,
            'history_provider_updates': None,
            'new_restore_map': None,
            'pinned_record_in_work_record': bool(pinned_record_in_work_record),
            'pinned_work_record_generation': pinned_wr_generation,
            'created_at': now(),
        }
        _write_journal_atomic(state_dir, attempt_journal_path, send_attempt_payload)
        attempt_written = True

        def _refresh_send_attempt_journal(snapshot: dict[str, Any]) -> None:
            send_attempt_payload['tool_calls'] = list(snapshot.get('tool_calls') or [])
            send_attempt_payload['passage_pointers'] = list(snapshot.get('passage_pointers') or [])
            send_attempt_payload['policy_declines'] = list(snapshot.get('policy_declines') or [])
            send_attempt_payload['usage'] = snapshot.get('usage')
            send_attempt_payload['cost_usd'] = snapshot.get('cost_usd')
            send_attempt_payload['cost_basis'] = snapshot.get('cost_basis')
            if snapshot.get('reported_model'):
                send_attempt_payload['reported_model'] = str(snapshot['reported_model'])
            _write_journal_atomic(state_dir, attempt_journal_path, send_attempt_payload)

        # Step 5: Run multi-step pointer-only research + activity-rule decline tool loop (zero file locks held).
        step_cap = ToolStepCap.for_library(lib)

        def _track_active_res(
            next_res: AssistantBudgetReservation | None,
            next_prc: ResolvedRequestPricing | None,
        ) -> None:
            turn_state['current_reservation'] = next_res
            turn_state['current_pricing'] = next_prc
            turn_state['current_reservation_dispatched'] = False

        def _check_project_policy_before_round() -> None:
            latest_proj = _resolve_project(lib, clean_pid)
            if latest_proj.get('archived'):
                raise PrivateChatConflictError(
                    'This project is archived. Restore the project before continuing this chat.'
                )
            latest_policy = resolve_chat_policy_for_project(latest_proj)
            if latest_policy['forbid_all_ai']:
                forbid_err = PrivateChatConflictError(
                    str(latest_policy['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
                    code='ai_policy_forbidden',
                )
                setattr(forbid_err, 'recorded_policy', latest_policy)
                setattr(forbid_err, '_forbid_all_ai_refusal_project', latest_policy)
                raise forbid_err

        def _record_deferred_forbid_send(refusal_policy: Mapping[str, Any]) -> None:
            _record_forbid_all_ai_block_if_enabled(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                request_id=clean_req_id,
                policy=refusal_policy,
            )

        loop_outcome_kind: str | None = None
        loop_outcome: dict[str, Any] | None = None
        for item in run_research_tool_loop(
            lib,
            chat_id=clean_chat_id,
            project_id=clean_pid,
            parent_turn_id=user_turn_id,
            request_id=clean_req_id,
            budget_request_id=budget_request_id,
            provider_id=provider_id,
            requested_model_id=requested_model_id,
            level_label=level_label,
            target_level=target_level,
            system_prompt=scoped_system_prompt,
            max_output_tokens=int(model_info['default_max_output_tokens']),
            messages=list(completion_messages),
            pending_tool_calls=[],
            step_cap=step_cap,
            provider_adapter=provider_adapter,
            secret=secret,
            cfg=cfg,
            active_settings_model=active_settings_model,
            active_budget=active_budget,
            dispatch_fn=_dispatch_provider_call,
            active_req=active_req,
            is_cancelled=_is_cancelled,
            stream=stream,
            streamed_parts=streamed_parts,
            check_project_policy_before_round=_check_project_policy_before_round,
            record_forbid_all_ai_refusal=_record_deferred_forbid_send,
            extra_tools=(decline_tool,) if decline_tool is not None else (),
            outbound_policy=outbound_policy,
            initial_reservation=reservation,
            initial_pricing=pricing,
            starting_round=0,
            pinned_record_in_work_record=pinned_record_in_work_record,
            pinned_work_record_generation=pinned_wr_generation,
            on_active_reservation_change=_track_active_res,
            on_state_checkpoint=_refresh_send_attempt_journal,
        ):
            if isinstance(item, tuple) and item[0] in ('__completed__', '__ask_to_continue__'):
                loop_outcome_kind, loop_outcome = item[0], item[1]
            else:
                assert isinstance(item, dict)
                yield item

        if loop_outcome_kind == '__ask_to_continue__' and loop_outcome is not None:
            cont_state = dict(loop_outcome['continuation_state'])
            cont_state['pinned_record_in_work_record'] = pinned_record_in_work_record
            cont_state['pinned_work_record_generation'] = pinned_wr_generation
            cont_state['live_chat_title'] = live_chat_title
            cont_state['action_kind'] = 'send'
            cont_state['outbound_policy'] = dict(outbound_policy)
            cont_state['scoped_system_prompt'] = scoped_system_prompt
            cont_id = _save_pending_continuation(
                state_dir,
                chat_id=clean_chat_id,
                home_kind='project',
                project_id=clean_pid,
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                user_turn_id=user_turn_id,
                parent_turn_id=effective_parent_id,
                regenerates_turn_id=None,
                user_content=local_user_content,
                user_provider_content=prepared_text,
                user_outgoing_meta=user_outgoing_meta,
                user_restore_map=user_restore_map_compact,
                history_provider_updates=None,
                user_created_at=user_created_at,
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=str(loop_outcome.get('reported_model') or requested_model_id),
                level=target_level,
                instruction_version=PROJECT_BASE_INSTRUCTIONS_VERSION,
                state_payload=cont_state,
            )
            paused_at_step_cap = True
            if attempt_written:
                _delete_journal_file(attempt_journal_path)
                attempt_written = False
            chat_full = get_project_chat(lib, clean_pid, clean_chat_id)
            meter = assistant_budget_meter(lib)
            yield {
                'type': 'ask_to_continue',
                'request_id': clean_req_id,
                'continuation_id': cont_id,
                'decision': loop_outcome['decision'],
                'pending_continuation': chat_full.get('pending_continuation'),
                'chat': chat_full,
                'user_turn': user_turn_persisted,
                'budget': meter,
                'policy': _current_policy_snapshot(),
                'message': str(loop_outcome['decision'].get('prompt_message') or 'Tool-step limit reached.'),
            }
            return

        if loop_outcome_kind != '__completed__' or loop_outcome is None:
            raise PrivateChatError('The project chat request ended without producing a reply.')

        response = loop_outcome['response']
        settlement = loop_outcome.get('settlement')
        provider_reply_text = str(loop_outcome['provider_reply_text'])
        turn_state['recorded_declines'] = list(loop_outcome.get('policy_declines') or [])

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

        chat_full, asst_turn = _append_assistant_turn_live(
            lib,
            project_id=clean_pid,
            chat_id=clean_chat_id,
            chat_title=live_chat_title,
            parent_user_turn_id=user_turn_id,
            regenerates_turn_id=None,
            assistant_content=display_reply_text,
            assistant_provider_content=provider_reply_text,
            provider=response.provider or provider_id,
            requested_model=requested_model_id,
            reported_model=str(loop_outcome.get('reported_model') or requested_model_id),
            level=target_level,
            assistant_status='completed',
            reply_received=True,
            status_reason=None,
            finish_reason=loop_outcome.get('finish_reason'),
            request_id=clean_req_id,
            request_fingerprint=fingerprint,
            usage=loop_outcome.get('usage'),
            settlement=settlement,
            assistant_outgoing_meta=assistant_outgoing_meta,
            history_provider_updates=None,
            new_restore_map=None,
            assistant_created_at=now(),
            policy_declines=_finalized_declines(
                reply_text=provider_reply_text,
                reply_received=True,
            ),
            pinned_record_in_work_record=pinned_record_in_work_record,
            pinned_work_record_generation=pinned_wr_generation,
            assistant_turn_id=asst_turn_id,
            attempt_journal_path=attempt_journal_path if attempt_written else None,
            tool_calls=list(loop_outcome.get('tool_calls') or []) or None,
            passage_pointers=list(loop_outcome.get('passage_pointers') or []) or None,
            suggested_selections=list(loop_outcome.get('suggested_selections') or []) or None,
            citation_drafts=list(loop_outcome.get('citation_drafts') or []) or None,
            cost_usd_override=loop_outcome.get('cost_usd'),
            cost_basis_override=loop_outcome.get('cost_basis'),
        )
        terminal_turn_committed = True
        meter = assistant_budget_meter(lib)
        yield {
            'type': 'done',
            'replayed': False,
            'request_id': clean_req_id,
            'chat': chat_full,
            'user_turn': user_turn_persisted,
            'assistant_turn': asst_turn,
            'budget': meter,
            'policy': _current_policy_snapshot(),
            'settlement': settlement.to_dict() if settlement is not None else None,
        }

    except ChatRequestCancelledError as exc:
        acc_declines = getattr(exc, 'accumulated_declines', None)
        if acc_declines:
            turn_state['recorded_declines'] = list(acc_declines)
        was_dispatched = bool(exc.dispatched or active_req.dispatched)
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        open_res_dispatched = bool(turn_state.get('current_reservation_dispatched'))
        if open_res is not None and open_pricing is not None:
            if not open_res_dispatched:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='release',
                    cost_basis='released_pre_dispatch',
                    note='Stopped by user before sending to provider.',
                )
            elif isinstance(exc.usage, TokenUsage) and exc.usage.complete:
                turn_state['usages'].append(exc.usage)
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='settle',
                    usage=exc.usage,
                )
            else:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='uncertain',
                    cost_basis='uncertain_error',
                    note='Stopped by user during generation; conservative reservation retained.',
                )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
        combined_usage = _combine_token_usage(turn_state['usages'])
        settlement = (
            _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
            if turn_state['settlements']
            else getattr(exc, 'last_settlement', None)
        )
        if user_turn_persisted is not None:
            raw_partial = (exc.partial_text or ''.join(streamed_parts)) if was_dispatched else ''
            reply_received = bool(raw_partial.strip())
            partial_provider = raw_partial if reply_received else ''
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
            if not was_dispatched:
                reason_text = 'Stopped by user before the request was sent to the provider.'
            elif reply_received:
                reason_text = 'Stopped by user during generation (partial reply received).'
            else:
                reason_text = 'Stopped by user before a reply arrived.'
            acc_tools = getattr(exc, 'accumulated_tool_calls', None)
            acc_ptrs = getattr(exc, 'accumulated_pointers', None)
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None)
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None)
            acc_usage = getattr(exc, 'accumulated_usage', None)
            usage_dict = (
                acc_usage.to_dict()
                if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0
                else (
                    combined_usage.to_dict()
                    if combined_usage is not None
                    else (exc.usage.to_dict() if isinstance(exc.usage, TokenUsage) else None)
                )
            )
            chat_full, asst_turn = _append_assistant_turn_live(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                chat_title=live_chat_title,
                parent_user_turn_id=user_turn_id,
                regenerates_turn_id=None,
                assistant_content=display_partial,
                assistant_provider_content=partial_provider,
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=exc.reported_model or requested_model_id,
                level=target_level,
                assistant_status='stopped',
                reply_received=reply_received,
                status_reason=reason_text,
                finish_reason='cancelled',
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                usage=usage_dict,
                settlement=settlement,
                assistant_outgoing_meta=asst_og_meta,
                history_provider_updates=None,
                new_restore_map=None,
                assistant_created_at=now(),
                policy_declines=_finalized_declines(
                    reply_text=partial_provider,
                    reply_received=reply_received,
                ),
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_wr_generation,
                assistant_turn_id=asst_turn_id,
                attempt_journal_path=attempt_journal_path if attempt_written else None,
                tool_calls=list(acc_tools) if acc_tools else None,
                passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                suggested_selections=list(acc_suggs) if acc_suggs else None,
                citation_drafts=list(acc_drafts) if acc_drafts else None,
                cost_usd_override=getattr(exc, 'accumulated_cost_usd', None),
                cost_basis_override=getattr(exc, 'accumulated_cost_basis', None),
            )
            terminal_turn_committed = True
            if not was_dispatched:
                honest_note = 'Stopped before sending to the provider. The budget reservation was released.'
            elif settlement is not None and settlement.cost_basis == 'actual':
                honest_note = 'Stopped early. Budget settled to provider-reported usage.'
            else:
                honest_note = 'Stopped early. Because the request had already been sent, the conservative budget reservation was retained.'
            yield {
                'type': 'stopped',
                'dispatched': was_dispatched,
                'request_id': clean_req_id,
                'message': honest_note,
                'chat': chat_full,
                'user_turn': user_turn_persisted,
                'assistant_turn': asst_turn,
                'budget': assistant_budget_meter(lib),
                'policy': _current_policy_snapshot(),
                'settlement': settlement.to_dict() if settlement is not None else None,
            }
        else:
            yield _stopped_pre_dispatch_event(settlement)

    except PrivateChatConflictError as exc:
        acc_declines = getattr(exc, 'accumulated_declines', None)
        if acc_declines:
            turn_state['recorded_declines'] = list(acc_declines)
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        if open_res is not None and open_pricing is not None:
            s_fin = _finalize_reservation_once(
                active_req,
                active_budget,
                open_res,
                open_pricing,
                action='release',
                cost_basis='released_pre_dispatch',
                note=str(exc),
            )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
        if getattr(exc, '_log_forbid_refusal', False):
            latest_pol = getattr(exc, 'recorded_policy', None) or _current_policy_snapshot()
            _record_forbid_all_ai_block_if_enabled(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                request_id=clean_req_id,
                policy=latest_pol,
            )
        if user_turn_persisted is not None and not terminal_turn_committed:
            combined_usage = _combine_token_usage(turn_state['usages'])
            settlement = (
                _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
                if turn_state['settlements']
                else getattr(exc, 'last_settlement', None)
            )
            acc_tools = getattr(exc, 'accumulated_tool_calls', None)
            acc_ptrs = getattr(exc, 'accumulated_pointers', None)
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None)
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None)
            acc_usage = getattr(exc, 'accumulated_usage', None)
            usage_dict = (
                acc_usage.to_dict()
                if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0
                else (combined_usage.to_dict() if combined_usage is not None else None)
            )
            chat_full, asst_turn = _append_assistant_turn_live(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                chat_title=live_chat_title,
                parent_user_turn_id=user_turn_id,
                regenerates_turn_id=None,
                assistant_content='',
                assistant_provider_content='',
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=requested_model_id,
                level=target_level,
                assistant_status='failed',
                reply_received=False,
                status_reason=str(exc),
                finish_reason=exc.code,
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                usage=usage_dict,
                settlement=settlement,
                assistant_outgoing_meta=None,
                history_provider_updates=None,
                new_restore_map=None,
                assistant_created_at=now(),
                policy_declines=_finalized_declines(
                    reply_text='',
                    reply_received=False,
                ),
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_wr_generation,
                assistant_turn_id=asst_turn_id,
                attempt_journal_path=attempt_journal_path if attempt_written else None,
                tool_calls=list(acc_tools) if acc_tools else None,
                passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                suggested_selections=list(acc_suggs) if acc_suggs else None,
                citation_drafts=list(acc_drafts) if acc_drafts else None,
                cost_usd_override=getattr(exc, 'accumulated_cost_usd', None),
                cost_basis_override=getattr(exc, 'accumulated_cost_basis', None),
            )
            terminal_turn_committed = True
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', user_turn_persisted)
            setattr(exc, 'recorded_assistant_turn', asst_turn)
        if getattr(exc, 'recorded_policy', None) is None:
            setattr(exc, 'recorded_policy', _current_policy_snapshot())
        raise

    except (AssistantBudgetExceededError, AssistantDisabledError, PaidRequestsDisabledError, PolicyStateError) as exc:
        acc_declines = getattr(exc, 'accumulated_declines', None)
        if acc_declines:
            turn_state['recorded_declines'] = list(acc_declines)
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        if open_res is not None and open_pricing is not None:
            s_fin = _finalize_reservation_once(
                active_req,
                active_budget,
                open_res,
                open_pricing,
                action='release',
                cost_basis='released_pre_dispatch',
                note=str(exc),
            )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
        resumable_state = (
            getattr(exc, 'resumable_continuation_state', None)
            if isinstance(exc, AssistantBudgetExceededError)
            else None
        )
        if user_turn_persisted is not None and isinstance(resumable_state, Mapping):
            cont_state = dict(resumable_state)
            cont_state['pinned_record_in_work_record'] = pinned_record_in_work_record
            cont_state['pinned_work_record_generation'] = pinned_wr_generation
            cont_state['live_chat_title'] = live_chat_title
            cont_state['action_kind'] = 'send'
            cont_state['outbound_policy'] = dict(outbound_policy)
            cont_state['scoped_system_prompt'] = scoped_system_prompt
            _save_pending_continuation(
                state_dir,
                chat_id=clean_chat_id,
                home_kind='project',
                project_id=clean_pid,
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                user_turn_id=user_turn_id,
                parent_turn_id=effective_parent_id,
                regenerates_turn_id=None,
                user_content=local_user_content,
                user_provider_content=prepared_text,
                user_outgoing_meta=user_outgoing_meta,
                user_restore_map=user_restore_map_compact,
                history_provider_updates=None,
                user_created_at=user_created_at,
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=str(cont_state.get('reported_model') or requested_model_id),
                level=target_level,
                instruction_version=PROJECT_BASE_INSTRUCTIONS_VERSION,
                state_payload=cont_state,
            )
            paused_at_step_cap = True
            if attempt_written:
                _delete_journal_file(attempt_journal_path)
                attempt_written = False
            chat_full = get_project_chat(lib, clean_pid, clean_chat_id)
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', user_turn_persisted)
            setattr(exc, 'pending_continuation', chat_full.get('pending_continuation'))
            setattr(exc, 'recorded_policy', _current_policy_snapshot())
            raise
        if user_turn_persisted is not None and not terminal_turn_committed:
            combined_usage = _combine_token_usage(turn_state['usages'])
            settlement = (
                _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
                if turn_state['settlements']
                else getattr(exc, 'last_settlement', None)
            )
            acc_tools = getattr(exc, 'accumulated_tool_calls', None)
            acc_ptrs = getattr(exc, 'accumulated_pointers', None)
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None)
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None)
            acc_usage = getattr(exc, 'accumulated_usage', None)
            usage_dict = (
                acc_usage.to_dict()
                if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0
                else (combined_usage.to_dict() if combined_usage is not None else None)
            )
            reason_msg = getattr(exc, 'user_message', str(exc))
            err_code = getattr(exc, 'code', None) or type(exc).__name__.lower()
            chat_full, asst_turn = _append_assistant_turn_live(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                chat_title=live_chat_title,
                parent_user_turn_id=user_turn_id,
                regenerates_turn_id=None,
                assistant_content='',
                assistant_provider_content='',
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=requested_model_id,
                level=target_level,
                assistant_status='failed',
                reply_received=False,
                status_reason=str(reason_msg),
                finish_reason=str(err_code),
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                usage=usage_dict,
                settlement=settlement,
                assistant_outgoing_meta=None,
                history_provider_updates=None,
                new_restore_map=None,
                assistant_created_at=now(),
                policy_declines=_finalized_declines(
                    reply_text='',
                    reply_received=False,
                ),
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_wr_generation,
                assistant_turn_id=asst_turn_id,
                attempt_journal_path=attempt_journal_path if attempt_written else None,
                tool_calls=list(acc_tools) if acc_tools else None,
                passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                suggested_selections=list(acc_suggs) if acc_suggs else None,
                citation_drafts=list(acc_drafts) if acc_drafts else None,
                cost_usd_override=getattr(exc, 'accumulated_cost_usd', None),
                cost_basis_override=getattr(exc, 'accumulated_cost_basis', None),
            )
            terminal_turn_committed = True
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', user_turn_persisted)
            setattr(exc, 'recorded_assistant_turn', asst_turn)
            setattr(exc, 'recorded_policy', _current_policy_snapshot())
        raise

    except ProviderError as exc:
        acc_declines = getattr(exc, 'accumulated_declines', None)
        if acc_declines:
            turn_state['recorded_declines'] = list(acc_declines)
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        if open_res is not None and open_pricing is not None:
            confirmed_free, basis = _is_confirmed_non_billed_provider_error(exc)
            if confirmed_free:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='release',
                    cost_basis=basis,
                    note=str(exc),
                )
            elif (
                isinstance(exc.usage, TokenUsage)
                and exc.usage.complete
                and not exc.uncertain_cost
            ):
                turn_state['usages'].append(exc.usage)
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='settle',
                    usage=exc.usage,
                )
            else:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='uncertain',
                    cost_basis=basis,
                    note=str(exc),
                )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
        combined_usage = _combine_token_usage(turn_state['usages'])
        settlement = (
            _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
            if turn_state['settlements']
            else getattr(exc, 'last_settlement', None)
        )
        if user_turn_persisted is not None:
            raw_partial = ''.join(streamed_parts)
            reply_received = bool(raw_partial.strip())
            partial_provider = raw_partial if reply_received else ''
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
            acc_tools = getattr(exc, 'accumulated_tool_calls', None)
            acc_ptrs = getattr(exc, 'accumulated_pointers', None)
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None)
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None)
            acc_usage = getattr(exc, 'accumulated_usage', None)
            usage_dict = (
                acc_usage.to_dict()
                if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0
                else (
                    combined_usage.to_dict()
                    if combined_usage is not None
                    else (exc.usage.to_dict() if isinstance(exc.usage, TokenUsage) else None)
                )
            )
            chat_full, asst_turn = _append_assistant_turn_live(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                chat_title=live_chat_title,
                parent_user_turn_id=user_turn_id,
                regenerates_turn_id=None,
                assistant_content=display_partial,
                assistant_provider_content=partial_provider,
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=requested_model_id,
                level=target_level,
                assistant_status='failed',
                reply_received=reply_received,
                status_reason=exc.user_message,
                finish_reason=exc.code,
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                usage=usage_dict,
                settlement=settlement,
                assistant_outgoing_meta=asst_og_meta,
                history_provider_updates=None,
                new_restore_map=None,
                assistant_created_at=now(),
                policy_declines=_finalized_declines(
                    reply_text=partial_provider,
                    reply_received=reply_received,
                ),
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_wr_generation,
                assistant_turn_id=asst_turn_id,
                attempt_journal_path=attempt_journal_path if attempt_written else None,
                tool_calls=list(acc_tools) if acc_tools else None,
                passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                suggested_selections=list(acc_suggs) if acc_suggs else None,
                citation_drafts=list(acc_drafts) if acc_drafts else None,
                cost_usd_override=getattr(exc, 'accumulated_cost_usd', None),
                cost_basis_override=getattr(exc, 'accumulated_cost_basis', None),
            )
            terminal_turn_committed = True
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', user_turn_persisted)
            setattr(exc, 'recorded_assistant_turn', asst_turn)
            setattr(exc, 'recorded_policy', _current_policy_snapshot())
        raise

    except BaseException as exc:
        if terminal_turn_committed or paused_at_step_cap:
            if attempt_written:
                _delete_journal_file(attempt_journal_path)
            raise
        acc_declines = getattr(exc, 'accumulated_declines', None)
        if acc_declines:
            turn_state['recorded_declines'] = list(acc_declines)
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        open_res_dispatched = bool(turn_state.get('current_reservation_dispatched'))
        if open_res is not None and open_pricing is not None:
            if not open_res_dispatched:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='release',
                    cost_basis='released_pre_dispatch',
                    note=f'Interrupted before dispatch ({type(exc).__name__}); reservation released.',
                )
            else:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='uncertain',
                    cost_basis='uncertain_error',
                    note=f'Interrupted ({type(exc).__name__}); conservative reservation retained.',
                )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
        if getattr(exc, 'work_record_committed', False):
            if attempt_written:
                _delete_journal_file(attempt_journal_path)
            raise
        combined_usage = _combine_token_usage(turn_state['usages'])
        settlement = (
            _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
            if turn_state['settlements']
            else getattr(exc, 'last_settlement', None)
        )
        if user_turn_persisted is not None:
            raw_partial = ''.join(streamed_parts)
            reply_received = bool(raw_partial.strip())
            partial_provider = raw_partial if reply_received else ''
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
            interrupt_reason = (
                'Request interrupted before the reply finished (partial reply saved).'
                if reply_received
                else 'Request interrupted before a reply arrived.'
            )
            acc_tools = getattr(exc, 'accumulated_tool_calls', None)
            acc_ptrs = getattr(exc, 'accumulated_pointers', None)
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None)
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None)
            acc_usage = getattr(exc, 'accumulated_usage', None)
            usage_dict = (
                acc_usage.to_dict()
                if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0
                else (combined_usage.to_dict() if combined_usage is not None else None)
            )
            try:
                chat_full, asst_turn = _append_assistant_turn_live(
                    lib,
                    project_id=clean_pid,
                    chat_id=clean_chat_id,
                    chat_title=live_chat_title,
                    parent_user_turn_id=user_turn_id,
                    regenerates_turn_id=None,
                    assistant_content=display_partial,
                    assistant_provider_content=partial_provider,
                    provider=provider_id,
                    requested_model=requested_model_id,
                    reported_model=requested_model_id,
                    level=target_level,
                    assistant_status='interrupted',
                    reply_received=reply_received,
                    status_reason=interrupt_reason,
                    finish_reason='interrupted',
                    request_id=clean_req_id,
                    request_fingerprint=fingerprint,
                    usage=usage_dict,
                    settlement=settlement,
                    assistant_outgoing_meta=asst_og_meta,
                    history_provider_updates=None,
                    new_restore_map=None,
                    assistant_created_at=now(),
                    policy_declines=_finalized_declines(
                        reply_text=partial_provider,
                        reply_received=reply_received,
                    ),
                    pinned_record_in_work_record=pinned_record_in_work_record,
                    pinned_work_record_generation=pinned_wr_generation,
                    assistant_turn_id=asst_turn_id,
                    attempt_journal_path=attempt_journal_path if attempt_written else None,
                    tool_calls=list(acc_tools) if acc_tools else None,
                    passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                    suggested_selections=list(acc_suggs) if acc_suggs else None,
                    citation_drafts=list(acc_drafts) if acc_drafts else None,
                    cost_usd_override=getattr(exc, 'accumulated_cost_usd', None),
                    cost_basis_override=getattr(exc, 'accumulated_cost_basis', None),
                )
                terminal_turn_committed = True
                setattr(exc, 'recorded_chat', chat_full)
                setattr(exc, 'recorded_user_turn', user_turn_persisted)
                setattr(exc, 'recorded_assistant_turn', asst_turn)
                setattr(exc, 'recorded_policy', _current_policy_snapshot())
            except Exception:
                pass
        raise

    finally:
        if attempt_written and (terminal_turn_committed or paused_at_step_cap or not active_req.dispatched):
            _delete_journal_file(attempt_journal_path)
        _unregister_active_request(active_req)


def send_project_chat_message(
    lib: Any,
    project_id: str,
    chat_id: str,
    message: str,
    *,
    level: str | None = None,
    parent_turn_id: str | None = None,
    replaces_turn_id: str | None = None,
    outgoing_decision: str | None = None,
    match_decisions: Mapping[str, str] | None = None,
    request_id: str | None = None,
    keychain: KeychainBackend | None = None,
    adapter: ProviderAdapter | None = None,
    budget: AssistantBudget | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Run one project chat send or Edit-and-resend all-at-once and return the structured response."""
    final_event: dict[str, Any] | None = None
    for event in stream_project_chat_message(
        lib,
        project_id,
        chat_id,
        message,
        level=level,
        parent_turn_id=parent_turn_id,
        replaces_turn_id=replaces_turn_id,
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
        if ev_type in ('outgoing_check_required', 'ask_to_continue', 'done', 'stopped', 'error'):
            final_event = event
    if final_event is None:
        raise PrivateChatError('The project chat request ended without producing a result.')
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
            'policy': final_event.get('policy'),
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
            'user_turn': final_event.get('user_turn'),
            'assistant_turn': None,
            'budget': final_event['budget'],
            'policy': final_event.get('policy'),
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
            'policy': final_event.get('policy'),
            'settlement': final_event['settlement'],
            'message': final_event['message'],
        }
    if final_event['type'] == 'error':
        return {
            'status': 'failed',
            'allow_send_anyway': False,
            'outgoing_check': None,
            'pending_continuation': None,
            'request_id': final_event.get('request_id') or request_id or '',
            'chat': final_event.get('chat'),
            'user_turn': final_event.get('user_turn'),
            'assistant_turn': final_event.get('assistant_turn'),
            'budget': final_event.get('budget'),
            'policy': final_event.get('policy'),
            'settlement': None,
            'message': str(final_event.get('error') or 'The assistant request failed.'),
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
        'policy': final_event.get('policy'),
        'settlement': final_event['settlement'],
        'message': 'Assistant replied.',
    }



def stream_project_chat_regenerate(
    lib: Any,
    project_id: str,
    chat_id: str,
    turn_id: str,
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
    """Regenerate an assistant reply (or retry an unanswered author prompt), keeping every earlier response."""
    from ..outgoing_check import (
        OutgoingCheckBypassProhibitedError,
        OutgoingCheckError,
        apply_outgoing_decisions,
        check_outgoing_text,
    )
    from ..work_records import preflight_project_activity

    project = _resolve_project(lib, project_id)
    clean_pid = str(project['id'])
    clean_chat_id = validate_chat_id(chat_id)
    clean_turn_id = validate_turn_id(turn_id, 'target turn')
    clean_req_id = validate_request_id(request_id) if request_id is not None else uid('chat_req')
    normalized_decision, normalized_match_decisions = _normalize_outgoing_decision_inputs(
        outgoing_decision,
        match_decisions,
    )

    if project.get('archived'):
        raise PrivateChatConflictError(
            'This project is archived. Restore the project before regenerating replies.'
        )
    state_dir = Path(lib.state)
    reconcile_project_chat_journal(lib, clean_pid)
    _assert_project_chat_exists(lib, clean_pid, clean_chat_id)
    policy = resolve_chat_policy_for_project(project)
    if policy['forbid_all_ai']:
        _record_forbid_all_ai_block_if_enabled(
            lib,
            project_id=clean_pid,
            chat_id=clean_chat_id,
            request_id=clean_req_id,
            policy=policy,
        )
        forbid_err = PrivateChatConflictError(
            str(policy['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
            code='ai_policy_forbidden',
        )
        setattr(forbid_err, 'recorded_policy', policy)
        raise forbid_err

    active_req = _register_active_request(
        clean_chat_id,
        clean_req_id,
        project_id=clean_pid,
        state_dir=state_dir,
    )
    if cancel_event is not None and cancel_event.is_set():
        active_req.cancel()

    def _is_cancelled() -> bool:
        return active_req.cancel_event.is_set() or (cancel_event is not None and cancel_event.is_set())

    def _current_policy_snapshot() -> dict[str, Any]:
        try:
            return resolve_chat_policy_for_project(_resolve_project(lib, clean_pid))
        except Exception:
            return policy

    target_user_turn_dict: dict[str, Any] | None = None

    def _stopped_pre_dispatch_event(
        settlement_obj: AssistantBudgetSettlement | None = None,
    ) -> dict[str, Any]:
        return {
            'type': 'stopped',
            'dispatched': False,
            'request_id': clean_req_id,
            'message': 'Stopped before sending. Nothing was sent, recorded, or charged.',
            'chat': get_project_chat(lib, clean_pid, clean_chat_id),
            'user_turn': target_user_turn_dict,
            'assistant_turn': None,
            'budget': assistant_budget_meter(lib),
            'policy': _current_policy_snapshot(),
            'settlement': settlement_obj.to_dict() if settlement_obj is not None else None,
        }

    active_budget = budget if budget is not None else AssistantBudget(state_dir)
    outbound_policy: dict[str, Any] = dict(policy)
    turn_state: dict[str, Any] = {
        'current_reservation': None,
        'current_pricing': None,
        'current_reservation_dispatched': False,
        'settlements': [],
        'usages': [],
        'recorded_declines': [],
    }

    def _finalized_declines(*, reply_text: str, reply_received: bool) -> list[dict[str, Any]] | None:
        if not turn_state['recorded_declines']:
            return None
        return finalize_decline_syllabus_quoting(
            turn_state['recorded_declines'],
            reply_text=reply_text,
            reply_received=reply_received,
            syllabus_statement=str(outbound_policy.get('syllabus_ai_statement') or ''),
        )

    streamed_parts: list[str] = []
    live_chat_title = DEFAULT_PROJECT_CHAT_TITLE
    provider_id = 'openai'
    requested_model_id = ''
    level_label = 'Everyday'
    target_level: ChatLevel = 'everyday'
    target_user_turn_id = ''
    regenerates_turn_id: str | None = None
    fingerprint = ''
    conversation_restore: dict[str, str | None] = {}
    history_provider_updates: dict[str, str] = {}
    new_restore_compact: dict[str, str] = {}
    outgoing_events_to_record: list[dict[str, Any]] = []
    regen_outgoing_meta: dict[str, Any] | None = None
    pinned_record_in_work_record: bool | None = None
    pinned_wr_generation: int | None = None
    asst_turn_id = uid('turn')
    attempt_journal_path = _journal_attempt_path(state_dir, clean_pid, clean_chat_id, clean_req_id)
    attempt_written = False
    terminal_turn_committed = False
    paused_at_step_cap = False

    try:
        chat_meta, all_turns, row_by_id, next_placeholder_num, conversation_restore = _load_project_chat_tree(
            lib, clean_pid, clean_chat_id
        )
        live_chat_title = str(chat_meta['title'])
        raw_cfg = read_assistant_config(state_dir)
        provider_id = str(raw_cfg['provider'])
        target_level = (
            validate_chat_level(level, cfg=raw_cfg)
            if level is not None and str(level).strip()
            else validate_chat_level(chat_meta['level'], cfg=raw_cfg)
        )

        target_row = row_by_id.get(clean_turn_id)
        if target_row is None:
            raise PrivateChatError('That turn was not found in this project chat.')

        if str(target_row['role']) == 'assistant':
            raw_parent = target_row['parent_turn_id']
            if not isinstance(raw_parent, str) or not raw_parent or raw_parent not in row_by_id:
                raise PrivateChatError('Cannot regenerate an assistant reply without a recorded parent prompt.')
            user_row = row_by_id[raw_parent]
            if str(user_row['role']) != 'user':
                raise PrivateChatError('Cannot regenerate an assistant reply whose parent is not an author prompt.')
            target_user_turn_id = str(user_row['id'])
            regenerates_turn_id = clean_turn_id
        else:
            user_row = target_row
            target_user_turn_id = str(user_row['id'])
            existing_replies = [
                t for t in all_turns
                if t['role'] == 'assistant' and t.get('parent_turn_id') == target_user_turn_id
            ]
            regenerates_turn_id = str(existing_replies[-1]['id']) if existing_replies else None

        target_user_turn_dict = _serialize_project_turn_row(user_row, lib=lib)
        user_parent_raw = user_row['parent_turn_id']
        user_parent_id = str(user_parent_raw) if isinstance(user_parent_raw, str) and user_parent_raw else None

        if project.get('work_record_enabled'):
            _validate_recorded_ancestry(
                row_by_id,
                parent_turn_id=user_parent_id,
                regenerates_turn_id=regenerates_turn_id,
                target_user_turn_id=target_user_turn_id,
            )
            pinned_record_in_work_record = True
        else:
            pinned_record_in_work_record = False

        fingerprint = _project_request_fingerprint(
            kind='regenerate',
            project_id=clean_pid,
            chat_id=clean_chat_id,
            level=target_level,
            parent_turn_id=target_user_turn_id,
            target_turn_id=clean_turn_id,
            outgoing_decision=normalized_decision,
            match_decisions=normalized_match_decisions,
        )

        _replayed_user, replayed_asst = _lookup_project_request_turns(lib, clean_chat_id, clean_req_id, fingerprint)
        pending_cont_conn = _open_chat_db_ro(state_dir)
        pending_cont_view: dict[str, Any] | None = None
        pending_cont_row: sqlite3.Row | None = None
        if pending_cont_conn is not None:
            with pending_cont_conn:
                pending_cont_view, pending_cont_row = _load_pending_continuation_ro(
                    lib,
                    pending_cont_conn,
                    clean_chat_id,
                    home_kind='project',
                    project_id=clean_pid,
                )
        if replayed_asst is not None:
            meter = assistant_budget_meter(lib)
            chat_now = get_project_chat(lib, clean_pid, clean_chat_id)
            if replayed_asst.get('status') == 'stopped':
                yield {
                    'type': 'stopped',
                    'dispatched': True,
                    'replayed': True,
                    'request_id': clean_req_id,
                    'message': 'Stopped early. Budget settlement was already recorded for this request.',
                    'chat': chat_now,
                    'user_turn': target_user_turn_dict,
                    'assistant_turn': replayed_asst,
                    'budget': meter,
                    'policy': _current_policy_snapshot(),
                    'settlement': None,
                }
                return
            if replayed_asst.get('status') in ('failed', 'interrupted'):
                yield {
                    'type': 'error',
                    'status_code': 502,
                    'code': 'request_failed',
                    'error': str(replayed_asst.get('status_reason') or 'The earlier regenerate request did not receive a reply.'),
                    'replayed': True,
                    'request_id': clean_req_id,
                    'chat': chat_now,
                    'user_turn': target_user_turn_dict,
                    'assistant_turn': replayed_asst,
                    'budget': meter,
                    'policy': _current_policy_snapshot(),
                }
                return
            yield {
                'type': 'done',
                'replayed': True,
                'request_id': clean_req_id,
                'chat': chat_now,
                'user_turn': target_user_turn_dict,
                'assistant_turn': replayed_asst,
                'budget': meter,
                'policy': _current_policy_snapshot(),
                'settlement': None,
            }
            return

        if pending_cont_row is not None:
            if (
                pending_cont_view is not None
                and str(pending_cont_row['request_id']) == clean_req_id
                and str(pending_cont_row['request_fingerprint']) == fingerprint
            ):
                chat_now = get_project_chat(lib, clean_pid, clean_chat_id)
                yield {
                    'type': 'ask_to_continue',
                    'replayed': True,
                    'request_id': clean_req_id,
                    'continuation_id': str(pending_cont_row['id']),
                    'decision': pending_cont_view['decision'],
                    'pending_continuation': pending_cont_view,
                    'chat': chat_now,
                    'user_turn': target_user_turn_dict,
                    'budget': assistant_budget_meter(lib),
                    'message': str(pending_cont_view['decision'].get('prompt_message') or 'Tool-step limit reached.'),
                }
                return
            raise PrivateChatConflictError(
                'This project chat is paused at the tool-step limit. Choose Continue, Answer with what you have, '
                'or Stop before regenerating.',
                code='continuation_pending',
            )

        prior_ledger_outcome, next_attempt = _inspect_prior_ledger_request(state_dir, clean_req_id)
        budget_request_id = clean_req_id
        if prior_ledger_outcome == 'released':
            budget_request_id = f'{_retry_ledger_prefix(clean_req_id)}{next_attempt}'
        elif prior_ledger_outcome == 'uncertain':
            raise PrivateChatConflictError(
                'The previous regenerate attempt did not finish and retained its conservative '
                'budget reservation. Try again to start a new attempt.',
                code='previous_attempt_uncertain',
            )

        preflight_project_activity(
            lib,
            clean_pid,
            actor=Actor.user(),
            producer='reading_room_ui',
            require_enabled=False,
            return_disabled=True,
        )

        history_entries = _ancestor_provider_history(row_by_id, user_parent_id)
        prompt_provider_text = str(user_row['provider_content'])
        if _is_cancelled():
            yield _stopped_pre_dispatch_event()
            return

        policy = resolve_chat_policy_for_project(_resolve_project(lib, clean_pid))
        if policy['forbid_all_ai']:
            _record_forbid_all_ai_block_if_enabled(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                request_id=clean_req_id,
                policy=policy,
            )
            forbid_err = PrivateChatConflictError(
                str(policy['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
                code='ai_policy_forbidden',
            )
            setattr(forbid_err, 'recorded_policy', policy)
            raise forbid_err
        expected_policy_fp = policy_instruction_fingerprint(policy)
        outbound_policy = dict(policy)

        yield {
            'type': 'status',
            'stage': 'checking',
            'message': 'Re-checking prompt, conversation history, and scope policy text against indexed Local only sources…',
            'request_id': clean_req_id,
        }

        all_to_check: list[tuple[int, str, ChatMessage]] = [
            (idx, tid, msg) for idx, (tid, msg) in enumerate(history_entries)
        ]
        prompt_idx = len(all_to_check)
        all_to_check.append((prompt_idx, target_user_turn_id, ChatMessage(role='user', content=prompt_provider_text)))

        checks_with_matches: list[tuple[int, str, ChatMessage, dict[str, Any]]] = []
        last_coverage: dict[str, Any] = {}
        last_check_id = ''
        for idx, tid, msg in all_to_check:
            if _is_cancelled():
                yield _stopped_pre_dispatch_event()
                return
            chk = check_outgoing_text(
                lib,
                text=msg.content,
                input_kind='chat_message',
                project_id=None,
                record_events=False,
                producer='reading_room_ui',
            )
            last_coverage = chk['coverage']
            last_check_id = chk['check_id']
            if chk['coverage'].get('incomplete') or chk['truncated']:
                raise OutgoingCheckError(
                    'This outgoing-text check hit a safety limit while re-checking conversation history.'
                )
            if chk['match_count'] > 0:
                checks_with_matches.append((idx, tid, msg, chk))

        policy_checks: list[tuple[str, str, str, dict[str, Any]]] = []
        for field_key, prefix, loc_label in (
            ('scope_title', 'pol_proj_', 'Project title'),
            ('course_title', 'pol_course_', 'Course title'),
            ('syllabus_ai_statement', 'pol_syl_', 'Course syllabus AI statement'),
            ('project_ai_policy_text', 'pol_note_', 'Project AI policy note'),
        ):
            raw_pol_text = str(policy.get(field_key) or '').strip()
            if not raw_pol_text:
                continue
            if _is_cancelled():
                yield _stopped_pre_dispatch_event()
                return
            p_check = check_outgoing_text(
                lib,
                text=raw_pol_text,
                input_kind='chat_message',
                project_id=None,
                record_events=False,
                producer='reading_room_ui',
            )
            last_coverage = p_check['coverage']
            last_check_id = p_check['check_id']
            if p_check['coverage'].get('incomplete') or p_check['truncated']:
                raise OutgoingCheckError(
                    f'This outgoing-text check hit a safety limit while checking the {loc_label.lower()}. '
                    'Shorten the policy text before regenerating.'
                )
            if p_check['match_count'] > 0:
                policy_checks.append((field_key, prefix, loc_label, p_check))

        outbound_msgs: list[ChatMessage] = [msg for _idx, _tid, msg in all_to_check]
        if checks_with_matches or policy_checks:
            combined_matches: list[dict[str, Any]] = []
            prefix_map: dict[int, str] = {}
            matching_checks_for_log: list[dict[str, Any]] = []
            for idx, _tid, _msg, chk in checks_with_matches:
                matching_checks_for_log.append(chk)
                prefix = f'regen_{idx}_'
                prefix_map[idx] = prefix
                for m in chk['matches']:
                    cloned = dict(m)
                    cloned['match_id'] = f'{prefix}{m["match_id"]}'
                    if isinstance(m.get('span'), Mapping):
                        cloned_span = dict(m['span'])
                        cloned_span['draft_location'] = (
                            'Selected prompt' if idx == prompt_idx else f'Earlier turn {idx + 1}'
                        )
                        cloned['span'] = cloned_span
                    combined_matches.append(cloned)
            for _field_key, prefix, loc_label, p_check in policy_checks:
                matching_checks_for_log.append(p_check)
                for m in p_check['matches']:
                    cloned = dict(m)
                    cloned['match_id'] = f'{prefix}{m["match_id"]}'
                    if isinstance(m.get('span'), Mapping):
                        cloned_span = dict(m['span'])
                        cloned_span['draft_location'] = loc_label
                        cloned['span'] = cloned_span
                    combined_matches.append(cloned)

            if normalized_decision is None and not normalized_match_decisions:
                if project.get('work_record_enabled'):
                    _record_match_found_events(
                        lib,
                        clean_pid,
                        matching_checks_for_log,
                        request_id=clean_req_id,
                    )
                yield {
                    'type': 'outgoing_check_required',
                    'allow_send_anyway': False,
                    'outgoing_check': _outgoing_prompt_payload_from_matches(
                        check_id=last_check_id,
                        matches=combined_matches,
                        coverage=last_coverage,
                    ),
                    'policy': _current_policy_snapshot(),
                    'request_id': clean_req_id,
                }
                return

            if normalized_match_decisions is not None:
                valid_ids = {str(m['match_id']) for m in combined_matches}
                unknown_ids = sorted(set(normalized_match_decisions.keys()) - valid_ids)
                if unknown_ids:
                    raise OutgoingCheckError(
                        f"Unknown match_id(s) in match_decisions: {', '.join(unknown_ids)}."
                    )
                if normalized_decision is None:
                    missing_ids = [
                        str(m['match_id'])
                        for m in combined_matches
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
            for idx, tid, msg, chk in checks_with_matches:
                prefix = prefix_map[idx]
                scoped: dict[str, str] | None = None
                if normalized_match_decisions is not None:
                    scoped = {
                        k[len(prefix):]: v
                        for k, v in normalized_match_decisions.items()
                        if k.startswith(prefix)
                    } or None
                applied = apply_outgoing_decisions(
                    chk['extracted_text'],
                    chk['matches'],
                    check_id=chk['check_id'],
                    decision=normalized_decision,
                    match_decisions=scoped,
                    min_placeholder_number=cursor_placeholder,
                )
                if applied['action_required'] or applied['prepared_text'] is None:
                    raise OutgoingCheckBypassProhibitedError(
                        'Every matched Local only span must be either withheld or removed before regenerating.'
                    )
                outgoing_events_to_record.extend(
                    _build_outgoing_events_from_applied(
                        check_id=chk['check_id'],
                        matches=chk['matches'],
                        applied=applied,
                    )
                )
                sanitized = str(applied['prepared_text']).strip()
                if not sanitized:
                    if idx == prompt_idx:
                        raise PrivateChatError(
                            'Removing the matched Local only text left nothing in that prompt to regenerate. '
                            'Use Edit and resend instead.'
                        )
                    sanitized = '[Earlier turn text removed before sending]'
                outbound_msgs[idx] = ChatMessage(role=msg.role, content=sanitized)
                history_provider_updates[tid] = sanitized
                total_withheld += int(applied['withheld_count'])
                total_removed += int(applied['removed_count'])
                if applied['decision'] in ('withhold', 'remove', 'mixed'):
                    decisions_seen.add(str(applied['decision']))
                compact = _compact_restore_map_payload(applied.get('restore_map'))
                if compact:
                    new_restore_compact.update(compact)
                    max_used = _merge_placeholder_entries(conversation_restore, compact)
                    cursor_placeholder = max(cursor_placeholder, max_used + 1)

            for field_key, prefix, loc_label, p_check in policy_checks:
                scoped_p: dict[str, str] | None = None
                if normalized_match_decisions is not None:
                    scoped_p = {
                        k[len(prefix):]: v
                        for k, v in normalized_match_decisions.items()
                        if k.startswith(prefix)
                    } or None
                applied_p = apply_outgoing_decisions(
                    p_check['extracted_text'],
                    p_check['matches'],
                    check_id=p_check['check_id'],
                    decision=normalized_decision,
                    match_decisions=scoped_p,
                    min_placeholder_number=cursor_placeholder,
                )
                if applied_p['action_required'] or applied_p['prepared_text'] is None:
                    raise OutgoingCheckBypassProhibitedError(
                        f'Every matched Local only span in the {loc_label.lower()} must be either '
                        'withheld or removed before regenerating.'
                    )
                outgoing_events_to_record.extend(
                    _build_outgoing_events_from_applied(
                        check_id=p_check['check_id'],
                        matches=p_check['matches'],
                        applied=applied_p,
                    )
                )
                outbound_policy[field_key] = str(applied_p['prepared_text']).strip()
                total_withheld += int(applied_p['withheld_count'])
                total_removed += int(applied_p['removed_count'])
                if applied_p['decision'] in ('withhold', 'remove', 'mixed'):
                    decisions_seen.add(str(applied_p['decision']))
                p_compact = _compact_restore_map_payload(applied_p.get('restore_map'))
                if p_compact:
                    new_restore_compact.update(p_compact)
                    max_used = _merge_placeholder_entries(conversation_restore, p_compact)
                    cursor_placeholder = max(cursor_placeholder, max_used + 1)

            overall_dec = (
                'mixed'
                if (total_withheld > 0 and total_removed > 0) or 'mixed' in decisions_seen
                else ('withhold' if total_withheld > 0 else 'remove')
            )
            regen_outgoing_meta = _summarize_outgoing_for_turn(
                check_id=last_check_id,
                decision=overall_dec,
                matches=combined_matches,
                withheld_count=total_withheld,
                removed_count=total_removed,
            )

        if _is_cancelled():
            yield _stopped_pre_dispatch_event()
            return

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

        latest_policy_pre_build = resolve_chat_policy_for_project(_resolve_project(lib, clean_pid))
        if latest_policy_pre_build['forbid_all_ai']:
            _record_forbid_all_ai_block_if_enabled(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                request_id=clean_req_id,
                policy=latest_policy_pre_build,
            )
            forbid_err = PrivateChatConflictError(
                str(latest_policy_pre_build['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
                code='ai_policy_forbidden',
            )
            setattr(forbid_err, 'recorded_policy', latest_policy_pre_build)
            raise forbid_err
        if policy_instruction_fingerprint(latest_policy_pre_build) != expected_policy_fp:
            changed_err = PrivateChatConflictError(
                'This project’s AI policy changed while preparing this regeneration. '
                'Review the updated rules and try again.',
                code='policy_changed',
            )
            setattr(changed_err, 'recorded_policy', latest_policy_pre_build)
            raise changed_err

        scoped_system_prompt = build_scoped_chat_instructions(outbound_policy)
        decline_tool = build_activity_decline_tool(outbound_policy)
        completion_request = CompletionRequest(
            model=requested_model_id,
            messages=tuple(outbound_msgs),
            system_prompt=scoped_system_prompt,
            tools=(*PROJECT_CHAT_TOOL_DEFINITIONS, *((decline_tool,) if decline_tool is not None else ())),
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
            require_paid_requests_allowed('In-app AI assistant request')
            latest_project = _resolve_project(lib, clean_pid)
            if latest_project.get('archived'):
                raise PrivateChatConflictError(
                    'This project is archived. Restore the project before regenerating replies.'
                )
            latest_policy = resolve_chat_policy_for_project(latest_project)
            if latest_policy['forbid_all_ai']:
                forbid_err = PrivateChatConflictError(
                    str(latest_policy['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
                    code='ai_policy_forbidden',
                )
                setattr(forbid_err, 'recorded_policy', latest_policy)
                setattr(forbid_err, '_log_forbid_refusal', True)
                raise forbid_err
            if policy_instruction_fingerprint(latest_policy) != expected_policy_fp:
                changed_err = PrivateChatConflictError(
                    'This project’s AI policy changed while preparing this regeneration. '
                    'Review the updated rules and try again.',
                    code='policy_changed',
                )
                setattr(changed_err, 'recorded_policy', latest_policy)
                raise changed_err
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

        require_paid_requests_allowed('In-app AI assistant request')

        reservation, pricing = active_budget.reserve(
            cfg,
            active_settings_model,
            completion_request,
            request_id=budget_request_id,
            before_reserve=_recheck_under_lock,
        )
        turn_state['current_reservation'] = reservation
        turn_state['current_pricing'] = pricing
        turn_state['current_reservation_dispatched'] = False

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
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
            yield _stopped_pre_dispatch_event(settlement)
            return

        latest_cfg = read_assistant_config(state_dir)
        if latest_cfg['enabled'] is not True:
            raise AssistantDisabledError(
                'The in-app AI assistant is turned off. Turn it on in AI assistant settings '
                'before sending assistant requests.'
            )
        require_paid_requests_allowed('In-app AI assistant request')

        from ..work_records import _work_records_writer, project_work_record_generation_locked

        with _work_records_writer(lib):
            pinned_wr_generation = project_work_record_generation_locked(lib, clean_pid)

        if outgoing_events_to_record:
            og_ids = _record_regenerate_outgoing_events_live(
                lib,
                clean_pid,
                outgoing_events_to_record,
                timestamp=now(),
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_wr_generation,
            )
            if regen_outgoing_meta is not None and og_ids:
                regen_outgoing_meta['event_entry_ids'] = og_ids

        yield {
            'type': 'status',
            'stage': 'waiting',
            'message': f'Regenerating reply with Assistant ({level_label})…',
            'request_id': clean_req_id,
            'provider': provider_id,
            'model': requested_model_id,
            'level': target_level,
            'level_label': level_label,
        }

        if _is_cancelled():
            raise ChatRequestCancelledError(
                'Stopped before sending to provider.',
                dispatched=False,
                partial_text='',
            )

        # Persist pending regeneration attempt BEFORE contacting the provider so abrupt quits recover honestly.
        regen_attempt_payload: dict[str, Any] = {
            'version': 1,
            'kind': 'pending_attempt',
            'attempt_kind': 'regenerate',
            'project_id': clean_pid,
            'chat_id': clean_chat_id,
            'chat_title': live_chat_title,
            'assistant_turn_id': asst_turn_id,
            'parent_user_turn_id': target_user_turn_id,
            'regenerates_turn_id': regenerates_turn_id,
            'provider': provider_id,
            'requested_model': requested_model_id,
            'reported_model': requested_model_id,
            'level': target_level,
            'instruction_version': PROJECT_BASE_INSTRUCTIONS_VERSION,
            'request_id': clean_req_id,
            'request_fingerprint': fingerprint,
            'outgoing_meta': dict(regen_outgoing_meta) if regen_outgoing_meta else None,
            'history_provider_updates': dict(history_provider_updates) if history_provider_updates else None,
            'new_restore_map': dict(new_restore_compact) if new_restore_compact else None,
            'pinned_record_in_work_record': bool(pinned_record_in_work_record),
            'pinned_work_record_generation': pinned_wr_generation,
            'created_at': now(),
        }
        _write_journal_atomic(state_dir, attempt_journal_path, regen_attempt_payload)
        attempt_written = True

        def _refresh_regen_attempt_journal(snapshot: dict[str, Any]) -> None:
            regen_attempt_payload['tool_calls'] = list(snapshot.get('tool_calls') or [])
            regen_attempt_payload['passage_pointers'] = list(snapshot.get('passage_pointers') or [])
            regen_attempt_payload['policy_declines'] = list(snapshot.get('policy_declines') or [])
            regen_attempt_payload['usage'] = snapshot.get('usage')
            regen_attempt_payload['cost_usd'] = snapshot.get('cost_usd')
            regen_attempt_payload['cost_basis'] = snapshot.get('cost_basis')
            if snapshot.get('reported_model'):
                regen_attempt_payload['reported_model'] = str(snapshot['reported_model'])
            _write_journal_atomic(state_dir, attempt_journal_path, regen_attempt_payload)

        step_cap = ToolStepCap.for_library(lib)

        def _track_active_res(
            next_res: AssistantBudgetReservation | None,
            next_prc: ResolvedRequestPricing | None,
        ) -> None:
            turn_state['current_reservation'] = next_res
            turn_state['current_pricing'] = next_prc
            turn_state['current_reservation_dispatched'] = False

        def _check_project_policy_before_round() -> None:
            latest_proj = _resolve_project(lib, clean_pid)
            if latest_proj.get('archived'):
                raise PrivateChatConflictError(
                    'This project is archived. Restore the project before continuing regeneration.'
                )
            latest_policy = resolve_chat_policy_for_project(latest_proj)
            if latest_policy['forbid_all_ai']:
                forbid_err = PrivateChatConflictError(
                    str(latest_policy['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
                    code='ai_policy_forbidden',
                )
                setattr(forbid_err, 'recorded_policy', latest_policy)
                setattr(forbid_err, '_forbid_all_ai_refusal_project', latest_policy)
                raise forbid_err

        def _record_deferred_forbid_regen(refusal_policy: Mapping[str, Any]) -> None:
            _record_forbid_all_ai_block_if_enabled(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                request_id=clean_req_id,
                policy=refusal_policy,
            )

        loop_outcome_kind: str | None = None
        loop_outcome: dict[str, Any] | None = None
        for item in run_research_tool_loop(
            lib,
            chat_id=clean_chat_id,
            project_id=clean_pid,
            parent_turn_id=target_user_turn_id,
            request_id=clean_req_id,
            budget_request_id=budget_request_id,
            provider_id=provider_id,
            requested_model_id=requested_model_id,
            level_label=level_label,
            target_level=target_level,
            system_prompt=scoped_system_prompt,
            max_output_tokens=int(model_info['default_max_output_tokens']),
            messages=list(outbound_msgs),
            pending_tool_calls=[],
            step_cap=step_cap,
            provider_adapter=provider_adapter,
            secret=secret,
            cfg=cfg,
            active_settings_model=active_settings_model,
            active_budget=active_budget,
            dispatch_fn=_dispatch_provider_call,
            active_req=active_req,
            is_cancelled=_is_cancelled,
            stream=stream,
            streamed_parts=streamed_parts,
            check_project_policy_before_round=_check_project_policy_before_round,
            record_forbid_all_ai_refusal=_record_deferred_forbid_regen,
            extra_tools=(decline_tool,) if decline_tool is not None else (),
            outbound_policy=outbound_policy,
            initial_reservation=reservation,
            initial_pricing=pricing,
            starting_round=0,
            pinned_record_in_work_record=pinned_record_in_work_record,
            pinned_work_record_generation=pinned_wr_generation,
            on_active_reservation_change=_track_active_res,
            on_state_checkpoint=_refresh_regen_attempt_journal,
        ):
            if isinstance(item, tuple) and item[0] in ('__completed__', '__ask_to_continue__'):
                loop_outcome_kind, loop_outcome = item[0], item[1]
            else:
                assert isinstance(item, dict)
                yield item

        if loop_outcome_kind == '__ask_to_continue__' and loop_outcome is not None:
            cont_state = dict(loop_outcome['continuation_state'])
            cont_state['pinned_record_in_work_record'] = pinned_record_in_work_record
            cont_state['pinned_work_record_generation'] = pinned_wr_generation
            cont_state['live_chat_title'] = live_chat_title
            cont_state['action_kind'] = 'regenerate'
            cont_state['regen_outgoing_meta'] = regen_outgoing_meta
            cont_state['new_restore_map'] = dict(new_restore_compact) if new_restore_compact else None
            cont_state['outbound_policy'] = dict(outbound_policy)
            cont_state['scoped_system_prompt'] = scoped_system_prompt
            cont_id = _save_pending_continuation(
                state_dir,
                chat_id=clean_chat_id,
                home_kind='project',
                project_id=clean_pid,
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                user_turn_id=target_user_turn_id,
                parent_turn_id=user_parent_id,
                regenerates_turn_id=regenerates_turn_id,
                user_content=str(user_row['content']),
                user_provider_content=prompt_provider_text,
                user_outgoing_meta=regen_outgoing_meta,
                user_restore_map=new_restore_compact or None,
                history_provider_updates=history_provider_updates or None,
                user_created_at=str(user_row['created_at']),
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=str(loop_outcome.get('reported_model') or requested_model_id),
                level=target_level,
                instruction_version=PROJECT_BASE_INSTRUCTIONS_VERSION,
                state_payload=cont_state,
            )
            paused_at_step_cap = True
            if attempt_written:
                _delete_journal_file(attempt_journal_path)
                attempt_written = False
            chat_full = get_project_chat(lib, clean_pid, clean_chat_id)
            meter = assistant_budget_meter(lib)
            yield {
                'type': 'ask_to_continue',
                'request_id': clean_req_id,
                'continuation_id': cont_id,
                'decision': loop_outcome['decision'],
                'pending_continuation': chat_full.get('pending_continuation'),
                'chat': chat_full,
                'user_turn': target_user_turn_dict,
                'budget': meter,
                'policy': _current_policy_snapshot(),
                'message': str(loop_outcome['decision'].get('prompt_message') or 'Tool-step limit reached.'),
            }
            return

        if loop_outcome_kind != '__completed__' or loop_outcome is None:
            raise PrivateChatError('The project chat regenerate request ended without producing a reply.')

        response = loop_outcome['response']
        settlement = loop_outcome.get('settlement')
        provider_reply_text = str(loop_outcome['provider_reply_text'])
        turn_state['recorded_declines'] = list(loop_outcome.get('policy_declines') or [])

        display_reply_text = provider_reply_text
        assistant_outgoing_meta: dict[str, Any] | None = dict(regen_outgoing_meta) if regen_outgoing_meta else None
        if conversation_restore and provider_reply_text:
            restored_text, restored_count = _restore_conversation_placeholders(
                provider_reply_text,
                conversation_restore,
            )
            if restored_count > 0:
                display_reply_text = restored_text
                if assistant_outgoing_meta is None:
                    assistant_outgoing_meta = {'restored_withheld_count': restored_count}
                else:
                    assistant_outgoing_meta['restored_withheld_count'] = restored_count

        chat_full, asst_turn = _append_assistant_turn_live(
            lib,
            project_id=clean_pid,
            chat_id=clean_chat_id,
            chat_title=live_chat_title,
            parent_user_turn_id=target_user_turn_id,
            regenerates_turn_id=regenerates_turn_id,
            assistant_content=display_reply_text,
            assistant_provider_content=provider_reply_text,
            provider=response.provider or provider_id,
            requested_model=requested_model_id,
            reported_model=str(loop_outcome.get('reported_model') or requested_model_id),
            level=target_level,
            assistant_status='completed',
            reply_received=True,
            status_reason=None,
            finish_reason=loop_outcome.get('finish_reason'),
            request_id=clean_req_id,
            request_fingerprint=fingerprint,
            usage=loop_outcome.get('usage'),
            settlement=settlement,
            assistant_outgoing_meta=assistant_outgoing_meta,
            history_provider_updates=history_provider_updates or None,
            new_restore_map=new_restore_compact or None,
            assistant_created_at=now(),
            policy_declines=_finalized_declines(
                reply_text=provider_reply_text,
                reply_received=True,
            ),
            pinned_record_in_work_record=pinned_record_in_work_record,
            pinned_work_record_generation=pinned_wr_generation,
            assistant_turn_id=asst_turn_id,
            attempt_journal_path=attempt_journal_path if attempt_written else None,
            tool_calls=list(loop_outcome.get('tool_calls') or []) or None,
            passage_pointers=list(loop_outcome.get('passage_pointers') or []) or None,
            suggested_selections=list(loop_outcome.get('suggested_selections') or []) or None,
            citation_drafts=list(loop_outcome.get('citation_drafts') or []) or None,
            cost_usd_override=loop_outcome.get('cost_usd'),
            cost_basis_override=loop_outcome.get('cost_basis'),
        )
        terminal_turn_committed = True
        meter = assistant_budget_meter(lib)
        yield {
            'type': 'done',
            'replayed': False,
            'request_id': clean_req_id,
            'chat': chat_full,
            'user_turn': target_user_turn_dict,
            'assistant_turn': asst_turn,
            'budget': meter,
            'policy': _current_policy_snapshot(),
            'settlement': settlement.to_dict() if settlement is not None else None,
        }

    except ChatRequestCancelledError as exc:
        acc_declines = getattr(exc, 'accumulated_declines', None)
        if acc_declines:
            turn_state['recorded_declines'] = list(acc_declines)
        was_dispatched = bool(exc.dispatched or active_req.dispatched)
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        open_res_dispatched = bool(turn_state.get('current_reservation_dispatched'))
        if open_res is not None and open_pricing is not None:
            if not open_res_dispatched:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='release',
                    cost_basis='released_pre_dispatch',
                    note='Stopped by user before sending to provider.',
                )
            elif isinstance(exc.usage, TokenUsage) and exc.usage.complete:
                turn_state['usages'].append(exc.usage)
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='settle',
                    usage=exc.usage,
                )
            else:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='uncertain',
                    cost_basis='uncertain_error',
                    note='Stopped by user during regeneration; conservative reservation retained.',
                )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
        combined_usage = _combine_token_usage(turn_state['usages'])
        settlement = (
            _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
            if turn_state['settlements']
            else getattr(exc, 'last_settlement', None)
        )
        if was_dispatched:
            raw_partial = exc.partial_text or ''.join(streamed_parts)
            reply_received = bool(raw_partial.strip())
            partial_provider = raw_partial if reply_received else ''
            display_partial = partial_provider
            asst_og_meta = dict(regen_outgoing_meta) if regen_outgoing_meta else None
            if conversation_restore and partial_provider:
                restored_text, restored_count = _restore_conversation_placeholders(
                    partial_provider,
                    conversation_restore,
                )
                if restored_count > 0:
                    display_partial = restored_text
                    if asst_og_meta is None:
                        asst_og_meta = {'restored_withheld_count': restored_count}
                    else:
                        asst_og_meta['restored_withheld_count'] = restored_count
            reason_text = (
                'Stopped by user during regeneration (partial reply received).'
                if reply_received
                else 'Stopped by user before a regenerated reply arrived.'
            )
            acc_tools = getattr(exc, 'accumulated_tool_calls', None)
            acc_ptrs = getattr(exc, 'accumulated_pointers', None)
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None)
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None)
            acc_usage = getattr(exc, 'accumulated_usage', None)
            usage_dict = (
                acc_usage.to_dict()
                if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0
                else (
                    combined_usage.to_dict()
                    if combined_usage is not None
                    else (exc.usage.to_dict() if isinstance(exc.usage, TokenUsage) else None)
                )
            )
            chat_full, asst_turn = _append_assistant_turn_live(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                chat_title=live_chat_title,
                parent_user_turn_id=target_user_turn_id,
                regenerates_turn_id=regenerates_turn_id,
                assistant_content=display_partial,
                assistant_provider_content=partial_provider,
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=exc.reported_model or requested_model_id,
                level=target_level,
                assistant_status='stopped',
                reply_received=reply_received,
                status_reason=reason_text,
                finish_reason='cancelled',
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                usage=usage_dict,
                settlement=settlement,
                assistant_outgoing_meta=asst_og_meta,
                history_provider_updates=history_provider_updates or None,
                new_restore_map=new_restore_compact or None,
                assistant_created_at=now(),
                policy_declines=_finalized_declines(
                    reply_text=partial_provider,
                    reply_received=reply_received,
                ),
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_wr_generation,
                assistant_turn_id=asst_turn_id,
                attempt_journal_path=attempt_journal_path if attempt_written else None,
                tool_calls=list(acc_tools) if acc_tools else None,
                passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                suggested_selections=list(acc_suggs) if acc_suggs else None,
                citation_drafts=list(acc_drafts) if acc_drafts else None,
                cost_usd_override=getattr(exc, 'accumulated_cost_usd', None),
                cost_basis_override=getattr(exc, 'accumulated_cost_basis', None),
            )
            terminal_turn_committed = True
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
                'user_turn': target_user_turn_dict,
                'assistant_turn': asst_turn,
                'budget': assistant_budget_meter(lib),
                'policy': _current_policy_snapshot(),
                'settlement': settlement.to_dict() if settlement is not None else None,
            }
        else:
            yield _stopped_pre_dispatch_event(settlement)

    except PrivateChatConflictError as exc:
        acc_declines = getattr(exc, 'accumulated_declines', None)
        if acc_declines:
            turn_state['recorded_declines'] = list(acc_declines)
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        if open_res is not None and open_pricing is not None:
            s_fin = _finalize_reservation_once(
                active_req,
                active_budget,
                open_res,
                open_pricing,
                action='release',
                cost_basis='released_pre_dispatch',
                note=str(exc),
            )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
        if getattr(exc, '_log_forbid_refusal', False):
            latest_pol = getattr(exc, 'recorded_policy', None) or _current_policy_snapshot()
            _record_forbid_all_ai_block_if_enabled(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                request_id=clean_req_id,
                policy=latest_pol,
            )
        if active_req.dispatched and not terminal_turn_committed:
            combined_usage = _combine_token_usage(turn_state['usages'])
            settlement = (
                _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
                if turn_state['settlements']
                else getattr(exc, 'last_settlement', None)
            )
            acc_tools = getattr(exc, 'accumulated_tool_calls', None)
            acc_ptrs = getattr(exc, 'accumulated_pointers', None)
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None)
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None)
            acc_usage = getattr(exc, 'accumulated_usage', None)
            usage_dict = (
                acc_usage.to_dict()
                if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0
                else (combined_usage.to_dict() if combined_usage is not None else None)
            )
            chat_full, asst_turn = _append_assistant_turn_live(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                chat_title=live_chat_title,
                parent_user_turn_id=target_user_turn_id,
                regenerates_turn_id=regenerates_turn_id,
                assistant_content='',
                assistant_provider_content='',
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=requested_model_id,
                level=target_level,
                assistant_status='failed',
                reply_received=False,
                status_reason=str(exc),
                finish_reason=exc.code,
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                usage=usage_dict,
                settlement=settlement,
                assistant_outgoing_meta=dict(regen_outgoing_meta) if regen_outgoing_meta else None,
                history_provider_updates=history_provider_updates or None,
                new_restore_map=new_restore_compact or None,
                assistant_created_at=now(),
                policy_declines=_finalized_declines(
                    reply_text='',
                    reply_received=False,
                ),
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_wr_generation,
                assistant_turn_id=asst_turn_id,
                attempt_journal_path=attempt_journal_path if attempt_written else None,
                tool_calls=list(acc_tools) if acc_tools else None,
                passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                suggested_selections=list(acc_suggs) if acc_suggs else None,
                citation_drafts=list(acc_drafts) if acc_drafts else None,
                cost_usd_override=getattr(exc, 'accumulated_cost_usd', None),
                cost_basis_override=getattr(exc, 'accumulated_cost_basis', None),
            )
            terminal_turn_committed = True
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', target_user_turn_dict)
            setattr(exc, 'recorded_assistant_turn', asst_turn)
        if getattr(exc, 'recorded_policy', None) is None:
            setattr(exc, 'recorded_policy', _current_policy_snapshot())
        raise

    except (AssistantBudgetExceededError, AssistantDisabledError, PaidRequestsDisabledError, PolicyStateError) as exc:
        acc_declines = getattr(exc, 'accumulated_declines', None)
        if acc_declines:
            turn_state['recorded_declines'] = list(acc_declines)
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        if open_res is not None and open_pricing is not None:
            s_fin = _finalize_reservation_once(
                active_req,
                active_budget,
                open_res,
                open_pricing,
                action='release',
                cost_basis='released_pre_dispatch',
                note=str(exc),
            )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
        resumable_state = (
            getattr(exc, 'resumable_continuation_state', None)
            if isinstance(exc, AssistantBudgetExceededError)
            else None
        )
        if active_req.dispatched and isinstance(resumable_state, Mapping):
            cont_state = dict(resumable_state)
            cont_state['pinned_record_in_work_record'] = pinned_record_in_work_record
            cont_state['pinned_work_record_generation'] = pinned_wr_generation
            cont_state['live_chat_title'] = live_chat_title
            cont_state['action_kind'] = 'regenerate'
            cont_state['regen_outgoing_meta'] = regen_outgoing_meta
            cont_state['new_restore_map'] = dict(new_restore_compact) if new_restore_compact else None
            cont_state['outbound_policy'] = dict(outbound_policy)
            cont_state['scoped_system_prompt'] = scoped_system_prompt
            _save_pending_continuation(
                state_dir,
                chat_id=clean_chat_id,
                home_kind='project',
                project_id=clean_pid,
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                user_turn_id=target_user_turn_id,
                parent_turn_id=user_parent_id,
                regenerates_turn_id=regenerates_turn_id,
                user_content=str(user_row['content']),
                user_provider_content=prompt_provider_text,
                user_outgoing_meta=regen_outgoing_meta,
                user_restore_map=new_restore_compact or None,
                history_provider_updates=history_provider_updates or None,
                user_created_at=str(user_row['created_at']),
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=str(cont_state.get('reported_model') or requested_model_id),
                level=target_level,
                instruction_version=PROJECT_BASE_INSTRUCTIONS_VERSION,
                state_payload=cont_state,
            )
            paused_at_step_cap = True
            if attempt_written:
                _delete_journal_file(attempt_journal_path)
                attempt_written = False
            chat_full = get_project_chat(lib, clean_pid, clean_chat_id)
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', target_user_turn_dict)
            setattr(exc, 'pending_continuation', chat_full.get('pending_continuation'))
            setattr(exc, 'recorded_policy', _current_policy_snapshot())
            raise
        if active_req.dispatched and not terminal_turn_committed:
            combined_usage = _combine_token_usage(turn_state['usages'])
            settlement = (
                _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
                if turn_state['settlements']
                else getattr(exc, 'last_settlement', None)
            )
            acc_tools = getattr(exc, 'accumulated_tool_calls', None)
            acc_ptrs = getattr(exc, 'accumulated_pointers', None)
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None)
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None)
            acc_usage = getattr(exc, 'accumulated_usage', None)
            usage_dict = (
                acc_usage.to_dict()
                if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0
                else (combined_usage.to_dict() if combined_usage is not None else None)
            )
            reason_msg = getattr(exc, 'user_message', str(exc))
            err_code = getattr(exc, 'code', None) or type(exc).__name__.lower()
            chat_full, asst_turn = _append_assistant_turn_live(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                chat_title=live_chat_title,
                parent_user_turn_id=target_user_turn_id,
                regenerates_turn_id=regenerates_turn_id,
                assistant_content='',
                assistant_provider_content='',
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=requested_model_id,
                level=target_level,
                assistant_status='failed',
                reply_received=False,
                status_reason=str(reason_msg),
                finish_reason=str(err_code),
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                usage=usage_dict,
                settlement=settlement,
                assistant_outgoing_meta=dict(regen_outgoing_meta) if regen_outgoing_meta else None,
                history_provider_updates=history_provider_updates or None,
                new_restore_map=new_restore_compact or None,
                assistant_created_at=now(),
                policy_declines=_finalized_declines(
                    reply_text='',
                    reply_received=False,
                ),
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_wr_generation,
                assistant_turn_id=asst_turn_id,
                attempt_journal_path=attempt_journal_path if attempt_written else None,
                tool_calls=list(acc_tools) if acc_tools else None,
                passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                suggested_selections=list(acc_suggs) if acc_suggs else None,
                citation_drafts=list(acc_drafts) if acc_drafts else None,
                cost_usd_override=getattr(exc, 'accumulated_cost_usd', None),
                cost_basis_override=getattr(exc, 'accumulated_cost_basis', None),
            )
            terminal_turn_committed = True
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', target_user_turn_dict)
            setattr(exc, 'recorded_assistant_turn', asst_turn)
            setattr(exc, 'recorded_policy', _current_policy_snapshot())
        raise

    except ProviderError as exc:
        acc_declines = getattr(exc, 'accumulated_declines', None)
        if acc_declines:
            turn_state['recorded_declines'] = list(acc_declines)
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        if open_res is not None and open_pricing is not None:
            confirmed_free, basis = _is_confirmed_non_billed_provider_error(exc)
            if confirmed_free:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='release',
                    cost_basis=basis,
                    note=str(exc),
                )
            elif (
                isinstance(exc.usage, TokenUsage)
                and exc.usage.complete
                and not exc.uncertain_cost
            ):
                turn_state['usages'].append(exc.usage)
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='settle',
                    usage=exc.usage,
                )
            else:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='uncertain',
                    cost_basis=basis,
                    note=str(exc),
                )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
        combined_usage = _combine_token_usage(turn_state['usages'])
        settlement = (
            _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
            if turn_state['settlements']
            else getattr(exc, 'last_settlement', None)
        )
        if active_req.dispatched:
            raw_partial = ''.join(streamed_parts)
            reply_received = bool(raw_partial.strip())
            partial_provider = raw_partial if reply_received else ''
            display_partial = partial_provider
            asst_og_meta = dict(regen_outgoing_meta) if regen_outgoing_meta else None
            if conversation_restore and partial_provider:
                restored_text, restored_count = _restore_conversation_placeholders(
                    partial_provider,
                    conversation_restore,
                )
                if restored_count > 0:
                    display_partial = restored_text
                    if asst_og_meta is None:
                        asst_og_meta = {'restored_withheld_count': restored_count}
                    else:
                        asst_og_meta['restored_withheld_count'] = restored_count
            acc_tools = getattr(exc, 'accumulated_tool_calls', None)
            acc_ptrs = getattr(exc, 'accumulated_pointers', None)
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None)
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None)
            acc_usage = getattr(exc, 'accumulated_usage', None)
            usage_dict = (
                acc_usage.to_dict()
                if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0
                else (
                    combined_usage.to_dict()
                    if combined_usage is not None
                    else (exc.usage.to_dict() if isinstance(exc.usage, TokenUsage) else None)
                )
            )
            chat_full, asst_turn = _append_assistant_turn_live(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                chat_title=live_chat_title,
                parent_user_turn_id=target_user_turn_id,
                regenerates_turn_id=regenerates_turn_id,
                assistant_content=display_partial,
                assistant_provider_content=partial_provider,
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=requested_model_id,
                level=target_level,
                assistant_status='failed',
                reply_received=reply_received,
                status_reason=exc.user_message,
                finish_reason=exc.code,
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                usage=usage_dict,
                settlement=settlement,
                assistant_outgoing_meta=asst_og_meta,
                history_provider_updates=history_provider_updates or None,
                new_restore_map=new_restore_compact or None,
                assistant_created_at=now(),
                policy_declines=_finalized_declines(
                    reply_text=partial_provider,
                    reply_received=reply_received,
                ),
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_wr_generation,
                assistant_turn_id=asst_turn_id,
                attempt_journal_path=attempt_journal_path if attempt_written else None,
                tool_calls=list(acc_tools) if acc_tools else None,
                passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                suggested_selections=list(acc_suggs) if acc_suggs else None,
                citation_drafts=list(acc_drafts) if acc_drafts else None,
                cost_usd_override=getattr(exc, 'accumulated_cost_usd', None),
                cost_basis_override=getattr(exc, 'accumulated_cost_basis', None),
            )
            terminal_turn_committed = True
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', target_user_turn_dict)
            setattr(exc, 'recorded_assistant_turn', asst_turn)
            setattr(exc, 'recorded_policy', _current_policy_snapshot())
        raise

    except BaseException as exc:
        if terminal_turn_committed or paused_at_step_cap:
            if attempt_written:
                _delete_journal_file(attempt_journal_path)
            raise
        acc_declines = getattr(exc, 'accumulated_declines', None)
        if acc_declines:
            turn_state['recorded_declines'] = list(acc_declines)
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        open_res_dispatched = bool(turn_state.get('current_reservation_dispatched'))
        if open_res is not None and open_pricing is not None:
            if not open_res_dispatched:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='release',
                    cost_basis='released_pre_dispatch',
                    note=f'Interrupted before dispatch ({type(exc).__name__}); reservation released.',
                )
            else:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='uncertain',
                    cost_basis='uncertain_error',
                    note=f'Interrupted ({type(exc).__name__}); conservative reservation retained.',
                )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
        if getattr(exc, 'work_record_committed', False):
            if attempt_written:
                _delete_journal_file(attempt_journal_path)
            raise
        combined_usage = _combine_token_usage(turn_state['usages'])
        settlement = (
            _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
            if turn_state['settlements']
            else getattr(exc, 'last_settlement', None)
        )
        if active_req.dispatched:
            raw_partial = ''.join(streamed_parts)
            reply_received = bool(raw_partial.strip())
            partial_provider = raw_partial if reply_received else ''
            display_partial = partial_provider
            asst_og_meta = dict(regen_outgoing_meta) if regen_outgoing_meta else None
            if conversation_restore and partial_provider:
                restored_text, restored_count = _restore_conversation_placeholders(
                    partial_provider,
                    conversation_restore,
                )
                if restored_count > 0:
                    display_partial = restored_text
                    if asst_og_meta is None:
                        asst_og_meta = {'restored_withheld_count': restored_count}
                    else:
                        asst_og_meta['restored_withheld_count'] = restored_count
            interrupt_reason = (
                'Regenerate request interrupted before the reply finished (partial reply saved).'
                if reply_received
                else 'Regenerate request interrupted before a reply arrived.'
            )
            acc_tools = getattr(exc, 'accumulated_tool_calls', None)
            acc_ptrs = getattr(exc, 'accumulated_pointers', None)
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None)
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None)
            acc_usage = getattr(exc, 'accumulated_usage', None)
            usage_dict = (
                acc_usage.to_dict()
                if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0
                else (combined_usage.to_dict() if combined_usage is not None else None)
            )
            try:
                chat_full, asst_turn = _append_assistant_turn_live(
                    lib,
                    project_id=clean_pid,
                    chat_id=clean_chat_id,
                    chat_title=live_chat_title,
                    parent_user_turn_id=target_user_turn_id,
                    regenerates_turn_id=regenerates_turn_id,
                    assistant_content=display_partial,
                    assistant_provider_content=partial_provider,
                    provider=provider_id,
                    requested_model=requested_model_id,
                    reported_model=requested_model_id,
                    level=target_level,
                    assistant_status='interrupted',
                    reply_received=reply_received,
                    status_reason=interrupt_reason,
                    finish_reason='interrupted',
                    request_id=clean_req_id,
                    request_fingerprint=fingerprint,
                    usage=usage_dict,
                    settlement=settlement,
                    assistant_outgoing_meta=asst_og_meta,
                    history_provider_updates=history_provider_updates or None,
                    new_restore_map=new_restore_compact or None,
                    assistant_created_at=now(),
                    policy_declines=_finalized_declines(
                        reply_text=partial_provider,
                        reply_received=reply_received,
                    ),
                    pinned_record_in_work_record=pinned_record_in_work_record,
                    pinned_work_record_generation=pinned_wr_generation,
                    assistant_turn_id=asst_turn_id,
                    attempt_journal_path=attempt_journal_path if attempt_written else None,
                    tool_calls=list(acc_tools) if acc_tools else None,
                    passage_pointers=list(acc_ptrs) if acc_ptrs else None,
                    suggested_selections=list(acc_suggs) if acc_suggs else None,
                    citation_drafts=list(acc_drafts) if acc_drafts else None,
                    cost_usd_override=getattr(exc, 'accumulated_cost_usd', None),
                    cost_basis_override=getattr(exc, 'accumulated_cost_basis', None),
                )
                terminal_turn_committed = True
                setattr(exc, 'recorded_chat', chat_full)
                setattr(exc, 'recorded_user_turn', target_user_turn_dict)
                setattr(exc, 'recorded_assistant_turn', asst_turn)
                setattr(exc, 'recorded_policy', _current_policy_snapshot())
            except Exception:
                pass
        raise

    finally:
        if attempt_written and (terminal_turn_committed or paused_at_step_cap or not active_req.dispatched):
            _delete_journal_file(attempt_journal_path)
        _unregister_active_request(active_req)


def regenerate_project_chat_reply(
    lib: Any,
    project_id: str,
    chat_id: str,
    turn_id: str,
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
    """Run one project chat Regenerate all-at-once and return the structured response."""
    final_event: dict[str, Any] | None = None
    for event in stream_project_chat_regenerate(
        lib,
        project_id,
        chat_id,
        turn_id,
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
        if ev_type in ('outgoing_check_required', 'ask_to_continue', 'done', 'stopped', 'error'):
            final_event = event
    if final_event is None:
        raise PrivateChatError('The project chat regenerate request ended without producing a result.')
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
            'policy': final_event.get('policy'),
            'settlement': None,
            'message': 'Review matched Local only text before regenerating.',
        }
    if final_event['type'] == 'ask_to_continue':
        return {
            'status': 'ask_to_continue',
            'allow_send_anyway': False,
            'outgoing_check': None,
            'pending_continuation': final_event['pending_continuation'],
            'request_id': final_event.get('request_id') or request_id or '',
            'chat': final_event['chat'],
            'user_turn': final_event.get('user_turn'),
            'assistant_turn': None,
            'budget': final_event['budget'],
            'policy': final_event.get('policy'),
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
            'policy': final_event.get('policy'),
            'settlement': final_event['settlement'],
            'message': final_event['message'],
        }
    if final_event['type'] == 'error':
        return {
            'status': 'failed',
            'allow_send_anyway': False,
            'outgoing_check': None,
            'pending_continuation': None,
            'request_id': final_event.get('request_id') or request_id or '',
            'chat': final_event.get('chat'),
            'user_turn': final_event.get('user_turn'),
            'assistant_turn': final_event.get('assistant_turn'),
            'budget': final_event.get('budget'),
            'policy': final_event.get('policy'),
            'settlement': None,
            'message': str(final_event.get('error') or 'The regenerate request failed.'),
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
        'policy': final_event.get('policy'),
        'settlement': final_event['settlement'],
        'message': 'Assistant replied.',
    }



def stream_continue_project_chat(
    lib: Any,
    project_id: str,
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
    """Resume, finish-now, or stop a paused project chat tool-step loop with live work-record persistence."""
    from ..work_records import (
        _work_records_writer,
        preflight_project_activity,
        project_work_record_generation_locked,
    )

    project = _resolve_project(lib, project_id)
    clean_pid = str(project['id'])
    clean_chat_id = validate_chat_id(chat_id)
    clean_cont_id = validate_continuation_id(continuation_id)
    clean_action = validate_continue_action(action)
    clean_req_id = validate_request_id(request_id) if request_id is not None else uid('chat_req')

    if project.get('archived'):
        raise PrivateChatConflictError(
            'This project is archived. Restore the project before continuing project chats.'
        )

    state_dir = Path(lib.state)
    reconcile_project_chat_journal(lib, clean_pid)
    active_req = _register_active_request(
        clean_chat_id,
        clean_req_id,
        project_id=clean_pid,
        state_dir=state_dir,
    )
    if cancel_event is not None and cancel_event.is_set():
        active_req.cancel()

    def _is_cancelled() -> bool:
        return active_req.cancel_event.is_set() or (cancel_event is not None and cancel_event.is_set())

    initial_policy = resolve_chat_policy_for_project(project)

    def _current_policy_snapshot() -> dict[str, Any]:
        try:
            return resolve_chat_policy_for_project(_resolve_project(lib, clean_pid))
        except Exception:
            return initial_policy

    active_budget = budget if budget is not None else AssistantBudget(state_dir)
    reservation: AssistantBudgetReservation | None = None
    pricing: ResolvedRequestPricing | None = None
    streamed_parts: list[str] = []
    cont_loaded = False
    resumed_progress = False
    terminal_turn_committed = False
    paused_again = False
    asst_turn_id = uid('turn')
    attempt_journal_path = _journal_attempt_path(state_dir, clean_pid, clean_chat_id, clean_req_id)
    attempt_written = False
    continue_attempt_payload: dict[str, Any] = {}
    state_obj: dict[str, Any] = {}
    cont_row: sqlite3.Row | None = None
    prior_tools: list[dict[str, Any]] = []
    prior_ptrs: list[dict[str, Any]] = []
    prior_suggs: list[dict[str, Any]] = []
    prior_drafts: list[dict[str, Any]] = []
    prior_declines: list[dict[str, Any]] = []
    outbound_policy: dict[str, Any] = dict(initial_policy)
    scoped_system_prompt = build_scoped_chat_instructions(outbound_policy)
    prior_usage = TokenUsage()
    prior_cost_usd = Decimal('0')
    prior_cost_bases: list[str] = []

    def _finalized_continue_declines(
        declines_list: list[dict[str, Any]] | None,
        *,
        reply_text: str,
        reply_received: bool,
    ) -> list[dict[str, Any]] | None:
        if not declines_list:
            return None
        return finalize_decline_syllabus_quoting(
            declines_list,
            reply_text=reply_text,
            reply_received=reply_received,
            syllabus_statement=str(outbound_policy.get('syllabus_ai_statement') or ''),
        )
    provider_id = ''
    requested_model_id = ''
    reported_model_id = ''
    target_level: ChatLevel = 'standard'
    orig_req_id = clean_req_id
    orig_fp = ''
    parent_user_turn_id = ''
    regenerates_turn_id: str | None = None
    pinned_record_in_work_record: bool | None = None
    pinned_wr_generation: int | None = None
    live_chat_title = DEFAULT_PROJECT_CHAT_TITLE
    regen_outgoing_meta: dict[str, Any] | None = None
    new_restore_compact: dict[str, str] | None = None
    history_provider_updates: dict[str, str] | None = None
    conversation_restore: dict[str, str | None] = {}
    user_turn_dict: dict[str, Any] | None = None

    try:
        conn = _open_chat_db_ro(state_dir)
        if conn is None:
            raise PrivateChatNotFoundError('That project chat was not found.')
        receipt_row: sqlite3.Row | None = None
        with conn:
            _, cont_row = _load_pending_continuation_ro(
                lib,
                conn,
                clean_chat_id,
                home_kind='project',
                project_id=clean_pid,
            )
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
                chat_now = get_project_chat(lib, clean_pid, clean_chat_id)
                meter = assistant_budget_meter(lib)
                if rec_outcome == 'ask_to_continue':
                    next_cid = str(receipt_row['next_continuation_id'] or '')
                    pending_now = chat_now.get('pending_continuation')
                    if isinstance(pending_now, Mapping) and str(pending_now.get('id') or '') == next_cid:
                        u_tid = str(receipt_row['user_turn_id'] or '')
                        u_turn = next((t for t in chat_now['turns'] if t['id'] == u_tid), None)
                        yield {
                            'type': 'ask_to_continue',
                            'replayed': True,
                            'request_id': clean_req_id,
                            'continuation_id': next_cid,
                            'decision': pending_now['decision'],
                            'pending_continuation': pending_now,
                            'chat': chat_now,
                            'user_turn': u_turn,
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
                'chat': get_project_chat(lib, clean_pid, clean_chat_id),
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
        prior_declines = [dict(d) for d in (state_obj.get('policy_declines') or []) if isinstance(d, Mapping)]
        saved_pol = state_obj.get('outbound_policy')
        if isinstance(saved_pol, Mapping):
            outbound_policy = dict(saved_pol)
        saved_sys = state_obj.get('scoped_system_prompt')
        if isinstance(saved_sys, str) and saved_sys.strip():
            scoped_system_prompt = saved_sys
        else:
            scoped_system_prompt = build_scoped_chat_instructions(outbound_policy)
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
        parent_user_turn_id = str(cont_row['user_turn_id'] or '')
        if not parent_user_turn_id:
            raise PrivateChatStorageError('Paused project continuation is missing its user_turn_id.')
        regenerates_turn_id = (
            str(cont_row['regenerates_turn_id'])
            if cont_row['regenerates_turn_id'] is not None
            else None
        )
        pinned_record_raw = state_obj.get('pinned_record_in_work_record')
        pinned_record_in_work_record = (
            bool(pinned_record_raw) if isinstance(pinned_record_raw, bool) else None
        )
        pinned_gen_raw = state_obj.get('pinned_work_record_generation')
        pinned_wr_generation = (
            int(pinned_gen_raw) if isinstance(pinned_gen_raw, int) and not isinstance(pinned_gen_raw, bool) else None
        )
        live_chat_title = str(state_obj.get('live_chat_title') or DEFAULT_PROJECT_CHAT_TITLE)
        regen_outgoing_meta = (
            dict(state_obj['regen_outgoing_meta'])
            if isinstance(state_obj.get('regen_outgoing_meta'), Mapping)
            else None
        )
        new_restore_raw = state_obj.get('new_restore_map')
        new_restore_compact = (
            {str(k): str(v) for k, v in new_restore_raw.items()}
            if isinstance(new_restore_raw, Mapping)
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

        _, _, row_by_id, _, conversation_restore = _load_project_chat_tree(lib, clean_pid, clean_chat_id)
        if new_restore_compact:
            _merge_placeholder_entries(conversation_restore, new_restore_compact)
        user_row_ref = row_by_id.get(parent_user_turn_id)
        user_turn_dict = _serialize_project_turn_row(user_row_ref, lib=lib) if user_row_ref is not None else None
        cont_loaded = True

        if clean_action == 'stop':
            chat_full, asst_turn = _append_assistant_turn_live(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                chat_title=live_chat_title,
                parent_user_turn_id=parent_user_turn_id,
                regenerates_turn_id=regenerates_turn_id,
                assistant_content='',
                assistant_provider_content='',
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=reported_model_id,
                level=target_level,
                assistant_status='stopped',
                reply_received=False,
                status_reason='Stopped at the tool-step limit by user.',
                finish_reason='step_cap_stopped',
                request_id=orig_req_id,
                request_fingerprint=orig_fp,
                usage=prior_usage.to_dict() if prior_usage.total_tokens > 0 else None,
                settlement=None,
                assistant_outgoing_meta=regen_outgoing_meta,
                history_provider_updates=history_provider_updates,
                new_restore_map=new_restore_compact,
                assistant_created_at=now(),
                policy_declines=_finalized_continue_declines(
                    prior_declines,
                    reply_text='',
                    reply_received=False,
                ),
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_wr_generation,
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
                'user_turn': user_turn_dict,
                'assistant_turn': asst_turn,
                'budget': assistant_budget_meter(lib),
                'policy': _current_policy_snapshot(),
                'settlement': None,
            }
            return

        # Continuing or finishing requires live AI permission + work record integrity + Outgoing-text check.
        live_policy_cont = resolve_chat_policy_for_project(project)
        if live_policy_cont['forbid_all_ai']:
            _record_forbid_all_ai_block_if_enabled(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                request_id=clean_req_id,
                policy=live_policy_cont,
            )
            forbid_err = PrivateChatConflictError(
                str(live_policy_cont['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
                code='ai_policy_forbidden',
            )
            setattr(forbid_err, 'recorded_policy', live_policy_cont)
            raise forbid_err

        preflight_project_activity(
            lib,
            clean_pid,
            actor=Actor.user(),
            producer='reading_room_ui',
            require_enabled=False,
            return_disabled=True,
        )
        if pinned_record_in_work_record is True and pinned_wr_generation is not None:
            with _work_records_writer(lib):
                cur_gen = project_work_record_generation_locked(lib, clean_pid)
            if cur_gen != pinned_wr_generation:
                raise PrivateChatConflictError(
                    'This project’s work record was deleted or reset while the chat was paused. '
                    'Stop here or start a new project chat.',
                    code='work_record_changed_during_pause',
                )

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
        # (both structured source-permission / project policy revalidation AND outgoing-text check).
        assert_wording_sources_still_allowed(
            lib,
            prior_wording_work_ids,
            messages=messages,
            project_id=clean_pid,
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

        def _check_project_policy_before_round() -> None:
            latest_proj = _resolve_project(lib, clean_pid)
            if latest_proj.get('archived'):
                raise PrivateChatConflictError(
                    'This project is archived. Restore the project before continuing this chat.'
                )
            latest_pol = resolve_chat_policy_for_project(latest_proj)
            if latest_pol['forbid_all_ai']:
                forbid_err = PrivateChatConflictError(
                    str(latest_pol['forbid_all_ai_reason'] or 'Assistant chat is unavailable under forbid_all_ai.'),
                    code='ai_policy_forbidden',
                )
                setattr(forbid_err, 'recorded_policy', latest_pol)
                setattr(forbid_err, '_forbid_all_ai_refusal_project', latest_pol)
                raise forbid_err

        def _record_deferred_forbid_continue(refusal_pol: Mapping[str, Any]) -> None:
            _record_forbid_all_ai_block_if_enabled(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                request_id=clean_req_id,
                policy=refusal_pol,
            )

        decline_tool_cont = build_activity_decline_tool(outbound_policy)

        # Persist pending attempt BEFORE paid research / tool execution so an abrupt crash/quit
        # recovers honestly as interrupted, preserves settled steps/cost, and clears the stranded continuation.
        continue_attempt_payload = {
            'version': 1,
            'kind': 'pending_attempt',
            'attempt_kind': 'continue',
            'project_id': clean_pid,
            'chat_id': clean_chat_id,
            'chat_title': live_chat_title,
            'continuation_id': clean_cont_id,
            'continue_request_id': clean_req_id,
            'continue_action': clean_action,
            'assistant_turn_id': asst_turn_id,
            'parent_user_turn_id': parent_user_turn_id,
            'regenerates_turn_id': regenerates_turn_id,
            'provider': provider_id,
            'requested_model': requested_model_id,
            'reported_model': reported_model_id,
            'level': target_level,
            'instruction_version': PROJECT_BASE_INSTRUCTIONS_VERSION,
            'request_id': orig_req_id,
            'request_fingerprint': orig_fp,
            'outgoing_meta': dict(regen_outgoing_meta) if regen_outgoing_meta else None,
            'history_provider_updates': dict(history_provider_updates) if history_provider_updates else None,
            'new_restore_map': dict(new_restore_compact) if new_restore_compact else None,
            'tool_calls': [dict(t) for t in prior_tools],
            'passage_pointers': [dict(p) for p in prior_ptrs],
            'policy_declines': [dict(d) for d in prior_declines],
            'usage': prior_usage.to_dict() if prior_usage.total_tokens > 0 else None,
            'cost_usd': format(prior_cost_usd, 'f') if prior_cost_bases else None,
            'cost_basis': _combine_cost_basis(prior_cost_bases),
            'pinned_record_in_work_record': pinned_record_in_work_record,
            'pinned_work_record_generation': pinned_wr_generation,
            'created_at': now(),
        }
        _write_journal_atomic(state_dir, attempt_journal_path, continue_attempt_payload)
        attempt_written = True

        def _refresh_continue_attempt_journal(snapshot: dict[str, Any]) -> None:
            continue_attempt_payload['tool_calls'] = list(snapshot.get('tool_calls') or [])
            continue_attempt_payload['passage_pointers'] = list(snapshot.get('passage_pointers') or [])
            continue_attempt_payload['policy_declines'] = list(snapshot.get('policy_declines') or [])
            continue_attempt_payload['usage'] = snapshot.get('usage')
            continue_attempt_payload['cost_usd'] = snapshot.get('cost_usd')
            continue_attempt_payload['cost_basis'] = snapshot.get('cost_basis')
            if snapshot.get('reported_model'):
                continue_attempt_payload['reported_model'] = str(snapshot['reported_model'])
            _write_journal_atomic(state_dir, attempt_journal_path, continue_attempt_payload)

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
            project_id=clean_pid,
            parent_turn_id=parent_user_turn_id,
            request_id=clean_req_id,
            budget_request_id=orig_req_id,
            provider_id=provider_id,
            requested_model_id=requested_model_id,
            level_label=level_label,
            target_level=target_level,
            system_prompt=scoped_system_prompt,
            max_output_tokens=int(model_info['default_max_output_tokens']),
            messages=messages,
            pending_tool_calls=pending_calls,
            step_cap=step_cap,
            provider_adapter=provider_adapter,
            secret=secret,
            cfg=cfg,
            active_settings_model=active_settings_model,
            active_budget=active_budget,
            dispatch_fn=_dispatch_provider_call,
            active_req=active_req,
            is_cancelled=_is_cancelled,
            stream=stream,
            streamed_parts=streamed_parts,
            check_project_policy_before_round=_check_project_policy_before_round,
            record_forbid_all_ai_refusal=_record_deferred_forbid_continue,
            extra_tools=(decline_tool_cont,) if decline_tool_cont is not None else (),
            outbound_policy=outbound_policy,
            prior_declines=prior_declines,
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
            pinned_record_in_work_record=pinned_record_in_work_record,
            pinned_work_record_generation=pinned_wr_generation,
            on_active_reservation_change=_track_active_res,
            on_state_checkpoint=_refresh_continue_attempt_journal,
        ):
            if isinstance(item, tuple) and item[0] in ('__completed__', '__ask_to_continue__'):
                loop_outcome_kind, loop_outcome = item[0], item[1]
            else:
                assert isinstance(item, dict)
                if item.get('type') in ('tool_step', 'tool_result', 'delta'):
                    resumed_progress = True
                yield item

        if loop_outcome_kind == '__ask_to_continue__' and loop_outcome is not None:
            cont_state = dict(loop_outcome['continuation_state'])
            cont_state['pinned_record_in_work_record'] = pinned_record_in_work_record
            cont_state['pinned_work_record_generation'] = pinned_wr_generation
            cont_state['live_chat_title'] = live_chat_title
            cont_state['action_kind'] = state_obj.get('action_kind', 'send')
            cont_state['regen_outgoing_meta'] = regen_outgoing_meta
            cont_state['new_restore_map'] = new_restore_compact
            cont_state['outbound_policy'] = dict(outbound_policy)
            cont_state['scoped_system_prompt'] = scoped_system_prompt
            new_cont_id = _save_pending_continuation(
                state_dir,
                continuation_id=None,
                replace_continuation_id=clean_cont_id,
                continue_request_id=clean_req_id,
                continue_action=clean_action,
                chat_id=clean_chat_id,
                home_kind='project',
                project_id=clean_pid,
                request_id=orig_req_id,
                request_fingerprint=orig_fp,
                user_turn_id=parent_user_turn_id,
                parent_turn_id=(
                    str(cont_row['parent_turn_id']) if cont_row['parent_turn_id'] is not None else None
                ),
                regenerates_turn_id=regenerates_turn_id,
                user_content=str(cont_row['user_content']),
                user_provider_content=str(cont_row['user_provider_content']),
                user_outgoing_meta=_parse_optional_json_dict(
                    cont_row['user_outgoing_check_json'], 'continuation outgoing'
                ),
                user_restore_map=new_restore_compact,
                history_provider_updates=history_provider_updates,
                user_created_at=str(cont_row['user_created_at']),
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=str(loop_outcome.get('reported_model') or reported_model_id),
                level=target_level,
                instruction_version=PROJECT_BASE_INSTRUCTIONS_VERSION,
                state_payload=cont_state,
            )
            paused_again = True
            if attempt_written:
                _delete_journal_file(attempt_journal_path)
                attempt_written = False
            chat_full = get_project_chat(lib, clean_pid, clean_chat_id)
            meter = assistant_budget_meter(lib)
            yield {
                'type': 'ask_to_continue',
                'request_id': clean_req_id,
                'continuation_id': new_cont_id,
                'decision': loop_outcome['decision'],
                'pending_continuation': chat_full.get('pending_continuation'),
                'chat': chat_full,
                'user_turn': user_turn_dict,
                'budget': meter,
                'policy': _current_policy_snapshot(),
                'message': str(loop_outcome['decision'].get('prompt_message') or 'Tool-step limit reached.'),
            }
            return

        if loop_outcome_kind != '__completed__' or loop_outcome is None:
            raise PrivateChatError('The continued project chat request ended without producing a reply.')

        response = loop_outcome['response']
        settlement = loop_outcome.get('settlement')
        provider_reply_text = str(loop_outcome['provider_reply_text'])
        display_reply_text = provider_reply_text
        assistant_outgoing_meta: dict[str, Any] | None = dict(regen_outgoing_meta) if regen_outgoing_meta else None
        if conversation_restore and provider_reply_text:
            restored_text, restored_count = _restore_conversation_placeholders(
                provider_reply_text,
                conversation_restore,
            )
            if restored_count > 0:
                display_reply_text = restored_text
                if assistant_outgoing_meta is None:
                    assistant_outgoing_meta = {'restored_withheld_count': restored_count}
                else:
                    assistant_outgoing_meta['restored_withheld_count'] = restored_count

        chat_full, asst_turn = _append_assistant_turn_live(
            lib,
            project_id=clean_pid,
            chat_id=clean_chat_id,
            chat_title=live_chat_title,
            parent_user_turn_id=parent_user_turn_id,
            regenerates_turn_id=regenerates_turn_id,
            assistant_content=display_reply_text,
            assistant_provider_content=provider_reply_text,
            provider=response.provider or provider_id,
            requested_model=requested_model_id,
            reported_model=str(loop_outcome.get('reported_model') or requested_model_id),
            level=target_level,
            assistant_status='completed',
            reply_received=True,
            status_reason=None,
            finish_reason=loop_outcome.get('finish_reason'),
            request_id=orig_req_id,
            request_fingerprint=orig_fp,
            usage=loop_outcome.get('usage'),
            settlement=settlement,
            assistant_outgoing_meta=assistant_outgoing_meta,
            history_provider_updates=history_provider_updates,
            new_restore_map=new_restore_compact,
            assistant_created_at=now(),
            policy_declines=_finalized_continue_declines(
                list(loop_outcome.get('policy_declines') or []),
                reply_text=provider_reply_text,
                reply_received=True,
            ),
            pinned_record_in_work_record=pinned_record_in_work_record,
            pinned_work_record_generation=pinned_wr_generation,
            assistant_turn_id=asst_turn_id,
            attempt_journal_path=attempt_journal_path if attempt_written else None,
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
        attempt_written = False
        yield {
            'type': 'done',
            'replayed': False,
            'request_id': clean_req_id,
            'chat': chat_full,
            'user_turn': user_turn_dict,
            'assistant_turn': asst_turn,
            'budget': assistant_budget_meter(lib),
            'policy': _current_policy_snapshot(),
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
        raw_partial = exc.partial_text or ''.join(streamed_parts)
        reply_received = bool(raw_partial.strip())
        partial_provider = raw_partial if reply_received else ''
        display_partial = partial_provider
        asst_og_meta = dict(regen_outgoing_meta) if regen_outgoing_meta else None
        if conversation_restore and partial_provider:
            restored_text, restored_count = _restore_conversation_placeholders(
                partial_provider,
                conversation_restore,
            )
            if restored_count > 0:
                display_partial = restored_text
                if asst_og_meta is None:
                    asst_og_meta = {'restored_withheld_count': restored_count}
                else:
                    asst_og_meta['restored_withheld_count'] = restored_count
        acc_tools = getattr(exc, 'accumulated_tool_calls', None) or prior_tools
        acc_ptrs = getattr(exc, 'accumulated_pointers', None) or prior_ptrs
        acc_suggs = getattr(exc, 'accumulated_suggested_selections', None) or prior_suggs
        acc_drafts = getattr(exc, 'accumulated_citation_drafts', None) or prior_drafts
        acc_declines = getattr(exc, 'accumulated_declines', None) or prior_declines
        acc_usage = getattr(exc, 'accumulated_usage', None) or prior_usage
        acc_cost_usd = getattr(exc, 'accumulated_cost_usd', None) or (
            format(prior_cost_usd, 'f') if prior_cost_bases else None
        )
        acc_cost_basis = getattr(exc, 'accumulated_cost_basis', None) or _combine_cost_basis(prior_cost_bases)
        chat_full, asst_turn = _append_assistant_turn_live(
            lib,
            project_id=clean_pid,
            chat_id=clean_chat_id,
            chat_title=live_chat_title,
            parent_user_turn_id=parent_user_turn_id,
            regenerates_turn_id=regenerates_turn_id,
            assistant_content=display_partial,
            assistant_provider_content=partial_provider,
            provider=provider_id,
            requested_model=requested_model_id,
            reported_model=exc.reported_model or reported_model_id,
            level=target_level,
            assistant_status='stopped',
            reply_received=reply_received,
            status_reason=(
                'Stopped by user during continued research (partial reply received).'
                if reply_received
                else 'Stopped by user during continued research.'
            ),
            finish_reason='cancelled',
            request_id=orig_req_id,
            request_fingerprint=orig_fp,
            usage=acc_usage.to_dict() if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0 else None,
            settlement=settlement,
            assistant_outgoing_meta=asst_og_meta,
            history_provider_updates=history_provider_updates,
            new_restore_map=new_restore_compact,
            assistant_created_at=now(),
            policy_declines=_finalized_continue_declines(
                list(acc_declines) if acc_declines else None,
                reply_text=partial_provider,
                reply_received=reply_received,
            ),
            pinned_record_in_work_record=pinned_record_in_work_record,
            pinned_work_record_generation=pinned_wr_generation,
            assistant_turn_id=asst_turn_id,
            attempt_journal_path=attempt_journal_path if attempt_written else None,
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
        attempt_written = False
        yield {
            'type': 'stopped',
            'dispatched': True,
            'request_id': clean_req_id,
            'message': 'Stopped during continued research.',
            'chat': chat_full,
            'user_turn': user_turn_dict,
            'assistant_turn': asst_turn,
            'budget': assistant_budget_meter(lib),
            'policy': _current_policy_snapshot(),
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
        if cont_loaded and cont_row is not None and isinstance(resumable_state, Mapping):
            cont_state = dict(resumable_state)
            cont_state['pinned_record_in_work_record'] = pinned_record_in_work_record
            cont_state['pinned_work_record_generation'] = pinned_wr_generation
            cont_state['live_chat_title'] = live_chat_title
            cont_state['action_kind'] = state_obj.get('action_kind', 'send')
            cont_state['regen_outgoing_meta'] = regen_outgoing_meta
            cont_state['new_restore_map'] = new_restore_compact
            cont_state['outbound_policy'] = dict(outbound_policy)
            cont_state['scoped_system_prompt'] = scoped_system_prompt
            _save_pending_continuation(
                state_dir,
                continuation_id=None,
                replace_continuation_id=clean_cont_id,
                continue_request_id=clean_req_id,
                continue_action=clean_action,
                chat_id=clean_chat_id,
                home_kind='project',
                project_id=clean_pid,
                request_id=orig_req_id,
                request_fingerprint=orig_fp,
                user_turn_id=parent_user_turn_id,
                parent_turn_id=(
                    str(cont_row['parent_turn_id']) if cont_row['parent_turn_id'] is not None else None
                ),
                regenerates_turn_id=regenerates_turn_id,
                user_content=str(cont_row['user_content']),
                user_provider_content=str(cont_row['user_provider_content']),
                user_outgoing_meta=_parse_optional_json_dict(
                    cont_row['user_outgoing_check_json'], 'continuation outgoing'
                ),
                user_restore_map=new_restore_compact,
                history_provider_updates=history_provider_updates,
                user_created_at=str(cont_row['user_created_at']),
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=str(cont_state.get('reported_model') or reported_model_id),
                level=target_level,
                instruction_version=PROJECT_BASE_INSTRUCTIONS_VERSION,
                state_payload=cont_state,
            )
            paused_again = True
            if attempt_written:
                _delete_journal_file(attempt_journal_path)
                attempt_written = False
            chat_full = get_project_chat(lib, clean_pid, clean_chat_id)
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', user_turn_dict)
            setattr(exc, 'pending_continuation', chat_full.get('pending_continuation'))
            setattr(exc, 'recorded_policy', _current_policy_snapshot())
        elif attempt_written and not resumed_progress and not active_req.dispatched:
            _delete_journal_file(attempt_journal_path)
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
            raw_partial = ''.join(streamed_parts)
            reply_received = bool(raw_partial.strip())
            partial_provider = raw_partial if reply_received else ''
            display_partial = partial_provider
            asst_og_meta = dict(regen_outgoing_meta) if regen_outgoing_meta else None
            if conversation_restore and partial_provider:
                restored_text, restored_count = _restore_conversation_placeholders(
                    partial_provider,
                    conversation_restore,
                )
                if restored_count > 0:
                    display_partial = restored_text
                    if asst_og_meta is None:
                        asst_og_meta = {'restored_withheld_count': restored_count}
                    else:
                        asst_og_meta['restored_withheld_count'] = restored_count
            acc_tools = getattr(exc, 'accumulated_tool_calls', None) or prior_tools
            acc_ptrs = getattr(exc, 'accumulated_pointers', None) or prior_ptrs
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None) or prior_suggs
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None) or prior_drafts
            acc_declines = getattr(exc, 'accumulated_declines', None) or prior_declines
            acc_usage = getattr(exc, 'accumulated_usage', None) or prior_usage
            acc_cost_usd = getattr(exc, 'accumulated_cost_usd', None) or (
                format(prior_cost_usd, 'f') if prior_cost_bases else None
            )
            acc_cost_basis = getattr(exc, 'accumulated_cost_basis', None) or _combine_cost_basis(prior_cost_bases)
            chat_full, asst_turn = _append_assistant_turn_live(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                chat_title=live_chat_title,
                parent_user_turn_id=parent_user_turn_id,
                regenerates_turn_id=regenerates_turn_id,
                assistant_content=display_partial,
                assistant_provider_content=partial_provider,
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=reported_model_id,
                level=target_level,
                assistant_status='failed',
                reply_received=reply_received,
                status_reason=exc.user_message,
                finish_reason=exc.code,
                request_id=orig_req_id,
                request_fingerprint=orig_fp,
                usage=acc_usage.to_dict() if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0 else None,
                settlement=settlement,
                assistant_outgoing_meta=asst_og_meta,
                history_provider_updates=history_provider_updates,
                new_restore_map=new_restore_compact,
                assistant_created_at=now(),
                policy_declines=_finalized_continue_declines(
                    list(acc_declines) if acc_declines else None,
                    reply_text=partial_provider,
                    reply_received=reply_received,
                ),
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_wr_generation,
                assistant_turn_id=asst_turn_id,
                attempt_journal_path=attempt_journal_path if attempt_written else None,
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
            attempt_written = False
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', user_turn_dict)
            setattr(exc, 'recorded_assistant_turn', asst_turn)
            setattr(exc, 'recorded_policy', _current_policy_snapshot())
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
        should_commit_failed = cont_loaded and (
            resumed_progress
            or active_req.dispatched
            or (
                isinstance(exc, PrivateChatConflictError)
                and getattr(exc, 'code', None) == 'ai_policy_forbidden'
                and hasattr(exc, 'accumulated_tool_calls')
            )
        )
        if should_commit_failed:
            acc_tools = getattr(exc, 'accumulated_tool_calls', None) or prior_tools
            acc_ptrs = getattr(exc, 'accumulated_pointers', None) or prior_ptrs
            acc_suggs = getattr(exc, 'accumulated_suggested_selections', None) or prior_suggs
            acc_drafts = getattr(exc, 'accumulated_citation_drafts', None) or prior_drafts
            acc_declines = getattr(exc, 'accumulated_declines', None) or prior_declines
            acc_usage = getattr(exc, 'accumulated_usage', None) or prior_usage
            acc_cost_usd = getattr(exc, 'accumulated_cost_usd', None) or (
                format(prior_cost_usd, 'f') if prior_cost_bases else None
            )
            acc_cost_basis = getattr(exc, 'accumulated_cost_basis', None) or _combine_cost_basis(prior_cost_bases)
            finish_code = getattr(exc, 'code', None) or type(exc).__name__.lower()
            chat_full, asst_turn = _append_assistant_turn_live(
                lib,
                project_id=clean_pid,
                chat_id=clean_chat_id,
                chat_title=live_chat_title,
                parent_user_turn_id=parent_user_turn_id,
                regenerates_turn_id=regenerates_turn_id,
                assistant_content='',
                assistant_provider_content='',
                provider=provider_id,
                requested_model=requested_model_id,
                reported_model=reported_model_id,
                level=target_level,
                assistant_status='failed',
                reply_received=False,
                status_reason=str(exc),
                finish_reason=str(finish_code),
                request_id=orig_req_id,
                request_fingerprint=orig_fp,
                usage=acc_usage.to_dict() if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0 else None,
                settlement=getattr(exc, 'last_settlement', None),
                assistant_outgoing_meta=regen_outgoing_meta,
                history_provider_updates=history_provider_updates,
                new_restore_map=new_restore_compact,
                assistant_created_at=now(),
                policy_declines=_finalized_continue_declines(
                    list(acc_declines) if acc_declines else None,
                    reply_text='',
                    reply_received=False,
                ),
                pinned_record_in_work_record=pinned_record_in_work_record,
                pinned_work_record_generation=pinned_wr_generation,
                assistant_turn_id=asst_turn_id,
                attempt_journal_path=attempt_journal_path if attempt_written else None,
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
            attempt_written = False
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', user_turn_dict)
            setattr(exc, 'recorded_assistant_turn', asst_turn)
        elif attempt_written and not resumed_progress and not active_req.dispatched:
            _delete_journal_file(attempt_journal_path)
            attempt_written = False
        if getattr(exc, 'recorded_policy', None) is None:
            setattr(exc, 'recorded_policy', _current_policy_snapshot())
        raise

    except BaseException as exc:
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
        if (
            cont_loaded
            and (resumed_progress or active_req.dispatched or settled_non_release)
            and not terminal_turn_committed
            and not paused_again
        ):
            try:
                raw_partial = ''.join(streamed_parts)
                reply_received = bool(raw_partial.strip())
                partial_provider = raw_partial if reply_received else ''
                display_partial = partial_provider
                asst_og_meta = dict(regen_outgoing_meta) if regen_outgoing_meta else None
                if conversation_restore and partial_provider:
                    restored_text, restored_count = _restore_conversation_placeholders(
                        partial_provider,
                        conversation_restore,
                    )
                    if restored_count > 0:
                        display_partial = restored_text
                        if asst_og_meta is None:
                            asst_og_meta = {'restored_withheld_count': restored_count}
                        else:
                            asst_og_meta['restored_withheld_count'] = restored_count
                acc_tools = getattr(exc, 'accumulated_tool_calls', None) or prior_tools
                acc_ptrs = getattr(exc, 'accumulated_pointers', None) or prior_ptrs
                acc_declines = getattr(exc, 'accumulated_declines', None) or prior_declines
                acc_usage = getattr(exc, 'accumulated_usage', None) or prior_usage
                acc_cost_usd = getattr(exc, 'accumulated_cost_usd', None) or (
                    format(prior_cost_usd, 'f') if prior_cost_bases else None
                )
                acc_cost_basis = getattr(exc, 'accumulated_cost_basis', None) or _combine_cost_basis(prior_cost_bases)
                interrupted_reason = f'Interrupted during continued research ({type(exc).__name__}).'
                chat_full, asst_turn = _append_assistant_turn_live(
                    lib,
                    project_id=clean_pid,
                    chat_id=clean_chat_id,
                    chat_title=live_chat_title,
                    parent_user_turn_id=parent_user_turn_id,
                    regenerates_turn_id=regenerates_turn_id,
                    assistant_content=display_partial,
                    assistant_provider_content=partial_provider,
                    provider=provider_id,
                    requested_model=requested_model_id,
                    reported_model=reported_model_id,
                    level=target_level,
                    assistant_status='interrupted',
                    reply_received=reply_received,
                    status_reason=interrupted_reason,
                    finish_reason='interrupted',
                    request_id=orig_req_id,
                    request_fingerprint=orig_fp,
                    usage=acc_usage.to_dict() if isinstance(acc_usage, TokenUsage) and acc_usage.total_tokens > 0 else None,
                    settlement=settlement,
                    assistant_outgoing_meta=asst_og_meta,
                    history_provider_updates=history_provider_updates,
                    new_restore_map=new_restore_compact,
                    assistant_created_at=now(),
                    policy_declines=_finalized_continue_declines(
                        list(acc_declines) if acc_declines else None,
                        reply_text=partial_provider,
                        reply_received=reply_received,
                    ),
                    pinned_record_in_work_record=pinned_record_in_work_record,
                    pinned_work_record_generation=pinned_wr_generation,
                    assistant_turn_id=asst_turn_id,
                    attempt_journal_path=attempt_journal_path if attempt_written else None,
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
                    continue_error_message=interrupted_reason,
                )
                terminal_turn_committed = True
                attempt_written = False
                setattr(exc, 'recorded_chat', chat_full)
                setattr(exc, 'recorded_user_turn', user_turn_dict)
                setattr(exc, 'recorded_assistant_turn', asst_turn)
                setattr(exc, 'recorded_policy', _current_policy_snapshot())
            except Exception:
                pass
        elif attempt_written and not terminal_turn_committed and not paused_again:
            _delete_journal_file(attempt_journal_path)
            attempt_written = False
        raise

    finally:
        if attempt_written and (terminal_turn_committed or paused_again):
            _delete_journal_file(attempt_journal_path)
            attempt_written = False
        _unregister_active_request(active_req)


def continue_project_chat(
    lib: Any,
    project_id: str,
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
    """Resume, finish-now, or stop a paused project chat all-at-once."""
    final_event: dict[str, Any] | None = None
    for event in stream_continue_project_chat(
        lib,
        project_id,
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
        if ev_type in ('ask_to_continue', 'done', 'stopped', 'error'):
            final_event = event
    if final_event is None:
        raise PrivateChatError('The continued project chat request ended without producing a result.')
    if final_event['type'] == 'ask_to_continue':
        return {
            'status': 'ask_to_continue',
            'allow_send_anyway': False,
            'outgoing_check': None,
            'pending_continuation': final_event['pending_continuation'],
            'request_id': final_event.get('request_id') or request_id or '',
            'chat': final_event['chat'],
            'user_turn': final_event.get('user_turn'),
            'assistant_turn': None,
            'budget': final_event['budget'],
            'policy': final_event.get('policy'),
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
            'policy': final_event.get('policy'),
            'settlement': final_event['settlement'],
            'message': final_event['message'],
        }
    if final_event['type'] == 'error':
        return {
            'status': 'failed',
            'allow_send_anyway': False,
            'outgoing_check': None,
            'pending_continuation': None,
            'request_id': final_event.get('request_id') or request_id or '',
            'chat': final_event.get('chat'),
            'user_turn': final_event.get('user_turn'),
            'assistant_turn': final_event.get('assistant_turn'),
            'budget': final_event.get('budget'),
            'policy': final_event.get('policy'),
            'settlement': None,
            'message': str(final_event.get('error') or 'The continued project chat request failed.'),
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
        'policy': final_event.get('policy'),
        'settlement': final_event['settlement'],
        'message': 'Assistant replied.',
    }


def confirm_project_chat_selection_suggestion(
    lib: Any,
    project_id: str,
    chat_id: str,
    suggestion_id: str,
) -> dict[str, Any]:
    """Confirm one assistant-suggested selection in a Project chat as the author's Selection."""
    project = _resolve_project(lib, project_id)
    return confirm_chat_selection_suggestion(
        lib,
        chat_id,
        suggestion_id,
        project_id=str(project['id']),
    )


def dismiss_project_chat_selection_suggestion(
    lib: Any,
    project_id: str,
    chat_id: str,
    suggestion_id: str,
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    """Dismiss one assistant-suggested selection in a Project chat (recorded in project work record)."""
    project = _resolve_project(lib, project_id)
    return dismiss_chat_selection_suggestion(
        lib,
        chat_id,
        suggestion_id,
        project_id=str(project['id']),
        reason=reason,
    )
