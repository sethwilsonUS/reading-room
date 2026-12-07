"""Course assistant chats, course retention governance, and whole-chat linking to projects (ADR 0019).

Invariants:
- Course chats live in private library state (``.library/assistant-chats.sqlite3``)
  with ``home_kind = 'course'``, ``origin_home_kind = 'course'``, and ``course_id``.
- Course chats follow the Course's AI policy, four chat-activity rules (as instructions
  with structured ``record_activity_rule_decline`` capture), syllabus AI statement, and
  code-enforced ``forbid_all_ai`` / ``forbid_proofreading`` rules.
- Deletion of unlinked course chats is strictly blocked until the Course's configured
  ``retain_until`` retention period ends (reusing ``evaluate_course_chat_retention``).
  Unset retention dates fail closed (deletion blocked).
- Linking a course chat or private chat to a project ALWAYS attaches the whole chat
  (selected turns can never be linked):
  - When the target project's work record is enabled, linking appends one chained
    ``assistant_chat_linked`` entry (at ``linked_at``) followed immediately by every
    turn of the whole chat in ``turn_index ASC`` order (and any ``agent_policy_refusal``
    entries immediately before their assistant turns), preserving each turn's original
    ``created_at`` timestamp on ``entry.timestamp`` and marking each turn with
    ``linked_after_the_fact = True`` and ``linked_at``.
  - Withheld Local only quotations stay placeholders (``provider_content``) inside
    work-record entries so restricted wording never enters records or exports.
  - Once linked, both private and course chats become non-deletable individually.
  - Crash recovery uses symlink-safe 0o600 link journals under
    ``.library/assistant-chat-journal/`` reconciled under ``_work_records_writer``.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any

from ..ai_policy import PolicyConfigurationError, reject_json_constant, validate_json_depth
from ..budget import require_paid_requests_allowed
from ..storage import now, uid
from ..work_record.assistant_chats import validate_assistant_chat_chain_references
from ..work_record.chain import GENESIS_HASH, build_entry
from ..work_record.models import (
    ASSISTANT_CHAT_ASSISTANT_STATUSES,
    ASSISTANT_CHAT_LINK_ENTRY_TYPE,
    Actor,
    MAX_ASSISTANT_CHAT_DETAILS_BYTES,
    MAX_DETAILS_BYTES,
    SCHEMA_VERSION,
    WorkRecordEntry,
    WorkRecordIntegrityError,
    validate_details,
    validate_entry_semantics,
)
from ..work_record.proofreading import validate_json_depth_and_utf8
from ..work_record.store import MAX_BATCH_PENDING_BYTES
from .budget import (
    AssistantBudget,
    AssistantBudgetReservation,
    AssistantBudgetSettlement,
    ResolvedRequestPricing,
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
    ChatLevel,
    ChatRequestCancelledError,
    PrivateChatConflictError,
    PrivateChatError,
    PrivateChatNotFoundError,
    PrivateChatStorageError,
    _auto_title_from_text,
    _chat_store_lock,
    _collect_match_source_pointers,
    _compact_restore_map_payload,
    _db_exists_for_update,
    _default_level_for_new_chat,
    _finalize_reservation_once,
    _level_label,
    _merge_placeholder_entries,
    _open_chat_db_ro,
    _open_chat_db_rw,
    _outgoing_prompt_payload_from_matches,
    _parse_optional_json_dict,
    _parse_optional_json_list,
    _register_active_request,
    _resolve_chat_model,
    _restore_conversation_placeholders,
    _summarize_outgoing_for_turn,
    _unregister_active_request,
    chat_exclusive_mutation_lease,
    has_active_chat_request,
    reconcile_private_chat_journal,
    validate_chat_id,
    validate_chat_level,
    validate_chat_message,
    validate_chat_title,
    validate_request_id,
)
from .chat_policy import (
    assert_chat_scope_allows_ai,
    build_activity_decline_tool,
    build_scoped_chat_instructions,
    finalize_decline_syllabus_quoting,
    policy_instruction_fingerprint,
    resolve_chat_policy_for_course,
)
from .instructions import (
    BASE_INSTRUCTIONS_DOC_PATH,
    COURSE_BASE_INSTRUCTIONS_TEXT,
    COURSE_BASE_INSTRUCTIONS_VERSION,
)
from .keychain import KeychainBackend, resolve_provider_credential
from .project_chat import (
    _ancestor_provider_history,
    _annotate_project_turns,
    _clip_entry_summary,
    _clip_status_reason,
    _combine_settlements,
    _combine_token_usage,
    _delete_journal_file,
    _has_any_journal_files,
    _journal_dir,
    _normalize_outgoing_decision_inputs,
    _parse_policy_declines_json,
    _project_request_fingerprint,
    _read_journal_file,
    _recorded_work_record_title,
    _reject_if_symlink,
    _run_provider_turn_with_declines,
    _select_project_turn_rows_ro,
    _serialize_project_turn_row,
    _validate_user_turn_details_size,
    _write_journal_atomic,
    get_project_chat,
    validate_project_id,
    validate_turn_id,
)
from .provider import (
    AssistantDisabledError,
    ChatMessage,
    CompletionRequest,
    CompletionResponse,
    ProviderAdapter,
    ProviderError,
    ProviderResponseError,
)
from .research_tools import fit_assistant_turn_research_details
from .settings import (
    _resolve_adapter,
    _resolve_keychain,
    active_model_selection,
    read_assistant_config,
    require_assistant_allowed,
)

DEFAULT_COURSE_CHAT_TITLE = 'New course chat'
_COURSE_ID_RE_LABEL = 'course'
_LINK_JOURNAL_PREFIX = 'link_'
_PROJECT_LINK_JOURNAL_PREFIX = 'project_create_link_'


def _course_budget_request_id(prefix: str, course_id: str, chat_id: str, request_id: str) -> str:
    """Derive a deterministic budget-ledger request ID strictly bounded below the 160-char ceiling."""
    raw = f'{prefix}:{course_id}:{chat_id}:{request_id}'
    digest = hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]
    return f'{prefix}_{digest}'


def _journal_project_create_link_path(state_dir: Path, project_id: str) -> Path:
    return _journal_dir(state_dir) / f'{_PROJECT_LINK_JOURNAL_PREFIX}{project_id}.json'


def validate_course_id(raw: Any) -> str:
    from ..projects import _clean_id

    try:
        return _clean_id(raw, _COURSE_ID_RE_LABEL)
    except ValueError as exc:
        raise PrivateChatError(str(exc)) from None


def _resolve_course(lib: Any, course_id: str) -> dict[str, Any]:
    from ..projects import ProjectNotFoundError, get_course

    clean_cid = validate_course_id(course_id)
    try:
        return get_course(lib, clean_cid)
    except ProjectNotFoundError as exc:
        raise PrivateChatNotFoundError(str(exc)) from None


def _journal_link_path(state_dir: Path, project_id: str, chat_id: str) -> Path:
    return _journal_dir(state_dir) / f'{_LINK_JOURNAL_PREFIX}{project_id}_{chat_id}.json'


def _select_course_chat_cols_expr(chat_cols: set[str]) -> str:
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
        'created_with_work_record',
        'title',
        'title_custom',
        'level',
        'created_at',
        'updated_at',
    ]
    return ', '.join(c if c in chat_cols else f'NULL AS {c}' for c in wanted)


def _raise_if_linked_course_chat(
    conn: sqlite3.Connection,
    course_id: str,
    chat_id: str,
    *,
    action: str,
) -> None:
    """Raise 409 Conflict if ``chat_id`` was a course chat in ``course_id`` already linked to a project."""
    cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
    if 'origin_home_kind' not in cols or 'linked_from_course_id' not in cols:
        return
    row = conn.execute(
        'SELECT id, home_kind, origin_home_kind, project_id, linked_from_course_id, linked_at '
        'FROM chats WHERE id = ?',
        (chat_id,),
    ).fetchone()
    if row is None:
        return
    if (
        str(row['origin_home_kind'] or '') == 'course'
        and str(row['linked_from_course_id'] or '') == course_id
        and (str(row['home_kind'] or '') == 'project' or row['linked_at'] is not None)
    ):
        linked_at = str(row['linked_at'] or '').strip()
        date_suffix = f' on {linked_at}' if linked_at else ''
        raise PrivateChatConflictError(
            f'This course chat was linked to a project{date_suffix} and can no longer be {action} as an unlinked course chat. '
            'Open it in its linked project instead.',
            code='chat_linked',
        )


def _serialize_course_chat_summary(
    row: sqlite3.Row,
    *,
    course: Mapping[str, Any],
    retention: Mapping[str, Any],
    turn_count: int,
    latest_path_turn_count: int,
    branch_count: int,
) -> dict[str, Any]:
    level = str(row['level'])
    deletion_blocked = bool(retention.get('deletion_blocked', True))
    block_reason = str(retention.get('block_reason') or '') if deletion_blocked else ''
    return {
        'id': str(row['id']),
        'home_kind': 'course',
        'origin_home_kind': 'course',
        'course_id': str(course['id']),
        'title': str(row['title']),
        'title_custom': bool(row['title_custom']),
        'level': level,
        'level_label': _level_label(level),
        'turn_count': int(turn_count),
        'latest_path_turn_count': int(latest_path_turn_count),
        'branch_count': int(branch_count),
        'deletable': not deletion_blocked,
        'delete_blocked_reason': block_reason,
        'retention_window_state': str(retention.get('window_state') or 'unset'),
        'retain_until': retention.get('retain_until'),
        'created_at': str(row['created_at']),
        'updated_at': str(row['updated_at']),
    }


def _serialize_linked_course_chat_summary(
    row: sqlite3.Row,
    *,
    course_id: str,
    turn_count: int,
    project_titles: Mapping[str, str],
) -> dict[str, Any]:
    pid = str(row['project_id'] or '')
    level = str(row['level'])
    return {
        'id': str(row['id']),
        'origin_home_kind': 'course',
        'source_course_id': course_id,
        'title': str(row['title']),
        'level': level,
        'level_label': _level_label(level),
        'turn_count': int(turn_count),
        'linked_project_id': pid,
        'linked_project_title': project_titles.get(pid, pid),
        'linked_at': str(row['linked_at'] or row['updated_at']),
        'link_entry_id': str(row['link_entry_id']) if row['link_entry_id'] is not None else None,
        'started_project_from_chat': bool(row['linked_started_project']),
        'work_record_recorded': bool(row['link_entry_id'] or row['created_with_work_record']),
        'deletable': False,
        'delete_blocked_reason': 'This course chat has been linked to a project and cannot be deleted.',
        'created_at': str(row['created_at']),
        'updated_at': str(row['updated_at']),
    }


def list_course_chats(
    lib: Any,
    course_id: str,
    *,
    today: dt.date | None = None,
    include_linked: bool = False,
) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """List unlinked course chats (and optionally linked course chats) for ``course_id``."""
    from ..projects import list_projects
    from ..work_records import evaluate_course_chat_retention

    course = _resolve_course(lib, course_id)
    reconcile_chat_link_journals(lib)
    retention = evaluate_course_chat_retention(course, today=today)
    state_dir = Path(lib.state)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        return ([], []) if include_linked else []
    try:
        with conn:
            chat_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
            if 'course_id' not in chat_cols:
                return ([], []) if include_linked else []
            select_expr = _select_course_chat_cols_expr(chat_cols)
            unlinked_rows = conn.execute(
                f'SELECT {select_expr} '
                "FROM chats WHERE home_kind = 'course' AND course_id = ? "
                'ORDER BY updated_at DESC, id DESC',
                (course['id'],),
            ).fetchall()
            unlinked_summaries: list[dict[str, Any]] = []
            for crow in unlinked_rows:
                trows = _select_project_turn_rows_ro(conn, str(crow['id']))
                raw_turns = [_serialize_project_turn_row(r) for r in trows]
                latest_path, _all_turns, _latest_ids, branch_count, _rec_cnt = _annotate_project_turns(raw_turns)
                unlinked_summaries.append(
                    _serialize_course_chat_summary(
                        crow,
                        course=course,
                        retention=retention,
                        turn_count=len(raw_turns),
                        latest_path_turn_count=len(latest_path),
                        branch_count=branch_count,
                    )
                )
            if not include_linked:
                return unlinked_summaries

            linked_summaries: list[dict[str, Any]] = []
            if 'origin_home_kind' in chat_cols and 'linked_from_course_id' in chat_cols:
                linked_rows = conn.execute(
                    f'SELECT {select_expr} '
                    "FROM chats WHERE origin_home_kind = 'course' AND linked_from_course_id = ? "
                    "AND home_kind = 'project' AND project_id IS NOT NULL "
                    'ORDER BY COALESCE(linked_at, updated_at) DESC, id DESC',
                    (course['id'],),
                ).fetchall()
                if linked_rows:
                    proj_titles: dict[str, str] = {}
                    try:
                        for p in list_projects(lib, course_id=course['id'], include_archived=True):
                            proj_titles[str(p['id'])] = str(p.get('title') or p['id'])
                    except (ValueError, OSError):
                        pass
                    for lrow in linked_rows:
                        tcnt_row = conn.execute(
                            'SELECT COUNT(*) AS cnt FROM chat_turns WHERE chat_id = ?',
                            (str(lrow['id']),),
                        ).fetchone()
                        tcnt = int(tcnt_row['cnt']) if tcnt_row is not None else 0
                        linked_summaries.append(
                            _serialize_linked_course_chat_summary(
                                lrow,
                                course_id=course['id'],
                                turn_count=tcnt,
                                project_titles=proj_titles,
                            )
                        )
            return unlinked_summaries, linked_summaries
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Course chats could not be read: {exc}') from None


def list_unlinked_course_chats_by_course(
    lib: Any,
    *,
    today: dt.date | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return unlinked course chat summaries grouped by ``course_id`` (read-only)."""
    reconcile_chat_link_journals(lib)
    state_dir = Path(lib.state)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        return {}
    try:
        with conn:
            chat_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
            if 'course_id' not in chat_cols:
                return {}
            rows = conn.execute(
                'SELECT c.id, c.course_id, c.title, c.level, c.created_at, c.updated_at, '
                'COUNT(t.id) AS turn_count '
                'FROM chats c LEFT JOIN chat_turns t ON t.chat_id = c.id '
                "WHERE c.home_kind = 'course' AND c.course_id IS NOT NULL "
                'GROUP BY c.id '
                'ORDER BY c.updated_at DESC, c.id DESC'
            ).fetchall()
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Course chats could not be read: {exc}') from None

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        cid = str(row['course_id'] or '').strip()
        if not cid:
            continue
        level = str(row['level'])
        grouped.setdefault(cid, []).append({
            'id': str(row['id']),
            'course_id': cid,
            'title': str(row['title']),
            'level': level,
            'level_label': _level_label(level),
            'turn_count': int(row['turn_count']),
            'created_at': str(row['created_at']),
            'updated_at': str(row['updated_at']),
        })
    return grouped


