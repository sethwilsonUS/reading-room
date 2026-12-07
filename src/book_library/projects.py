"""Private Course and Project records stored inside `.library`.

These durable research-organization records live in `<library_root>/.library/projects.json`,
separate from source books, derived indexes, and the public repository. They survive index
rebuilds and storage compaction, and are backed up as part of `.library`.

Glossary alignment:
- Course: a term-bound class with its own Project AI policy text and reading list
  (required/recommended expectations, not holdings claims).
- Project: a single piece of work, optionally belonging to a Course or standing alone,
  referenced by stable `project_id` from research-use events.
"""
from __future__ import annotations

import contextlib
import copy
import datetime as dt
import gzip
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any
import unicodedata
import zlib

from .ai_policy import (
    ACTIVITY_RULE_ENFORCEMENT_LABEL,
    ACTIVITY_RULE_ENFORCEMENT_NOTE,
    CITATION_STYLE_PLANNED_NOTE,
    DEFAULT_CITATION_STYLE,
    MAX_OVERRIDES_PER_PROJECT,
    MAX_OVERRIDE_REASON,
    MAX_SYLLABUS_AI_STATEMENT,
    PolicyConfigurationError,
    _ensure_valid_utf8,
    assert_ordinary_path,
    build_course_activity_rule_details,
    citation_style_label,
    new_override_record,
    read_strict_json_object,
    reject_json_constant,
    resolve_effective_project_policy,
    validate_activity_rules,
    validate_citation_style,
    validate_override_record,
    validate_restrictions,
)
from .storage import atomic_json, fsync_dir, now, stable, uid, writer
from .work_record import Actor, WorkRecordIntegrityError, WorkRecordStore, validate_producer
from .work_record.models import is_strict_int, validate_multiline

SCHEMA_VERSION = 1
STORE_FILENAME = 'projects.json'
LEGACY_SERIES_ARCHIVE_FILENAME = 'projects-series-archive.json'
REQUIREMENT_LEVELS = ('required', 'recommended')
FORMER_SERIES_NOTE_PREFIX = 'Formerly in series: '

MAX_TERM = 120
MAX_TITLE = 240
MAX_DESCRIPTION = 4_000
MAX_AI_POLICY = MAX_SYLLABUS_AI_STATEMENT
MAX_READING_TITLE = 400
MAX_READING_AUTHOR = 400
MAX_READING_EDITION = 200
MAX_READING_ISBN = 40
MAX_READINGS_PER_COURSE = 500

_ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,160}$')
_ISO_DATE_RE = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$')
_UNSET: Any = object()


