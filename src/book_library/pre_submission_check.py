"""Shared service layer for Project pre-submission checks and non-quotation acknowledgments."""
from __future__ import annotations

from collections.abc import Sequence
import copy
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from .ai_policy import (
    MAX_JSON_DEPTH,
    PolicyConfigurationError,
    _fsync_dir,
    _safe_os_error,
    assert_ordinary_path,
    reject_json_constant,
    validate_json_depth,
)
from .projects import (
    _clean_id,
    _decorate_project,
    _require_project,
    get_project,
    load_store,
    set_project_assistive_technology_disclosure,
)
from .quotation_check import (
    MAX_DOCX_BYTES,
    MAX_TEXT_DRAFT_BYTES,
    QuotationCheckError,
    check_quotations,
)
from .storage import now, stable, uid
from .work_record import (
    Actor,
    PRE_SUBMISSION_FINDING_KINDS,
    WorkRecordIntegrityError,
    build_pre_submission_report,
    compute_ai_activity_tallies,
    derive_conversation_links,
    derive_evidence_attachments,
    derive_proofreading_passes,
    derive_work_notes,
    extract_draft_text,
    normalize_draft_format,
    read_draft_source_file,
    reconcile_proofread_edits,
    validate_identifier,
    validate_line,
    validate_multiline,
    validate_producer,
)
from .work_records import (
    _find_committed_entry_locked,
    _flush_pending_activities_locked,
    _flush_pending_delete_locked,
    _flush_pending_governance_locked,
    _preflight_project_activity_locked,
    _work_records_writer,
    project_work_record_generation_locked,
    record_project_activity,
    work_record_store,
)

PRE_SUBMISSION_ACKS_FILENAME = 'pre-submission-acknowledgments.jsonl'
MAX_PRE_SUB_ACK_STORE_BYTES = 16 * 1024 * 1024
MAX_REASON_CHARS = 2_000
MAX_LABEL_CHARS = 300
MAX_TARGET_KEY_CHARS = 300

_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)


def pre_submission_acknowledgments_path(lib: Any) -> Path:
    return lib.state / PRE_SUBMISSION_ACKS_FILENAME