def get_course_chat(
    lib: Any,
    course_id: str,
    chat_id: str,
    *,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Return one unlinked course chat with latest path and complete branch turns."""
    from ..work_records import evaluate_course_chat_retention

    course = _resolve_course(lib, course_id)
    clean_chat_id = validate_chat_id(chat_id)
    reconcile_chat_link_journals(lib, chat_id=clean_chat_id)
    retention = evaluate_course_chat_retention(course, today=today)
    state_dir = Path(lib.state)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        raise PrivateChatNotFoundError('That course chat was not found.')
    try:
        with conn:
            chat_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
            if 'course_id' not in chat_cols:
                raise PrivateChatNotFoundError('That course chat was not found.')
            select_expr = _select_course_chat_cols_expr(chat_cols)
            chat_row = conn.execute(
                f'SELECT {select_expr} '
                "FROM chats WHERE id = ? AND home_kind = 'course' AND course_id = ?",
                (clean_chat_id, course['id']),
            ).fetchone()
            if chat_row is None:
                _raise_if_linked_course_chat(conn, course['id'], clean_chat_id, action='opened')
                raise PrivateChatNotFoundError('That course chat was not found.')
            turn_rows = _select_project_turn_rows_ro(conn, clean_chat_id)
    except (PrivateChatNotFoundError, PrivateChatConflictError):
        raise
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Course chat could not be read: {exc}') from None

    raw_turns = [_serialize_project_turn_row(r) for r in turn_rows]
    latest_path, all_turns, latest_ids, branch_count, _rec_cnt = _annotate_project_turns(raw_turns)
    summary = _serialize_course_chat_summary(
        chat_row,
        course=course,
        retention=retention,
        turn_count=len(all_turns),
        latest_path_turn_count=len(latest_path),
        branch_count=branch_count,
    )
    return {
        **summary,
        'turns': latest_path,
        'all_turns': all_turns,
        'latest_path_turn_ids': latest_ids,
    }


def create_course_chat(
    lib: Any,
    course_id: str,
    *,
    title: str | None = None,
    level: str | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Create a new durable course chat governed by the Course's AI policy and retention window."""
    course = _resolve_course(lib, course_id)
    if course.get('archived'):
        raise PrivateChatConflictError(
            'This course is archived. Restore the course before starting a new course chat.'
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
        clean_title = DEFAULT_COURSE_CHAT_TITLE
        title_custom = 0
    chat_id = uid('chat')
    ts = now()
    with _chat_store_lock(state_dir):
        with _open_chat_db_rw(state_dir) as conn:
            conn.execute(
                'INSERT INTO chats('
                'id, home_kind, origin_home_kind, project_id, course_id, created_with_work_record, '
                'title, title_custom, level, created_at, updated_at'
                ") VALUES(?, 'course', 'course', NULL, ?, 0, ?, ?, ?, ?, ?)",
                (
                    chat_id,
                    course['id'],
                    clean_title,
                    title_custom,
                    chosen_level,
                    ts,
                    ts,
                ),
            )
    return get_course_chat(lib, course['id'], chat_id, today=today)


def rename_course_chat(
    lib: Any,
    course_id: str,
    chat_id: str,
    title: str,
    *,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Rename an unlinked course chat."""
    course = _resolve_course(lib, course_id)
    if course.get('archived'):
        raise PrivateChatConflictError(
            'This course is archived. Restore the course before renaming course chats.'
        )
    clean_chat_id = validate_chat_id(chat_id)
    clean_title = validate_chat_title(title)
    reconcile_chat_link_journals(lib, chat_id=clean_chat_id, raise_on_incomplete=True)
    state_dir = Path(lib.state)
    ts = now()
    with _chat_store_lock(state_dir):
        if not _db_exists_for_update(state_dir):
            raise PrivateChatNotFoundError('That course chat was not found.')
        with _open_chat_db_rw(state_dir) as conn:
            cursor = conn.execute(
                'UPDATE chats SET title = ?, title_custom = 1, updated_at = ? '
                "WHERE id = ? AND home_kind = 'course' AND course_id = ?",
                (clean_title, ts, clean_chat_id, course['id']),
            )
            if cursor.rowcount == 0:
                _raise_if_linked_course_chat(conn, course['id'], clean_chat_id, action='renamed')
                raise PrivateChatNotFoundError('That course chat was not found.')
    return get_course_chat(lib, course['id'], clean_chat_id, today=today)


def set_course_chat_level(
    lib: Any,
    course_id: str,
    chat_id: str,
    level: str,
    *,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Switch the model level for one unlinked course chat."""
    course = _resolve_course(lib, course_id)
    if course.get('archived'):
        raise PrivateChatConflictError(
            'This course is archived. Restore the course before changing the model level.'
        )
    clean_chat_id = validate_chat_id(chat_id)
    reconcile_chat_link_journals(lib, chat_id=clean_chat_id, raise_on_incomplete=True)
    state_dir = Path(lib.state)
    cfg = read_assistant_config(state_dir)
    chosen_level = validate_chat_level(level, cfg=cfg)
    ts = now()
    with _chat_store_lock(state_dir):
        if not _db_exists_for_update(state_dir):
            raise PrivateChatNotFoundError('That course chat was not found.')
        with _open_chat_db_rw(state_dir) as conn:
            cursor = conn.execute(
                'UPDATE chats SET level = ?, updated_at = ? '
                "WHERE id = ? AND home_kind = 'course' AND course_id = ?",
                (chosen_level, ts, clean_chat_id, course['id']),
            )
            if cursor.rowcount == 0:
                _raise_if_linked_course_chat(conn, course['id'], clean_chat_id, action='updated')
                raise PrivateChatNotFoundError('That course chat was not found.')
    return get_course_chat(lib, course['id'], clean_chat_id, today=today)


def delete_course_chat(
    lib: Any,
    course_id: str,
    chat_id: str,
    *,
    confirmed: bool = False,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Delete an unlinked course chat ONLY after the Course's retention period ends and confirmation is given."""
    from ..projects import ProjectNotFoundError, _decorate_course, _require_course, load_store
    from ..work_records import _work_records_writer, evaluate_course_chat_retention

    clean_course_id = validate_course_id(course_id)
    clean_chat_id = validate_chat_id(chat_id)
    if confirmed is not True:
        raise PrivateChatError('Confirm deletion before removing this course chat.')

    state_dir = Path(lib.state)
    with _work_records_writer(lib):
        with chat_exclusive_mutation_lease(
            [clean_chat_id],
            state_dir=state_dir,
            conflict_message='Stop the in-progress reply before deleting this course chat.',
        ):
            _reconcile_chat_link_journals_locked(lib, chat_id=clean_chat_id, raise_on_incomplete=True)
            store = load_store(lib)
            try:
                raw_course = _require_course(store, clean_course_id)
            except ProjectNotFoundError as exc:
                raise PrivateChatNotFoundError(str(exc)) from None
            course = _decorate_course(store, raw_course)
            retention = evaluate_course_chat_retention(course, today=today)
            if retention['deletion_blocked']:
                raise PrivateChatConflictError(
                    str(retention['block_reason']),
                    code=str(retention['block_code'] or 'course_retention_active'),
                )
            with _chat_store_lock(state_dir):
                if not _db_exists_for_update(state_dir):
                    raise PrivateChatNotFoundError('That course chat was not found.')
                with _open_chat_db_rw(state_dir) as conn:
                    row = conn.execute(
                        "SELECT id, title FROM chats WHERE id = ? AND home_kind = 'course' AND course_id = ?",
                        (clean_chat_id, clean_course_id),
                    ).fetchone()
                    if row is None:
                        _raise_if_linked_course_chat(conn, clean_course_id, clean_chat_id, action='deleted')
                        raise PrivateChatNotFoundError('That course chat was not found.')
                    link_row = conn.execute(
                        'SELECT project_id FROM chat_project_links WHERE chat_id = ? LIMIT 1',
                        (clean_chat_id,),
                    ).fetchone()
                    if link_row is not None:
                        raise PrivateChatConflictError(
                            'This course chat has been linked to a project and cannot be deleted.',
                            code='chat_linked',
                        )
                    deleted_title = str(row['title'])
                    conn.execute('DELETE FROM chat_selection_suggestions WHERE chat_id = ?', (clean_chat_id,))
                    conn.execute('DELETE FROM chat_turns WHERE chat_id = ?', (clean_chat_id,))
                    conn.execute(
                        "DELETE FROM chats WHERE id = ? AND home_kind = 'course' AND course_id = ?",
                        (clean_chat_id, clean_course_id),
                    )
    return {
        'ok': True,
        'deleted_id': clean_chat_id,
        'deleted_title': deleted_title,
        'message': f'Deleted course chat “{deleted_title}”.',
    }


def course_chat_workspace_view(
    lib: Any,
    course_id: str,
    *,
    chat_id: str | None = None,
    today: dt.date | None = None,
    keychain: KeychainBackend | None = None,
) -> dict[str, Any]:
    """Read-only workspace snapshot for ``/courses/{course_id}/chat`` and JSON API."""
    from ..projects import list_projects
    from ..work_records import evaluate_course_chat_retention

    course = _resolve_course(lib, course_id)
    state_dir = Path(lib.state)
    reconcile_error = ''
    try:
        reconcile_chat_link_journals(lib)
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

    retention = evaluate_course_chat_retention(course, today=today)
    archived = bool(course.get('archived'))

    chats_unavailable = bool(reconcile_error)
    chats_error = reconcile_error
    chats: list[dict[str, Any]] = []
    linked_chats: list[dict[str, Any]] = []
    active_chat: dict[str, Any] | None = None
    if not chats_unavailable:
        try:
            listed = list_course_chats(lib, course['id'], today=today, include_linked=True)
            assert isinstance(listed, tuple)
            chats, linked_chats = listed
            if chat_id is not None:
                active_chat = get_course_chat(lib, course['id'], chat_id, today=today)
        except (PrivateChatNotFoundError, PrivateChatConflictError):
            raise
        except PrivateChatStorageError as exc:
            chats_unavailable = True
            chats_error = str(exc)

    course_projects: list[dict[str, Any]] = []
    try:
        for proj in list_projects(lib, course_id=course['id'], include_archived=False):
            course_projects.append({
                'id': str(proj['id']),
                'title': str(proj.get('title') or proj['id']),
                'course_id': course['id'],
                'course_title': str(course.get('title') or course['id']),
                'work_record_enabled': bool(proj.get('work_record_enabled')),
            })
    except (ValueError, OSError):
        pass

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

    policy = resolve_chat_policy_for_course(course)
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
    )
    blocker_reason = ''
    if archived:
        blocker_reason = 'This course is archived. Restore it on the course page before sending messages.'
    elif forbid_all_ai_reason is not None:
        blocker_reason = forbid_all_ai_reason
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
        'course': {
            'id': course['id'],
            'title': str(course.get('title') or course['id']),
            'term': str(course.get('term') or ''),
            'archived': archived,
            'retain_until': course.get('retain_until'),
            'retention': retention,
        },
        'policy': policy,
        'chats': chats,
        'linked_chats': linked_chats,
        'course_projects': course_projects,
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
            'instruction_version': COURSE_BASE_INSTRUCTIONS_VERSION,
            'instruction_doc_path': BASE_INSTRUCTIONS_DOC_PATH,
            'catalog_version': catalog.catalog_version,
        },
        'budget': budget_meter,
    }


# ------------------------------------------------------------------
# Course chat tree loading, sending, branching, and regenerating
# ------------------------------------------------------------------


def _load_course_chat_tree(
    lib: Any,
    course_id: str,
    chat_id: str,
) -> tuple[dict[str, Any], list[sqlite3.Row], dict[str, sqlite3.Row], int, dict[str, str | None]]:
    """Load an unlinked course chat and its complete turn tree (read-only)."""
    from .chat import _PLACEHOLDER_NUM_RE

    state_dir = Path(lib.state)
    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        raise PrivateChatNotFoundError('That course chat was not found.')
    try:
        with conn:
            chat_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
            if 'course_id' not in chat_cols:
                raise PrivateChatNotFoundError('That course chat was not found.')
            select_expr = _select_course_chat_cols_expr(chat_cols)
            chat_row = conn.execute(
                f'SELECT {select_expr} '
                "FROM chats WHERE id = ? AND home_kind = 'course' AND course_id = ?",
                (chat_id, course_id),
            ).fetchone()
            if chat_row is None:
                _raise_if_linked_course_chat(conn, course_id, chat_id, action='continued')
                raise PrivateChatNotFoundError('That course chat was not found.')
            turn_rows = _select_project_turn_rows_ro(conn, chat_id)
    except (PrivateChatNotFoundError, PrivateChatConflictError):
        raise
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Course chat history could not be read: {exc}') from None

    max_placeholder_num = 0
    conversation_restore: dict[str, str | None] = {}
    row_by_id: dict[str, sqlite3.Row] = {}
    for row in turn_rows:
        row_by_id[str(row['id'])] = row
        for txt_field in (row['provider_content'], row['content']):
            if isinstance(txt_field, str):
                for m in _PLACEHOLDER_NUM_RE.finditer(txt_field):
                    max_placeholder_num = max(max_placeholder_num, int(m.group(1)))
        if row['restore_map_json']:
            parsed_rm = _parse_optional_json_dict(row['restore_map_json'], 'Turn restore map')
            if isinstance(parsed_rm, Mapping):
                rm_max = _merge_placeholder_entries(conversation_restore, parsed_rm)
                max_placeholder_num = max(max_placeholder_num, rm_max)

    chat_meta = {
        'id': str(chat_row['id']),
        'course_id': course_id,
        'title': str(chat_row['title']),
        'title_custom': bool(chat_row['title_custom']),
        'level': str(chat_row['level']),
        'created_at': str(chat_row['created_at']),
        'updated_at': str(chat_row['updated_at']),
    }
    return chat_meta, turn_rows, row_by_id, max_placeholder_num + 1, conversation_restore


def _lookup_course_request_turns(
    lib: Any,
    course_id: str,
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
            chat_row = conn.execute(
                "SELECT 1 FROM chats WHERE id = ? AND home_kind = 'course' AND course_id = ?",
                (chat_id, course_id),
            ).fetchone()
            if chat_row is None:
                return None, None
            rows = conn.execute(
                'SELECT * FROM chat_turns WHERE chat_id = ? AND request_id = ? ORDER BY turn_index ASC',
                (chat_id, request_id),
            ).fetchall()
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Course chat replay check failed: {exc}') from None
    if not rows:
        return None, None
    saved_fp = str(rows[0]['request_fingerprint'] or '')
    if saved_fp and saved_fp != fingerprint:
        raise PrivateChatConflictError(
            'That request_id was already used for a different message in this course chat.'
        )
    user_turn = None
    asst_turn = None
    for r in rows:
        ser = _serialize_project_turn_row(r)
        if ser['role'] == 'user':
            user_turn = ser
        elif ser['role'] == 'assistant':
            asst_turn = ser
    return user_turn, asst_turn


def _persist_course_user_turn(
    lib: Any,
    *,
    course_id: str,
    chat_id: str,
    turn_id: str,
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
    user_restore_map: Mapping[str, str] | None,
    user_created_at: str,
    history_provider_updates: Mapping[str, str] | None,
) -> dict[str, Any]:
    state_dir = Path(lib.state)
    og_json = json.dumps(user_outgoing_meta, ensure_ascii=False) if user_outgoing_meta is not None else None
    rm_json = json.dumps(dict(user_restore_map), ensure_ascii=False) if user_restore_map else None
    with _chat_store_lock(state_dir):
        with _open_chat_db_rw(state_dir) as conn:
            chat_row = conn.execute(
                "SELECT id, title, title_custom FROM chats WHERE id = ? AND home_kind = 'course' AND course_id = ?",
                (chat_id, course_id),
            ).fetchone()
            if chat_row is None:
                _raise_if_linked_course_chat(conn, course_id, chat_id, action='continued')
                raise PrivateChatNotFoundError('That course chat was not found.')
            if history_provider_updates:
                for prev_tid, sanitized in history_provider_updates.items():
                    conn.execute(
                        'UPDATE chat_turns SET provider_content = ? WHERE id = ? AND chat_id = ?',
                        (sanitized, prev_tid, chat_id),
                    )
            max_row = conn.execute(
                'SELECT COALESCE(MAX(turn_index), 0) AS max_idx FROM chat_turns WHERE chat_id = ?',
                (chat_id,),
            ).fetchone()
            next_idx = (int(max_row['max_idx']) if max_row is not None else 0) + 1
            conn.execute(
                'INSERT INTO chat_turns('
                'id, chat_id, turn_index, role, content, provider_content, provider, model, '
                'requested_model, level, instruction_version, status, finish_reason, request_id, '
                'request_fingerprint, usage_json, cost_usd, cost_basis, outgoing_check_json, '
                'restore_map_json, parent_turn_id, replaces_turn_id, regenerates_turn_id, '
                'reply_received, status_reason, work_record_entry_id, work_record_seq, '
                'work_record_recorded, linked_after_the_fact, linked_at, link_entry_id, '
                'policy_declines_json, created_at'
                ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    turn_id,
                    chat_id,
                    next_idx,
                    'user',
                    user_content,
                    user_provider_content,
                    provider,
                    requested_model,
                    requested_model,
                    level,
                    COURSE_BASE_INSTRUCTIONS_VERSION,
                    'completed',
                    None,
                    request_id,
                    request_fingerprint,
                    None,
                    None,
                    None,
                    og_json,
                    rm_json,
                    parent_turn_id,
                    replaces_turn_id,
                    None,
                    1,
                    None,
                    None,
                    None,
                    0,
                    0,
                    None,
                    None,
                    None,
                    user_created_at,
                ),
            )
            next_title = str(chat_row['title'])
            if next_idx == 1 and not bool(chat_row['title_custom']) and next_title == DEFAULT_COURSE_CHAT_TITLE:
                next_title = _auto_title_from_text(user_provider_content)
            conn.execute(
                'UPDATE chats SET title = ?, updated_at = ? WHERE id = ?',
                (next_title, user_created_at, chat_id),
            )
            saved = conn.execute('SELECT * FROM chat_turns WHERE id = ?', (turn_id,)).fetchone()
    return _serialize_project_turn_row(saved)


def _persist_course_assistant_turn(
    lib: Any,
    *,
    course_id: str,
    chat_id: str,
    turn_id: str,
    assistant_content: str,
    assistant_provider_content: str,
    provider: str,
    requested_model: str,
    reported_model: str,
    level: ChatLevel,
    status: str,
    reply_received: bool,
    status_reason: str | None,
    finish_reason: str | None,
    parent_turn_id: str,
    regenerates_turn_id: str | None,
    request_id: str,
    request_fingerprint: str,
    usage: dict[str, Any] | None,
    settlement: AssistantBudgetSettlement | None,
    assistant_outgoing_meta: dict[str, Any] | None,
    policy_declines: Sequence[Mapping[str, Any]],
    assistant_created_at: str,
    history_provider_updates: Mapping[str, str] | None = None,
    new_restore_map: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    state_dir = Path(lib.state)
    usage_json = json.dumps(usage, ensure_ascii=False) if usage is not None else None
    og_json = json.dumps(assistant_outgoing_meta, ensure_ascii=False) if assistant_outgoing_meta is not None else None
    rm_json = json.dumps(dict(new_restore_map), ensure_ascii=False) if new_restore_map else None
    declines_json = json.dumps([dict(d) for d in policy_declines], ensure_ascii=False) if policy_declines else None
    cost_usd = format(settlement.dollars, 'f') if settlement is not None else None
    cost_basis = settlement.cost_basis if settlement is not None else None
    clean_reason = _clip_status_reason(status_reason) if status_reason else None
    with _chat_store_lock(state_dir):
        with _open_chat_db_rw(state_dir) as conn:
            chat_row = conn.execute(
                "SELECT id FROM chats WHERE id = ? AND home_kind = 'course' AND course_id = ?",
                (chat_id, course_id),
            ).fetchone()
            if chat_row is None:
                _raise_if_linked_course_chat(conn, course_id, chat_id, action='continued')
                raise PrivateChatNotFoundError('That course chat was not found.')
            if history_provider_updates:
                for prev_tid, sanitized in history_provider_updates.items():
                    conn.execute(
                        'UPDATE chat_turns SET provider_content = ? WHERE id = ? AND chat_id = ?',
                        (sanitized, prev_tid, chat_id),
                    )
            max_row = conn.execute(
                'SELECT COALESCE(MAX(turn_index), 0) AS max_idx FROM chat_turns WHERE chat_id = ?',
                (chat_id,),
            ).fetchone()
            next_idx = (int(max_row['max_idx']) if max_row is not None else 0) + 1
            conn.execute(
                'INSERT INTO chat_turns('
                'id, chat_id, turn_index, role, content, provider_content, provider, model, '
                'requested_model, level, instruction_version, status, finish_reason, request_id, '
                'request_fingerprint, usage_json, cost_usd, cost_basis, outgoing_check_json, '
                'restore_map_json, parent_turn_id, replaces_turn_id, regenerates_turn_id, '
                'reply_received, status_reason, work_record_entry_id, work_record_seq, '
                'work_record_recorded, linked_after_the_fact, linked_at, link_entry_id, '
                'policy_declines_json, created_at'
                ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    turn_id,
                    chat_id,
                    next_idx,
                    'assistant',
                    assistant_content,
                    assistant_provider_content,
                    provider,
                    reported_model,
                    requested_model,
                    level,
                    COURSE_BASE_INSTRUCTIONS_VERSION,
                    status,
                    finish_reason,
                    request_id,
                    request_fingerprint,
                    usage_json,
                    cost_usd,
                    cost_basis,
                    og_json,
                    rm_json,
                    parent_turn_id,
                    None,
                    regenerates_turn_id,
                    1 if reply_received else 0,
                    clean_reason,
                    None,
                    None,
                    0,
                    0,
                    None,
                    None,
                    declines_json,
                    assistant_created_at,
                ),
            )
            conn.execute(
                'UPDATE chats SET updated_at = ? WHERE id = ?',
                (assistant_created_at, chat_id),
            )
            saved = conn.execute('SELECT * FROM chat_turns WHERE id = ?', (turn_id,)).fetchone()
    chat_full = get_course_chat(lib, course_id, chat_id)
    return chat_full, _serialize_project_turn_row(saved)


def _run_course_outgoing_checks(
    lib: Any,
    *,
    policy: Mapping[str, Any],
    history_entries: list[tuple[str, ChatMessage]],
    message_text: str | None,
    normalized_decision: str | None,
    normalized_match_decisions: dict[str, str] | None,
    next_placeholder_num: int,
    conversation_restore: dict[str, str | None],
    is_cancelled: Any,
) -> dict[str, Any]:
    """Fail-closed outgoing-text check across history, current message, course title, and syllabus statement."""
    from ..outgoing_check import (
        OutgoingCheckBypassProhibitedError,
        OutgoingCheckError,
        apply_outgoing_decisions,
        check_outgoing_text,
    )

    history_checks: list[tuple[int, str, ChatMessage, dict[str, Any]]] = []
    last_check_id = ''
    last_coverage: dict[str, Any] = {}
    for idx, (tid, hist_msg) in enumerate(history_entries):
        if is_cancelled():
            return {'cancelled': True}
        chk = check_outgoing_text(
            lib,
            text=hist_msg.content,
            input_kind='chat_message',
            project_id=None,
            record_events=False,
            producer='reading_room_ui',
        )
        last_check_id = str(chk['check_id'])
        last_coverage = dict(chk['coverage'])
        if chk['coverage'].get('incomplete') or chk['truncated']:
            raise OutgoingCheckError(
                'This outgoing-text check hit a safety limit while re-checking conversation history.'
            )
        if chk['match_count'] > 0:
            history_checks.append((idx, tid, hist_msg, chk))

    msg_check: dict[str, Any] | None = None
    if message_text is not None:
        if is_cancelled():
            return {'cancelled': True}
        msg_check = check_outgoing_text(
            lib,
            text=message_text,
            input_kind='chat_message',
            project_id=None,
            record_events=False,
            producer='reading_room_ui',
        )
        last_check_id = str(msg_check['check_id'])
        last_coverage = dict(msg_check['coverage'])
        if msg_check['coverage'].get('incomplete') or msg_check['truncated']:
            raise OutgoingCheckError(
                'This outgoing-text check hit a safety limit and could not verify every candidate passage. '
                'Split the message into smaller parts and try again.'
            )

    policy_checks: list[tuple[str, str, str, dict[str, Any]]] = []
    for field_key, prefix, loc_label in (
        ('scope_title', 'pol_course_', 'Course title'),
        ('syllabus_ai_statement', 'pol_syl_', 'Course syllabus AI statement'),
    ):
        raw_pol_text = str(policy.get(field_key) or '').strip()
        if not raw_pol_text:
            continue
        if is_cancelled():
            return {'cancelled': True}
        p_check = check_outgoing_text(
            lib,
            text=raw_pol_text,
            input_kind='chat_message',
            project_id=None,
            record_events=False,
            producer='reading_room_ui',
        )
        if not last_check_id:
            last_check_id = str(p_check['check_id'])
            last_coverage = dict(p_check['coverage'])
        if p_check['coverage'].get('incomplete') or p_check['truncated']:
            raise OutgoingCheckError(
                f'This outgoing-text check hit a safety limit while checking the {loc_label.lower()}. '
                'Shorten the policy text before sending.'
            )
        if p_check['match_count'] > 0:
            policy_checks.append((field_key, prefix, loc_label, p_check))

    if is_cancelled():
        return {'cancelled': True}

    combined_matches: list[dict[str, Any]] = []
    history_prefix_map: dict[int, str] = {}
    for hist_idx, _tid, _hist_msg, h_check in history_checks:
        prefix = f'hist_{hist_idx}_'
        history_prefix_map[hist_idx] = prefix
        for m in h_check['matches']:
            cloned = dict(m)
            cloned['match_id'] = f'{prefix}{m["match_id"]}'
            if isinstance(m.get('span'), Mapping):
                cloned_span = dict(m['span'])
                cloned_span['draft_location'] = f'Earlier turn {hist_idx + 1}'
                cloned['span'] = cloned_span
            combined_matches.append(cloned)
    if msg_check is not None and msg_check['match_count'] > 0:
        for m in msg_check['matches']:
            combined_matches.append(dict(m))
    for _field_key, prefix, loc_label, p_check in policy_checks:
        for m in p_check['matches']:
            cloned = dict(m)
            cloned['match_id'] = f'{prefix}{m["match_id"]}'
            if isinstance(m.get('span'), Mapping):
                cloned_span = dict(m['span'])
                cloned_span['draft_location'] = loc_label
                cloned['span'] = cloned_span
            combined_matches.append(cloned)

    outbound_history: list[ChatMessage] = [msg for _tid, msg in history_entries]
    history_provider_updates: dict[str, str] = {}
    outbound_policy = dict(policy)
    new_restore_compact: dict[str, str] = {}
    prepared_text = message_text if message_text is not None else ''
    local_user_content = message_text if message_text is not None else ''
    outgoing_meta: dict[str, Any] | None = None

    if combined_matches:
        if normalized_decision is None and not normalized_match_decisions:
            return {
                'cancelled': False,
                'prompt_required': True,
                'outgoing_check': _outgoing_prompt_payload_from_matches(
                    check_id=last_check_id,
                    matches=combined_matches,
                    coverage=last_coverage,
                ),
            }

        if normalized_match_decisions is not None:
            valid_ids = {str(m['match_id']) for m in combined_matches}
            unknown_ids = sorted(set(normalized_match_decisions.keys()) - valid_ids)
            if unknown_ids:
                raise OutgoingCheckError(f"Unknown match_id(s) in match_decisions: {', '.join(unknown_ids)}.")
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

        for hist_idx, tid, hist_msg, h_check in history_checks:
            prefix = history_prefix_map[hist_idx]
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
            sanitized_h = str(applied_h['prepared_text']).strip() or '[Earlier turn text removed before sending]'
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

        if msg_check is not None and msg_check['match_count'] > 0:
            msg_match_decisions: dict[str, str] | None = None
            if normalized_match_decisions is not None:
                msg_ids = {str(m['match_id']) for m in msg_check['matches']}
                scoped_msg = {k: v for k, v in normalized_match_decisions.items() if k in msg_ids}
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
            sanitized_pol = str(applied_p['prepared_text']).strip()
            outbound_policy[field_key] = sanitized_pol
            if field_key == 'scope_title':
                outbound_policy['course_title'] = sanitized_pol
            total_withheld += int(applied_p['withheld_count'])
            total_removed += int(applied_p['removed_count'])
            if applied_p['decision'] in ('withhold', 'remove', 'mixed'):
                decisions_seen.add(str(applied_p['decision']))
            p_compact = _compact_restore_map_payload(applied_p.get('restore_map'))
            if p_compact:
                new_restore_compact.update(p_compact)
                max_used = _merge_placeholder_entries(conversation_restore, p_compact)
                cursor_placeholder = max(cursor_placeholder, max_used + 1)

        if message_text is not None and not prepared_text.strip():
            raise PrivateChatError(
                'Removing the matched Local only text left nothing to send. '
                'Edit your message before trying again.'
            )

        summary_decision = (
            next(iter(decisions_seen))
            if len(decisions_seen) == 1
            else 'mixed'
        )
        outgoing_meta = _summarize_outgoing_for_turn(
            check_id=last_check_id,
            decision=summary_decision,
            matches=combined_matches,
            withheld_count=total_withheld,
            removed_count=total_removed,
        )

    return {
        'cancelled': False,
        'prompt_required': False,
        'outbound_history': outbound_history,
        'history_provider_updates': history_provider_updates,
        'outbound_policy': outbound_policy,
        'prepared_text': prepared_text,
        'local_user_content': local_user_content,
        'new_restore_compact': new_restore_compact,
        'outgoing_meta': outgoing_meta,
    }


def stream_course_chat_message(
    lib: Any,
    course_id: str,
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
    """Send or edit-and-resend one course chat prompt governed by the Course's AI policy and activity rules."""
    clean_course_id = validate_course_id(course_id)
    clean_chat_id = validate_chat_id(chat_id)
    clean_message = validate_chat_message(message)
    clean_req_id = validate_request_id(request_id) if request_id is not None else uid('chat_req')
    explicit_parent = validate_turn_id(parent_turn_id, 'parent turn') if parent_turn_id is not None else None
    explicit_replaces = validate_turn_id(replaces_turn_id, 'replaced turn') if replaces_turn_id is not None else None
    normalized_decision, normalized_match_decisions = _normalize_outgoing_decision_inputs(
        outgoing_decision,
        match_decisions,
    )

    state_dir = Path(lib.state)
    active_req = _register_active_request(
        clean_chat_id,
        clean_req_id,
        state_dir=state_dir,
    )
    if cancel_event is not None and cancel_event.is_set():
        active_req.cancel()

    def _is_cancelled() -> bool:
        return active_req.cancel_event.is_set() or (cancel_event is not None and cancel_event.is_set())

    active_budget = budget if budget is not None else AssistantBudget(state_dir)
    user_turn_id = uid('turn')
    asst_turn_id = uid('turn')
    user_created_at = now()
    user_turn_saved: dict[str, Any] | None = None
    policy: dict[str, Any] = {}
    outbound_policy: dict[str, Any] = {}
    provider_id = 'openai'
    requested_model_id = ''
    level_label = 'Everyday'
    target_level: ChatLevel = 'everyday'
    fingerprint = ''
    conversation_restore: dict[str, str | None] = {}
    streamed_parts: list[str] = []
    turn_state: dict[str, Any] = {
        'current_reservation': None,
        'current_pricing': None,
        'current_reservation_dispatched': False,
        'settlements': [],
        'usages': [],
        'recorded_declines': [],
    }

    def _stopped_pre_dispatch_event(settlement: AssistantBudgetSettlement | None = None) -> dict[str, Any]:
        return {
            'type': 'stopped',
            'dispatched': False,
            'request_id': clean_req_id,
            'message': 'Stopped before sending. Nothing was sent or charged.',
            'chat': get_course_chat(lib, clean_course_id, clean_chat_id),
            'user_turn': user_turn_saved,
            'assistant_turn': None,
            'policy': policy or None,
            'budget': assistant_budget_meter(lib),
            'settlement': settlement.to_dict() if settlement is not None else None,
        }

    outbound_policy: dict[str, Any] = {}

    def _finalized_declines(*, reply_text: str, reply_received: bool) -> list[dict[str, Any]]:
        if not turn_state['recorded_declines']:
            return []
        return finalize_decline_syllabus_quoting(
            turn_state['recorded_declines'],
            reply_text=reply_text,
            reply_received=reply_received,
            syllabus_statement=str(outbound_policy.get('syllabus_ai_statement') or ''),
        )

    try:
        reconcile_chat_link_journals(lib, chat_id=clean_chat_id, raise_on_incomplete=True)
        course = _resolve_course(lib, clean_course_id)
        if course.get('archived'):
            raise PrivateChatConflictError(
                'This course is archived. Restore the course before sending messages.'
            )
        policy = resolve_chat_policy_for_course(course)
        assert_chat_scope_allows_ai(policy)
        expected_policy_fp = policy_instruction_fingerprint(policy)

        chat_meta, turn_rows, row_by_id, next_placeholder_num, conversation_restore = _load_course_chat_tree(
            lib, clean_course_id, clean_chat_id
        )

        if explicit_replaces is not None:
            target_row = row_by_id.get(explicit_replaces)
            if target_row is None:
                raise PrivateChatError('The prompt you chose to edit and resend was not found in this course chat.')
            if str(target_row['role']) != 'user':
                raise PrivateChatError('Only author prompts can be edited and resent.')
            target_parent = (
                str(target_row['parent_turn_id'])
                if target_row['parent_turn_id'] is not None and str(target_row['parent_turn_id']).strip()
                else None
            )
            if explicit_parent is not None and explicit_parent != target_parent:
                raise PrivateChatError('Edited prompt parent_turn_id must match the original prompt’s parent turn.')
            resolved_parent_id = target_parent
            resolved_replaces_id = explicit_replaces
        elif explicit_parent is not None:
            parent_row = row_by_id.get(explicit_parent)
            if parent_row is None:
                raise PrivateChatError('The selected parent turn was not found in this course chat.')
            if str(parent_row['role']) != 'assistant':
                raise PrivateChatError('A new author prompt must follow an assistant reply turn.')
            resolved_parent_id = explicit_parent
            resolved_replaces_id = None
        else:
            raw_turns_ser = [_serialize_project_turn_row(r) for r in turn_rows]
            latest_path, _all_t, _lids, _bc, _rc = _annotate_project_turns(raw_turns_ser)
            resolved_parent_id = None
            for item in reversed(latest_path):
                if item['role'] == 'assistant':
                    resolved_parent_id = str(item['id'])
                    break
            resolved_replaces_id = None

        raw_cfg = read_assistant_config(state_dir)
        target_level = (
            validate_chat_level(level, cfg=raw_cfg)
            if level is not None and str(level).strip()
            else validate_chat_level(chat_meta['level'], cfg=raw_cfg)
        )
        fingerprint = _project_request_fingerprint(
            kind='course_send',
            project_id=clean_course_id,
            chat_id=clean_chat_id,
            message=clean_message,
            level=target_level,
            parent_turn_id=explicit_parent,
            replaces_turn_id=explicit_replaces,
            target_turn_id=None,
            outgoing_decision=normalized_decision,
            match_decisions=normalized_match_decisions,
        )

        existing_user, existing_asst = _lookup_course_request_turns(
            lib, clean_course_id, clean_chat_id, clean_req_id, fingerprint
        )
        if existing_user is not None and existing_asst is not None:
            chat_now = get_course_chat(lib, clean_course_id, clean_chat_id)
            meter_now = assistant_budget_meter(lib)
            saved_status = str(existing_asst.get('status') or 'completed')
            if saved_status == 'stopped':
                yield {
                    'type': 'stopped',
                    'dispatched': True,
                    'replayed': True,
                    'request_id': clean_req_id,
                    'message': str(
                        existing_asst.get('status_reason')
                        or 'Stopped early. Budget settlement was already recorded for this request.'
                    ),
                    'chat': chat_now,
                    'user_turn': existing_user,
                    'assistant_turn': existing_asst,
                    'policy': policy,
                    'budget': meter_now,
                    'settlement': None,
                }
                return
            if saved_status in ('failed', 'interrupted'):
                yield {
                    'type': 'error',
                    'status_code': 502,
                    'code': 'request_failed',
                    'error': str(
                        existing_asst.get('status_reason')
                        or 'The earlier assistant request did not receive a reply.'
                    ),
                    'replayed': True,
                    'request_id': clean_req_id,
                    'chat': chat_now,
                    'user_turn': existing_user,
                    'assistant_turn': existing_asst,
                    'policy': policy,
                    'budget': meter_now,
                }
                return
            yield {
                'type': 'done',
                'request_id': clean_req_id,
                'replayed': True,
                'chat': chat_now,
                'user_turn': existing_user,
                'assistant_turn': existing_asst,
                'policy': policy,
                'budget': meter_now,
                'settlement': None,
            }
            return
        if existing_user is not None:
            raise PrivateChatConflictError(
                'That prompt was already sent with this request_id. Start a new message or regenerate instead.'
            )

        if _is_cancelled():
            yield _stopped_pre_dispatch_event()
            return

        cfg, active_settings_model, secret = require_assistant_allowed(
            lib,
            keychain=keychain,
            level=target_level,
        )
        model_info = _resolve_chat_model(cfg, target_level)
        provider_id = str(model_info['provider'])
        requested_model_id = str(model_info['model_id'])
        level_label = str(model_info['level_label'])

        yield {
            'type': 'status',
            'stage': 'checking',
            'message': 'Checking message and course policy against Local only books…',
            'request_id': clean_req_id,
            'provider': provider_id,
            'model': requested_model_id,
            'level': target_level,
            'level_label': level_label,
        }

        history_entries = _ancestor_provider_history(row_by_id, resolved_parent_id)
        og_result = _run_course_outgoing_checks(
            lib,
            policy=policy,
            history_entries=history_entries,
            message_text=clean_message,
            normalized_decision=normalized_decision,
            normalized_match_decisions=normalized_match_decisions,
            next_placeholder_num=next_placeholder_num,
            conversation_restore=conversation_restore,
            is_cancelled=_is_cancelled,
        )
        if og_result.get('cancelled'):
            yield _stopped_pre_dispatch_event()
            return
        if og_result.get('prompt_required'):
            yield {
                'type': 'outgoing_check_required',
                'allow_send_anyway': False,
                'outgoing_check': og_result['outgoing_check'],
                'policy': policy,
                'request_id': clean_req_id,
            }
            return

        outbound_history = list(og_result['outbound_history'])
        history_provider_updates = dict(og_result['history_provider_updates'])
        outbound_policy = dict(og_result['outbound_policy'])
        prepared_text = str(og_result['prepared_text'])
        local_user_content = str(og_result['local_user_content'])
        new_restore_compact = dict(og_result['new_restore_compact'])
        user_outgoing_meta = og_result['outgoing_meta']

        latest_course_pre = _resolve_course(lib, clean_course_id)
        if latest_course_pre.get('archived'):
            raise PrivateChatConflictError(
                'This course is archived. Restore the course before sending messages.'
            )
        latest_policy_pre = resolve_chat_policy_for_course(latest_course_pre)
        assert_chat_scope_allows_ai(latest_policy_pre)
        if policy_instruction_fingerprint(latest_policy_pre) != expected_policy_fp:
            raise PrivateChatConflictError(
                'This course’s AI policy changed while preparing your message. '
                'Review the updated rules and send again.',
                code='policy_changed',
            )

        scoped_system_prompt = build_scoped_chat_instructions(
            outbound_policy,
            base_text=COURSE_BASE_INSTRUCTIONS_TEXT,
        )
        decline_tool = build_activity_decline_tool(outbound_policy)
        completion_messages = (*outbound_history, ChatMessage(role='user', content=prepared_text))
        completion_request = CompletionRequest(
            model=requested_model_id,
            messages=completion_messages,
            system_prompt=scoped_system_prompt,
            tools=(decline_tool,) if decline_tool is not None else (),
            structured_output=None,
            max_output_tokens=int(model_info['default_max_output_tokens']),
        )

        provider_adapter = _resolve_adapter(lib, provider_id, adapter)
        validate_fn = getattr(provider_adapter, 'validate_request', None)
        if callable(validate_fn):
            validate_fn(completion_request)
        validate_sendable_completion_request(completion_request)

        expected_pricing = resolve_request_pricing(cfg, active_settings_model, completion_request)

        def _recheck_course_scope() -> None:
            latest_c = _resolve_course(lib, clean_course_id)
            if latest_c.get('archived'):
                raise PrivateChatConflictError(
                    'This course is archived. Restore the course before sending messages.'
                )
            latest_p = resolve_chat_policy_for_course(latest_c)
            assert_chat_scope_allows_ai(latest_p)
            if policy_instruction_fingerprint(latest_p) != expected_policy_fp:
                raise PrivateChatConflictError(
                    'This course’s AI policy changed while preparing your message. '
                    'Review the updated rules and send again.',
                    code='policy_changed',
                )

        def _recheck_under_lock() -> None:
            if _is_cancelled():
                raise ChatRequestCancelledError('Stopped before sending.', dispatched=False)
            require_paid_requests_allowed('In-app AI assistant request')
            _recheck_course_scope()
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
        budget_request_id = _course_budget_request_id('course_chat', clean_course_id, clean_chat_id, clean_req_id)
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
            rel = _finalize_reservation_once(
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
            yield _stopped_pre_dispatch_event(rel)
            return

        _recheck_under_lock()

        user_turn_saved = _persist_course_user_turn(
            lib,
            course_id=clean_course_id,
            chat_id=clean_chat_id,
            turn_id=user_turn_id,
            user_content=local_user_content,
            user_provider_content=prepared_text,
            provider=provider_id,
            requested_model=requested_model_id,
            level=target_level,
            parent_turn_id=resolved_parent_id,
            replaces_turn_id=resolved_replaces_id,
            request_id=clean_req_id,
            request_fingerprint=fingerprint,
            user_outgoing_meta=user_outgoing_meta,
            user_restore_map=new_restore_compact or None,
            user_created_at=user_created_at,
            history_provider_updates=history_provider_updates or None,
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
            raise ChatRequestCancelledError('Stopped before sending to provider.', dispatched=False, partial_text='')
        _recheck_under_lock()

        turn_result: dict[str, Any] | None = None
        for item in _run_provider_turn_with_declines(
            lib=lib,
            clean_pid=clean_course_id,
            state_dir=state_dir,
            cfg=cfg,
            active_settings_model=active_settings_model,
            provider_adapter=provider_adapter,
            completion_request=completion_request,
            secret=secret,
            stream=stream,
            active_req=active_req,
            active_budget=active_budget,
            is_cancelled=_is_cancelled,
            streamed_parts=streamed_parts,
            level_label=level_label,
            clean_req_id=clean_req_id,
            budget_request_id=budget_request_id,
            provider_id=provider_id,
            requested_model_id=requested_model_id,
            policy=outbound_policy,
            turn_state=turn_state,
            recheck_scope=_recheck_course_scope,
        ):
            if isinstance(item, tuple) and item[0] == '__turn_result__':
                turn_result = item[1]
            else:
                assert isinstance(item, dict)
                yield item

        assert turn_result is not None
        final_response: CompletionResponse = turn_result['response']
        raw_reply_text = str(turn_result['provider_reply_text'])
        combined_usage = _combine_token_usage(turn_state['usages'])
        settlement = _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)

        local_reply_text = raw_reply_text
        asst_outgoing_meta: dict[str, Any] | None = None
        if raw_reply_text and conversation_restore:
            restored_text, restored_cnt = _restore_conversation_placeholders(raw_reply_text, conversation_restore)
            if restored_cnt > 0:
                local_reply_text = restored_text
                asst_outgoing_meta = {'restored_withheld_count': restored_cnt}

        final_declines = _finalized_declines(reply_text=raw_reply_text, reply_received=True)
        chat_full, asst_turn_saved = _persist_course_assistant_turn(
            lib,
            course_id=clean_course_id,
            chat_id=clean_chat_id,
            turn_id=asst_turn_id,
            assistant_content=local_reply_text,
            assistant_provider_content=raw_reply_text,
            provider=final_response.provider or provider_id,
            requested_model=requested_model_id,
            reported_model=final_response.model or requested_model_id,
            level=target_level,
            status='completed',
            reply_received=True,
            status_reason=None,
            finish_reason=final_response.finish_reason,
            parent_turn_id=user_turn_id,
            regenerates_turn_id=None,
            request_id=clean_req_id,
            request_fingerprint=fingerprint,
            usage=combined_usage.to_dict() if combined_usage is not None else None,
            settlement=settlement,
            assistant_outgoing_meta=asst_outgoing_meta,
            policy_declines=final_declines,
            assistant_created_at=now(),
        )
        yield {
            'type': 'done',
            'request_id': clean_req_id,
            'replayed': False,
            'chat': chat_full,
            'user_turn': user_turn_saved,
            'assistant_turn': asst_turn_saved,
            'policy': policy,
            'budget': assistant_budget_meter(lib),
            'settlement': settlement.to_dict() if settlement is not None else None,
        }

    except ChatRequestCancelledError as exc:
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        if open_res is not None and open_pricing is not None:
            if not exc.dispatched and not active_req.dispatched:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='release',
                    cost_basis='released_pre_dispatch',
                    note='Stopped by user before sending to provider.',
                )
            elif exc.usage is not None:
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
                    cost_basis='uncertain_cancelled',
                    note='Stopped after dispatch; conservative reservation retained.',
                )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            if exc.usage is not None:
                turn_state['usages'].append(exc.usage)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False

        combined_usage = _combine_token_usage(turn_state['usages'])
        settlement = _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
        if not exc.dispatched and not active_req.dispatched:
            if user_turn_saved is not None:
                chat_full, asst_turn_saved = _persist_course_assistant_turn(
                    lib,
                    course_id=clean_course_id,
                    chat_id=clean_chat_id,
                    turn_id=asst_turn_id,
                    assistant_content='',
                    assistant_provider_content='',
                    provider=provider_id,
                    requested_model=requested_model_id,
                    reported_model=requested_model_id,
                    level=target_level,
                    status='stopped',
                    reply_received=False,
                    status_reason='Stopped before sending to provider.',
                    finish_reason='cancelled',
                    parent_turn_id=user_turn_id,
                    regenerates_turn_id=None,
                    request_id=clean_req_id,
                    request_fingerprint=fingerprint,
                    usage=None,
                    settlement=settlement,
                    assistant_outgoing_meta=None,
                    policy_declines=[],
                    assistant_created_at=now(),
                )
                yield {
                    'type': 'stopped',
                    'dispatched': False,
                    'request_id': clean_req_id,
                    'message': 'Stopped before sending. Nothing was sent or charged.',
                    'chat': chat_full,
                    'user_turn': user_turn_saved,
                    'assistant_turn': asst_turn_saved,
                    'policy': policy or None,
                    'budget': assistant_budget_meter(lib),
                    'settlement': settlement.to_dict() if settlement is not None else None,
                }
            else:
                yield _stopped_pre_dispatch_event(settlement)
            return

        raw_partial = exc.partial_text if exc.partial_text else ''.join(streamed_parts)
        reply_received = bool(raw_partial.strip())
        partial_provider = raw_partial if reply_received else ''
        display_partial = partial_provider
        asst_og_meta: dict[str, Any] | None = None
        if conversation_restore and partial_provider:
            restored_text, restored_cnt = _restore_conversation_placeholders(partial_provider, conversation_restore)
            if restored_cnt > 0:
                display_partial = restored_text
                asst_og_meta = {'restored_withheld_count': restored_cnt}
        stop_reason = (
            'Stopped early while receiving the reply (partial reply saved).'
            if reply_received
            else 'Stopped after sending; no reply text had arrived.'
        )
        chat_full, asst_turn_saved = _persist_course_assistant_turn(
            lib,
            course_id=clean_course_id,
            chat_id=clean_chat_id,
            turn_id=asst_turn_id,
            assistant_content=display_partial,
            assistant_provider_content=partial_provider,
            provider=provider_id,
            requested_model=requested_model_id,
            reported_model=exc.reported_model or requested_model_id,
            level=target_level,
            status='stopped',
            reply_received=reply_received,
            status_reason=stop_reason,
            finish_reason='cancelled',
            parent_turn_id=user_turn_id,
            regenerates_turn_id=None,
            request_id=clean_req_id,
            request_fingerprint=fingerprint,
            usage=combined_usage.to_dict() if combined_usage is not None else None,
            settlement=settlement,
            assistant_outgoing_meta=asst_og_meta,
            policy_declines=_finalized_declines(reply_text=partial_provider, reply_received=reply_received),
            assistant_created_at=now(),
        )
        yield {
            'type': 'stopped',
            'dispatched': True,
            'request_id': clean_req_id,
            'message': stop_reason,
            'chat': chat_full,
            'user_turn': user_turn_saved,
            'assistant_turn': asst_turn_saved,
            'policy': policy or None,
            'budget': assistant_budget_meter(lib),
            'settlement': settlement.to_dict() if settlement is not None else None,
        }
        return

    except ProviderError as exc:
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        if open_res is not None and open_pricing is not None:
            if exc.usage is not None:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='settle',
                    usage=exc.usage,
                )
            elif exc.uncertain_cost:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='uncertain',
                    cost_basis='uncertain_timeout' if exc.code == 'timeout' else 'uncertain_error',
                    note=f'{exc.code}: conservative reservation retained.',
                )
            else:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='release',
                    cost_basis='released_error',
                    note=f'{exc.code}: provider rejected request; reservation released.',
                )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            if exc.usage is not None:
                turn_state['usages'].append(exc.usage)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False

        combined_usage = _combine_token_usage(turn_state['usages'])
        settlement = _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
        if user_turn_saved is not None:
            raw_partial = ''.join(streamed_parts)
            reply_received = bool(raw_partial.strip())
            partial_provider = raw_partial if reply_received else ''
            display_partial = partial_provider
            asst_og_meta = None
            if conversation_restore and partial_provider:
                restored_text, restored_cnt = _restore_conversation_placeholders(partial_provider, conversation_restore)
                if restored_cnt > 0:
                    display_partial = restored_text
                    asst_og_meta = {'restored_withheld_count': restored_cnt}
            chat_full, asst_turn_saved = _persist_course_assistant_turn(
                lib,
                course_id=clean_course_id,
                chat_id=clean_chat_id,
                turn_id=asst_turn_id,
                assistant_content=display_partial,
                assistant_provider_content=partial_provider,
                provider=exc.provider or provider_id,
                requested_model=requested_model_id,
                reported_model=exc.model or requested_model_id,
                level=target_level,
                status='failed',
                reply_received=reply_received,
                status_reason=str(exc),
                finish_reason='error',
                parent_turn_id=user_turn_id,
                regenerates_turn_id=None,
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                usage=combined_usage.to_dict() if combined_usage is not None else None,
                settlement=settlement,
                assistant_outgoing_meta=asst_og_meta,
                policy_declines=_finalized_declines(reply_text=partial_provider, reply_received=reply_received),
                assistant_created_at=now(),
            )
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', user_turn_saved)
            setattr(exc, 'recorded_assistant_turn', asst_turn_saved)
            setattr(exc, 'recorded_policy', policy)
        raise

    except BaseException as exc:
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        if open_res is not None and open_pricing is not None:
            if not turn_state.get('current_reservation_dispatched'):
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
        if user_turn_saved is not None and active_req.dispatched:
            combined_usage = _combine_token_usage(turn_state['usages'])
            settlement = _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
            raw_partial = ''.join(streamed_parts)
            reply_received = bool(raw_partial.strip())
            partial_provider = raw_partial if reply_received else ''
            display_partial = partial_provider
            if conversation_restore and partial_provider:
                restored_text, _ = _restore_conversation_placeholders(partial_provider, conversation_restore)
                display_partial = restored_text
            try:
                _persist_course_assistant_turn(
                    lib,
                    course_id=clean_course_id,
                    chat_id=clean_chat_id,
                    turn_id=asst_turn_id,
                    assistant_content=display_partial,
                    assistant_provider_content=partial_provider,
                    provider=provider_id,
                    requested_model=requested_model_id,
                    reported_model=requested_model_id,
                    level=target_level,
                    status='interrupted',
                    reply_received=reply_received,
                    status_reason=(
                        'Request interrupted before the reply finished (partial reply saved).'
                        if reply_received
                        else 'Request interrupted before a reply arrived.'
                    ),
                    finish_reason='interrupted',
                    parent_turn_id=user_turn_id,
                    regenerates_turn_id=None,
                    request_id=clean_req_id,
                    request_fingerprint=fingerprint,
                    usage=combined_usage.to_dict() if combined_usage is not None else None,
                    settlement=settlement,
                    assistant_outgoing_meta=None,
                    policy_declines=_finalized_declines(reply_text=partial_provider, reply_received=reply_received),
                    assistant_created_at=now(),
                )
            except Exception:
                pass
        raise

    finally:
        _unregister_active_request(active_req)