class ProjectNotFoundError(KeyError):
    """Lookup error with a clean user-facing message for CLI and HTTP 404 handling."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else 'Item not found.'


def _clean_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f'Invalid {label} identifier.')
    return value


def _clean_line(value: Any, label: str, *, maximum: int, required: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text.')
    _ensure_valid_utf8(value, label)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f'{label} cannot contain control characters or line breaks.')
    cleaned = value.strip()
    if required and not cleaned:
        raise ValueError(f'{label} is required.')
    if len(cleaned) > maximum:
        raise ValueError(f'{label} must be at most {maximum:,} characters.')
    return cleaned


def _clean_multiline(value: Any, label: str, *, maximum: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text.')
    _ensure_valid_utf8(value, label)
    normalized = value.replace('\r\n', '\n').replace('\r', '\n')
    if any((ord(ch) < 32 and ch not in ('\n', '\t')) or ord(ch) == 127 for ch in normalized):
        raise ValueError(f'{label} cannot contain control characters.')
    cleaned = normalized.strip()
    if len(cleaned) > maximum:
        raise ValueError(f'{label} must be at most {maximum:,} characters.')
    return cleaned


def _validate_persisted_multiline(value: Any, label: str, *, maximum: int) -> str:
    """Validate a persisted bounded UTF-8 multiline string strictly on load."""
    try:
        return _clean_multiline(value, label, maximum=maximum)
    except ValueError as exc:
        raise PolicyConfigurationError(str(exc)) from None


def _resolve_course_syllabus_text(
    ai_policy: Any,
    syllabus_ai_statement: Any,
    *,
    default_if_unset: Any,
) -> Any:
    """Resolve Course `ai_policy` / `syllabus_ai_statement` aliases without silent drift."""
    has_policy = ai_policy is not _UNSET
    has_statement = syllabus_ai_statement is not _UNSET
    if not has_policy and not has_statement:
        return default_if_unset
    cleaned_policy = (
        _clean_multiline(ai_policy, 'Syllabus AI statement', maximum=MAX_AI_POLICY)
        if has_policy
        else None
    )
    cleaned_statement = (
        _clean_multiline(syllabus_ai_statement, 'Syllabus AI statement', maximum=MAX_AI_POLICY)
        if has_statement
        else None
    )
    if has_policy and has_statement and cleaned_policy != cleaned_statement:
        raise ValueError('Provide either ai_policy or syllabus_ai_statement, not both with different text.')
    return cleaned_statement if has_statement else cleaned_policy


def _clean_requirement(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Reading requirement must be 'required' or 'recommended'.")
    cleaned = value.strip().lower()
    if cleaned not in REQUIREMENT_LEVELS:
        raise ValueError("Reading requirement must be 'required' or 'recommended'.")
    return cleaned


def _clean_optional_date(value: Any, label: str = 'Retention date') -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f'{label} must be in YYYY-MM-DD format.')
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError(f'{label} cannot contain unpaired Unicode surrogate characters.') from None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f'{label} cannot contain control characters or line breaks.')
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _ISO_DATE_RE.fullmatch(cleaned):
        raise ValueError(f'{label} must be in YYYY-MM-DD format.')
    try:
        dt.date.fromisoformat(cleaned)
    except ValueError:
        raise ValueError(f'{label} must be a valid calendar date in YYYY-MM-DD format.') from None
    return cleaned


def _validate_reading_entry(
    raw: Any,
    *,
    existing_id: str | None = None,
    created_at: str | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError('Each reading list entry must be an object.')
    stamp = timestamp or now()
    return {
        'id': existing_id or uid('reading'),
        'title': _clean_line(raw.get('title', ''), 'Reading title', maximum=MAX_READING_TITLE, required=True),
        'author': _clean_line(raw.get('author', ''), 'Reading author', maximum=MAX_READING_AUTHOR),
        'edition': _clean_line(raw.get('edition', ''), 'Reading edition', maximum=MAX_READING_EDITION),
        'isbn': _clean_line(raw.get('isbn', ''), 'Reading ISBN', maximum=MAX_READING_ISBN),
        'requirement': _clean_requirement(raw.get('requirement', 'required')),
        'created_at': created_at or stamp,
        'updated_at': stamp,
    }


def _empty_store() -> dict[str, Any]:
    return {
        'schema_version': SCHEMA_VERSION,
        'courses': {},
        'projects': {},
        'updated_at': None,
    }


def _store_path(lib):
    return lib.state / STORE_FILENAME


def _validate_optional_str(record: dict[str, Any], field: str, label: str, *, allow_none: bool = False) -> None:
    if field not in record:
        return
    value = record[field]
    if allow_none and value is None:
        return
    if not isinstance(value, str):
        raise PolicyConfigurationError(f'{label} field {field!r} in private projects store must be text.')


def _validate_mapping(container: Any, key: str) -> dict[str, dict[str, Any]]:
    if key not in container:
        return {}
    section = container[key]
    if not isinstance(section, dict):
        raise PolicyConfigurationError(f'Private projects store section {key!r} must be a JSON object.')
    result: dict[str, dict[str, Any]] = {}
    for item_id, record in section.items():
        if not isinstance(item_id, str) or not isinstance(record, dict):
            raise PolicyConfigurationError(f'Private projects store section {key!r} contains an invalid record.')
        if record.get('id') != item_id or not isinstance(record.get('title'), str):
            raise PolicyConfigurationError(
                f'Private projects store section {key!r} record {item_id!r} is missing required fields.'
            )
        if 'archived' in record and not isinstance(record['archived'], bool):
            raise PolicyConfigurationError(
                f'Private projects store record {item_id!r} has a non-boolean archived flag.'
            )
        _validate_optional_str(record, 'archived_at', f'Record {item_id!r}', allow_none=True)
        _validate_optional_str(record, 'created_at', f'Record {item_id!r}', allow_none=True)
        _validate_optional_str(record, 'updated_at', f'Record {item_id!r}', allow_none=True)
        cleaned_retain: Any = _UNSET
        cleaned_course_statement: Any = _UNSET
        if key == 'courses':
            if not isinstance(record.get('term'), str):
                raise PolicyConfigurationError(
                    f'Course {item_id!r} in private projects store is missing a valid term.'
                )
            if 'ai_policy' in record:
                _validate_optional_str(record, 'ai_policy', f'Course {item_id!r}')
                cleaned_policy_val = _validate_persisted_multiline(
                    record['ai_policy'],
                    f'Course {item_id!r} syllabus AI statement',
                    maximum=MAX_AI_POLICY,
                )
            else:
                cleaned_policy_val = None
            if 'syllabus_ai_statement' in record:
                _validate_optional_str(record, 'syllabus_ai_statement', f'Course {item_id!r}')
                cleaned_stmt_val = _validate_persisted_multiline(
                    record['syllabus_ai_statement'],
                    f'Course {item_id!r} syllabus AI statement',
                    maximum=MAX_AI_POLICY,
                )
                if cleaned_policy_val is not None and cleaned_policy_val != cleaned_stmt_val:
                    raise PolicyConfigurationError(
                        f'Course {item_id!r} in private projects store has conflicting ai_policy and syllabus_ai_statement values.'
                    )
                if cleaned_policy_val is None:
                    cleaned_course_statement = cleaned_stmt_val
            if 'ai_policy_restrictions' in record:
                try:
                    validate_restrictions(record['ai_policy_restrictions'])
                except ValueError as exc:
                    raise PolicyConfigurationError(str(exc)) from None
            if 'ai_activity_rules' in record:
                try:
                    validate_activity_rules(record['ai_activity_rules'], scope='course', allow_none=False)
                except ValueError as exc:
                    raise PolicyConfigurationError(str(exc)) from None
            if 'citation_style' in record:
                try:
                    validate_citation_style(record['citation_style'], allow_none=False)
                except ValueError as exc:
                    raise PolicyConfigurationError(str(exc)) from None
            if 'retain_until' in record:
                try:
                    cleaned_retain = _clean_optional_date(record['retain_until'], f'Course {item_id!r} retain_until')
                except ValueError as exc:
                    raise PolicyConfigurationError(str(exc)) from None
        elif key == 'series':
            _validate_optional_str(record, 'description', f'Series {item_id!r}')
            if 'work_record_enabled' in record and not isinstance(record['work_record_enabled'], bool):
                raise PolicyConfigurationError(
                    f'Series {item_id!r} in private projects store has a non-boolean work_record_enabled flag.'
                )
        elif key == 'projects':
            _validate_optional_str(record, 'description', f'Project {item_id!r}')
            if 'ai_policy' in record:
                _validate_optional_str(record, 'ai_policy', f'Project {item_id!r}')
                _validate_persisted_multiline(
                    record['ai_policy'],
                    f'Project {item_id!r} AI policy',
                    maximum=MAX_AI_POLICY,
                )
            _validate_optional_str(record, 'course_id', f'Project {item_id!r}', allow_none=True)
            _validate_optional_str(record, 'series_id', f'Project {item_id!r}', allow_none=True)
            if 'ai_policy_restrictions' in record:
                try:
                    validate_restrictions(record['ai_policy_restrictions'])
                except ValueError as exc:
                    raise PolicyConfigurationError(str(exc)) from None
            if 'ai_activity_rules' in record:
                try:
                    validate_activity_rules(record['ai_activity_rules'], scope='project', allow_none=False)
                except ValueError as exc:
                    raise PolicyConfigurationError(str(exc)) from None
            if 'citation_style' in record and record['citation_style'] is not None:
                try:
                    validate_citation_style(record['citation_style'], allow_none=False)
                except ValueError as exc:
                    raise PolicyConfigurationError(str(exc)) from None
            if 'ai_policy_overrides' in record:
                raw_overrides = record['ai_policy_overrides']
                if not isinstance(raw_overrides, list) or len(raw_overrides) > MAX_OVERRIDES_PER_PROJECT:
                    raise PolicyConfigurationError(
                        f'Project {item_id!r} in private projects store has invalid ai_policy_overrides.'
                    )
                for item in raw_overrides:
                    try:
                        validate_override_record(item)
                    except PolicyConfigurationError:
                        raise
                    except ValueError as exc:
                        raise PolicyConfigurationError(str(exc)) from None
            if 'retain_until' in record:
                try:
                    cleaned_retain = _clean_optional_date(record['retain_until'], f'Project {item_id!r} retain_until')
                except ValueError as exc:
                    raise PolicyConfigurationError(str(exc)) from None
            if 'work_record_enabled' in record and record['work_record_enabled'] is not None and not isinstance(record['work_record_enabled'], bool):
                raise PolicyConfigurationError(
                    f'Project {item_id!r} in private projects store has an invalid work_record_enabled flag.'
                )
            if 'submitted' in record and record['submitted'] is not None and not isinstance(record['submitted'], bool):
                raise PolicyConfigurationError(
                    f'Project {item_id!r} in private projects store has an invalid submitted flag.'
                )
            for opt_str_key in ('submitted_at', 'latest_submission_id'):
                if opt_str_key in record and record[opt_str_key] is not None and not isinstance(record[opt_str_key], str):
                    raise PolicyConfigurationError(
                        f'Project {item_id!r} in private projects store has an invalid {opt_str_key}.'
                    )
            if (
                'include_assistive_technology_disclosure' in record
                and not isinstance(record['include_assistive_technology_disclosure'], bool)
            ):
                raise PolicyConfigurationError(
                    f'Project {item_id!r} in private projects store has an invalid include_assistive_technology_disclosure flag.'
                )
            if 'work_record_generation' in record:
                raw_gen = record['work_record_generation']
                if isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or raw_gen < 0:
                    raise PolicyConfigurationError(
                        f'Project {item_id!r} in private projects store has an invalid work_record_generation.'
                    )
            if 'work_record_pending_delete' in record and record['work_record_pending_delete'] is not None:
                pending_del = record['work_record_pending_delete']
                target_gen = pending_del.get('target_generation') if isinstance(pending_del, dict) else None
                expected_chain = pending_del.get('expected_chain') if isinstance(pending_del, dict) else None
                chain_valid = expected_chain is None
                if isinstance(expected_chain, dict):
                    first_sha = expected_chain.get('first_line_sha256')
                    log_size = expected_chain.get('log_byte_size')
                    pending_first_sha = expected_chain.get('pending_first_line_sha256')
                    file_hashes = expected_chain.get('file_hashes')
                    chain_valid = (
                        (first_sha is None or (isinstance(first_sha, str) and bool(re.fullmatch(r'[0-9a-f]{64}', first_sha))))
                        and (log_size is None or (not isinstance(log_size, bool) and isinstance(log_size, int) and log_size >= 0))
                        and (
                            pending_first_sha is None
                            or (isinstance(pending_first_sha, str) and bool(re.fullmatch(r'[0-9a-f]{64}', pending_first_sha)))
                        )
                        and isinstance(file_hashes, dict)
                        and all(
                            isinstance(k, str)
                            and k in ('entries.jsonl', 'head.json', 'pending.json')
                            and isinstance(v, str)
                            and bool(re.fullmatch(r'[0-9a-f]{64}', v))
                            for k, v in file_hashes.items()
                        )
                    )
                if (
                    not isinstance(pending_del, dict)
                    or isinstance(target_gen, bool)
                    or not isinstance(target_gen, int)
                    or target_gen < 1
                    or not chain_valid
                ):
                    raise PolicyConfigurationError(
                        f'Project {item_id!r} in private projects store has an invalid work_record_pending_delete.'
                    )
            if 'work_record_pending_event' in record and record['work_record_pending_event'] is not None:
                pending_ev = record['work_record_pending_event']
                target_updates = pending_ev.get('target_updates') if isinstance(pending_ev, dict) else None
                if (
                    not isinstance(pending_ev, dict)
                    or not isinstance(pending_ev.get('entry_id'), str)
                    or not isinstance(pending_ev.get('entry_type'), str)
                    or not isinstance(pending_ev.get('summary'), str)
                    or not isinstance(pending_ev.get('producer'), str)
                    or not isinstance(pending_ev.get('details'), dict)
                    or (target_updates is not None and not isinstance(target_updates, dict))
                    or (
                        'category' in pending_ev
                        and pending_ev['category'] is not None
                        and not isinstance(pending_ev['category'], str)
                    )
                    or (
                        'attestation' in pending_ev
                        and pending_ev['attestation'] is not None
                        and not isinstance(pending_ev['attestation'], str)
                    )
                ):
                    raise PolicyConfigurationError(
                        f'Project {item_id!r} in private projects store has an invalid work_record_pending_event.'
                    )
                if 'actor' in pending_ev and pending_ev['actor'] is not None:
                    try:
                        Actor.from_dict(pending_ev['actor'])
                    except ValueError as exc:
                        raise PolicyConfigurationError(str(exc)) from None
                if isinstance(target_updates, dict) and 'ai_policy_overrides' in target_updates:
                    staged_overrides = target_updates['ai_policy_overrides']
                    if not isinstance(staged_overrides, list) or len(staged_overrides) > MAX_OVERRIDES_PER_PROJECT:
                        raise PolicyConfigurationError(
                            f'Project {item_id!r} in private projects store has invalid pending ai_policy_overrides.'
                        )
                    for staged_item in staged_overrides:
                        try:
                            validate_override_record(staged_item)
                        except PolicyConfigurationError:
                            raise
                        except ValueError as exc:
                            raise PolicyConfigurationError(str(exc)) from None
                if isinstance(target_updates, dict) and 'ai_activity_rules' in target_updates:
                    try:
                        validate_activity_rules(
                            target_updates['ai_activity_rules'],
                            scope='project',
                            allow_none=False,
                        )
                    except ValueError as exc:
                        raise PolicyConfigurationError(str(exc)) from None
                if isinstance(target_updates, dict) and 'citation_style' in target_updates:
                    staged_style = target_updates['citation_style']
                    if staged_style is not None:
                        try:
                            validate_citation_style(staged_style, allow_none=False)
                        except ValueError as exc:
                            raise PolicyConfigurationError(str(exc)) from None
                if isinstance(target_updates, dict) and 'ai_policy' in target_updates:
                    _validate_persisted_multiline(
                        target_updates['ai_policy'],
                        f'Project {item_id!r} pending AI policy',
                        maximum=MAX_AI_POLICY,
                    )
            if record.get('course_id') and record.get('series_id'):
                raise PolicyConfigurationError(
                    f'Project {item_id!r} in private projects store cannot reference both a course and a series.'
                )
        copied = copy.deepcopy(record)
        if cleaned_retain is not _UNSET:
            copied['retain_until'] = cleaned_retain
        if cleaned_course_statement is not _UNSET:
            copied['ai_policy'] = cleaned_course_statement
        result[item_id] = copied
    return result


def validate_store_data(raw: Any) -> dict[str, Any]:
    """Validate a parsed private projects store object in memory."""
    if not isinstance(raw, dict):
        raise PolicyConfigurationError('The private projects store must be a JSON object.')
    if 'schema_version' in raw:
        schema_version = raw['schema_version']
        if not is_strict_int(schema_version) or schema_version != SCHEMA_VERSION:
            raise PolicyConfigurationError(
                f'Unsupported schema_version in private projects store: {schema_version!r}.'
            )
    courses = _validate_mapping(raw, 'courses')
    for course in courses.values():
        readings = course['reading_list'] if 'reading_list' in course else []
        if not isinstance(readings, list):
            raise PolicyConfigurationError(
                'Course reading_list in private projects store must contain valid reading objects.'
            )
        for entry in readings:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get('id'), str)
                or not isinstance(entry.get('title'), str)
            ):
                raise PolicyConfigurationError(
                    'Course reading_list in private projects store must contain valid reading objects.'
                )
            for field in ('author', 'edition', 'isbn'):
                _validate_optional_str(entry, field, f"Reading {entry['id']!r}")
            if 'requirement' in entry:
                if not isinstance(entry['requirement'], str) or entry['requirement'] not in REQUIREMENT_LEVELS:
                    raise PolicyConfigurationError(
                        f"Reading {entry['id']!r} in private projects store has an invalid requirement."
                    )
    has_series_section = 'series' in raw
    series = _validate_mapping(raw, 'series') if has_series_section else {}
    projects_map = _validate_mapping(raw, 'projects')
    for project_id, project in projects_map.items():
        course_id = project.get('course_id')
        if course_id and course_id not in courses:
            raise PolicyConfigurationError(
                f'Project {project_id!r} references missing course {course_id!r} in private projects store.'
            )
        series_id = project.get('series_id')
        if series_id and series_id not in series:
            raise PolicyConfigurationError(
                f'Project {project_id!r} references missing series {series_id!r} in private projects store.'
            )
    validated: dict[str, Any] = {
        'schema_version': raw.get('schema_version', SCHEMA_VERSION),
        'courses': courses,
        'projects': projects_map,
        'updated_at': raw.get('updated_at'),
    }
    if has_series_section:
        validated['series'] = series
    return validated


def _format_former_series_note(series_title: Any, *, fallback: str) -> str:
    raw = series_title if isinstance(series_title, str) else ''
    cleaned_chars = ''.join(
        ' ' if (ord(ch) < 32 or ord(ch) == 127) else ch
        for ch in raw
    )
    compact = ' '.join(cleaned_chars.split())
    if not compact:
        compact = fallback
    return f'{FORMER_SERIES_NOTE_PREFIX}{compact}'


def _append_former_series_note(description: Any, note: str) -> str:
    existing = description.strip() if isinstance(description, str) else ''
    if not existing:
        return note
    if any(line.strip() == note for line in existing.splitlines()):
        return existing
    return f'{existing}\n\n{note}'


def _store_has_legacy_series(store: dict[str, Any]) -> bool:
    if 'series' in store:
        return True
    return any(
        isinstance(project, dict) and 'series_id' in project
        for project in store.get('projects', {}).values()
    )


def _atomic_private_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON with explicit 0o600 permissions, file fsync, and parent dir fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    raw_fd: int | None = fd
    try:
        os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, 'w', encoding='utf-8')
        raw_fd = None
        with handle:
            json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        fsync_dir(path.parent)
    finally:
        if raw_fd is not None:
            os.close(raw_fd)
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _extract_legacy_project_series(
    store: dict[str, Any],
) -> tuple[dict[str, str], dict[str, str | None]]:
    """Capture committed and pending legacy project_id -> series_id ownership before Series fields are stripped.

    Returns ``(committed_project_series, pending_project_series)`` where
    ``committed_project_series`` records each project's currently committed
    ``series_id`` and ``pending_project_series`` records any staged
    ``work_record_pending_event`` parent change (a destination ``series_id`` or
    ``None`` when moving out of a Series to standalone or a Course).
    """
    committed: dict[str, str] = {}
    pending: dict[str, str | None] = {}
    projects = store.get('projects')
    if not isinstance(projects, dict):
        return committed, pending
    for pid, proj in projects.items():
        if not isinstance(pid, str) or not pid or not isinstance(proj, dict):
            continue
        orig_sid = proj.get('series_id')
        has_orig_sid = isinstance(orig_sid, str) and bool(orig_sid)
        if has_orig_sid:
            committed[pid] = orig_sid

        pending_ev = proj.get('work_record_pending_event')
        target_updates = (
            pending_ev.get('target_updates')
            if isinstance(pending_ev, dict) and isinstance(pending_ev.get('target_updates'), dict)
            else None
        )
        if target_updates is None:
            continue
        target_course_id = (
            target_updates['course_id']
            if 'course_id' in target_updates
            else proj.get('course_id')
        )
        if 'series_id' in target_updates:
            raw_target_sid = target_updates['series_id']
            target_sid = raw_target_sid if isinstance(raw_target_sid, str) and raw_target_sid else None
        elif target_course_id:
            target_sid = None
        else:
            target_sid = orig_sid if has_orig_sid else None

        if target_sid != (orig_sid if has_orig_sid else None):
            pending[pid] = target_sid
    return committed, pending


def _archive_legacy_series_records(
    lib,
    series_map: Any,
    *,
    stamp: str,
    project_series: dict[str, str] | None = None,
    pending_project_series: dict[str, str | None] | None = None,
) -> str | None:
    """Append-only, no-clobber private archive of legacy Series records and project ownership inside `.library/`."""
    clean_series = copy.deepcopy(series_map) if isinstance(series_map, dict) else {}
    clean_project_series = {
        pid: sid
        for pid, sid in (project_series or {}).items()
        if isinstance(pid, str) and pid and isinstance(sid, str) and sid
    }
    clean_pending_project_series: dict[str, str | None] = {
        pid: (sid if isinstance(sid, str) and sid else None)
        for pid, sid in (pending_project_series or {}).items()
        if isinstance(pid, str) and pid and (sid is None or (isinstance(sid, str) and bool(sid)))
    }
    if not clean_series and not clean_project_series and not clean_pending_project_series:
        return None
    assert_ordinary_path(lib.state, 'Library state directory', expect_dir=True)
    archive_path = lib.state / LEGACY_SERIES_ARCHIVE_FILENAME
    existing = read_strict_json_object(archive_path, 'Legacy series archive')
    snapshots: list[dict[str, Any]]
    if existing is None:
        snapshots = []
    else:
        raw_snapshots = existing.get('snapshots')
        if not isinstance(raw_snapshots, list) or not all(isinstance(item, dict) for item in raw_snapshots):
            raise PolicyConfigurationError(
                'Legacy series archive in private library state is invalid; repair before migrating Series records.'
            )
        snapshots = copy.deepcopy(raw_snapshots)
        if any(
            snap.get('series') == clean_series
            and (snap.get('project_series') if isinstance(snap.get('project_series'), dict) else {})
            == clean_project_series
            and (
                snap.get('pending_project_series')
                if isinstance(snap.get('pending_project_series'), dict)
                else {}
            )
            == clean_pending_project_series
            for snap in snapshots
        ):
            return LEGACY_SERIES_ARCHIVE_FILENAME
    snapshot: dict[str, Any] = {
        'archived_at': stamp,
        'series': clean_series,
    }
    if clean_project_series:
        snapshot['project_series'] = clean_project_series
    if clean_pending_project_series:
        snapshot['pending_project_series'] = clean_pending_project_series
    snapshots.append(snapshot)
    _atomic_private_json(
        archive_path,
        {
            'schema_version': SCHEMA_VERSION,
            'snapshots': snapshots,
        },
    )
    return LEGACY_SERIES_ARCHIVE_FILENAME


def _load_legacy_series_archive(
    lib,
) -> tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, str | None]]:
    """Read archived Series records and committed/pending project->series ownership from `.library/` (read-only)."""
    if not assert_ordinary_path(lib.state, 'Library state directory', expect_dir=True):
        return {}, {}, {}
    archive_path = lib.state / LEGACY_SERIES_ARCHIVE_FILENAME
    existing = read_strict_json_object(archive_path, 'Legacy series archive')
    if existing is None:
        return {}, {}, {}
    raw_snapshots = existing.get('snapshots')
    if not isinstance(raw_snapshots, list) or not all(isinstance(item, dict) for item in raw_snapshots):
        raise PolicyConfigurationError(
            'Legacy series archive in private library state is invalid; repair before migrating Series records.'
        )
    archived_series: dict[str, dict[str, Any]] = {}
    archived_project_series: dict[str, str] = {}
    archived_pending_project_series: dict[str, str | None] = {}
    for snap in raw_snapshots:
        raw_s = snap.get('series')
        if isinstance(raw_s, dict):
            for sid, srec in raw_s.items():
                if isinstance(sid, str) and sid and isinstance(srec, dict):
                    archived_series[sid] = copy.deepcopy(srec)
        raw_ps = snap.get('project_series')
        raw_pps = snap.get('pending_project_series')
        if isinstance(raw_ps, dict):
            for pid, sid in raw_ps.items():
                if isinstance(pid, str) and pid and isinstance(sid, str) and sid:
                    archived_project_series[pid] = sid
                    if not (isinstance(raw_pps, dict) and pid in raw_pps):
                        archived_pending_project_series.pop(pid, None)
        if isinstance(raw_pps, dict):
            for pid, psid in raw_pps.items():
                if isinstance(pid, str) and pid and (psid is None or (isinstance(psid, str) and bool(psid))):
                    archived_pending_project_series[pid] = psid
    return archived_series, archived_project_series, archived_pending_project_series


def _migrate_series_store_in_memory(
    store: dict[str, Any],
    *,
    stamp: str | None = None,
) -> dict[str, Any]:
    """Detach legacy Series records in memory (idempotent, append-only).

    Each project referencing a Series becomes standalone, preserves its
    effective work-record setting explicitly (including settings inherited
    from the Series and staged pending governance transitions), and gains a
    visible "Formerly in series: <title>" note. Never touches work-record
    files on disk.
    """
    had_series_section = 'series' in store
    raw_series = store.get('series')
    series_map = raw_series if isinstance(raw_series, dict) else {}
    migrated_projects: list[dict[str, Any]] = []
    changed = had_series_section

    for project_id, project in store.get('projects', {}).items():
        if not isinstance(project, dict):
            continue

        orig_course_id = project.get('course_id')
        orig_series_id = project.get('series_id')
        has_orig_series = isinstance(orig_series_id, str) and bool(orig_series_id)
        orig_explicit = project.get('work_record_enabled')
        orig_desc = project.get('description', '')

        pending_ev = project.get('work_record_pending_event')
        pending_entry_type = pending_ev.get('entry_type') if isinstance(pending_ev, dict) else None
        pending_details = (
            pending_ev.get('details')
            if isinstance(pending_ev, dict) and isinstance(pending_ev.get('details'), dict)
            else {}
        )
        target_updates = (
            pending_ev.get('target_updates')
            if isinstance(pending_ev, dict) and isinstance(pending_ev.get('target_updates'), dict)
            else None
        )
        pending_had_series_key = target_updates is not None and 'series_id' in target_updates
        target_course_id = (
            target_updates['course_id']
            if target_updates is not None and 'course_id' in target_updates
            else orig_course_id
        )
        target_series_id = (
            target_updates['series_id']
            if target_updates is not None and 'series_id' in target_updates
            else (None if target_course_id else orig_series_id)
        )
        has_target_series = isinstance(target_series_id, str) and bool(target_series_id)
        target_explicit = (
            target_updates['work_record_enabled']
            if target_updates is not None and 'work_record_enabled' in target_updates
            else orig_explicit
        )

        # 1. Translate staged pending governance transitions against pre-migration series_map.
        if target_updates is not None and (has_orig_series or has_target_series or pending_had_series_key):
            if pending_had_series_key:
                target_updates.pop('series_id', None)
                changed = True

            if has_orig_series or has_target_series:
                changed = True
                if target_course_id and target_explicit is None:
                    # Moving into (or staying in) a Course with no explicit override keeps course_default (None).
                    target_updates['work_record_enabled'] = None
                elif target_explicit is True or target_explicit is False:
                    target_updates['work_record_enabled'] = target_explicit
                elif pending_entry_type == 'work_record_disabled' or pending_details.get('enabled') is False:
                    # A staged pause or reset-to-standalone-default event explicitly targets recording OFF.
                    target_updates['work_record_enabled'] = False
                elif has_target_series:
                    target_series_rec = series_map.get(target_series_id)
                    target_updates['work_record_enabled'] = (
                        bool(target_series_rec.get('work_record_enabled', False))
                        if isinstance(target_series_rec, dict)
                        else False
                    )
                else:
                    # Moving to standalone with no explicit override resolves to standalone default (False).
                    target_updates['work_record_enabled'] = False

                if has_target_series:
                    t_srec = series_map.get(target_series_id)
                    t_title_raw = t_srec.get('title') if isinstance(t_srec, dict) else ''
                    target_note = _format_former_series_note(t_title_raw, fallback=target_series_id)
                    base_target_desc = (
                        target_updates['description']
                        if 'description' in target_updates
                        else orig_desc
                    )
                    target_updates['description'] = _append_former_series_note(base_target_desc, target_note)
                    if not has_orig_series:
                        migrated_projects.append({
                            'project_id': project_id,
                            'title': str(project.get('title') or ''),
                            'former_series_id': target_series_id,
                            'former_series_title': target_note.removeprefix(FORMER_SERIES_NOTE_PREFIX),
                            'work_record_enabled': bool(target_updates['work_record_enabled']),
                            'note': target_note,
                            'pending_transition': True,
                        })
                elif has_orig_series and 'description' in target_updates:
                    orig_srec = series_map.get(orig_series_id)
                    orig_title_raw = orig_srec.get('title') if isinstance(orig_srec, dict) else ''
                    orig_note = _format_former_series_note(orig_title_raw, fallback=orig_series_id)
                    target_updates['description'] = _append_former_series_note(
                        target_updates['description'],
                        orig_note,
                    )

        # 2. Detach legacy series_id on the base project record itself.
        if 'series_id' not in project:
            continue
        changed = True
        raw_series_id = project.pop('series_id', None)
        if not (isinstance(raw_series_id, str) and raw_series_id):
            continue
        series_rec = series_map.get(raw_series_id)
        series_title_raw = series_rec.get('title') if isinstance(series_rec, dict) else ''
        note = _format_former_series_note(series_title_raw, fallback=raw_series_id)
        series_title_clean = note.removeprefix(FORMER_SERIES_NOTE_PREFIX)

        if orig_explicit is True or orig_explicit is False:
            effective_wr = orig_explicit
        else:
            effective_wr = (
                bool(series_rec.get('work_record_enabled', False))
                if isinstance(series_rec, dict)
                else False
            )
        project['work_record_enabled'] = effective_wr
        project['course_id'] = orig_course_id or None
        project['description'] = _append_former_series_note(orig_desc, note)
        if stamp is not None:
            project['updated_at'] = stamp
        migrated_projects.append({
            'project_id': project_id,
            'title': str(project.get('title') or ''),
            'former_series_id': raw_series_id,
            'former_series_title': series_title_clean,
            'work_record_enabled': effective_wr,
            'note': note,
        })

    store.pop('series', None)
    migrated_projects.sort(key=lambda item: (item['title'].casefold(), item['project_id']))
    return {
        'changed': changed,
        'series_removed': len(series_map),
        'projects_migrated': len(migrated_projects),
        'migrated_projects': migrated_projects,
    }


def load_store(lib) -> dict[str, Any]:
    """Read and validate the private projects store without creating files on disk."""
    assert_ordinary_path(lib.state, 'Library state directory', expect_dir=True)
    raw = read_strict_json_object(_store_path(lib), 'The private projects store')
    if raw is None:
        return _empty_store()
    return validate_store_data(raw)


def _save_store(
    lib,
    store: dict[str, Any],
    *,
    pre_detached_project_series: dict[str, str] | None = None,
    pre_detached_pending_project_series: dict[str, str | None] | None = None,
) -> None:
    stamp = now()
    proj_series, pending_proj_series = _extract_legacy_project_series(store)
    if pre_detached_project_series:
        for pid, sid in pre_detached_project_series.items():
            proj_series.setdefault(pid, sid)
    if pre_detached_pending_project_series:
        for pid, sid in pre_detached_pending_project_series.items():
            pending_proj_series.setdefault(pid, sid)
    if _store_has_legacy_series(store) or proj_series or pending_proj_series:
        _archive_legacy_series_records(
            lib,
            store.get('series'),
            stamp=stamp,
            project_series=proj_series,
            pending_project_series=pending_proj_series,
        )
        _migrate_series_store_in_memory(store, stamp=stamp)
    store.pop('series', None)
    store['schema_version'] = SCHEMA_VERSION
    store['updated_at'] = stamp
    atomic_json(_store_path(lib), store)


def migrate_series_store(lib) -> dict[str, Any]:
    """Idempotently migrate legacy Series records in `.library/projects.json` to standalone projects.

    Leaves empty or already-migrated libraries untouched on disk, archives any
    non-empty legacy Series records privately inside `.library/` before removing
    `series` from `projects.json`, preserves each migrated project's effective
    work-record setting explicitly (including staged pending transitions),
    never touches work-record files or hash chains on disk, and appends a
    visible "Formerly in series: <title>" note.
    """
    assert_ordinary_path(lib.state, 'Library state directory', expect_dir=True)
    pre_raw = read_strict_json_object(_store_path(lib), 'The private projects store')
    if pre_raw is None:
        return {
            'migrated': False,
            'store_existed': False,
            'series_removed': 0,
            'projects_migrated': 0,
            'migrated_projects': [],
            'archive_filename': None,
        }
    pre_store = validate_store_data(pre_raw)
    if not _store_has_legacy_series(pre_store):
        return {
            'migrated': False,
            'store_existed': True,
            'series_removed': 0,
            'projects_migrated': 0,
            'migrated_projects': [],
            'archive_filename': None,
        }

    with _projects_writer(lib):
        raw = read_strict_json_object(_store_path(lib), 'The private projects store')
        if raw is None:
            return {
                'migrated': False,
                'store_existed': False,
                'series_removed': 0,
                'projects_migrated': 0,
                'migrated_projects': [],
                'archive_filename': None,
            }
        store = validate_store_data(raw)
        if not _store_has_legacy_series(store):
            return {
                'migrated': False,
                'store_existed': True,
                'series_removed': 0,
                'projects_migrated': 0,
                'migrated_projects': [],
                'archive_filename': None,
            }

        stamp = now()
        committed_proj_series, pending_proj_series = _extract_legacy_project_series(store)
        archive_filename = _archive_legacy_series_records(
            lib,
            store.get('series'),
            stamp=stamp,
            project_series=committed_proj_series,
            pending_project_series=pending_proj_series,
        )
        summary = _migrate_series_store_in_memory(store, stamp=stamp)
        _save_store(lib, store)
        return {
            'migrated': bool(summary['changed']),
            'store_existed': True,
            'series_removed': summary['series_removed'],
            'projects_migrated': summary['projects_migrated'],
            'migrated_projects': summary['migrated_projects'],
            'archive_filename': archive_filename,
        }


@contextlib.contextmanager
def _projects_writer(lib):
    with writer(lib.state):
        from .usage_migration import recover_pending_migrations_if_needed_locked
        recover_pending_migrations_if_needed_locked(lib)
        yield


def _project_counts(store: dict[str, Any], field: str, parent_id: str) -> tuple[int, int]:
    active = 0
    archived = 0
    for project in store['projects'].values():
        if project.get(field) == parent_id:
            if project.get('archived'):
                archived += 1
            else:
                active += 1
    return active, archived


def _decorate_course(store: dict[str, Any], course: dict[str, Any]) -> dict[str, Any]:
    item = copy.deepcopy(course)
    statement = item.get('ai_policy')
    if not isinstance(statement, str):
        statement = ''
    item['ai_policy'] = statement
    item['syllabus_ai_statement'] = statement
    item['ai_policy_restrictions'] = validate_restrictions(
        item['ai_policy_restrictions'] if 'ai_policy_restrictions' in item else None,
        allow_none='ai_policy_restrictions' not in item,
    )
    activity_rules = validate_activity_rules(
        item['ai_activity_rules'] if 'ai_activity_rules' in item else None,
        scope='course',
        allow_none='ai_activity_rules' not in item,
    )
    item['ai_activity_rules'] = activity_rules
    item['ai_activity_rule_details'] = build_course_activity_rule_details(activity_rules)
    item['activity_rule_enforcement_label'] = ACTIVITY_RULE_ENFORCEMENT_LABEL
    item['activity_rule_enforcement_note'] = ACTIVITY_RULE_ENFORCEMENT_NOTE
    raw_style = item['citation_style'] if 'citation_style' in item else DEFAULT_CITATION_STYLE
    cleaned_style = validate_citation_style(raw_style, allow_none=False)
    assert cleaned_style is not None
    item['citation_style'] = cleaned_style
    item['citation_style_label'] = citation_style_label(cleaned_style)
    item['citation_style_note'] = CITATION_STYLE_PLANNED_NOTE
    item.setdefault('reading_list', [])
    item['retain_until'] = _clean_optional_date(item.get('retain_until'), 'Course retention date')
    item['archived'] = bool(item.get('archived', False))
    active_count, archived_count = _project_counts(store, 'course_id', item['id'])
    item['reading_count'] = len(item['reading_list'])
    item['project_count'] = active_count
    item['archived_project_count'] = archived_count
    return item


def _decorate_project(store: dict[str, Any], project: dict[str, Any]) -> dict[str, Any]:
    item = copy.deepcopy(project)
    item.pop('work_record_pending_event', None)
    item.pop('work_record_pending_delete', None)
    item.pop('work_record_generation', None)
    raw_series_id = item.pop('series_id', None)
    item.setdefault('description', '')
    item.setdefault('ai_policy', '')
    item['archived'] = bool(item.get('archived', False))
    course_id = item.get('course_id')
    parent_course: dict[str, Any] | None = None
    legacy_series_work_record: bool | None = None
    if course_id:
        course = store['courses'].get(course_id)
        parent_course = course
        item['parent_type'] = 'course'
        item['parent_id'] = course_id
        item['parent_title'] = course.get('title', '') if course else ''
        item['parent_term'] = course.get('term', '') if course else ''
        item['parent_archived'] = bool(course.get('archived', False)) if course else False
        item['course_ai_policy'] = course.get('ai_policy', '') if course else ''
        item['course_retain_until'] = (
            _clean_optional_date(course.get('retain_until'), 'Course retention date') if course else None
        )
    else:
        if isinstance(raw_series_id, str) and raw_series_id:
            series_map = store.get('series') if isinstance(store.get('series'), dict) else {}
            series_rec = series_map.get(raw_series_id)
            series_title = series_rec.get('title') if isinstance(series_rec, dict) else ''
            note = _format_former_series_note(series_title, fallback=raw_series_id)
            item['description'] = _append_former_series_note(item.get('description', ''), note)
            legacy_series_work_record = (
                bool(series_rec.get('work_record_enabled', False))
                if isinstance(series_rec, dict)
                else False
            )
        item['parent_type'] = None
        item['parent_id'] = None
        item['parent_title'] = ''
        item['parent_term'] = ''
        item['parent_archived'] = False
        item['course_ai_policy'] = ''
        item['course_retain_until'] = None
    resolved_policy = resolve_effective_project_policy(parent_course, item)
    item['syllabus_ai_statement'] = resolved_policy['syllabus_ai_statement']
    item['ai_policy_restrictions'] = resolved_policy['project_restrictions']
    item['course_ai_policy_restrictions'] = resolved_policy['course_restrictions']
    item['inherited_ai_policy_restrictions'] = resolved_policy['inherited_restrictions']
    item['effective_ai_policy_restrictions'] = resolved_policy['effective_restrictions']
    item['ai_policy_restriction_sources'] = resolved_policy['restriction_sources']
    item['ai_activity_rules'] = resolved_policy['project_activity_rules']
    item['course_ai_activity_rules'] = resolved_policy['course_activity_rules']
    item['inherited_ai_activity_rules'] = resolved_policy['inherited_activity_rules']
    item['effective_ai_activity_rules'] = resolved_policy['effective_activity_rules']
    item['ai_activity_rule_sources'] = resolved_policy['activity_rule_sources']
    item['ai_activity_rule_details'] = resolved_policy['activity_rule_details']
    item['activity_rules_blocked_by_forbid_all_ai'] = resolved_policy['activity_rules_blocked_by_forbid_all_ai']
    item['activity_rule_enforcement_label'] = resolved_policy['activity_rule_enforcement_label']
    item['activity_rule_enforcement_note'] = resolved_policy['activity_rule_enforcement_note']
    item['citation_style'] = (
        resolved_policy['project_citation_style']
        if course_id
        else resolved_policy['effective_citation_style']
    )
    item['course_citation_style'] = resolved_policy['course_citation_style']
    item['effective_citation_style'] = resolved_policy['effective_citation_style']
    item['effective_citation_style_label'] = resolved_policy['effective_citation_style_label']
    item['citation_style_source'] = resolved_policy['citation_style_source']
    item['citation_style_note'] = resolved_policy['citation_style_note']
    item['ai_policy_overrides'] = resolved_policy['all_overrides']
    item['active_ai_policy_overrides'] = resolved_policy['active_overrides']
    own_retain = _clean_optional_date(item.get('retain_until'), 'Project retention date')
    item['retain_until'] = own_retain
    if own_retain:
        item['effective_retain_until'] = own_retain
        item['retain_until_source'] = 'project'
    elif item['course_retain_until']:
        item['effective_retain_until'] = item['course_retain_until']
        item['retain_until_source'] = 'course'
    else:
        item['effective_retain_until'] = None
        item['retain_until_source'] = 'unset'
    explicit_work_record = item.get('work_record_enabled')
    if explicit_work_record is True or explicit_work_record is False:
        item['work_record_enabled'] = explicit_work_record
        item['work_record_override'] = explicit_work_record
        item['work_record_source'] = 'project'
    elif course_id:
        item['work_record_enabled'] = True
        item['work_record_override'] = None
        item['work_record_source'] = 'course_default'
    elif legacy_series_work_record is not None:
        item['work_record_enabled'] = legacy_series_work_record
        item['work_record_override'] = legacy_series_work_record
        item['work_record_source'] = 'project'
    else:
        item['work_record_enabled'] = False
        item['work_record_override'] = None
        item['work_record_source'] = 'default'
    item['include_assistive_technology_disclosure'] = bool(
        item.get('include_assistive_technology_disclosure', False)
    )
    item['submitted'] = bool(item.get('submitted', False))
    raw_sub_at = item.get('submitted_at')
    item['submitted_at'] = raw_sub_at if isinstance(raw_sub_at, str) and raw_sub_at.strip() else None
    raw_sub_id = item.get('latest_submission_id')
    item['latest_submission_id'] = raw_sub_id if isinstance(raw_sub_id, str) and raw_sub_id.strip() else None
    return item


def _project_summary(store: dict[str, Any], project_id: str) -> dict[str, Any]:
    raw = store['projects'].get(project_id)
    if raw is None:
        return {'id': project_id, 'title': '', 'archived': False, 'missing': True, 'work_record_enabled': False,
                'submitted': False, 'parent_type': None, 'parent_id': None, 'parent_title': '', 'parent_term': '', 'parent_archived': False}
    decorated = _decorate_project(store, raw)
    return {
        'id': decorated['id'],
        'title': decorated['title'],
        'archived': decorated['archived'],
        'missing': False,
        'work_record_enabled': decorated['work_record_enabled'],
        'submitted': decorated['submitted'],
        'parent_type': decorated['parent_type'],
        'parent_id': decorated['parent_id'],
        'parent_title': decorated['parent_title'],
        'parent_term': decorated['parent_term'],
        'parent_archived': decorated['parent_archived'],
    }


def _require_course(store: dict[str, Any], course_id: str) -> dict[str, Any]:
    cleaned = _clean_id(course_id, 'course')
    course = store['courses'].get(cleaned)
    if course is None:
        raise ProjectNotFoundError('That course is not in the current library.')
    return course


def _require_project(store: dict[str, Any], project_id: str) -> dict[str, Any]:
    cleaned = _clean_id(project_id, 'project')
    project = store['projects'].get(cleaned)
    if project is None:
        raise ProjectNotFoundError('That project is not in the current library.')
    return project


# ---------------------------------------------------------------------------
# Courses
# ---------------------------------------------------------------------------

def list_courses(lib, *, include_archived: bool = False) -> list[dict[str, Any]]:
    store = load_store(lib)
    items = [
        _decorate_course(store, course)
        for course in store['courses'].values()
        if include_archived or not course.get('archived', False)
    ]
    items.sort(key=lambda c: (bool(c['archived']), c.get('term', '').casefold(), c.get('title', '').casefold(), c['id']))
    return items


def get_course(lib, course_id: str, *, with_holdings: bool = False) -> dict[str, Any]:
    store = load_store(lib)
    decorated = _decorate_course(store, _require_course(store, course_id))
    if with_holdings:
        decorated['holdings'] = course_reading_holdings(lib, course_id, _course=decorated)
    return decorated


def _norm_holding_phrase(value: str) -> str:
    normalized = unicodedata.normalize('NFKC', value).casefold()
    cleaned = re.sub(r'[^\w]+', ' ', normalized, flags=re.UNICODE).replace('_', ' ')
    return ' '.join(cleaned.split())


def _title_variants(value: str) -> set[str]:
    full = _norm_holding_phrase(value)
    if not full:
        return set()
    variants = {full}
    head = re.split(r'\s*(?::|—|–|\s-\s)\s*', value, maxsplit=1)[0]
    norm_head = _norm_holding_phrase(head)
    if norm_head and norm_head != full and (len(norm_head.split()) >= 2 or len(norm_head) >= 8):
        variants.add(norm_head)
    return variants


def _titles_match(entry_title: str, candidate_titles: list[str]) -> bool:
    entry_full = _norm_holding_phrase(entry_title)
    if not entry_full:
        return False
    entry_variants = _title_variants(entry_title)
    for title in candidate_titles:
        cand_full = _norm_holding_phrase(title)
        if not cand_full:
            continue
        if cand_full == entry_full or cand_full in entry_variants or entry_full in _title_variants(title):
            return True
    return False


def _split_author_names(raw: str) -> list[str]:
    if not raw.strip():
        return []
    parts = re.split(r'\s*(?:;|&|\band\b)\s*', raw.strip(), flags=re.I)
    return [part.strip() for part in parts if part.strip()]


def _person_strings(value: Any) -> list[str]:
    names: list[str] = []
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped.casefold() != 'unknown':
            names.extend(_split_author_names(stripped))
    elif isinstance(value, dict):
        literal = value.get('literal')
        if isinstance(literal, str) and literal.strip():
            names.extend(_split_author_names(literal))
        else:
            given = str(value.get('given') or '').strip()
            family = str(value.get('family') or '').strip()
            combined = ' '.join(part for part in (given, family) if part)
            if combined:
                names.append(combined)
        name = value.get('name')
        if isinstance(name, str) and name.strip():
            names.extend(_split_author_names(name))
    elif isinstance(value, list):
        for item in value:
            names.extend(_person_strings(item))
    return names


def _author_name_parts(name: str) -> tuple[list[str], str]:
    cleaned = unicodedata.normalize('NFKC', name).strip()
    if ',' in cleaned:
        before, after = cleaned.split(',', 1)
        surname_tokens = _norm_holding_phrase(before).split()
        given_tokens = _norm_holding_phrase(after).split()
        if surname_tokens:
            return given_tokens, surname_tokens[-1]
    tokens = _norm_holding_phrase(cleaned).split()
    if not tokens:
        return [], ''
    return tokens[:-1], tokens[-1]


def _single_author_matches(left: str, right: str) -> bool:
    left_full = _norm_holding_phrase(left)
    right_full = _norm_holding_phrase(right)
    if not left_full or not right_full:
        return False
    if left_full == right_full:
        return True
    left_given, left_surname = _author_name_parts(left)
    right_given, right_surname = _author_name_parts(right)
    if not left_surname or left_surname != right_surname:
        return False
    if not left_given or not right_given:
        return True
    lg = left_given[0]
    rg = right_given[0]
    if lg == rg:
        return True
    if (len(lg) == 1 and rg.startswith(lg)) or (len(rg) == 1 and lg.startswith(rg)):
        return True
    return False


def _authors_match(entry_author: str, work_authors: list[str]) -> bool:
    entry_names = _split_author_names(entry_author)
    if not entry_names or not work_authors:
        return False
    return any(
        _single_author_matches(entry_name, work_name)
        for entry_name in entry_names
        for work_name in work_authors
    )


_EDITION_WORDS = {
    'first': '1',
    '1st': '1',
    'second': '2',
    '2nd': '2',
    'third': '3',
    '3rd': '3',
    'fourth': '4',
    '4th': '4',
    'fifth': '5',
    '5th': '5',
    'sixth': '6',
    '6th': '6',
    'seventh': '7',
    '7th': '7',
    'eighth': '8',
    '8th': '8',
    'ninth': '9',
    '9th': '9',
    'tenth': '10',
    '10th': '10',
}


def _norm_edition(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ''
    tokens = []
    for tok in _norm_holding_phrase(value).split():
        if tok in {'ed', 'edition'}:
            continue
        tokens.append(_EDITION_WORDS.get(tok, tok))
    return ' '.join(tokens)


def _editions_conflict(entry_edition: str, work_edition: str | None) -> bool:
    left = _norm_edition(entry_edition)
    right = _norm_edition(work_edition)
    return bool(left and right and left != right)


def _contributor_names_by_role(value: Any) -> tuple[list[str], list[str]]:
    """Split structured contributor entries into distinct (authors, editors) lists."""
    authors: list[str] = []
    editors: list[str] = []
    if not isinstance(value, list):
        return authors, editors
    for item in value:
        if isinstance(item, dict):
            role = str(item.get('role') or '').strip().casefold()
            names = _person_strings(item)
            if role == 'editor':
                editors.extend(names)
            elif role in {'', 'author'}:
                authors.extend(names)
        elif isinstance(item, str):
            authors.extend(_person_strings(item))
    return authors, editors


def _extraction_metadata_isbns(
    lib,
    available_files: list[dict[str, Any]],
) -> set[str]:
    from .review_assessments import extraction_metadata_isbns

    found: set[str] = set()
    state_dir = Path(lib.state)
    for file_rec in available_files:
        cache_name = file_rec.get('cache')
        if not isinstance(cache_name, str) or not cache_name:
            continue
        cache_path = state_dir / 'extractions' / cache_name
        try:
            if cache_path.is_symlink() or not cache_path.is_file():
                continue
            with gzip.open(cache_path, 'rt', encoding='utf-8') as handle:
                extraction = json.load(handle, parse_constant=reject_json_constant)
        except (OSError, ValueError, TypeError, EOFError, RecursionError, zlib.error):
            continue
        found.update(extraction_metadata_isbns(extraction))
    return found


def _work_isbns(
    base_work: dict[str, Any],
    eff_work: dict[str, Any],
    winning_acq: dict[str, Any] | None,
    normalize_isbn,
    *,
    lib=None,
    available_files: list[dict[str, Any]] | None = None,
    catalog_extracted_isbns: dict[str, Any] | None = None,
    include_extraction: bool = False,
) -> set[str]:
    bib = eff_work.get('bibliography') if isinstance(eff_work.get('bibliography'), dict) else {}
    meta = eff_work.get('metadata') if isinstance(eff_work.get('metadata'), dict) else {}
    base_meta = base_work.get('metadata') if isinstance(base_work.get('metadata'), dict) else {}
    candidates: list[Any] = [
        bib.get('isbn'),
        meta.get('isbn'),
        meta.get('catalog_isbn'),
        base_meta.get('isbn'),
        base_meta.get('catalog_isbn'),
    ]
    if winning_acq:
        for container_key in ('metadata', 'record'):
            container = winning_acq.get(container_key)
            if isinstance(container, dict):
                candidates.append(container.get('isbn'))
                candidates.append(container.get('catalog_isbn'))
    pkg_props = meta.get('package_properties')
    if isinstance(pkg_props, dict) and pkg_props.get('identifier'):
        candidates.append(pkg_props.get('identifier'))
    for pkg in meta.get('packages') or ():
        if isinstance(pkg, dict):
            for prop in pkg.get('properties') or ():
                if isinstance(prop, dict) and prop.get('name') == 'identifier':
                    candidates.append(prop.get('value'))
    found: set[str] = set()
    for raw in candidates:
        if isinstance(raw, (str, int)) and not isinstance(raw, bool):
            parsed = normalize_isbn(str(raw))
            if parsed:
                found.add(parsed)
    legacy_files: list[dict[str, Any]] = []
    extracted_map = catalog_extracted_isbns if isinstance(catalog_extracted_isbns, dict) else {}
    for file_rec in available_files or ():
        fid = file_rec.get('id')
        entry = extracted_map.get(fid) if isinstance(fid, str) else None
        if (
            isinstance(entry, dict)
            and entry.get('sha256') == (file_rec.get('sha256') or '')
            and isinstance(entry.get('isbns'), list)
        ):
            for raw in entry['isbns']:
                if isinstance(raw, (str, int)) and not isinstance(raw, bool):
                    parsed = normalize_isbn(str(raw))
                    if parsed:
                        found.add(parsed)
        else:
            legacy_files.append(file_rec)
    if include_extraction and lib is not None and legacy_files:
        found.update(_extraction_metadata_isbns(lib, legacy_files))
    return found


def course_reading_holdings(
    lib,
    course_id: str,
    *,
    _course: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only comparison of a Course's reading list against local holdings."""
    from .ai_permissions import list_work_permissions, unavailable_permission
    from .bookshare_links import safe_bookshare_id
    from .intake_provenance import (
        _printed_page_status_by_work,
        _read_canonical_acquisitions,
        _work_acquisitions,
    )
    from .review_assessments import isbn as normalize_isbn

    course = _course if _course is not None else get_course(lib, course_id)
    reading_list = list(course.get('reading_list') or [])
    if not reading_list:
        return {
            'read_only': True,
            'readings': [],
            'summary': {
                'total_readings': 0,
                'matched_readings': 0,
                'unmatched_readings': 0,
                'with_printed_pages': 0,
                'local_only_matches': 0,
            },
        }

    cat = lib._catalog()
    works_map = cat.get('works') if isinstance(cat.get('works'), dict) else {}
    files_map = cat.get('files') if isinstance(cat.get('files'), dict) else {}
    effective_works, _ = lib._effective(cat)
    canonical_records, record_errors = _read_canonical_acquisitions(lib)
    any_entry_has_isbn = any(bool(normalize_isbn(entry.get('isbn') or '')) for entry in reading_list)

    holdings_records: list[dict[str, Any]] = []
    for work_id, base_work in works_map.items():
        if not isinstance(base_work, dict):
            continue
        work_files = sorted(
            [f for f in files_map.values() if isinstance(f, dict) and f.get('work_id') == work_id],
            key=lambda f: (f.get('sequence', 0), str(f.get('path') or '')),
        )
        available_files = [
            f for f in work_files
            if f.get('available') is not False and f.get('state') != 'missing'
        ]
        if not available_files:
            continue

        eff_work = effective_works.get(work_id) if isinstance(effective_works.get(work_id), dict) else base_work
        bib = eff_work.get('bibliography') if isinstance(eff_work.get('bibliography'), dict) else {}
        meta = eff_work.get('metadata') if isinstance(eff_work.get('metadata'), dict) else {}
        acqs = _work_acquisitions(work_id, cat, canonical_records)
        winning = acqs[-1] if acqs else None

        formats = list(dict.fromkeys(
            Path(str(f.get('path') or '')).suffix.lower().lstrip('.')
            for f in available_files
            if f.get('path')
        ))
        provider = (
            (winning.get('provider') if winning else None)
            or meta.get('acquisition_provider')
            or ('bookshare' if meta.get('bookshare_id') is not None else 'local')
        )
        raw_bid = (
            meta.get('bookshare_id')
            if meta.get('bookshare_id') is not None
            else (winning.get('provider_id') if winning and provider == 'bookshare' else None)
        )
        bookshare_id = safe_bookshare_id(raw_bid) if provider == 'bookshare' or meta.get('bookshare_id') is not None else None

        # Authoritative effective title only; do not match a superseded catalog title.
        bib_title = bib.get('title')
        eff_title = eff_work.get('title')
        meta_title = meta.get('title')
        if isinstance(bib_title, str) and bib_title.strip():
            title_candidates = [bib_title.strip()]
        elif isinstance(eff_title, str) and eff_title.strip():
            title_candidates = [eff_title.strip()]
        elif isinstance(meta_title, str) and meta_title.strip():
            title_candidates = [meta_title.strip()]
        else:
            title_candidates = []

        # Keep authors, editors, and translators distinct.
        # Respect explicit curation presence (including None / []) rather than
        # falling back to superseded catalog credits.
        contrib_authors, contrib_editors = _contributor_names_by_role(eff_work.get('contributors'))
        raw_author = str(eff_work.get('author') or '').strip()
        if 'authors' in bib:
            author_candidates = list(dict.fromkeys(_person_strings(bib.get('authors'))))
        else:
            author_candidates = list(dict.fromkeys([
                *_person_strings(raw_author),
                *contrib_authors,
                *_person_strings(meta.get('authors')),
                *_person_strings(winning.get('metadata', {}).get('authors') if winning and isinstance(winning.get('metadata'), dict) else None),
            ]))
        if 'editors' in bib:
            editor_candidates = list(dict.fromkeys(_person_strings(bib.get('editors'))))
        else:
            editor_candidates = list(dict.fromkeys([
                *contrib_editors,
                *_person_strings(meta.get('editors')),
                *_person_strings(winning.get('metadata', {}).get('editors') if winning and isinstance(winning.get('metadata'), dict) else None),
            ]))

        display_title = title_candidates[0] if title_candidates else str(work_id)
        display_author = ', '.join(author_candidates)
        edition = bib.get('edition') or meta.get('edition') or None
        work_edition = str(edition).strip() if isinstance(edition, str) and edition.strip() else None

        holdings_records.append({
            'work_id': work_id,
            'title': display_title,
            'author': display_author,
            'edition': work_edition,
            'formats': formats,
            'bookshare_id': bookshare_id,
            '_isbns': _work_isbns(
                base_work,
                eff_work,
                winning,
                normalize_isbn,
                lib=lib,
                available_files=available_files,
                catalog_extracted_isbns=cat.get('extracted_isbns'),
                include_extraction=any_entry_has_isbn,
            ),
            '_titles': title_candidates,
            '_authors': author_candidates,
            '_editors': editor_candidates,
        })

    # First pass: lightweight candidate matching without scanning DB blocks or permissions.
    provisional_readings: list[dict[str, Any]] = []
    candidate_work_ids: set[str] = set()
    for entry in reading_list:
        entry_isbn = normalize_isbn(entry.get('isbn') or '')
        entry_title = str(entry.get('title') or '')
        entry_author = str(entry.get('author') or '')
        entry_edition = str(entry.get('edition') or '')
        matches: list[dict[str, Any]] = []
        related_candidates: list[dict[str, Any]] = []

        if entry_isbn:
            for rec in holdings_records:
                if entry_isbn not in rec['_isbns']:
                    continue
                candidate_work_ids.add(rec['work_id'])
                if _editions_conflict(entry_edition, rec['edition']):
                    related_candidates.append({
                        'rec': rec,
                        'match_basis': 'isbn',
                        'matched_isbn': entry_isbn,
                        'mismatch_reason': 'edition_mismatch',
                    })
                else:
                    matches.append({
                        'rec': rec,
                        'match_basis': 'isbn',
                        'matched_isbn': entry_isbn,
                    })

        if not matches:
            for rec in holdings_records:
                if not _titles_match(entry_title, rec['_titles']):
                    continue
                if _authors_match(entry_author, rec['_authors']):
                    role_basis = 'title_author'
                elif _authors_match(entry_author, rec['_editors']):
                    role_basis = 'title_editor'
                else:
                    continue
                if any(
                    item['rec']['work_id'] == rec['work_id']
                    for item in (*matches, *related_candidates)
                ):
                    continue
                isbn_mismatch = bool(entry_isbn and rec['_isbns'] and entry_isbn not in rec['_isbns'])
                edition_mismatch = _editions_conflict(entry_edition, rec['edition'])
                candidate_work_ids.add(rec['work_id'])
                if isbn_mismatch or edition_mismatch:
                    mismatch = (
                        'isbn_and_edition_mismatch'
                        if (isbn_mismatch and edition_mismatch)
                        else ('isbn_mismatch' if isbn_mismatch else 'edition_mismatch')
                    )
                    related_candidates.append({
                        'rec': rec,
                        'match_basis': role_basis,
                        'matched_isbn': None,
                        'mismatch_reason': mismatch,
                    })
                else:
                    matches.append({
                        'rec': rec,
                        'match_basis': role_basis,
                        'matched_isbn': None,
                    })

        provisional_readings.append({
            'entry': entry,
            'entry_isbn': entry_isbn,
            'entry_title': entry_title,
            'entry_author': entry_author,
            'matches': matches,
            'related_candidates': related_candidates,
        })

    # Second pass: batch permissions once and scan printed-page blocks ONLY for matched/candidate works.
    perms_by_work: dict[str, str] = {}
    markers_by_work: dict[str, bool] = {}
    indexed_works: set[str] = set()
    if candidate_work_ids:
        try:
            for perm_row in list_work_permissions(lib, catalog=cat):
                wid = perm_row.get('work_id')
                if isinstance(wid, str) and wid in candidate_work_ids:
                    perms_by_work[wid] = (
                        'unavailable'
                        if perm_row.get('unavailable')
                        else str(perm_row.get('permission') or 'local_only')
                    )
        except (OSError, ValueError):
            unavail = unavailable_permission()
            unavail_label = 'unavailable' if unavail.get('unavailable') else 'local_only'
            perms_by_work = {wid: unavail_label for wid in candidate_work_ids}
        markers_by_work, indexed_works = _printed_page_status_by_work(
            lib,
            cat,
            work_ids=candidate_work_ids,
        )

    def _materialize(item: dict[str, Any], *, is_related: bool = False) -> dict[str, Any]:
        rec = item['rec']
        wid = rec['work_id']
        payload = {
            'work_id': wid,
            'title': rec['title'],
            'author': rec['author'],
            'edition': rec['edition'],
            'formats': rec['formats'],
            'has_printed_pages': bool(markers_by_work.get(wid, False)),
            'indexed': wid in indexed_works,
            'bookshare_id': rec['bookshare_id'],
            'ai_processing_permission': perms_by_work.get(wid, 'local_only'),
            'match_basis': item['match_basis'],
            'matched_isbn': item['matched_isbn'],
        }
        if is_related:
            payload['mismatch_reason'] = item['mismatch_reason']
            payload['held_isbns'] = sorted(rec['_isbns'])
        return payload

    reading_results: list[dict[str, Any]] = []
    for item in provisional_readings:
        entry = item['entry']
        matches = [_materialize(m) for m in item['matches']]
        matches.sort(
            key=lambda m: (
                0 if m['match_basis'] == 'isbn' else (1 if m['match_basis'] == 'title_author' else 2),
                0 if m['has_printed_pages'] else 1,
                0 if 'epub' in m['formats'] else 1,
                m['title'].casefold(),
                m['work_id'],
            )
        )
        related = [_materialize(c, is_related=True) for c in item['related_candidates']]
        related.sort(key=lambda c: (c['title'].casefold(), c['work_id']))
        reading_entry: dict[str, Any] = {
            'reading_id': entry['id'],
            'title': item['entry_title'],
            'author': item['entry_author'],
            'edition': entry.get('edition', ''),
            'isbn': entry.get('isbn', ''),
            'normalized_isbn': item['entry_isbn'] or None,
            'requirement': entry.get('requirement', 'required'),
            'matched': bool(matches),
            'match_count': len(matches),
            'match_basis': matches[0]['match_basis'] if matches else None,
            'matches': matches,
        }
        if related:
            reading_entry['related_candidates'] = related
        reading_results.append(reading_entry)

    return {
        'read_only': True,
        'readings': reading_results,
        'summary': {
            'total_readings': len(reading_results),
            'matched_readings': sum(1 for r in reading_results if r['matched']),
            'unmatched_readings': sum(1 for r in reading_results if not r['matched']),
            'with_printed_pages': sum(1 for r in reading_results if any(m['has_printed_pages'] for m in r['matches'])),
            'local_only_matches': sum(
                1 for r in reading_results if any(m['ai_processing_permission'] == 'local_only' for m in r['matches'])
            ),
        },
        **({'acquisition_read_errors': record_errors} if record_errors else {}),
    }


