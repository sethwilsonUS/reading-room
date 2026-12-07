"""Reading Room adapter connecting private Projects to the standalone work-record component.

Work-record files live strictly inside ``<library_root>/.library/work-records/``,
survive index rebuilds and storage compaction, are included in ``.library``
backups, and are never deleted automatically.

Synchronization invariant: any operation touching both ``projects.json`` and a
project's work record acquires ``writer(lib.state)`` first, then the per-record
work-record lock inside ``WorkRecordStore``.

All Reading Room UI, CLI, library-action hooks, and future MCP/agent callers
route project-scoped recording through ``record_project_activity`` so one place
enforces actor attribution, semantic/input validation, pending-governance
recovery, chain verification, and the rule that disabled projects record
nothing and create no files on disk.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
import copy
import datetime as dt
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from typing import Any

from .projects import (
    _UNSET,
    _apply_project_update_locked,
    _archive_legacy_series_records,
    _build_project_record_locked,
    _clean_id,
    _decorate_project,
    _extract_legacy_project_series,
    _migrate_series_store_in_memory,
    _require_project,
    _save_store,
    _store_has_legacy_series,
    get_project,
    list_projects,
    load_store,
)
from . import storage as _storage
from .storage import jsonl, now, stable, uid, writer
from .work_record import (
    Actor,
    ExportContext,
    GLOBAL_EXPORT_SCOPE,
    MAX_FINGERPRINT_NOTE,
    MAX_SUBMISSION_NOTE,
    MAX_SUMMARY,
    PROOFREAD_CLASSIFICATIONS,
    SNAPSHOTS_DIRNAME,
    WorkRecordIntegrityError,
    WorkRecordStore,
    compute_record_tag,
    derive_proofreading_passes,
    extract_draft_text,
    parse_proofread_payload_json,
    parse_record_fingerprint,
    parse_strict_json,
    read_draft_source_file,
    read_submission_source_file,
    reconcile_proofread_edits,
    validate_attestation,
    validate_attachment_id,
    validate_category,
    validate_conversation_format,
    validate_conversation_id,
    validate_details,
    validate_disclosure_text,
    validate_entry_semantics,
    validate_entry_type,
    validate_identifier,
    validate_line,
    validate_multiline,
    validate_producer,
    validate_proofread_payload,
    validate_submitted_upload,
    validate_timestamp,
)
from .work_record.conversations import validate_conversation_title, validate_link_note
from .work_record.models import DRAFT_FORMATS, validate_hex64, validate_preserved_line

WORK_RECORDS_DIRNAME = 'work-records'
PENDING_ACTIVITIES_PREFIX = '.pending-activities.'
MAX_PENDING_ACTIVITIES_BYTES = 16 * 1024 * 1024
MAX_NOTE = 4_000
MAX_QUOTATION_EXCERPT = 500
CLI_PRODUCER = 'reading_room_cli'
MAX_LOGGED_PASSAGE_IDS = 100
_PENDING_ACTIVITY_KINDS = frozenset({'review_apply', 'annotation', 'usage', 'selection'})
_SUPPORTED_LOCATOR_TYPES = frozenset({'page', 'standard_reference', 'chapter', 'section', 'paragraph', 'verse'})
_LOCATOR_DISPLAY_PREFIXES = {'page': '', 'standard_reference': '', 'chapter': 'chap. ', 'section': 'sec. ', 'paragraph': 'para. ', 'verse': ''}
_EXTRACTION_PAGE_RE = re.compile(r'\b(block|paragraph|position|location|offset|rendered)\b', re.IGNORECASE)


def pending_activities_path(lib, project_id: str) -> Path:
    """Return the per-project pending dual-log journal path inside ``.library/work-records/``."""
    cleaned_project_id = validate_identifier(project_id, 'project')
    return lib.state / WORK_RECORDS_DIRNAME / f'{PENDING_ACTIVITIES_PREFIX}{cleaned_project_id}.json'


def _has_project_id(project_id: Any) -> bool:
    if project_id is None:
        return False
    if isinstance(project_id, str):
        return bool(project_id.strip())
    raise ValueError('Invalid project identifier.')


def work_record_store(lib) -> WorkRecordStore:
    """Return the standalone WorkRecordStore rooted in private ``.library`` state."""
    return WorkRecordStore(lib.state / WORK_RECORDS_DIRNAME, cli_root=getattr(lib, 'root', None))


@contextlib.contextmanager
def _work_records_writer(lib):
    with writer(lib.state):
        from .usage_migration import recover_pending_migrations_if_needed_locked
        recover_pending_migrations_if_needed_locked(lib)
        yield


def _parent_label(project: dict[str, Any]) -> str:
    parent_type = project.get('parent_type')
    parent_title = str(project.get('parent_title') or '').strip()
    parent_term = str(project.get('parent_term') or '').strip()
    if parent_type == 'course':
        return f'Course: {parent_title} ({parent_term})' if parent_term else f'Course: {parent_title}'
    return 'Standalone project'


def _combined_ai_policy(project: dict[str, Any]) -> str:
    course_policy = str(project.get('course_ai_policy') or '').strip()
    project_policy = str(project.get('ai_policy') or '').strip()
    if course_policy and project_policy:
        return f'Course syllabus policy:\n{course_policy}\n\nProject policy note:\n{project_policy}'
    return course_policy or project_policy


def build_export_context(project: dict[str, Any]) -> ExportContext:
    return ExportContext(
        project_id=str(project['id']),
        project_title=str(project.get('title') or ''),
        parent_label=_parent_label(project),
        ai_policy=_combined_ai_policy(project),
        include_assistive_technology_disclosure=bool(
            project.get('include_assistive_technology_disclosure', False)
        ),
    )


_ALLOWED_TARGET_UPDATE_KEYS = frozenset({
    'title',
    'description',
    'ai_policy',
    'ai_policy_restrictions',
    'ai_activity_rules',
    'citation_style',
    'ai_policy_overrides',
    'course_id',
    'series_id',
    'work_record_enabled',
    'include_assistive_technology_disclosure',
    'retain_until',
    'updated_at',
})


def _committed_work_record_generation(raw_project: dict[str, Any] | None) -> int:
    if not isinstance(raw_project, dict):
        return 0
    raw_gen = raw_project.get('work_record_generation', 0)
    if isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or raw_gen < 0:
        return 0
    return raw_gen


def _project_work_record_generation(raw_project: dict[str, Any] | None) -> int:
    gen = _committed_work_record_generation(raw_project)
    if isinstance(raw_project, dict):
        pending_del = raw_project.get('work_record_pending_delete')
        if isinstance(pending_del, dict):
            raw_target = pending_del.get('target_generation')
            if not isinstance(raw_target, bool) and isinstance(raw_target, int) and raw_target > gen:
                return raw_target
    return gen


def project_work_record_generation_locked(lib, project_id: str | None) -> int:
    """Return the monotonic work-record deletion generation for ``project_id`` (caller holds writer)."""
    if not _has_project_id(project_id):
        return 0
    try:
        cleaned = _clean_id(project_id, 'project')
    except ValueError:
        return 0
    store = load_store(lib)
    return _project_work_record_generation(store.get('projects', {}).get(cleaned))


def is_decision_generation_superseded_locked(
    lib,
    decision: dict[str, Any] | None,
    *,
    fallback_project_id: str | None = None,
) -> bool:
    """Return True if a project's work-record generation has advanced past ``decision`` (or project is missing)."""
    if isinstance(decision, dict):
        if decision.get('authorized') is not True:
            return False
        raw_pid = decision.get('project_id')
        decision_gen = _decision_generation(decision)
    else:
        raw_pid = fallback_project_id
        decision_gen = 0
    if not isinstance(raw_pid, str) or not raw_pid.strip():
        return False
    try:
        cleaned_pid = _clean_id(raw_pid, 'project')
    except ValueError:
        return False
    store = load_store(lib)
    raw_project = store.get('projects', {}).get(cleaned_pid)
    if raw_project is None:
        return True
    return _project_work_record_generation(raw_project) > decision_gen