def send_course_chat_message(
    lib: Any,
    course_id: str,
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
    """All-at-once (non-streaming) course chat message send."""
    final_event: dict[str, Any] | None = None
    for event in stream_course_chat_message(
        lib,
        course_id,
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
        if ev_type in ('outgoing_check_required', 'done', 'stopped', 'error'):
            final_event = event
    if final_event is None:
        raise PrivateChatError('The course chat request ended without producing a result.')
    if final_event['type'] == 'outgoing_check_required':
        return {
            'status': 'outgoing_check_required',
            'allow_send_anyway': False,
            'outgoing_check': final_event['outgoing_check'],
            'request_id': final_event['request_id'],
            'chat': None,
            'user_turn': None,
            'assistant_turn': None,
            'budget': None,
            'policy': final_event.get('policy'),
            'settlement': None,
            'message': 'Review matched Local only text before sending.',
        }
    if final_event['type'] == 'stopped':
        return {
            'status': 'stopped',
            'allow_send_anyway': False,
            'outgoing_check': None,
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
            'request_id': final_event.get('request_id') or request_id or '',
            'chat': final_event.get('chat'),
            'user_turn': final_event.get('user_turn'),
            'assistant_turn': final_event.get('assistant_turn'),
            'budget': final_event.get('budget'),
            'policy': final_event.get('policy'),
            'settlement': None,
            'message': str(final_event.get('error') or 'The course chat request failed.'),
        }
    return {
        'status': 'completed',
        'allow_send_anyway': False,
        'outgoing_check': None,
        'request_id': final_event.get('request_id') or final_event['assistant_turn']['request_id'] or '',
        'chat': final_event['chat'],
        'user_turn': final_event['user_turn'],
        'assistant_turn': final_event['assistant_turn'],
        'budget': final_event['budget'],
        'policy': final_event.get('policy'),
        'settlement': final_event['settlement'],
        'message': 'Assistant replied.',
    }


def stream_course_chat_regenerate(
    lib: Any,
    course_id: str,
    chat_id: str,
    target_turn_id: str,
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
    """Append a regenerated assistant branch turn inside a course chat without overwriting earlier replies."""
    clean_course_id = validate_course_id(course_id)
    clean_chat_id = validate_chat_id(chat_id)
    clean_target_id = validate_turn_id(target_turn_id, 'target turn')
    clean_req_id = validate_request_id(request_id) if request_id is not None else uid('chat_req')
    normalized_decision, normalized_match_decisions = _normalize_outgoing_decision_inputs(
        outgoing_decision,
        match_decisions,
    )

    state_dir = Path(lib.state)
    active_req = _register_active_request(clean_chat_id, clean_req_id, state_dir=state_dir)
    if cancel_event is not None and cancel_event.is_set():
        active_req.cancel()

    def _is_cancelled() -> bool:
        return active_req.cancel_event.is_set() or (cancel_event is not None and cancel_event.is_set())

    active_budget = budget if budget is not None else AssistantBudget(state_dir)
    asst_turn_id = uid('turn')
    policy: dict[str, Any] = {}
    outbound_policy: dict[str, Any] = {}
    provider_id = 'openai'
    requested_model_id = ''
    level_label = 'Everyday'
    target_level: ChatLevel = 'everyday'
    fingerprint = ''
    parent_user_id = ''
    regenerates_id: str | None = None
    user_turn_ser: dict[str, Any] | None = None
    conversation_restore: dict[str, str | None] = {}
    history_provider_updates: dict[str, str] = {}
    new_restore_compact: dict[str, str] = {}
    regen_outgoing_meta: dict[str, Any] | None = None
    streamed_parts: list[str] = []
    turn_state: dict[str, Any] = {
        'current_reservation': None,
        'current_pricing': None,
        'current_reservation_dispatched': False,
        'settlements': [],
        'usages': [],
        'recorded_declines': [],
    }

    def _stopped_pre_dispatch_event(settlement: AssistantBudgetSettlement | None = None) -> dict[str, Any]:
        return {
            'type': 'stopped',
            'dispatched': False,
            'request_id': clean_req_id,
            'message': 'Stopped before regenerating. Nothing was sent or charged.',
            'chat': get_course_chat(lib, clean_course_id, clean_chat_id),
            'user_turn': user_turn_ser,
            'assistant_turn': None,
            'policy': policy or None,
            'budget': assistant_budget_meter(lib),
            'settlement': settlement.to_dict() if settlement is not None else None,
        }

    outbound_policy: dict[str, Any] = {}

    def _finalized_declines(*, reply_text: str, reply_received: bool) -> list[dict[str, Any]]:
        if not turn_state['recorded_declines']:
            return []
        return finalize_decline_syllabus_quoting(
            turn_state['recorded_declines'],
            reply_text=reply_text,
            reply_received=reply_received,
            syllabus_statement=str(outbound_policy.get('syllabus_ai_statement') or ''),
        )

    try:
        reconcile_chat_link_journals(lib, chat_id=clean_chat_id, raise_on_incomplete=True)
        course = _resolve_course(lib, clean_course_id)
        if course.get('archived'):
            raise PrivateChatConflictError(
                'This course is archived. Restore the course before regenerating a reply.'
            )
        policy = resolve_chat_policy_for_course(course)
        assert_chat_scope_allows_ai(policy)
        expected_policy_fp = policy_instruction_fingerprint(policy)

        chat_meta, _turn_rows, row_by_id, next_placeholder_num, conversation_restore = _load_course_chat_tree(
            lib, clean_course_id, clean_chat_id
        )
        target_row = row_by_id.get(clean_target_id)
        if target_row is None:
            raise PrivateChatError('The selected turn was not found in this course chat.')
        if str(target_row['role']) == 'assistant':
            parent_user_id = str(target_row['parent_turn_id'] or '')
            if not parent_user_id or parent_user_id not in row_by_id:
                raise PrivateChatError('Cannot regenerate an assistant reply without its parent author prompt.')
            user_row = row_by_id[parent_user_id]
            regenerates_id = clean_target_id
        else:
            parent_user_id = clean_target_id
            user_row = target_row
            regenerates_id = None
            for cand in row_by_id.values():
                if str(cand['role']) == 'assistant' and str(cand['parent_turn_id'] or '') == parent_user_id:
                    regenerates_id = str(cand['id'])
        user_turn_ser = _serialize_project_turn_row(user_row)

        raw_cfg = read_assistant_config(state_dir)
        target_level = (
            validate_chat_level(level, cfg=raw_cfg)
            if level is not None and str(level).strip()
            else validate_chat_level(chat_meta['level'], cfg=raw_cfg)
        )
        fingerprint = _project_request_fingerprint(
            kind='course_regenerate',
            project_id=clean_course_id,
            chat_id=clean_chat_id,
            message=str(user_row['provider_content']),
            level=target_level,
            parent_turn_id=parent_user_id,
            replaces_turn_id=None,
            target_turn_id=clean_target_id,
            outgoing_decision=normalized_decision,
            match_decisions=normalized_match_decisions,
        )
        _existing_user, existing_asst = _lookup_course_request_turns(
            lib, clean_course_id, clean_chat_id, clean_req_id, fingerprint
        )
        if existing_asst is not None:
            chat_now = get_course_chat(lib, clean_course_id, clean_chat_id)
            meter_now = assistant_budget_meter(lib)
            saved_status = str(existing_asst.get('status') or 'completed')
            if saved_status == 'stopped':
                yield {
                    'type': 'stopped',
                    'dispatched': True,
                    'replayed': True,
                    'request_id': clean_req_id,
                    'message': str(
                        existing_asst.get('status_reason')
                        or 'Stopped early. Budget settlement was already recorded for this request.'
                    ),
                    'chat': chat_now,
                    'user_turn': user_turn_ser,
                    'assistant_turn': existing_asst,
                    'policy': policy,
                    'budget': meter_now,
                    'settlement': None,
                }
                return
            if saved_status in ('failed', 'interrupted'):
                yield {
                    'type': 'error',
                    'status_code': 502,
                    'code': 'request_failed',
                    'error': str(
                        existing_asst.get('status_reason')
                        or 'The earlier assistant request did not receive a reply.'
                    ),
                    'replayed': True,
                    'request_id': clean_req_id,
                    'chat': chat_now,
                    'user_turn': user_turn_ser,
                    'assistant_turn': existing_asst,
                    'policy': policy,
                    'budget': meter_now,
                }
                return
            yield {
                'type': 'done',
                'request_id': clean_req_id,
                'replayed': True,
                'chat': chat_now,
                'user_turn': user_turn_ser,
                'assistant_turn': existing_asst,
                'policy': policy,
                'budget': meter_now,
                'settlement': None,
            }
            return

        if _is_cancelled():
            yield _stopped_pre_dispatch_event()
            return

        cfg, active_settings_model, secret = require_assistant_allowed(
            lib,
            keychain=keychain,
            level=target_level,
        )
        model_info = _resolve_chat_model(cfg, target_level)
        provider_id = str(model_info['provider'])
        requested_model_id = str(model_info['model_id'])
        level_label = str(model_info['level_label'])

        yield {
            'type': 'status',
            'stage': 'checking',
            'message': 'Checking conversation history and course policy against Local only books…',
            'request_id': clean_req_id,
            'provider': provider_id,
            'model': requested_model_id,
            'level': target_level,
            'level_label': level_label,
        }

        user_parent_id = (
            str(user_row['parent_turn_id'])
            if user_row['parent_turn_id'] is not None and str(user_row['parent_turn_id']).strip()
            else None
        )
        prompt_provider_text = str(user_row['provider_content'])
        history_entries = _ancestor_provider_history(row_by_id, user_parent_id)
        og_result = _run_course_outgoing_checks(
            lib,
            policy=policy,
            history_entries=history_entries,
            message_text=prompt_provider_text,
            normalized_decision=normalized_decision,
            normalized_match_decisions=normalized_match_decisions,
            next_placeholder_num=next_placeholder_num,
            conversation_restore=conversation_restore,
            is_cancelled=_is_cancelled,
        )
        if og_result.get('cancelled'):
            yield _stopped_pre_dispatch_event()
            return
        if og_result.get('prompt_required'):
            yield {
                'type': 'outgoing_check_required',
                'allow_send_anyway': False,
                'outgoing_check': og_result['outgoing_check'],
                'policy': policy,
                'request_id': clean_req_id,
            }
            return

        outbound_history = list(og_result['outbound_history'])
        prepared_prompt = str(og_result['prepared_text'] or prompt_provider_text)
        history_provider_updates = dict(og_result['history_provider_updates'])
        if prepared_prompt != prompt_provider_text:
            history_provider_updates[parent_user_id] = prepared_prompt
        outbound_policy = dict(og_result['outbound_policy'])
        new_restore_compact = dict(og_result['new_restore_compact'])
        regen_outgoing_meta = og_result['outgoing_meta']

        latest_course_pre = _resolve_course(lib, clean_course_id)
        if latest_course_pre.get('archived'):
            raise PrivateChatConflictError(
                'This course is archived. Restore the course before regenerating a reply.'
            )
        latest_policy_pre = resolve_chat_policy_for_course(latest_course_pre)
        assert_chat_scope_allows_ai(latest_policy_pre)
        if policy_instruction_fingerprint(latest_policy_pre) != expected_policy_fp:
            raise PrivateChatConflictError(
                'This course’s AI policy changed while preparing this regeneration. '
                'Review the updated rules and try again.',
                code='policy_changed',
            )

        scoped_system_prompt = build_scoped_chat_instructions(
            outbound_policy,
            base_text=COURSE_BASE_INSTRUCTIONS_TEXT,
        )
        decline_tool = build_activity_decline_tool(outbound_policy)
        completion_request = CompletionRequest(
            model=requested_model_id,
            messages=(*outbound_history, ChatMessage(role='user', content=prepared_prompt)),
            system_prompt=scoped_system_prompt,
            tools=(decline_tool,) if decline_tool is not None else (),
            structured_output=None,
            max_output_tokens=int(model_info['default_max_output_tokens']),
        )

        provider_adapter = _resolve_adapter(lib, provider_id, adapter)
        validate_fn = getattr(provider_adapter, 'validate_request', None)
        if callable(validate_fn):
            validate_fn(completion_request)
        validate_sendable_completion_request(completion_request)

        expected_pricing = resolve_request_pricing(cfg, active_settings_model, completion_request)

        def _recheck_course_scope() -> None:
            latest_c = _resolve_course(lib, clean_course_id)
            if latest_c.get('archived'):
                raise PrivateChatConflictError(
                    'This course is archived. Restore the course before regenerating a reply.'
                )
            latest_p = resolve_chat_policy_for_course(latest_c)
            assert_chat_scope_allows_ai(latest_p)
            if policy_instruction_fingerprint(latest_p) != expected_policy_fp:
                raise PrivateChatConflictError(
                    'This course’s AI policy changed while preparing this regeneration. '
                    'Review the updated rules and try again.',
                    code='policy_changed',
                )

        def _recheck_under_lock() -> None:
            if _is_cancelled():
                raise ChatRequestCancelledError('Stopped before regenerating.', dispatched=False)
            require_paid_requests_allowed('In-app AI assistant request')
            _recheck_course_scope()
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
            latest_pricing = resolve_request_pricing(
                latest_cfg,
                active_model_selection(latest_cfg),
                completion_request,
            )
            if latest_pricing != expected_pricing:
                raise PrivateChatError(
                    'AI assistant model pricing changed while preparing this reply. Please try again.'
                )

        if _is_cancelled():
            yield _stopped_pre_dispatch_event()
            return

        require_paid_requests_allowed('In-app AI assistant request')
        budget_request_id = _course_budget_request_id('course_chat_regen', clean_course_id, clean_chat_id, clean_req_id)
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
            rel = _finalize_reservation_once(
                active_req,
                active_budget,
                reservation,
                pricing,
                action='release',
                cost_basis='released_pre_dispatch',
                note='Stopped by user before regenerating.',
            )
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False
            yield _stopped_pre_dispatch_event(rel)
            return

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
            raise ChatRequestCancelledError('Stopped before regenerating.', dispatched=False, partial_text='')
        _recheck_under_lock()

        turn_result: dict[str, Any] | None = None
        for item in _run_provider_turn_with_declines(
            lib=lib,
            clean_pid=clean_course_id,
            state_dir=state_dir,
            cfg=cfg,
            active_settings_model=active_settings_model,
            provider_adapter=provider_adapter,
            completion_request=completion_request,
            secret=secret,
            stream=stream,
            active_req=active_req,
            active_budget=active_budget,
            is_cancelled=_is_cancelled,
            streamed_parts=streamed_parts,
            level_label=level_label,
            clean_req_id=clean_req_id,
            budget_request_id=budget_request_id,
            provider_id=provider_id,
            requested_model_id=requested_model_id,
            policy=outbound_policy,
            turn_state=turn_state,
            recheck_scope=_recheck_course_scope,
        ):
            if isinstance(item, tuple) and item[0] == '__turn_result__':
                turn_result = item[1]
            else:
                assert isinstance(item, dict)
                yield item

        assert turn_result is not None
        final_response: CompletionResponse = turn_result['response']
        raw_reply_text = str(turn_result['provider_reply_text'])
        combined_usage = _combine_token_usage(turn_state['usages'])
        settlement = _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)

        local_reply_text = raw_reply_text
        asst_outgoing_meta = dict(regen_outgoing_meta) if regen_outgoing_meta else None
        if raw_reply_text and conversation_restore:
            restored_text, restored_cnt = _restore_conversation_placeholders(raw_reply_text, conversation_restore)
            if restored_cnt > 0:
                local_reply_text = restored_text
                if asst_outgoing_meta is None:
                    asst_outgoing_meta = {'restored_withheld_count': restored_cnt}
                else:
                    asst_outgoing_meta['restored_withheld_count'] = restored_cnt

        final_declines = _finalized_declines(reply_text=raw_reply_text, reply_received=True)
        chat_full, asst_turn_saved = _persist_course_assistant_turn(
            lib,
            course_id=clean_course_id,
            chat_id=clean_chat_id,
            turn_id=asst_turn_id,
            assistant_content=local_reply_text,
            assistant_provider_content=raw_reply_text,
            provider=final_response.provider or provider_id,
            requested_model=requested_model_id,
            reported_model=final_response.model or requested_model_id,
            level=target_level,
            status='completed',
            reply_received=True,
            status_reason=None,
            finish_reason=final_response.finish_reason,
            parent_turn_id=parent_user_id,
            regenerates_turn_id=regenerates_id,
            request_id=clean_req_id,
            request_fingerprint=fingerprint,
            usage=combined_usage.to_dict() if combined_usage is not None else None,
            settlement=settlement,
            assistant_outgoing_meta=asst_outgoing_meta,
            policy_declines=final_declines,
            assistant_created_at=now(),
            history_provider_updates=history_provider_updates or None,
            new_restore_map=new_restore_compact or None,
        )
        yield {
            'type': 'done',
            'request_id': clean_req_id,
            'replayed': False,
            'chat': chat_full,
            'user_turn': user_turn_ser,
            'assistant_turn': asst_turn_saved,
            'policy': policy,
            'budget': assistant_budget_meter(lib),
            'settlement': settlement.to_dict() if settlement is not None else None,
        }

    except ChatRequestCancelledError as exc:
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        if open_res is not None and open_pricing is not None:
            if not exc.dispatched and not active_req.dispatched:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='release',
                    cost_basis='released_pre_dispatch',
                    note='Stopped by user before regenerating.',
                )
            elif exc.usage is not None:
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
                    cost_basis='uncertain_cancelled',
                    note='Stopped after dispatch; conservative reservation retained.',
                )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            if exc.usage is not None:
                turn_state['usages'].append(exc.usage)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False

        combined_usage = _combine_token_usage(turn_state['usages'])
        settlement = _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
        if not exc.dispatched and not active_req.dispatched:
            yield _stopped_pre_dispatch_event(settlement)
            return

        raw_partial = exc.partial_text if exc.partial_text else ''.join(streamed_parts)
        reply_received = bool(raw_partial.strip())
        partial_provider = raw_partial if reply_received else ''
        display_partial = partial_provider
        asst_og_meta = dict(regen_outgoing_meta) if regen_outgoing_meta else None
        if conversation_restore and partial_provider:
            restored_text, restored_cnt = _restore_conversation_placeholders(partial_provider, conversation_restore)
            if restored_cnt > 0:
                display_partial = restored_text
                if asst_og_meta is None:
                    asst_og_meta = {'restored_withheld_count': restored_cnt}
                else:
                    asst_og_meta['restored_withheld_count'] = restored_cnt
        stop_reason = (
            'Stopped early while regenerating the reply (partial reply saved).'
            if reply_received
            else 'Stopped after sending regenerate request; no reply text had arrived.'
        )
        chat_full, asst_turn_saved = _persist_course_assistant_turn(
            lib,
            course_id=clean_course_id,
            chat_id=clean_chat_id,
            turn_id=asst_turn_id,
            assistant_content=display_partial,
            assistant_provider_content=partial_provider,
            provider=provider_id,
            requested_model=requested_model_id,
            reported_model=exc.reported_model or requested_model_id,
            level=target_level,
            status='stopped',
            reply_received=reply_received,
            status_reason=stop_reason,
            finish_reason='cancelled',
            parent_turn_id=parent_user_id,
            regenerates_turn_id=regenerates_id,
            request_id=clean_req_id,
            request_fingerprint=fingerprint,
            usage=combined_usage.to_dict() if combined_usage is not None else None,
            settlement=settlement,
            assistant_outgoing_meta=asst_og_meta,
            policy_declines=_finalized_declines(reply_text=partial_provider, reply_received=reply_received),
            assistant_created_at=now(),
            history_provider_updates=history_provider_updates or None,
            new_restore_map=new_restore_compact or None,
        )
        yield {
            'type': 'stopped',
            'dispatched': True,
            'request_id': clean_req_id,
            'message': stop_reason,
            'chat': chat_full,
            'user_turn': user_turn_ser,
            'assistant_turn': asst_turn_saved,
            'policy': policy or None,
            'budget': assistant_budget_meter(lib),
            'settlement': settlement.to_dict() if settlement is not None else None,
        }
        return

    except ProviderError as exc:
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        if open_res is not None and open_pricing is not None:
            if exc.usage is not None:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='settle',
                    usage=exc.usage,
                )
            elif exc.uncertain_cost:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='uncertain',
                    cost_basis='uncertain_timeout' if exc.code == 'timeout' else 'uncertain_error',
                    note=f'{exc.code}: conservative reservation retained.',
                )
            else:
                s_fin = _finalize_reservation_once(
                    active_req,
                    active_budget,
                    open_res,
                    open_pricing,
                    action='release',
                    cost_basis='released_error',
                    note=f'{exc.code}: provider rejected request; reservation released.',
                )
            if s_fin is not None:
                turn_state['settlements'].append(s_fin)
            if exc.usage is not None:
                turn_state['usages'].append(exc.usage)
            turn_state['current_reservation'] = None
            turn_state['current_pricing'] = None
            turn_state['current_reservation_dispatched'] = False

        combined_usage = _combine_token_usage(turn_state['usages'])
        settlement = _combine_settlements(turn_state['settlements'], combined_usage=combined_usage)
        if parent_user_id and active_req.dispatched:
            raw_partial = ''.join(streamed_parts)
            reply_received = bool(raw_partial.strip())
            partial_provider = raw_partial if reply_received else ''
            display_partial = partial_provider
            if conversation_restore and partial_provider:
                restored_text, _ = _restore_conversation_placeholders(partial_provider, conversation_restore)
                display_partial = restored_text
            chat_full, asst_turn_saved = _persist_course_assistant_turn(
                lib,
                course_id=clean_course_id,
                chat_id=clean_chat_id,
                turn_id=asst_turn_id,
                assistant_content=display_partial,
                assistant_provider_content=partial_provider,
                provider=exc.provider or provider_id,
                requested_model=requested_model_id,
                reported_model=exc.model or requested_model_id,
                level=target_level,
                status='failed',
                reply_received=reply_received,
                status_reason=str(exc),
                finish_reason='error',
                parent_turn_id=parent_user_id,
                regenerates_turn_id=regenerates_id,
                request_id=clean_req_id,
                request_fingerprint=fingerprint,
                usage=combined_usage.to_dict() if combined_usage is not None else None,
                settlement=settlement,
                assistant_outgoing_meta=regen_outgoing_meta,
                policy_declines=_finalized_declines(reply_text=partial_provider, reply_received=reply_received),
                assistant_created_at=now(),
                history_provider_updates=history_provider_updates or None,
                new_restore_map=new_restore_compact or None,
            )
            setattr(exc, 'recorded_chat', chat_full)
            setattr(exc, 'recorded_user_turn', user_turn_ser)
            setattr(exc, 'recorded_assistant_turn', asst_turn_saved)
            setattr(exc, 'recorded_policy', policy)
        raise

    except BaseException as exc:
        open_res = turn_state.get('current_reservation')
        open_pricing = turn_state.get('current_pricing')
        if open_res is not None and open_pricing is not None:
            if not turn_state.get('current_reservation_dispatched'):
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
        raise

    finally:
        _unregister_active_request(active_req)