def create_course(
    lib,
    *,
    term: str,
    title: str,
    ai_policy: Any = _UNSET,
    syllabus_ai_statement: Any = _UNSET,
    ai_policy_restrictions: dict[str, Any] | None = None,
    ai_activity_rules: dict[str, Any] | None = None,
    ai_activity_rule_updates: dict[str, Any] | None = None,
    citation_style: str | None = None,
    reading_list: list[dict[str, Any]] | None = None,
    retain_until: str | None = None,
) -> dict[str, Any]:
    if ai_activity_rules is not None and ai_activity_rule_updates is not None:
        raise ValueError('Provide either ai_activity_rules or ai_activity_rule_updates, not both.')
    cleaned_term = _clean_line(term, 'Course term', maximum=MAX_TERM, required=True)
    cleaned_title = _clean_line(title, 'Course title', maximum=MAX_TITLE, required=True)
    cleaned_policy = _resolve_course_syllabus_text(ai_policy, syllabus_ai_statement, default_if_unset='')
    cleaned_restrictions = validate_restrictions(ai_policy_restrictions, allow_none=True)
    raw_activity = ai_activity_rules if ai_activity_rules is not None else ai_activity_rule_updates
    cleaned_activity_rules = validate_activity_rules(raw_activity, scope='course', allow_none=True)
    cleaned_citation_style = (
        DEFAULT_CITATION_STYLE
        if citation_style is None
        else validate_citation_style(citation_style, allow_none=False)
    )
    assert cleaned_citation_style is not None
    cleaned_retain = _clean_optional_date(retain_until, 'Course retention date')
    stamp = now()
    readings: list[dict[str, Any]] = []
    if reading_list is not None:
        if not isinstance(reading_list, list):
            raise ValueError('Course reading list must be a list of reading entries.')
        if len(reading_list) > MAX_READINGS_PER_COURSE:
            raise ValueError(f'A course reading list may contain at most {MAX_READINGS_PER_COURSE} entries.')
        readings = [_validate_reading_entry(entry, timestamp=stamp) for entry in reading_list]
    course_id = uid('course')
    record = {
        'id': course_id,
        'term': cleaned_term,
        'title': cleaned_title,
        'ai_policy': cleaned_policy,
        'ai_policy_restrictions': cleaned_restrictions,
        'ai_activity_rules': cleaned_activity_rules,
        'citation_style': cleaned_citation_style,
        'retain_until': cleaned_retain,
        'reading_list': readings,
        'archived': False,
        'archived_at': None,
        'created_at': stamp,
        'updated_at': stamp,
    }
    with _projects_writer(lib):
        store = load_store(lib)
        store['courses'][course_id] = record
        _save_store(lib, store)
        return _decorate_course(store, record)