def _overlay_pending_target_updates(raw_project: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``raw_project`` with any allowed pending governance ``target_updates`` applied."""
    effective = copy.deepcopy(raw_project)
    pending = effective.get('work_record_pending_event')
    if isinstance(pending, dict):
        target_updates = pending.get('target_updates')
        if isinstance(target_updates, dict):
            for key, value in target_updates.items():
                if key in _ALLOWED_TARGET_UPDATE_KEYS:
                    effective[key] = value
    return effective


def _flush_pending_delete_locked(
    lib,
    projects_store: dict[str, Any],
    project: dict[str, Any],
    wr_store: WorkRecordStore,
) -> dict[str, Any] | None:
    """Complete any staged work-record deletion intent persisted on ``project`` (caller holds writer)."""
    pending_del = project.get('work_record_pending_delete')
    if not isinstance(pending_del, dict):
        return None
    project_id = project['id']
    raw_expected = pending_del.get('expected_chain')
    expected_chain = raw_expected if isinstance(raw_expected, dict) else None
    deleted = wr_store.delete_record(
        project_id,
        confirm=True,
        allow_missing=True,
        expected_chain=expected_chain,
    )
    from .assistant.project_chat import delete_project_chats_for_deleted_record

    effective_before_clear = _decorate_project(projects_store, _overlay_pending_target_updates(project))
    deleted_chats = delete_project_chats_for_deleted_record(
        lib,
        project_id,
        include_unrecorded=bool(effective_before_clear.get('work_record_enabled')),
    )
    deleted['deleted_project_chat_count'] = deleted_chats
    # Clear pending dual-log activities BEFORE clearing work_record_pending_delete so a crash
    # between the two calls can never leave stale selection/activity markers after deletion commits.
    _write_pending_activities_locked(lib, project_id, [], sync_if_missing=True)
    pending_ev = project.get('work_record_pending_event')
    if isinstance(pending_ev, dict):
        target_updates = pending_ev.get('target_updates')
        if isinstance(target_updates, dict):
            for key, value in target_updates.items():
                if key in _ALLOWED_TARGET_UPDATE_KEYS:
                    project[key] = value
    project['work_record_pending_event'] = None
    committed_gen = _committed_work_record_generation(project)
    raw_target = pending_del.get('target_generation')
    next_gen = (
        raw_target
        if not isinstance(raw_target, bool) and isinstance(raw_target, int) and raw_target > committed_gen
        else committed_gen + 1
    )
    project['work_record_generation'] = next_gen
    project['work_record_pending_delete'] = None
    _save_store(lib, projects_store)
    from .usage_migration import record_work_record_generation_floors_locked
    record_work_record_generation_floors_locked(lib, {project_id: next_gen}, create_dir=False)
    return deleted


def _flush_pending_governance_locked(
    lib,
    projects_store: dict[str, Any],
    project: dict[str, Any],
    wr_store: WorkRecordStore,
) -> None:
    """Complete any unfinished deletion, toggle governance, or override event persisted on ``project`` (caller holds writer)."""
    if project.get('work_record_pending_delete'):
        _flush_pending_delete_locked(lib, projects_store, project, wr_store)
        return
    pending = project.get('work_record_pending_event')
    if not pending:
        return
    project_id = project['id']
    wr_store.recover(project_id)
    existing_entries = wr_store.entries(project_id)
    if not any(entry.entry_id == pending['entry_id'] for entry in existing_entries):
        raw_actor = pending.get('actor')
        pending_actor = Actor.from_dict(raw_actor) if raw_actor is not None else Actor.user()
        pending_category = str(pending.get('category') or 'record_event')
        pending_attestation = str(pending.get('attestation') or 'system_recorded')
        wr_store.append(
            project_id,
            actor=pending_actor,
            entry_type=pending['entry_type'],
            category=pending_category,
            attestation=pending_attestation,
            producer=pending['producer'],
            summary=pending['summary'],
            details=pending['details'],
            entry_id=pending['entry_id'],
        )
    target_updates = pending.get('target_updates')
    if isinstance(target_updates, dict):
        for key, value in target_updates.items():
            if key in _ALLOWED_TARGET_UPDATE_KEYS:
                project[key] = value
    project['work_record_pending_event'] = None
    _save_store(lib, projects_store)


def _is_unsafe_char(ch: str, *, allow_whitespace: bool = False) -> bool:
    code = ord(ch)
    if 0xD800 <= code <= 0xDFFF or code == 127:
        return True
    if code < 32:
        return not (allow_whitespace and ch in ('\n', '\t'))
    return False


def _clip_line(value: Any, maximum: int = MAX_SUMMARY) -> str:
    """Normalize text onto one clean UTF-8 line without control/surrogate characters."""
    raw = str(value or '')
    cleaned = ' '.join(''.join(' ' if _is_unsafe_char(ch) else ch for ch in raw).split())
    if len(cleaned) <= maximum:
        return cleaned
    return cleaned[: max(1, maximum - 1)].rstrip() + '…'


def _clip_multiline(value: Any, maximum: int = MAX_QUOTATION_EXCERPT) -> str:
    """Normalize multiline UTF-8 text without unsafe control or surrogate characters."""
    raw = str(value or '').replace('\r\n', '\n').replace('\r', '\n')
    cleaned = ''.join(ch for ch in raw if not _is_unsafe_char(ch, allow_whitespace=True)).strip()
    if len(cleaned) <= maximum:
        return cleaned
    return cleaned[: max(1, maximum - 1)].rstrip() + '…'


def _preserve_valid_id(value: Any) -> tuple[str | None, bool]:
    """Return ``(exact_id, had_invalid)`` without ever rewriting a source identifier."""
    if value is None or value == '':
        return None, False
    if isinstance(value, str):
        try:
            return validate_identifier(value, 'source'), False
        except ValueError:
            return None, True
    return None, True


def _extract_locator_info(
    citation: dict[str, Any] | None,
) -> tuple[str, str | None, str | None, str | None]:
    """Return ``(display, type, origin, printed_page)`` from a supported citation locator.

    Never fabricates a printed page or treats extraction ordinals or untyped layout
    positions as citation locators.
    """
    loc = (citation or {}).get('locator')
    if not isinstance(loc, dict):
        return '', None, None, None
    raw_type = loc.get('type')
    if not isinstance(raw_type, str) or raw_type not in _SUPPORTED_LOCATOR_TYPES:
        return '', None, None, None
    loc_type = raw_type
    loc_origin = _clip_line(loc.get('origin'), 100) if isinstance(loc.get('origin'), str) and loc.get('origin').strip() else None
    loc_value = _clip_line(loc.get('value'), 200) if isinstance(loc.get('value'), str) and loc.get('value').strip() else None
    if not loc_value:
        return '', None, None, None
    if loc_type == 'page' and _EXTRACTION_PAGE_RE.search(loc_value):
        return '', None, None, None
    loc_display = _clip_line(loc.get('display') or '', 400)
    if not loc_display:
        loc_display = _clip_line(_LOCATOR_DISPLAY_PREFIXES[loc_type] + loc_value, 400)
    printed_page: str | None = None
    if loc_type == 'page' and (loc_origin == 'source_page_markers' or loc.get('verified') is True):
        printed_page = loc_value
    return loc_display, loc_type, loc_origin, printed_page


def _locator_suffix(
    locator_display: str,
    printed_page: str | None,
    locator_origin: str | None = None,
) -> str:
    if printed_page:
        if locator_origin == 'page_witness':
            return f' (p. {printed_page} via page witness)'
        return f' (p. {printed_page})'
    if locator_display:
        return f' ({locator_display})'
    return ''


def _attach_locator_details(
    details: dict[str, Any],
    citation: dict[str, Any] | None,
    locator_display: str,
    loc_type: str | None,
    loc_origin: str | None,
    printed_page: str | None,
) -> None:
    loc = (citation or {}).get('locator')
    if locator_display:
        details['locator'] = locator_display
        if loc_type:
            details['locator_type'] = loc_type
        if loc_origin:
            details['locator_origin'] = loc_origin
    if isinstance(loc, dict) and isinstance(loc.get('rung'), str) and loc['rung']:
        details['locator_rung'] = _clip_line(loc['rung'], 40)
    if printed_page:
        details['printed_page'] = printed_page
    if loc_origin == 'page_witness' and isinstance(loc, dict) and isinstance(loc.get('witness'), dict):
        w = loc['witness']
        for src_key, detail_key, maximum in (
            ('witness_id', 'page_witness_id', 160),
            ('witness_identity', 'page_witness_identity', 300),
            ('witness_kind', 'page_witness_kind', 40),
            ('edition_evidence', 'page_witness_edition_evidence', 1000),
            ('checked_by', 'page_witness_checked_by', 200),
            ('checked_at', 'page_witness_checked_at', 64),
            ('page', 'page_witness_page', 200),
        ):
            if isinstance(w.get(src_key), str) and w[src_key].strip():
                details[detail_key] = _clip_line(w[src_key], maximum)


_ORDINARY_TYPE_ERRNOS = frozenset({
    errno.ELOOP,
    errno.EISDIR,
    errno.ENOTDIR,
    getattr(errno, 'ENXIO', errno.EINVAL),
})
_PERMISSION_ERRNOS = frozenset({errno.EACCES, errno.EPERM})


def _map_pending_io_error(exc: OSError, label: str, *, is_dir: bool) -> ValueError | None:
    if exc.errno in _ORDINARY_TYPE_ERRNOS:
        kind = 'directory' if is_dir else 'file'
        return ValueError(f'{label} must be an ordinary {kind}.')
    if exc.errno in _PERMISSION_ERRNOS:
        return ValueError(f'{label} is not accessible due to filesystem permissions.')
    return None


def _raise_sanitized_io_error(exc: OSError, label: str, *, is_dir: bool) -> None:
    mapped = _map_pending_io_error(exc, label, is_dir=is_dir)
    if mapped is not None:
        raise mapped from None
    detail = os.strerror(exc.errno) if exc.errno else 'filesystem I/O error'
    raise OSError(exc.errno, f'{label}: {detail}') from None


def _assert_ordinary_dir_lstat(path: Path, label: str, *, allow_missing: bool = False) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if allow_missing:
            return False
        raise ValueError(f'{label} does not exist.') from None
    except OSError as exc:
        _raise_sanitized_io_error(exc, label, is_dir=True)
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f'{label} must be an ordinary directory.')
    return True


def _fsync_dir_safe(path: Path, label: str = 'Work-record store directory') -> None:
    try:
        _storage.fsync_dir(path)
    except OSError as exc:
        _raise_sanitized_io_error(exc, label, is_dir=True)


_PRIMARY_LOG_FOR_KIND = {
    'review_apply': ('curation.jsonl', 'Library curation log'),
    'annotation': ('curation.jsonl', 'Library curation log'),
    'usage': ('usage.jsonl', 'Library usage log'),
    'selection': ('selections.jsonl', 'Library selections log'),
}


def ensure_primary_log_durable_locked(lib, kind: str) -> None:
    """Ensure a visible primary log file and its directory entry are durable before completing Project recovery."""
    entry = _PRIMARY_LOG_FOR_KIND.get(kind)
    if entry is None:
        return
    filename, label = entry
    primary_path = lib.state / filename
    try:
        _storage.fsync_file(primary_path)
    except ValueError:
        raise ValueError(f'{label} must be an ordinary file.') from None
    except OSError as exc:
        _raise_sanitized_io_error(exc, label, is_dir=False)
    _fsync_dir_safe(lib.state, 'Library state directory')


def _resolve_actor_for_activity(actor: Actor | dict[str, Any] | None) -> Actor:
    return Actor.from_dict(actor) if actor is not None else Actor.user()


def selection_actor_key(actor: Actor | dict[str, Any] | None = None) -> str:
    """Collision-free actor discriminator so author and distinct agents never share a pending selection key."""
    resolved = _resolve_actor_for_activity(actor)
    return json.dumps([resolved.kind, resolved.id, resolved.name], ensure_ascii=False, separators=(',', ':'))


def selection_activity_entry_id(
    project_id: str,
    selection_id: str,
    actor: Actor | dict[str, Any] | None = None,
    *,
    suggestion_id: str | None = None,
) -> str:
    """Deterministic actor-scoped work-record entry ID for a project-linked selection."""
    resolved = _resolve_actor_for_activity(actor)
    if isinstance(suggestion_id, str) and suggestion_id.strip():
        return stable(
            'wre_sel',
            project_id,
            selection_id,
            resolved.kind,
            resolved.id,
            resolved.name,
            suggestion_id.strip(),
        )
    return stable('wre_sel', project_id, selection_id, resolved.kind, resolved.id, resolved.name)


def build_work_record_decision(
    *,
    project_id: str | None,
    authorized: bool,
    entry_id: str | None,
    actor: Actor | dict[str, Any] | None,
    producer: str,
    work_record_generation: int = 0,
) -> dict[str, Any]:
    """Build the durable recording-decision snapshot persisted alongside a primary log row."""
    cleaned_project_id = _clean_id(project_id, 'project') if _has_project_id(project_id) else None
    resolved_actor = _resolve_actor_for_activity(actor)
    cleaned_producer = validate_producer(producer)
    cleaned_entry_id = validate_identifier(entry_id, 'work-record entry') if entry_id is not None else None
    if isinstance(work_record_generation, bool) or not isinstance(work_record_generation, int) or work_record_generation < 0:
        raise ValueError('Work-record generation must be a non-negative integer.')
    return {
        'project_id': cleaned_project_id,
        'authorized': bool(authorized),
        'entry_id': cleaned_entry_id,
        'actor': resolved_actor.to_dict(),
        'producer': cleaned_producer,
        'work_record_generation': work_record_generation,
    }


def _validate_pending_activity_item(raw: Any, *, expected_project_id: str | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError('Pending work-record activity item must be a JSON object.')
    required_keys = {'pending_id', 'kind', 'project_id', 'entry_id', 'primary_key', 'payload'}
    optional_keys = {'work_record_generation'}
    raw_keys = set(raw)
    if not required_keys.issubset(raw_keys) or not raw_keys.issubset(required_keys | optional_keys):
        raise ValueError('Pending work-record activity item has invalid keys.')
    raw_item_gen = raw.get('work_record_generation')
    if raw_item_gen is not None and (isinstance(raw_item_gen, bool) or not isinstance(raw_item_gen, int) or raw_item_gen < 0):
        raise ValueError('Pending work-record activity work_record_generation must be a non-negative integer.')
    pending_id = validate_identifier(raw['pending_id'], 'pending activity')
    kind = raw['kind']
    if not isinstance(kind, str) or kind not in _PENDING_ACTIVITY_KINDS:
        raise ValueError('Pending work-record activity has an unsupported kind.')
    project_id = validate_identifier(raw['project_id'], 'project')
    if expected_project_id is not None and project_id != expected_project_id:
        raise ValueError('Pending work-record activity item belongs to a different project.')
    entry_id = validate_identifier(raw['entry_id'], 'work-record entry')
    pk = raw['primary_key']
    if not isinstance(pk, dict):
        raise ValueError('Pending work-record activity primary_key must be a JSON object.')
    required_pk_keys = {
        'review_apply': {'target_id', 'request_id'},
        'usage': {'usage_id'},
        'annotation': {'annotation_id', 'fingerprint'},
        'selection': {'selection_id', 'actor_key', 'operation_id'},
    }[kind]
    if set(pk) != required_pk_keys or any(not isinstance(v, str) or not v.strip() for v in pk.values()):
        raise ValueError(f'Pending work-record activity primary_key is invalid for {kind}.')
    payload = raw['payload']
    if not isinstance(payload, dict):
        raise ValueError('Pending work-record activity payload must be a JSON object.')
    expected_payload_keys = {
        'actor',
        'entry_type',
        'category',
        'summary',
        'details',
        'producer',
        'attestation',
        'timestamp',
    }
    if set(payload) != expected_payload_keys:
        raise ValueError('Pending work-record activity payload has invalid keys.')
    resolved_actor = Actor.from_dict(payload['actor'])
    cleaned_entry_type = validate_entry_type(payload['entry_type'])
    cleaned_attestation = validate_attestation(payload['attestation'])
    cleaned_details = validate_details(payload['details'])
    cleaned_category = _resolve_validated_category(
        actor=resolved_actor,
        entry_type=cleaned_entry_type,
        category=payload['category'],
        attestation=cleaned_attestation,
        details=cleaned_details,
    )
    cleaned_summary = validate_line(payload['summary'], 'Entry summary', maximum=MAX_SUMMARY, required=True)
    cleaned_producer = validate_producer(payload['producer'])
    raw_ts = payload['timestamp']
    cleaned_timestamp = validate_timestamp(raw_ts, 'Entry timestamp') if raw_ts is not None else None
    return {
        'pending_id': pending_id,
        'kind': kind,
        'project_id': project_id,
        'entry_id': entry_id,
        'primary_key': dict(pk),
        'work_record_generation': raw_item_gen,
        'payload': {
            'actor': resolved_actor.to_dict(),
            'entry_type': cleaned_entry_type,
            'category': cleaned_category,
            'summary': cleaned_summary,
            'details': cleaned_details,
            'producer': cleaned_producer,
            'attestation': cleaned_attestation,
            'timestamp': cleaned_timestamp,
        },
    }


def _read_pending_activities_locked(lib, project_id: str) -> list[dict[str, Any]]:
    """Read durable pending dual-log activities for ONE project without following symlinks (caller holds writer)."""
    cleaned_project_id = validate_identifier(project_id, 'project')
    label = 'Pending work-record activity file'
    _assert_ordinary_dir_lstat(lib.state, 'Library state directory')
    wr_dir = lib.state / WORK_RECORDS_DIRNAME
    if not _assert_ordinary_dir_lstat(wr_dir, 'Work-record store directory', allow_missing=True):
        return []
    path = pending_activities_path(lib, cleaned_project_id)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return []
    except OSError as exc:
        _raise_sanitized_io_error(exc, label, is_dir=False)
    stream = None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'{label} must be an ordinary file.')
        if st.st_size > MAX_PENDING_ACTIVITIES_BYTES:
            raise ValueError(f'{label} exceeds the maximum allowed size.')
        stream = os.fdopen(fd, 'rb')
    except OSError as exc:
        if stream is None:
            os.close(fd)
        _raise_sanitized_io_error(exc, label, is_dir=False)
    except BaseException:
        if stream is None:
            os.close(fd)
        raise
    try:
        with stream:
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = stream.read(65_536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_PENDING_ACTIVITIES_BYTES:
                    raise ValueError(f'{label} exceeds the maximum allowed size.')
                chunks.append(chunk)
            raw_bytes = b''.join(chunks)
    except OSError as exc:
        _raise_sanitized_io_error(exc, label, is_dir=False)
    try:
        raw_text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise ValueError(f'{label} is not valid UTF-8.') from exc
    try:
        parsed = parse_strict_json(raw_text)
    except ValueError as exc:
        raise ValueError(f'{label} is corrupt: {exc}') from exc
    if not isinstance(parsed, dict) or set(parsed) != {'schema_version', 'items'}:
        raise ValueError(f'{label} has invalid structure.')
    if type(parsed['schema_version']) is not int or parsed['schema_version'] != 1:
        raise ValueError(f'{label} has an unsupported schema version.')
    if not isinstance(parsed['items'], list):
        raise ValueError('Pending work-record activity items must be a list.')
    return [
        _validate_pending_activity_item(item, expected_project_id=cleaned_project_id)
        for item in parsed['items']
    ]


def _write_pending_activities_locked(
    lib,
    project_id: str,
    items: list[dict[str, Any]],
    *,
    sync_if_missing: bool = False,
) -> None:
    """Atomically write or remove durable pending dual-log activities for ONE project (caller holds writer)."""
    cleaned_project_id = validate_identifier(project_id, 'project')
    label = 'Pending work-record activity file'
    _assert_ordinary_dir_lstat(lib.state, 'Library state directory')
    wr_dir = lib.state / WORK_RECORDS_DIRNAME
    path = pending_activities_path(lib, cleaned_project_id)
    if not items:
        if not _assert_ordinary_dir_lstat(wr_dir, 'Work-record store directory', allow_missing=True):
            return
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            if sync_if_missing:
                _fsync_dir_safe(wr_dir, 'Work-record store directory')
            return
        except OSError as exc:
            _raise_sanitized_io_error(exc, label, is_dir=False)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'{label} must be an ordinary file.')
        try:
            os.unlink(path)
        except FileNotFoundError:
            if sync_if_missing:
                _fsync_dir_safe(wr_dir, 'Work-record store directory')
            return
        except OSError as exc:
            _raise_sanitized_io_error(exc, label, is_dir=False)
        _fsync_dir_safe(wr_dir, 'Work-record store directory')
        return

    existed = _assert_ordinary_dir_lstat(wr_dir, 'Work-record store directory', allow_missing=True)
    if not existed:
        try:
            wr_dir.mkdir(exist_ok=True)
        except OSError as exc:
            _raise_sanitized_io_error(exc, 'Work-record store directory', is_dir=True)
        _assert_ordinary_dir_lstat(wr_dir, 'Work-record store directory')
        _fsync_dir_safe(lib.state, 'Library state directory')
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        _raise_sanitized_io_error(exc, label, is_dir=False)
    if st is not None and not stat.S_ISREG(st.st_mode):
        raise ValueError(f'{label} must be an ordinary file.')

    validated_items = [
        _validate_pending_activity_item(item, expected_project_id=cleaned_project_id)
        for item in items
    ]
    payload = {'schema_version': 1, 'items': validated_items}
    try:
        fd, temp_name = tempfile.mkstemp(prefix=f'{PENDING_ACTIVITIES_PREFIX}{cleaned_project_id}.', dir=wr_dir)
    except OSError as exc:
        _raise_sanitized_io_error(exc, label, is_dir=False)
    stream = None
    try:
        try:
            stream = os.fdopen(fd, 'w', encoding='utf-8')
        except BaseException:
            if stream is None:
                os.close(fd)
            raise
        with stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        _fsync_dir_safe(wr_dir, 'Work-record store directory')
    except OSError as exc:
        _raise_sanitized_io_error(exc, label, is_dir=False)
    finally:
        try:
            os.unlink(temp_name)
        except OSError:
            pass


def stage_pending_activity_locked(
    lib,
    *,
    kind: str,
    project_id: str,
    entry_id: str,
    primary_key: dict[str, str],
    prepared: dict[str, Any],
) -> str:
    """Persist a per-project recovery record BEFORE appending to a primary library log (caller holds writer)."""
    cleaned_project_id = validate_identifier(project_id, 'project')
    actor_value = prepared['actor']
    actor_dict = actor_value.to_dict() if isinstance(actor_value, Actor) else Actor.from_dict(actor_value).to_dict()
    pending_id = uid('wpa')
    item = _validate_pending_activity_item(
        {
            'pending_id': pending_id,
            'kind': kind,
            'project_id': cleaned_project_id,
            'entry_id': entry_id,
            'primary_key': dict(primary_key),
            'work_record_generation': project_work_record_generation_locked(lib, cleaned_project_id),
            'payload': {
                'actor': actor_dict,
                'entry_type': prepared['entry_type'],
                'category': prepared['category'],
                'summary': prepared['summary'],
                'details': prepared['details'],
                'producer': prepared['producer'],
                'attestation': prepared.get('attestation', 'system_recorded'),
                'timestamp': prepared.get('timestamp'),
            },
        },
        expected_project_id=cleaned_project_id,
    )
    items = _read_pending_activities_locked(lib, cleaned_project_id)
    items.append(item)
    _write_pending_activities_locked(lib, cleaned_project_id, items)
    return pending_id


def clear_pending_activity_locked(lib, project_id: str, pending_id: str) -> None:
    """Remove a completed or superseded pending activity record for ONE project (caller holds writer)."""
    cleaned_project_id = validate_identifier(project_id, 'project')
    items = _read_pending_activities_locked(lib, cleaned_project_id)
    remaining = [item for item in items if item['pending_id'] != pending_id]
    if len(remaining) != len(items):
        _write_pending_activities_locked(lib, cleaned_project_id, remaining)


def _decision_generation(decision: dict[str, Any]) -> int:
    raw_gen = decision.get('work_record_generation', 0)
    if isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or raw_gen < 0:
        return 0
    return raw_gen


def _decision_authorizes_pending_item(
    event: dict[str, Any],
    item: dict[str, Any],
    *,
    current_generation: int = 0,
) -> bool:
    decision = event.get('work_record_decision')
    if not isinstance(decision, dict):
        return current_generation == 0  # Legacy row without a saved decision predates any deletion.
    if current_generation > _decision_generation(decision):
        return False
    return (
        decision.get('authorized') is True
        and decision.get('project_id') == item['project_id']
        and decision.get('entry_id') == item['entry_id']
    )


def _item_generation(item: dict[str, Any]) -> int | None:
    raw_gen = item.get('work_record_generation')
    if raw_gen is None:
        return None
    if isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or raw_gen < 0:
        return 0
    return raw_gen


def _is_primary_committed(lib, item: dict[str, Any], *, current_generation: int = 0) -> bool:
    item_gen = _item_generation(item)
    if item_gen is not None and current_generation > item_gen:
        return False
    kind = item['kind']
    pk = item['primary_key']
    if kind == 'review_apply':
        return any(
            event.get('review_request_id') == pk['request_id']
            and event.get('target_id') == pk['target_id']
            and _decision_authorizes_pending_item(event, item, current_generation=current_generation)
            for event in lib._curation()
        )
    if kind == 'annotation':
        return any(
            event.get('id') == pk['annotation_id']
            and _decision_authorizes_pending_item(event, item, current_generation=current_generation)
            for event in lib._curation()
        )
    if kind == 'usage':
        return any(
            event.get('id') == pk['usage_id']
            and _decision_authorizes_pending_item(event, item, current_generation=current_generation)
            for event in jsonl(lib.state / 'usage.jsonl')
        )
    if kind == 'selection':
        if item_gen is None and current_generation > 0:
            return False
        return any(
            event.get('id') == pk['selection_id']
            and event.get('selection_operation_id') == pk['operation_id']
            for event in jsonl(lib.state / 'selections.jsonl')
        )
    return False


def _complete_pending_activity_locked(
    lib,
    item: dict[str, Any],
    wr_store: WorkRecordStore,
) -> dict[str, Any] | None:
    """Append an already-committed pending activity idempotently under ``writer(lib.state)``."""
    project_id = item['project_id']
    projects_store = load_store(lib)
    project = projects_store.get('projects', {}).get(project_id)
    if project is None:
        return None
    if project.get('work_record_pending_delete'):
        _flush_pending_delete_locked(lib, projects_store, project, wr_store)
        return None
    item_gen = _item_generation(item)
    current_gen = _project_work_record_generation(project)
    if item_gen is not None and current_gen > item_gen:
        return None
    if item_gen is None and current_gen > 0 and not _is_primary_committed(
        lib, item, current_generation=current_gen
    ):
        return None
    if project.get('work_record_pending_event'):
        _flush_pending_governance_locked(lib, projects_store, project, wr_store)
    wr_store.recover(project_id)
    existing = next((entry for entry in wr_store.entries(project_id) if entry.entry_id == item['entry_id']), None)
    if existing is not None:
        return existing.to_dict()
    payload = item['payload']
    entry = wr_store.append(
        project_id,
        actor=Actor.from_dict(payload['actor']),
        entry_type=payload['entry_type'],
        category=payload['category'],
        summary=payload['summary'],
        details=payload['details'],
        producer=payload['producer'],
        attestation=payload['attestation'],
        timestamp=payload['timestamp'],
        entry_id=item['entry_id'],
    )
    return entry.to_dict()


def _flush_pending_activities_locked(
    lib,
    wr_store: WorkRecordStore,
    *,
    project_id: str,
) -> list[dict[str, Any]]:
    """Complete committed pending dual-log activities and discard uncommitted ones for ONE project (caller holds writer)."""
    cleaned_project_id = validate_identifier(project_id, 'project')
    items = _read_pending_activities_locked(lib, cleaned_project_id)
    if not items:
        return []
    completed: list[dict[str, Any]] = []
    remaining = list(items)
    current_generation = project_work_record_generation_locked(lib, cleaned_project_id)
    for item in items:
        if _is_primary_committed(lib, item, current_generation=current_generation):
            ensure_primary_log_durable_locked(lib, item['kind'])
            entry_dict = _complete_pending_activity_locked(lib, item, wr_store)
            if entry_dict is not None:
                completed.append(entry_dict)
        remaining = [entry for entry in remaining if entry['pending_id'] != item['pending_id']]
        _write_pending_activities_locked(lib, cleaned_project_id, remaining)
    return completed


def _recover_committed_decision_entry_locked(
    lib,
    kind: str,
    decision: dict[str, Any],
    *,
    match_fn,
    rebuild_prepared_fn,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Recover a committed primary operation strictly according to its persisted recording decision.

    Returns ``(work_record_entry, pending_project_id, pending_id_to_clear)``.
    Never creates an entry when the original decision did not authorize one, even if
    project settings changed or a project was supplied on retry, and never resurrects
    an entry whose work-record generation has been explicitly deleted.
    """
    if decision.get('authorized') is not True:
        return None, None, None

    orig_project_id = validate_identifier(decision.get('project_id'), 'project')
    projects_store = load_store(lib)
    raw_project = projects_store.get('projects', {}).get(orig_project_id)
    if raw_project is None:
        return None, None, None
    if _project_work_record_generation(raw_project) > _decision_generation(decision):
        return None, None, None

    ensure_primary_log_durable_locked(lib, kind)
    orig_entry_id = validate_identifier(decision.get('entry_id'), 'work-record entry')
    orig_actor = Actor.from_dict(decision.get('actor'))
    orig_producer = validate_producer(decision.get('producer'))
    wr_store = work_record_store(lib)

    items = _read_pending_activities_locked(lib, orig_project_id)
    match = next((item for item in items if match_fn(item)), None)
    if match is not None:
        work_entry = _complete_pending_activity_locked(lib, match, wr_store)
        return work_entry, orig_project_id, match['pending_id']

    if raw_project.get('work_record_pending_delete') or raw_project.get('work_record_pending_event'):
        _flush_pending_governance_locked(lib, projects_store, raw_project, wr_store)

    wr_store.recover(orig_project_id)
    existing = next(
        (entry for entry in wr_store.entries(orig_project_id) if entry.entry_id == orig_entry_id),
        None,
    )
    if existing is not None:
        return existing.to_dict(), orig_project_id, None

    prepared = rebuild_prepared_fn(orig_project_id, orig_actor, orig_producer)
    if prepared is None:
        return None, orig_project_id, None
    entry = wr_store.append(
        orig_project_id,
        actor=prepared['actor'],
        entry_type=prepared['entry_type'],
        category=prepared['category'],
        summary=prepared['summary'],
        details=prepared['details'],
        producer=prepared['producer'],
        attestation=prepared.get('attestation', 'system_recorded'),
        timestamp=prepared.get('timestamp'),
        entry_id=orig_entry_id,
    )
    return entry.to_dict(), orig_project_id, None


def annotation_recovery_fingerprint(
    project_id: str,
    target_id: str,
    rec: dict[str, Any],
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> str:
    """Compute a deterministic fingerprint to match an interrupted annotation retry."""
    if actor is not None:
        resolved_actor = Actor.from_dict(actor)
    elif rec.get('origin') == 'codex':
        resolved_actor = Actor.agent('Codex')
    else:
        resolved_actor = Actor.user()
    cleaned_producer = validate_producer(producer)
    body = {
        'field': rec.get('field'),
        'value': rec.get('value'),
        'status': rec.get('status'),
        'evidence': rec.get('evidence'),
        'origin': rec.get('origin'),
        'actor': resolved_actor.to_dict(),
        'producer': cleaned_producer,
    }
    return stable(
        'annfp',
        project_id,
        str(target_id),
        json.dumps(body, sort_keys=True, ensure_ascii=False),
    )


def recover_annotation_by_request_id_locked(
    lib,
    target_id: str,
    existing_rec: dict[str, Any],
) -> dict[str, Any] | None:
    """Recover or return the durable work-record entry for an existing request_id annotation (caller holds writer)."""
    decision = existing_rec.get('work_record_decision')
    if not isinstance(decision, dict):
        return None
    ann_id = str(existing_rec.get('id') or '')
    work_entry, pending_project_id, pending_id = _recover_committed_decision_entry_locked(
        lib,
        'annotation',
        decision,
        match_fn=lambda item: item['kind'] == 'annotation' and item['primary_key']['annotation_id'] == ann_id,
        rebuild_prepared_fn=lambda pid, act, prod: prepare_annotation_activity(
            lib, pid, target_id, existing_rec, actor=act, producer=prod
        ),
    )
    if pending_project_id is not None and pending_id is not None:
        clear_pending_activity_locked(lib, pending_project_id, pending_id)
    return work_entry


def recover_pending_annotation_activity_locked(
    lib,
    project_id: str | None,
    target_id: str,
    rec: dict[str, Any],
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Recover an interrupted project-linked annotation retry without duplicating curation.jsonl."""
    if not _has_project_id(project_id):
        return None
    try:
        cleaned_project_id = _clean_id(project_id, 'project')
    except ValueError:
        return None
    fingerprint = annotation_recovery_fingerprint(
        cleaned_project_id, target_id, rec, actor=actor, producer=producer
    )
    items = _read_pending_activities_locked(lib, cleaned_project_id)
    match = next(
        (
            item
            for item in items
            if item['kind'] == 'annotation'
            and item['project_id'] == cleaned_project_id
            and item['primary_key']['fingerprint'] == fingerprint
        ),
        None,
    )
    if match is None:
        return None
    existing_rec = next(
        (event for event in lib._curation() if event.get('id') == match['primary_key']['annotation_id']),
        None,
    )
    current_generation = project_work_record_generation_locked(lib, cleaned_project_id)
    if existing_rec is None or not _decision_authorizes_pending_item(
        existing_rec, match, current_generation=current_generation
    ):
        clear_pending_activity_locked(lib, cleaned_project_id, match['pending_id'])
        return None
    ensure_primary_log_durable_locked(lib, 'annotation')
    wr_store = work_record_store(lib)
    work_entry = _complete_pending_activity_locked(lib, match, wr_store)
    clear_pending_activity_locked(lib, cleaned_project_id, match['pending_id'])
    if work_entry is None:
        return None
    return existing_rec, work_entry


def recover_usage_retry_activity_locked(
    lib,
    existing_rec: dict[str, Any],
    *,
    citation: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Recover or return the durable work-record entry for a retried usage row (caller holds writer)."""
    usage_id = str(existing_rec.get('id') or '')
    decision = existing_rec.get('work_record_decision')
    if isinstance(decision, dict):
        work_entry, pending_project_id, pending_id = _recover_committed_decision_entry_locked(
            lib,
            'usage',
            decision,
            match_fn=lambda item: item['kind'] == 'usage' and item['primary_key']['usage_id'] == usage_id,
            rebuild_prepared_fn=lambda pid, act, prod: prepare_usage_activity(
                lib, pid, existing_rec, citation=citation, actor=act, producer=prod
            ),
        )
        if pending_project_id is not None and pending_id is not None:
            clear_pending_activity_locked(lib, pending_project_id, pending_id)
        return work_entry

    legacy_project_id = existing_rec.get('project_id')
    if not isinstance(legacy_project_id, str) or not legacy_project_id.strip():
        return None
    try:
        cleaned_project_id = _clean_id(legacy_project_id, 'project')
    except ValueError:
        return None
    items = _read_pending_activities_locked(lib, cleaned_project_id)
    match = next(
        (
            item
            for item in items
            if item['kind'] == 'usage' and item['primary_key']['usage_id'] == usage_id
        ),
        None,
    )
    if match is None:
        return None
    if project_work_record_generation_locked(lib, cleaned_project_id) > 0:
        clear_pending_activity_locked(lib, cleaned_project_id, match['pending_id'])
        return None
    ensure_primary_log_durable_locked(lib, 'usage')
    wr_store = work_record_store(lib)
    work_entry = _complete_pending_activity_locked(lib, match, wr_store)
    clear_pending_activity_locked(lib, cleaned_project_id, match['pending_id'])
    return work_entry


def recover_pending_selection_activity_locked(
    lib,
    project_id: str | None,
    selection_id: str,
    *,
    actor: Actor | dict[str, Any] | None = None,
    existing_operation_id: str | None = None,
    suggestion_id: str | None = None,
) -> dict[str, Any] | None:
    """Complete a missing project work-record entry for one actor on retried selection creation (caller holds writer)."""
    if not _has_project_id(project_id):
        return None
    if not isinstance(existing_operation_id, str) or not existing_operation_id.strip():
        return None
    try:
        cleaned_project_id = _clean_id(project_id, 'project')
    except ValueError:
        return None
    expected_actor_key = selection_actor_key(actor)
    expected_entry_id = selection_activity_entry_id(
        cleaned_project_id, selection_id, actor, suggestion_id=suggestion_id
    )
    items = _read_pending_activities_locked(lib, cleaned_project_id)
    match = next(
        (
            item
            for item in items
            if item['kind'] == 'selection'
            and item['project_id'] == cleaned_project_id
            and item['entry_id'] == expected_entry_id
            and item['primary_key']['selection_id'] == selection_id
            and item['primary_key']['actor_key'] == expected_actor_key
            and item['primary_key']['operation_id'] == existing_operation_id
        ),
        None,
    )
    if match is None:
        return None
    ensure_primary_log_durable_locked(lib, 'selection')
    wr_store = work_record_store(lib)
    work_entry = _complete_pending_activity_locked(lib, match, wr_store)
    clear_pending_activity_locked(lib, cleaned_project_id, match['pending_id'])
    return work_entry


def recover_pending_review_apply_activity_locked(
    lib,
    target_id: str,
    request_id: str,
    *,
    project_id: str | None = None,
    prior: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Recover a committed review-apply work-record entry strictly from its original recording decision.

    Returns ``(work_record_entry, pending_project_id, pending_id_to_clear_after_draft_save)``.
    Raises if recovery or chain verification fails so the caller never reports false success.
    """
    saved_decision = next(
        (
            event.get('work_record_decision')
            for event in (prior or [])
            if isinstance(event.get('work_record_decision'), dict)
        ),
        None,
    )
    if saved_decision is not None:
        return _recover_committed_decision_entry_locked(
            lib,
            'review_apply',
            saved_decision,
            match_fn=lambda item: (
                item['kind'] == 'review_apply'
                and item['primary_key']['target_id'] == target_id
                and item['primary_key']['request_id'] == request_id
            ),
            rebuild_prepared_fn=lambda pid, act, prod: prepare_review_apply_activity(
                lib, pid, target_id, prior or [], actor=act, producer=prod
            ),
        )

    # Legacy curation rows without a persisted decision only recover an explicit staged marker;
    # never fabricate a new entry from current project settings or retry arguments.
    if not _has_project_id(project_id):
        return None, None, None
    assert project_id is not None
    cleaned_project_id = _clean_id(project_id, 'project')
    items = _read_pending_activities_locked(lib, cleaned_project_id)
    match = next(
        (
            item
            for item in items
            if item['kind'] == 'review_apply'
            and item['primary_key']['target_id'] == target_id
            and item['primary_key']['request_id'] == request_id
        ),
        None,
    )
    if match is None:
        return None, None, None
    if project_work_record_generation_locked(lib, cleaned_project_id) > 0:
        clear_pending_activity_locked(lib, cleaned_project_id, match['pending_id'])
        return None, None, None
    ensure_primary_log_durable_locked(lib, 'review_apply')
    wr_store = work_record_store(lib)
    work_entry = _complete_pending_activity_locked(lib, match, wr_store)
    return work_entry, cleaned_project_id, match['pending_id']


def clear_pending_review_apply_activity_locked(
    lib,
    target_id: str,
    request_id: str,
    *,
    project_id: str | None = None,
) -> None:
    """Clear any leftover pending review-apply recovery marker once the draft receipt is saved."""
    if not _has_project_id(project_id):
        return
    assert project_id is not None
    cleaned_project_id = _clean_id(project_id, 'project')
    items = _read_pending_activities_locked(lib, cleaned_project_id)
    remaining = [
        item
        for item in items
        if not (
            item['kind'] == 'review_apply'
            and item['primary_key']['target_id'] == target_id
            and item['primary_key']['request_id'] == request_id
        )
    ]
    if len(remaining) != len(items):
        _write_pending_activities_locked(lib, cleaned_project_id, remaining)


def recover_project_work_record(lib, project_id: str) -> dict[str, Any]:
    """Recover interrupted governance events, dual-log activities, and pending appends for a project."""
    cleaned_id = _clean_id(project_id, 'project')
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        store = load_store(lib)
        project = _require_project(store, cleaned_id)
        if project.get('work_record_pending_delete') or project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, project, wr_store)
        recovered_entries = _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_id)
        verification = wr_store.recover(cleaned_id)
        if verification.valid and not project.get('work_record_pending_delete'):
            inspected = wr_store.inspect(cleaned_id)
            latest_sub = inspected.get('latest_submission') if isinstance(inspected, dict) else None
            if isinstance(latest_sub, dict) and latest_sub.get('submission_id'):
                sealed_id = str(latest_sub['submission_id'])
                sealed_ts = str(latest_sub.get('timestamp') or '')
                if not project.get('submitted') or project.get('latest_submission_id') != sealed_id:
                    project['submitted'] = True
                    if sealed_ts:
                        project['submitted_at'] = sealed_ts
                        project['updated_at'] = sealed_ts
                    project['latest_submission_id'] = sealed_id
                    _save_store(lib, store)
        decorated = _decorate_project(store, project)
        return {
            **verification.to_dict(),
            'project_id': decorated['id'],
            'project_title': decorated['title'],
            'enabled': bool(decorated.get('work_record_enabled')),
            'recovered_entries': recovered_entries,
        }


def initialize_project_work_record(
    lib,
    project: dict[str, Any],
    *,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Record the opening governance entry when a new project starts with work recording on."""
    cleaned_producer = validate_producer(producer)
    if not project.get('work_record_enabled'):
        return None
    store = work_record_store(lib)
    entry = store.append(
        project['id'],
        actor=Actor.user(),
        entry_type='work_record_enabled',
        category='record_event',
        producer=cleaned_producer,
        summary='Enabled Project work record.',
        details={
            'enabled': True,
            'source': project.get('work_record_source', 'default'),
        },
    )
    return entry.to_dict()


def create_project_with_work_record(
    lib,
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
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Atomically create a Project and initialize its work record before committing projects.json."""
    cleaned_producer = validate_producer(producer)
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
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
        return decorated


def _toggle_and_update_project_locked(
    lib,
    project_id: str,
    *,
    title: Any = _UNSET,
    description: Any = _UNSET,
    ai_policy: Any = _UNSET,
    ai_policy_restrictions: Any = _UNSET,
    ai_activity_rules: Any = _UNSET,
    ai_activity_rule_updates: Any = _UNSET,
    citation_style: Any = _UNSET,
    course_id: Any = _UNSET,
    enabled: Any = _UNSET,
    include_assistive_technology_disclosure: Any = _UNSET,
    retain_until: Any = _UNSET,
    producer: str = 'reading_room',
    include_work_record: bool = False,
) -> dict[str, Any]:
    """Update project fields and execute a recoverable work-record toggle under one writer lock."""
    if enabled is not _UNSET and enabled is not None and not isinstance(enabled, bool):
        raise ValueError('Project work record setting must be true, false, or null (default).')
    cleaned_producer = validate_producer(producer)
    cleaned_id = _clean_id(project_id, 'project')
    wr_store = work_record_store(lib)

    with _work_records_writer(lib):
        store = load_store(lib)
        project = _require_project(store, cleaned_id)

        # 1. Recover any previously interrupted governance transition or committed activity before evaluating the new update.
        if project.get('work_record_pending_delete') or project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, project, wr_store)
        _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_id)

        before_decorated = _decorate_project(store, project)
        effective_before = bool(before_decorated['work_record_enabled'])

        # 2. Validate all requested updates on a copy before mutating the store.
        pre_detached_project_series, pre_detached_pending_series = _extract_legacy_project_series(store)
        candidate_project = copy.deepcopy(project)
        after_decorated = _apply_project_update_locked(
            store,
            candidate_project,
            title=title,
            description=description,
            ai_policy=ai_policy,
            ai_policy_restrictions=ai_policy_restrictions,
            ai_activity_rules=ai_activity_rules,
            ai_activity_rule_updates=ai_activity_rule_updates,
            citation_style=citation_style,
            course_id=course_id,
            work_record_enabled=enabled,
            include_assistive_technology_disclosure=include_assistive_technology_disclosure,
            retain_until=retain_until,
        )
        effective_after = bool(after_decorated['work_record_enabled'])

        # Parent/metadata updates that neither set work_record_enabled nor change effective
        # recording state stay non-governing and emit no work-record events.
        if enabled is _UNSET and effective_before == effective_after:
            store['projects'][cleaned_id] = candidate_project
            _save_store(
                lib,
                store,
                pre_detached_project_series=pre_detached_project_series,
                pre_detached_pending_project_series=pre_detached_pending_series,
            )
            decorated = _decorate_project(store, candidate_project)
            if not include_work_record:
                return decorated
            return _with_optional_work_record_snapshot(wr_store, decorated, projects_store=store)

        if project.get('archived'):
            raise ValueError('Restore this archived project before changing its Project work record setting.')

        # 3. Verify chain integrity before changing projects.json.
        verification = wr_store.verify(cleaned_id)
        if not verification.valid:
            first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
            raise WorkRecordIntegrityError(
                f'Cannot change recording state on a tampered Project work record: {first_msg}',
                verification=verification,
            )

        target_updates: dict[str, Any] = {'updated_at': candidate_project['updated_at']}
        if title is not _UNSET:
            target_updates['title'] = candidate_project['title']
        if description is not _UNSET:
            target_updates['description'] = candidate_project['description']
        if ai_policy is not _UNSET:
            target_updates['ai_policy'] = candidate_project['ai_policy']
        if ai_policy_restrictions is not _UNSET:
            target_updates['ai_policy_restrictions'] = candidate_project['ai_policy_restrictions']
        if ai_activity_rules is not _UNSET or ai_activity_rule_updates is not _UNSET:
            target_updates['ai_activity_rules'] = candidate_project['ai_activity_rules']
        if citation_style is not _UNSET:
            target_updates['citation_style'] = candidate_project['citation_style']
        if course_id is not _UNSET:
            target_updates['course_id'] = candidate_project['course_id']
        if enabled is not _UNSET:
            target_updates['work_record_enabled'] = candidate_project['work_record_enabled']
        if include_assistive_technology_disclosure is not _UNSET:
            target_updates['include_assistive_technology_disclosure'] = candidate_project[
                'include_assistive_technology_disclosure'
            ]
        if retain_until is not _UNSET:
            target_updates['retain_until'] = candidate_project['retain_until']

        if effective_after != effective_before:
            from .assistant.chat import has_active_project_chat_request

            if has_active_project_chat_request(cleaned_id, state_dir=lib.state):
                raise ValueError(
                    'Stop the in-progress assistant chat reply for this project before changing its work-record recording setting.'
                )

        new_event: dict[str, Any] | None = None
        if effective_after and (not effective_before or verification.entry_count == 0):
            new_event = {
                'entry_id': uid('wre'),
                'entry_type': 'work_record_enabled',
                'producer': cleaned_producer,
                'summary': 'Enabled Project work record.',
                'details': {
                    'enabled': True,
                    'source': after_decorated.get('work_record_source', 'project'),
                },
                'target_updates': target_updates,
            }
        elif not effective_after and effective_before and verification.entry_count > 0:
            new_event = {
                'entry_id': uid('wre'),
                'entry_type': 'work_record_disabled',
                'producer': cleaned_producer,
                'summary': 'Paused Project work record. Existing entries remain intact.',
                'details': {
                    'enabled': False,
                    'retained': True,
                },
                'target_updates': target_updates,
            }

        if new_event is not None:
            # Detach legacy Series records BEFORE staging the new post-migration governance
            # event so resetting work_record_enabled=None resolves to standalone default (False)
            # rather than being rewritten back to the retired Series default during _save_store.
            if _store_has_legacy_series(store):
                migrate_stamp = now()
                _archive_legacy_series_records(
                    lib,
                    store.get('series'),
                    stamp=migrate_stamp,
                    project_series=pre_detached_project_series,
                    pending_project_series=pre_detached_pending_series,
                )
                _migrate_series_store_in_memory(store, stamp=migrate_stamp)

            # 4. Stage ONLY the pending governance intent in projects.json while keeping the
            #    last committed setting intact until the governance entry is durable.
            project['work_record_pending_event'] = new_event
            _save_store(lib, store)

            # 5. Append the durable governance entry, then commit target_updates and clear pending.
            _flush_pending_governance_locked(lib, store, project, wr_store)
            committed = project
        else:
            candidate_project['work_record_pending_event'] = None
            store['projects'][cleaned_id] = candidate_project
            _save_store(
                lib,
                store,
                pre_detached_project_series=pre_detached_project_series,
                pre_detached_pending_project_series=pre_detached_pending_series,
            )
            committed = candidate_project

        decorated = _decorate_project(store, committed)
        if not include_work_record:
            return decorated
        return _with_optional_work_record_snapshot(wr_store, decorated, projects_store=store)


def _chain_valid_from_verification(verification: dict[str, Any] | None) -> bool:
    """Determine whether the project's hash chain itself verified valid (independent of archive faults)."""
    if not isinstance(verification, dict):
        return False
    if verification.get('valid') is True:
        return True
    issues = verification.get('issues')
    if not isinstance(issues, list) or not issues:
        return False
    return all(
        isinstance(issue, dict)
        and str(issue.get('code') or '').startswith(
            ('conversation_', 'missing_conversation_', 'invalid_conversation_')
        )
        for issue in issues
    )


def _latest_fingerprint_summary(
    entries: Sequence[dict[str, Any]] | None,
    chain_valid: bool,
    *,
    record_id: str | None = None,
) -> dict[str, Any] | None:
    """Return metadata for the most recent verified ``record_fingerprint_shared`` entry, if any."""
    if not chain_valid or not isinstance(entries, Sequence):
        return None
    expected_tag = compute_record_tag(record_id) if isinstance(record_id, str) and record_id.strip() else None
    for idx in range(len(entries) - 1, -1, -1):
        entry = entries[idx]
        if not isinstance(entry, dict) or entry.get('entry_type') != 'record_fingerprint_shared':
            continue
        details = entry.get('details')
        if not isinstance(details, dict):
            continue
        fp = details.get('fingerprint')
        if not isinstance(fp, str) or not fp.strip():
            continue
        try:
            parsed_fp = parse_record_fingerprint(fp)
        except ValueError:
            continue
        if expected_tag is not None and parsed_fp.record_tag != expected_tag:
            continue
        if idx < 1:
            continue
        prev_entry = entries[idx - 1]
        if not isinstance(prev_entry, dict):
            continue
        if prev_entry.get('seq') != parsed_fp.head_seq or prev_entry.get('content_hash') != parsed_fp.head_hash:
            continue
        if entry.get('seq') != parsed_fp.head_seq + 1:
            continue
        return {
            'fingerprint': parsed_fp.canonical,
            'format_version': parsed_fp.format_version,
            'record_tag': parsed_fp.record_tag,
            'fingerprinted_seq': parsed_fp.head_seq,
            'fingerprinted_hash': parsed_fp.head_hash,
            'utc_time': parsed_fp.utc_time,
            'spoken_summary': parsed_fp.spoken_summary,
            'note': details.get('note') if isinstance(details.get('note'), str) else '',
            'delivery_claimed': bool(details.get('delivery_claimed', False)),
            'entry_id': entry.get('entry_id') or '',
            'entry_seq': entry.get('seq'),
            'recorded_at': entry.get('timestamp') or '',
            'actor': entry.get('actor'),
        }
    return None


def _with_optional_work_record_snapshot(
    wr_store: WorkRecordStore,
    decorated: dict[str, Any],
    *,
    projects_store: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach a read-only work-record snapshot without masking an already-committed toggle."""
    try:
        inspected = wr_store.inspect(decorated['id'])
    except (OSError, ValueError):
        return {'project': decorated, 'work_record': None}
    chain_valid = _chain_valid_from_verification(inspected.get('verification'))
    linked_ids = {item['conversation_id'] for item in inspected.get('linked_conversations', [])}
    titles: dict[str, str] = {}
    if isinstance(projects_store, dict):
        raw_projects = projects_store.get('projects')
        if isinstance(raw_projects, dict):
            titles = {
                str(pid): str(item.get('title') or pid)
                for pid, item in raw_projects.items()
                if isinstance(item, dict)
            }
    try:
        all_conversations = _enrich_conversation_projects(
            wr_store.list_conversations(
                verify_content=False,
                record_link_overrides={decorated['id']: (chain_valid, linked_ids)},
            ),
            titles,
        )
        available = [
            item
            for item in all_conversations
            if item['conversation_id'] not in linked_ids and item.get('integrity_valid') is not False
        ]
        available_ok = True
    except (OSError, ValueError):
        available = []
        available_ok = False
    retention_project = decorated
    if isinstance(projects_store, dict):
        raw_projects_map = projects_store.get('projects')
        if isinstance(raw_projects_map, dict):
            raw_proj = raw_projects_map.get(decorated['id'])
            if isinstance(raw_proj, dict) and raw_proj.get('work_record_pending_event'):
                retention_project = _decorate_project(projects_store, _overlay_pending_target_updates(raw_proj))
    return {
        'project': decorated,
        'work_record': {
            **inspected,
            'project_id': decorated['id'],
            'project_title': decorated['title'],
            'enabled': bool(decorated.get('work_record_enabled')),
            'override': decorated.get('work_record_override'),
            'source': decorated.get('work_record_source', 'default'),
            'archived': bool(decorated.get('archived')),
            'retention': evaluate_work_record_retention(retention_project),
            'latest_fingerprint': _latest_fingerprint_summary(
                inspected.get('entries'),
                chain_valid,
                record_id=decorated['id'],
            ),
            'available_conversations': available,
            'available_conversations_available': available_ok,
        },
    }


def set_project_work_record(
    lib,
    project_id: str,
    *,
    enabled: bool | None,
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Enable, pause, or reset a project's work record without ever deleting entries."""
    return _toggle_and_update_project_locked(
        lib,
        project_id,
        enabled=enabled,
        producer=producer,
        include_work_record=True,
    )


def update_project_with_work_record(
    lib,
    project_id: str,
    *,
    title: Any = _UNSET,
    description: Any = _UNSET,
    ai_policy: Any = _UNSET,
    ai_policy_restrictions: Any = _UNSET,
    ai_activity_rules: Any = _UNSET,
    ai_activity_rule_updates: Any = _UNSET,
    citation_style: Any = _UNSET,
    course_id: Any = _UNSET,
    work_record_enabled: Any = _UNSET,
    include_assistive_technology_disclosure: Any = _UNSET,
    retain_until: Any = _UNSET,
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Update Project metadata together with any governed work-record transition atomically."""
    return _toggle_and_update_project_locked(
        lib,
        project_id,
        title=title,
        description=description,
        ai_policy=ai_policy,
        ai_policy_restrictions=ai_policy_restrictions,
        ai_activity_rules=ai_activity_rules,
        ai_activity_rule_updates=ai_activity_rule_updates,
        citation_style=citation_style,
        course_id=course_id,
        enabled=work_record_enabled,
        include_assistive_technology_disclosure=include_assistive_technology_disclosure,
        retain_until=retain_until,
        producer=producer,
    )


def _normalize_optional_project_id(project_id: Any, *, require_enabled: bool) -> str | None:
    if project_id is None:
        if require_enabled:
            raise ValueError('Provide a project ID.')
        return None
    if not isinstance(project_id, str):
        raise ValueError('Invalid project identifier.')
    if project_id == '':
        if require_enabled:
            raise ValueError('Provide a project ID.')
        return None
    if not project_id.strip():
        raise ValueError('Provide a valid project ID.')
    return _clean_id(project_id, 'project')


def _prepare_writable_work_record_locked(
    lib,
    project_id: str,
    wr_store: WorkRecordStore,
) -> dict[str, Any]:
    """Verify project is active & enabled, flushing pending governance/activities first (caller holds writer)."""
    from .usage_migration import recover_pending_migrations_if_needed_locked
    recover_pending_migrations_if_needed_locked(lib)
    cleaned_id = _clean_id(project_id, 'project')
    store = load_store(lib)
    project = _require_project(store, cleaned_id)
    if project.get('archived'):
        raise ValueError('Cannot add work-record entries to an archived project. Restore the project first.')
    if project.get('work_record_pending_delete') or project.get('work_record_pending_event'):
        _flush_pending_governance_locked(lib, store, project, wr_store)
    _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_id)
    decorated = _decorate_project(store, project)
    if not decorated.get('work_record_enabled'):
        raise ValueError('Enable the Project work record for this project before recording entries.')
    return decorated


def _preflight_project_activity_locked(
    lib,
    project_id: str,
    wr_store: WorkRecordStore,
    *,
    require_enabled: bool = False,
    flush_pending: bool = True,
    return_disabled: bool = False,
) -> dict[str, Any] | None:
    """Validate project state, flush pending governance/activities, and verify chain integrity (caller holds writer)."""
    from .usage_migration import recover_pending_migrations_if_needed_locked
    recover_pending_migrations_if_needed_locked(lib)
    cleaned_id = _clean_id(project_id, 'project')
    store = load_store(lib)
    project = _require_project(store, cleaned_id)
    if project.get('archived'):
        raise ValueError('Cannot add work-record entries to an archived project. Restore the project first.')
    if project.get('work_record_pending_delete') or project.get('work_record_pending_event'):
        _flush_pending_governance_locked(lib, store, project, wr_store)
    if flush_pending:
        _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_id)
    decorated = _decorate_project(store, project)
    if not decorated.get('work_record_enabled'):
        if require_enabled:
            raise ValueError('Enable the Project work record for this project before recording entries.')
        return decorated if return_disabled else None
    verification = wr_store.verify(decorated['id'])
    if not verification.valid:
        first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
        raise WorkRecordIntegrityError(
            f"Cannot record activity on a tampered Project work record for “{decorated['title']}”: {first_msg}",
            verification=verification,
        )
    return decorated


def preflight_project_activity(
    lib,
    project_id: str | None,
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    require_enabled: bool = False,
    _writer_held: bool = False,
    return_disabled: bool = False,
) -> dict[str, Any] | None:
    """Validate actor, producer, project state, and chain integrity BEFORE mutating library state.

    Acquires ``writer(lib.state)`` before inspecting/flushing pending governance or
    committed dual-log activities and verifying ``WorkRecordStore`` (unless
    ``_writer_held=True`` because the caller already holds ``writer(lib.state)``).
    Returns ``None`` when no project was supplied or (unless ``return_disabled=True``)
    when the target project's work record is disabled. Returning ``None`` means no
    new activity will be recorded; if an interrupted governance transition (such as a
    pause) or an already-committed pending activity had to be recovered first,
    preflight may finish writing that recovery entry and updating ``projects.json``
    before returning.
    """
    if actor is not None:
        Actor.from_dict(actor)
    validate_producer(producer)

    if not _has_project_id(project_id):
        if require_enabled:
            raise ValueError('Provide a project ID.')
        return None

    wr_store = work_record_store(lib)
    if _writer_held:
        return _preflight_project_activity_locked(
            lib,
            project_id,
            wr_store,
            require_enabled=require_enabled,
            return_disabled=return_disabled,
        )
    with _work_records_writer(lib):
        return _preflight_project_activity_locked(
            lib,
            project_id,
            wr_store,
            require_enabled=require_enabled,
            return_disabled=return_disabled,
        )


def _resolve_validated_category(
    *,
    actor: Actor,
    entry_type: str,
    category: str | None,
    attestation: str,
    details: dict[str, Any] | None = None,
) -> str:
    resolved_category = (
        validate_category(category)
        if category is not None
        else ('ai_assistance' if actor.kind == 'agent' or entry_type == 'manual_ai_entry' else 'author_work')
    )
    validate_entry_semantics(
        actor=actor,
        category=resolved_category,
        entry_type=entry_type,
        attestation=attestation,
        details=details,
    )
    return resolved_category


def _find_committed_entry_locked(
    wr_store: WorkRecordStore,
    project_id: str,
    entry_id: str,
) -> dict[str, Any] | None:
    """Recover store state and return an existing verified entry by ID without creating directories."""
    wr_store.recover(project_id)
    existing = next(
        (entry for entry in wr_store.entries(project_id) if entry.entry_id == entry_id),
        None,
    )
    return existing.to_dict() if existing is not None else None


def _quotation_verification_fingerprint(
    *,
    actor: Actor,
    scope: str,
    target_id: str,
    segment_id: str | None,
    locator: dict[str, Any] | None,
    evidence: str,
    note: str,
) -> str:
    """Hash normalized unclipped submitted fields for idempotent quotation verification checks."""
    payload = {
        'actor': actor.to_dict(),
        'scope': scope,
        'target_id': target_id,
        'segment_id': segment_id,
        'locator_supplied': locator is not None,
        'locator': (
            {
                'type': locator['type'],
                'value': validate_line(locator['value'], 'Locator value', maximum=500, required=True),
                'evidence': validate_multiline(
                    locator.get('evidence', ''), 'Locator evidence', maximum=MAX_NOTE, required=True
                ),
            }
            if locator is not None
            else None
        ),
        'evidence': evidence,
        'note': note,
    }
    return stable(
        'qvfp',
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
    )


def _saved_quotation_scope_phrase(existing_entry: dict[str, Any], scope: str, target_id: str) -> str:
    details = existing_entry.get('details')
    info = details if isinstance(details, dict) else {}
    if scope == 'selection':
        label = str(info.get('unit_title') or info.get('work_title') or target_id)
        return f'selection from “{label}”'
    if scope == 'unit':
        label = str(info.get('unit_title') or target_id)
        return f'citation for reading unit “{label}”'
    work_title = str(info.get('work_title') or target_id)
    section_title = str(info.get('section_title') or '')
    section_part = f' — {section_title}' if section_title else ''
    return f'citation for passage in “{work_title}”{section_part}'


def record_project_activity(
    lib,
    project_id: str | None,
    *,
    actor: Actor | dict[str, Any],
    entry_type: str,
    summary: str,
    details: dict[str, Any] | None = None,
    producer: str = 'reading_room',
    category: str | None = None,
    attestation: str = 'system_recorded',
    timestamp: str | None = None,
    require_enabled: bool = False,
    entry_id: str | None = None,
    _writer_held: bool = False,
    _idempotent: bool = False,
    _idempotent_conflict_check: Callable[[dict[str, Any]], None] | None = None,
    _flush_pending: bool = True,
) -> dict[str, Any] | None:
    """Single shared recording function across UI, CLI, service hooks, and MCP/agent callers.

    Core invariant: when ``project_id`` is omitted or the target project does
    not have ``work_record_enabled == True``, no new activity entry is recorded
    (and never-enabled projects create no work-record directory or file) unless
    ``require_enabled=True``. Returning ``None`` means no new activity was
    recorded, not necessarily that disk was untouched: when recovering an
    interrupted governance transition (such as a pause) or an already-committed
    pending activity, preflight may finish appending that recovery entry and
    saving ``projects.json`` before returning ``None``.
    Acquires ``writer(lib.state)`` before ``WorkRecordStore`` (unless ``_writer_held=True``).
    """
    resolved_actor = Actor.from_dict(actor)
    cleaned_entry_type = validate_entry_type(entry_type)
    if cleaned_entry_type in ('conversation_linked', 'conversation_unlinked'):
        raise ValueError(
            f"Entry type {cleaned_entry_type!r} cannot be recorded via generic activity recording; "
            'use import-conversation, link-conversation, or unlink-conversation instead.'
        )
    if cleaned_entry_type in ('policy_override_recorded', 'policy_override_revoked'):
        raise ValueError(
            f"Entry type {cleaned_entry_type!r} cannot be recorded via generic activity recording; "
            'use project override-add or override-revoke instead.'
        )
    if cleaned_entry_type in ('redaction', 'redaction_removed'):
        raise ValueError(
            f"Entry type {cleaned_entry_type!r} cannot be recorded via generic activity recording; "
            'use redact or unredact instead.'
        )
    if cleaned_entry_type == 'record_fingerprint_shared':
        raise ValueError(
            "Entry type 'record_fingerprint_shared' cannot be recorded via generic activity recording; "
            'use work-record fingerprint instead.'
        )
    if cleaned_entry_type in (
        'work_note',
        'work_note_confirmed',
        'work_note_edited',
        'work_note_dismissed',
    ):
        raise ValueError(
            f"Entry type {cleaned_entry_type!r} cannot be recorded via generic activity recording; "
            'use add-note, confirm-note, edit-note, or dismiss-note instead.'
        )
    if cleaned_entry_type in ('evidence_attached', 'evidence_unlinked'):
        raise ValueError(
            f"Entry type {cleaned_entry_type!r} cannot be recorded via generic activity recording; "
            'use attach-evidence or unlink-evidence instead.'
        )
    cleaned_producer = validate_producer(producer)
    cleaned_summary = validate_line(summary, 'Entry summary', maximum=MAX_SUMMARY, required=True)
    cleaned_attestation = validate_attestation(attestation)
    cleaned_details = validate_details(details)
    resolved_category = _resolve_validated_category(
        actor=resolved_actor,
        entry_type=cleaned_entry_type,
        category=category,
        attestation=cleaned_attestation,
        details=cleaned_details,
    )
    cleaned_timestamp = validate_timestamp(timestamp, 'Entry timestamp') if timestamp is not None else None
    cleaned_entry_id = validate_identifier(entry_id, 'work-record entry') if entry_id is not None else None

    if not _has_project_id(project_id):
        if require_enabled:
            raise ValueError('Provide a project ID.')
        return None

    wr_store = work_record_store(lib)

    def _execute_locked() -> dict[str, Any] | None:
        from .usage_migration import recover_pending_migrations_if_needed_locked
        recover_pending_migrations_if_needed_locked(lib)
        if _idempotent and cleaned_entry_id is not None:
            cleaned_pid = _clean_id(project_id, 'project')
            store = load_store(lib)
            raw_project = _require_project(store, cleaned_pid)
            if raw_project.get('work_record_pending_delete'):
                _flush_pending_delete_locked(lib, store, raw_project, wr_store)
            elif not raw_project.get('archived') and raw_project.get('work_record_pending_event'):
                _flush_pending_governance_locked(lib, store, raw_project, wr_store)
            if not raw_project.get('archived') and _flush_pending:
                _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_pid)
            existing_dict = _find_committed_entry_locked(wr_store, cleaned_pid, cleaned_entry_id)
            if existing_dict is not None:
                if _idempotent_conflict_check is not None:
                    _idempotent_conflict_check(existing_dict)
                return existing_dict
        project = _preflight_project_activity_locked(
            lib,
            project_id,
            wr_store,
            require_enabled=require_enabled,
            flush_pending=_flush_pending,
        )
        if project is None:
            return None
        entry = wr_store.append(
            project['id'],
            actor=resolved_actor,
            entry_type=cleaned_entry_type,
            summary=cleaned_summary,
            category=resolved_category,
            details=cleaned_details,
            producer=cleaned_producer,
            attestation=cleaned_attestation,
            timestamp=cleaned_timestamp,
            entry_id=cleaned_entry_id,
        )
        return entry.to_dict()

    if _writer_held:
        return _execute_locked()
    with _work_records_writer(lib):
        return _execute_locked()


def record_project_entry(
    lib,
    project_id: str,
    *,
    actor: Actor | dict[str, Any],
    entry_type: str,
    summary: str,
    category: str | None = None,
    details: dict[str, Any] | None = None,
    producer: str = 'reading_room',
    attestation: str = 'system_recorded',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Append an explicit work-record entry, requiring recording to be enabled."""
    cleaned_type = validate_entry_type(entry_type)
    if cleaned_type in ('conversation_linked', 'conversation_unlinked'):
        raise ValueError(
            f"Entry type {cleaned_type!r} cannot be added manually via add-entry; "
            'use import-conversation, link-conversation, or unlink-conversation instead.'
        )
    if cleaned_type in ('policy_override_recorded', 'policy_override_revoked'):
        raise ValueError(
            f"Entry type {cleaned_type!r} cannot be added manually via add-entry; "
            'use project override-add or override-revoke instead.'
        )
    if cleaned_type in ('redaction', 'redaction_removed'):
        raise ValueError(
            f"Entry type {cleaned_type!r} cannot be added manually via add-entry; "
            'use redact or unredact instead.'
        )
    if cleaned_type == 'record_fingerprint_shared':
        raise ValueError(
            "Entry type 'record_fingerprint_shared' cannot be added manually via add-entry; "
            'use work-record fingerprint instead.'
        )
    if cleaned_type in (
        'work_note',
        'work_note_confirmed',
        'work_note_edited',
        'work_note_dismissed',
    ):
        raise ValueError(
            f"Entry type {cleaned_type!r} cannot be added manually via add-entry; "
            'use add-note, confirm-note, edit-note, or dismiss-note instead.'
        )
    if cleaned_type in ('evidence_attached', 'evidence_unlinked'):
        raise ValueError(
            f"Entry type {cleaned_type!r} cannot be added manually via add-entry; "
            'use attach-evidence or unlink-evidence instead.'
        )
    if cleaned_type in (
        'pre_submission_check',
        'pre_submission_acknowledged',
        'pre_submission_acknowledgment_revoked',
    ):
        raise ValueError(
            f"Entry type {cleaned_type!r} cannot be recorded via add-entry; "
            'use work-record pre-submission-check instead.'
        )
    if cleaned_type in (
        'outgoing_check_match_found',
        'outgoing_text_removed',
        'outgoing_text_withheld',
    ):
        raise ValueError(
            f"Entry type {cleaned_type!r} cannot be added manually via add-entry; "
            'record outgoing-check events through the outgoing-text check service instead.'
        )
    if cleaned_type in ('assistant_chat_linked', 'assistant_chat_user_turn', 'assistant_chat_assistant_turn'):
        raise ValueError(
            f"Entry type {cleaned_type!r} cannot be added manually via add-entry; "
            'assistant chat links and turns are recorded automatically by Reading Room chats.'
        )
    recorded = record_project_activity(
        lib,
        project_id,
        actor=actor,
        entry_type=cleaned_type,
        summary=summary,
        category=category,
        details=details,
        producer=producer,
        attestation=attestation,
        timestamp=timestamp,
        require_enabled=True,
    )
    assert recorded is not None
    return recorded


def mark_source_read(
    lib,
    project_id: str,
    *,
    unit_id: str | None = None,
    passage_id: str | None = None,
    note: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Explicitly mark one specific reading unit or passage as read.

    Never marks a whole book as read from a single passage or reading unit, and
    records nothing if the target project's work record is disabled.
    """
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    if resolved_actor.kind != 'user':
        raise ValueError(
            'Explicit "Mark as read" records only the author\'s own reading and requires a user actor.'
        )
    cleaned_producer = validate_producer(producer)
    cleaned_note = validate_multiline('' if note is None else note, 'Reading note', maximum=MAX_NOTE, required=False)
    cleaned_timestamp = validate_timestamp(timestamp, 'Entry timestamp') if timestamp is not None else None

    if unit_id is not None and not isinstance(unit_id, str):
        raise ValueError('Invalid reading unit identifier.')
    if passage_id is not None and not isinstance(passage_id, str):
        raise ValueError('Invalid passage identifier.')
    has_unit = bool(unit_id and unit_id.strip())
    has_passage = bool(passage_id and passage_id.strip())
    if has_unit == has_passage:
        raise ValueError(
            'Specify exactly one reading unit (--unit) or passage (--passage) to mark as read. '
            'Whole-book marking is not supported.'
        )

    project = get_project(lib, project_id)
    if project.get('archived'):
        raise ValueError('Cannot add work-record entries to an archived project. Restore the project first.')

    if has_unit:
        assert unit_id is not None
        cleaned_target = validate_identifier(unit_id, 'reading unit')
        reading = lib.read_unit(cleaned_target, max_chars=500)
        citation = lib.cite_unit(cleaned_target)
        unit = reading['unit']
        work = reading['work']
        scope = 'unit'
        target_id = _clip_line(unit['id'], 200)
        work_id = _clip_line(work['id'], 200)
        work_title = _clip_line(work.get('title') or work_id, 300)
        unit_title = _clip_line(unit.get('contextual_title') or unit.get('title') or target_id, 300)
        locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
        details: dict[str, Any] = {
            'scope': 'unit',
            'work_id': work_id,
            'work_title': work_title,
            'unit_id': target_id,
            'unit_title': unit_title,
            'verified_by_library': True,
        }
        if unit.get('attribution'):
            details['attribution'] = _clip_line(unit['attribution'], 300)
        _attach_locator_details(details, citation, locator_display, loc_type, loc_origin, printed_page)
        if cleaned_note:
            details['note'] = cleaned_note
        scope_phrase = f'reading unit “{unit_title}”'
        summary = _clip_line(
            f'Marked reading unit as read: “{unit_title}” in {work_title}{_locator_suffix(locator_display, printed_page, loc_origin)}.'
        )
    else:
        assert passage_id is not None
        cleaned_target = validate_identifier(passage_id, 'passage')
        reading = lib.read(cleaned_target, context=0)
        citation = lib.cite(cleaned_target)
        passage = reading['passage']
        work = reading['work']
        section = reading.get('section') or {}
        scope = 'passage'
        target_id = _clip_line(passage['id'], 200)
        work_id = _clip_line(passage['work_id'], 200)
        work_title = _clip_line(work.get('title') or passage.get('title') or work_id, 300)
        section_title = _clip_line(section.get('title') or '', 300)
        locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
        details = {
            'scope': 'passage',
            'work_id': work_id,
            'work_title': work_title,
            'passage_id': target_id,
            'verified_by_library': True,
        }
        if section.get('id'):
            details['section_id'] = _clip_line(section['id'], 200)
        if section_title:
            details['section_title'] = section_title
        if passage.get('attribution'):
            details['attribution'] = _clip_line(passage['attribution'], 300)
        _attach_locator_details(details, citation, locator_display, loc_type, loc_origin, printed_page)
        if cleaned_note:
            details['note'] = cleaned_note
        section_part = f' — {section_title}' if section_title else ''
        scope_phrase = f'passage in “{work_title}”{section_part}'
        summary = _clip_line(
            f'Marked passage as read: {work_title}{section_part}{_locator_suffix(locator_display, printed_page, loc_origin)}.'
        )

    entry = record_project_activity(
        lib,
        project['id'],
        actor=resolved_actor,
        entry_type='reading_marked',
        summary=summary,
        details=details,
        producer=cleaned_producer,
        attestation='system_recorded',
        timestamp=cleaned_timestamp,
        require_enabled=False,
    )
    try:
        current_project = get_project(lib, project['id'])
    except (OSError, ValueError, LookupError):
        current_project = project
    project_title = str(current_project.get('title') or project['title'])
    if entry is None:
        return {
            'recorded': False,
            'project_id': project['id'],
            'project_title': project_title,
            'work_record_enabled': False,
            'scope': scope,
            'target_id': target_id,
            'message': f'Project work record is off for “{project_title}”; no reading activity was recorded.',
            'entry': None,
        }
    return {
        'recorded': True,
        'project_id': project['id'],
        'project_title': project_title,
        'work_record_enabled': True,
        'scope': scope,
        'target_id': target_id,
        'message': f"Marked {scope_phrase} as read in “{project_title}” (entry #{entry['seq']}).",
        'entry': entry,
    }


def record_quotation_verification(
    lib,
    project_id: str,
    *,
    selection_id: str | None = None,
    passage_id: str | None = None,
    unit_id: str | None = None,
    segment_id: str | None = None,
    locator: dict[str, Any] | None = None,
    evidence: str = '',
    note: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Record an author's explicit quotation or citation verification for a specific target."""
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    if resolved_actor.kind != 'user':
        raise ValueError(
            'Quotation and citation verification records only the author\'s own verification '
            'and requires a user actor; agents should record agent_citation via record_project_activity.'
        )
    cleaned_producer = validate_producer(producer)
    cleaned_evidence = validate_multiline(
        '' if evidence is None else evidence, 'Verification evidence', maximum=MAX_NOTE, required=False
    )
    cleaned_note = validate_multiline('' if note is None else note, 'Verification note', maximum=MAX_NOTE, required=False)
    cleaned_timestamp = validate_timestamp(timestamp, 'Entry timestamp') if timestamp is not None else None
    cleaned_request_id: str | None = None
    if request_id is not None and request_id != '':
        if not isinstance(request_id, str):
            raise ValueError('Invalid request identifier.')
        cleaned_request_id = validate_identifier(request_id, 'request')

    for raw_val, label in (
        (selection_id, 'selection'),
        (passage_id, 'passage'),
        (unit_id, 'reading unit'),
        (segment_id, 'segment'),
    ):
        if raw_val is not None and not isinstance(raw_val, str):
            raise ValueError(f'Invalid {label} identifier.')
    cleaned_segment_id = (
        validate_identifier(segment_id, 'segment')
        if isinstance(segment_id, str) and segment_id.strip()
        else None
    )
    provided = [
        kind
        for kind, raw in (('selection', selection_id), ('passage', passage_id), ('unit', unit_id))
        if raw and raw.strip()
    ]
    if len(provided) != 1:
        raise ValueError('Specify exactly one target: --selection, --passage, or --unit.')
    if cleaned_segment_id and provided[0] != 'passage':
        raise ValueError('Source component --segment applies only to passage verification.')

    if locator is not None:
        if not isinstance(locator, dict):
            raise ValueError('Locator must be a JSON object.')
        if locator.get('verified') is not True:
            raise ValueError(
                'Supplied locator overrides must be verified (verified=true) with source evidence '
                'before recording quotation verification.'
            )
        from .citations import validate_locator
        try:
            validate_locator(locator)
        except TypeError as exc:
            raise ValueError('Choose a supported locator type and 1–500 characters of source locator text.') from exc
        validate_line(locator['value'], 'Locator value', maximum=500, required=True)
        validate_multiline(locator.get('evidence', ''), 'Locator evidence', maximum=MAX_NOTE, required=True)

    cleaned_project_id = _clean_id(project_id, 'project')
    scope = provided[0]
    raw_target = {'selection': selection_id, 'unit': unit_id, 'passage': passage_id}[scope]
    target_label = {'selection': 'selection', 'unit': 'reading unit', 'passage': 'passage'}[scope]
    assert raw_target is not None
    target_id = validate_identifier(raw_target, target_label)

    entry_type = 'quotation_verified'
    entry_id = (
        stable('wre_qv', cleaned_project_id, cleaned_request_id)
        if cleaned_request_id is not None
        else None
    )
    request_fingerprint = (
        _quotation_verification_fingerprint(
            actor=resolved_actor,
            scope=scope,
            target_id=target_id,
            segment_id=cleaned_segment_id,
            locator=locator,
            evidence=cleaned_evidence,
            note=cleaned_note,
        )
        if cleaned_request_id is not None
        else None
    )

    def _check_quotation_conflict(existing_entry: dict[str, Any]) -> None:
        existing_details = existing_entry.get('details')
        if (
            existing_entry.get('entry_type') != entry_type
            or existing_entry.get('actor') != resolved_actor.to_dict()
            or not isinstance(existing_details, dict)
        ):
            raise ValueError('That request_id was already used for a different quotation verification.')
        saved_fp = existing_details.get('request_fingerprint')
        if isinstance(saved_fp, str) and saved_fp:
            if saved_fp != request_fingerprint:
                raise ValueError('That request_id was already used for a different quotation verification.')
            return
        expected_target_key = {'selection': 'selection_id', 'unit': 'unit_id', 'passage': 'passage_id'}[scope]
        expected_evidence = cleaned_evidence or (
            validate_multiline(locator.get('evidence', ''), 'Locator evidence', maximum=MAX_NOTE, required=True)
            if locator is not None
            else ''
        )
        if (
            existing_details.get('scope') != scope
            or existing_details.get(expected_target_key) != target_id
            or existing_details.get('segment_id') != cleaned_segment_id
            or existing_details.get('note', '') != cleaned_note
            or existing_details.get('evidence', '') != expected_evidence
        ):
            raise ValueError('That request_id was already used for a different quotation verification.')

    if entry_id is not None:
        wr_store = work_record_store(lib)
        with _work_records_writer(lib):
            store = load_store(lib)
            raw_project = _require_project(store, cleaned_project_id)
            if raw_project.get('work_record_pending_delete'):
                _flush_pending_delete_locked(lib, store, raw_project, wr_store)
            elif not raw_project.get('archived') and raw_project.get('work_record_pending_event'):
                _flush_pending_governance_locked(lib, store, raw_project, wr_store)
            decorated = _decorate_project(store, raw_project)
            existing_entry = _find_committed_entry_locked(wr_store, decorated['id'], entry_id)
            if existing_entry is not None:
                _check_quotation_conflict(existing_entry)
                current_enabled = bool(decorated.get('work_record_enabled', False))
                project_title = str(decorated.get('title') or decorated['id'])
                saved_phrase = _saved_quotation_scope_phrase(existing_entry, scope, target_id)
                msg = f"Recorded verification of {saved_phrase} in “{project_title}” (entry #{existing_entry['seq']})."
                if not current_enabled:
                    msg += ' (Project work record is currently off; this earlier verification remains saved.)'
                return {
                    'recorded': True,
                    'project_id': decorated['id'],
                    'project_title': project_title,
                    'work_record_enabled': current_enabled,
                    'scope': scope,
                    'target_id': target_id,
                    'message': msg,
                    'entry': existing_entry,
                }
            if raw_project.get('archived'):
                raise ValueError('Cannot add work-record entries to an archived project. Restore the project first.')
            project = decorated
    else:
        project = get_project(lib, cleaned_project_id)
        if project.get('archived'):
            raise ValueError('Cannot add work-record entries to an archived project. Restore the project first.')

    if scope == 'selection':
        saved = lib.selection(target_id)
        if not saved.get('available'):
            raise ValueError(saved.get('error') or 'Saved selection is unavailable.')
        citation = lib.cite_selection(target_id, locator=locator)
        if citation.get('component_citations') or citation.get('metadata_scope') == 'mixed':
            raise ValueError(
                'This selection spans multiple separately credited source components. '
                'Create a selection inside one source component before recording quotation verification.'
            )
        work_id = _clip_line(saved['work_id'], 200)
        work_title = _clip_line(saved.get('work_title') or work_id, 300)
        unit_title = _clip_line(saved.get('title') or '', 300)
        locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
        details: dict[str, Any] = {
            'scope': 'selection',
            'selection_id': target_id,
            'unit_id': _clip_line(saved['unit_id'], 200),
            'unit_title': unit_title,
            'work_id': work_id,
            'work_title': work_title,
            'quotation': _clip_multiline(saved.get('quotation', ''), MAX_QUOTATION_EXCERPT),
            'verified_by_library': True,
        }
        scope_phrase = f'selection from “{unit_title or work_title}”'
        summary = _clip_line(
            f'Verified quotation and citation for selection in “{unit_title or work_title}” ({work_title})'
            f'{_locator_suffix(locator_display, printed_page, loc_origin)}.'
        )
    elif scope == 'unit':
        reading = lib.read_unit(target_id, max_chars=500)
        citation = lib.cite_unit(target_id, locator=locator)
        from .unit_citations import unit_has_multiple_components

        if unit_has_multiple_components(lib, target_id):
            raise ValueError(
                'This reading unit contains separately credited source components. '
                'Verify a specific passage component (--passage with --segment) or '
                'a single-component selection instead of the whole unit.'
            )
        unit = reading['unit']
        work = reading['work']
        work_id = _clip_line(work['id'], 200)
        work_title = _clip_line(work.get('title') or work_id, 300)
        unit_title = _clip_line(unit.get('contextual_title') or unit.get('title') or target_id, 300)
        locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
        details = {
            'scope': 'unit',
            'unit_id': target_id,
            'unit_title': unit_title,
            'work_id': work_id,
            'work_title': work_title,
            'verified_by_library': True,
        }
        scope_phrase = f'citation for reading unit “{unit_title}”'
        summary = _clip_line(
            f'Verified citation for reading unit “{unit_title}” in {work_title}'
            f'{_locator_suffix(locator_display, printed_page, loc_origin)}.'
        )
    else:
        reading = lib.read(target_id, context=0)
        citation = lib.cite(target_id, locator=locator, segment_id=cleaned_segment_id)
        if citation.get('component_citations') and not cleaned_segment_id:
            raise ValueError(
                'Choose a specific source component (--segment) before recording verification '
                'for a multi-component passage.'
            )
        passage = reading['passage']
        work = reading['work']
        section = reading.get('section') or {}
        work_id = _clip_line(passage['work_id'], 200)
        work_title = _clip_line(work.get('title') or passage.get('title') or work_id, 300)
        section_title = _clip_line(section.get('title') or '', 300)
        locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
        details = {
            'scope': 'passage',
            'passage_id': target_id,
            'work_id': work_id,
            'work_title': work_title,
            'verified_by_library': True,
        }
        if cleaned_segment_id:
            details['segment_id'] = cleaned_segment_id
        if section_title:
            details['section_title'] = section_title
        section_part = f' — {section_title}' if section_title else ''
        scope_phrase = f'citation for passage in “{work_title}”{section_part}'
        summary = _clip_line(
            f'Verified quotation and citation for passage in {work_title}{section_part}'
            f'{_locator_suffix(locator_display, printed_page, loc_origin)}.'
        )

    _attach_locator_details(details, citation, locator_display, loc_type, loc_origin, printed_page)
    if citation.get('full_note'):
        details['full_note'] = _clip_line(citation['full_note'], 600)
    resolved_evidence = cleaned_evidence or (
        _clip_multiline(locator.get('evidence', ''), MAX_NOTE) if isinstance(locator, dict) and locator.get('evidence') else ''
    )
    if resolved_evidence:
        details['evidence'] = resolved_evidence
    if cleaned_note:
        details['note'] = cleaned_note
    if request_fingerprint is not None:
        details['request_fingerprint'] = request_fingerprint

    entry = record_project_activity(
        lib,
        project['id'],
        actor=resolved_actor,
        entry_type=entry_type,
        summary=summary,
        details=details,
        producer=cleaned_producer,
        attestation='system_recorded',
        timestamp=cleaned_timestamp,
        require_enabled=False,
        entry_id=entry_id,
        _idempotent=entry_id is not None,
        _idempotent_conflict_check=_check_quotation_conflict if entry_id is not None else None,
    )
    try:
        current_project = get_project(lib, project['id'])
    except (OSError, ValueError, LookupError):
        current_project = project
    project_title = str(current_project.get('title') or project['title'])
    current_enabled = bool(current_project.get('work_record_enabled', False))
    if entry is None:
        off_msg = (
            f'Project work record was off for “{project_title}” when this request was processed; nothing was recorded.'
            if current_enabled
            else f'Project work record is off for “{project_title}”; nothing was recorded.'
        )
        return {
            'recorded': False,
            'project_id': project['id'],
            'project_title': project_title,
            'work_record_enabled': current_enabled,
            'scope': scope,
            'target_id': target_id,
            'message': off_msg,
            'entry': None,
        }
    msg = f"Recorded verification of {scope_phrase} in “{project_title}” (entry #{entry['seq']})."
    if not current_enabled:
        msg += ' (Project work record is currently off; this earlier verification remains saved.)'
    return {
        'recorded': True,
        'project_id': project['id'],
        'project_title': project_title,
        'work_record_enabled': current_enabled,
        'scope': scope,
        'target_id': target_id,
        'message': msg,
        'entry': entry,
    }


def _validated_activity_payload(
    *,
    actor: Actor,
    entry_type: str,
    summary: str,
    details: dict[str, Any],
    producer: str,
    category: str | None = None,
    attestation: str = 'system_recorded',
    require_enabled: bool = False,
) -> dict[str, Any]:
    """Validate all entry fields and semantics upfront so no caller can fail after mutating library logs."""
    resolved_actor = Actor.from_dict(actor)
    cleaned_entry_type = validate_entry_type(entry_type)
    cleaned_attestation = validate_attestation(attestation)
    cleaned_details = validate_details(details)
    resolved_category = _resolve_validated_category(
        actor=resolved_actor,
        entry_type=cleaned_entry_type,
        category=category,
        attestation=cleaned_attestation,
        details=cleaned_details,
    )
    return {
        'actor': resolved_actor,
        'entry_type': cleaned_entry_type,
        'category': resolved_category,
        'summary': validate_line(summary, 'Entry summary', maximum=MAX_SUMMARY, required=True),
        'details': cleaned_details,
        'producer': validate_producer(producer),
        'attestation': cleaned_attestation,
        'require_enabled': require_enabled,
    }


def prepare_selection_activity(
    lib,
    project_id: str | None,
    selection_record: dict[str, Any],
    *,
    citation: dict[str, Any] | None = None,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Build and validate a project-linked selection work-record payload before disk mutation."""
    del lib  # Signature matches sibling prepare_* helpers.
    if not _has_project_id(project_id):
        return None
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    selection_id, bad_sel = _preserve_valid_id(selection_record.get('id'))
    unit_id, bad_unit = _preserve_valid_id(selection_record.get('unit_id'))
    work_id, bad_work = _preserve_valid_id(selection_record.get('work_id'))
    unresolved_target = bad_sel or bad_unit or bad_work
    work_title = _clip_line(selection_record.get('work_title') or work_id or 'source', 300)
    unit_title = _clip_line(selection_record.get('title') or unit_id or 'section', 300)
    quotation = _clip_multiline(selection_record.get('quotation', ''), MAX_QUOTATION_EXCERPT)
    locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
    receipt_id, bad_receipt = _preserve_valid_id(selection_record.get('receipt_id'))
    raw_sha = selection_record.get('quotation_sha256')
    quotation_sha256 = raw_sha.strip()[:128] if isinstance(raw_sha, str) and raw_sha.strip() else ''
    loc_obj = citation.get('locator') if isinstance(citation, dict) and isinstance(citation.get('locator'), dict) else {}
    locator_verified = bool(
        selection_record.get('locator_verified') is True or loc_obj.get('verified') is True
    )
    details: dict[str, Any] = {
        'scope': 'selection',
        'unit_title': unit_title,
        'work_title': work_title,
        'char_count': len(str(selection_record.get('quotation', ''))),
        'quotation': quotation,
        'verified_by_library': not unresolved_target,
        'locator_verified': locator_verified,
    }
    if receipt_id and not bad_receipt:
        details['receipt_id'] = receipt_id
    if quotation_sha256:
        details['quotation_sha256'] = quotation_sha256
    if selection_id:
        details['selection_id'] = selection_id
    if unit_id:
        details['unit_id'] = unit_id
    if work_id:
        details['work_id'] = work_id
    if unresolved_target:
        details['unresolved_target'] = True
    prov_info = provenance if isinstance(provenance, dict) else (
        selection_record.get('provenance') if isinstance(selection_record.get('provenance'), dict) else None
    )
    prov_label = ''
    if isinstance(prov_info, dict) and isinstance(prov_info.get('label'), str) and prov_info['label'].strip():
        prov_label = _clip_line(prov_info['label'], 240)
        details['provenance'] = prov_label
        for pkey, limit in (
            ('origin', 120),
            ('suggestion_id', 160),
            ('chat_id', 160),
            ('turn_id', 160),
            ('suggested_by_provider', 80),
            ('suggested_by_model', 160),
        ):
            pval = prov_info.get(pkey)
            if isinstance(pval, str) and pval.strip():
                dkey = 'provenance_origin' if pkey == 'origin' else pkey
                details[dkey] = _clip_line(pval, limit)
    _attach_locator_details(details, citation, locator_display, loc_type, loc_origin, printed_page)
    entry_type = 'selection_created' if resolved_actor.kind == 'user' else 'agent_selection'
    prov_suffix = f' — {prov_label}' if prov_label else ''
    summary = _clip_line(
        f'Created exact source selection in “{unit_title}” ({work_title})'
        f'{_locator_suffix(locator_display, printed_page, loc_origin)}{prov_suffix}.'
    )
    return _validated_activity_payload(
        actor=resolved_actor,
        entry_type=entry_type,
        summary=summary,
        details=details,
        producer=producer,
    )


def record_selection_activity(
    lib,
    project_id: str | None,
    selection_record: dict[str, Any],
    *,
    citation: dict[str, Any] | None = None,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Record a project-linked source selection via the single shared recording function."""
    prepared = prepare_selection_activity(
        lib,
        project_id,
        selection_record,
        citation=citation,
        actor=actor,
        producer=producer,
    )
    if prepared is None:
        return None
    return record_project_activity(lib, project_id, **prepared)


_KNOWN_USAGE_TARGET_SCOPES = frozenset({'selection', 'unit', 'passage', 'section', 'work'})


def _usage_target_verified(
    lib,
    *,
    has_invalid_id: bool,
    citation: dict[str, Any] | None,
    declared_scope: Any,
    work_id: str | None,
    unit_id: str | None,
    passage_id: str | None,
    selection_id: str | None,
    target_id: str | None,
) -> tuple[bool, bool, str | None]:
    """Verify all supplied usage identifiers as ONE coherent source reference and return its resolved scope."""
    if has_invalid_id:
        return False, True, None

    scope_str: str | None = None
    if declared_scope is not None and declared_scope != '':
        if not isinstance(declared_scope, str) or declared_scope not in _KNOWN_USAGE_TARGET_SCOPES:
            return False, True, None
        scope_str = declared_scope

    if citation is not None:
        resolved_citation_scope = (
            scope_str
            or (
                'selection'
                if selection_id is not None
                else 'unit'
                if unit_id is not None
                else 'passage'
                if passage_id is not None
                else 'work'
            )
        )
        return True, False, resolved_citation_scope

    has_any_id = any(val is not None for val in (work_id, unit_id, passage_id, selection_id, target_id))
    if not has_any_id:
        return False, False, None

    try:
        works_raw = lib._catalog().get('works', {})
        works = works_raw if isinstance(works_raw, dict) else {}
    except (ValueError, OSError):
        return False, True, None

    need_selections = selection_id is not None or (
        target_id is not None and scope_str in ('selection', None)
    )
    selections_by_id: dict[str, dict[str, Any]] = {}
    if need_selections:
        try:
            selections_by_id = {
                r['id']: r
                for r in jsonl(lib.state / 'selections.jsonl')
                if isinstance(r, dict) and isinstance(r.get('id'), str)
            }
        except (ValueError, OSError):
            return False, True, None

    active_fn = getattr(lib, '_active', None)
    db_available = not callable(active_fn) or active_fn() is not None

    def _fetch_db_entities(
        *,
        need_units: set[str],
        need_passages: set[str],
        need_sections: set[str],
    ) -> tuple[
        dict[str, dict[str, Any]],
        dict[str, dict[str, Any]],
        dict[str, dict[str, Any]],
        dict[str, set[str]],
        dict[str, set[str]],
        dict[str, set[str]],
        dict[str, set[str]],
    ] | None:
        if not (need_units or need_passages or need_sections):
            return {}, {}, {}, {}, {}, {}, {}
        if not db_available:
            return None
        try:
            from . import block_records

            with lib._db() as db:
                units_map: dict[str, dict[str, Any]] = {}
                for uid_key in need_units:
                    row = db.execute(
                        'SELECT id, work_id FROM reading_units WHERE id=?', (uid_key,)
                    ).fetchone()
                    if row is not None:
                        units_map[uid_key] = {'id': row['id'], 'work_id': row['work_id']}

                passages_map: dict[str, dict[str, Any]] = {}
                passage_block_ids: dict[str, set[str]] = {}
                for pid_key in need_passages:
                    row = db.execute(
                        'SELECT id, work_id, section_id, first_ordinal, last_ordinal FROM passages WHERE id=?',
                        (pid_key,),
                    ).fetchone()
                    if row is not None:
                        passages_map[pid_key] = {
                            'id': row['id'],
                            'work_id': row['work_id'],
                            'section_id': row['section_id'],
                            'first_ordinal': row['first_ordinal'],
                            'last_ordinal': row['last_ordinal'],
                        }
                        blocks = block_records.blocks_in_range(
                            db, row['work_id'], row['first_ordinal'], row['last_ordinal']
                        )
                        passage_block_ids[pid_key] = {b['id'] for b in blocks if isinstance(b.get('id'), str)}

                sections_map: dict[str, dict[str, Any]] = {}
                section_block_ids: dict[str, set[str]] = {}
                for sid_key in need_sections:
                    row = db.execute(
                        'SELECT id, work_id FROM sections WHERE id=?', (sid_key,)
                    ).fetchone()
                    if row is not None:
                        sections_map[sid_key] = {'id': row['id'], 'work_id': row['work_id']}
                        s_blocks = block_records.blocks_for_section(db, sid_key)
                        section_block_ids[sid_key] = {b['id'] for b in s_blocks if isinstance(b.get('id'), str)}

                unit_block_ids: dict[str, set[str]] = {}
                unit_section_ids: dict[str, set[str]] = {}
                if units_map and (passages_map or sections_map):
                    for uid_key in units_map:
                        u_blocks = block_records.blocks_for_unit(db, uid_key)
                        unit_block_ids[uid_key] = {b['id'] for b in u_blocks if isinstance(b.get('id'), str)}
                        body_sections = {
                            b['section_id']
                            for b in u_blocks
                            if b.get('role') != 'note' and isinstance(b.get('section_id'), str)
                        }
                        unit_section_ids[uid_key] = body_sections or {
                            b['section_id'] for b in u_blocks if isinstance(b.get('section_id'), str)
                        }

                return (
                    units_map,
                    passages_map,
                    sections_map,
                    passage_block_ids,
                    unit_block_ids,
                    unit_section_ids,
                    section_block_ids,
                )
        except (ValueError, OSError, sqlite3.Error):
            return None

    need_units: set[str] = set()
    need_passages: set[str] = set()
    need_sections: set[str] = set()
    if unit_id is not None:
        need_units.add(unit_id)
    if passage_id is not None:
        need_passages.add(passage_id)
    if target_id is not None:
        if scope_str == 'unit':
            need_units.add(target_id)
        elif scope_str == 'passage':
            need_passages.add(target_id)
        elif scope_str == 'section':
            need_sections.add(target_id)
        elif scope_str is None:
            need_units.add(target_id)
            need_passages.add(target_id)
            need_sections.add(target_id)

    fetched = _fetch_db_entities(
        need_units=need_units,
        need_passages=need_passages,
        need_sections=need_sections,
    )
    if fetched is None:
        return False, True, None
    (
        units_map,
        passages_map,
        sections_map,
        passage_block_ids,
        unit_block_ids,
        unit_section_ids,
        section_block_ids,
    ) = fetched

    resolved_work_ids: set[str] = set()
    resolved_sel: dict[str, Any] | None = None
    resolved_unit: dict[str, Any] | None = None
    resolved_passage: dict[str, Any] | None = None
    resolved_section: dict[str, Any] | None = None

    if work_id is not None:
        if work_id not in works:
            return False, True, None
        resolved_work_ids.add(work_id)

    if selection_id is not None:
        resolved_sel = selections_by_id.get(selection_id)
        if resolved_sel is None or not isinstance(resolved_sel.get('work_id'), str):
            return False, True, None
        resolved_work_ids.add(resolved_sel['work_id'])

    if unit_id is not None:
        resolved_unit = units_map.get(unit_id)
        if resolved_unit is None:
            return False, True, None
        resolved_work_ids.add(resolved_unit['work_id'])

    if passage_id is not None:
        resolved_passage = passages_map.get(passage_id)
        if resolved_passage is None:
            return False, True, None
        resolved_work_ids.add(resolved_passage['work_id'])

    if target_id is not None:
        if scope_str == 'selection':
            if selection_id is not None and target_id != selection_id:
                return False, True, None
            target_sel = selections_by_id.get(target_id)
            if target_sel is None or not isinstance(target_sel.get('work_id'), str):
                return False, True, None
            resolved_sel = target_sel
            resolved_work_ids.add(target_sel['work_id'])
        elif scope_str == 'unit':
            if unit_id is not None and target_id != unit_id:
                return False, True, None
            target_unit = units_map.get(target_id)
            if target_unit is None:
                return False, True, None
            resolved_unit = target_unit
            resolved_work_ids.add(target_unit['work_id'])
        elif scope_str == 'passage':
            if passage_id is not None and target_id != passage_id:
                return False, True, None
            target_passage = passages_map.get(target_id)
            if target_passage is None:
                return False, True, None
            resolved_passage = target_passage
            resolved_work_ids.add(target_passage['work_id'])
        elif scope_str == 'section':
            target_section = sections_map.get(target_id)
            if target_section is None:
                return False, True, None
            resolved_section = target_section
            resolved_work_ids.add(target_section['work_id'])
        elif scope_str == 'work':
            if work_id is not None and target_id != work_id:
                return False, True, None
            if target_id not in works:
                return False, True, None
            resolved_work_ids.add(target_id)
        else:
            # Undeclared target_scope: resolve target_id and enforce consistency with any companion IDs.
            if target_id in selections_by_id:
                if selection_id is not None and target_id != selection_id:
                    return False, True, None
                resolved_sel = selections_by_id[target_id]
                if not isinstance(resolved_sel.get('work_id'), str):
                    return False, True, None
                resolved_work_ids.add(resolved_sel['work_id'])
            elif target_id in units_map:
                if unit_id is not None and target_id != unit_id:
                    return False, True, None
                resolved_unit = units_map[target_id]
                resolved_work_ids.add(resolved_unit['work_id'])
            elif target_id in passages_map:
                if passage_id is not None and target_id != passage_id:
                    return False, True, None
                resolved_passage = passages_map[target_id]
                resolved_work_ids.add(resolved_passage['work_id'])
            elif target_id in sections_map:
                resolved_section = sections_map[target_id]
                resolved_work_ids.add(resolved_section['work_id'])
            elif target_id in works:
                if work_id is not None and target_id != work_id:
                    return False, True, None
                resolved_work_ids.add(target_id)
            else:
                return False, True, None

    # Every resolved entity must belong to the SAME existing work in the catalog.
    if len(resolved_work_ids) != 1 or next(iter(resolved_work_ids)) not in works:
        return False, True, None

    # A declared fine-grained target_scope must actually resolve a matching entity.
    if scope_str == 'selection' and resolved_sel is None:
        return False, True, None
    if scope_str == 'unit' and resolved_unit is None:
        return False, True, None
    if scope_str == 'passage' and resolved_passage is None:
        return False, True, None
    if scope_str == 'section' and resolved_section is None:
        return False, True, None

    # Cross-check containment between finer-grained entities when multiple are supplied.
    if resolved_sel is not None and resolved_unit is not None:
        if resolved_sel.get('unit_id') != resolved_unit['id']:
            return False, True, None
    if resolved_sel is not None and resolved_passage is not None:
        sel_blocks = {
            r.get('block_id')
            for r in (resolved_sel.get('source_ranges') or [])
            if isinstance(r, dict) and isinstance(r.get('block_id'), str)
        }
        p_blocks = passage_block_ids.get(resolved_passage['id'], set())
        if not sel_blocks or not p_blocks or not sel_blocks.issubset(p_blocks):
            return False, True, None
    if resolved_sel is not None and resolved_section is not None:
        sel_blocks = {
            r.get('block_id')
            for r in (resolved_sel.get('source_ranges') or [])
            if isinstance(r, dict) and isinstance(r.get('block_id'), str)
        }
        s_blocks = section_block_ids.get(resolved_section['id'], set())
        if not sel_blocks or not s_blocks or not sel_blocks.issubset(s_blocks):
            return False, True, None
    if resolved_unit is not None and resolved_passage is not None:
        u_blocks = unit_block_ids.get(resolved_unit['id'], set())
        p_blocks = passage_block_ids.get(resolved_passage['id'], set())
        if not u_blocks or not p_blocks or not (u_blocks & p_blocks):
            return False, True, None
    if resolved_unit is not None and resolved_section is not None:
        u_sections = unit_section_ids.get(resolved_unit['id'], set())
        if not u_sections or resolved_section['id'] not in u_sections:
            return False, True, None
    if resolved_section is not None and resolved_passage is not None:
        if resolved_passage.get('section_id') != resolved_section['id']:
            return False, True, None

    resolved_scope = (
        scope_str
        or (
            'selection'
            if resolved_sel is not None
            else 'passage'
            if resolved_passage is not None
            else 'unit'
            if resolved_unit is not None
            else 'section'
            if resolved_section is not None
            else 'work'
        )
    )
    return True, False, resolved_scope


def prepare_usage_activity(
    lib,
    project_id: str | None,
    usage_record: dict[str, Any],
    *,
    citation: dict[str, Any] | None = None,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Build and validate a project-linked usage/note work-record payload before disk mutation."""
    if not _has_project_id(project_id):
        return None
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    raw_scope = (
        usage_record.get('target_scope')
        or (
            'selection'
            if usage_record.get('selection_id')
            else 'unit'
            if usage_record.get('unit_id')
            else 'passage'
            if usage_record.get('passage_id')
            else 'work'
        )
    )
    kind = _clip_line(usage_record.get('kind') or 'inspected', 64) or 'inspected'

    usage_id, _ = _preserve_valid_id(usage_record.get('id'))
    work_id, bad_work = _preserve_valid_id(usage_record.get('work_id'))
    unit_id, bad_unit = _preserve_valid_id(usage_record.get('unit_id'))
    passage_id, bad_passage = _preserve_valid_id(usage_record.get('passage_id'))
    selection_id, bad_selection = _preserve_valid_id(usage_record.get('selection_id'))
    target_id, bad_target = _preserve_valid_id(usage_record.get('target_id'))
    has_invalid_id = bad_work or bad_unit or bad_passage or bad_selection or bad_target
    verified_by_library, unresolved_target, resolved_scope = _usage_target_verified(
        lib,
        has_invalid_id=has_invalid_id,
        citation=citation,
        declared_scope=usage_record.get('target_scope'),
        work_id=work_id,
        unit_id=unit_id,
        passage_id=passage_id,
        selection_id=selection_id,
        target_id=target_id,
    )
    scope = resolved_scope or _clip_line(raw_scope, 64) or 'work'

    work_title = _clip_line(usage_record.get('title') or work_id or 'source', 300) or 'source'
    unit_title = _clip_line(usage_record.get('unit_title') or '', 300)
    details: dict[str, Any] = {
        'scope': scope,
        'usage_kind': kind,
        'verified_by_library': verified_by_library,
    }
    if usage_id:
        details['usage_id'] = usage_id
    if unresolved_target:
        details['unresolved_target'] = True
    purpose = _clip_line(usage_record.get('purpose'), 100)
    if purpose:
        details['purpose'] = purpose
    if work_id:
        details['work_id'] = work_id
    if work_title:
        details['work_title'] = work_title
    if unit_id:
        details['unit_id'] = unit_id
    if unit_title:
        details['unit_title'] = unit_title
    if passage_id:
        details['passage_id'] = passage_id
    if selection_id:
        details['selection_id'] = selection_id
    if target_id:
        details['target_id'] = target_id
    attribution = _clip_line(usage_record.get('attribution'), 300)
    if attribution:
        details['attribution'] = attribution

    locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(citation)
    if not locator_display and isinstance(usage_record.get('locator'), dict):
        from .citations import validate_locator

        try:
            validate_locator(usage_record['locator'])
        except (TypeError, ValueError):
            pass
        else:
            locator_display, loc_type, loc_origin, printed_page = _extract_locator_info(
                {'locator': usage_record['locator']}
            )
    _attach_locator_details(details, citation, locator_display, loc_type, loc_origin, printed_page)
    raw_loc = _clip_line(usage_record.get('location'), 400)
    if raw_loc and raw_loc != locator_display:
        details['usage_location'] = raw_loc

    quotation = _clip_multiline(usage_record.get('quotation'), MAX_QUOTATION_EXCERPT)
    if quotation:
        details['quotation'] = quotation
    raw_notes = _clip_multiline(usage_record.get('notes') or '', MAX_NOTE)
    raw_evidence = _clip_multiline(usage_record.get('evidence') or '', MAX_NOTE)
    if raw_notes:
        details['note'] = raw_notes
    if raw_evidence and raw_evidence != raw_notes:
        details['evidence'] = raw_evidence

    scope_label = {
        'selection': 'selection',
        'unit': 'reading unit',
        'passage': 'passage',
        'section': 'section',
    }.get(scope, 'source')
    target_desc = f'“{unit_title}” ({work_title})' if unit_title and unit_title != work_title else f'“{work_title}”'
    summary = _clip_line(f'Recorded {scope_label} research note ({kind}) for {target_desc}.')
    entry_type = 'author_note' if resolved_actor.kind == 'user' else 'agent_action'
    return _validated_activity_payload(
        actor=resolved_actor,
        entry_type=entry_type,
        summary=summary,
        details=details,
        producer=producer,
    )


def record_usage_activity(
    lib,
    project_id: str | None,
    usage_record: dict[str, Any],
    *,
    citation: dict[str, Any] | None = None,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Record a project-linked research note / usage action via the single shared recording function."""
    prepared = prepare_usage_activity(
        lib,
        project_id,
        usage_record,
        citation=citation,
        actor=actor,
        producer=producer,
    )
    if prepared is None:
        return None
    return record_project_activity(lib, project_id, **prepared)


_CITATION_ANNOTATION_FIELDS: frozenset[str] = frozenset({
    'bibliography',
    'attribution',
    'author',
    'title',
    'contributors',
})


def _event_field_family(event: dict[str, Any]) -> str:
    raw_family = event.get('field') or str(event.get('review_field') or '').partition('.')[0]
    return _clip_line(raw_family, 120)


def _is_verified_curation_event(event: dict[str, Any]) -> bool:
    """Match repository verification predicates: confirmed status AND non-empty evidence."""
    return event.get('status') == 'confirmed' and bool(_clip_multiline(event.get('evidence'), MAX_NOTE))


def _submitted_title_from_annotation(annotation_record: dict[str, Any]) -> str:
    field = annotation_record.get('field')
    value = annotation_record.get('value')
    if field == 'title' and isinstance(value, str):
        return _clip_line(value, 300)
    if field == 'bibliography' and isinstance(value, dict) and isinstance(value.get('title'), str):
        return _clip_line(value['title'], 300)
    return ''


def prepare_annotation_activity(
    lib,
    project_id: str | None,
    target_id: str,
    annotation_record: dict[str, Any],
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Build and validate a project-linked annotation work-record payload before disk mutation."""
    if not _has_project_id(project_id):
        return None
    if actor is not None:
        resolved_actor = Actor.from_dict(actor)
    elif annotation_record.get('origin') == 'codex':
        resolved_actor = Actor.agent('Codex')
    else:
        resolved_actor = Actor.user()

    resolved_meta = True
    try:
        meta = lib.bibliography_record(target_id)
    except (ValueError, LookupError):
        resolved_meta = False
        meta = {'id': target_id, 'scope': 'target', 'title': '', 'work_id': '', 'work_title': ''}

    exact_target_id, bad_target = _preserve_valid_id(target_id)
    exact_annotation_id, _ = _preserve_valid_id(annotation_record.get('id'))
    exact_work_id, bad_work = _preserve_valid_id(meta.get('work_id'))
    unresolved_target = bad_target or bad_work or not resolved_meta

    field = _clip_line(annotation_record.get('field') or '', 100)
    status = _clip_line(annotation_record.get('status') or 'provisional', 64) or 'provisional'
    target_scope = _clip_line(meta.get('scope') or 'target', 64) or 'target'
    work_title = _clip_line(meta.get('work_title') or meta.get('title') or exact_target_id or 'source', 300)
    target_title = _clip_line(meta.get('title') or exact_target_id or 'source', 300)
    evidence_text = _clip_multiline(annotation_record.get('evidence'), MAX_NOTE)
    submitted_title = _submitted_title_from_annotation(annotation_record)

    is_citation_verification = (
        resolved_actor.kind == 'user'
        and status == 'confirmed'
        and bool(evidence_text)
        and field in _CITATION_ANNOTATION_FIELDS
    )
    if resolved_actor.kind == 'agent':
        entry_type = 'agent_citation' if field in _CITATION_ANNOTATION_FIELDS else 'agent_action'
    elif is_citation_verification:
        entry_type = 'citation_verified'
    else:
        entry_type = 'author_note'

    details: dict[str, Any] = {
        'target_scope': target_scope,
        'field': field,
        'status': status,
        'verified_by_library': not unresolved_target,
    }
    if exact_target_id:
        details['target_id'] = exact_target_id
    if unresolved_target:
        details['unresolved_target'] = True
    if exact_annotation_id:
        details['annotation_id'] = exact_annotation_id
    if exact_work_id:
        details['work_id'] = exact_work_id
    if work_title:
        details['work_title'] = work_title
    if target_scope == 'passage' and exact_target_id:
        details['passage_id'] = exact_target_id
    if submitted_title:
        details['confirmed_title' if is_citation_verification else 'updated_title'] = submitted_title
    if field == 'bibliography' and isinstance(annotation_record.get('value'), dict):
        bib_fields = sorted(
            cleaned for k in annotation_record['value'].keys() if (cleaned := _clip_line(k, 120))
        )
        if bib_fields:
            details['fields'] = bib_fields
    if field == 'notes' and isinstance(annotation_record.get('value'), str):
        note_text = _clip_multiline(annotation_record['value'], MAX_NOTE)
        if note_text:
            details['note'] = note_text
    if evidence_text:
        details['evidence'] = evidence_text

    title_clause = f' as “{submitted_title}”' if submitted_title and submitted_title != target_title else ''
    if field == 'notes':
        summary = _clip_line(f'Saved note on {target_scope} “{target_title}” ({work_title}).')
    elif is_citation_verification:
        summary = _clip_line(
            f'Verified {field} citation details{title_clause} for {target_scope} “{target_title}” ({work_title}).'
        )
    else:
        summary = _clip_line(
            f'Recorded {field} annotation ({status}){title_clause} for {target_scope} “{target_title}” ({work_title}).'
        )

    return _validated_activity_payload(
        actor=resolved_actor,
        entry_type=entry_type,
        summary=summary,
        details=details,
        producer=producer,
    )


def record_annotation_activity(
    lib,
    project_id: str | None,
    target_id: str,
    annotation_record: dict[str, Any],
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Record a project-linked annotation, note, or citation-detail verification."""
    prepared = prepare_annotation_activity(
        lib,
        project_id,
        target_id,
        annotation_record,
        actor=actor,
        producer=producer,
    )
    if prepared is None:
        return None
    return record_project_activity(lib, project_id, **prepared)


def prepare_review_apply_activity(
    lib,
    project_id: str | None,
    target_id: str,
    events: list[dict[str, Any]],
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Build and validate a project-linked guided-review apply payload before disk mutation."""
    if not _has_project_id(project_id) or not events:
        return None
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    resolved_meta = True
    try:
        meta = lib.bibliography_record(target_id)
    except (ValueError, LookupError):
        resolved_meta = False
        meta = {'id': target_id, 'scope': 'target', 'title': '', 'work_id': '', 'work_title': ''}

    exact_target_id, bad_target = _preserve_valid_id(target_id)
    exact_work_id, bad_work = _preserve_valid_id(meta.get('work_id'))
    unresolved_target = bad_target or bad_work or not resolved_meta

    target_scope = _clip_line(meta.get('scope') or 'target', 64) or 'target'
    work_title = _clip_line(meta.get('work_title') or meta.get('title') or exact_target_id or 'source', 300)
    target_title = _clip_line(meta.get('title') or exact_target_id or 'source', 300)
    all_fields = list(
        dict.fromkeys(
            field_name
            for e in events
            if (field_name := _clip_line(e.get('review_field') or e.get('field') or '', 120))
        )
    )
    verified_fields = list(
        dict.fromkeys(
            field_name
            for e in events
            if _is_verified_curation_event(e)
            and (field_name := _clip_line(e.get('review_field') or e.get('field') or '', 120))
        )
    )
    provisional_fields = list(
        dict.fromkeys(
            field_name
            for e in events
            if not _is_verified_curation_event(e)
            and (field_name := _clip_line(e.get('review_field') or e.get('field') or '', 120))
        )
    )
    evidences = list(
        dict.fromkeys(
            cleaned
            for e in events
            if (cleaned := _clip_line(e.get('evidence') or '', 400))
        )
    )

    is_user_actor = resolved_actor.kind == 'user'
    confirmed_title = ''
    updated_title = ''
    for event in events:
        candidate_title = _submitted_title_from_annotation(event)
        if not candidate_title:
            continue
        if is_user_actor and _is_verified_curation_event(event):
            confirmed_title = candidate_title
        else:
            updated_title = candidate_title

    details: dict[str, Any] = {
        'target_scope': target_scope,
        'fields': all_fields,
        'verified_by_library': not unresolved_target,
    }
    if exact_target_id:
        details['target_id'] = exact_target_id
    if unresolved_target:
        details['unresolved_target'] = True
    if is_user_actor and verified_fields:
        details['verified_fields'] = verified_fields
    if is_user_actor and provisional_fields:
        details['provisional_fields'] = provisional_fields
    if exact_work_id:
        details['work_id'] = exact_work_id
    if work_title:
        details['work_title'] = work_title
    if target_scope == 'passage' and exact_target_id:
        details['passage_id'] = exact_target_id
    if confirmed_title:
        details['confirmed_title'] = confirmed_title
    elif updated_title:
        details['updated_title'] = updated_title
    if verified_fields and not provisional_fields:
        details['status'] = 'confirmed'
    elif verified_fields and provisional_fields:
        details['status'] = 'mixed'
    else:
        details['status'] = 'provisional'
    if evidences:
        details['evidence'] = '; '.join(evidences[:5])

    has_citation_field = any(_event_field_family(e) in _CITATION_ANNOTATION_FIELDS for e in events)
    has_verified_citation_field = any(
        _is_verified_curation_event(e) and _event_field_family(e) in _CITATION_ANNOTATION_FIELDS
        for e in events
    )
    if not is_user_actor:
        entry_type = 'agent_citation' if has_citation_field else 'agent_action'
    elif has_verified_citation_field:
        entry_type = 'citation_verified'
    else:
        entry_type = 'author_note'

    submitted_title = confirmed_title or updated_title
    title_clause = f' (title “{submitted_title}”)' if submitted_title and submitted_title != target_title else ''
    if not is_user_actor:
        field_list = ', '.join(all_fields) or 'metadata'
        summary = _clip_line(
            f'Recorded {field_list} ({details["status"]}){title_clause} for {target_scope} “{target_title}” ({work_title}).'
        )
    elif verified_fields and provisional_fields:
        summary = _clip_line(
            f'Verified {", ".join(verified_fields)} and saved provisional {", ".join(provisional_fields)}{title_clause} '
            f'for {target_scope} “{target_title}” ({work_title}).'
        )
    else:
        verb = 'Verified' if verified_fields else 'Saved'
        field_list = ', '.join(verified_fields or all_fields) or 'metadata'
        summary = _clip_line(
            f'{verb} {field_list}{title_clause} for {target_scope} “{target_title}” ({work_title}).'
        )
    return _validated_activity_payload(
        actor=resolved_actor,
        entry_type=entry_type,
        summary=summary,
        details=details,
        producer=producer,
    )


def record_review_apply_activity(
    lib,
    project_id: str | None,
    target_id: str,
    events: list[dict[str, Any]],
    *,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any] | None:
    """Record a project-linked guided-review apply batch via the shared recording function."""
    prepared = prepare_review_apply_activity(
        lib,
        project_id,
        target_id,
        events,
        actor=actor,
        producer=producer,
    )
    if prepared is None:
        return None
    return record_project_activity(lib, project_id, **prepared)


def record_cli_project_activity(
    lib,
    project_id: str | None,
    *,
    action: str,
    result: dict[str, Any],
    actor: Actor | dict[str, Any],
    context: dict[str, Any] | None = None,
    producer: str = CLI_PRODUCER,
) -> dict[str, Any] | None:
    """Record a project-scoped CLI research action through ``record_project_activity``.

    Records nothing when ``project_id`` is omitted or the project's work record is off.
    """
    resolved_actor = Actor.from_dict(actor)
    cleaned_project_id = _normalize_optional_project_id(project_id, require_enabled=False)
    if cleaned_project_id is None:
        return None

    ctx = context or {}
    is_agent = resolved_actor.kind == 'agent'
    category = 'ai_assistance' if is_agent else 'author_work'

    if action == 'search':
        entry_type = 'agent_search' if is_agent else 'author_action'
        query = _clip_line(ctx.get('query') or result.get('query') or '', 2_000)
        query_preview = _clip_line(query, 160)
        direct = result.get('direct') or []
        connections = result.get('connections') or []
        exact = bool(ctx.get('exact', False))
        local_candidate = _clip_line(ctx.get('local_candidate'), 80) or None
        if exact:
            engine_label = 'exact'
        elif local_candidate:
            engine_label = f'local:{local_candidate}'
        else:
            engine_label = _clip_line(ctx.get('engine') or 'default', 40)
        with_context = bool(ctx.get('with_context', False))
        hybrid_raw = result.get('hybrid') if isinstance(result.get('hybrid'), dict) else None
        hybrid_enabled = bool(hybrid_raw and hybrid_raw.get('enabled') is True)
        hybrid_fusion = bool(hybrid_raw and hybrid_raw.get('hybrid_fusion') is True) if hybrid_enabled else False
        rerank_raw = (
            hybrid_raw.get('rerank')
            if hybrid_enabled and hybrid_raw and isinstance(hybrid_raw.get('rerank'), dict)
            else None
        )
        rerank_enabled = bool(rerank_raw and rerank_raw.get('enabled') is True)
        reranker_backend = _clip_line(rerank_raw.get('backend'), 64) if rerank_enabled and rerank_raw else None
        reranker_model = _clip_line(rerank_raw.get('model'), 200) if rerank_enabled and rerank_raw else None
        fusion_raw = (
            hybrid_raw.get('fusion')
            if hybrid_enabled and hybrid_raw and isinstance(hybrid_raw.get('fusion'), dict)
            else None
        )
        raw_rrf_k = fusion_raw.get('rrf_k') if fusion_raw else None
        rrf_k = int(raw_rrf_k) if isinstance(raw_rrf_k, int) and not isinstance(raw_rrf_k, bool) else None
        summary_flags: list[str] = [engine_label]
        if hybrid_enabled:
            summary_flags.append('hybrid' if hybrid_fusion else 'exact-only rank fusion')
        if rerank_enabled:
            summary_flags.append(f'rerank={reranker_backend}' if reranker_backend else 'rerank')
        if with_context:
            summary_flags.append('with context')
        summary = (
            f'CLI search ({", ".join(summary_flags)}) for "{query_preview}" '
            f'({len(direct)} direct, {len(connections)} connections).'
        )
        raw_filters = ctx.get('filters') or {}
        clean_filters = {
            _clip_line(k, 80): _clip_line(v, 240)
            for k, v in raw_filters.items()
            if _clip_line(k, 80)
        }
        all_direct_ids = [_clip_line(h['id'], 160) for h in direct if isinstance(h, dict) and h.get('id')]
        all_conn_ids = [_clip_line(h['id'], 160) for h in connections if isinstance(h, dict) and h.get('id')]
        details: dict[str, Any] = {
            'cli_command': 'search',
            'query': query,
            'focus': _clip_line(ctx.get('focus', result.get('focus')), 120) or None,
            'mode': _clip_line(ctx.get('mode', result.get('mode')), 60) or None,
            'filters': clean_filters,
            'exact': exact,
            'engine': _clip_line(ctx.get('engine'), 40) or None,
            **({'local_candidate': local_candidate} if local_candidate else {}),
            'with_context': with_context,
            'direct_count': len(direct),
            'connections_count': len(connections),
            'direct_passage_ids': all_direct_ids[:MAX_LOGGED_PASSAGE_IDS],
            'connection_passage_ids': all_conn_ids[:MAX_LOGGED_PASSAGE_IDS],
        }
        if hybrid_enabled:
            details['hybrid'] = True
            details['hybrid_fusion'] = hybrid_fusion
            if rrf_k is not None:
                details['rrf_k'] = rrf_k
            details['rerank'] = rerank_enabled
            if rerank_enabled:
                if reranker_backend:
                    details['reranker'] = reranker_backend
                if reranker_model:
                    details['reranker_model'] = reranker_model
        if 'bounded' in result:
            details['bounded'] = bool(result['bounded'])
        if len(all_direct_ids) > MAX_LOGGED_PASSAGE_IDS:
            details['direct_passage_ids_truncated'] = True
        if len(all_conn_ids) > MAX_LOGGED_PASSAGE_IDS:
            details['connection_passage_ids_truncated'] = True
    elif action == 'read':
        entry_type = 'agent_read' if is_agent else 'author_action'
        passage = result.get('passage') or {}
        passage_id = _clip_line(passage.get('id') or ctx.get('passage_id') or '', 160)
        work_id = _clip_line(passage.get('work_id') or '', 160)
        title_preview = _clip_line(passage.get('title') or work_id, 160)
        loc_preview = _clip_line(passage.get('location') or passage.get('heading') or '', 160)
        offset = int(result.get('offset', ctx.get('offset', 0)) or 0)
        loc_part = f' ({loc_preview}, offset {offset})' if loc_preview else f' (offset {offset})'
        summary = f'CLI read passage {passage_id} from "{title_preview}"{loc_part}.'
        details = {
            'cli_command': 'read',
            'passage_id': passage_id,
            'work_id': work_id,
            'section_id': _clip_line(passage.get('section_id') or '', 160),
            'title': _clip_line(passage.get('title') or '', 240),
            'location': _clip_line(passage.get('location') or '', 240),
            'context': result.get('context_limit', ctx.get('context')),
            'offset': offset,
            'next_offset': result.get('next_offset'),
            'max_chars': result.get('max_chars', ctx.get('max_chars')),
            'truncated': bool(result.get('truncated', False)),
            'block_count': len(result.get('blocks') or []),
        }
        if 'bounded' in result:
            details['bounded'] = bool(result['bounded'])
    elif action == 'contents':
        entry_type = 'agent_read' if is_agent else 'author_action'
        work = result.get('work') or {}
        work_id = _clip_line(work.get('id') or ctx.get('work_id') or '', 160)
        work_title = _clip_line(work.get('title') or work_id, 160)
        offset = int(result.get('offset', ctx.get('offset', 0)) or 0)
        total_nodes = int(result.get('total_nodes', 0) or 0)
        summary = f'CLI listed contents of "{work_title}" ({work_id}; offset {offset}, {total_nodes} outline nodes).'
        details = {
            'cli_command': 'contents',
            'work_id': work_id,
            'title': _clip_line(work.get('title') or '', 240),
            'offset': offset,
            'limit': ctx.get('limit'),
            'total_nodes': total_nodes,
            'returned_root_nodes': len(result.get('nodes') or []),
            'next_offset': result.get('next_offset'),
        }
        if 'bounded' in result:
            details['bounded'] = bool(result['bounded'])
    elif action == 'read-unit':
        entry_type = 'agent_read' if is_agent else 'author_action'
        unit = result.get('unit') or {}
        work = result.get('work') or {}
        unit_id = _clip_line(unit.get('id') or ctx.get('unit_id') or '', 160)
        work_id = _clip_line(unit.get('work_id') or work.get('id') or '', 160)
        unit_title = _clip_line(unit.get('title') or unit_id, 160)
        work_title = _clip_line(work.get('title') or work_id, 160)
        cursor = int(result.get('cursor', ctx.get('cursor', 0)) or 0)
        blocks = result.get('blocks') or []
        summary = (
            f'CLI read unit "{unit_title}" in "{work_title}" '
            f'({unit_id}; cursor {cursor}, {len(blocks)} blocks).'
        )
        details = {
            'cli_command': 'read-unit',
            'unit_id': unit_id,
            'work_id': work_id,
            'unit_title': _clip_line(unit.get('title') or '', 240),
            'work_title': _clip_line(work.get('title') or '', 240),
            'cursor': cursor,
            'next_cursor': result.get('next_cursor'),
            'max_chars': ctx.get('max_chars'),
            'anchor': _clip_line(result.get('anchor'), 240) or None,
            'block_count': len(blocks),
            'total_chars': result.get('total_chars'),
        }
        if 'bounded' in result:
            details['bounded'] = bool(result['bounded'])
    elif action in {'cite', 'cite-unit', 'cite-selection'}:
        entry_type = 'agent_citation' if is_agent else 'author_action'
        scope_map = {'cite': 'passage', 'cite-unit': 'unit', 'cite-selection': 'selection'}
        target_scope = _clip_line(result.get('target_scope') or scope_map[action], 40)
        target_id = _clip_line(ctx.get('target_id') or result.get('target_id') or '', 160)
        ready = bool(result.get('ready', False))
        warnings = result.get('warnings') or []
        locator = result.get('locator') if isinstance(result.get('locator'), dict) else {}
        summary = (
            f'CLI drafted citation for {target_scope} {target_id} '
            f'(ready: {"yes" if ready else "no"}, warnings: {len(warnings)}).'
        )
        details = {
            'cli_command': action,
            'target_scope': target_scope,
            'target_id': target_id,
            'segment_id': _clip_line(ctx.get('segment_id'), 160) or None,
            'citation_id': _clip_line(result.get('citation_id'), 160) or None,
            'style': _clip_line(result.get('style'), 80) or None,
            'ready': ready,
            'needs_review': bool(result.get('needs_review', not ready)),
            'missing_fields': [_clip_line(f, 80) for f in (result.get('missing_fields') or [])],
            'review_fields': [_clip_line(f, 80) for f in (result.get('review_fields') or [])],
            'locator_type': _clip_line(locator['type'], 80) if locator.get('type') is not None else None,
            'locator_value': _clip_line(locator['value'], 240) if locator.get('value') is not None else None,
            'locator_rung': _clip_line(locator['rung'], 40) if locator.get('rung') is not None else None,
            'locator_origin': _clip_line(locator['origin'], 80) if locator.get('origin') is not None else None,
            'locator_verified': bool(locator.get('verified', False)),
            'warning_count': len(warnings),
        }
        if 'bounded' in result:
            details['bounded'] = bool(result['bounded'])
    elif action in {'create-selection', 'selection', 'selection-resolve'}:
        entry_type = ('agent_selection' if action == 'create-selection' else 'agent_read') if is_agent else 'author_action'
        sel_id = _clip_line(result.get('id') or result.get('selection_id') or ctx.get('selection_id') or '', 160)
        receipt_id = _clip_line(result.get('receipt_id') or ctx.get('receipt_id') or '', 160)
        raw_sha = result.get('quotation_sha256')
        quotation_sha256 = _clip_line(raw_sha, 128) if isinstance(raw_sha, str) and raw_sha.strip() else ''
        work_id = _clip_line(result.get('work_id') or '', 160)
        unit_id = _clip_line(result.get('unit_id') or ctx.get('unit_id') or '', 160)
        resolved = bool(result.get('resolved', result.get('available', True)))
        status = 'resolved' if resolved else 'unresolved'
        if action == 'selection-resolve':
            ref_label = receipt_id or sel_id or 'receipt'
            summary = f'CLI resolved quotation receipt {ref_label} ({status}).'
        else:
            verb = 'created selection' if action == 'create-selection' else 'inspected selection'
            summary = f'CLI {verb} {sel_id} in unit {unit_id}.'
        details = {
            'cli_command': action,
            'selection_id': sel_id,
            'receipt_id': receipt_id or None,
            'quotation_sha256': quotation_sha256 or None,
            'unit_id': unit_id,
            'work_id': work_id,
            'range_count': len(result.get('source_ranges') or []),
            'available': bool(result.get('available', True)),
            'resolved': resolved,
            'status': status,
            'unresolved_reason': _clip_line(result.get('unresolved_reason'), 80) or None,
            'locator_verified': bool(result.get('locator_verified', False)),
        }
        if 'bounded' in result:
            details['bounded'] = bool(result['bounded'])
    elif action == 'usage_record':
        entry_type = 'agent_action' if is_agent else 'author_action'
        event_id = _clip_line(result.get('id') or '', 160)
        kind = _clip_line(result.get('kind') or ctx.get('kind') or '', 60)
        target_scope = _clip_line(result.get('target_scope') or ('work' if result.get('work_id') else 'project'), 40)
        target_id = _clip_line(result.get('target_id') or result.get('work_id') or '', 160)
        target_part = f' for {target_scope} {target_id}' if target_id else f' ({target_scope})'
        summary = f'CLI recorded research use ({kind}){target_part} (event {event_id}).'
        details = {
            'cli_command': 'usage_record',
            'usage_event_id': event_id,
            'kind': kind,
            'target_scope': target_scope,
            'target_id': target_id or None,
            'work_id': _clip_line(result.get('work_id'), 160) or None,
            'purpose': _clip_line(result.get('purpose'), 120) or None,
            'destination': _clip_line(result.get('destination'), 240) if result.get('destination') else None,
            'evidence_preview': _clip_line(result.get('evidence'), 500) if result.get('evidence') else None,
        }
        if 'bounded' in result:
            details['bounded'] = bool(result['bounded'])
    elif action in {'zotero_export', 'zotero_send'}:
        entry_type = 'agent_citation' if is_agent else 'author_action'
        exported = result.get('export') if isinstance(result.get('export'), dict) else result
        target_scope = _clip_line(exported.get('target_scope') or ctx.get('scope') or 'work', 40)
        target_id = _clip_line(exported.get('target_id') or ctx.get('target_id') or '', 160)
        work_id = _clip_line(exported.get('work_id') or '', 160) or None
        verification_state = _clip_line(exported.get('verification_state') or 'unverified', 40)
        ready = bool(exported.get('ready', False))
        item_count = len(exported.get('items') or [])
        if action == 'zotero_export':
            summary = (
                f'CLI exported CSL-JSON for {target_scope} {target_id} '
                f'({item_count} item(s), verification: {verification_state}).'
            )
        else:
            status_label = _clip_line(result.get('status') or 'unknown', 60)
            summary = (
                f'CLI sent {target_scope} {target_id} to Zotero '
                f'(status: {status_label}, sent: {"yes" if result.get("sent") else "no"}).'
            )
        details = {
            'cli_command': f'zotero {action.removeprefix("zotero_")}',
            'target_scope': target_scope,
            'target_id': target_id,
            'work_id': work_id,
            'segment_id': _clip_line(ctx.get('segment_id'), 160) or None,
            'verification_state': verification_state,
            'ready': ready,
            'item_count': item_count,
        }
        if action == 'zotero_send':
            details['sent'] = bool(result.get('sent', False))
            details['status'] = _clip_line(result.get('status') or '', 60)
            details['items_sent'] = int(result.get('items_sent') or 0)
    elif action == 'scripture passage':
        entry_type = 'agent_search' if is_agent else 'author_action'
        query_obj = result.get('query') if isinstance(result.get('query'), dict) else {}
        ref_text = _clip_line(
            ctx.get('reference') or query_obj.get('normalized_ref') or query_obj.get('raw_text') or '',
            300,
        )
        ref_preview = _clip_line(ref_text, 160)
        total_matches = int(result.get('total_matches') or 0)
        explicit_matches = int(result.get('explicit_matches') or 0)
        inferred_matches = int(result.get('inferred_matches') or 0)
        total_books = int(result.get('total_books') or 0)
        books = result.get('books') or []
        work_ids = [
            _clip_line(b['work_id'], 160)
            for b in books
            if isinstance(b, dict) and b.get('work_id')
        ]
        passage_ids: list[str] = []
        seen_pids: set[str] = set()
        for b in books:
            if not isinstance(b, dict):
                continue
            for m in b.get('matches') or []:
                if not isinstance(m, dict):
                    continue
                pid = _clip_line(m.get('passage_id') or '', 160)
                if pid and pid not in seen_pids:
                    seen_pids.add(pid)
                    passage_ids.append(pid)
        summary = (
            f'CLI scripture passage lookup for "{ref_preview}" '
            f'({total_matches} match(es) across {total_books} book(s); '
            f'{explicit_matches} explicit, {inferred_matches} inferred).'
        )
        details = {
            'cli_command': 'scripture passage',
            'reference': ref_text,
            'book': _clip_line(ctx.get('book'), 200) or None,
            'work_id': _clip_line(ctx.get('work_id'), 160) or None,
            'text_type': _clip_line(ctx.get('text_type'), 60) or None,
            'resolution_kind': _clip_line(ctx.get('resolution_kind') or 'all', 20),
            'source_kind': _clip_line(ctx.get('source_kind'), 40) or None,
            'total_matches': total_matches,
            'explicit_matches': explicit_matches,
            'inferred_matches': inferred_matches,
            'total_books': total_books,
            'work_ids': work_ids[:MAX_LOGGED_PASSAGE_IDS],
            'passage_ids': passage_ids[:MAX_LOGGED_PASSAGE_IDS],
        }
        if 'bounded' in result:
            details['bounded'] = bool(result['bounded'])
    elif action == 'quotation-check':
        entry_type = 'agent_action' if is_agent else 'author_action'
        draft_name = _clip_line(ctx.get('draft_name') or result.get('draft_name') or 'Draft', 200)
        total_q = result.get('total_quotations') if isinstance(result.get('total_quotations'), int) else 0
        open_d = result.get('open_discrepancies_count') if isinstance(result.get('open_discrepancies_count'), int) else 0
        summary = f'CLI ran quotation check on “{draft_name}” ({total_q} quotations, {open_d} open discrepancies).'
        details = {
            'cli_command': 'quotation-check',
            'draft_name': draft_name,
            'total_quotations': total_q,
            'open_discrepancies_count': open_d,
        }
        if 'bounded' in result:
            details['bounded'] = bool(result['bounded'])
    else:
        raise ValueError(f'Unsupported CLI work-record action: {action}')

    return record_project_activity(
        lib,
        cleaned_project_id,
        actor=resolved_actor,
        entry_type=entry_type,
        category=category,
        producer=producer,
        attestation='system_recorded',
        summary=_clip_line(summary, 900) or f'CLI {action}.',
        details=details,
        require_enabled=False,
    )


def add_manual_ai_entry(
    lib,
    project_id: str,
    *,
    event_date: str,
    tool: str,
    description: str,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Append an author-attested Manual AI entry to an enabled project work record."""
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        entry = wr_store.add_manual_ai_entry(
            project['id'],
            event_date=event_date,
            tool=tool,
            description=description,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )
        return entry.to_dict()


def add_work_note(
    lib,
    project_id: str,
    *,
    note_category: str,
    text: str,
    note_date: str | None = None,
    source: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
    note_id: str | None = None,
) -> dict[str, Any]:
    """Append an author-attested or pending-confirmation agent-dictated Work note."""
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        entry = wr_store.add_work_note(
            project['id'],
            note_category=note_category,
            text=text,
            note_date=note_date,
            source=source,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
            note_id=note_id,
        )
        return entry.to_dict()


def confirm_work_note(
    lib,
    project_id: str,
    note_id: str,
    *,
    note: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Confirm a pending agent-dictated Work note as author-attested work."""
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        entry = wr_store.confirm_work_note(
            project['id'],
            note_id,
            note=note,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )
        return entry.to_dict()


def edit_work_note(
    lib,
    project_id: str,
    note_id: str,
    *,
    note_date: str | None = None,
    note_category: str | None = None,
    text: str | None = None,
    source: str | None = None,
    clear_source: bool = False,
    revision_note: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Append a non-mutating revision entry for a Work note (confirming pending notes)."""
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        entry = wr_store.edit_work_note(
            project['id'],
            note_id,
            note_date=note_date,
            note_category=note_category,
            text=text,
            source=source,
            clear_source=clear_source,
            revision_note=revision_note,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )
        return entry.to_dict()


def dismiss_work_note(
    lib,
    project_id: str,
    note_id: str,
    *,
    reason: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Dismiss a pending agent-dictated Work note without altering history."""
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        entry = wr_store.dismiss_work_note(
            project['id'],
            note_id,
            reason=reason,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )
        return entry.to_dict()


def attach_work_record_evidence(
    lib,
    project_id: str,
    source_path: Path | str,
    *,
    kind: str,
    source_label: str,
    event_date: str | None = None,
    note: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    archived_at: str | None = None,
    timestamp: str | None = None,
    max_bytes: int | None = None,
    display_source_path: str | None = None,
) -> dict[str, Any]:
    """Archive an external evidence file byte-identically and link it to an enabled work record."""
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        result = wr_store.attach_evidence(
            project['id'],
            source_path,
            kind=kind,
            source_label=source_label,
            event_date=event_date,
            note=note,
            actor=actor,
            producer=producer,
            archived_at=archived_at,
            timestamp=timestamp,
            max_bytes=max_bytes,
            display_source_path=display_source_path,
        )
        return {
            **result,
            'project_id': project['id'],
            'project_title': project['title'],
        }


def unlink_work_record_evidence(
    lib,
    project_id: str,
    attachment_id: str,
    *,
    reason: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Append an unlink entry for an evidence attachment while preserving its archived file."""
    cleaned_aid = validate_attachment_id(attachment_id)
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        result = wr_store.unlink_evidence(
            project['id'],
            cleaned_aid,
            reason=reason,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )
        return {
            **result,
            'project_id': project['id'],
            'project_title': project['title'],
        }


def list_work_record_attachments(lib, project_id: str) -> dict[str, Any]:
    """List linked and unlinked evidence attachments for a project."""
    project = get_project(lib, project_id)
    result = work_record_store(lib).list_attachments(project['id'])
    return {
        **result,
        'project_id': project['id'],
        'project_title': project['title'],
    }


def get_project_attachment_text(lib, project_id: str, attachment_id: str) -> dict[str, Any]:
    """Return verified normalized text for a linked ``.md`` or ``.txt`` evidence attachment."""
    project = get_project(lib, project_id)
    result = work_record_store(lib).get_attachment_text(project['id'], attachment_id)
    return {
        **result,
        'project_id': project['id'],
        'project_title': project['title'],
    }


def _normalize_project_ids(project_ids: Sequence[str] | None, *, required: bool) -> list[str]:
    if project_ids is None:
        if required:
            raise ValueError('Provide at least one project ID.')
        return []
    if isinstance(project_ids, (str, bytes)):
        raise ValueError('Project IDs must be passed as a list or sequence, not a single string.')
    unique: list[str] = []
    seen: set[str] = set()
    for raw in project_ids:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError('Project IDs must be non-empty strings.')
        cleaned = _clean_id(raw, 'project')
        if cleaned not in seen:
            seen.add(cleaned)
            unique.append(cleaned)
    if required and not unique:
        raise ValueError('Provide at least one project ID.')
    return unique


def _project_titles_map(lib) -> dict[str, str]:
    projects = list_projects(lib, include_archived=True)
    return {str(item['id']): str(item.get('title') or item['id']) for item in projects}


def _enrich_conversation_projects(
    conversations: list[dict[str, Any]],
    titles: dict[str, str],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for item in conversations:
        linked_ids = list(item.get('linked_record_ids') or [])
        enriched.append({
            **item,
            'linked_projects': [
                {'id': pid, 'title': titles.get(pid, pid)}
                for pid in linked_ids
            ],
        })
    return enriched


def _prepare_writable_work_records_locked(
    lib,
    project_ids: Sequence[str],
    wr_store: WorkRecordStore,
) -> list[dict[str, Any]]:
    """Validate and prepare one or more writable projects under ``writer(lib.state)``."""
    store = load_store(lib)
    projects: list[dict[str, Any]] = []
    for pid in project_ids:
        cleaned_id = _clean_id(pid, 'project')
        project = _require_project(store, cleaned_id)
        if project.get('archived'):
            raise ValueError('Cannot add work-record entries to an archived project. Restore the project first.')
        projects.append(project)
    decorated_projects: list[dict[str, Any]] = []
    for project in projects:
        if project.get('work_record_pending_delete') or project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, project, wr_store)
        _flush_pending_activities_locked(lib, wr_store, project_id=project['id'])
        decorated = _decorate_project(store, project)
        if not decorated.get('work_record_enabled'):
            raise ValueError('Enable the Project work record for this project before recording entries.')
        decorated_projects.append(decorated)
    return decorated_projects


def import_work_record_conversation(
    lib,
    source_path: Path | str,
    *,
    fmt: str = 'auto',
    title: str = '',
    project_ids: Sequence[str] | None = None,
    note: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    imported_at: str | None = None,
    timestamp: str | None = None,
    display_source_path: str | None = None,
) -> dict[str, Any]:
    """Import a whole Antigravity or Codex conversation and optionally link it to one or more projects."""
    cleaned_producer = validate_producer(producer)
    cleaned_fmt = validate_conversation_format(fmt, allow_auto=True)
    cleaned_title = validate_conversation_title(title)
    cleaned_note = validate_link_note(note, 'Link note')
    resolved_actor = Actor.from_dict(actor) if actor is not None else None
    if imported_at is not None:
        validate_timestamp(imported_at, 'Import timestamp')
    if timestamp is not None:
        validate_timestamp(timestamp, 'Entry timestamp')
    requested_ids = _normalize_project_ids(project_ids, required=False)
    wr_store = work_record_store(lib)

    if not requested_ids:
        imported = wr_store.import_conversation(
            source_path,
            fmt=cleaned_fmt,
            title=cleaned_title,
            imported_at=imported_at,
            display_source_path=display_source_path,
        )
        return {
            'conversation': imported['conversation'],
            'already_imported': imported['already_imported'],
            'linked_project_ids': [],
            'already_linked_project_ids': [],
            'target_statuses': {},
            'entries': [],
        }

    with _work_records_writer(lib):
        prepared = _prepare_writable_work_records_locked(lib, requested_ids, wr_store)
        resolved_ids: list[str] = []
        for project in prepared:
            verification = wr_store.verify(project['id'])
            if not verification.valid:
                first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
                raise WorkRecordIntegrityError(
                    f'Cannot link conversation to tampered Project work record {project["id"]!r}: {first_msg}',
                    verification=verification,
                )
            resolved_ids.append(project['id'])

        imported = wr_store.import_conversation(
            source_path,
            fmt=cleaned_fmt,
            title=cleaned_title,
            imported_at=imported_at,
            display_source_path=display_source_path,
        )
        linked = wr_store.link_conversation(
            imported['conversation']['conversation_id'],
            resolved_ids,
            actor=resolved_actor,
            producer=cleaned_producer,
            note=cleaned_note,
            timestamp=timestamp,
        )
        return {
            'conversation': imported['conversation'],
            'already_imported': imported['already_imported'],
            'linked_project_ids': linked['linked_record_ids'],
            'already_linked_project_ids': linked['already_linked_record_ids'],
            'target_statuses': linked['target_statuses'],
            'entries': linked['entries'],
        }


def link_work_record_conversation(
    lib,
    conversation_id: str,
    project_ids: Sequence[str],
    *,
    note: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
    resume: bool = False,
) -> dict[str, Any]:
    """Link an already-archived conversation to one or more enabled projects."""
    cleaned_cid = validate_conversation_id(conversation_id)
    cleaned_producer = validate_producer(producer)
    cleaned_note = validate_link_note(note, 'Link note')
    resolved_actor = Actor.from_dict(actor) if actor is not None else None
    if timestamp is not None:
        validate_timestamp(timestamp, 'Entry timestamp')
    requested_ids = _normalize_project_ids(project_ids, required=True)
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        prepared = _prepare_writable_work_records_locked(lib, requested_ids, wr_store)
        resolved_ids = [project['id'] for project in prepared]
        linked = wr_store.link_conversation(
            cleaned_cid,
            resolved_ids,
            actor=resolved_actor,
            producer=cleaned_producer,
            note=cleaned_note,
            timestamp=timestamp,
            resume=resume,
        )
        return {
            'conversation': linked['conversation'],
            'linked_project_ids': linked['linked_record_ids'],
            'already_linked_project_ids': linked['already_linked_record_ids'],
            'target_statuses': linked['target_statuses'],
            'entries': linked['entries'],
        }


def unlink_work_record_conversation(
    lib,
    conversation_id: str,
    project_ids: Sequence[str],
    *,
    reason: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
    resume: bool = False,
) -> dict[str, Any]:
    """Append a hash-chained unlink entry on each project without deleting the archived copy."""
    cleaned_cid = validate_conversation_id(conversation_id)
    cleaned_producer = validate_producer(producer)
    cleaned_reason = validate_link_note(reason, 'Unlink reason')
    resolved_actor = Actor.from_dict(actor) if actor is not None else None
    if timestamp is not None:
        validate_timestamp(timestamp, 'Entry timestamp')
    requested_ids = _normalize_project_ids(project_ids, required=True)
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        prepared = _prepare_writable_work_records_locked(lib, requested_ids, wr_store)
        resolved_ids = [project['id'] for project in prepared]
        unlinked = wr_store.unlink_conversation(
            cleaned_cid,
            resolved_ids,
            actor=resolved_actor,
            producer=cleaned_producer,
            reason=cleaned_reason,
            timestamp=timestamp,
            resume=resume,
        )
        return {
            'conversation': unlinked['conversation'],
            'unlinked_project_ids': unlinked['unlinked_record_ids'],
            'already_unlinked_project_ids': unlinked['already_unlinked_record_ids'],
            'target_statuses': unlinked['target_statuses'],
            'entries': unlinked['entries'],
            'archived_copy_retained': True,
        }


def list_work_record_conversations(lib, *, project_id: str | None = None) -> dict[str, Any]:
    """List archived conversations across the library or for one specific project."""
    store = work_record_store(lib)
    titles = _project_titles_map(lib)
    if project_id is None:
        all_conversations = _enrich_conversation_projects(store.list_conversations(), titles)
        return {'conversations': all_conversations}

    project = get_project(lib, project_id)
    inspected = store.inspect(project['id'])
    chain_valid = _chain_valid_from_verification(inspected.get('verification'))
    linked_ids = {item['conversation_id'] for item in inspected['linked_conversations']}
    all_conversations = _enrich_conversation_projects(
        store.list_conversations(
            record_link_overrides={project['id']: (chain_valid, linked_ids)},
        ),
        titles,
    )
    available = [
        item
        for item in all_conversations
        if item['conversation_id'] not in linked_ids and item.get('integrity_valid') is not False
    ]
    return {
        'record_id': inspected['record_id'],
        'linked_conversations': inspected['linked_conversations'],
        'history': inspected['conversation_link_history'],
        'verification': inspected['verification'],
        'project_id': project['id'],
        'project_title': project['title'],
        'available_conversations': available,
    }


def evaluate_course_chat_retention(
    course: dict[str, Any],
    *,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Evaluate course-chat deletion protection by reusing the Course's ``retain_until`` governance.

    Course chats are kept privately and protected from deletion while the course's
    configured retention period is active OR while no retention end date has been
    set yet. Unlinked course chats become deletable (after confirmation) only once
    the course's ``retain_until`` calendar date has elapsed (``today > retain_until``).
    Course chats are never deleted automatically.
    """
    if today is not None and (not isinstance(today, dt.date) or isinstance(today, dt.datetime)):
        raise ValueError('Evaluation date must be a calendar date.')
    current_date = today if today is not None else dt.date.today()
    retain_until = course.get('retain_until')
    if isinstance(retain_until, str) and retain_until.strip():
        from .projects import _clean_optional_date

        cleaned_date = _clean_optional_date(retain_until, 'Course retention date')
        assert cleaned_date is not None
        retain_date = dt.date.fromisoformat(cleaned_date)
        if current_date <= retain_date:
            return {
                'retain_until': cleaned_date,
                'evaluated_date': current_date.isoformat(),
                'window_state': 'active',
                'deletion_blocked': True,
                'block_code': 'course_retention_active',
                'block_reason': (
                    f'Course chats cannot be deleted during this course’s retention period '
                    f'(through {cleaned_date}). Unlinked course chats can be deleted after {cleaned_date} passes.'
                ),
                'status_summary': (
                    f'Course chats are protected from deletion through {cleaned_date} '
                    '(inside this course’s retention window; never deleted automatically).'
                ),
                'auto_delete': False,
            }
        return {
            'retain_until': cleaned_date,
            'evaluated_date': current_date.isoformat(),
            'window_state': 'elapsed',
            'deletion_blocked': False,
            'block_code': None,
            'block_reason': '',
            'status_summary': (
                f'This course’s retention period ended on {cleaned_date}. '
                'Unlinked course chats can now be deleted after explicit confirmation (never deleted automatically).'
            ),
            'auto_delete': False,
        }

    return {
        'retain_until': None,
        'evaluated_date': current_date.isoformat(),
        'window_state': 'unset',
        'deletion_blocked': True,
        'block_code': 'course_retention_unset',
        'block_reason': (
            'Course chats stay protected from deletion until a “Retain work records until” end date '
            'is set on this course and that date passes.'
        ),
        'status_summary': (
            'No retention end date is set on this course yet, so course chats stay protected from deletion. '
            'Set “Retain work records until” in Course details to mark when the term and appeal window ends.'
        ),
        'auto_delete': False,
    }


def evaluate_work_record_retention(
    project: dict[str, Any],
    *,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Evaluate generic, user-configured retention window status without inventing term dates.

    Work records are never deleted automatically. Course projects warn before
    deletion both when inside a configured ``retain_until`` window and honestly
    when no retention end date has been configured yet.
    """
    if today is not None and (not isinstance(today, dt.date) or isinstance(today, dt.datetime)):
        raise ValueError('Evaluation date must be a calendar date.')
    current_date = today if today is not None else dt.date.today()
    is_course_project = project.get('parent_type') == 'course'
    retain_until = project.get('effective_retain_until')
    retain_source = str(project.get('retain_until_source') or 'unset')
    own_retain_until = project.get('retain_until')
    course_retain_until = project.get('course_retain_until')

    if isinstance(retain_until, str) and retain_until.strip():
        from .projects import _clean_optional_date

        cleaned_date = _clean_optional_date(retain_until, 'Retention date')
        assert cleaned_date is not None
        retain_date = dt.date.fromisoformat(cleaned_date)
        if current_date <= retain_date:
            if is_course_project:
                warning_title = 'Course project inside configured retention window'
                warning_message = (
                    f'This Course project has a retention window set through {cleaned_date}. '
                    'Deleting a course work record during the term or appeal window permanently removes '
                    'timestamped evidence of your process and AI assistance, which could put course credit '
                    'or an academic-integrity review at risk if you are asked to produce records.'
                )
            else:
                warning_title = 'Project inside configured retention window'
                warning_message = (
                    f'This project has a retention window set through {cleaned_date}. '
                    'Deleting its work record permanently removes the tamper-evident timeline before that date.'
                )
            return {
                'is_course_project': is_course_project,
                'retain_until': cleaned_date,
                'retain_until_source': retain_source,
                'project_retain_until': own_retain_until,
                'course_retain_until': course_retain_until,
                'evaluated_date': current_date.isoformat(),
                'window_state': 'active',
                'warn_on_delete': True,
                'warning_title': warning_title,
                'warning_message': warning_message,
                'status_summary': (
                    f'Retain at least through {cleaned_date} '
                    '(inside configured retention window; never deleted automatically).'
                ),
                'auto_delete': False,
            }
        return {
            'is_course_project': is_course_project,
            'retain_until': cleaned_date,
            'retain_until_source': retain_source,
            'project_retain_until': own_retain_until,
            'course_retain_until': course_retain_until,
            'evaluated_date': current_date.isoformat(),
            'window_state': 'elapsed',
            'warn_on_delete': False,
            'warning_title': '',
            'warning_message': '',
            'status_summary': (
                f'Configured retention window ended on {cleaned_date}. '
                'Work records are never deleted automatically; deletion remains an explicit user action.'
            ),
            'auto_delete': False,
        }

    if is_course_project:
        return {
            'is_course_project': True,
            'retain_until': None,
            'retain_until_source': 'unset',
            'project_retain_until': own_retain_until,
            'course_retain_until': course_retain_until,
            'evaluated_date': current_date.isoformat(),
            'window_state': 'unset',
            'warn_on_delete': True,
            'warning_title': 'Course project — retention end date not set',
            'warning_message': (
                'This is a Course project and no retention end date is set on the Course or Project yet. '
                'Because the term or appeal window may still be open, deleting this work record permanently '
                'removes timestamped evidence of your process and AI assistance, which could put course credit '
                'or an academic-integrity review at risk. Set a retention date on the Course or Project to '
                'track when that window ends.'
            ),
            'status_summary': (
                'No retention end date set on this Course or Project. Work records are never deleted '
                'automatically; set a retention date to track the end of the term and appeal window.'
            ),
            'auto_delete': False,
        }

    return {
        'is_course_project': False,
        'retain_until': None,
        'retain_until_source': 'unset',
        'project_retain_until': own_retain_until,
        'course_retain_until': course_retain_until,
        'evaluated_date': current_date.isoformat(),
        'window_state': 'unset',
        'warn_on_delete': False,
        'warning_title': '',
        'warning_message': '',
        'status_summary': 'No retention date set. Work records are never deleted automatically.',
        'auto_delete': False,
    }


def redact_project_entry(
    lib,
    project_id: str,
    *,
    entry_id: str,
    field: str,
    start: int,
    end: int,
    reason: str = '',
    export_scope: str = GLOBAL_EXPORT_SCOPE,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Append a hash-chained visible redaction targeting an exact span on an existing entry."""
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        entry = wr_store.redact_entry(
            project['id'],
            entry_id=entry_id,
            field=field,
            start=start,
            end=end,
            reason=reason,
            export_scope=export_scope,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )
    return entry.to_dict()


def redact_project_conversation_turn(
    lib,
    project_id: str,
    *,
    conversation_id: str,
    turn_index: int,
    start: int,
    end: int,
    field: str = 'text',
    reason: str = '',
    export_scope: str = GLOBAL_EXPORT_SCOPE,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Append a hash-chained visible redaction targeting an exact span on a linked conversation turn."""
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        entry = wr_store.redact_conversation_turn(
            project['id'],
            conversation_id=conversation_id,
            turn_index=turn_index,
            start=start,
            end=end,
            field=field,
            reason=reason,
            export_scope=export_scope,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )
    return entry.to_dict()


def redact_project_attachment(
    lib,
    project_id: str,
    *,
    attachment_id: str,
    start: int,
    end: int,
    field: str = 'content',
    reason: str = '',
    export_scope: str = GLOBAL_EXPORT_SCOPE,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Append a hash-chained visible redaction targeting an exact span on an inline text attachment."""
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        entry = wr_store.redact_attachment(
            project['id'],
            attachment_id=attachment_id,
            start=start,
            end=end,
            field=field,
            reason=reason,
            export_scope=export_scope,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )
    return entry.to_dict()


def remove_project_redaction(
    lib,
    project_id: str,
    redaction_id: str,
    *,
    reason: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Append a hash-chained redaction-removal entry without altering the original redaction entry."""
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        entry = wr_store.remove_redaction(
            project['id'],
            redaction_id,
            reason=reason,
            actor=actor,
            producer=producer,
            timestamp=timestamp,
        )
    return entry.to_dict()


def get_project_conversation_turns(lib, project_id: str, conversation_id: str) -> dict[str, Any]:
    """Return verified normalized turns of a conversation linked to this project."""
    project = get_project(lib, project_id)
    result = work_record_store(lib).get_conversation_turns(project['id'], conversation_id)
    return {
        **result,
        'project_id': project['id'],
        'project_title': project['title'],
    }


def delete_project_work_record(
    lib,
    project_id: str,
    *,
    confirm: bool = False,
    confirm_project_id: str | None = None,
    acknowledge_retention_risk: bool = False,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Explicitly and permanently delete a project's work-record chain files after confirmation.

    Never runs automatically, never deletes the Project itself or shared archived
    conversations, and requires explicit acknowledgment whenever a Course project
    or configured retention window carries deletion risk.
    """
    cleaned_id = _clean_id(project_id, 'project')
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        store = load_store(lib)
        raw_project = _require_project(store, cleaned_id)
        has_pending_delete = isinstance(raw_project.get('work_record_pending_delete'), dict)
        effective_raw = _overlay_pending_target_updates(raw_project)
        project = _decorate_project(store, effective_raw)
        retention = evaluate_work_record_retention(project, today=today)
        if confirm is not True:
            raise ValueError('Explicit confirmation is required before deleting a Project work record.')
        if not isinstance(confirm_project_id, str) or confirm_project_id.strip() != project['id']:
            raise ValueError(
                f'Type the exact project ID ({project["id"]}) to confirm deleting this Project work record.'
            )
        if retention['warn_on_delete'] and acknowledge_retention_risk is not True:
            raise ValueError(
                f"{retention['warning_message']} Explicitly acknowledge this retention warning to delete the record."
            )
        from .assistant.chat import has_active_project_chat_request

        if has_active_project_chat_request(project['id'], state_dir=lib.state):
            raise ValueError(
                'Stop the in-progress assistant chat reply for this project before deleting its Project work record.'
            )
        # Validate chain-directory preconditions before mutating projects.json so stray-file
        # or symlink errors never leave a staged deletion intent behind.
        chain_identity = wr_store.preflight_delete_record(project['id'], allow_missing=has_pending_delete)
        if not has_pending_delete:
            pending_delete_payload: dict[str, Any] = {
                'target_generation': _committed_work_record_generation(raw_project) + 1,
            }
            if chain_identity is not None:
                pending_delete_payload['expected_chain'] = chain_identity
            raw_project['work_record_pending_delete'] = pending_delete_payload
            _save_store(lib, store)
            from .usage_migration import record_work_record_generation_floors_locked
            record_work_record_generation_floors_locked(
                lib,
                {project['id']: pending_delete_payload['target_generation']},
                create_dir=False,
            )
        deleted = _flush_pending_delete_locked(lib, store, raw_project, wr_store)
        assert deleted is not None
    return {
        **deleted,
        'project_id': project['id'],
        'project_title': project['title'],
        'retention': retention,
    }


def get_project_work_record(lib, project_id: str, *, today: dt.date | None = None) -> dict[str, Any]:
    """Read-only snapshot of a project's work record, verification state, redactions, and retention."""
    from .assistant.project_chat import reconcile_project_chat_journal

    cleaned_id = _clean_id(project_id, 'project')
    reconcile_project_chat_journal(lib, cleaned_id, tolerate_sqlite_error=True)
    projects_store = load_store(lib)
    raw_project = _require_project(projects_store, cleaned_id)
    project = _decorate_project(projects_store, raw_project)
    retention_project = (
        _decorate_project(projects_store, _overlay_pending_target_updates(raw_project))
        if raw_project.get('work_record_pending_event')
        else project
    )
    store = work_record_store(lib)
    inspected = store.inspect(project['id'])
    chain_valid = _chain_valid_from_verification(inspected.get('verification'))
    linked_ids = {item['conversation_id'] for item in inspected.get('linked_conversations', [])}
    titles = {
        str(pid): str(item.get('title') or pid)
        for pid, item in (projects_store.get('projects') or {}).items()
        if isinstance(item, dict)
    }
    try:
        all_conversations = _enrich_conversation_projects(
            store.list_conversations(
                verify_content=False,
                record_link_overrides={project['id']: (chain_valid, linked_ids)},
            ),
            titles,
        )
        available = [
            item
            for item in all_conversations
            if item['conversation_id'] not in linked_ids and item.get('integrity_valid') is not False
        ]
        available_ok = True
    except (OSError, ValueError):
        available = []
        available_ok = False
    return {
        **inspected,
        'project_id': project['id'],
        'project_title': project['title'],
        'enabled': bool(project.get('work_record_enabled')),
        'override': project.get('work_record_override'),
        'source': project.get('work_record_source', 'default'),
        'archived': bool(project.get('archived')),
        'retention': evaluate_work_record_retention(retention_project, today=today),
        'latest_fingerprint': _latest_fingerprint_summary(
            inspected.get('entries'),
            chain_valid,
            record_id=project['id'],
        ),
        'available_conversations': available,
        'available_conversations_available': available_ok,
    }


def produce_work_record_fingerprint(
    lib,
    project_id: str,
    *,
    note: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Produce a paste-safe Record fingerprint for an enabled active project and log it after the head."""
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    cleaned_producer = validate_producer(producer)
    cleaned_note = validate_multiline(
        '' if note is None else note,
        'Fingerprint note',
        maximum=MAX_FINGERPRINT_NOTE,
        required=False,
    )
    cleaned_timestamp = (
        validate_timestamp(timestamp, 'Fingerprint timestamp') if timestamp is not None else None
    )
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        produced = wr_store.produce_fingerprint(
            project['id'],
            note=cleaned_note,
            actor=resolved_actor,
            producer=cleaned_producer,
            timestamp=cleaned_timestamp,
        )
    if resolved_actor.kind == 'agent':
        msg = (
            f"Generated Record stamp (work record reference) for sequence #{produced['fingerprinted_seq']} "
            f"({produced['utc_time']}); copy and save it yourself to anchor the record."
        )
    else:
        msg = (
            f"Created Record stamp (work record reference) for sequence #{produced['fingerprinted_seq']} "
            f"({produced['utc_time']}) and recorded entry #{produced['entry']['seq']}."
        )
    return {
        **produced,
        'project_id': project['id'],
        'project_title': project['title'],
        'enabled': True,
        'message': msg,
    }


def verify_project_work_record(
    lib,
    project_id: str,
    *,
    against: str | None = None,
) -> dict[str, Any]:
    """Verify hash-chain integrity, or verify append-only growth against a Record fingerprint."""
    from .assistant.project_chat import reconcile_project_chat_journal

    project = get_project(lib, project_id)
    reconcile_project_chat_journal(lib, project['id'], tolerate_sqlite_error=True)
    store = work_record_store(lib)
    if against is not None:
        fp_result = store.verify_fingerprint(project['id'], against)
        payload = fp_result.to_dict()
        if (
            fp_result.failure_code == 'sequence_beyond_head'
            and not project.get('work_record_enabled')
            and fp_result.current_entry_count == 0
        ):
            payload['message'] = (
                f"Project work record is off for “{project['title']}” and has 0 stored entries; "
                f"Record stamp sequence #{fp_result.fingerprinted_seq} cannot be verified."
            )
        return {
            **payload,
            'project_id': project['id'],
            'project_title': project['title'],
            'enabled': bool(project.get('work_record_enabled')),
            'archived': bool(project.get('archived')),
        }
    result = store.verify(project['id'])
    return {
        **result.to_dict(),
        'project_id': project['id'],
        'project_title': project['title'],
        'enabled': bool(project.get('work_record_enabled')),
    }


def export_project_work_record(
    lib,
    project_id: str,
    *,
    fmt: str = 'html',
    export_scope: str | None = None,
) -> dict[str, Any]:
    """Export a project's work record as screen-reader-friendly HTML or Markdown."""
    from .assistant.project_chat import reconcile_project_chat_journal

    project = get_project(lib, project_id)
    reconcile_project_chat_journal(lib, project['id'], tolerate_sqlite_error=True)
    exported = work_record_store(lib).export(
        project['id'],
        fmt=fmt,
        context=build_export_context(project),
        export_scope=export_scope,
    )
    return {
        **exported,
        'project_id': project['id'],
        'project_title': project['title'],
        'enabled': bool(project.get('work_record_enabled')),
    }


def _build_reconciled_seal_result(
    wr_store: WorkRecordStore,
    project: dict[str, Any],
    *,
    disclosure_text: str,
    source_path: Path | str | None,
    file_bytes: bytes | None,
    filename: str | None,
    note: str,
    max_bytes: int | None,
    raw_project: dict[str, Any],
    store: dict[str, Any],
    lib,
) -> dict[str, Any] | None:
    inspected = wr_store.inspect(project['id'])
    verification = inspected.get('verification') if isinstance(inspected, dict) else None
    latest_sub = inspected.get('latest_submission') if isinstance(inspected, dict) else None
    if not isinstance(verification, dict) or not verification.get('valid') or not isinstance(latest_sub, dict):
        return None
    sealed_id = str(latest_sub.get('submission_id') or '')
    if not sealed_id:
        return None
    if raw_project.get('submitted') and raw_project.get('latest_submission_id') == sealed_id:
        return None

    sealed_ts = str(latest_sub.get('timestamp') or '')
    raw_project['submitted'] = True
    if sealed_ts:
        raw_project['submitted_at'] = sealed_ts
        raw_project['updated_at'] = sealed_ts
    raw_project['latest_submission_id'] = sealed_id
    _save_store(lib, store)

    cleaned_disclosure = validate_disclosure_text(disclosure_text)
    cleaned_note = validate_multiline(
        '' if note is None else note,
        'Submission note',
        maximum=MAX_SUBMISSION_NOTE,
        required=False,
    )
    if source_path is not None and file_bytes is not None:
        raise ValueError('Provide either a local file path or uploaded file bytes, not both.')
    incoming_has_file = source_path is not None or file_bytes is not None
    incoming_sha256: str | None = None
    incoming_size: int | None = None
    if file_bytes is not None:
        _, incoming_sha256, _, _ = validate_submitted_upload(
            file_bytes,
            filename or '',
            max_bytes=max_bytes,
        )
        incoming_size = len(file_bytes)
    elif source_path is not None:
        raw_b, incoming_sha256, _, _, _ = read_submission_source_file(source_path, max_bytes=max_bytes)
        incoming_size = len(raw_b)

    if (
        cleaned_disclosure != str(latest_sub.get('disclosure_text') or '')
        or cleaned_note != str(latest_sub.get('note') or '')
        or incoming_has_file != bool(latest_sub.get('has_submitted_file'))
    ):
        return None
    if incoming_has_file and (
        incoming_sha256 != latest_sub.get('file_sha256')
        or incoming_size != latest_sub.get('byte_size')
    ):
        return None

    fp_info = latest_sub.get('post_seal_fingerprint')
    if not isinstance(fp_info, dict):
        return None
    entries = inspected.get('entries') or []
    seal_entry = next((e for e in entries if isinstance(e, dict) and e.get('entry_id') == latest_sub.get('entry_id')), None)
    fp_entry = next((e for e in entries if isinstance(e, dict) and e.get('entry_id') == fp_info.get('entry_id')), None)
    if seal_entry is None or fp_entry is None:
        return None

    archived_meta: dict[str, Any] | None = None
    if incoming_has_file:
        try:
            archived_obj, _ = wr_store.read_submission_bytes(project['id'], sealed_id)
            archived_meta = archived_obj.to_dict()
        except Exception:
            return None

    return {
        'record_id': project['id'],
        'submission_id': sealed_id,
        'submission': dict(latest_sub),
        'archived_submission': archived_meta,
        'seal_entry': seal_entry,
        'fingerprint_entry': fp_entry,
        'fingerprint': fp_info.get('fingerprint'),
        'spoken_summary': fp_info.get('spoken_summary'),
        'fingerprinted_seq': latest_sub.get('seq'),
        'fingerprinted_hash': latest_sub.get('seal_hash'),
        'sealed_head_seq': latest_sub.get('sealed_head_seq'),
        'sealed_head_hash': latest_sub.get('sealed_head_hash'),
    }


def seal_project_submission(
    lib,
    project_id: str,
    *,
    disclosure_text: str,
    source_path: Path | str | None = None,
    file_bytes: bytes | None = None,
    filename: str | None = None,
    note: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    timestamp: str | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """Mark an active project submitted, archive the optional file, seal the chain, and mint a post-seal fingerprint."""
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    if resolved_actor.kind != 'user':
        raise ValueError('Marking a project submitted and sealing it requires a user actor, not an agent.')
    cleaned_producer = validate_producer(producer)
    if timestamp is not None:
        validate_timestamp(timestamp, 'Submission seal timestamp')
    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        project = _prepare_writable_work_record_locked(lib, project_id, wr_store)
        wr_store.recover(project['id'])
        store = load_store(lib)
        raw_project = store['projects'].get(project['id'])
        reconciled_result: dict[str, Any] | None = None
        if raw_project is not None:
            reconciled_result = _build_reconciled_seal_result(
                wr_store,
                project,
                disclosure_text=disclosure_text,
                source_path=source_path,
                file_bytes=file_bytes,
                filename=filename,
                note=note,
                max_bytes=max_bytes,
                raw_project=raw_project,
                store=store,
                lib=lib,
            )
        if reconciled_result is not None:
            result = reconciled_result
        else:
            result = wr_store.seal_submission(
                project['id'],
                disclosure_text=disclosure_text,
                source_path=source_path,
                file_bytes=file_bytes,
                filename=filename,
                note=note,
                actor=resolved_actor,
                producer=cleaned_producer,
                timestamp=timestamp,
                max_bytes=max_bytes,
            )
            store = load_store(lib)
            raw_project = store['projects'].get(project['id'])
            if raw_project is not None:
                sealed_ts = str(result['seal_entry']['timestamp'])
                raw_project['submitted'] = True
                raw_project['submitted_at'] = sealed_ts
                raw_project['latest_submission_id'] = result['submission_id']
                raw_project['updated_at'] = sealed_ts
                _save_store(lib, store)

    sub = result['submission']
    if sub.get('has_submitted_file'):
        msg = (
            f"Marked “{project['title']}” submitted and sealed {sub.get('raw_filename')} "
            "with a post-seal Record stamp (work record reference)."
        )
    else:
        msg = (
            f"Marked “{project['title']}” submitted without an attached file "
            "and sealed the work record with a post-seal Record stamp (work record reference)."
        )
    return {
        **result,
        'project_id': project['id'],
        'project_title': project['title'],
        'enabled': True,
        'submitted': True,
        'submitted_at': result['seal_entry']['timestamp'],
        'message': msg,
    }


def export_project_submission_bundle(
    lib,
    project_id: str,
    *,
    fmt: str = 'zip',
    export_scope: str | None = None,
) -> dict[str, Any]:
    """Export a self-contained offline submission bundle (.zip or directory files)."""
    from .assistant.project_chat import reconcile_project_chat_journal

    project = get_project(lib, project_id)
    reconcile_project_chat_journal(lib, project['id'], tolerate_sqlite_error=True)
    exported = work_record_store(lib).export_bundle(
        project['id'],
        fmt=fmt,
        context=build_export_context(project),
        export_scope=export_scope,
    )
    return {
        **exported,
        'project_id': project['id'],
        'project_title': project['title'],
        'enabled': bool(project.get('work_record_enabled')),
    }


def _recheck_proofread_policy_locked(
    lib,
    project: dict[str, Any],
    *,
    actor: Actor,
    command_name: str,
    producer: str,
) -> None:
    """Re-verify Project AI policy under ``writer(lib.state)`` to close TOCTOU windows."""
    from .agent_checkpoint import PolicyRefusalError, _override_instructions, _policy_source_phrase
    from .ai_policy import RESTRICTION_DESCRIPTIONS

    eff = project.get('effective_ai_policy_restrictions') or {}
    sources = project.get('ai_policy_restriction_sources') or {}
    blocked_rule: str | None = None
    if eff.get('forbid_all_ai'):
        blocked_rule = 'forbid_all_ai'
    elif eff.get('forbid_proofreading'):
        blocked_rule = 'forbid_proofreading'
    if blocked_rule is None:
        return
    source = str(sources.get(blocked_rule) or 'project')
    if source not in ('course', 'project', 'course_and_project'):
        source = 'project'
    rule_desc = RESTRICTION_DESCRIPTIONS.get(blocked_rule, f'Rule {blocked_rule} forbids this action.')
    explanation = (
        f"Refused agent command '{command_name}' because the {_policy_source_phrase(source)} "
        f"enforces '{blocked_rule}': {rule_desc}"
    )
    recorded_entry = None
    if project.get('work_record_enabled'):
        recorded_entry = record_project_activity(
            lib,
            project['id'],
            actor=actor,
            entry_type='agent_policy_refusal',
            category='ai_assistance',
            producer=producer,
            attestation='system_recorded',
            summary=_clip_line(f'Refused {command_name} under {blocked_rule}: {explanation}', 900),
            details={
                'cli_command': command_name,
                'rule': blocked_rule,
                'scope': 'project_policy',
                'policy_source': source,
                'override_allowed': True,
            },
            require_enabled=False,
            _writer_held=True,
        )
    raise PolicyRefusalError(
        command=command_name,
        rule=blocked_rule,
        scope='project_policy',
        policy_source=source,
        explanation=explanation,
        override_allowed=True,
        override_instructions=_override_instructions(project['id'], blocked_rule, override_allowed=True),
        work_record_recorded=recorded_entry is not None,
        work_record_entry_id=str(recorded_entry['entry_id']) if recorded_entry is not None else None,
    )


def capture_proofread_draft_snapshot(
    lib,
    project_id: str,
    *,
    draft_path: Path | str,
    agent_name: str | None = None,
    producer: str = 'reading_room',
    display_source_path: str | None = None,
) -> dict[str, Any]:
    """Check policy, archive a baseline draft snapshot before agent work, and record capture provenance."""
    from .agent_checkpoint import resolve_agent_cli_checkpoint

    cleaned_pid = _clean_id(project_id, 'project')
    cleaned_producer = validate_producer(producer)
    checkpoint = resolve_agent_cli_checkpoint(
        lib,
        project_id=cleaned_pid,
        agent_name=agent_name,
        command_name='snapshot-draft',
    )
    if checkpoint is not None:
        checkpoint.enforce_project_policy('snapshot-draft')
        actor = checkpoint.actor
    else:
        actor = Actor.user()

    pre_project = preflight_project_activity(
        lib,
        cleaned_pid,
        actor=actor,
        producer=cleaned_producer,
        require_enabled=True,
    )
    assert pre_project is not None

    raw_bytes, pre_sha256, _, draft_format, _, _ = read_draft_source_file(draft_path)
    extract_draft_text(raw_bytes, draft_format)

    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        from .usage_migration import recover_pending_migrations_if_needed_locked

        recover_pending_migrations_if_needed_locked(lib)
        project = _preflight_project_activity_locked(
            lib,
            cleaned_pid,
            wr_store,
            require_enabled=True,
        )
        assert project is not None
        if checkpoint is not None:
            _recheck_proofread_policy_locked(
                lib,
                project,
                actor=actor,
                command_name='snapshot-draft',
                producer=cleaned_producer,
            )
        archived = wr_store.archive_draft_snapshot(draft_path, display_source_path=display_source_path)
        if archived['snapshot']['content_sha256'] != pre_sha256:
            raise ValueError('Draft file changed while archiving its snapshot; retry snapshot-draft.')
        capture = wr_store.record_draft_capture(project['id'], archived['snapshot'])
        return {
            'project_id': project['id'],
            'project_title': project['title'],
            'snapshot_id': capture['snapshot_id'],
            'draft_format': capture['draft_format'],
            'snapshot': capture,
            'already_archived': bool(archived['already_archived']),
        }


def record_proofread_pass(
    lib,
    project_id: str,
    *,
    agent_name: str,
    draft_path: Path | str | None = None,
    snapshot_id: str | None = None,
    edits_payload: Any = None,
    edits_json: str | None = None,
    conversation_id: str | None = None,
    attachment_id: str | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Check Project AI policy, archive or load a dated draft snapshot, and record AI revisions."""
    from .agent_checkpoint import resolve_agent_cli_checkpoint
    from .work_record.proofreading import validate_snapshot_id

    cleaned_pid = _clean_id(project_id, 'project')
    agent_actor = Actor.agent(agent_name)
    cleaned_producer = validate_producer(producer)

    # 1. Policy gate FIRST before touching draft files or creating work-record files.
    checkpoint = resolve_agent_cli_checkpoint(
        lib,
        project_id=cleaned_pid,
        agent_name=agent_actor.name,
        command_name='record-proofread',
    )
    assert checkpoint is not None
    checkpoint.enforce_project_policy('record-proofread')

    # Verify project exists, is writable, and has work-record enabled before reading files.
    pre_project = preflight_project_activity(
        lib,
        cleaned_pid,
        actor=agent_actor,
        producer=cleaned_producer,
        require_enabled=True,
    )
    assert pre_project is not None

    if (draft_path is None) == (snapshot_id is None or not str(snapshot_id).strip()):
        raise ValueError('Provide either draft_path or a baseline snapshot_id, not both.')

    # 2. Validate structured proofreading payload (mechanics edits vs substantive comments).
    if edits_json is not None:
        edits_payload = parse_proofread_payload_json(edits_json, label='Proofread edits JSON')
    elif edits_payload is None:
        raise ValueError('Provide structured proofreading edits JSON.')
    validated_payload = validate_proofread_payload(edits_payload)
    edits: list[dict[str, Any]] = validated_payload['edits']
    comments: list[dict[str, Any]] = validated_payload['comments']

    cleaned_cid: str | None = None
    if conversation_id is not None and str(conversation_id).strip():
        cleaned_cid = validate_conversation_id(str(conversation_id).strip())
        work_record_store(lib).get_conversation(cleaned_cid)

    cleaned_aid: str | None = None
    if attachment_id is not None and str(attachment_id).strip():
        cleaned_aid = validate_identifier(str(attachment_id).strip(), 'attachment')

    # 3. Validate and extract the draft outside the writer lock first (or load baseline capture).
    wr_store = work_record_store(lib)
    cleaned_sid: str | None = None
    pre_sha256: str | None = None
    if snapshot_id is not None and str(snapshot_id).strip():
        cleaned_sid = validate_snapshot_id(str(snapshot_id).strip())
        captured = wr_store.get_draft_capture(pre_project['id'], cleaned_sid)
        wr_store.read_archived_snapshot(
            cleaned_sid,
            expected_sha256=captured['content_sha256'],
            expected_byte_size=captured['byte_size'],
            draft_format=captured['draft_format'],
        )
    else:
        assert draft_path is not None
        raw_bytes, sha256_hex, _, draft_format, _, _ = read_draft_source_file(draft_path)
        extract_draft_text(raw_bytes, draft_format)
        pre_sha256 = sha256_hex

    with _work_records_writer(lib):
        from .usage_migration import recover_pending_migrations_if_needed_locked

        recover_pending_migrations_if_needed_locked(lib)
        project = _preflight_project_activity_locked(
            lib,
            cleaned_pid,
            wr_store,
            require_enabled=True,
        )
        assert project is not None
        _recheck_proofread_policy_locked(
            lib,
            project,
            actor=agent_actor,
            command_name='record-proofread',
            producer=cleaned_producer,
        )
        if cleaned_cid is not None:
            wr_store.get_conversation(cleaned_cid)

        if cleaned_sid is not None:
            snap = wr_store.get_draft_capture(project['id'], cleaned_sid)
            wr_store.read_archived_snapshot(
                cleaned_sid,
                expected_sha256=snap['content_sha256'],
                expected_byte_size=snap['byte_size'],
                draft_format=snap['draft_format'],
            )
            already_archived = True
        else:
            assert draft_path is not None
            archived = wr_store.archive_draft_snapshot(draft_path)
            snap = archived['snapshot']
            if snap['content_sha256'] != pre_sha256:
                raise ValueError('Draft file changed while archiving its snapshot; retry the proofreading pass.')
            already_archived = bool(archived['already_archived'])

        pass_id = uid('prpass')
        captured_at = str(snap['archived_at'])
        snapshot_date = captured_at[:10]
        archive_relpath = f"{SNAPSHOTS_DIRNAME}/{snap['snapshot_id']}/{snap['archive_filename']}"
        expected_revision_count = max(1, len(edits) + len(comments))
        author_actor = Actor.user()

        specs: list[dict[str, Any]] = [
            {
                'actor': author_actor,
                'entry_type': 'draft_snapshot',
                'category': 'author_work',
                'attestation': 'system_recorded',
                'producer': cleaned_producer,
                'summary': _clip_line(
                    f"Captured .{snap['draft_format']} draft snapshot ({snap['byte_size']:,} bytes) before proofreading pass {pass_id}."
                ),
                'details': {
                    'pass_id': pass_id,
                    'snapshot_id': snap['snapshot_id'],
                    'snapshot_date': snapshot_date,
                    'captured_at': captured_at,
                    'draft_format': snap['draft_format'],
                    'filename': snap['raw_filename'],
                    'source_path': snap['source_path'],
                    'content_sha256': snap['content_sha256'],
                    'byte_size': snap['byte_size'],
                    'archive_relpath': archive_relpath,
                    'managed_snapshot_archive': True,
                    'expected_revision_count': expected_revision_count,
                    'extracted_text_sha256': snap['extracted_text_sha256'],
                    'body_paragraph_count': snap['body_paragraph_count'],
                    'footnote_count': snap['footnote_count'],
                    'char_count': snap['char_count'],
                },
            }
        ]

        link_extras: dict[str, Any] = {}
        if cleaned_cid is not None:
            link_extras['conversation_id'] = cleaned_cid
        if cleaned_aid is not None:
            link_extras['attachment_id'] = cleaned_aid

        for edit in edits:
            edit_details: dict[str, Any] = {
                'pass_id': pass_id,
                'snapshot_id': snap['snapshot_id'],
                'revision_kind': 'mechanics_edit',
                'edit_id': edit['edit_id'],
                'category': edit['category'],
                'before': edit['before'],
                'after': edit['after'],
                **link_extras,
            }
            if edit['anchor']:
                edit_details['anchor'] = edit['anchor']
            if edit['context']:
                edit_details['context'] = edit['context']
            if edit['note']:
                edit_details['note'] = edit['note']
            specs.append({
                'actor': agent_actor,
                'entry_type': 'ai_revision',
                'category': 'ai_assistance',
                'attestation': 'system_recorded',
                'producer': cleaned_producer,
                'summary': _clip_line(
                    f"Proposed {edit['category']} revision ({edit['edit_id']}) in pass {pass_id}."
                ),
                'details': edit_details,
            })

        for comment in comments:
            comment_details: dict[str, Any] = {
                'pass_id': pass_id,
                'snapshot_id': snap['snapshot_id'],
                'revision_kind': 'substantive_comment',
                'comment_id': comment['comment_id'],
                'comment': comment['comment'],
                **link_extras,
            }
            if comment['anchor']:
                comment_details['anchor'] = comment['anchor']
            if comment['topic']:
                comment_details['topic'] = comment['topic']
            specs.append({
                'actor': agent_actor,
                'entry_type': 'ai_revision',
                'category': 'ai_assistance',
                'attestation': 'system_recorded',
                'producer': cleaned_producer,
                'summary': _clip_line(
                    f"Substantive proofreading comment ({comment['comment_id']}) in pass {pass_id}."
                ),
                'details': comment_details,
            })

        if not edits and not comments:
            specs.append({
                'actor': agent_actor,
                'entry_type': 'ai_revision',
                'category': 'ai_assistance',
                'attestation': 'system_recorded',
                'producer': cleaned_producer,
                'summary': _clip_line(
                    f'Completed proofreading pass {pass_id} with no proposed mechanics edits or substantive comments.'
                ),
                'details': {
                    'pass_id': pass_id,
                    'snapshot_id': snap['snapshot_id'],
                    'revision_kind': 'clean_pass',
                    **link_extras,
                },
            })

        written_entries = wr_store.append_batch(project['id'], specs)
        entry_dicts = [entry.to_dict() for entry in written_entries]

    return {
        'project_id': project['id'],
        'project_title': project['title'],
        'pass_id': pass_id,
        'agent_name': agent_actor.name,
        'snapshot': snap,
        'snapshot_already_archived': already_archived,
        'edit_count': len(edits),
        'comment_count': len(comments),
        'conversation_id': cleaned_cid,
        'attachment_id': cleaned_aid,
        'draft_snapshot_entry': entry_dicts[0],
        'ai_revision_entries': entry_dicts[1:],
        'entries': entry_dicts,
    }


def reconcile_proofread_pass_bytes(
    lib,
    project_id: str,
    *,
    raw_bytes: bytes,
    draft_format: str,
    filename: str,
    pass_id: str | None = None,
    agent_name: str | None = None,
    producer: str = 'reading_room',
    extracted: Any | None = None,
    source_origin: str = '',
    entry_id: str | None = None,
    request_fingerprint: str | None = None,
    source_mtime_ns: str = '',
) -> dict[str, Any]:
    """Compare snapshot, proposed edits, and in-memory draft bytes and append a reconciled summary."""
    from .agent_checkpoint import resolve_agent_cli_checkpoint

    cleaned_pid = _clean_id(project_id, 'project')
    cleaned_producer = validate_producer(producer)
    cleaned_pass_id = validate_identifier(pass_id, 'proofread pass') if pass_id is not None else None
    cleaned_entry_id = validate_identifier(entry_id, 'entry') if entry_id is not None else None
    cur_filename = validate_preserved_line(filename, 'Draft filename', maximum=300, required=True)
    if draft_format not in DRAFT_FORMATS:
        raise ValueError("Unsupported draft format. Expected 'docx', 'md', or 'txt'.")
    if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) == 0:
        raise ValueError('Draft file bytes cannot be empty.')
    cur_bytes = bytes(raw_bytes)
    cur_sha = hashlib.sha256(cur_bytes).hexdigest()

    checkpoint = resolve_agent_cli_checkpoint(
        lib,
        project_id=cleaned_pid,
        agent_name=agent_name,
        command_name='reconcile-proofread',
    )
    if checkpoint is not None:
        checkpoint.enforce_project_policy('reconcile-proofread')
        actor = checkpoint.actor
    else:
        actor = Actor.user()

    pre_project = preflight_project_activity(
        lib,
        cleaned_pid,
        actor=actor,
        producer=cleaned_producer,
        require_enabled=True,
    )
    assert pre_project is not None

    cur_extracted = extracted if extracted is not None else extract_draft_text(cur_bytes, draft_format)
    cur_format = draft_format

    wr_store = work_record_store(lib)
    # Prepare snapshot extraction and expensive SequenceMatcher diff OUTSIDE _work_records_writer(lib).
    pre_entries = wr_store.entries(pre_project['id'])
    pre_passes = derive_proofreading_passes(pre_entries)
    if not pre_passes:
        raise ValueError('No recorded proofreading pass was found for this project.')
    if cleaned_pass_id is not None:
        target_pass = next((p for p in pre_passes if p['pass_id'] == cleaned_pass_id), None)
        if target_pass is None:
            raise ValueError(f'Proofreading pass {cleaned_pass_id!r} was not found in this project work record.')
    else:
        unreconciled = [p for p in pre_passes if p.get('latest_reconciliation') is None]
        target_pass = unreconciled[-1] if unreconciled else pre_passes[-1]

    if target_pass.get('incomplete_batch'):
        raise ValueError(
            f"Proofreading pass {target_pass['pass_id']!r} is incomplete due to an interrupted write and cannot be reconciled."
        )
    snap_id = target_pass.get('snapshot_id') or ''
    if not snap_id:
        raise ValueError(f"Proofreading pass {target_pass['pass_id']!r} is missing its draft snapshot reference.")
    snap_sha = target_pass.get('content_sha256') or None
    snap_size = target_pass.get('byte_size') if isinstance(target_pass.get('byte_size'), int) else None
    _, snap_extracted = wr_store.read_archived_snapshot(
        snap_id,
        expected_sha256=snap_sha,
        expected_byte_size=snap_size,
        draft_format=target_pass.get('draft_format') or None,
    )
    reconciled = reconcile_proofread_edits(
        snapshot_extracted=snap_extracted,
        current_extracted=cur_extracted,
        edits=target_pass['edits'],
    )
    compact_outcomes = [
        {
            'edit_id': item['edit_id'],
            'category': item['category'],
            'classification': item['classification'],
            'reason': item['reason'],
            'needs_author_confirmation': bool(item['needs_author_confirmation']),
            'provisional': bool(item['provisional']),
            'observed_match_only': bool(item['observed_match_only']),
            'confirmed': False,
        }
        for item in reconciled['outcomes']
    ]

    replayed = False
    with _work_records_writer(lib):
        from .usage_migration import recover_pending_migrations_if_needed_locked

        recover_pending_migrations_if_needed_locked(lib)
        if cleaned_entry_id is not None:
            store = load_store(lib)
            raw_proj = _require_project(store, cleaned_pid)
            if raw_proj.get('work_record_pending_delete'):
                _flush_pending_delete_locked(lib, store, raw_proj, wr_store)
            elif not raw_proj.get('archived') and raw_proj.get('work_record_pending_event'):
                _flush_pending_governance_locked(lib, store, raw_proj, wr_store)
            if not raw_proj.get('archived'):
                _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_pid)
            existing_entry = _find_committed_entry_locked(wr_store, cleaned_pid, cleaned_entry_id)
            if existing_entry is not None:
                ex_details = existing_entry.get('details')
                expected_kind = 'reconciliation_observation' if actor.kind == 'agent' else 'proofread_reconciliation'
                actual_kind = (
                    ex_details.get('revision_kind')
                    if actor.kind == 'agent'
                    else ex_details.get('decision_kind')
                ) if isinstance(ex_details, dict) else None
                if (
                    not isinstance(ex_details, dict)
                    or actual_kind != expected_kind
                    or ex_details.get('pass_id') != target_pass['pass_id']
                ):
                    raise ValueError('That request_id was already used for a different draft reconciliation.')
                saved_fp = ex_details.get('request_fingerprint')
                if request_fingerprint is not None and isinstance(saved_fp, str) and saved_fp:
                    if saved_fp != request_fingerprint:
                        raise ValueError('That request_id was already used for a different draft reconciliation.')
                elif (
                    ex_details.get('current_filename') != cur_filename
                    or ex_details.get('current_format') != cur_format
                    or ex_details.get('current_sha256') != cur_sha
                    or ex_details.get('current_byte_size') != len(cur_bytes)
                ):
                    raise ValueError('That request_id was already used for a different draft reconciliation.')
                replayed = True
                decorated = _decorate_project(store, raw_proj)
                project = decorated
                details = dict(ex_details)
                entry_dict = existing_entry

        if not replayed:
            project = _preflight_project_activity_locked(
                lib,
                cleaned_pid,
                wr_store,
                require_enabled=True,
            )
            assert project is not None
            if checkpoint is not None:
                _recheck_proofread_policy_locked(
                    lib,
                    project,
                    actor=actor,
                    command_name='reconcile-proofread',
                    producer=cleaned_producer,
                )

            existing_entries = wr_store.entries(project['id'])
            passes = derive_proofreading_passes(existing_entries)
            live_pass = next((p for p in passes if p['pass_id'] == target_pass['pass_id']), None)
            if live_pass is None or live_pass.get('incomplete_batch'):
                raise ValueError(f"Proofreading pass {target_pass['pass_id']!r} is no longer valid for reconciliation.")

            is_agent = actor.kind == 'agent'
            has_ambiguous = reconciled['ambiguous_count'] > 0
            details = {
                'pass_id': target_pass['pass_id'],
                'snapshot_id': snap_id,
                'current_filename': cur_filename,
                'current_format': cur_format,
                'current_sha256': cur_sha,
                'current_byte_size': len(cur_bytes),
                'total_edits': reconciled['total_edits'],
                'adopted_count': reconciled['adopted_count'],
                'rejected_count': reconciled['rejected_count'],
                'rewritten_count': reconciled['rewritten_count'],
                'ambiguous_count': reconciled['ambiguous_count'],
                'unresolved_count': reconciled['unresolved_count'],
                'provisional': True if is_agent else has_ambiguous,
                'confirmed': False,
                'ambiguity_notice': reconciled['ambiguity_notice'],
                'outcomes': compact_outcomes,
            }
            if source_origin:
                details['source_origin'] = source_origin
            if source_mtime_ns:
                details['source_mtime_ns'] = source_mtime_ns
            if request_fingerprint is not None:
                details['request_fingerprint'] = request_fingerprint
            if is_agent:
                entry_type = 'ai_revision'
                category = 'ai_assistance'
                details['revision_kind'] = 'reconciliation_observation'
                summary = _clip_line(
                    f"Provisional diff observation for pass {target_pass['pass_id']}: "
                    f"{reconciled['adopted_count']} adopted, {reconciled['rejected_count']} rejected, "
                    f"{reconciled['rewritten_count']} rewritten, {reconciled['ambiguous_count']} ambiguous."
                )
            else:
                entry_type = 'editorial_decision'
                category = 'author_work'
                details['decision_kind'] = 'proofread_reconciliation'
                summary = _clip_line(
                    f"Reconciled proofreading pass {target_pass['pass_id']}: "
                    f"{reconciled['adopted_count']} adopted, {reconciled['rejected_count']} rejected, "
                    f"{reconciled['rewritten_count']} rewritten, {reconciled['ambiguous_count']} ambiguous."
                )

            entry = wr_store.append(
                project['id'],
                actor=actor,
                entry_type=entry_type,
                category=category,
                attestation='system_recorded',
                producer=cleaned_producer,
                summary=summary,
                details=details,
                entry_id=cleaned_entry_id,
            )
            entry_dict = entry.to_dict()

    result_payload = {
        'project_id': project['id'],
        'project_title': project['title'],
        'pass_id': target_pass['pass_id'],
        'snapshot_id': snap_id,
        'current_filename': cur_filename,
        'current_format': cur_format,
        'current_sha256': cur_sha,
        'current_byte_size': len(cur_bytes),
        'provisional': bool(details.get('provisional', False)),
        'confirmed': bool(details.get('confirmed', False)),
        'replayed': replayed,
        **reconciled,
        'entry': entry_dict,
    }
    if checkpoint is not None:
        return checkpoint.apply_proofread_reconciliation_bounds(result_payload)
    return result_payload


def reconcile_proofread_pass(
    lib,
    project_id: str,
    *,
    draft_path: Path | str,
    pass_id: str | None = None,
    agent_name: str | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Compare snapshot, proposed edits, and current draft text and append a reconciled summary."""
    from .agent_checkpoint import resolve_agent_cli_checkpoint

    cleaned_pid = _clean_id(project_id, 'project')
    cleaned_producer = validate_producer(producer)
    cleaned_pass_id = validate_identifier(pass_id, 'proofread pass') if pass_id is not None else None

    checkpoint = resolve_agent_cli_checkpoint(
        lib,
        project_id=cleaned_pid,
        agent_name=agent_name,
        command_name='reconcile-proofread',
    )
    if checkpoint is not None:
        checkpoint.enforce_project_policy('reconcile-proofread')
        actor = checkpoint.actor
    else:
        actor = Actor.user()

    pre_project = preflight_project_activity(
        lib,
        cleaned_pid,
        actor=actor,
        producer=cleaned_producer,
        require_enabled=True,
    )
    assert pre_project is not None

    cur_bytes, _, _, cur_format, _, cur_filename = read_draft_source_file(draft_path)
    return reconcile_proofread_pass_bytes(
        lib,
        cleaned_pid,
        raw_bytes=cur_bytes,
        draft_format=cur_format,
        filename=cur_filename,
        pass_id=cleaned_pass_id,
        agent_name=agent_name,
        producer=cleaned_producer,
    )


def confirm_proofread_decisions(
    lib,
    project_id: str,
    *,
    pass_id: str,
    decisions: dict[str, str],
    note: str = '',
    producer: str = 'reading_room',
    checked_draft_sha256: str | None = None,
    request_id: str | None = None,
    require_matching_reconciliation_sha256: bool = False,
) -> dict[str, Any]:
    """Record explicit author confirmation for ambiguous or provisional proofreading outcomes."""
    cleaned_pid = _clean_id(project_id, 'project')
    cleaned_pass_id = validate_identifier(pass_id, 'proofread pass')
    cleaned_producer = validate_producer(producer)
    cleaned_note = validate_multiline(note, 'Editorial decision note', maximum=MAX_NOTE, required=False)
    cleaned_draft_sha256 = (
        validate_hex64(checked_draft_sha256.strip().lower(), 'Checked draft SHA-256')
        if checked_draft_sha256 is not None and str(checked_draft_sha256).strip()
        else None
    )
    cleaned_req_id: str | None = None
    if request_id is not None and str(request_id).strip():
        cleaned_req_id = validate_identifier(str(request_id).strip(), 'request')
    if not isinstance(decisions, dict) or not decisions:
        raise ValueError('Provide one or more edit_id -> classification decisions to confirm.')

    allowed_confirmations = frozenset({'adopted', 'rejected', 'rewritten'})
    normalized_decisions: dict[str, str] = {}
    for raw_eid, raw_cls in decisions.items():
        eid = validate_identifier(raw_eid, 'edit')
        if not isinstance(raw_cls, str) or raw_cls.strip().lower() not in allowed_confirmations:
            raise ValueError(
                f"Confirmed classification for {eid!r} must be one of: adopted, rejected, rewritten."
            )
        normalized_decisions[eid] = raw_cls.strip().lower()

    entry_id = (
        stable('wre_prconf', cleaned_pid, cleaned_req_id)
        if cleaned_req_id is not None
        else None
    )
    req_fp = (
        hashlib.sha256(
            json.dumps(
                {
                    'pass_id': cleaned_pass_id,
                    'decisions': normalized_decisions,
                    'note': cleaned_note,
                    'checked_draft_sha256': cleaned_draft_sha256 or '',
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(',', ':'),
            ).encode('utf-8')
        ).hexdigest()
        if cleaned_req_id is not None
        else None
    )

    author_actor = Actor.user()
    wr_store = work_record_store(lib)
    replayed = False
    with _work_records_writer(lib):
        from .usage_migration import recover_pending_migrations_if_needed_locked

        recover_pending_migrations_if_needed_locked(lib)
        if entry_id is not None:
            store = load_store(lib)
            raw_proj = _require_project(store, cleaned_pid)
            if raw_proj.get('work_record_pending_delete'):
                _flush_pending_delete_locked(lib, store, raw_proj, wr_store)
            elif not raw_proj.get('archived') and raw_proj.get('work_record_pending_event'):
                _flush_pending_governance_locked(lib, store, raw_proj, wr_store)
            if not raw_proj.get('archived'):
                _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_pid)
            existing = _find_committed_entry_locked(wr_store, cleaned_pid, entry_id)
            if existing is not None:
                ex_details = existing.get('details')
                if (
                    existing.get('entry_type') != 'editorial_decision'
                    or not isinstance(ex_details, dict)
                    or ex_details.get('decision_kind') != 'proofread_confirmation'
                    or ex_details.get('request_fingerprint') != req_fp
                ):
                    raise ValueError('That request_id was already used for a different editorial confirmation.')
                replayed = True
                project = _decorate_project(store, raw_proj)
                confirmed_count = int(ex_details.get('confirmed_count', len(normalized_decisions)))
                unresolved_count = int(ex_details.get('unresolved_count', 0))
                entry_dict = existing

        if not replayed:
            project = _preflight_project_activity_locked(
                lib,
                cleaned_pid,
                wr_store,
                require_enabled=True,
            )
            assert project is not None
            entries_snapshot = wr_store.entries(project['id'])
            passes = derive_proofreading_passes(entries_snapshot)
            target_pass = next((p for p in passes if p['pass_id'] == cleaned_pass_id), None)
            if target_pass is None:
                raise ValueError(f'Proofreading pass {cleaned_pass_id!r} was not found in this project work record.')
            if target_pass.get('incomplete_batch'):
                raise ValueError(
                    f'Proofreading pass {cleaned_pass_id!r} is incomplete due to an interrupted write and cannot be confirmed.'
                )
            edits_by_id = {e['edit_id']: e for e in target_pass['edits']}
            unknown = sorted(set(normalized_decisions.keys()) - set(edits_by_id.keys()))
            if unknown:
                raise ValueError(f"Unknown edit ID(s) for pass {cleaned_pass_id!r}: {', '.join(unknown)}.")

            prior_rec = target_pass.get('latest_reconciliation')
            live_rec_sha = (
                str(prior_rec.get('current_sha256') or '').strip().lower()
                if isinstance(prior_rec, dict)
                else ''
            )
            if require_matching_reconciliation_sha256:
                from .studio import DraftChangedError

                if cleaned_draft_sha256 is not None:
                    if live_rec_sha != cleaned_draft_sha256:
                        raise DraftChangedError(
                            'A newer draft reconciliation was recorded for this pass. '
                            'Reload Studio to review the latest reconciliation before confirming.'
                        )
                elif live_rec_sha:
                    raise DraftChangedError(
                        'A draft reconciliation was recorded for this pass while this confirmation form was open. '
                        'Reload Studio to review it before confirming.'
                    )

            bound_draft_sha256 = cleaned_draft_sha256 or ''
            if not bound_draft_sha256 and live_rec_sha:
                bound_draft_sha256 = live_rec_sha
            latest_psc = next(
                (
                    e
                    for e in reversed(entries_snapshot)
                    if e.entry_type == 'pre_submission_check'
                    and isinstance(e.details, dict)
                    and isinstance(e.details.get('draft_sha256'), str)
                    and e.details.get('draft_sha256')
                ),
                None,
            )
            if not bound_draft_sha256 and latest_psc is not None and isinstance(latest_psc.details, dict):
                bound_draft_sha256 = str(latest_psc.details['draft_sha256'])

            merged_outcomes: list[dict[str, Any]] = []
            counts: dict[str, int] = {cls: 0 for cls in PROOFREAD_CLASSIFICATIONS}
            for edit in target_pass['edits']:
                eid = edit['edit_id']
                if eid in normalized_decisions:
                    cls = normalized_decisions[eid]
                    confirmed = True
                    needs_conf = False
                    reason = 'author_confirmed'
                    edit_draft_sha = bound_draft_sha256
                else:
                    prior_edit_sha = str(edit.get('confirmed_draft_sha256') or '')
                    stale_from_different_draft = bool(
                        bound_draft_sha256 and prior_edit_sha and prior_edit_sha != bound_draft_sha256
                    )
                    cls = str(edit.get('classification') or 'pending')
                    if stale_from_different_draft:
                        confirmed = False
                        needs_conf = True
                        reason = 'draft_changed_since_confirmation'
                        edit_draft_sha = ''
                    else:
                        confirmed = bool(edit.get('confirmed', False))
                        needs_conf = (not confirmed) or (cls in ('ambiguous', 'pending', '')) or bool(
                            edit.get('needs_author_confirmation', False)
                        )
                        reason = str(edit.get('reason') or ('awaiting_reconciliation' if cls == 'pending' else ''))
                        edit_draft_sha = prior_edit_sha if confirmed else ''
                if cls in counts:
                    counts[cls] += 1
                out_item: dict[str, Any] = {
                    'edit_id': eid,
                    'category': edit['category'],
                    'classification': cls,
                    'reason': reason,
                    'needs_author_confirmation': needs_conf,
                    'provisional': needs_conf,
                    'observed_match_only': False if confirmed else (cls == 'adopted'),
                    'confirmed': confirmed,
                }
                if edit_draft_sha:
                    out_item['confirmed_draft_sha256'] = edit_draft_sha
                merged_outcomes.append(out_item)

            unresolved_count = sum(
                1
                for o in merged_outcomes
                if (not o['confirmed']) or o['classification'] in ('ambiguous', 'pending', '')
            )
            confirmed_count = len(normalized_decisions)
            details: dict[str, Any] = {
                'pass_id': cleaned_pass_id,
                'snapshot_id': target_pass.get('snapshot_id') or '',
                'decision_kind': 'proofread_confirmation',
                'total_edits': len(target_pass['edits']),
                'confirmed_count': confirmed_count,
                'adopted_count': counts['adopted'],
                'rejected_count': counts['rejected'],
                'rewritten_count': counts['rewritten'],
                'ambiguous_count': counts['ambiguous'],
                'unresolved_count': unresolved_count,
                'provisional': unresolved_count > 0,
                'confirmed': unresolved_count == 0,
                'outcomes': merged_outcomes,
            }
            if req_fp is not None:
                details['request_fingerprint'] = req_fp
            if isinstance(prior_rec, dict):
                if prior_rec.get('current_filename'):
                    details['current_filename'] = str(prior_rec['current_filename'])
                if prior_rec.get('current_format'):
                    details['current_format'] = str(prior_rec['current_format'])
                if prior_rec.get('entry_id'):
                    details['reconciled_entry_id'] = str(prior_rec['entry_id'])
            if bound_draft_sha256:
                details['current_sha256'] = bound_draft_sha256
            if not details.get('current_filename') and latest_psc is not None and isinstance(latest_psc.details, dict):
                if latest_psc.details.get('draft_filename'):
                    details['current_filename'] = str(latest_psc.details['draft_filename'])
                if not details.get('current_format') and latest_psc.details.get('draft_format'):
                    details['current_format'] = str(latest_psc.details['draft_format'])
            if cleaned_note:
                details['note'] = cleaned_note

            entry = wr_store.append(
                project['id'],
                actor=author_actor,
                entry_type='editorial_decision',
                category='author_work',
                attestation='system_recorded',
                producer=cleaned_producer,
                summary=_clip_line(
                    f'Confirmed author editorial decisions for pass {cleaned_pass_id} '
                    f'({confirmed_count} edit(s) confirmed; {unresolved_count} unresolved).'
                ),
                details=details,
                entry_id=entry_id,
            )
            entry_dict = entry.to_dict()

    return {
        'project_id': project['id'],
        'project_title': project['title'],
        'pass_id': cleaned_pass_id,
        'confirmed_count': confirmed_count,
        'unresolved_count': unresolved_count,
        'replayed': replayed,
        'entry': entry_dict,
    }