def regenerate_course_chat_reply(
    lib: Any,
    course_id: str,
    chat_id: str,
    target_turn_id: str,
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
    """All-at-once course chat reply regeneration."""
    final_event: dict[str, Any] | None = None
    for event in stream_course_chat_regenerate(
        lib,
        course_id,
        chat_id,
        target_turn_id,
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
        if ev_type in ('outgoing_check_required', 'done', 'stopped', 'error'):
            final_event = event
    if final_event is None:
        raise PrivateChatError('The course chat regenerate request ended without producing a result.')
    if final_event['type'] == 'outgoing_check_required':
        return {
            'status': 'outgoing_check_required',
            'allow_send_anyway': False,
            'outgoing_check': final_event['outgoing_check'],
            'request_id': final_event['request_id'],
            'chat': None,
            'user_turn': None,
            'assistant_turn': None,
            'budget': None,
            'policy': final_event.get('policy'),
            'settlement': None,
            'message': 'Review matched Local only text before regenerating.',
        }
    if final_event['type'] == 'stopped':
        return {
            'status': 'stopped',
            'allow_send_anyway': False,
            'outgoing_check': None,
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
        'request_id': final_event.get('request_id') or final_event['assistant_turn']['request_id'] or '',
        'chat': final_event['chat'],
        'user_turn': final_event['user_turn'],
        'assistant_turn': final_event['assistant_turn'],
        'budget': final_event['budget'],
        'policy': final_event.get('policy'),
        'settlement': final_event['settlement'],
        'message': 'Assistant replied.',
    }


# ------------------------------------------------------------------
# Crash-safe whole-chat linking & Start-project-from-chat engine
# ------------------------------------------------------------------


def _normalize_turn_for_link(
    row: sqlite3.Row,
    *,
    chat_id: str,
    chat_title: str,
    source_home_kind: str,
    source_course_id: str | None,
    linked_at: str,
    link_entry_id: str,
    last_user_turn_id: str | None,
    last_assistant_turn_id: str | None,
) -> dict[str, Any]:
    """Build normalized SQLite + work-record payloads for one turn of a whole chat being linked."""
    turn_id = str(row['id'])
    turn_index = int(row['turn_index'])
    role = str(row['role'])
    provider_content = str(row['provider_content'] or '')
    provider = str(row['provider'] or 'openai')
    model = str(row['model'] or '')
    requested_model = str(row['requested_model'] or model)
    level = str(row['level'] or 'everyday')
    if level not in ('everyday', 'careful', 'custom'):
        level = 'everyday'
    instruction_version = str(row['instruction_version'] or COURSE_BASE_INSTRUCTIONS_VERSION)
    raw_req = str(row['request_id'] or '').strip()
    turn_request_id = raw_req if raw_req else f'linked_{turn_id}'
    original_timestamp = str(row['created_at'])
    raw_parent = str(row['parent_turn_id']).strip() if row['parent_turn_id'] is not None else ''
    raw_replaces = str(row['replaces_turn_id']).strip() if row['replaces_turn_id'] is not None else ''
    raw_regen = str(row['regenerates_turn_id']).strip() if row['regenerates_turn_id'] is not None else ''
    outgoing_check = _parse_optional_json_dict(row['outgoing_check_json'], 'turn outgoing check')
    if outgoing_check is not None:
        # Strip any disallowed raw-text keys defensively; outgoing_check is wording-free metadata.
        outgoing_check = dict(outgoing_check)
    raw_cost_usd = str(row['cost_usd']) if row['cost_usd'] is not None else None
    raw_cost_basis = str(row['cost_basis']) if row['cost_basis'] is not None else None
    raw_finish = str(row['finish_reason']) if row['finish_reason'] is not None else None
    raw_declines = _parse_policy_declines_json(row['policy_declines_json'])

    turn_entry_id = f'wre_{hashlib.sha256(f"link_turn:{link_entry_id}:{turn_id}".encode("utf-8")).hexdigest()[:20]}'

    if role == 'user':
        if raw_parent:
            parent_id: str | None = raw_parent
        elif source_home_kind == 'private' and not raw_replaces:
            parent_id = last_assistant_turn_id
        else:
            parent_id = None
        replaces_id = raw_replaces if raw_replaces else None
        regenerates_id = None
        wr_status = 'sent'
        sqlite_status = 'completed'
        reply_received = True
        status_reason = None
        entry_type = 'assistant_chat_user_turn'
        actor_dict = Actor.user('Author', 'author').to_dict()
        action_phrase = 'author prompt edited and resent' if replaces_id else 'author prompt sent'
        summary = _clip_entry_summary(
            f'Assistant chat “{chat_title}”: {action_phrase} (turn {turn_index}, linked after the fact).'
        )
        details: dict[str, Any] = {
            'chat_id': chat_id,
            'chat_title': chat_title,
            'turn_id': turn_id,
            'turn_index': turn_index,
            'role': 'user',
            'status': wr_status,
            'content': provider_content,
            'provider': provider,
            'model': model,
            'requested_model': requested_model,
            'level': level,
            'instruction_version': instruction_version,
            'request_id': turn_request_id,
            'linked_after_the_fact': True,
            'linked_at': linked_at,
            'link_entry_id': link_entry_id,
            'source_home_kind': source_home_kind,
        }
        if source_home_kind == 'course' and source_course_id:
            details['source_course_id'] = source_course_id
        if parent_id is not None:
            details['parent_turn_id'] = parent_id
        if replaces_id is not None:
            details['replaces_turn_id'] = replaces_id
        if outgoing_check is not None:
            details['outgoing_check'] = outgoing_check
        decline_plans: list[dict[str, Any]] = []
    else:
        parent_id = raw_parent if raw_parent else last_user_turn_id
        if not parent_id:
            raise PrivateChatError(
                f'Cannot link chat {chat_id!r} because assistant turn {turn_id!r} has no preceding author prompt.'
            )
        replaces_id = None
        regenerates_id = raw_regen if raw_regen else None
        raw_status = str(row['status'] or 'completed')
        if raw_status == 'error':
            wr_status = 'failed'
        elif raw_status in ASSISTANT_CHAT_ASSISTANT_STATUSES:
            wr_status = raw_status
        else:
            wr_status = 'failed'
        sqlite_status = wr_status
        has_text = bool(provider_content.strip())
        raw_rr = row['reply_received']
        reply_received = has_text if raw_rr is None else (bool(raw_rr) and has_text)
        if wr_status == 'completed' and not reply_received:
            wr_status = 'interrupted'
            sqlite_status = 'interrupted'
        raw_reason = str(row['status_reason']).strip() if row['status_reason'] is not None else ''
        if wr_status != 'completed' and not raw_reason:
            if wr_status == 'stopped':
                raw_reason = 'Stopped early before reply finished.'
            elif wr_status == 'interrupted':
                raw_reason = 'Assistant request was interrupted before a reply finished.'
            else:
                raw_reason = 'Assistant request failed.'
        status_reason = _clip_status_reason(raw_reason) if raw_reason else None
        recorded_content = provider_content if reply_received else ''

        decline_plans = []
        decline_entry_ids: list[str] = []
        for idx_dec, dec in enumerate(raw_declines):
            dec_eid = (
                f'wre_{hashlib.sha256(f"link_decline:{link_entry_id}:{turn_id}:{idx_dec}".encode("utf-8")).hexdigest()[:20]}'
            )
            decline_entry_ids.append(dec_eid)
            rule_key = str(dec.get('rule') or '')
            rule_lbl = str(dec.get('rule_label') or rule_key)
            pol_src = str(dec.get('policy_source') or 'course')
            dec_details: dict[str, Any] = {
                'chat_id': chat_id,
                'chat_title': chat_title,
                'turn_id': turn_id,
                'rule': rule_key,
                'rule_label': rule_lbl,
                'policy_source': pol_src,
                'enforcement': str(dec.get('enforcement') or 'instruction'),
                'enforcement_label': str(dec.get('enforcement_label') or 'Instruction the assistant follows'),
                'reason': str(dec.get('reason') or ''),
                'offered_alternative': str(dec.get('offered_alternative') or ''),
                'syllabus_statement_present': bool(dec.get('syllabus_statement_present')),
                'syllabus_statement_quoted': bool(dec.get('syllabus_statement_quoted')),
                'linked_after_the_fact': True,
                'linked_at': linked_at,
                'link_entry_id': link_entry_id,
                'source_home_kind': source_home_kind,
            }
            if source_home_kind == 'course' and source_course_id:
                dec_details['source_course_id'] = source_course_id
            decline_plans.append({
                'entry_id': dec_eid,
                'timestamp': original_timestamp,
                'actor': Actor.agent(f'{provider}:{model}', actor_id=f'agent_{provider}').to_dict(),
                'summary': _clip_entry_summary(
                    f'Assistant declined disallowed activity “{rule_lbl}” in chat “{chat_title}” (linked after the fact).'
                ),
                'details': dec_details,
                'decline_item': {**dict(dec), 'work_record_entry_id': dec_eid, 'work_record_seq': None},
            })

        entry_type = 'assistant_chat_assistant_turn'
        actor_dict = Actor.agent(f'{provider}:{model}', actor_id=f'agent_{provider}').to_dict()
        lvl_lbl = _level_label(level)
        if wr_status == 'completed':
            outcome_str = 'regenerated reply' if regenerates_id else 'assistant reply'
        elif wr_status == 'stopped':
            outcome_str = 'stopped early with partial reply' if reply_received else 'stopped before a reply arrived'
        elif wr_status == 'failed':
            outcome_str = 'request failed with partial reply' if reply_received else 'request failed, no reply'
        else:
            outcome_str = 'request interrupted with partial reply' if reply_received else 'request interrupted before reply'
        summary = _clip_entry_summary(
            f'Assistant chat “{chat_title}”: {outcome_str} ({lvl_lbl}, {model}, turn {turn_index}, linked after the fact).'
        )
        details = {
            'chat_id': chat_id,
            'chat_title': chat_title,
            'turn_id': turn_id,
            'turn_index': turn_index,
            'role': 'assistant',
            'status': wr_status,
            'reply_received': reply_received,
            'content': recorded_content,
            'provider': provider,
            'model': model,
            'requested_model': requested_model,
            'level': level,
            'instruction_version': instruction_version,
            'request_id': turn_request_id,
            'parent_turn_id': parent_id,
            'linked_after_the_fact': True,
            'linked_at': linked_at,
            'link_entry_id': link_entry_id,
            'source_home_kind': source_home_kind,
        }
        if source_home_kind == 'course' and source_course_id:
            details['source_course_id'] = source_course_id
        if regenerates_id is not None:
            details['regenerates_turn_id'] = regenerates_id
        if status_reason is not None:
            details['status_reason'] = status_reason
        if raw_finish is not None:
            details['finish_reason'] = raw_finish
        if raw_cost_usd is not None:
            details['cost_usd'] = raw_cost_usd
        if raw_cost_basis is not None:
            details['cost_basis'] = raw_cost_basis
        if outgoing_check is not None:
            details['outgoing_check'] = outgoing_check
        if decline_entry_ids:
            details['policy_decline_entry_ids'] = decline_entry_ids
        row_keys = set(row.keys())
        turn_tool_calls = (
            _parse_optional_json_list(row['tool_calls_json'], 'turn tool calls')
            if 'tool_calls_json' in row_keys
            else None
        )
        turn_passage_pointers = (
            _parse_optional_json_list(row['passage_pointers_json'], 'turn passage pointers')
            if 'passage_pointers_json' in row_keys
            else None
        )
        if turn_tool_calls or turn_passage_pointers:
            fit_assistant_turn_research_details(
                details,
                turn_tool_calls,
                turn_passage_pointers,
                max_bytes=MAX_ASSISTANT_CHAT_DETAILS_BYTES,
            )

    # Preflight-validate entry details and semantics strictly BEFORE any durable write!
    cleaned_details = validate_details(details, max_bytes=MAX_ASSISTANT_CHAT_DETAILS_BYTES)
    validate_entry_semantics(
        actor=Actor.from_dict(actor_dict),
        category='ai_assistance',
        entry_type=entry_type,
        attestation='system_recorded',
        details=cleaned_details,
        strict_author_types=True,
    )
    for dp in decline_plans:
        dp['details'] = validate_details(dp['details'], max_bytes=MAX_DETAILS_BYTES)
        validate_entry_semantics(
            actor=Actor.from_dict(dp['actor']),
            category='ai_assistance',
            entry_type='agent_policy_refusal',
            attestation='system_recorded',
            details=dp['details'],
            strict_author_types=True,
        )

    return {
        'turn_id': turn_id,
        'turn_index': turn_index,
        'role': role,
        'original_timestamp': original_timestamp,
        'parent_turn_id': parent_id,
        'replaces_turn_id': replaces_id,
        'regenerates_turn_id': regenerates_id,
        'sqlite_status': sqlite_status,
        'reply_received': reply_received,
        'status_reason': status_reason,
        'entry_id': turn_entry_id,
        'entry_type': entry_type,
        'actor': actor_dict,
        'summary': summary,
        'details': cleaned_details,
        'decline_plans': decline_plans,
    }


def _apply_link_journal_record_locked(
    lib: Any,
    rec: Mapping[str, Any],
    *,
    wr_store: Any,
    tolerate_sqlite_error: bool = False,
) -> tuple[bool, int | None]:
    """Replay or finish one crash-safe chat-link journal record while holding ``_work_records_writer``."""
    project_id = str(rec['project_id'])
    chat_id = str(rec['chat_id'])
    source_home_kind = str(rec['source_home_kind'])
    source_course_id = str(rec['source_course_id']) if rec.get('source_course_id') else None
    target_course_id = str(rec['target_course_id']) if rec.get('target_course_id') else None
    linked_at = str(rec['linked_at'])
    link_entry_id = str(rec['link_entry_id']) if rec.get('link_entry_id') else None
    started_project = bool(rec.get('started_project_from_chat'))
    work_record_enabled = bool(rec.get('work_record_enabled'))
    request_id = str(rec.get('request_id') or '')
    link_id = str(rec.get('link_id') or uid('link'))
    turn_plans = list(rec.get('turn_plans') or [])

    link_entry_seq: int | None = None
    turn_seqs: dict[str, int] = {}
    decline_seqs: dict[str, int] = {}

    if work_record_enabled:
        assert link_entry_id is not None
        try:
            ver = wr_store.recover(project_id)
            if not ver.valid:
                return False, None
            existing_entries = list(wr_store.entries(project_id))
        except (OSError, ValueError, KeyError, WorkRecordIntegrityError):
            # Never treat unreadable work record as empty; retain journal until recoverable.
            return False, None
        by_eid = {e.entry_id: e for e in existing_entries}

        batch_specs: list[dict[str, Any]] = []
        turn_id_by_eid: dict[str, str] = {}
        decline_eids: set[str] = set()

        # 1. Chained assistant_chat_linked entry FIRST (at linked_at).
        if link_entry_id in by_eid:
            link_entry_seq = int(by_eid[link_entry_id].seq)
        else:
            batch_specs.append({
                'actor': Actor.user('Author', 'author'),
                'entry_type': ASSISTANT_CHAT_LINK_ENTRY_TYPE,
                'category': 'ai_assistance',
                'attestation': 'system_recorded',
                'producer': 'reading_room_chat',
                'summary': str(rec['link_summary']),
                'details': dict(rec['link_details']),
                'timestamp': linked_at,
                'entry_id': link_entry_id,
            })

        # 2. Every turn of the whole chat in turn_index ASC order (preserving original timestamps).
        for tp in turn_plans:
            for dp in tp.get('decline_plans') or []:
                deid = str(dp['entry_id'])
                if deid in by_eid:
                    decline_seqs[deid] = int(by_eid[deid].seq)
                else:
                    decline_eids.add(deid)
                    batch_specs.append({
                        'actor': Actor.from_dict(dp['actor']),
                        'entry_type': 'agent_policy_refusal',
                        'category': 'ai_assistance',
                        'attestation': 'system_recorded',
                        'producer': 'reading_room_chat',
                        'summary': str(dp['summary']),
                        'details': dict(dp['details']),
                        'timestamp': str(dp['timestamp']),
                        'entry_id': deid,
                    })

            teid = str(tp['entry_id'])
            tid = str(tp['turn_id'])
            if teid in by_eid:
                turn_seqs[tid] = int(by_eid[teid].seq)
            else:
                turn_id_by_eid[teid] = tid
                batch_specs.append({
                    'actor': Actor.from_dict(tp['actor']),
                    'entry_type': str(tp['entry_type']),
                    'category': 'ai_assistance',
                    'attestation': 'system_recorded',
                    'producer': 'reading_room_chat',
                    'summary': str(tp['summary']),
                    'details': dict(tp['details']),
                    'timestamp': str(tp['original_timestamp']),
                    'entry_id': teid,
                })

        if batch_specs:
            written = wr_store.append_batch(project_id, batch_specs)
            for appended in written:
                if appended.entry_id == link_entry_id:
                    link_entry_seq = int(appended.seq)
                elif appended.entry_id in decline_eids:
                    decline_seqs[appended.entry_id] = int(appended.seq)
                elif appended.entry_id in turn_id_by_eid:
                    turn_seqs[turn_id_by_eid[appended.entry_id]] = int(appended.seq)

    # 3. Atomically update assistant-chats.sqlite3 so SQLite and work record stay 100% aligned.
    state_dir = Path(lib.state)
    try:
        with _chat_store_lock(state_dir):
            with _open_chat_db_rw(state_dir) as conn:
                chat_exists = conn.execute('SELECT 1 FROM chats WHERE id = ?', (chat_id,)).fetchone()
                if chat_exists is not None:
                    conn.execute(
                        "UPDATE chats SET home_kind = 'project', origin_home_kind = ?, project_id = ?, "
                        'course_id = ?, linked_from_course_id = ?, linked_at = ?, link_entry_id = ?, '
                        'linked_started_project = ?, created_with_work_record = ?, updated_at = ? '
                        'WHERE id = ?',
                        (
                            source_home_kind,
                            project_id,
                            target_course_id,
                            source_course_id if source_home_kind == 'course' else None,
                            linked_at,
                            link_entry_id if work_record_enabled else None,
                            1 if started_project else 0,
                            1 if work_record_enabled else 0,
                            linked_at,
                            chat_id,
                        ),
                    )
                    conn.execute(
                        "UPDATE chat_selection_suggestions SET home_kind = 'project', project_id = ? "
                        'WHERE chat_id = ?',
                        (project_id, chat_id),
                    )
                    for tp in turn_plans:
                        tid = str(tp['turn_id'])
                        decs_updated = None
                        if tp.get('decline_plans'):
                            items = []
                            for dp in tp['decline_plans']:
                                ditem = dict(dp['decline_item'])
                                if work_record_enabled:
                                    ditem['work_record_entry_id'] = str(dp['entry_id'])
                                    ditem['work_record_seq'] = decline_seqs.get(str(dp['entry_id']))
                                items.append(ditem)
                            decs_updated = json.dumps(items, ensure_ascii=False)
                        conn.execute(
                            'UPDATE chat_turns SET parent_turn_id = ?, status = ?, reply_received = ?, '
                            'status_reason = ?, linked_after_the_fact = 1, linked_at = ?, link_entry_id = ?, '
                            'work_record_entry_id = ?, work_record_seq = ?, work_record_recorded = ?, '
                            'policy_declines_json = COALESCE(?, policy_declines_json) '
                            'WHERE id = ? AND chat_id = ?',
                            (
                                tp['parent_turn_id'],
                                tp['sqlite_status'],
                                1 if tp['reply_received'] else 0,
                                tp['status_reason'],
                                linked_at,
                                link_entry_id if work_record_enabled else None,
                                str(tp['entry_id']) if work_record_enabled else None,
                                turn_seqs.get(tid) if work_record_enabled else None,
                                1 if work_record_enabled else 0,
                                decs_updated,
                                tid,
                                chat_id,
                            ),
                        )
                    conn.execute(
                        'INSERT OR REPLACE INTO chat_project_links('
                        'id, chat_id, project_id, source_home_kind, source_course_id, linked_at, '
                        'started_project_from_chat, work_record_recorded, link_entry_id, '
                        'link_entry_seq, linked_turn_count, request_id'
                        ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                        (
                            link_id,
                            chat_id,
                            project_id,
                            source_home_kind,
                            source_course_id,
                            linked_at,
                            1 if started_project else 0,
                            1 if work_record_enabled else 0,
                            link_entry_id if work_record_enabled else None,
                            link_entry_seq,
                            len(turn_plans),
                            request_id or None,
                        ),
                    )
    except (PrivateChatStorageError, sqlite3.Error):
        if tolerate_sqlite_error:
            return False, link_entry_seq
        raise
    return True, link_entry_seq


def _build_link_batch_specs_for_plan(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Build the ordered WorkRecordStore.append_batch entry specs for one chat-link plan."""
    link_entry_id = str(plan['link_entry_id'])
    linked_at = str(plan['linked_at'])
    batch_specs: list[dict[str, Any]] = [
        {
            'actor': Actor.user('Author', 'author'),
            'entry_type': ASSISTANT_CHAT_LINK_ENTRY_TYPE,
            'category': 'ai_assistance',
            'attestation': 'system_recorded',
            'producer': 'reading_room_chat',
            'summary': str(plan['link_summary']),
            'details': dict(plan['link_details']),
            'timestamp': linked_at,
            'entry_id': link_entry_id,
        }
    ]
    for tp in plan.get('turn_plans') or []:
        for dp in tp.get('decline_plans') or []:
            batch_specs.append({
                'actor': Actor.from_dict(dp['actor']),
                'entry_type': 'agent_policy_refusal',
                'category': 'ai_assistance',
                'attestation': 'system_recorded',
                'producer': 'reading_room_chat',
                'summary': str(dp['summary']),
                'details': dict(dp['details']),
                'timestamp': str(dp['timestamp']),
                'entry_id': str(dp['entry_id']),
            })
        batch_specs.append({
            'actor': Actor.from_dict(tp['actor']),
            'entry_type': str(tp['entry_type']),
            'category': 'ai_assistance',
            'attestation': 'system_recorded',
            'producer': 'reading_room_chat',
            'summary': str(tp['summary']),
            'details': dict(tp['details']),
            'timestamp': str(tp['original_timestamp']),
            'entry_id': str(tp['entry_id']),
        })
    return batch_specs


def _validate_link_plans_against_work_record_locked(
    project_id: str,
    plans: Sequence[Mapping[str, Any]],
    *,
    existing_entries: Sequence[WorkRecordEntry],
    simulated_enable_spec: Mapping[str, Any] | None = None,
) -> None:
    """Validate complete batch refs and serialized batch-size ceiling in memory BEFORE any durable write."""
    sim_entries = list(existing_entries)
    seen_ids = {entry.entry_id for entry in sim_entries}
    sim_seq = sim_entries[-1].seq if sim_entries else 0
    sim_head = sim_entries[-1].content_hash if sim_entries else GENESIS_HASH

    if simulated_enable_spec is not None:
        sim_seq += 1
        enable_entry = build_entry(
            record_id=project_id,
            seq=sim_seq,
            prev_hash=sim_head,
            actor=simulated_enable_spec['actor'],
            entry_type=str(simulated_enable_spec['entry_type']),
            summary=str(simulated_enable_spec['summary']),
            category=str(simulated_enable_spec['category']),
            details=dict(simulated_enable_spec['details']),
            producer=str(simulated_enable_spec['producer']),
            attestation=str(simulated_enable_spec.get('attestation', 'system_recorded')),
            timestamp=str(simulated_enable_spec['timestamp']),
            entry_id=str(simulated_enable_spec['entry_id']),
        )
        seen_ids.add(enable_entry.entry_id)
        sim_head = enable_entry.content_hash
        sim_entries.append(enable_entry)

    for plan in plans:
        if not plan.get('work_record_enabled'):
            continue
        batch_specs = _build_link_batch_specs_for_plan(plan)
        prebuilt: list[WorkRecordEntry] = []
        for spec in batch_specs:
            sim_seq += 1
            try:
                candidate = build_entry(
                    record_id=project_id,
                    seq=sim_seq,
                    prev_hash=sim_head,
                    actor=spec['actor'],
                    entry_type=str(spec['entry_type']),
                    summary=str(spec['summary']),
                    category=str(spec['category']),
                    details=dict(spec['details']),
                    producer=str(spec['producer']),
                    attestation=str(spec['attestation']),
                    timestamp=str(spec['timestamp']),
                    entry_id=str(spec['entry_id']),
                )
            except ValueError as exc:
                raise PrivateChatError(str(exc)) from None
            if candidate.entry_id in seen_ids:
                raise PrivateChatConflictError(
                    f'Work-record entry identifier {candidate.entry_id!r} already exists in this project.'
                )
            seen_ids.add(candidate.entry_id)
            sim_head = candidate.content_hash
            prebuilt.append(candidate)

        chat_ref_issues = validate_assistant_chat_chain_references([*sim_entries, *prebuilt])
        if chat_ref_issues:
            raise PrivateChatError(str(chat_ref_issues[0]['message']))

        batch_payload = {
            'schema_version': SCHEMA_VERSION,
            'entries': [item.to_dict() for item in prebuilt],
        }
        try:
            validate_json_depth_and_utf8(batch_payload, 'Work-record pending batch journal')
        except ValueError as exc:
            raise PrivateChatError(str(exc)) from None
        serialized_batch_bytes = (json.dumps(batch_payload, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
        if len(serialized_batch_bytes) > MAX_BATCH_PENDING_BYTES:
            raise PrivateChatError(
                'This chat is too large to link in a single work-record batch '
                f'(exceeds {MAX_BATCH_PENDING_BYTES:,} bytes).'
            )
        sim_entries.extend(prebuilt)


def _apply_project_create_link_journal_locked(
    lib: Any,
    rec: Mapping[str, Any],
    *,
    wr_store: Any,
    tolerate_sqlite_error: bool = False,
) -> tuple[bool, list[tuple[Mapping[str, Any], int | None]]]:
    """Idempotently commit an atomic project-creation + multi-chat-link journal under ``_work_records_writer``."""
    from ..projects import _save_store, load_store

    project_id = str(rec['project_id'])
    project_record = rec.get('project_record')
    if not isinstance(project_record, Mapping):
        return False, []
    work_record_enabled = bool(rec.get('work_record_enabled'))
    plans = list(rec.get('plans') or [])

    if work_record_enabled:
        enable_entry_id = str(rec.get('enable_entry_id') or '')
        enable_ts = str(rec.get('enable_timestamp') or now())
        producer = str(rec.get('producer') or 'reading_room')
        source_label = str(rec.get('work_record_source') or 'default')
        try:
            ver = wr_store.recover(project_id)
            if not ver.valid:
                return False, []
            existing_entries = list(wr_store.entries(project_id))
        except (OSError, ValueError, KeyError, WorkRecordIntegrityError):
            return False, []
        already_enabled = any(
            (enable_entry_id and e.entry_id == enable_entry_id) or e.entry_type == 'work_record_enabled'
            for e in existing_entries
        )
        if not already_enabled:
            wr_store.append(
                project_id,
                actor=Actor.user(),
                entry_type='work_record_enabled',
                category='record_event',
                producer=producer,
                summary='Enabled Project work record.',
                details={
                    'enabled': True,
                    'source': source_label,
                },
                timestamp=enable_ts,
                entry_id=enable_entry_id or None,
            )

    store = load_store(lib)
    if project_id not in store.get('projects', {}):
        store.setdefault('projects', {})[project_id] = dict(project_record)
        _save_store(lib, store)

    applied: list[tuple[Mapping[str, Any], int | None]] = []
    for plan in plans:
        completed, link_seq = _apply_link_journal_record_locked(
            lib,
            plan,
            wr_store=wr_store,
            tolerate_sqlite_error=tolerate_sqlite_error,
        )
        if not completed:
            return False, applied
        applied.append((plan, link_seq))
    return True, applied


def _reconcile_chat_link_journals_locked(
    lib: Any,
    *,
    project_id: str | None = None,
    chat_id: str | None = None,
    tolerate_sqlite_error: bool = False,
    raise_on_incomplete: bool = False,
) -> int:
    """Reconcile any interrupted ``project_create_link_*.json`` and ``link_*.json`` journals under ``_work_records_writer``."""
    from ..work_records import project_work_record_generation_locked, work_record_store

    state_dir = Path(lib.state)
    if not _has_any_journal_files(state_dir):
        return 0
    jdir = _journal_dir(state_dir)
    _reject_if_symlink(jdir, 'Project chat journal directory')
    wr_store = work_record_store(lib)

    recovered = 0
    try:
        with os.scandir(jdir) as entries:
            all_names = [
                entry.name
                for entry in entries
                if entry.name.endswith('.json') and not entry.name.startswith('.')
            ]
    except FileNotFoundError:
        return 0

    # Reconcile atomic project-create + links journals FIRST, then standalone chat-link journals.
    project_link_names = sorted(n for n in all_names if n.startswith(_PROJECT_LINK_JOURNAL_PREFIX))
    chat_link_names = sorted(n for n in all_names if n.startswith(_LINK_JOURNAL_PREFIX))

    for name in project_link_names:
        path = jdir / name
        rec = _read_journal_file(path)
        if rec is None or rec.get('kind') != 'project_create_with_links':
            continue
        rec_pid = str(rec.get('project_id') or '')
        rec_plans = list(rec.get('plans') or [])
        plan_cids = {str(p.get('chat_id') or '') for p in rec_plans if isinstance(p, Mapping)}
        if project_id is not None and rec_pid != project_id:
            continue
        if chat_id is not None and chat_id not in plan_cids:
            continue
        current_gen = project_work_record_generation_locked(lib, rec_pid)
        if current_gen > 0:
            _delete_journal_file(path)
            continue
        completed, _applied = _apply_project_create_link_journal_locked(
            lib,
            rec,
            wr_store=wr_store,
            tolerate_sqlite_error=tolerate_sqlite_error,
        )
        if completed:
            _delete_journal_file(path)
            recovered += 1
        elif raise_on_incomplete:
            raise PrivateChatStorageError(
                'This chat has an unfinished project link that could not be recovered yet. '
                'Resolve the target project work record before changing or deleting this chat.'
            )

    for name in chat_link_names:
        path = jdir / name
        rec = _read_journal_file(path)
        if rec is None or rec.get('kind') != 'chat_link':
            continue
        rec_pid = str(rec.get('project_id') or '')
        rec_cid = str(rec.get('chat_id') or '')
        if project_id is not None and rec_pid != project_id:
            continue
        if chat_id is not None and rec_cid != chat_id:
            continue
        expected_gen = rec.get('work_record_generation')
        if isinstance(expected_gen, int) and not isinstance(expected_gen, bool):
            current_gen = project_work_record_generation_locked(lib, rec_pid)
            if current_gen > expected_gen:
                _delete_journal_file(path)
                continue
        completed, _seq = _apply_link_journal_record_locked(
            lib,
            rec,
            wr_store=wr_store,
            tolerate_sqlite_error=tolerate_sqlite_error,
        )
        if completed:
            _delete_journal_file(path)
            recovered += 1
        elif raise_on_incomplete:
            raise PrivateChatStorageError(
                'This chat has an unfinished project link that could not be recovered yet. '
                'Resolve the target project work record before changing or deleting this chat.'
            )
    return recovered


def reconcile_chat_link_journals(
    lib: Any,
    *,
    project_id: str | None = None,
    chat_id: str | None = None,
    tolerate_sqlite_error: bool = False,
    raise_on_incomplete: bool = False,
) -> int:
    """Public lock-acquiring reconciliation for interrupted chat-link journals (fast no-op when empty)."""
    from ..work_records import _work_records_writer

    state_dir = Path(lib.state)
    if not _has_any_journal_files(state_dir):
        return 0
    jdir = _journal_dir(state_dir)
    _reject_if_symlink(jdir, 'Project chat journal directory')
    try:
        with os.scandir(jdir) as entries:
            has_link_files = any(
                (
                    entry.name.startswith(_LINK_JOURNAL_PREFIX)
                    or entry.name.startswith(_PROJECT_LINK_JOURNAL_PREFIX)
                )
                and entry.name.endswith('.json')
                and not entry.name.startswith('.')
                for entry in entries
            )
    except FileNotFoundError:
        return 0
    if not has_link_files:
        return 0
    with _work_records_writer(lib):
        return _reconcile_chat_link_journals_locked(
            lib,
            project_id=project_id,
            chat_id=chat_id,
            tolerate_sqlite_error=tolerate_sqlite_error,
            raise_on_incomplete=raise_on_incomplete,
        )


def _preflight_and_prepare_link_plans_locked(
    lib: Any,
    store: dict[str, Any],
    *,
    target_project: Mapping[str, Any],
    chat_ids: Sequence[str],
    expected_source_kind: str | None,
    expected_course_id: str | None,
    started_project_from_chat: bool,
    request_id: str,
    linked_at: str,
    work_record_generation: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate all target chats and build verified link journals in memory BEFORE any durable write.

    Returns ``(new_link_journals, already_linked_replays)``.
    """
    state_dir = Path(lib.state)
    project_id = str(target_project['id'])
    target_course_id = str(target_project['course_id']) if target_project.get('course_id') else None
    work_record_enabled = bool(target_project.get('work_record_enabled'))

    if target_project.get('archived'):
        raise PrivateChatConflictError(
            'This project is archived. Restore the project before linking a chat to it.'
        )

    deduped_ids: list[str] = []
    seen_cids: set[str] = set()
    for raw_cid in chat_ids:
        clean_cid = validate_chat_id(raw_cid)
        if clean_cid not in seen_cids:
            seen_cids.add(clean_cid)
            deduped_ids.append(clean_cid)

    if not deduped_ids:
        return [], []

    for cid in deduped_ids:
        reconcile_private_chat_journal(lib, cid, _assume_lease_held=True)

    conn = _open_chat_db_ro(state_dir)
    if conn is None:
        raise PrivateChatNotFoundError('The selected chat was not found.')

    raw_chats: list[tuple[sqlite3.Row, list[sqlite3.Row], sqlite3.Row | None, bool]] = []
    try:
        with conn:
            chat_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
            select_expr = _select_course_chat_cols_expr(chat_cols)
            has_links_tbl = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_project_links'"
                ).fetchone()
                is not None
            )
            has_cont_tbl = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_continuations'"
                ).fetchone()
                is not None
            )
            for cid in deduped_ids:
                crow = conn.execute(
                    f'SELECT {select_expr} FROM chats WHERE id = ?',
                    (cid,),
                ).fetchone()
                if crow is None:
                    raise PrivateChatNotFoundError(f'Chat {cid!r} was not found.')
                lrow = (
                    conn.execute(
                        'SELECT * FROM chat_project_links WHERE chat_id = ? LIMIT 1',
                        (cid,),
                    ).fetchone()
                    if has_links_tbl
                    else None
                )
                has_pending_cont = (
                    conn.execute(
                        'SELECT 1 FROM chat_continuations WHERE chat_id = ? LIMIT 1',
                        (cid,),
                    ).fetchone()
                    is not None
                    if has_cont_tbl
                    else False
                )
                trows = _select_project_turn_rows_ro(conn, cid)
                raw_chats.append((crow, trows, lrow, has_pending_cont))
    except (PrivateChatNotFoundError, PrivateChatConflictError, PrivateChatError):
        raise
    except sqlite3.Error as exc:
        raise PrivateChatStorageError(f'Chats could not be inspected for linking: {exc}') from None

    # Sort multiple chats chronologically by creation time so the project record stays ordered honestly.
    raw_chats.sort(key=lambda item: (str(item[0]['created_at']), str(item[0]['id'])))

    plans: list[dict[str, Any]] = []
    replays: list[dict[str, Any]] = []

    for crow, trows, lrow, has_pending_cont in raw_chats:
        cid = str(crow['id'])
        home_kind = str(crow['home_kind'] or 'private')
        origin_kind = str(crow['origin_home_kind'] or home_kind)
        chat_course_id = str(crow['course_id']) if crow['course_id'] is not None else None
        linked_from_course_id = str(crow['linked_from_course_id']) if crow['linked_from_course_id'] is not None else None

        # Check idempotent replay if already linked by the exact same request_id to this project.
        if (
            lrow is not None
            and str(lrow['project_id']) == project_id
            and request_id
            and str(lrow['request_id'] or '') == request_id
        ):
            replay_source_kind = str(lrow['source_home_kind'])
            replay_source_course = (
                str(lrow['source_course_id']) if lrow['source_course_id'] is not None else None
            )
            if expected_source_kind is not None and replay_source_kind != expected_source_kind:
                raise PrivateChatNotFoundError(f'That {expected_source_kind} chat was not found.')
            if expected_course_id is not None and replay_source_course != expected_course_id:
                raise PrivateChatNotFoundError('That course chat was not found.')
            replays.append({
                'chat_id': cid,
                'project_id': project_id,
                'source_home_kind': replay_source_kind,
                'source_course_id': replay_source_course,
                'linked_at': str(lrow['linked_at']),
                'started_project_from_chat': bool(lrow['started_project_from_chat']),
                'work_record_recorded': bool(lrow['work_record_recorded']),
                'link_entry_id': str(lrow['link_entry_id']) if lrow['link_entry_id'] is not None else None,
                'link_entry_seq': int(lrow['link_entry_seq']) if lrow['link_entry_seq'] is not None else None,
                'linked_turn_count': int(lrow['linked_turn_count']),
                'replayed': True,
            })
            continue

        if home_kind == 'project' or lrow is not None or crow['linked_at'] is not None:
            if expected_source_kind is not None and origin_kind != expected_source_kind:
                raise PrivateChatNotFoundError('That chat was not found.')
            if expected_course_id is not None and linked_from_course_id != expected_course_id:
                raise PrivateChatNotFoundError('That course chat was not found.')
            raise PrivateChatConflictError(
                'This chat has already been linked to a project.',
                code='chat_already_linked',
            )

        if home_kind not in ('course', 'private'):
            raise PrivateChatError('Only course chats and private chats can be linked to a project.')

        if expected_source_kind is not None and home_kind != expected_source_kind:
            raise PrivateChatNotFoundError(f'That {expected_source_kind} chat was not found.')

        if has_pending_cont:
            raise PrivateChatConflictError(
                'Finish or cancel the paused assistant question before linking this chat to a project.',
                code='chat_paused_continuation',
            )

        source_course_id: str | None = None
        source_course_title: str | None = None
        if home_kind == 'course':
            source_course_id = chat_course_id
            if expected_course_id is not None and source_course_id != expected_course_id:
                raise PrivateChatNotFoundError('That course chat was not found.')
            if not source_course_id or target_course_id != source_course_id:
                raise PrivateChatConflictError(
                    'A course chat can only be linked to a project in the same course.',
                    code='course_scope_mismatch',
                )
            crs_rec = store.get('courses', {}).get(source_course_id)
            if isinstance(crs_rec, Mapping) and crs_rec.get('title'):
                source_course_title = str(crs_rec['title'])

        chat_title = _recorded_work_record_title(str(crow['title']), bool(crow['title_custom']))
        chat_created_at = str(crow['created_at'])
        link_entry_id = f'wre_{hashlib.sha256(f"chat_link:{project_id}:{cid}:{request_id}".encode("utf-8")).hexdigest()[:20]}'

        turn_plans: list[dict[str, Any]] = []
        last_user_tid: str | None = None
        last_asst_tid: str | None = None
        for trow in trows:
            tp = _normalize_turn_for_link(
                trow,
                chat_id=cid,
                chat_title=chat_title,
                source_home_kind=home_kind,
                source_course_id=source_course_id,
                linked_at=linked_at,
                link_entry_id=link_entry_id,
                last_user_turn_id=last_user_tid,
                last_assistant_turn_id=last_asst_tid,
            )
            turn_plans.append(tp)
            if tp['role'] == 'user':
                last_user_tid = tp['turn_id']
            else:
                last_asst_tid = tp['turn_id']

        turn_ids = [tp['turn_id'] for tp in turn_plans]
        first_ts = turn_plans[0]['original_timestamp'] if turn_plans else None
        last_ts = turn_plans[-1]['original_timestamp'] if turn_plans else None

        link_details: dict[str, Any] = {
            'chat_id': cid,
            'chat_title': chat_title,
            'source_home_kind': home_kind,
            'linked_at': linked_at,
            'chat_created_at': chat_created_at,
            'turn_count': len(turn_ids),
            'turn_ids': turn_ids,
            'started_project_from_chat': bool(started_project_from_chat),
            'request_id': request_id,
        }
        if home_kind == 'course':
            assert source_course_id is not None
            link_details['source_course_id'] = source_course_id
            if source_course_title:
                link_details['source_course_title'] = source_course_title
        if turn_ids:
            link_details['first_turn_timestamp'] = first_ts
            link_details['last_turn_timestamp'] = last_ts

        cleaned_link_details = validate_details(link_details, max_bytes=MAX_ASSISTANT_CHAT_DETAILS_BYTES)
        validate_entry_semantics(
            actor=Actor.user('Author', 'author'),
            category='ai_assistance',
            entry_type=ASSISTANT_CHAT_LINK_ENTRY_TYPE,
            attestation='system_recorded',
            details=cleaned_link_details,
            strict_author_types=True,
        )

        origin_desc = (
            f'course chat (“{source_course_title or source_course_id}”)'
            if home_kind == 'course'
            else 'private chat'
        )
        turn_word = 'turn' if len(turn_ids) == 1 else 'turns'
        link_summary = _clip_entry_summary(
            f'Linked {origin_desc} “{chat_title}” whole ({len(turn_ids)} {turn_word} with original timestamps).'
        )

        plans.append({
            'kind': 'chat_link',
            'link_id': uid('link'),
            'project_id': project_id,
            'target_course_id': target_course_id,
            'chat_id': cid,
            'chat_title': chat_title,
            'source_home_kind': home_kind,
            'source_course_id': source_course_id,
            'source_course_title': source_course_title,
            'linked_at': linked_at,
            'started_project_from_chat': bool(started_project_from_chat),
            'work_record_enabled': work_record_enabled,
            'work_record_generation': work_record_generation,
            'request_id': request_id,
            'link_entry_id': link_entry_id if work_record_enabled else None,
            'link_summary': link_summary,
            'link_details': cleaned_link_details,
            'turn_plans': turn_plans,
        })

    return plans, replays