def update_course(
    lib,
    course_id: str,
    *,
    title: Any = _UNSET,
    term: Any = _UNSET,
    ai_policy: Any = _UNSET,
    syllabus_ai_statement: Any = _UNSET,
    ai_policy_restrictions: Any = _UNSET,
    ai_activity_rules: Any = _UNSET,
    ai_activity_rule_updates: Any = _UNSET,
    citation_style: Any = _UNSET,
    retain_until: Any = _UNSET,
) -> dict[str, Any]:
    if ai_activity_rules is not _UNSET and ai_activity_rule_updates is not _UNSET:
        raise ValueError('Provide either ai_activity_rules or ai_activity_rule_updates, not both.')
    cleaned_id = _clean_id(course_id, 'course')
    cleaned_title = _clean_line(title, 'Course title', maximum=MAX_TITLE, required=True) if title is not _UNSET else _UNSET
    cleaned_term = _clean_line(term, 'Course term', maximum=MAX_TERM, required=True) if term is not _UNSET else _UNSET
    cleaned_policy = _resolve_course_syllabus_text(ai_policy, syllabus_ai_statement, default_if_unset=_UNSET)
    cleaned_restrictions = (
        validate_restrictions(ai_policy_restrictions, allow_none=False)
        if ai_policy_restrictions is not _UNSET
        else _UNSET
    )
    cleaned_activity_rules = (
        validate_activity_rules(ai_activity_rules, scope='course', allow_none=False)
        if ai_activity_rules is not _UNSET
        else _UNSET
    )
    if ai_activity_rule_updates is not _UNSET:
        validate_activity_rules(ai_activity_rule_updates, scope='course', allow_none=False)
    cleaned_citation_style = (
        validate_citation_style(citation_style, allow_none=False)
        if citation_style is not _UNSET
        else _UNSET
    )
    cleaned_retain = _clean_optional_date(retain_until, 'Course retention date') if retain_until is not _UNSET else _UNSET
    with _projects_writer(lib):
        store = load_store(lib)
        course = _require_course(store, cleaned_id)
        if cleaned_title is not _UNSET:
            course['title'] = cleaned_title
        if cleaned_term is not _UNSET:
            course['term'] = cleaned_term
        if cleaned_policy is not _UNSET:
            course['ai_policy'] = cleaned_policy
            course.pop('syllabus_ai_statement', None)
        if cleaned_restrictions is not _UNSET:
            course['ai_policy_restrictions'] = cleaned_restrictions
        if cleaned_activity_rules is not _UNSET:
            course['ai_activity_rules'] = cleaned_activity_rules
        elif ai_activity_rule_updates is not _UNSET:
            existing_rules = validate_activity_rules(
                course['ai_activity_rules'] if 'ai_activity_rules' in course else None,
                scope='course',
                allow_none='ai_activity_rules' not in course,
            )
            course['ai_activity_rules'] = validate_activity_rules(
                ai_activity_rule_updates,
                scope='course',
                allow_none=False,
                base=existing_rules,
            )
        if cleaned_citation_style is not _UNSET:
            course['citation_style'] = cleaned_citation_style
        if cleaned_retain is not _UNSET:
            course['retain_until'] = cleaned_retain
        course['updated_at'] = now()
        _save_store(lib, store)
        return _decorate_course(store, course)