def _validate_sha256_hex(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{64}', value):
        raise ValueError(f'{label} must be a valid SHA-256 hex digest.')
    return value


def _validate_finding_kind(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError(
            f"Unsupported finding_kind. Expected one of: {', '.join(PRE_SUBMISSION_FINDING_KINDS)}."
        )
    cleaned = value.strip()
    if cleaned not in PRE_SUBMISSION_FINDING_KINDS:
        raise ValueError(
            f"Unsupported finding_kind {value!r}. Expected one of: {', '.join(PRE_SUBMISSION_FINDING_KINDS)}."
        )
    return cleaned


def _validate_ack_record(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ValueError('Pre-submission acknowledgment record must be a JSON object.')
    event = record.get('event')
    if event not in ('acknowledge', 'revoke'):
        raise ValueError('Invalid pre-submission acknowledgment event type.')
    validate_identifier(record.get('acknowledgment_id'), 'acknowledgment')
    validate_identifier(record.get('project_id'), 'project')
    if event == 'acknowledge':
        _validate_finding_kind(record.get('finding_kind'))
        validate_line(record.get('target_key'), 'Target key', maximum=MAX_TARGET_KEY_CHARS, required=True)
        _validate_sha256_hex(record.get('target_sha256'), 'Target SHA-256')
        validate_multiline(record.get('reason'), 'Acknowledgment reason', maximum=MAX_REASON_CHARS, required=True)
    elif event == 'revoke':
        validate_identifier(record.get('target_acknowledgment_id'), 'target acknowledgment')
    return record


def _load_ack_events_locked(lib: Any) -> list[dict[str, Any]]:
    path = pre_submission_acknowledgments_path(lib)
    if not assert_ordinary_path(path, 'Pre-submission acknowledgments store', expect_dir=False):
        return []
    flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PolicyConfigurationError('Pre-submission acknowledgments store must not be a symlink.') from None
        raise PolicyConfigurationError(
            f'Pre-submission acknowledgments store could not be opened safely: {_safe_os_error(exc)}'
        ) from None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise PolicyConfigurationError('Pre-submission acknowledgments store must be an ordinary file.')
        if fst.st_size > MAX_PRE_SUB_ACK_STORE_BYTES:
            raise PolicyConfigurationError('Pre-submission acknowledgments store exceeds maximum size.')
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_PRE_SUB_ACK_STORE_BYTES:
                raise PolicyConfigurationError('Pre-submission acknowledgments store exceeds maximum size.')
            chunks.append(chunk)
        raw_bytes = b''.join(chunks)
    finally:
        os.close(fd)

    if not raw_bytes:
        return []
    raw_lines = raw_bytes.split(b'\n')
    events: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(raw_lines):
        if raw_line.endswith(b'\r'):
            raw_line = raw_line[:-1]
        if not raw_line:
            continue
        is_last = idx == len(raw_lines) - 1
        try:
            text_line = raw_line.decode('utf-8')
        except UnicodeDecodeError as exc:
            if is_last and not raw_bytes.endswith(b'\n'):
                continue
            raise PolicyConfigurationError('Pre-submission acknowledgments store contains invalid UTF-8.') from exc
        try:
            obj = json.loads(text_line, parse_constant=reject_json_constant)
        except PolicyConfigurationError:
            raise
        except (ValueError, RecursionError) as exc:
            if is_last and not raw_bytes.endswith(b'\n'):
                continue
            raise PolicyConfigurationError('Pre-submission acknowledgments store contains corrupt JSON.') from exc
        validate_json_depth(obj, 'Pre-submission acknowledgment entry', max_depth=MAX_JSON_DEPTH)
        events.append(_validate_ack_record(obj))
    return events


def _append_ack_event_locked(lib: Any, event: dict[str, Any]) -> None:
    path = pre_submission_acknowledgments_path(lib)
    path.parent.mkdir(parents=True, exist_ok=True)
    assert_ordinary_path(path.parent, 'Private library state directory', expect_dir=True)
    existed = assert_ordinary_path(path, 'Pre-submission acknowledgments store', expect_dir=False)
    line_bytes = (json.dumps(event, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
    current_size = 0

    if existed:
        flags_rw = os.O_RDWR | _NOFOLLOW | _NONBLOCK
        try:
            fd = os.open(path, flags_rw)
        except OSError as exc:
            raise PolicyConfigurationError(
                f'Pre-submission acknowledgments store could not be opened: {_safe_os_error(exc)}'
            ) from None
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise PolicyConfigurationError('Pre-submission acknowledgments store must be an ordinary file.')
            if fst.st_size == 0:
                _fsync_dir(path.parent)
                current_size = 0
            else:
                if fst.st_size > MAX_PRE_SUB_ACK_STORE_BYTES:
                    raise PolicyConfigurationError('Pre-submission acknowledgments store exceeds maximum size.')
                chunks: list[bytes] = []
                total = 0
                while True:
                    c = os.read(fd, 65536)
                    if not c:
                        break
                    total += len(c)
                    if total > MAX_PRE_SUB_ACK_STORE_BYTES:
                        raise PolicyConfigurationError('Pre-submission acknowledgments store exceeds maximum size.')
                    chunks.append(c)
                existing_bytes = b''.join(chunks)
                current_size = len(existing_bytes)
                if existing_bytes and not existing_bytes.endswith(b'\n'):
                    last_nl = existing_bytes.rfind(b'\n')
                    tail = existing_bytes[last_nl + 1:]
                    valid_tail = False
                    try:
                        parsed = json.loads(tail.decode('utf-8'), parse_constant=reject_json_constant)
                        validate_json_depth(parsed, 'Trailing pre-submission acknowledgment entry', max_depth=MAX_JSON_DEPTH)
                        _validate_ack_record(parsed)
                        valid_tail = True
                    except (UnicodeDecodeError, ValueError, PolicyConfigurationError, RecursionError):
                        valid_tail = False
                    if valid_tail:
                        if current_size + 1 > MAX_PRE_SUB_ACK_STORE_BYTES:
                            raise PolicyConfigurationError('Pre-submission acknowledgments store would exceed maximum size.')
                        os.lseek(fd, 0, os.SEEK_END)
                        os.write(fd, b'\n')
                        current_size += 1
                    else:
                        new_len = last_nl + 1 if last_nl >= 0 else 0
                        os.ftruncate(fd, new_len)
                        current_size = new_len
                    os.fsync(fd)
        finally:
            os.close(fd)

    if current_size + len(line_bytes) > MAX_PRE_SUB_ACK_STORE_BYTES:
        raise PolicyConfigurationError('Pre-submission acknowledgments store would exceed maximum size.')
    flags_w = os.O_WRONLY | os.O_CREAT | os.O_APPEND | _NOFOLLOW | _NONBLOCK
    fd = os.open(path, flags_w, 0o600)
    try:
        if not existed:
            os.chmod(fd, 0o600)
            _fsync_dir(path.parent)
        view = memoryview(line_bytes)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError('Short write to pre-submission acknowledgments store.')
            written += n
        os.fsync(fd)
    finally:
        os.close(fd)


def _materialize_acks(events: Sequence[dict[str, Any]], *, project_id: str | None = None) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for ev in events:
        if project_id is not None and ev.get('project_id') != project_id:
            continue
        if ev['event'] == 'acknowledge':
            aid = ev['acknowledgment_id']
            by_id[aid] = {
                'acknowledgment_id': aid,
                'project_id': ev['project_id'],
                'finding_kind': ev['finding_kind'],
                'target_key': ev['target_key'],
                'target_sha256': ev['target_sha256'],
                'finding_label': ev.get('finding_label', ''),
                'reason': ev['reason'],
                'acknowledged_at': ev.get('created_at', ''),
                'actor': ev.get('actor') or Actor.user().to_dict(),
                'active': True,
                'revoked_at': None,
                'revoke_reason': '',
            }
        elif ev['event'] == 'revoke':
            target_id = ev['target_acknowledgment_id']
            existing = by_id.get(target_id)
            if existing is not None:
                existing['active'] = False
                existing['revoked_at'] = ev.get('created_at', '')
                existing['revoke_reason'] = ev.get('reason', '')
    return list(by_id.values())


def list_pre_submission_acknowledgments(
    lib: Any,
    project_id: str,
    *,
    include_revoked: bool = False,
) -> list[dict[str, Any]]:
    """Return durable pre-submission non-quotation acknowledgments for ``project_id``."""
    cleaned_pid = _clean_id(project_id, 'project')
    store = load_store(lib)
    _require_project(store, cleaned_pid)
    with _work_records_writer(lib):
        events = _load_ack_events_locked(lib)
    items = _materialize_acks(events, project_id=cleaned_pid)
    if not include_revoked:
        items = [it for it in items if it['active']]
    items.sort(key=lambda it: str(it.get('acknowledged_at') or ''), reverse=True)
    return items


def _ack_request_fingerprint(
    *,
    project_id: str,
    finding_kind: str,
    target_key: str,
    target_sha256: str,
    reason: str,
    finding_label: str,
) -> str:
    payload = {
        'project_id': project_id,
        'finding_kind': finding_kind,
        'target_key': target_key,
        'target_sha256': target_sha256,
        'reason': reason,
        'finding_label': finding_label,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    ).hexdigest()


def _revoke_request_fingerprint(
    *,
    project_id: str,
    target_acknowledgment_id: str,
    reason: str,
) -> str:
    payload = {
        'project_id': project_id,
        'target_acknowledgment_id': target_acknowledgment_id,
        'reason': reason,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    ).hexdigest()


def _should_recover_ack_wr_locked(
    lib: Any,
    project: dict[str, Any],
    *,
    event_record: dict[str, Any],
) -> bool:
    if not project.get('work_record_enabled'):
        return False
    if event_record.get('work_record_enabled_at_event') is not True:
        return False
    saved_gen = event_record.get('work_record_generation')
    if isinstance(saved_gen, bool) or not isinstance(saved_gen, int) or saved_gen < 0:
        return False
    return project_work_record_generation_locked(lib, project['id']) == saved_gen


def _recover_missing_ack_wr_entries_locked(
    lib: Any,
    project: dict[str, Any],
    wr_store: Any,
    ack_events: Sequence[dict[str, Any]],
) -> bool:
    """Recover any interrupted ack/revoke chained work-record entries before reading state."""
    if not project.get('work_record_enabled') or project.get('archived'):
        return False
    pid = str(project['id'])
    committed_ids = {e.entry_id for e in wr_store.entries(pid)}
    recovered = False
    for ev in ack_events:
        if ev.get('project_id') != pid:
            continue
        if not _should_recover_ack_wr_locked(lib, project, event_record=ev):
            continue
        ev_kind = ev.get('event')
        ev_id = str(ev.get('acknowledgment_id') or '')
        if not ev_id:
            continue
        raw_actor = ev.get('actor')
        try:
            ev_actor = Actor.from_dict(raw_actor) if raw_actor is not None else Actor.user()
        except ValueError:
            ev_actor = Actor.user()
        ev_producer = str(ev.get('producer') or 'reading_room')
        if ev_kind == 'acknowledge':
            entry_id = stable('wre_psa', pid, ev_id)
            if entry_id not in committed_ids:
                _record_pre_sub_ack_wr_locked(
                    lib,
                    pid,
                    actor=ev_actor,
                    producer=ev_producer,
                    ack_event=ev,
                    entry_id=entry_id,
                )
                committed_ids.add(entry_id)
                recovered = True
        elif ev_kind == 'revoke':
            entry_id = stable('wre_psr', pid, ev_id)
            if entry_id not in committed_ids:
                _record_pre_sub_revoke_wr_locked(
                    lib,
                    pid,
                    actor=ev_actor,
                    producer=ev_producer,
                    revoke_event=ev,
                    entry_id=entry_id,
                )
                committed_ids.add(entry_id)
                recovered = True
    return recovered


def _record_pre_sub_ack_wr_locked(
    lib: Any,
    project_id: str,
    *,
    actor: Actor,
    producer: str,
    ack_event: dict[str, Any],
    entry_id: str,
) -> dict[str, Any] | None:
    label = ack_event.get('finding_label') or ack_event['finding_kind']
    summary = f'Acknowledged ready-to-submit finding ({label}).'
    details: dict[str, Any] = {
        'acknowledgment_id': ack_event['acknowledgment_id'],
        'finding_kind': ack_event['finding_kind'],
        'target_key': ack_event['target_key'],
        'target_sha256': ack_event['target_sha256'],
        'reason': ack_event['reason'],
    }
    if ack_event.get('finding_label'):
        details['finding_label'] = ack_event['finding_label']
    return record_project_activity(
        lib,
        project_id,
        actor=actor,
        entry_type='pre_submission_acknowledged',
        summary=summary,
        details=details,
        producer=producer,
        category='author_work',
        attestation='system_recorded',
        entry_id=entry_id,
        _writer_held=True,
        _idempotent=True,
        _flush_pending=False,
    )


def _record_pre_sub_revoke_wr_locked(
    lib: Any,
    project_id: str,
    *,
    actor: Actor,
    producer: str,
    revoke_event: dict[str, Any],
    entry_id: str,
) -> dict[str, Any] | None:
    target_ack_id = revoke_event['target_acknowledgment_id']
    reason = str(revoke_event.get('reason') or '')
    return record_project_activity(
        lib,
        project_id,
        actor=actor,
        entry_type='pre_submission_acknowledgment_revoked',
        summary=f'Reopened ready-to-submit acknowledgment ({target_ack_id}).',
        details={
            'acknowledgment_id': target_ack_id,
            **({'reason': reason} if reason else {}),
        },
        producer=producer,
        category='author_work',
        attestation='system_recorded',
        entry_id=entry_id,
        _writer_held=True,
        _idempotent=True,
        _flush_pending=False,
    )


def acknowledge_pre_submission_finding(
    lib: Any,
    project_id: str,
    *,
    finding_kind: str,
    target_key: str,
    target_sha256: str,
    reason: str,
    finding_label: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    request_id: str | None = None,
) -> dict[str, Any]:
    """Record a durable, reason-carrying acknowledgment for a non-quotation pre-submission finding."""
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    if resolved_actor.kind != 'user':
        raise ValueError('Acknowledging a ready-to-submit finding requires a user actor, not an agent.')
    cleaned_pid = _clean_id(project_id, 'project')
    cleaned_kind = _validate_finding_kind(finding_kind)
    cleaned_key = validate_line(target_key, 'Target key', maximum=MAX_TARGET_KEY_CHARS, required=True)
    cleaned_sha = _validate_sha256_hex(target_sha256, 'Target SHA-256')
    cleaned_reason = validate_multiline(reason, 'Acknowledgment reason', maximum=MAX_REASON_CHARS, required=True)
    cleaned_label = validate_line(finding_label or '', 'Finding label', maximum=MAX_LABEL_CHARS, required=False)
    cleaned_producer = validate_producer(producer)
    cleaned_request_id = (
        validate_identifier(request_id, 'request')
        if request_id is not None and str(request_id).strip()
        else None
    )

    req_fp = (
        _ack_request_fingerprint(
            project_id=cleaned_pid,
            finding_kind=cleaned_kind,
            target_key=cleaned_key,
            target_sha256=cleaned_sha,
            reason=cleaned_reason,
            finding_label=cleaned_label,
        )
        if cleaned_request_id is not None
        else None
    )

    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        from .usage_migration import recover_pending_migrations_if_needed_locked

        recover_pending_migrations_if_needed_locked(lib)
        store = load_store(lib)
        raw_project = _require_project(store, cleaned_pid)
        if raw_project.get('work_record_pending_delete'):
            _flush_pending_delete_locked(lib, store, raw_project, wr_store)
        elif not raw_project.get('archived') and raw_project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, raw_project, wr_store)

        events = _load_ack_events_locked(lib)
        if cleaned_request_id is not None:
            prior = next(
                (
                    ev for ev in events
                    if ev.get('event') == 'acknowledge'
                    and ev.get('project_id') == cleaned_pid
                    and ev.get('request_id') == cleaned_request_id
                ),
                None,
            )
            if prior is not None:
                if prior.get('request_fingerprint') != req_fp:
                    raise ValueError('That request_id was already used for a different ready-to-submit acknowledgment.')
                project = _decorate_project(store, raw_project)
                wr_entry: dict[str, Any] | None = None
                if _should_recover_ack_wr_locked(lib, project, event_record=prior):
                    entry_id = stable('wre_psa', cleaned_pid, prior['acknowledgment_id'])
                    wr_entry = _find_committed_entry_locked(wr_store, cleaned_pid, entry_id)
                    if wr_entry is None and not project.get('archived'):
                        wr_entry = _record_pre_sub_ack_wr_locked(
                            lib,
                            cleaned_pid,
                            actor=resolved_actor,
                            producer=cleaned_producer,
                            ack_event=prior,
                            entry_id=entry_id,
                        )
                materialized = _materialize_acks(events, project_id=cleaned_pid)
                ack_obj = next(
                    (it for it in materialized if it['acknowledgment_id'] == prior['acknowledgment_id']),
                    None,
                )
                return {
                    'ok': True,
                    'duplicate': True,
                    'acknowledgment': ack_obj,
                    'work_record_entry': wr_entry,
                    'message': 'Acknowledged ready-to-submit finding.',
                }

        project = _preflight_project_activity_locked(
            lib,
            cleaned_pid,
            wr_store,
            require_enabled=False,
            return_disabled=True,
        )
        assert project is not None
        if not project.get('work_record_enabled'):
            ver = wr_store.verify(project['id'])
            if not ver.valid:
                first_msg = ver.issues[0].message if ver.issues else 'Work-record integrity verification failed.'
                raise WorkRecordIntegrityError(
                    f"Project work record for “{project['title']}” failed integrity verification: {first_msg}",
                    verification=ver,
                )

        existing_acks = _materialize_acks(events, project_id=cleaned_pid)
        dup_active = next(
            (
                it for it in existing_acks
                if it['active']
                and it['finding_kind'] == cleaned_kind
                and it['target_key'] == cleaned_key
                and it['target_sha256'] == cleaned_sha
            ),
            None,
        )
        if dup_active is not None:
            wr_entry = None
            prior_ev = next(
                (
                    ev for ev in reversed(events)
                    if ev.get('event') == 'acknowledge'
                    and ev.get('project_id') == cleaned_pid
                    and ev.get('acknowledgment_id') == dup_active['acknowledgment_id']
                ),
                None,
            )
            if prior_ev is not None and _should_recover_ack_wr_locked(lib, project, event_record=prior_ev):
                entry_id = stable('wre_psa', cleaned_pid, dup_active['acknowledgment_id'])
                wr_entry = _find_committed_entry_locked(wr_store, cleaned_pid, entry_id)
                if wr_entry is None and not project.get('archived'):
                    wr_entry = _record_pre_sub_ack_wr_locked(
                        lib,
                        cleaned_pid,
                        actor=resolved_actor,
                        producer=cleaned_producer,
                        ack_event=prior_ev,
                        entry_id=entry_id,
                    )
            return {
                'ok': True,
                'already_acknowledged': True,
                'acknowledgment': dup_active,
                'work_record_entry': wr_entry,
                'message': 'This ready-to-submit finding is already acknowledged for the current state.',
            }

        ack_id = (
            stable('psack', cleaned_pid, cleaned_request_id)
            if cleaned_request_id is not None
            else uid('psack')
        )
        wr_enabled_at_event = bool(project.get('work_record_enabled'))
        wr_gen = project_work_record_generation_locked(lib, cleaned_pid)
        ack_event: dict[str, Any] = {
            'event': 'acknowledge',
            'acknowledgment_id': ack_id,
            'project_id': cleaned_pid,
            'finding_kind': cleaned_kind,
            'target_key': cleaned_key,
            'target_sha256': cleaned_sha,
            'finding_label': cleaned_label,
            'reason': cleaned_reason,
            'actor': resolved_actor.to_dict(),
            'producer': cleaned_producer,
            'created_at': now(),
            'work_record_enabled_at_event': wr_enabled_at_event,
            'work_record_generation': wr_gen,
        }
        if cleaned_request_id is not None:
            ack_event['request_id'] = cleaned_request_id
            ack_event['request_fingerprint'] = req_fp

        _append_ack_event_locked(lib, ack_event)
        events.append(ack_event)

        wr_entry = None
        if project.get('work_record_enabled'):
            entry_id = stable('wre_psa', cleaned_pid, ack_id)
            wr_entry = _record_pre_sub_ack_wr_locked(
                lib,
                cleaned_pid,
                actor=resolved_actor,
                producer=cleaned_producer,
                ack_event=ack_event,
                entry_id=entry_id,
            )

        materialized = _materialize_acks(events, project_id=cleaned_pid)
        ack_obj = next((it for it in materialized if it['acknowledgment_id'] == ack_id), None)
        return {
            'ok': True,
            'acknowledgment': ack_obj,
            'work_record_entry': wr_entry,
            'message': f'Acknowledged ready-to-submit finding ({cleaned_label or cleaned_kind}).',
        }


def revoke_pre_submission_acknowledgment(
    lib: Any,
    project_id: str,
    acknowledgment_id: str,
    *,
    reason: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    request_id: str | None = None,
) -> dict[str, Any]:
    """Reopen an active pre-submission non-quotation acknowledgment."""
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    if resolved_actor.kind != 'user':
        raise ValueError('Reopening a ready-to-submit acknowledgment requires a user actor, not an agent.')
    cleaned_pid = _clean_id(project_id, 'project')
    cleaned_ack_id = validate_identifier(acknowledgment_id, 'acknowledgment')
    cleaned_reason = validate_multiline(reason or '', 'Reopen reason', maximum=MAX_REASON_CHARS, required=False)
    cleaned_producer = validate_producer(producer)
    cleaned_request_id = (
        validate_identifier(request_id, 'request')
        if request_id is not None and str(request_id).strip()
        else None
    )
    req_fp = (
        _revoke_request_fingerprint(
            project_id=cleaned_pid,
            target_acknowledgment_id=cleaned_ack_id,
            reason=cleaned_reason,
        )
        if cleaned_request_id is not None
        else None
    )

    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        from .usage_migration import recover_pending_migrations_if_needed_locked

        recover_pending_migrations_if_needed_locked(lib)
        store = load_store(lib)
        raw_project = _require_project(store, cleaned_pid)
        if raw_project.get('work_record_pending_delete'):
            _flush_pending_delete_locked(lib, store, raw_project, wr_store)
        elif not raw_project.get('archived') and raw_project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, raw_project, wr_store)

        events = _load_ack_events_locked(lib)
        if cleaned_request_id is not None:
            prior = next(
                (
                    ev for ev in events
                    if ev.get('event') == 'revoke'
                    and ev.get('project_id') == cleaned_pid
                    and ev.get('request_id') == cleaned_request_id
                ),
                None,
            )
            if prior is not None:
                if prior.get('request_fingerprint') != req_fp:
                    raise ValueError('That request_id was already used for a different ready-to-submit reopen request.')
                project = _decorate_project(store, raw_project)
                wr_entry: dict[str, Any] | None = None
                if _should_recover_ack_wr_locked(lib, project, event_record=prior):
                    entry_id = stable('wre_psr', cleaned_pid, prior['acknowledgment_id'])
                    wr_entry = _find_committed_entry_locked(wr_store, cleaned_pid, entry_id)
                    if wr_entry is None and not project.get('archived'):
                        wr_entry = _record_pre_sub_revoke_wr_locked(
                            lib,
                            cleaned_pid,
                            actor=resolved_actor,
                            producer=cleaned_producer,
                            revoke_event=prior,
                            entry_id=entry_id,
                        )
                materialized = _materialize_acks(events, project_id=cleaned_pid)
                ack_obj = next(
                    (it for it in materialized if it['acknowledgment_id'] == cleaned_ack_id),
                    None,
                )
                return {
                    'ok': True,
                    'duplicate': True,
                    'acknowledgment': ack_obj,
                    'work_record_entry': wr_entry,
                    'message': 'Reopened ready-to-submit finding.',
                }

        project = _preflight_project_activity_locked(
            lib,
            cleaned_pid,
            wr_store,
            require_enabled=False,
            return_disabled=True,
        )
        assert project is not None
        if not project.get('work_record_enabled'):
            ver = wr_store.verify(project['id'])
            if not ver.valid:
                first_msg = ver.issues[0].message if ver.issues else 'Work-record integrity verification failed.'
                raise WorkRecordIntegrityError(
                    f"Project work record for “{project['title']}” failed integrity verification: {first_msg}",
                    verification=ver,
                )

        materialized = _materialize_acks(events, project_id=cleaned_pid)
        target = next((it for it in materialized if it['acknowledgment_id'] == cleaned_ack_id), None)
        if target is None:
            raise ValueError(f'Unknown ready-to-submit acknowledgment {cleaned_ack_id!r} for this project.')
        if not target['active']:
            wr_entry = None
            prior_rev = next(
                (
                    ev for ev in reversed(events)
                    if ev.get('event') == 'revoke'
                    and ev.get('project_id') == cleaned_pid
                    and ev.get('target_acknowledgment_id') == cleaned_ack_id
                ),
                None,
            )
            if prior_rev is not None and _should_recover_ack_wr_locked(lib, project, event_record=prior_rev):
                entry_id = stable('wre_psr', cleaned_pid, prior_rev['acknowledgment_id'])
                wr_entry = _find_committed_entry_locked(wr_store, cleaned_pid, entry_id)
                if wr_entry is None and not project.get('archived'):
                    wr_entry = _record_pre_sub_revoke_wr_locked(
                        lib,
                        cleaned_pid,
                        actor=resolved_actor,
                        producer=cleaned_producer,
                        revoke_event=prior_rev,
                        entry_id=entry_id,
                    )
            return {
                'ok': True,
                'already_revoked': True,
                'acknowledgment': target,
                'work_record_entry': wr_entry,
                'message': 'This ready-to-submit acknowledgment was already reopened.',
            }

        revoke_id = (
            stable('psrev', cleaned_pid, cleaned_request_id)
            if cleaned_request_id is not None
            else uid('psrev')
        )
        wr_enabled_at_event = bool(project.get('work_record_enabled'))
        wr_gen = project_work_record_generation_locked(lib, cleaned_pid)
        revoke_event: dict[str, Any] = {
            'event': 'revoke',
            'acknowledgment_id': revoke_id,
            'project_id': cleaned_pid,
            'target_acknowledgment_id': cleaned_ack_id,
            'reason': cleaned_reason,
            'actor': resolved_actor.to_dict(),
            'producer': cleaned_producer,
            'created_at': now(),
            'work_record_enabled_at_event': wr_enabled_at_event,
            'work_record_generation': wr_gen,
        }
        if cleaned_request_id is not None:
            revoke_event['request_id'] = cleaned_request_id
            revoke_event['request_fingerprint'] = req_fp

        _append_ack_event_locked(lib, revoke_event)
        events.append(revoke_event)

        wr_entry = None
        if project.get('work_record_enabled'):
            entry_id = stable('wre_psr', cleaned_pid, revoke_id)
            wr_entry = _record_pre_sub_revoke_wr_locked(
                lib,
                cleaned_pid,
                actor=resolved_actor,
                producer=cleaned_producer,
                revoke_event=revoke_event,
                entry_id=entry_id,
            )

        materialized_after = _materialize_acks(events, project_id=cleaned_pid)
        ack_obj = next((it for it in materialized_after if it['acknowledgment_id'] == cleaned_ack_id), None)
        return {
            'ok': True,
            'acknowledgment': ack_obj,
            'work_record_entry': wr_entry,
            'message': 'Reopened pre-submission finding.',
        }


def _reconcile_passes_against_draft(
    wr_store: Any,
    passes: Sequence[dict[str, Any]],
    *,
    cur_extracted: Any,
    cur_sha256: str,
) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for p in passes:
        pass_id = str(p.get('pass_id') or '')
        if p.get('incomplete_batch'):
            summaries.append({
                'pass_id': pass_id,
                'snapshot_id': str(p.get('snapshot_id') or ''),
                'agent_name': str(p.get('agent_name') or ''),
                'producer': str(p.get('producer') or ''),
                'filename': str(p.get('filename') or ''),
                'draft_format': str(p.get('draft_format') or ''),
                'incomplete_batch': True,
                'missing_snapshot': False,
                'total_edits': len(p.get('edits') or []),
                'adopted_count': 0,
                'rejected_count': 0,
                'rewritten_count': 0,
                'ambiguous_count': 0,
                'comment_count': len(p.get('comments') or []),
                'clean_pass': bool(p.get('clean_pass')),
                'outcomes': [],
                'latest_reconciliation_provisional': False,
            })
            continue

        snap_id = str(p.get('snapshot_id') or '')
        if not snap_id:
            summaries.append({
                'pass_id': pass_id,
                'snapshot_id': '',
                'agent_name': str(p.get('agent_name') or ''),
                'producer': str(p.get('producer') or ''),
                'filename': str(p.get('filename') or ''),
                'draft_format': str(p.get('draft_format') or ''),
                'incomplete_batch': False,
                'missing_snapshot': True,
                'error': f'Proofreading pass {pass_id} is missing its draft snapshot reference.',
                'total_edits': len(p.get('edits') or []),
                'adopted_count': 0,
                'rejected_count': 0,
                'rewritten_count': 0,
                'ambiguous_count': 0,
                'comment_count': len(p.get('comments') or []),
                'clean_pass': bool(p.get('clean_pass')),
                'outcomes': [],
                'latest_reconciliation_provisional': False,
            })
            continue

        snap_sha = p.get('content_sha256') or None
        snap_size = p.get('byte_size') if isinstance(p.get('byte_size'), int) else None
        try:
            _, snap_extracted = wr_store.read_archived_snapshot(
                snap_id,
                expected_sha256=snap_sha,
                expected_byte_size=snap_size,
                draft_format=p.get('draft_format') or None,
            )
        except (OSError, ValueError, WorkRecordIntegrityError) as exc:
            summaries.append({
                'pass_id': pass_id,
                'snapshot_id': snap_id,
                'agent_name': str(p.get('agent_name') or ''),
                'producer': str(p.get('producer') or ''),
                'filename': str(p.get('filename') or ''),
                'draft_format': str(p.get('draft_format') or ''),
                'incomplete_batch': False,
                'missing_snapshot': True,
                'error': str(exc),
                'total_edits': len(p.get('edits') or []),
                'adopted_count': 0,
                'rejected_count': 0,
                'rewritten_count': 0,
                'ambiguous_count': 0,
                'comment_count': len(p.get('comments') or []),
                'clean_pass': bool(p.get('clean_pass')),
                'outcomes': [],
                'latest_reconciliation_provisional': False,
            })
            continue

        edits = list(p.get('edits') or [])
        reconciled = reconcile_proofread_edits(
            snapshot_extracted=snap_extracted,
            current_extracted=cur_extracted,
            edits=edits,
        )
        latest_rec = p.get('latest_reconciliation') if isinstance(p.get('latest_reconciliation'), dict) else None
        latest_sha = str(latest_rec.get('current_sha256') or '') if latest_rec else ''
        same_draft_as_rec = bool(latest_sha and latest_sha == cur_sha256)
        edits_by_id = {str(e.get('edit_id') or ''): e for e in edits}

        merged_outcomes: list[dict[str, Any]] = []
        counts = {'adopted': 0, 'rejected': 0, 'rewritten': 0, 'ambiguous': 0}
        for outcome in reconciled['outcomes']:
            eid = str(outcome.get('edit_id') or '')
            prior_edit = edits_by_id.get(eid) or {}
            edit_sha = str(prior_edit.get('confirmed_draft_sha256') or latest_sha or '')
            edit_matches_draft = bool(edit_sha and edit_sha == cur_sha256)
            is_confirmed = bool(prior_edit.get('confirmed')) and (
                edit_matches_draft
                or prior_edit.get('classification') == outcome.get('classification')
            )
            if is_confirmed:
                cls = str(prior_edit.get('classification') or outcome.get('classification'))
                merged = {
                    **outcome,
                    'classification': cls,
                    'reason': str(prior_edit.get('reason') or outcome.get('reason') or 'author_confirmed'),
                    'confirmed': True,
                    'needs_author_confirmation': False,
                    'provisional': False,
                }
            else:
                cls = str(outcome.get('classification') or 'ambiguous')
                merged = dict(outcome)
            if cls in counts:
                counts[cls] += 1
            merged_outcomes.append(merged)

        latest_provisional = bool(
            latest_rec
            and latest_rec.get('decision_kind') == 'reconciliation_observation'
            and not latest_rec.get('confirmed')
        )
        summaries.append({
            'pass_id': pass_id,
            'snapshot_id': snap_id,
            'agent_name': str(p.get('agent_name') or ''),
            'producer': str(p.get('producer') or ''),
            'filename': str(p.get('filename') or ''),
            'draft_format': str(p.get('draft_format') or ''),
            'incomplete_batch': False,
            'missing_snapshot': False,
            'total_edits': len(edits),
            'adopted_count': counts['adopted'],
            'rejected_count': counts['rejected'],
            'rewritten_count': counts['rewritten'],
            'ambiguous_count': counts['ambiguous'],
            'comment_count': len(p.get('comments') or []),
            'clean_pass': bool(p.get('clean_pass')),
            'outcomes': merged_outcomes,
            'latest_reconciliation_provisional': latest_provisional,
        })
    return summaries


def run_pre_submission_check(
    lib: Any,
    project_id: str,
    *,
    file_path: Path | str | None = None,
    raw_bytes: bytes | None = None,
    text: str | None = None,
    fmt: str | None = None,
    filename: str = '',
    agent_name: str | None = None,
    include_assistive_tech: bool | None = None,
    producer: str = 'reading_room',
) -> dict[str, Any]:
    """Run the combined pre-submission check on an exported .docx, .md, or .txt draft."""
    from .agent_checkpoint import PolicyRefusalError, resolve_agent_cli_checkpoint

    cleaned_pid = _clean_id(project_id, 'project')
    cleaned_producer = validate_producer(producer)

    # 1. Agent CLI checkpoint & policy enforcement BEFORE reading draft files.
    checkpoint = resolve_agent_cli_checkpoint(
        lib,
        project_id=cleaned_pid,
        agent_name=agent_name,
        command_name='work-record pre-submission-check',
    )
    if checkpoint is not None:
        checkpoint.enforce_project_policy('work-record pre-submission-check')
        if include_assistive_tech is not None:
            raise PolicyRefusalError(
                command='work-record pre-submission-check',
                rule='author_only_governance',
                scope='author_only',
                policy_source='author_only',
                explanation=(
                    'Toggling the optional assistive-technology disclosure sentence is author-only '
                    'and cannot be changed in Agent CLI mode.'
                ),
                override_allowed=False,
                override_instructions='Run this toggle directly as the author without LIBRARY_AGENT_NAME.',
            )
        actor = checkpoint.actor
    else:
        actor = Actor.user()

    # 2. Verify project exists, is active (not archived), and work record hash chain is intact.
    project = get_project(lib, cleaned_pid)
    if project.get('archived'):
        raise ValueError('Cannot run ready-to-submit check on an archived project. Restore the project first.')

    wr_store = work_record_store(lib)
    pre_ver = wr_store.verify(project['id'])
    if not pre_ver.valid:
        first_msg = pre_ver.issues[0].message if pre_ver.issues else 'Work-record integrity verification failed.'
        raise WorkRecordIntegrityError(
            f"Cannot run ready-to-submit check on a tampered Project work record for “{project['title']}”: {first_msg}",
            verification=pre_ver,
        )

    # 3. Read & validate draft input cleanly without symlinks or size-limit bypasses.
    if file_path is not None:
        loaded_bytes, draft_sha256, _, draft_format, _, draft_filename = read_draft_source_file(file_path)
        size_limit = MAX_DOCX_BYTES if draft_format == 'docx' else MAX_TEXT_DRAFT_BYTES
        if len(loaded_bytes) > size_limit:
            raise QuotationCheckError(
                f'Draft file exceeds the {size_limit:,}-byte safety size limit for .{draft_format} files.'
            )
        cur_extracted = extract_draft_text(loaded_bytes, draft_format)
        check_bytes: bytes | None = loaded_bytes
        check_text: str | None = None
    elif raw_bytes is not None:
        if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) == 0:
            raise QuotationCheckError('Submitted draft file is empty.')
        loaded_bytes = bytes(raw_bytes)
        cleaned_fmt = (fmt or 'auto').strip().lower()
        if cleaned_fmt in ('', 'auto'):
            if not filename:
                raise QuotationCheckError('Specify draft filename or format (.docx, .md, or .txt).')
            draft_format = normalize_draft_format(filename)
        elif cleaned_fmt == 'markdown':
            draft_format = 'md'
        elif cleaned_fmt in ('docx', 'md', 'txt'):
            draft_format = cleaned_fmt  # type: ignore[assignment]
        else:
            raise QuotationCheckError('Draft format must be docx, md, or txt.')
        size_limit = MAX_DOCX_BYTES if draft_format == 'docx' else MAX_TEXT_DRAFT_BYTES
        if len(loaded_bytes) > size_limit:
            raise QuotationCheckError(
                f'Draft file exceeds the {size_limit:,}-byte safety size limit for .{draft_format} files.'
            )
        cur_extracted = extract_draft_text(loaded_bytes, draft_format)
        draft_sha256 = hashlib.sha256(loaded_bytes).hexdigest()
        draft_filename = Path(filename).name if filename else f'draft.{draft_format}'
        check_bytes = loaded_bytes
        check_text = None
    elif text is not None:
        if not isinstance(text, str) or not text.strip():
            raise QuotationCheckError('Provide draft text or a .docx, .md, or .txt file to check.')
        cleaned_fmt = (fmt or 'md').strip().lower()
        if cleaned_fmt in ('', 'auto', 'markdown', 'md'):
            draft_format = 'md'
        elif cleaned_fmt == 'txt':
            draft_format = 'txt'
        else:
            raise QuotationCheckError('Inline draft text only supports Markdown (.md) or plain text (.txt).')
        encoded_text = text.encode('utf-8')
        if len(encoded_text) > MAX_TEXT_DRAFT_BYTES:
            raise QuotationCheckError(
                f'Draft text exceeds the {MAX_TEXT_DRAFT_BYTES:,}-byte safety size limit.'
            )
        cur_extracted = extract_draft_text(encoded_text, draft_format)
        draft_sha256 = hashlib.sha256(encoded_text).hexdigest()
        draft_filename = Path(filename).name if filename else f'draft.{draft_format}'
        loaded_bytes = encoded_text
        check_bytes = None
        check_text = text
    else:
        raise ValueError('Provide --draft (or draft file/text) for ready-to-submit check.')

    # 4. Run quotation check and footnote bibliographic-fact check on the exact same draft bytes/text.
    raw_quotation_report = check_quotations(
        lib,
        raw_bytes=check_bytes,
        text=check_text,
        fmt=draft_format,
        filename=draft_filename,
        project_id=project['id'],
    )
    from .footnote_check import check_footnotes

    footnote_report = check_footnotes(
        lib,
        raw_bytes=check_bytes,
        text=check_text,
        fmt=draft_format,
        filename=draft_filename,
        project_id=project['id'],
        quotation_report=raw_quotation_report,
    )
    quotation_report = (
        checkpoint.apply_quotation_check_bounds(raw_quotation_report)
        if checkpoint is not None
        else raw_quotation_report
    )

    # 5. Update optional per-project assistive-tech preference if explicitly requested by author
    #    (must happen outside _work_records_writer because set_project_assistive_technology_disclosure
    #    acquires the shared writer lock).
    if include_assistive_tech is not None:
        project = set_project_assistive_technology_disclosure(
            lib,
            project['id'],
            enabled=bool(include_assistive_tech),
        )

    # 6. Atomically load work-record state, verify chain/policy, build report, and append entry
    #    inside _work_records_writer so snapshots cannot drift from pending flushes or writes.
    recorded_entry: dict[str, Any] | None = None
    with _work_records_writer(lib):
        live_project = _preflight_project_activity_locked(
            lib,
            project['id'],
            wr_store,
            require_enabled=False,
            return_disabled=True,
        )
        assert live_project is not None
        live_ver = wr_store.verify(live_project['id'])
        if not live_ver.valid:
            first_msg = live_ver.issues[0].message if live_ver.issues else 'Work-record integrity verification failed.'
            raise WorkRecordIntegrityError(
                f"Cannot run ready-to-submit check on a tampered Project work record for “{live_project['title']}”: {first_msg}",
                verification=live_ver,
            )
        if checkpoint is not None:
            checkpoint.recheck_pre_submission_policy_locked(live_project)

        ack_events = _load_ack_events_locked(lib)
        _recover_missing_ack_wr_entries_locked(lib, live_project, wr_store, ack_events)

        entries = wr_store.entries(live_project['id'])
        passes = derive_proofreading_passes(entries)
        proofread_summaries = _reconcile_passes_against_draft(
            wr_store,
            passes,
            cur_extracted=cur_extracted,
            cur_sha256=draft_sha256,
        )
        notes_state = derive_work_notes(entries)
        conv_links = derive_conversation_links(entries)
        att_state = derive_evidence_attachments(entries)
        tallies = compute_ai_activity_tallies(entries)

        linked_ids = {str(c.get('conversation_id') or '') for c in conv_links['linked']}
        try:
            all_convs = wr_store.list_conversations(verify_content=False)
            available_conv_count = sum(
                1
                for item in all_convs
                if item.get('conversation_id') not in linked_ids and item.get('integrity_valid') is not False
            )
        except (OSError, ValueError):
            available_conv_count = 0

        pre_sub_acks = [
            it for it in _materialize_acks(ack_events, project_id=live_project['id']) if it['active']
        ]
        include_assistive_pref = bool(live_project.get('include_assistive_technology_disclosure', False))

        report = build_pre_submission_report(
            project=live_project,
            draft_info={
                'filename': draft_filename,
                'format': draft_format,
                'sha256': draft_sha256,
                'byte_size': len(loaded_bytes),
            },
            quotation_report=quotation_report,
            footnote_report=footnote_report,
            proofread_summaries=proofread_summaries,
            pending_work_notes=notes_state['pending'],
            tallies=tallies,
            linked_conversations=conv_links['linked'],
            linked_attachments=att_state['linked'],
            available_conversations_count=available_conv_count,
            pre_submission_acks=pre_sub_acks,
            work_record_enabled=bool(live_project.get('work_record_enabled')),
            work_record_verification=live_ver.to_dict(),
            include_assistive_technology_disclosure=include_assistive_pref,
        )

        if live_project.get('work_record_enabled'):
            counts = report['counts']
            disclosure_info = report['disclosure_draft']
            entry_details: dict[str, Any] = {
                'draft_filename': draft_filename,
                'draft_format': draft_format,
                'draft_sha256': draft_sha256,
                'draft_byte_size': len(loaded_bytes),
                'ready': bool(report['ready']),
                'blocking_count': int(counts['blocking_count']),
                'acknowledged_count': int(counts['acknowledged_count']),
                'total_findings': int(counts['total_findings']),
                'quotation_count': int(counts['total_quotations']),
                'quotation_open_discrepancies': int(counts['quotation_open_discrepancies']),
                'footnote_count': int(counts['total_footnotes']),
                'footnote_open_mismatches': int(counts['footnote_open_mismatches']),
                'footnote_uncertain_count': int(counts['footnote_uncertain_count']),
                'footnote_not_in_library_count': int(counts['footnote_not_in_library_count']),
                'proofread_pass_count': int(counts['proofread_pass_count']),
                'pending_work_note_count': int(counts['pending_work_note_count']),
                'agent_cli_action_count': int(counts['agent_cli_action_count']),
                'linked_conversation_count': int(counts['linked_conversation_count']),
                'external_chat_attachment_count': int(counts['external_chat_attachment_count']),
                'has_ai_assistance': bool(disclosure_info['has_ai_assistance']),
                'include_assistive_technology_disclosure': bool(
                    disclosure_info['include_assistive_technology_disclosure']
                ),
                'disclosure_draft': str(disclosure_info['text']),
            }
            if disclosure_info.get('course_ai_level'):
                entry_details['course_ai_level'] = str(disclosure_info['course_ai_level'])
            status_word = 'ready (soft gate)' if report['ready'] else f"{counts['blocking_count']} blocking item(s)"
            entry_category = 'ai_assistance' if actor.kind == 'agent' else 'record_event'
            appended = wr_store.append(
                live_project['id'],
                actor=actor,
                entry_type='pre_submission_check',
                category=entry_category,
                attestation='system_recorded',
                producer=cleaned_producer,
                summary=(
                    f'Ran ready-to-submit check on “{draft_filename}”: '
                    f'{status_word}, {counts["total_quotations"]} quotation(s) checked.'
                ),
                details=entry_details,
            )
            recorded_entry = appended.to_dict()

    result = {
        **report,
        'work_record_recorded': recorded_entry is not None,
        'work_record_entry': recorded_entry,
    }
    if checkpoint is not None:
        result = checkpoint.apply_pre_submission_bounds(result)
    return result


__all__ = [
    'PRE_SUBMISSION_ACKS_FILENAME',
    'acknowledge_pre_submission_finding',
    'list_pre_submission_acknowledgments',
    'pre_submission_acknowledgments_path',
    'revoke_pre_submission_acknowledgment',
    'run_pre_submission_check',
]