def link_chat_to_project(
    lib: Any,
    chat_id: str,
    project_id: str,
    *,
    expected_source_kind: str | None = None,
    expected_course_id: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Attach an entire course chat or private chat to an existing non-archived project."""
    from ..projects import ProjectNotFoundError, _decorate_project, _require_project, load_store
    from ..work_records import (
        _committed_work_record_generation,
        _flush_pending_activities_locked,
        _flush_pending_governance_locked,
        _overlay_pending_target_updates,
        _work_records_writer,
        work_record_store,
    )
    from .project_chat import _reconcile_project_chat_journal_locked

    clean_chat_id = validate_chat_id(chat_id)
    clean_project_id = validate_project_id(project_id)
    clean_req_id = validate_request_id(request_id) if request_id is not None else uid('link_req')
    clean_expected_course = validate_course_id(expected_course_id) if expected_course_id is not None else None
    state_dir = Path(lib.state)

    with _work_records_writer(lib):
        with chat_exclusive_mutation_lease(
            [clean_chat_id],
            state_dir=state_dir,
            conflict_message='Stop the in-progress reply in this chat before linking it to a project.',
        ):
            _reconcile_project_chat_journal_locked(lib, project_id=clean_project_id)
            _reconcile_chat_link_journals_locked(lib, chat_id=clean_chat_id, raise_on_incomplete=True)
            store = load_store(lib)
            try:
                raw_project = _require_project(store, clean_project_id)
            except ProjectNotFoundError as exc:
                raise PrivateChatNotFoundError(str(exc)) from None
            wr_store = work_record_store(lib)
            if raw_project.get('work_record_pending_delete') or raw_project.get('work_record_pending_event'):
                _flush_pending_governance_locked(lib, store, raw_project, wr_store)
            _flush_pending_activities_locked(lib, wr_store, project_id=clean_project_id)
            effective_project = _decorate_project(store, _overlay_pending_target_updates(raw_project))

            existing_wr_entries: list[WorkRecordEntry] = []
            if effective_project.get('work_record_enabled'):
                try:
                    ver = wr_store.recover(clean_project_id)
                except WorkRecordIntegrityError as exc:
                    ver_obj = exc.verification
                    msg = (
                        ver_obj.issues[0].message
                        if ver_obj is not None and ver_obj.issues
                        else str(exc)
                    )
                    raise WorkRecordIntegrityError(
                        f'Cannot link a chat while this project’s work record fails verification ({msg}).',
                        verification=ver_obj,
                    ) from None
                except (OSError, ValueError) as exc:
                    raise WorkRecordIntegrityError(
                        'Cannot link a chat while this project’s work record cannot be verified.'
                    ) from exc
                if not ver.valid:
                    msg = ver.issues[0].message if ver.issues else 'Project work record failed integrity verification.'
                    raise WorkRecordIntegrityError(
                        f'Cannot link a chat while this project’s work record fails verification ({msg}).',
                        verification=ver,
                    )
                existing_wr_entries = list(wr_store.entries(clean_project_id))

            linked_at = now()
            wr_gen = _committed_work_record_generation(raw_project)
            plans, replays = _preflight_and_prepare_link_plans_locked(
                lib,
                store,
                target_project=effective_project,
                chat_ids=[clean_chat_id],
                expected_source_kind=expected_source_kind,
                expected_course_id=clean_expected_course,
                started_project_from_chat=False,
                request_id=clean_req_id,
                linked_at=linked_at,
                work_record_generation=wr_gen,
            )

            if replays:
                link_info = replays[0]
                replayed = True
            else:
                assert len(plans) == 1
                _validate_link_plans_against_work_record_locked(
                    clean_project_id,
                    plans,
                    existing_entries=existing_wr_entries,
                )
                plan = plans[0]
                jpath = _journal_link_path(state_dir, clean_project_id, clean_chat_id)
                _write_journal_atomic(state_dir, jpath, plan)
                completed, link_seq = _apply_link_journal_record_locked(lib, plan, wr_store=wr_store)
                if not completed:
                    raise PrivateChatStorageError(
                        'Could not complete linking this chat to the project work record.'
                    )
                _delete_journal_file(jpath)
                link_info = {
                    'chat_id': clean_chat_id,
                    'project_id': clean_project_id,
                    'source_home_kind': plan['source_home_kind'],
                    'source_course_id': plan['source_course_id'],
                    'linked_at': plan['linked_at'],
                    'started_project_from_chat': False,
                    'work_record_recorded': bool(plan['work_record_enabled']),
                    'link_entry_id': plan['link_entry_id'],
                    'link_entry_seq': link_seq,
                    'linked_turn_count': len(plan['turn_plans']),
                    'replayed': False,
                }
                replayed = False

    chat_detail = get_project_chat(lib, clean_project_id, clean_chat_id)
    proj_title = str(effective_project.get('title') or clean_project_id)
    turn_cnt = int(link_info['linked_turn_count'])
    turn_word = 'turn' if turn_cnt == 1 else 'turns'
    wr_note = (
        f' ({turn_cnt} {turn_word} added to the project work record with original timestamps preserved).'
        if link_info['work_record_recorded']
        else ' (project work record is currently off, so no work-record entries were added).'
    )
    return {
        'ok': True,
        'replayed': replayed,
        'message': f'Linked “{chat_detail["title"]}” whole to project “{proj_title}”{wr_note}',
        'project_id': clean_project_id,
        'project_title': proj_title,
        'course_id': effective_project.get('course_id'),
        'work_record_enabled': bool(effective_project.get('work_record_enabled')),
        'chat': chat_detail,
        'link': link_info,
    }


def start_project_from_chat(
    lib: Any,
    chat_id: str,
    *,
    title: str,
    course_id: str | None = None,
    description: str = '',
    ai_policy: str = '',
    work_record_enabled: bool | None = None,
    retain_until: str | None = None,
    expected_source_kind: str | None = None,
    expected_course_id: str | None = None,
    request_id: str | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Create a new project from a course chat or private chat and link the whole chat as its first record item."""
    from ..projects import (
        _build_project_record_locked,
        _decorate_project,
        _save_store,
        load_store,
    )
    from ..work_record import validate_producer
    from ..work_records import _work_records_writer, work_record_store

    cleaned_producer = validate_producer(producer)
    clean_chat_id = validate_chat_id(chat_id)
    explicit_request_id = validate_request_id(request_id) if request_id is not None else None
    clean_req_id = explicit_request_id or uid('start_proj')
    clean_expected_course = validate_course_id(expected_course_id) if expected_course_id is not None else None
    state_dir = Path(lib.state)

    replay_payload: tuple[str, dict[str, Any], dict[str, Any]] | None = None
    with _work_records_writer(lib):
        with chat_exclusive_mutation_lease(
            [clean_chat_id],
            state_dir=state_dir,
            conflict_message='Stop the in-progress reply in this chat before starting a project from it.',
        ):
            _reconcile_chat_link_journals_locked(lib, chat_id=clean_chat_id, raise_on_incomplete=True)
            store = load_store(lib)

            # Peek at the chat before building the project so course-chat scope rules are strictly enforced.
            conn = _open_chat_db_ro(state_dir)
            if conn is None:
                raise PrivateChatNotFoundError('That chat was not found.')
            link_row: sqlite3.Row | None = None
            try:
                with conn:
                    chat_cols = {str(r['name']) for r in conn.execute('PRAGMA table_info(chats)').fetchall()}
                    select_expr = _select_course_chat_cols_expr(chat_cols)
                    peek_row = conn.execute(
                        f'SELECT {select_expr} FROM chats WHERE id = ?',
                        (clean_chat_id,),
                    ).fetchone()
                    has_links_tbl = (
                        conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_project_links'"
                        ).fetchone()
                        is not None
                    )
                    if has_links_tbl:
                        link_row = conn.execute(
                            'SELECT * FROM chat_project_links WHERE chat_id = ?',
                            (clean_chat_id,),
                        ).fetchone()
            except sqlite3.Error as exc:
                raise PrivateChatStorageError(f'Chat could not be read: {exc}') from None
            if peek_row is None:
                raise PrivateChatNotFoundError('That chat was not found.')

            peek_home = str(peek_row['home_kind'] or 'private')
            peek_origin = str(peek_row['origin_home_kind'] or peek_home)
            peek_course = str(peek_row['course_id']) if peek_row['course_id'] is not None else None
            peek_linked_course = (
                str(peek_row['linked_from_course_id']) if peek_row['linked_from_course_id'] is not None else None
            )
            if (
                explicit_request_id is not None
                and link_row is not None
                and str(link_row['request_id'] or '') == explicit_request_id
                and bool(link_row['started_project_from_chat'])
            ):
                replay_pid = str(link_row['project_id'])
                raw_replay_proj = store.get('projects', {}).get(replay_pid)
                if isinstance(raw_replay_proj, Mapping):
                    if expected_source_kind is not None and peek_origin != expected_source_kind:
                        raise PrivateChatNotFoundError('That chat was not found.')
                    if clean_expected_course is not None and peek_linked_course != clean_expected_course:
                        raise PrivateChatNotFoundError('That course chat was not found.')
                    decorated = _decorate_project(store, dict(raw_replay_proj))
                    link_info = {
                        'chat_id': clean_chat_id,
                        'project_id': replay_pid,
                        'source_home_kind': str(link_row['source_home_kind']),
                        'source_course_id': (
                            str(link_row['source_course_id']) if link_row['source_course_id'] is not None else None
                        ),
                        'linked_at': str(link_row['linked_at']),
                        'started_project_from_chat': True,
                        'work_record_recorded': bool(link_row['work_record_recorded']),
                        'link_entry_id': str(link_row['link_entry_id']) if link_row['link_entry_id'] is not None else None,
                        'link_entry_seq': (
                            int(link_row['link_entry_seq']) if link_row['link_entry_seq'] is not None else None
                        ),
                        'linked_turn_count': int(link_row['linked_turn_count']),
                        'replayed': True,
                    }
                    replay_payload = (replay_pid, decorated, link_info)

            if replay_payload is None:
                if peek_home == 'project' or peek_row['linked_at'] is not None:
                    if expected_source_kind is not None and peek_origin != expected_source_kind:
                        raise PrivateChatNotFoundError('That chat was not found.')
                    if clean_expected_course is not None and peek_linked_course != clean_expected_course:
                        raise PrivateChatNotFoundError('That course chat was not found.')
                    raise PrivateChatConflictError(
                        'This chat has already been linked to a project.',
                        code='chat_already_linked',
                    )
                if expected_source_kind is not None and peek_home != expected_source_kind:
                    raise PrivateChatNotFoundError(f'That {expected_source_kind} chat was not found.')

                if peek_home == 'course':
                    if clean_expected_course is not None and peek_course != clean_expected_course:
                        raise PrivateChatNotFoundError('That course chat was not found.')
                    if course_id is not None and str(course_id).strip() and validate_course_id(course_id) != peek_course:
                        raise PrivateChatError('Starting a project from a course chat must create the project in that course.')
                    resolved_course_id: str | None = peek_course
                    # Course projects keep a work record on by default unless explicitly set False.
                    resolved_wr = work_record_enabled
                elif peek_home == 'private':
                    resolved_course_id = (
                        validate_course_id(course_id) if course_id is not None and str(course_id).strip() else None
                    )
                    # Starting a project from a private chat defaults work_record_enabled=True so the chat is recorded.
                    resolved_wr = True if work_record_enabled is None else work_record_enabled
                else:
                    raise PrivateChatError('Only course chats and private chats can start a new project.')

                # Build the candidate project in memory and run ALL link + batch preflight checks BEFORE writing anything.
                record, decorated = _build_project_record_locked(
                    store,
                    title=title,
                    course_id=resolved_course_id,
                    description=description,
                    ai_policy=ai_policy,
                    work_record_enabled=resolved_wr,
                    retain_until=retain_until,
                )
                linked_at = now()
                plans, _replays = _preflight_and_prepare_link_plans_locked(
                    lib,
                    store,
                    target_project=decorated,
                    chat_ids=[clean_chat_id],
                    expected_source_kind=peek_home,
                    expected_course_id=peek_course if peek_home == 'course' else None,
                    started_project_from_chat=True,
                    request_id=clean_req_id,
                    linked_at=linked_at,
                    work_record_generation=0,
                )
                assert len(plans) == 1
                plan = plans[0]

                enable_entry_id = (
                    f'wre_{hashlib.sha256(f"enable_wr:{record["id"]}:{clean_req_id}".encode("utf-8")).hexdigest()[:20]}'
                )
                enable_ts = linked_at
                wr_source = str(decorated.get('work_record_source', 'default'))
                sim_enable_spec = (
                    {
                        'actor': Actor.user(),
                        'entry_type': 'work_record_enabled',
                        'category': 'record_event',
                        'attestation': 'system_recorded',
                        'producer': cleaned_producer,
                        'summary': 'Enabled Project work record.',
                        'details': {'enabled': True, 'source': wr_source},
                        'timestamp': enable_ts,
                        'entry_id': enable_entry_id,
                    }
                    if decorated['work_record_enabled']
                    else None
                )
                _validate_link_plans_against_work_record_locked(
                    record['id'],
                    plans,
                    existing_entries=(),
                    simulated_enable_spec=sim_enable_spec,
                )

                wr_store = work_record_store(lib)
                # Persist ONE atomic crash-safe journal containing project creation + link BEFORE mutating either side.
                project_journal = {
                    'version': 1,
                    'kind': 'project_create_with_links',
                    'project_id': record['id'],
                    'project_record': record,
                    'work_record_enabled': bool(decorated['work_record_enabled']),
                    'work_record_source': wr_source,
                    'producer': cleaned_producer,
                    'enable_entry_id': enable_entry_id if decorated['work_record_enabled'] else None,
                    'enable_timestamp': enable_ts,
                    'request_id': clean_req_id,
                    'plans': plans,
                }
                pjpath = _journal_project_create_link_path(state_dir, record['id'])
                _write_journal_atomic(state_dir, pjpath, project_journal)
                completed, applied = _apply_project_create_link_journal_locked(
                    lib,
                    project_journal,
                    wr_store=wr_store,
                )
                if not completed or len(applied) != 1:
                    raise PrivateChatStorageError(
                        'Could not complete starting this project and linking the chat yet.'
                    )
                _delete_journal_file(pjpath)
                _, link_seq = applied[0]
                link_info = {
                    'chat_id': clean_chat_id,
                    'project_id': record['id'],
                    'source_home_kind': plan['source_home_kind'],
                    'source_course_id': plan['source_course_id'],
                    'linked_at': plan['linked_at'],
                    'started_project_from_chat': True,
                    'work_record_recorded': bool(plan['work_record_enabled']),
                    'link_entry_id': plan['link_entry_id'],
                    'link_entry_seq': link_seq,
                    'linked_turn_count': len(plan['turn_plans']),
                    'replayed': False,
                }

    if replay_payload is not None:
        replay_pid, decorated, link_info = replay_payload
        chat_detail = get_project_chat(lib, replay_pid, clean_chat_id)
        turn_cnt = int(link_info['linked_turn_count'])
        turn_word = 'turn' if turn_cnt == 1 else 'turns'
        wr_note = (
            f' and linked “{chat_detail["title"]}” whole ({turn_cnt} {turn_word}).'
            if link_info['work_record_recorded']
            else f' and attached “{chat_detail["title"]}” whole (work record is off).'
        )
        return {
            'ok': True,
            'replayed': True,
            'message': f'Started project “{decorated["title"]}”{wr_note}',
            'project': decorated,
            'project_id': decorated['id'],
            'project_title': decorated['title'],
            'course_id': decorated.get('course_id'),
            'work_record_enabled': bool(decorated.get('work_record_enabled')),
            'chat': chat_detail,
            'link': link_info,
        }

    chat_detail = get_project_chat(lib, record['id'], clean_chat_id)
    turn_cnt = int(link_info['linked_turn_count'])
    turn_word = 'turn' if turn_cnt == 1 else 'turns'
    wr_note = (
        f' and linked “{chat_detail["title"]}” whole ({turn_cnt} {turn_word} added to the project work record).'
        if link_info['work_record_recorded']
        else f' and attached “{chat_detail["title"]}” whole (work record is off).'
    )
    return {
        'ok': True,
        'replayed': False,
        'message': f'Started project “{decorated["title"]}”{wr_note}',
        'project': decorated,
        'project_id': decorated['id'],
        'project_title': decorated['title'],
        'course_id': decorated.get('course_id'),
        'work_record_enabled': bool(decorated.get('work_record_enabled')),
        'chat': chat_detail,
        'link': link_info,
    }