def rename_course(lib, course_id: str, title: str) -> dict[str, Any]:
    return update_course(lib, course_id, title=title)


def archive_course(lib, course_id: str) -> dict[str, Any]:
    cleaned_id = _clean_id(course_id, 'course')
    with _projects_writer(lib):
        store = load_store(lib)
        course = _require_course(store, cleaned_id)
        if not course.get('archived'):
            stamp = now()
            course['archived'] = True
            course['archived_at'] = stamp
            course['updated_at'] = stamp
            _save_store(lib, store)
        return _decorate_course(store, course)


def unarchive_course(lib, course_id: str) -> dict[str, Any]:
    cleaned_id = _clean_id(course_id, 'course')
    with _projects_writer(lib):
        store = load_store(lib)
        course = _require_course(store, cleaned_id)
        if course.get('archived'):
            course['archived'] = False
            course['archived_at'] = None
            course['updated_at'] = now()
            _save_store(lib, store)
        return _decorate_course(store, course)


def add_course_reading(
    lib,
    course_id: str,
    *,
    title: str,
    author: str = '',
    edition: str = '',
    isbn: str = '',
    requirement: str = 'required',
) -> dict[str, Any]:
    cleaned_id = _clean_id(course_id, 'course')
    entry = _validate_reading_entry({
        'title': title,
        'author': author,
        'edition': edition,
        'isbn': isbn,
        'requirement': requirement,
    })
    with _projects_writer(lib):
        store = load_store(lib)
        course = _require_course(store, cleaned_id)
        readings = course.setdefault('reading_list', [])
        if len(readings) >= MAX_READINGS_PER_COURSE:
            raise ValueError(f'A course reading list may contain at most {MAX_READINGS_PER_COURSE} entries.')
        readings.append(entry)
        course['updated_at'] = entry['updated_at']
        _save_store(lib, store)
        return {'course': _decorate_course(store, course), 'reading': copy.deepcopy(entry)}