def create_project_with_linked_chats(
    lib: Any,
    *,
    title: str,
    course_id: str | None = None,
    description: str = '',
    ai_policy: str = '',
    ai_policy_restrictions: dict[str, Any] | None = None,
    ai_activity_rules: dict[str, Any] | None = None,
    ai_activity_rule_updates: dict[str, Any] | None = None,
    citation_style: str | None = None,
    work_record_enabled: bool | None = None,
    retain_until: str | None = None,
    link_chat_ids: Sequence[str] = (),
    request_id: str | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Create a project and optionally link selected existing course chats whole in one atomic preflighted flow."""
    from ..projects import _build_project_record_locked, _save_store, load_store
    from ..work_record import validate_producer
    from ..work_records import _work_records_writer, work_record_store

    cleaned_producer = validate_producer(producer)
    cleaned_ids = [validate_chat_id(cid) for cid in link_chat_ids if str(cid).strip()]
    if cleaned_ids and not (course_id and str(course_id).strip()):
        raise PrivateChatConflictError(
            'Existing course chats can only be linked when creating a project inside that course.',
            code='course_scope_mismatch',
        )

    clean_req_id = validate_request_id(request_id) if request_id is not None else uid('proj_link')
    state_dir = Path(lib.state)

    with _work_records_writer(lib):
        with chat_exclusive_mutation_lease(
            cleaned_ids,
            state_dir=state_dir,
            conflict_message='Stop the in-progress reply in the selected course chat before linking it to a new project.',
        ):
            if cleaned_ids:
                _reconcile_chat_link_journals_locked(lib, raise_on_incomplete=True)
            store = load_store(lib)
            record, decorated = _build_project_record_locked(
                store,
                title=title,
                course_id=course_id,
                description=description,
                ai_policy=ai_policy,
                ai_policy_restrictions=ai_policy_restrictions,
                ai_activity_rules=ai_activity_rules,
                ai_activity_rule_updates=ai_activity_rule_updates,
                citation_style=citation_style,
                work_record_enabled=work_record_enabled,
                retain_until=retain_until,
            )

            plans: list[dict[str, Any]] = []
            linked_at = now()
            if cleaned_ids:
                plans, _replays = _preflight_and_prepare_link_plans_locked(
                    lib,
                    store,
                    target_project=decorated,
                    chat_ids=cleaned_ids,
                    expected_source_kind='course',
                    expected_course_id=decorated['course_id'],
                    started_project_from_chat=False,
                    request_id=clean_req_id,
                    linked_at=linked_at,
                    work_record_generation=0,
                )

            wr_store = work_record_store(lib)
            linked_results: list[dict[str, Any]] = []
            if plans:
                enable_entry_id = (
                    f'wre_{hashlib.sha256(f"enable_wr:{record["id"]}:{clean_req_id}".encode("utf-8")).hexdigest()[:20]}'
                )
                wr_source = str(decorated.get('work_record_source', 'default'))
                sim_enable_spec = (
                    {
                        'actor': Actor.user(),
                        'entry_type': 'work_record_enabled',
                        'category': 'record_event',
                        'attestation': 'system_recorded',
                        'producer': cleaned_producer,
                        'summary': 'Enabled Project work record.',
                        'details': {'enabled': True, 'source': wr_source},
                        'timestamp': linked_at,
                        'entry_id': enable_entry_id,
                    }
                    if decorated['work_record_enabled']
                    else None
                )
                _validate_link_plans_against_work_record_locked(
                    record['id'],
                    plans,
                    existing_entries=(),
                    simulated_enable_spec=sim_enable_spec,
                )

                # Persist ONE atomic crash-safe journal with project creation + ALL selected links BEFORE any write.
                project_journal = {
                    'version': 1,
                    'kind': 'project_create_with_links',
                    'project_id': record['id'],
                    'project_record': record,
                    'work_record_enabled': bool(decorated['work_record_enabled']),
                    'work_record_source': wr_source,
                    'producer': cleaned_producer,
                    'enable_entry_id': enable_entry_id if decorated['work_record_enabled'] else None,
                    'enable_timestamp': linked_at,
                    'request_id': clean_req_id,
                    'plans': plans,
                }
                pjpath = _journal_project_create_link_path(state_dir, record['id'])
                _write_journal_atomic(state_dir, pjpath, project_journal)
                completed, applied = _apply_project_create_link_journal_locked(
                    lib,
                    project_journal,
                    wr_store=wr_store,
                )
                if not completed or len(applied) != len(plans):
                    raise PrivateChatStorageError(
                        'Could not complete creating the project and linking all selected course chats yet.'
                    )
                _delete_journal_file(pjpath)
                for plan, link_seq in applied:
                    linked_results.append({
                        'chat_id': str(plan['chat_id']),
                        'chat_title': plan['chat_title'],
                        'project_id': record['id'],
                        'source_home_kind': plan['source_home_kind'],
                        'source_course_id': plan['source_course_id'],
                        'linked_at': plan['linked_at'],
                        'started_project_from_chat': False,
                        'work_record_recorded': bool(plan['work_record_enabled']),
                        'link_entry_id': plan['link_entry_id'],
                        'link_entry_seq': link_seq,
                        'linked_turn_count': len(plan['turn_plans']),
                    })
            else:
                if decorated['work_record_enabled']:
                    wr_store.append(
                        record['id'],
                        actor=Actor.user(),
                        entry_type='work_record_enabled',
                        category='record_event',
                        producer=cleaned_producer,
                        summary='Enabled Project work record.',
                        details={
                            'enabled': True,
                            'source': decorated.get('work_record_source', 'default'),
                        },
                    )
                store['projects'][record['id']] = record
                _save_store(lib, store)

    return {
        **decorated,
        'linked_chats': linked_results,
    }