def update_course_reading(
    lib,
    course_id: str,
    reading_id: str,
    *,
    title: Any = _UNSET,
    author: Any = _UNSET,
    edition: Any = _UNSET,
    isbn: Any = _UNSET,
    requirement: Any = _UNSET,
) -> dict[str, Any]:
    cleaned_course_id = _clean_id(course_id, 'course')
    cleaned_reading_id = _clean_id(reading_id, 'reading list entry')
    with _projects_writer(lib):
        store = load_store(lib)
        course = _require_course(store, cleaned_course_id)
        readings = course.setdefault('reading_list', [])
        index = next((i for i, item in enumerate(readings) if item.get('id') == cleaned_reading_id), None)
        if index is None:
            raise ProjectNotFoundError('That reading list entry is not in this course.')
        current = readings[index]
        merged = {
            'title': current.get('title', '') if title is _UNSET else title,
            'author': current.get('author', '') if author is _UNSET else author,
            'edition': current.get('edition', '') if edition is _UNSET else edition,
            'isbn': current.get('isbn', '') if isbn is _UNSET else isbn,
            'requirement': current.get('requirement', 'required') if requirement is _UNSET else requirement,
        }
        updated = _validate_reading_entry(
            merged,
            existing_id=cleaned_reading_id,
            created_at=current.get('created_at'),
        )
        readings[index] = updated
        course['updated_at'] = updated['updated_at']
        _save_store(lib, store)
        return {'course': _decorate_course(store, course), 'reading': copy.deepcopy(updated)}


def remove_course_reading(lib, course_id: str, reading_id: str) -> dict[str, Any]:
    cleaned_course_id = _clean_id(course_id, 'course')
    cleaned_reading_id = _clean_id(reading_id, 'reading list entry')
    with _projects_writer(lib):
        store = load_store(lib)
        course = _require_course(store, cleaned_course_id)
        readings = course.setdefault('reading_list', [])
        index = next((i for i, item in enumerate(readings) if item.get('id') == cleaned_reading_id), None)
        if index is None:
            raise ProjectNotFoundError('That reading list entry is not in this course.')
        removed = readings.pop(index)
        course['updated_at'] = now()
        _save_store(lib, store)
        return {'course': _decorate_course(store, course), 'removed_reading': copy.deepcopy(removed)}


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------

def _reconcile_project_submission_state(lib, item: dict[str, Any], *, pending_delete: bool = False) -> dict[str, Any]:
    if pending_delete:
        return item
    pid = item.get('id')
    if not isinstance(pid, str) or not pid:
        return item
    wr_root = lib.state / 'work-records'
    record_dir = wr_root / pid
    try:
        if record_dir.is_symlink() or not record_dir.is_dir():
            return item
        log_path = record_dir / 'entries.jsonl'
        if log_path.is_symlink() or not log_path.is_file():
            return item
        latest_sub = WorkRecordStore(
            wr_root, cli_root=getattr(lib, 'root', None)
        ).read_latest_committed_submission_metadata(pid)
    except (OSError, ValueError, WorkRecordIntegrityError):
        return item
    if not isinstance(latest_sub, dict):
        return item
    sealed_id = latest_sub.get('submission_id')
    if not isinstance(sealed_id, str) or not sealed_id:
        return item
    sealed_ts = str(latest_sub.get('timestamp') or '')
    if not item.get('submitted') or item.get('latest_submission_id') != sealed_id:
        item['submitted'] = True
        if sealed_ts:
            item['submitted_at'] = sealed_ts
        item['latest_submission_id'] = sealed_id
    return item


def list_projects(
    lib,
    *,
    include_archived: bool = False,
    course_id: str | None = None,
    standalone: bool = False,
) -> list[dict[str, Any]]:
    from .assistant.course_chat import reconcile_chat_link_journals

    if course_id is not None and standalone:
        raise ValueError('Filter projects by at most one of course or standalone.')
    reconcile_chat_link_journals(lib)
    if course_id is not None:
        course_id = _clean_id(course_id, 'course')
    store = load_store(lib)
    items: list[dict[str, Any]] = []
    for project in store['projects'].values():
        if not include_archived and project.get('archived', False):
            continue
        if course_id is not None and project.get('course_id') != course_id:
            continue
        if standalone and project.get('course_id'):
            continue
        decorated = _decorate_project(store, project)
        items.append(
            _reconcile_project_submission_state(
                lib,
                decorated,
                pending_delete=bool(project.get('work_record_pending_delete')),
            )
        )
    items.sort(key=lambda p: (bool(p['archived']), p.get('title', '').casefold(), p['id']))
    return items


def get_project(lib, project_id: str) -> dict[str, Any]:
    from .assistant.course_chat import reconcile_chat_link_journals

    reconcile_chat_link_journals(lib, project_id=project_id)
    store = load_store(lib)
    raw = _require_project(store, project_id)
    return _reconcile_project_submission_state(
        lib,
        _decorate_project(store, raw),
        pending_delete=bool(raw.get('work_record_pending_delete')),
    )


def _resolve_parent(
    store: dict[str, Any],
    *,
    course_id: str | None,
    current_course_id: str | None = None,
) -> str | None:
    if course_id:
        cleaned = _clean_id(course_id, 'course')
        course = store['courses'].get(cleaned)
        if course is None:
            raise ValueError('Choose an existing course for this project.')
        if course.get('archived') and cleaned != current_course_id:
            raise ValueError('Cannot attach a project to an archived course. Restore the course first.')
        return cleaned
    return None


def _build_project_record_locked(
    store: dict[str, Any],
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
    include_assistive_technology_disclosure: bool = False,
    retain_until: str | None = None,
    project_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate and construct a new project record in memory (caller holds writer lock)."""
    if ai_activity_rules is not None and ai_activity_rule_updates is not None:
        raise ValueError('Provide either ai_activity_rules or ai_activity_rule_updates, not both.')
    if work_record_enabled is not None and not isinstance(work_record_enabled, bool):
        raise ValueError('Project work_record_enabled must be true, false, or null (default).')
    if not isinstance(include_assistive_technology_disclosure, bool):
        raise ValueError('Project include_assistive_technology_disclosure must be true or false.')
    cleaned_title = _clean_line(title, 'Project title', maximum=MAX_TITLE, required=True)
    cleaned_description = _clean_multiline(description, 'Project description', maximum=MAX_DESCRIPTION)
    cleaned_policy = _clean_multiline(ai_policy, 'Project AI policy', maximum=MAX_AI_POLICY)
    cleaned_restrictions = validate_restrictions(ai_policy_restrictions, allow_none=True)
    raw_activity = ai_activity_rules if ai_activity_rules is not None else ai_activity_rule_updates
    cleaned_activity_rules = validate_activity_rules(raw_activity, scope='project', allow_none=True)
    cleaned_retain = _clean_optional_date(retain_until, 'Project retention date')
    resolved_course = _resolve_parent(store, course_id=course_id)
    if resolved_course is not None:
        if citation_style is not None:
            raise ValueError(
                'Course projects use the parent Course required citation style. '
                'Update the citation style on the Course instead.'
            )
        cleaned_citation_style: str | None = None
    else:
        cleaned_citation_style = (
            DEFAULT_CITATION_STYLE
            if citation_style is None
            else validate_citation_style(citation_style, allow_none=False)
        )
    stamp = now()
    resolved_id = _clean_id(project_id, 'project') if project_id is not None else uid('project')
    record = {
        'id': resolved_id,
        'title': cleaned_title,
        'description': cleaned_description,
        'course_id': resolved_course,
        'ai_policy': cleaned_policy,
        'ai_policy_restrictions': cleaned_restrictions,
        'ai_activity_rules': cleaned_activity_rules,
        'citation_style': cleaned_citation_style,
        'ai_policy_overrides': [],
        'work_record_enabled': work_record_enabled,
        'include_assistive_technology_disclosure': include_assistive_technology_disclosure,
        'retain_until': cleaned_retain,
        'archived': False,
        'archived_at': None,
        'created_at': stamp,
        'updated_at': stamp,
    }
    return record, _decorate_project(store, record)


def _apply_project_update_locked(
    store: dict[str, Any],
    project: dict[str, Any],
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
) -> dict[str, Any]:
    """Validate and apply metadata updates onto an in-memory project record (caller holds writer lock)."""
    if ai_activity_rules is not _UNSET and ai_activity_rule_updates is not _UNSET:
        raise ValueError('Provide either ai_activity_rules or ai_activity_rule_updates, not both.')
    cleaned_title = _clean_line(title, 'Project title', maximum=MAX_TITLE, required=True) if title is not _UNSET else _UNSET
    if description is _UNSET:
        cleaned_description = _UNSET
    elif isinstance(description, str) and description in (
        project.get('description', ''),
        _decorate_project(store, project).get('description', ''),
    ):
        cleaned_description = description
    else:
        cleaned_description = _clean_multiline(description, 'Project description', maximum=MAX_DESCRIPTION)
    cleaned_policy = _clean_multiline(ai_policy, 'Project AI policy', maximum=MAX_AI_POLICY) if ai_policy is not _UNSET else _UNSET
    cleaned_restrictions = (
        validate_restrictions(ai_policy_restrictions, allow_none=False)
        if ai_policy_restrictions is not _UNSET
        else _UNSET
    )
    cleaned_activity_rules: Any = _UNSET
    if ai_activity_rules is not _UNSET:
        cleaned_activity_rules = validate_activity_rules(ai_activity_rules, scope='project', allow_none=False)
    elif ai_activity_rule_updates is not _UNSET:
        existing_activity = validate_activity_rules(
            project['ai_activity_rules'] if 'ai_activity_rules' in project else None,
            scope='project',
            allow_none='ai_activity_rules' not in project,
        )
        cleaned_activity_rules = validate_activity_rules(
            ai_activity_rule_updates,
            scope='project',
            allow_none=False,
            base=existing_activity,
        )
    cleaned_retain = _clean_optional_date(retain_until, 'Project retention date') if retain_until is not _UNSET else _UNSET
    if work_record_enabled is not _UNSET and work_record_enabled is not None and not isinstance(work_record_enabled, bool):
        raise ValueError('Project work_record_enabled must be true, false, or null (default).')
    if (
        include_assistive_technology_disclosure is not _UNSET
        and not isinstance(include_assistive_technology_disclosure, bool)
    ):
        raise ValueError('Project include_assistive_technology_disclosure must be true or false.')
    resolved_course = project.get('course_id')
    if course_id is not _UNSET:
        target_course = course_id or None
        resolved_course = _resolve_parent(
            store,
            course_id=target_course,
            current_course_id=project.get('course_id'),
        )
    cleaned_citation_style: Any = _UNSET
    if citation_style is not _UNSET:
        if resolved_course is not None:
            raise ValueError(
                'Course projects use the parent Course required citation style. '
                'Update the citation style on the Course instead.'
            )
        cleaned_citation_style = validate_citation_style(citation_style, allow_none=False)
    if course_id is not _UNSET:
        project['course_id'] = resolved_course
    migrated_former_series_note: str | None = None
    if 'series_id' in project:
        raw_sid = project.pop('series_id', None)
        if isinstance(raw_sid, str) and raw_sid:
            series_map = store.get('series') if isinstance(store.get('series'), dict) else {}
            series_rec = series_map.get(raw_sid)
            series_title = series_rec.get('title') if isinstance(series_rec, dict) else ''
            migrated_former_series_note = _format_former_series_note(series_title, fallback=raw_sid)
            if work_record_enabled is _UNSET and project.get('work_record_enabled') is None:
                project['work_record_enabled'] = (
                    bool(series_rec.get('work_record_enabled', False))
                    if isinstance(series_rec, dict)
                    else False
                )
            if description is _UNSET:
                project['description'] = _append_former_series_note(
                    project.get('description', ''),
                    migrated_former_series_note,
                )
    if cleaned_title is not _UNSET:
        project['title'] = cleaned_title
    if cleaned_description is not _UNSET:
        project['description'] = (
            _append_former_series_note(cleaned_description, migrated_former_series_note)
            if migrated_former_series_note is not None
            else cleaned_description
        )
    if cleaned_policy is not _UNSET:
        project['ai_policy'] = cleaned_policy
    if cleaned_restrictions is not _UNSET:
        project['ai_policy_restrictions'] = cleaned_restrictions
    if cleaned_activity_rules is not _UNSET:
        project['ai_activity_rules'] = cleaned_activity_rules
    if cleaned_citation_style is not _UNSET:
        project['citation_style'] = cleaned_citation_style
    if work_record_enabled is not _UNSET:
        project['work_record_enabled'] = work_record_enabled
    if include_assistive_technology_disclosure is not _UNSET:
        project['include_assistive_technology_disclosure'] = include_assistive_technology_disclosure
    if cleaned_retain is not _UNSET:
        project['retain_until'] = cleaned_retain
    project['updated_at'] = now()
    return _decorate_project(store, project)


def create_project(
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
) -> dict[str, Any]:
    with _projects_writer(lib):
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
        store['projects'][record['id']] = record
        _save_store(lib, store)
        return decorated


def update_project(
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
    if work_record_enabled is not _UNSET or course_id is not _UNSET:
        from .work_records import update_project_with_work_record
        return update_project_with_work_record(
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
            work_record_enabled=work_record_enabled,
            include_assistive_technology_disclosure=include_assistive_technology_disclosure,
            retain_until=retain_until,
            producer=producer,
        )
    cleaned_id = _clean_id(project_id, 'project')
    with _projects_writer(lib):
        store = load_store(lib)
        project = _require_project(store, cleaned_id)
        from .work_records import (
            _flush_pending_activities_locked,
            _flush_pending_governance_locked,
            work_record_store,
        )
        wr_store = work_record_store(lib)
        if project.get('work_record_pending_delete') or project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, project, wr_store)
        _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_id)
        pre_detached_project_series, pre_detached_pending_series = _extract_legacy_project_series(store)
        decorated = _apply_project_update_locked(
            store,
            project,
            title=title,
            description=description,
            ai_policy=ai_policy,
            ai_policy_restrictions=ai_policy_restrictions,
            ai_activity_rules=ai_activity_rules,
            ai_activity_rule_updates=ai_activity_rule_updates,
            citation_style=citation_style,
            course_id=course_id,
            include_assistive_technology_disclosure=include_assistive_technology_disclosure,
            retain_until=retain_until,
        )
        _save_store(
            lib,
            store,
            pre_detached_project_series=pre_detached_project_series,
            pre_detached_pending_project_series=pre_detached_pending_series,
        )
        return decorated


def set_project_assistive_technology_disclosure(
    lib,
    project_id: str,
    *,
    enabled: bool,
) -> dict[str, Any]:
    """Persist a project's optional assistive-technology disclosure toggle (off by default)."""
    if not isinstance(enabled, bool):
        raise ValueError('Assistive-technology disclosure setting must be true or false.')
    cleaned_id = _clean_id(project_id, 'project')
    with _projects_writer(lib):
        store = load_store(lib)
        project = _require_project(store, cleaned_id)
        if project.get('archived'):
            raise ValueError('Cannot update pre-submission disclosure settings on an archived project. Restore the project first.')
        from .work_records import (
            _flush_pending_activities_locked,
            _flush_pending_governance_locked,
            work_record_store,
        )
        wr_store = work_record_store(lib)
        if project.get('work_record_pending_delete') or project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, project, wr_store)
        _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_id)
        pre_detached_project_series, pre_detached_pending_series = _extract_legacy_project_series(store)
        decorated = _apply_project_update_locked(
            store,
            project,
            include_assistive_technology_disclosure=enabled,
        )
        _save_store(
            lib,
            store,
            pre_detached_project_series=pre_detached_project_series,
            pre_detached_pending_project_series=pre_detached_pending_series,
        )
        return decorated


def _single_line_summary(text: str, *, limit: int = 800) -> str:
    compact = ' '.join(text.replace('\r', ' ').replace('\n', ' ').split())
    if len(compact) <= limit:
        return compact
    return compact[: max(1, limit - 1)].rstrip() + '…'


def record_project_ai_override(
    lib,
    project_id: str,
    *,
    rule: str,
    reason: str,
    actor_name: str = 'Author',
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Record an explicit author-attested Project AI policy override with a mandatory reason.

    Overrides may only relax project/course-level restrictions; they can never
    broaden a source's local-only AI processing permission and can never be
    granted by an agent call.
    """
    cleaned_id = _clean_id(project_id, 'project')
    cleaned_producer = validate_producer(producer)
    override = new_override_record(rule=rule, reason=reason, actor_name=actor_name)

    from .work_records import (
        _flush_pending_activities_locked,
        _flush_pending_governance_locked,
        work_record_store,
    )

    assert_ordinary_path(lib.state, 'Library state directory', expect_dir=True)
    assert_ordinary_path(lib.state / 'writer.lock', 'Library writer lock', expect_dir=False)
    wr_store = work_record_store(lib)
    with _projects_writer(lib):
        store = load_store(lib)
        project = _require_project(store, cleaned_id)
        if project.get('archived'):
            raise ValueError('Restore this archived project before recording a Project AI policy override.')
        if project.get('work_record_pending_delete') or project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, project, wr_store)
        _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_id)
        existing_overrides = list(project.get('ai_policy_overrides') or [])
        if len(existing_overrides) >= MAX_OVERRIDES_PER_PROJECT:
            raise ValueError(f'A project may record at most {MAX_OVERRIDES_PER_PROJECT} AI policy overrides.')
        updated_overrides = [*copy.deepcopy(existing_overrides), override]
        decorated_current = _decorate_project(store, project)

        work_record_entry_id: str | None = None
        if decorated_current.get('work_record_enabled'):
            # Pre-verify chain integrity BEFORE staging anything in projects.json so a
            # tampered work record fails closed without mutating private project state.
            verification = wr_store.verify(decorated_current['id'])
            if not verification.valid:
                first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
                raise WorkRecordIntegrityError(
                    f"Cannot record Project AI policy override on a tampered Project work record for “{decorated_current['title']}”: {first_msg}",
                    verification=verification,
                )
            entry_id = stable('wre_ovr_add', decorated_current['id'], override['id'])
            project['work_record_pending_event'] = {
                'entry_id': entry_id,
                'entry_type': 'policy_override_recorded',
                'actor': Actor.user(name=actor_name).to_dict(),
                'category': 'author_work',
                'attestation': 'user_attested',
                'producer': cleaned_producer,
                'summary': _single_line_summary(
                    f"Recorded Project AI policy override for {override['rule']}: {override['reason']}"
                ),
                'details': {
                    'override_id': override['id'],
                    'rule': override['rule'],
                    'reason': override['reason'],
                    'recorded_by': 'user',
                },
                'target_updates': {
                    'ai_policy_overrides': updated_overrides,
                    'updated_at': override['created_at'],
                },
            }
            _save_store(lib, store)
            _flush_pending_governance_locked(lib, store, project, wr_store)
            work_record_entry_id = entry_id
        else:
            project['ai_policy_overrides'] = updated_overrides
            project['updated_at'] = override['created_at']
            _save_store(lib, store)
        decorated = _decorate_project(store, project)

    return {
        'project': decorated,
        'override': copy.deepcopy(override),
        'work_record_recorded': work_record_entry_id is not None,
        'work_record_entry_id': work_record_entry_id,
    }


def revoke_project_ai_override(
    lib,
    project_id: str,
    override_id: str,
    *,
    reason: str = '',
    actor_name: str = 'Author',
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Revoke an active author-recorded Project AI policy override."""
    cleaned_project_id = _clean_id(project_id, 'project')
    cleaned_override_id = _clean_id(override_id, 'policy override')
    cleaned_producer = validate_producer(producer)
    cleaned_reason = validate_multiline(
        reason,
        'Override revocation reason',
        maximum=MAX_OVERRIDE_REASON,
        required=False,
    )
    actor = Actor.user(name=actor_name)

    from .work_records import (
        _flush_pending_activities_locked,
        _flush_pending_governance_locked,
        work_record_store,
    )

    assert_ordinary_path(lib.state, 'Library state directory', expect_dir=True)
    assert_ordinary_path(lib.state / 'writer.lock', 'Library writer lock', expect_dir=False)
    wr_store = work_record_store(lib)
    with _projects_writer(lib):
        store = load_store(lib)
        project = _require_project(store, cleaned_project_id)
        if project.get('archived'):
            raise ValueError('Restore this archived project before revoking a Project AI policy override.')
        if project.get('work_record_pending_delete') or project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, project, wr_store)
        _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_project_id)
        updated_overrides = copy.deepcopy(list(project.get('ai_policy_overrides') or []))
        target = next((item for item in updated_overrides if item.get('id') == cleaned_override_id), None)
        if target is None:
            raise ProjectNotFoundError('That Project AI policy override is not in this project.')
        if not target.get('active'):
            raise ValueError('That Project AI policy override is already revoked.')
        stamp = now()
        target['active'] = False
        target['revoked_at'] = stamp
        target['revoked_reason'] = cleaned_reason or None
        revoked_copy = copy.deepcopy(target)
        decorated_current = _decorate_project(store, project)

        work_record_entry_id: str | None = None
        if decorated_current.get('work_record_enabled'):
            # Pre-verify chain integrity BEFORE staging anything in projects.json so a
            # tampered work record fails closed without mutating private project state.
            verification = wr_store.verify(decorated_current['id'])
            if not verification.valid:
                first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
                raise WorkRecordIntegrityError(
                    f"Cannot revoke Project AI policy override on a tampered Project work record for “{decorated_current['title']}”: {first_msg}",
                    verification=verification,
                )
            reason_suffix = f': {cleaned_reason}' if cleaned_reason else '.'
            entry_id = stable('wre_ovr_rev', decorated_current['id'], cleaned_override_id)
            project['work_record_pending_event'] = {
                'entry_id': entry_id,
                'entry_type': 'policy_override_revoked',
                'actor': actor.to_dict(),
                'category': 'author_work',
                'attestation': 'user_attested',
                'producer': cleaned_producer,
                'summary': _single_line_summary(
                    f"Revoked Project AI policy override {cleaned_override_id} ({revoked_copy['rule']}){reason_suffix}"
                ),
                'details': {
                    'override_id': cleaned_override_id,
                    'rule': revoked_copy['rule'],
                    'revoked_reason': cleaned_reason or None,
                },
                'target_updates': {
                    'ai_policy_overrides': updated_overrides,
                    'updated_at': stamp,
                },
            }
            _save_store(lib, store)
            _flush_pending_governance_locked(lib, store, project, wr_store)
            work_record_entry_id = entry_id
        else:
            project['ai_policy_overrides'] = updated_overrides
            project['updated_at'] = stamp
            _save_store(lib, store)
        decorated = _decorate_project(store, project)

    return {
        'project': decorated,
        'override': revoked_copy,
        'work_record_recorded': work_record_entry_id is not None,
        'work_record_entry_id': work_record_entry_id,
    }


def rename_project(lib, project_id: str, title: str) -> dict[str, Any]:
    return update_project(lib, project_id, title=title)


def archive_project(lib, project_id: str) -> dict[str, Any]:
    cleaned_id = _clean_id(project_id, 'project')
    with _projects_writer(lib):
        store = load_store(lib)
        project = _require_project(store, cleaned_id)
        from .work_records import (
            _flush_pending_activities_locked,
            _flush_pending_governance_locked,
            work_record_store,
        )
        wr_store = work_record_store(lib)
        if project.get('work_record_pending_delete') or project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, project, wr_store)
        _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_id)
        if not project.get('archived'):
            from .assistant.chat import has_active_project_chat_request

            if has_active_project_chat_request(cleaned_id, state_dir=lib.state):
                raise ValueError(
                    'Stop the in-progress assistant chat reply for this project before archiving it.'
                )
            stamp = now()
            project['archived'] = True
            project['archived_at'] = stamp
            project['updated_at'] = stamp
            _save_store(lib, store)
        return _decorate_project(store, project)


def unarchive_project(lib, project_id: str) -> dict[str, Any]:
    cleaned_id = _clean_id(project_id, 'project')
    with _projects_writer(lib):
        store = load_store(lib)
        project = _require_project(store, cleaned_id)
        from .work_records import (
            _flush_pending_activities_locked,
            _flush_pending_governance_locked,
            work_record_store,
        )
        wr_store = work_record_store(lib)
        if project.get('work_record_pending_delete') or project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, project, wr_store)
        _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_id)
        if project.get('archived'):
            project['archived'] = False
            project['archived_at'] = None
            project['updated_at'] = now()
            _save_store(lib, store)
        return _decorate_project(store, project)


# ---------------------------------------------------------------------------
# Research-use integration helpers
# ---------------------------------------------------------------------------

def validate_usage_project(store: dict[str, Any], project_id: Any, *, allow_archived: bool = False) -> dict[str, Any]:
    """Verify a research-use event's `project_id` references a real project in `.library`."""
    cleaned = _clean_id(project_id, 'project')
    project = store['projects'].get(cleaned)
    if project is None:
        raise ValueError('Unknown project identifier. Create the project first or pick an existing project.')
    if project.get('archived') and not allow_archived:
        raise ValueError('Cannot record new research use for an archived project. Restore the project first.')
    return _project_summary(store, cleaned)


def enrich_usage_event(store: dict[str, Any] | None, event: dict[str, Any]) -> dict[str, Any]:
    """Attach live Project details while keeping legacy free-text labels readable."""
    item = {k: v for k, v in event.items() if k != 'work_record_decision'}
    project_id = item.get('project_id')
    if store is not None and isinstance(project_id, str) and project_id:
        item['project_summary'] = _project_summary(store, project_id)
    for field in ('project', 'destination'):
        legacy = item.get(field)
        if isinstance(legacy, str) and legacy.strip():
            item['legacy_project_label'] = legacy.strip()
            break
    return item
