"""Service layer for the guided, resumable per-project 'Finish and submit' flow.

Persists per-project checklist state locally under ``.library/finish-submit/``
(mode ``0o600``, ordinary-path checked, atomic replace + fsync), builds the
deterministic local AI disclosure template (zero AI calls), and orchestrates
existing Ready-to-submit check, Record stamp, Submission seal, and Record packet
machinery without making any network calls.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Any, Literal, Mapping
from urllib.parse import quote

from .ai_policy import (
    MAX_JSON_DEPTH,
    PolicyConfigurationError,
    _fsync_dir,
    _safe_os_error,
    assert_ordinary_path,
    reject_json_constant,
    validate_json_depth,
)
from .assistant.project_chat import (
    PrivateChatStorageError,
    list_project_chats,
    reconcile_project_chat_journal,
)
from .pre_submission_check import (
    list_pre_submission_acknowledgments,
    run_pre_submission_check,
)
from .projects import (
    ProjectNotFoundError,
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
    list_quotation_acknowledgments,
)
from .storage import now, stable
from .studio import (
    find_latest_download_draft,
    read_downloads_draft,
)
from .work_record import (
    Actor,
    DISCLOSURE_REFERENCE_PREFIX,
    FINISH_SUBMIT_STATUS_LABELS,
    FINISH_SUBMIT_STEP_IDS,
    MAX_DISCLOSURE_TEXT,
    MAX_FINGERPRINT_NOTE,
    MAX_SUBMISSION_BYTES,
    MAX_SUBMISSION_NOTE,
    SEAL_UPLOAD_EXACT_FILE_NOTICE,
    STAMP_TIMING_ONE_SENTENCE,
    WorkRecordEntry,
    WorkRecordIntegrityError,
    build_guided_disclosure_template,
    build_mailto_stamp_href,
    collect_providers_models_levels,
    derive_assistant_chats,
    derive_conversation_links,
    derive_evidence_attachments,
    derive_latest_disclosure_entry,
    derive_pre_seal_stamps,
    derive_proofreading_passes,
    derive_submission_seals,
    derive_work_notes,
    format_disclosure_reference_line,
    summarize_proofreading_decisions,
    validate_disclosure_text,
    validate_identifier,
    validate_multiline,
    validate_producer,
)
from .work_records import (
    _find_committed_entry_locked,
    _flush_pending_delete_locked,
    _flush_pending_governance_locked,
    _preflight_project_activity_locked,
    _work_records_writer,
    produce_work_record_fingerprint,
    project_work_record_generation_locked,
    record_project_activity,
    seal_project_submission,
    work_record_store,
)

FINISH_SUBMIT_DIRNAME = 'finish-submit'
FINISH_SUBMIT_SCHEMA_VERSION = 1
MAX_FINISH_STATE_BYTES = 2 * 1024 * 1024
MAX_VERIFIER_HTML_BYTES = 16 * 1024 * 1024
MAX_DISCLOSURE_REQUEST_HISTORY = 64

_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)

STEP_ACTIONS: tuple[str, ...] = (
    'skip',
    'unskip',
    'mark_copied',
    'mark_emailed',
    'mark_packet_saved',
    'set_active',
)


def finish_submit_dir(lib: Any) -> Path:
    return Path(lib.state) / FINISH_SUBMIT_DIRNAME


def finish_submit_state_path(lib: Any, project_id: str) -> Path:
    cleaned_pid = _clean_id(project_id, 'project')
    if '..' in cleaned_pid or '/' in cleaned_pid or '\\' in cleaned_pid:
        raise ValueError('Invalid project identifier.')
    return finish_submit_dir(lib) / f'{cleaned_pid}.json'


def _default_persisted_state(project_id: str, *, generation: int) -> dict[str, Any]:
    return {
        'schema_version': FINISH_SUBMIT_SCHEMA_VERSION,
        'project_id': project_id,
        'work_record_generation': generation,
        'updated_at': '',
        'last_active_step': 'ready_check',
        'steps': {
            'ready_check': {
                'skipped': False,
                'skipped_at': None,
                'last_checked_at': None,
                'last_report_summary': None,
            },
            'disclosure': {
                'skipped': False,
                'skipped_at': None,
                'final_text': '',
                'saved_at': None,
                'saved_entry_id': None,
                'saved_work_record_head_seq': None,
                'saved_template_sha256': '',
                'customized': False,
                'last_request_id': None,
                'last_request_fingerprint': None,
                'request_history': {},
            },
            'stamp': {
                'skipped': False,
                'skipped_at': None,
                'stamped_at': None,
                'stamp_entry_id': None,
                'stamp_seq': None,
                'copied_at': None,
                'emailed_at': None,
            },
            'seal': {
                'skipped': False,
                'skipped_at': None,
                'last_submission_id': None,
                'sealed_at': None,
                'sealed_filename': None,
            },
            'packet': {
                'skipped': False,
                'skipped_at': None,
                'last_exported_at': None,
                'last_export_scope': 'all',
                'last_export_submission_id': None,
                'last_export_head_seq': None,
            },
        },
    }


def _opt_str(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, str):
        s = val.strip()
        return s if s else None
    raise PolicyConfigurationError('Finish-and-submit state contains a non-text field.')


def _opt_nonneg_int(val: Any) -> int | None:
    if val is None:
        return None
    if type(val) is int and val >= 0:
        return val
    raise PolicyConfigurationError('Finish-and-submit state contains an invalid integer field.')


def _validate_persisted_state(raw: Any, project_id: str, *, current_generation: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise PolicyConfigurationError('Finish-and-submit state must be a JSON object.')
    if type(raw.get('schema_version')) is not int or raw.get('schema_version') != FINISH_SUBMIT_SCHEMA_VERSION:
        raise PolicyConfigurationError('Unsupported finish-and-submit state schema version.')
    if raw.get('project_id') != project_id:
        raise PolicyConfigurationError('Finish-and-submit state project_id mismatch.')
    saved_gen = raw.get('work_record_generation')
    if type(saved_gen) is not int or saved_gen < 0:
        raise PolicyConfigurationError('Finish-and-submit state has invalid work_record_generation.')
    last_step = raw.get('last_active_step', 'ready_check')
    if not isinstance(last_step, str) or last_step not in FINISH_SUBMIT_STEP_IDS:
        last_step = 'ready_check'
    raw_steps = raw.get('steps')
    if not isinstance(raw_steps, dict):
        raise PolicyConfigurationError('Finish-and-submit state steps must be an object.')

    base = _default_persisted_state(project_id, generation=current_generation)
    base['updated_at'] = str(raw.get('updated_at') or '') if isinstance(raw.get('updated_at'), str) else ''
    base['last_active_step'] = last_step

    same_generation = saved_gen == current_generation

    for sid in FINISH_SUBMIT_STEP_IDS:
        raw_s = raw_steps.get(sid)
        if raw_s is None:
            continue
        if not isinstance(raw_s, dict):
            raise PolicyConfigurationError(f'Finish-and-submit step {sid!r} must be an object.')
        skipped = raw_s.get('skipped', False)
        if not isinstance(skipped, bool):
            raise PolicyConfigurationError(f'Finish-and-submit step {sid!r} skipped flag must be boolean.')
        base['steps'][sid]['skipped'] = skipped
        base['steps'][sid]['skipped_at'] = _opt_str(raw_s.get('skipped_at'))

        if sid == 'ready_check':
            base['steps'][sid]['last_checked_at'] = _opt_str(raw_s.get('last_checked_at'))
            summary = raw_s.get('last_report_summary')
            if summary is not None and not isinstance(summary, dict):
                raise PolicyConfigurationError('Finish-and-submit ready_check summary must be an object.')
            if summary is not None and same_generation:
                base['steps'][sid]['last_report_summary'] = dict(summary)
        elif sid == 'disclosure':
            final_text = raw_s.get('final_text', '')
            if not isinstance(final_text, str):
                raise PolicyConfigurationError('Finish-and-submit disclosure final_text must be text.')
            saved_at = _opt_str(raw_s.get('saved_at'))
            customized = raw_s.get('customized', False)
            if not isinstance(customized, bool):
                raise PolicyConfigurationError('Finish-and-submit disclosure customized flag must be boolean.')
            tpl_sha = raw_s.get('saved_template_sha256', '')
            if not isinstance(tpl_sha, str):
                raise PolicyConfigurationError('Finish-and-submit disclosure saved_template_sha256 must be text.')
            last_req_id = _opt_str(raw_s.get('last_request_id'))
            last_req_fp = _opt_str(raw_s.get('last_request_fingerprint'))
            saved_eid = _opt_str(raw_s.get('saved_entry_id'))
            saved_head_seq = _opt_nonneg_int(raw_s.get('saved_work_record_head_seq'))
            raw_hist = raw_s.get('request_history', {})
            if raw_hist is None:
                raw_hist = {}
            if not isinstance(raw_hist, dict):
                raise PolicyConfigurationError('Finish-and-submit disclosure request_history must be an object.')
            parsed_hist: dict[str, dict[str, Any]] = {}
            for req_k, req_v in raw_hist.items():
                if not isinstance(req_k, str) or not req_k.strip() or not isinstance(req_v, dict):
                    raise PolicyConfigurationError('Finish-and-submit disclosure request_history entry is invalid.')
                fp_val = _opt_str(req_v.get('fingerprint'))
                if not fp_val:
                    raise PolicyConfigurationError('Finish-and-submit disclosure request_history fingerprint is missing.')
                parsed_hist[req_k.strip()] = {
                    'fingerprint': fp_val,
                    'entry_id': _opt_str(req_v.get('entry_id')),
                }
            if len(parsed_hist) > MAX_DISCLOSURE_REQUEST_HISTORY:
                keep_keys = list(parsed_hist.keys())[-MAX_DISCLOSURE_REQUEST_HISTORY:]
                parsed_hist = {k: parsed_hist[k] for k in keep_keys}
            if same_generation:
                base['steps'][sid]['final_text'] = final_text
                base['steps'][sid]['saved_at'] = saved_at
                base['steps'][sid]['customized'] = customized
                base['steps'][sid]['saved_template_sha256'] = tpl_sha
                base['steps'][sid]['last_request_id'] = last_req_id
                base['steps'][sid]['last_request_fingerprint'] = last_req_fp
                base['steps'][sid]['request_history'] = parsed_hist
                base['steps'][sid]['saved_entry_id'] = saved_eid
                base['steps'][sid]['saved_work_record_head_seq'] = saved_head_seq
        elif sid == 'stamp':
            if same_generation:
                base['steps'][sid]['stamped_at'] = _opt_str(raw_s.get('stamped_at'))
                base['steps'][sid]['stamp_entry_id'] = _opt_str(raw_s.get('stamp_entry_id'))
                base['steps'][sid]['stamp_seq'] = _opt_nonneg_int(raw_s.get('stamp_seq'))
                base['steps'][sid]['copied_at'] = _opt_str(raw_s.get('copied_at'))
                base['steps'][sid]['emailed_at'] = _opt_str(raw_s.get('emailed_at'))
        elif sid == 'seal':
            if same_generation:
                base['steps'][sid]['last_submission_id'] = _opt_str(raw_s.get('last_submission_id'))
                base['steps'][sid]['sealed_at'] = _opt_str(raw_s.get('sealed_at'))
                base['steps'][sid]['sealed_filename'] = _opt_str(raw_s.get('sealed_filename'))
        elif sid == 'packet':
            if same_generation:
                base['steps'][sid]['last_exported_at'] = _opt_str(raw_s.get('last_exported_at'))
                scope_raw = raw_s.get('last_export_scope', 'all')
                if not isinstance(scope_raw, str):
                    raise PolicyConfigurationError('Finish-and-submit packet last_export_scope must be text.')
                base['steps'][sid]['last_export_scope'] = scope_raw.strip() or 'all'
                base['steps'][sid]['last_export_submission_id'] = _opt_str(raw_s.get('last_export_submission_id'))
                base['steps'][sid]['last_export_head_seq'] = _opt_nonneg_int(raw_s.get('last_export_head_seq'))

    return base


def _load_finish_state_locked(lib: Any, project_id: str, *, current_generation: int) -> dict[str, Any]:
    base_dir = finish_submit_dir(lib)
    if not assert_ordinary_path(Path(lib.state), 'Private library state directory', expect_dir=True):
        return _default_persisted_state(project_id, generation=current_generation)
    if not assert_ordinary_path(base_dir, 'Finish-and-submit state directory', expect_dir=True):
        return _default_persisted_state(project_id, generation=current_generation)
    path = finish_submit_state_path(lib, project_id)
    if not assert_ordinary_path(path, 'Finish-and-submit state file', expect_dir=False):
        return _default_persisted_state(project_id, generation=current_generation)

    flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return _default_persisted_state(project_id, generation=current_generation)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PolicyConfigurationError('Finish-and-submit state file must not be a symlink.') from None
        raise PolicyConfigurationError(
            f'Finish-and-submit state file could not be opened safely: {_safe_os_error(exc)}'
        ) from None

    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise PolicyConfigurationError('Finish-and-submit state file must be an ordinary file.')
        if fst.st_size > MAX_FINISH_STATE_BYTES:
            raise PolicyConfigurationError('Finish-and-submit state file exceeds safety size limit.')
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FINISH_STATE_BYTES:
                raise PolicyConfigurationError('Finish-and-submit state file exceeds safety size limit.')
            chunks.append(chunk)
        raw_bytes = b''.join(chunks)
    finally:
        os.close(fd)

    if not raw_bytes:
        raise PolicyConfigurationError('Finish-and-submit state file is empty or corrupt.')
    try:
        raw_text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise PolicyConfigurationError('Finish-and-submit state file contains invalid UTF-8.') from exc
    try:
        parsed = json.loads(raw_text, parse_constant=reject_json_constant)
    except PolicyConfigurationError:
        raise
    except (ValueError, RecursionError) as exc:
        raise PolicyConfigurationError('Finish-and-submit state file contains corrupt JSON.') from exc
    validate_json_depth(parsed, 'Finish-and-submit state', max_depth=MAX_JSON_DEPTH)
    return _validate_persisted_state(parsed, project_id, current_generation=current_generation)


def _save_finish_state_locked(lib: Any, project_id: str, state: dict[str, Any]) -> None:
    state_root = Path(lib.state)
    state_root.mkdir(parents=True, exist_ok=True)
    assert_ordinary_path(state_root, 'Private library state directory', expect_dir=True)
    base_dir = finish_submit_dir(lib)
    dir_existed = assert_ordinary_path(base_dir, 'Finish-and-submit state directory', expect_dir=True)
    if not dir_existed:
        base_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(base_dir, 0o700)
        _fsync_dir(state_root)
    assert_ordinary_path(base_dir, 'Finish-and-submit state directory', expect_dir=True)

    target = finish_submit_state_path(lib, project_id)
    assert_ordinary_path(target, 'Finish-and-submit state file', expect_dir=False)

    payload = {
        **state,
        'schema_version': FINISH_SUBMIT_SCHEMA_VERSION,
        'project_id': project_id,
        'updated_at': now(),
    }
    encoded = (json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
    if len(encoded) > MAX_FINISH_STATE_BYTES:
        raise ValueError('Finish-and-submit state exceeds maximum allowed size.')

    fd, tmp_name = tempfile.mkstemp(prefix=f'.{project_id}.', suffix='.tmp', dir=str(base_dir))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(fd, 0o600)
        view = memoryview(encoded)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError('Short write to finish-and-submit state file.')
            written += n
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    else:
        os.close(fd)

    try:
        os.replace(tmp_path, target)
        _fsync_dir(base_dir)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _compact_check_summary_from_report(
    report: Mapping[str, Any],
    *,
    checked_at: str,
    actor_kind: str = 'user',
) -> dict[str, Any]:
    draft = report.get('draft') if isinstance(report.get('draft'), Mapping) else {}
    counts = report.get('counts') if isinstance(report.get('counts'), Mapping) else {}
    raw_findings = report.get('findings') if isinstance(report.get('findings'), list) else []
    other_blocking: list[dict[str, str]] = []
    footnote_blocking: list[dict[str, str]] = []
    quotation_blocking: list[dict[str, str]] = []
    for item in raw_findings:
        if not isinstance(item, Mapping):
            continue
        blocks_when_open = (
            bool(item['blocks_when_open'])
            if 'blocks_when_open' in item
            else bool(item.get('blocking') is True or item.get('acknowledged') is True)
        )
        if not blocks_when_open:
            continue
        sec = str(item.get('section') or '')
        kind = str(item.get('kind') or '')
        target = item.get('target') if isinstance(item.get('target'), Mapping) else {}
        if sec == 'quotations':
            quotation_blocking.append({
                'finding_id': str(item.get('finding_id') or ''),
                'quote_sha256': str(target.get('quote_sha256') or ''),
                'locator_sha256': str(target.get('locator_sha256') or ''),
                'issue_status': str(target.get('issue_status') or kind),
            })
            continue
        finding_info = {
            'finding_id': str(item.get('finding_id') or ''),
            'kind': kind,
            'title': str(item.get('title') or ''),
            'summary': str(item.get('summary') or ''),
            'target_key': str(target.get('target_key') or item.get('target_key') or ''),
            'target_sha256': str(target.get('target_sha256') or item.get('target_sha256') or ''),
        }
        if sec == 'footnotes':
            footnote_blocking.append(finding_info)
            continue
        if kind in (
            'pending_work_note',
            'proofread_ambiguous_edit',
            'proofread_incomplete_batch',
        ):
            continue
        other_blocking.append(finding_info)
    wr_entry = report.get('work_record_entry') if isinstance(report.get('work_record_entry'), Mapping) else None
    entry_seq = int(wr_entry['seq']) if wr_entry and isinstance(wr_entry.get('seq'), int) else None
    entry_id = str(wr_entry.get('entry_id') or '') if wr_entry else ''
    return {
        'checked': True,
        'checked_at': checked_at,
        'actor_kind': actor_kind,
        'entry_seq': entry_seq,
        'entry_id': entry_id,
        'draft_filename': str(draft.get('filename') or 'Draft'),
        'draft_format': str(draft.get('format') or ''),
        'draft_sha256': str(draft.get('sha256') or ''),
        'ready': bool(report.get('ready', False)),
        'blocking_count': int(counts.get('blocking_count', 0)),
        'acknowledged_count': int(counts.get('acknowledged_count', 0)),
        'total_findings': int(counts.get('total_findings', 0)),
        'quotation_count': int(counts.get('total_quotations', 0)),
        'quotation_open_discrepancies': int(counts.get('quotation_open_discrepancies', 0)),
        'footnote_count': int(counts.get('total_footnotes', 0)),
        'footnote_open_mismatches': int(counts.get('footnote_open_mismatches', 0)),
        'footnote_uncertain_count': int(counts.get('footnote_uncertain_count', 0)),
        'footnote_not_in_library_count': int(counts.get('footnote_not_in_library_count', 0)),
        'pending_work_note_count': int(counts.get('pending_work_note_count', 0)),
        'quotation_blocking_findings': quotation_blocking,
        'footnote_blocking_findings': footnote_blocking,
        'other_blocking_findings': other_blocking,
        'spoken_summary': str(report.get('spoken_summary') or ''),
    }


def _compact_check_summary_from_entry(entry: Any) -> dict[str, Any]:
    det = entry.details if isinstance(entry.details, dict) else {}
    return {
        'checked': True,
        'checked_at': str(entry.timestamp),
        'actor_kind': str(entry.actor.kind),
        'entry_seq': int(entry.seq),
        'entry_id': str(entry.entry_id),
        'draft_filename': str(det.get('draft_filename') or 'Draft'),
        'draft_format': str(det.get('draft_format') or ''),
        'draft_sha256': str(det.get('draft_sha256') or ''),
        'ready': bool(det.get('ready', False)),
        'blocking_count': int(det.get('blocking_count', 0)),
        'acknowledged_count': int(det.get('acknowledged_count', 0)),
        'total_findings': int(det.get('total_findings', 0)),
        'quotation_count': int(det.get('quotation_count', 0)),
        'quotation_open_discrepancies': int(det.get('quotation_open_discrepancies', 0)),
        'footnote_count': int(det.get('footnote_count', 0)),
        'footnote_open_mismatches': int(det.get('footnote_open_mismatches', 0)),
        'footnote_uncertain_count': int(det.get('footnote_uncertain_count', 0)),
        'footnote_not_in_library_count': int(det.get('footnote_not_in_library_count', 0)),
        'pending_work_note_count': int(det.get('pending_work_note_count', 0)),
        'spoken_summary': str(entry.summary or ''),
    }


def _lookup_disclosure_request_history(
    disc_state: Mapping[str, Any],
    request_id: str,
) -> dict[str, Any] | None:
    hist = disc_state.get('request_history')
    if isinstance(hist, Mapping) and request_id in hist and isinstance(hist[request_id], Mapping):
        return dict(hist[request_id])
    if disc_state.get('last_request_id') == request_id:
        return {
            'fingerprint': disc_state.get('last_request_fingerprint'),
            'entry_id': disc_state.get('saved_entry_id'),
        }
    return None


def _record_disclosure_request_history(
    disc_state: Mapping[str, Any],
    *,
    request_id: str | None,
    req_fp: str | None,
    entry_id: str | None,
) -> dict[str, dict[str, Any]]:
    raw_hist = disc_state.get('request_history')
    hist: dict[str, dict[str, Any]] = {}
    if isinstance(raw_hist, Mapping):
        for k, v in raw_hist.items():
            if isinstance(k, str) and isinstance(v, Mapping) and v.get('fingerprint'):
                hist[k] = {
                    'fingerprint': str(v['fingerprint']),
                    'entry_id': str(v['entry_id']) if v.get('entry_id') else None,
                }
    if request_id and req_fp:
        hist.pop(request_id, None)
        hist[request_id] = {'fingerprint': req_fp, 'entry_id': entry_id}
        if len(hist) > MAX_DISCLOSURE_REQUEST_HISTORY:
            keep = list(hist.keys())[-MAX_DISCLOSURE_REQUEST_HISTORY:]
            hist = {k: hist[k] for k in keep}
    return hist


def _disclosure_request_fingerprint(
    *,
    project_id: str,
    disclosure_text: str,
    include_assistive_tech: bool | None,
) -> str:
    payload = {
        'project_id': project_id,
        'disclosure_text': disclosure_text,
        'include_assistive_tech': include_assistive_tech,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    ).hexdigest()


def _format_needs_attention_reason(items: list[str], fallback: str) -> str:
    cleaned = [x.strip() for x in items if x.strip()]
    if not cleaned:
        return fallback
    return ' '.join(cleaned)


def resolve_verifier_html_path() -> Path:
    """Resolve the standalone no-install verifier HTML file safely (source checkout or wheel)."""
    pkg_dir = Path(__file__).resolve().parent
    candidates = (
        pkg_dir.parents[1] / 'examples' / 'work-record-verifier.html',
        pkg_dir / 'static' / 'work-record-verifier.html',
    )
    for candidate in candidates:
        try:
            st = os.lstat(candidate)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            return candidate
    raise FileNotFoundError('Standalone offline verifier page (work-record-verifier.html) is not available.')


def read_verifier_html_bytes() -> bytes:
    """Read the standalone offline verifier HTML safely without following symlinks."""
    path = resolve_verifier_html_path()
    flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f'Could not open offline verifier page: {_safe_os_error(exc)}') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Offline verifier page must be an ordinary regular file.')
        if st.st_size > MAX_VERIFIER_HTML_BYTES:
            raise ValueError('Offline verifier page exceeds safety size limit.')
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_VERIFIER_HTML_BYTES:
                raise ValueError('Offline verifier page exceeds safety size limit.')
            chunks.append(chunk)
        return b''.join(chunks)
    finally:
        os.close(fd)


def finish_submit_page_data(lib: Any, project_id: str) -> dict[str, Any]:
    """Assemble the complete, read-only state for the guided Finish and submit checklist page."""
    cleaned_pid = _clean_id(project_id, 'project')
    project = get_project(lib, cleaned_pid)
    reconcile_project_chat_journal(lib, project['id'], tolerate_sqlite_error=True)

    wr_store = work_record_store(lib)
    wr_enabled = bool(project.get('work_record_enabled'))
    archived = bool(project.get('archived'))
    include_assistive = bool(project.get('include_assistive_technology_disclosure', False))

    wr_verification_unavailable = False
    wr_error = ''
    entries: list[WorkRecordEntry] = []
    ver_dict: dict[str, Any] = {
        'record_id': project['id'],
        'valid': True,
        'status': 'empty',
        'entry_count': 0,
        'head_seq': 0,
        'head_hash': '0' * 64,
        'issues': [],
    }
    export_scopes: list[str] = []
    inspected_latest_submission: dict[str, Any] | None = None
    try:
        inspected = wr_store.inspect(project['id'])
        raw_ver = inspected.get('verification')
        if isinstance(raw_ver, dict):
            ver_dict = raw_ver
        raw_scopes = inspected.get('export_scopes')
        if isinstance(raw_scopes, list):
            export_scopes = [str(s) for s in raw_scopes if isinstance(s, str) and s.strip()]
        if ver_dict.get('valid') is not False:
            raw_entries = inspected.get('entries')
            if isinstance(raw_entries, list):
                entries = [
                    WorkRecordEntry.from_dict(item)
                    for item in raw_entries
                    if isinstance(item, dict)
                ]
            raw_latest_sub = inspected.get('latest_submission')
            if isinstance(raw_latest_sub, dict):
                inspected_latest_submission = dict(raw_latest_sub)
    except (OSError, ValueError, WorkRecordIntegrityError) as exc:
        wr_verification_unavailable = True
        wr_error = _safe_os_error(exc) if isinstance(exc, OSError) else str(exc)

    with _work_records_writer(lib):
        current_gen = project_work_record_generation_locked(lib, project['id'])
        state_unavailable = False
        state_error = ''
        try:
            persisted = _load_finish_state_locked(lib, project['id'], current_generation=current_gen)
        except (OSError, ValueError, PolicyConfigurationError) as exc:
            state_unavailable = True
            state_error = _safe_os_error(exc) if isinstance(exc, OSError) else str(exc)
            persisted = _default_persisted_state(project['id'], generation=current_gen)

    tampered = not wr_verification_unavailable and ver_dict.get('valid') is False
    record_untrusted = wr_verification_unavailable or tampered
    head_seq = int(ver_dict.get('head_seq') or 0)
    entry_count = int(ver_dict.get('entry_count') or 0)

    # Derive live project evidence from work record
    notes_state = derive_work_notes(entries)
    passes = derive_proofreading_passes(entries)
    proof_summary = summarize_proofreading_decisions(passes)
    assistant_chats = derive_assistant_chats(entries)
    conv_links = derive_conversation_links(entries)
    attachments_state = derive_evidence_attachments(entries)
    seals_state = derive_submission_seals(entries)
    stamps_state = derive_pre_seal_stamps(entries)
    latest_disclosure_entry = derive_latest_disclosure_entry(entries)
    providers_models_levels = collect_providers_models_levels(
        entries,
        assistant_chats=assistant_chats,
        passes=passes,
    )

    # Unrecorded project chats (only relevant when work record is disabled)
    unrecorded_chat_count = 0
    unrecorded_chats_unavailable = False
    try:
        all_proj_chats = list_project_chats(lib, project['id'])
        recorded_chat_ids = {str(c['chat_id']) for c in assistant_chats['chats']}
        unrecorded_chat_count = sum(
            1 for c in all_proj_chats
            if str(c.get('id') or '') not in recorded_chat_ids and int(c.get('recorded_turn_count', 0)) == 0
        )
    except (PrivateChatStorageError, OSError, ValueError):
        unrecorded_chats_unavailable = True

    # Latest Ready-to-submit check summary (prefer newest between chained entry and persisted state)
    latest_check_entry = None
    for entry in entries:
        if entry.entry_type == 'pre_submission_check':
            latest_check_entry = entry

    persisted_check = persisted['steps']['ready_check'].get('last_report_summary')
    check_summary: dict[str, Any] = {
        'checked': False,
        'checked_at': None,
        'draft_filename': '',
        'draft_format': '',
        'draft_sha256': '',
        'ready': False,
        'blocking_count': 0,
        'acknowledged_count': 0,
        'total_findings': 0,
        'quotation_count': 0,
        'quotation_open_discrepancies': 0,
        'footnote_count': 0,
        'footnote_open_mismatches': 0,
        'footnote_uncertain_count': 0,
        'footnote_not_in_library_count': 0,
        'spoken_summary': '',
    }
    entry_check_summary = _compact_check_summary_from_entry(latest_check_entry) if latest_check_entry is not None else None
    if entry_check_summary and isinstance(persisted_check, dict) and persisted_check.get('checked'):
        e_seq = entry_check_summary.get('entry_seq')
        p_seq = persisted_check.get('entry_seq')
        e_ts = str(entry_check_summary.get('checked_at') or '')
        p_ts = str(persisted_check.get('checked_at') or '')
        if p_seq is not None and e_seq is not None and int(p_seq) == int(e_seq):
            check_summary = {
                **entry_check_summary,
                **persisted_check,
                'entry_seq': e_seq,
                'entry_id': entry_check_summary.get('entry_id', ''),
                'actor_kind': entry_check_summary.get('actor_kind', 'user'),
            }
        elif (
            p_seq is None
            and e_seq is not None
            and p_ts >= e_ts
            and persisted_check.get('draft_sha256') == entry_check_summary.get('draft_sha256')
        ):
            check_summary = {
                **entry_check_summary,
                **persisted_check,
                'entry_seq': e_seq,
                'entry_id': entry_check_summary.get('entry_id', ''),
                'actor_kind': entry_check_summary.get('actor_kind', 'user'),
            }
        elif p_ts > e_ts:
            check_summary = {**check_summary, **persisted_check}
        else:
            check_summary = entry_check_summary
    elif entry_check_summary:
        check_summary = entry_check_summary
    elif isinstance(persisted_check, dict) and persisted_check.get('checked'):
        check_summary = {**check_summary, **persisted_check}

    # Build deterministic local AI disclosure template (ZERO AI calls!)
    # Never present an unreadable or tampered work record as zero AI activity.
    if record_untrusted:
        disclosure_template: dict[str, Any] = {
            'unavailable': True,
            'text': '',
            'template_sha256': '',
            'sentence_count': 0,
            'has_ai_assistance': False,
            'author_work_first': True,
            'record_limits_included': True,
            'limits_statement': (
                'Work-record verification failed or is unavailable; an AI disclosure draft cannot '
                'be generated until the project work record is verified.'
            ),
            'course_ai_level': None,
            'course_ai_level_source': None,
            'include_assistive_technology_disclosure': include_assistive,
            'facts': {
                'work_record_enabled': wr_enabled,
                'author_work': {},
                'activities_used': [],
                'assistant_chat_count': 0,
                'assistant_chat_turn_count': 0,
                'assistant_chat_branch_count': 0,
                'assistant_chat_policy_decline_count': 0,
                'agent_pre_sub_check_count': 0,
                'linked_conversation_count': 0,
                'external_chat_attachment_count': 0,
                'agent_cli_action_count': 0,
                'manual_ai_count': 0,
                'manual_tools': [],
                'named_agents': [],
                'providers_models_levels': [],
                'proofreading': proof_summary,
                'read_aloud_count': 0,
            },
        }
    else:
        disclosure_template = build_guided_disclosure_template(
            project=project,
            entries=entries,
            work_record_enabled=wr_enabled,
            include_assistive_technology_disclosure=include_assistive,
            latest_check_summary=check_summary if check_summary['checked'] else None,
        )

    # Resolve saved final disclosure wording in sequence order across Step 2, chain disclosure, and seals
    persisted_disc = persisted['steps']['disclosure']
    latest_submission = (
        inspected_latest_submission
        if inspected_latest_submission is not None
        else seals_state['latest_submission']
    )
    saved_final_text = str(persisted_disc.get('final_text') or '').strip() if not record_untrusted else ''
    saved_disc_at = persisted_disc.get('saved_at') if not record_untrusted else None
    saved_disc_entry_id = persisted_disc.get('saved_entry_id') if not record_untrusted else None
    saved_disc_seq = persisted_disc.get('saved_work_record_head_seq') if not record_untrusted else None
    saved_customized = bool(persisted_disc.get('customized', False)) if not record_untrusted else False
    saved_template_sha = str(persisted_disc.get('saved_template_sha256') or '') if not record_untrusted else ''
    saved_from_local_only = bool(saved_final_text and saved_disc_seq is None)

    if not record_untrusted:
        if latest_disclosure_entry is not None:
            entry_seq = int(latest_disclosure_entry['seq'])
            entry_ts = str(latest_disclosure_entry.get('timestamp') or '')
            use_chain_disc = False
            if not saved_final_text:
                use_chain_disc = True
            elif saved_disc_seq is not None and entry_seq > int(saved_disc_seq):
                use_chain_disc = True
            elif saved_from_local_only and entry_ts and (not saved_disc_at or entry_ts > str(saved_disc_at)):
                use_chain_disc = True
            if use_chain_disc:
                saved_final_text = latest_disclosure_entry['disclosure_text']
                saved_disc_at = entry_ts
                saved_disc_entry_id = latest_disclosure_entry['entry_id']
                saved_disc_seq = entry_seq
                saved_customized = bool(latest_disclosure_entry.get('customized', True))
                saved_template_sha = str(latest_disclosure_entry.get('template_sha256') or '')
                saved_from_local_only = False

        if isinstance(latest_submission, dict):
            seal_disc = str(latest_submission.get('disclosure_text') or '').strip()
            seal_seq = int(latest_submission['seq']) if latest_submission.get('seq') else 0
            seal_ts = str(latest_submission.get('timestamp') or '')
            if seal_disc and seal_seq > 0:
                use_seal_disc = False
                if not saved_final_text:
                    use_seal_disc = True
                elif saved_disc_seq is not None and seal_seq > int(saved_disc_seq):
                    use_seal_disc = True
                elif saved_from_local_only and seal_ts and (not saved_disc_at or seal_ts >= str(saved_disc_at)):
                    use_seal_disc = True
                if use_seal_disc:
                    saved_final_text = seal_disc
                    saved_disc_at = seal_ts or None
                    saved_disc_entry_id = str(latest_submission.get('entry_id') or '') or None
                    saved_disc_seq = seal_seq
                    saved_customized = seal_disc != disclosure_template['text']
                    saved_template_sha = ''
                    saved_from_local_only = False

    disclosure_has_saved = bool(saved_final_text) and not record_untrusted
    template_changed_since_save = bool(
        disclosure_has_saved
        and saved_template_sha
        and saved_template_sha != disclosure_template['template_sha256']
    )

    # Latest pre-seal Record stamp (bind copy/email markers strictly to matching stamp_entry_id)
    latest_pre_seal_stamp = stamps_state['latest_pre_seal_stamp']
    stamp_info: dict[str, Any] | None = None
    newer_work_since_stamp = False
    if latest_pre_seal_stamp is not None and latest_pre_seal_stamp.get('copy_line'):
        stamp_seq = int(latest_pre_seal_stamp['seq'])
        stamp_line = str(latest_pre_seal_stamp['fingerprint'])
        copy_line = str(latest_pre_seal_stamp['copy_line'])
        spoken = str(latest_pre_seal_stamp.get('spoken_summary') or '')
        mailto_href = build_mailto_stamp_href(
            project_title=str(project.get('title') or project['id']),
            stamp_line=stamp_line,
            spoken_summary=spoken,
        )
        # Newer substantive entries (anything after stamp other than submission_seal and post-seal stamp)
        newer_work_since_stamp = any(
            e.seq > stamp_seq
            and e.entry_type not in ('submission_seal', 'record_fingerprint_shared')
            for e in entries
        )
        persisted_stamp_id = persisted['steps']['stamp'].get('stamp_entry_id')
        markers_match_stamp = bool(
            persisted_stamp_id and persisted_stamp_id == latest_pre_seal_stamp['entry_id']
        )
        stamp_info = {
            **latest_pre_seal_stamp,
            'copy_line': copy_line,
            'mailto_href': mailto_href,
            'copied_at': persisted['steps']['stamp'].get('copied_at') if markers_match_stamp else None,
            'emailed_at': persisted['steps']['stamp'].get('emailed_at') if markers_match_stamp else None,
            'newer_work_since_stamp': newer_work_since_stamp,
        }

    # Submission seal & reseal detection (strictly sequence-ordered)
    latest_seal_seq = int(latest_submission['seq']) if isinstance(latest_submission, dict) and latest_submission.get('seq') else 0
    reseal_reasons: list[str] = []
    if isinstance(latest_submission, dict):
        if latest_disclosure_entry is not None and int(latest_disclosure_entry['seq']) > latest_seal_seq:
            reseal_reasons.append('AI disclosure wording was updated after the last seal.')
        elif (
            saved_from_local_only
            and disclosure_has_saved
            and saved_final_text != str(latest_submission.get('disclosure_text') or '')
            and saved_disc_at
            and latest_submission.get('timestamp')
            and str(saved_disc_at) > str(latest_submission['timestamp'])
        ):
            reseal_reasons.append('Saved AI disclosure wording was updated after the last seal.')
        if latest_pre_seal_stamp is not None and int(latest_pre_seal_stamp['seq']) > latest_seal_seq:
            reseal_reasons.append('A newer pre-seal Record stamp was created after the last seal.')
        if latest_check_entry is not None and int(latest_check_entry.seq) > latest_seal_seq:
            reseal_reasons.append('A newer ready-to-submit check ran after the last seal.')
        elif (
            check_summary['checked']
            and not check_summary.get('entry_seq')
            and check_summary.get('checked_at')
            and latest_submission.get('timestamp')
            and str(check_summary['checked_at']) > str(latest_submission['timestamp'])
        ):
            reseal_reasons.append('A newer ready-to-submit check ran after the last seal.')
    reseal_recommended = bool(reseal_reasons)

    # Step 5 packet freshness
    packet_state = persisted['steps']['packet']
    last_exported_at = packet_state.get('last_exported_at')
    last_export_sub_id = packet_state.get('last_export_submission_id')
    last_export_head_seq = packet_state.get('last_export_head_seq')
    current_sub_id = str(latest_submission.get('submission_id') or '') if isinstance(latest_submission, dict) else None
    packet_outdated = False
    if last_exported_at:
        if current_sub_id and last_export_sub_id != current_sub_id:
            packet_outdated = True
        elif last_export_head_seq is not None and head_seq > last_export_head_seq:
            packet_outdated = True

    # Active pre-submission & quotation acknowledgments for live evaluation of Step 1 blocking findings
    acked_finding_keys: set[tuple[str, str, str]] = set()
    acked_quotation_keys: set[tuple[str, str, str]] = set()
    if not record_untrusted:
        try:
            for ack in list_pre_submission_acknowledgments(lib, project['id']):
                acked_finding_keys.add((
                    str(ack.get('finding_kind') or ''),
                    str(ack.get('target_key') or ''),
                    str(ack.get('target_sha256') or ''),
                ))
        except (OSError, ValueError, PolicyConfigurationError):
            pass
        try:
            for qack in list_quotation_acknowledgments(lib, project['id']):
                acked_quotation_keys.add((
                    str(qack.get('quote_sha256') or ''),
                    str(qack.get('locator_sha256') or ''),
                    str(qack.get('issue_status') or ''),
                ))
        except (OSError, ValueError, PolicyConfigurationError):
            pass

    # Compute exact statuses ('done' | 'needs_attention' | 'skipped') for all 5 steps
    # Step 1: Ready-to-submit check
    open_quotation_issues = 0
    open_footnote_issues = 0
    if check_summary['checked']:
        raw_q_blocking = check_summary.get('quotation_blocking_findings')
        if isinstance(raw_q_blocking, list):
            open_quotation_issues = sum(
                1
                for qf in raw_q_blocking
                if isinstance(qf, Mapping)
                and (
                    str(qf.get('quote_sha256') or ''),
                    str(qf.get('locator_sha256') or ''),
                    str(qf.get('issue_status') or ''),
                )
                not in acked_quotation_keys
            )
            check_summary['quotation_open_discrepancies'] = open_quotation_issues
        else:
            open_quotation_issues = int(check_summary.get('quotation_open_discrepancies', 0))

        raw_fn_blocking = check_summary.get('footnote_blocking_findings')
        if isinstance(raw_fn_blocking, list):
            open_footnote_issues = sum(
                1
                for fnf in raw_fn_blocking
                if isinstance(fnf, Mapping)
                and (
                    str(fnf.get('kind') or ''),
                    str(fnf.get('target_key') or ''),
                    str(fnf.get('target_sha256') or ''),
                )
                not in acked_finding_keys
            )
            check_summary['footnote_open_mismatches'] = open_footnote_issues
        else:
            open_footnote_issues = int(check_summary.get('footnote_open_mismatches', 0))
    undecided_edits = int(proof_summary['undecided'])
    unreviewed_studio_notes = int(proof_summary['studio_notes_unreviewed'])
    incomplete_passes = int(proof_summary['incomplete_passes'])
    pending_notes_count = len(notes_state['pending'])
    external_chat_att_count = sum(
        1 for a in attachments_state['linked'] if a.get('kind') == 'external_chat'
    )

    step1_skipped = bool(persisted['steps']['ready_check']['skipped'])
    if step1_skipped:
        step1_status: Literal['done', 'needs_attention', 'skipped'] = 'skipped'
        step1_reason = 'You chose to skip the ready-to-submit check for now.'
    elif record_untrusted:
        step1_status = 'needs_attention'
        step1_reason = 'Work-record integrity verification failed or is unavailable; inspect the record before continuing.'
    else:
        step1_issues: list[str] = []
        if not check_summary['checked']:
            step1_issues.append('Run the ready-to-submit check on your exported draft.')
        else:
            if open_quotation_issues > 0:
                step1_issues.append(
                    f"{open_quotation_issues} open quotation "
                    f"{'discrepancy remains' if open_quotation_issues == 1 else 'discrepancies remain'}."
                )
            if open_footnote_issues > 0:
                step1_issues.append(
                    f"{open_footnote_issues} open footnote bibliographic "
                    f"{'mismatch remains' if open_footnote_issues == 1 else 'mismatches remain'}."
                )
            raw_other = check_summary.get('other_blocking_findings')
            if isinstance(raw_other, list):
                for finding in raw_other:
                    if not isinstance(finding, Mapping):
                        continue
                    f_kind = str(finding.get('kind') or '')
                    f_key = str(finding.get('target_key') or '')
                    f_sha = str(finding.get('target_sha256') or '')
                    if (f_kind, f_key, f_sha) in acked_finding_keys:
                        continue
                    if f_kind == 'missing_ai_chat_evidence' and (
                        len(conv_links['linked']) > 0 or external_chat_att_count > 0
                    ):
                        continue
                    f_summary = str(finding.get('summary') or finding.get('title') or '').strip()
                    step1_issues.append(f_summary or 'An unresolved blocking finding remains from the ready-to-submit check.')
            elif not check_summary.get('ready', False):
                at_check_blocking = int(check_summary.get('blocking_count', 0))
                at_check_pending = int(check_summary.get('pending_work_note_count', 0))
                accounted = open_quotation_issues + open_footnote_issues + at_check_pending + undecided_edits + incomplete_passes
                residual = max(0, at_check_blocking - accounted)
                if residual > 0:
                    step1_issues.append(
                        f"The latest ready-to-submit check reported {residual} other unresolved blocking "
                        f"{'finding' if residual == 1 else 'findings'}; review or re-run the check."
                    )
        if undecided_edits > 0:
            step1_issues.append(
                f"{undecided_edits} proofreading {'suggestion is' if undecided_edits == 1 else 'suggestions are'} still undecided."
            )
        if unreviewed_studio_notes > 0:
            step1_issues.append(
                f"{unreviewed_studio_notes} proofreading style or substantive "
                f"{'note is' if unreviewed_studio_notes == 1 else 'notes are'} still unreviewed."
            )
        if incomplete_passes > 0:
            step1_issues.append(
                f"{incomplete_passes} proofreading {'pass is' if incomplete_passes == 1 else 'passes are'} incomplete."
            )
        if pending_notes_count > 0:
            step1_issues.append(
                f"{pending_notes_count} agent-dictated Work {'note is' if pending_notes_count == 1 else 'notes are'} still unconfirmed."
            )

        if not step1_issues:
            step1_status = 'done'
            step1_reason = (
                f"Checked {check_summary['draft_filename']}: no open quotation/citation issues, "
                'undecided proofreading suggestions, unconfirmed Work notes, or other blocking findings remain.'
            )
        else:
            step1_status = 'needs_attention'
            step1_reason = _format_needs_attention_reason(
                step1_issues,
                'Run the ready-to-submit check on your draft.',
            )

    # Step 2: AI disclosure
    step2_skipped = bool(persisted['steps']['disclosure']['skipped'])
    if step2_skipped:
        step2_status: Literal['done', 'needs_attention', 'skipped'] = 'skipped'
        step2_reason = 'You chose to skip saving an AI disclosure for now.'
    elif record_untrusted:
        step2_status = 'needs_attention'
        step2_reason = (
            'Work-record verification failed or is unavailable; resolve the work-record issue '
            'before generating or saving an AI disclosure.'
        )
    elif disclosure_has_saved:
        step2_status = 'done'
        step2_reason = (
            'Final AI disclosure wording is saved. New project activity occurred since saving — review if needed.'
            if template_changed_since_save
            else 'Final AI disclosure wording is saved.'
        )
    else:
        step2_status = 'needs_attention'
        step2_reason = 'Review the local template draft, edit as needed, and save your final wording.'

    # Step 3: Protect your record's timing (optional)
    step3_skipped = bool(persisted['steps']['stamp']['skipped'])
    if step3_skipped:
        step3_status: Literal['done', 'needs_attention', 'skipped'] = 'skipped'
        step3_reason = 'Skipped (optional). You can still create a Record stamp before sealing if you change your mind.'
    elif stamp_info is not None:
        step3_status = 'done'
        step3_reason = (
            'Record stamp created. Newer work has been recorded since this stamp; create a fresh stamp before exporting if you want it included.'
            if newer_work_since_stamp
            else 'Record stamp created and ready to paste into your disclosure or email to yourself.'
        )
    else:
        step3_status = 'needs_attention'
        step3_reason = 'Optional: create a Record stamp before exporting your final file, or skip this step.'

    # Step 4: Seal the file you're turning in
    step4_skipped = bool(persisted['steps']['seal']['skipped'])
    if step4_skipped:
        step4_status: Literal['done', 'needs_attention', 'skipped'] = 'skipped'
        step4_reason = 'Skipped for now. Return here to seal the exact exported .docx or .pdf file before submitting.'
    elif isinstance(latest_submission, dict) and not reseal_recommended and not latest_submission.get('integrity_error'):
        step4_status = 'done'
        if latest_submission.get('has_submitted_file'):
            step4_reason = (
                f"Sealed {latest_submission.get('raw_filename')}. {SEAL_UPLOAD_EXACT_FILE_NOTICE}"
            )
        else:
            step4_reason = 'Sealed work record without an attached file. You can reseal with a file anytime.'
    elif isinstance(latest_submission, dict) and reseal_recommended:
        step4_status = 'needs_attention'
        step4_reason = ' '.join(reseal_reasons) + ' Export the updated file and seal it again.'
    elif isinstance(latest_submission, dict) and latest_submission.get('integrity_error'):
        step4_status = 'needs_attention'
        step4_reason = 'The archived submission file reported an integrity issue; seal a fresh copy.'
    else:
        step4_status = 'needs_attention'
        step4_reason = 'Export your final .docx or .pdf from your editor, then seal that exact file here.'

    # Step 5: Save the Record packet
    step5_skipped = bool(persisted['steps']['packet']['skipped'])
    if step5_skipped:
        step5_status: Literal['done', 'needs_attention', 'skipped'] = 'skipped'
        step5_reason = 'Skipped for now. You can save your Record packet anytime.'
    elif last_exported_at and not packet_outdated:
        step5_status = 'done'
        step5_reason = 'Record packet saved for the latest work record state.'
    elif last_exported_at and packet_outdated:
        step5_status = 'needs_attention'
        step5_reason = 'Your work record or sealed file changed since you last saved the Record packet. Save an updated packet.'
    else:
        step5_status = 'needs_attention'
        step5_reason = 'Save your Record packet (.zip) containing the readable report and plain-language How to check page.'

    steps_payload: list[dict[str, Any]] = [
        {
            'id': 'ready_check',
            'number': 1,
            'title': 'Ready-to-submit check',
            'optional': False,
            'status': step1_status,
            'status_label': FINISH_SUBMIT_STATUS_LABELS[step1_status],
            'status_reason': step1_reason,
            'skipped': step1_skipped,
        },
        {
            'id': 'disclosure',
            'number': 2,
            'title': 'AI disclosure',
            'optional': False,
            'status': step2_status,
            'status_label': FINISH_SUBMIT_STATUS_LABELS[step2_status],
            'status_reason': step2_reason,
            'skipped': step2_skipped,
        },
        {
            'id': 'stamp',
            'number': 3,
            'title': "Protect your record's timing (optional)",
            'optional': True,
            'status': step3_status,
            'status_label': FINISH_SUBMIT_STATUS_LABELS[step3_status],
            'status_reason': step3_reason,
            'skipped': step3_skipped,
        },
        {
            'id': 'seal',
            'number': 4,
            'title': "Seal the file you're turning in",
            'optional': False,
            'status': step4_status,
            'status_label': FINISH_SUBMIT_STATUS_LABELS[step4_status],
            'status_reason': step4_reason,
            'skipped': step4_skipped,
        },
        {
            'id': 'packet',
            'number': 5,
            'title': 'Save the Record packet',
            'optional': False,
            'status': step5_status,
            'status_label': FINISH_SUBMIT_STATUS_LABELS[step5_status],
            'status_reason': step5_reason,
            'skipped': step5_skipped,
        },
    ]

    completed_count = sum(1 for item in steps_payload if item['status'] == 'done')
    skipped_count = sum(1 for item in steps_payload if item['status'] == 'skipped')
    first_attention = next((item['id'] for item in steps_payload if item['status'] == 'needs_attention'), 'packet')

    # Latest draft in Downloads (read-only local inspection for Step 1 convenience)
    downloads_preview = find_latest_download_draft(lib)

    return {
        'project': project,
        'work_record_enabled': wr_enabled,
        'work_record_valid': bool(ver_dict.get('valid', True)) and not wr_verification_unavailable,
        'work_record_status': str(ver_dict.get('status') or 'empty'),
        'work_record_entry_count': entry_count,
        'work_record_head_seq': head_seq,
        'work_record_verification_unavailable': wr_verification_unavailable,
        'work_record_error': wr_error,
        'state_unavailable': state_unavailable,
        'state_error': state_error,
        'archived': archived,
        'steps': steps_payload,
        'completed_count': completed_count,
        'skipped_count': skipped_count,
        'total_steps': len(steps_payload),
        'resume_step': first_attention,
        'last_active_step': persisted.get('last_active_step', 'ready_check'),
        'order_guidance': {
            'sequence': ['stamp', 'paste', 'export', 'seal'],
            'summary': (
                'Order when protecting timing: (1) create your Record stamp in Step 3, '
                '(2) paste the Work record reference line at the end of your AI disclosure in Google Docs, '
                '(3) export your final .docx or .pdf, and (4) seal that exact exported file in Step 4.'
            ),
            'seal_notice': SEAL_UPLOAD_EXACT_FILE_NOTICE,
            'stamp_explanation': STAMP_TIMING_ONE_SENTENCE,
        },
        'ready_check': {
            'quotations': check_summary,
            'proofreading': proof_summary,
            'work_notes': {
                'confirmed_count': len(notes_state['confirmed']),
                'pending_count': pending_notes_count,
                'dismissed_count': len(notes_state['dismissed']),
                'pending': [
                    {
                        'note_id': str(n.get('note_id') or ''),
                        'note_category': str(n.get('note_category') or ''),
                        'note_category_label': str(n.get('note_category_label') or n.get('note_category') or 'Work note'),
                        'note_date': str(n.get('note_date') or ''),
                        'text': str(n.get('text') or ''),
                        'dictated_by': str((n.get('created_by') or {}).get('name') or 'Agent'),
                    }
                    for n in notes_state['pending']
                ],
            },
            'project_chats': {
                'chat_count': int(assistant_chats['chat_count']),
                'total_turns': int(assistant_chats['total_turns']),
                'user_turn_count': int(assistant_chats['user_turn_count']),
                'assistant_turn_count': int(assistant_chats['assistant_turn_count']),
                'branch_count': int(assistant_chats['branch_event_count']),
                'interrupted_or_failed_count': int(assistant_chats['interrupted_or_failed_count']),
                'policy_decline_count': int(assistant_chats['policy_decline_count']),
                'unrecorded_chat_count': unrecorded_chat_count,
                'unrecorded_chats_unavailable': unrecorded_chats_unavailable,
                'linked_conversation_count': len(conv_links['linked']),
                'external_chat_attachment_count': sum(
                    1 for a in attachments_state['linked'] if a.get('kind') == 'external_chat'
                ),
                'providers_models_levels': providers_models_levels,
            },
            'latest_download': downloads_preview,
        },
        'disclosure': {
            'template': disclosure_template,
            'final_text': saved_final_text,
            'draft_text': '' if record_untrusted else (saved_final_text if disclosure_has_saved else disclosure_template['text']),
            'saved': disclosure_has_saved,
            'saved_at': saved_disc_at,
            'saved_entry_id': saved_disc_entry_id,
            'saved_seq': saved_disc_seq,
            'customized': saved_customized,
            'template_changed_since_save': template_changed_since_save,
            'include_assistive_technology_disclosure': include_assistive,
        },
        'stamp': {
            'explanation': STAMP_TIMING_ONE_SENTENCE,
            'reference_prefix': DISCLOSURE_REFERENCE_PREFIX,
            'can_stamp': wr_enabled and not archived and not tampered and entry_count > 0,
            'latest_pre_seal': stamp_info,
            'pre_seal_count': len(stamps_state['pre_seal_stamps']),
            'post_seal_count': len(stamps_state['post_seal_stamps']),
        },
        'seal': {
            'upload_exact_notice': SEAL_UPLOAD_EXACT_FILE_NOTICE,
            'can_seal': wr_enabled and not archived and not tampered,
            'latest_submission': latest_submission,
            'submission_count': int(seals_state['count']),
            'reseal_recommended': reseal_recommended,
            'reseal_reasons': reseal_reasons,
        },
        'packet': {
            'last_exported_at': last_exported_at,
            'last_export_scope': packet_state.get('last_export_scope', 'all'),
            'last_export_submission_id': last_export_sub_id,
            'last_export_head_seq': last_export_head_seq,
            'outdated': packet_outdated,
            'export_scopes': export_scopes,
            'verifier_download_url': f"/projects/{quote(str(project['id']), safe='')}/finish/verifier",
            'packet_download_url': f"/projects/{quote(str(project['id']), safe='')}/work-record/export-bundle",
        },
        'upload_limits': {
            'docx_bytes': MAX_DOCX_BYTES,
            'text_bytes': MAX_TEXT_DRAFT_BYTES,
            'submission_bytes': MAX_DOCX_BYTES,
        },
        'message': '',
        'error': '',
    }


def finish_submit_run_check(
    lib: Any,
    project_id: str,
    *,
    draft_source: str = 'upload',
    raw_bytes: bytes | None = None,
    text: str | None = None,
    file_path: Path | str | None = None,
    fmt: str | None = None,
    filename: str = '',
    download_filename: str | None = None,
    expected_mtime_ns: int | str | None = None,
    expected_size: int | str | None = None,
    include_assistive_tech: bool | None = None,
    producer: str = 'reading_room_ui',
) -> dict[str, Any]:
    """Run Step 1 Ready-to-submit check via existing machinery and persist checklist state."""
    cleaned_pid = _clean_id(project_id, 'project')
    get_project(lib, cleaned_pid)
    with _work_records_writer(lib):
        gen_pre = project_work_record_generation_locked(lib, cleaned_pid)
        _load_finish_state_locked(lib, cleaned_pid, current_generation=gen_pre)
    if draft_source == 'downloads':
        if not download_filename or not str(download_filename).strip():
            raise ValueError('Choose a draft file from Downloads before running the check.')
        loaded_bytes, clean_name, clean_fmt, _meta = read_downloads_draft(
            lib,
            str(download_filename),
            expected_mtime_ns=expected_mtime_ns,
            expected_size=expected_size,
        )
        raw_bytes = loaded_bytes
        filename = clean_name
        fmt = clean_fmt
        text = None
        file_path = None

    report = run_pre_submission_check(
        lib,
        cleaned_pid,
        file_path=file_path,
        raw_bytes=raw_bytes,
        text=text,
        fmt=fmt,
        filename=filename,
        include_assistive_tech=include_assistive_tech,
        producer=producer,
    )
    checked_at = now()
    compact_summary = _compact_check_summary_from_report(report, checked_at=checked_at)

    with _work_records_writer(lib):
        gen = project_work_record_generation_locked(lib, cleaned_pid)
        if gen == gen_pre:
            state = _load_finish_state_locked(lib, cleaned_pid, current_generation=gen)
            state['last_active_step'] = 'ready_check'
            state['steps']['ready_check']['skipped'] = False
            state['steps']['ready_check']['skipped_at'] = None
            state['steps']['ready_check']['last_checked_at'] = checked_at
            state['steps']['ready_check']['last_report_summary'] = compact_summary
            _save_finish_state_locked(lib, cleaned_pid, state)

    page_state = finish_submit_page_data(lib, cleaned_pid)
    counts = report.get('counts') or {}
    blocking = int(counts.get('blocking_count', 0))
    status_phrase = (
        'Ready (no open blocking items)'
        if report.get('ready')
        else f"{blocking} open blocking {'item' if blocking == 1 else 'items'}"
    )
    return {
        'ok': True,
        'message': f"Ready-to-submit check finished for {report['draft']['filename']}: {status_phrase}.",
        'report': report,
        'state': page_state,
    }


def finish_submit_save_disclosure(
    lib: Any,
    project_id: str,
    *,
    disclosure_text: str,
    include_assistive_tech: bool | None = None,
    request_id: str | None = None,
    producer: str = 'reading_room_ui',
) -> dict[str, Any]:
    """Save the author's finalized AI disclosure wording (local state + work record entry)."""
    cleaned_pid = _clean_id(project_id, 'project')
    cleaned_producer = validate_producer(producer)
    cleaned_text = validate_disclosure_text(disclosure_text)
    cleaned_req_id = (
        validate_identifier(request_id, 'request')
        if request_id is not None and str(request_id).strip()
        else None
    )
    req_fp = (
        _disclosure_request_fingerprint(
            project_id=cleaned_pid,
            disclosure_text=cleaned_text,
            include_assistive_tech=include_assistive_tech,
        )
        if cleaned_req_id is not None
        else None
    )

    reconcile_project_chat_journal(lib, cleaned_pid, tolerate_sqlite_error=True)
    wr_store = work_record_store(lib)
    recorded_entry: dict[str, Any] | None = None
    duplicate = False

    # Pre-validate project existence, archive/tamper state, and request_id conflicts
    # before mutating optional assistive-technology preference on projects.json.
    pre_project = get_project(lib, cleaned_pid)
    need_assistive_update = (
        include_assistive_tech is not None
        and bool(pre_project.get('include_assistive_technology_disclosure', False)) != bool(include_assistive_tech)
    )
    if need_assistive_update:
        if pre_project.get('archived'):
            raise ValueError('Restore this archived project before saving AI disclosure wording.')
        pre_ver = wr_store.verify(pre_project['id'])
        if not pre_ver.valid:
            first_msg = pre_ver.issues[0].message if pre_ver.issues else 'Work-record integrity verification failed.'
            raise WorkRecordIntegrityError(
                f"Cannot save AI disclosure on a tampered Project work record for “{pre_project['title']}”: {first_msg}",
                verification=pre_ver,
            )
        with _work_records_writer(lib):
            gen_pre = project_work_record_generation_locked(lib, cleaned_pid)
            state_pre = _load_finish_state_locked(lib, cleaned_pid, current_generation=gen_pre)
            if cleaned_req_id is not None:
                if pre_project.get('work_record_enabled'):
                    det_entry_id = stable('wre_disc', cleaned_pid, cleaned_req_id)
                    existing_pre = _find_committed_entry_locked(wr_store, cleaned_pid, det_entry_id)
                    if existing_pre is not None:
                        existing_fp = (existing_pre.get('details') or {}).get('request_fingerprint')
                        if existing_fp is not None and existing_fp != req_fp:
                            raise ValueError('That request_id was already used for different AI disclosure wording.')
                        need_assistive_update = False
                if need_assistive_update:
                    hist_pre = _lookup_disclosure_request_history(state_pre['steps']['disclosure'], cleaned_req_id)
                    if hist_pre is not None:
                        saved_fp = hist_pre.get('fingerprint')
                        if saved_fp is not None and saved_fp != req_fp:
                            raise ValueError('That request_id was already used for different AI disclosure wording.')
                        need_assistive_update = False
    if need_assistive_update:
        assert include_assistive_tech is not None
        set_project_assistive_technology_disclosure(
            lib,
            cleaned_pid,
            enabled=bool(include_assistive_tech),
        )

    with _work_records_writer(lib):
        from .usage_migration import recover_pending_migrations_if_needed_locked

        recover_pending_migrations_if_needed_locked(lib)
        store = load_store(lib)
        raw_project = _require_project(store, cleaned_pid)
        if raw_project.get('work_record_pending_delete'):
            _flush_pending_delete_locked(lib, store, raw_project, wr_store)
        elif not raw_project.get('archived') and raw_project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, raw_project, wr_store)
        project = _decorate_project(store, raw_project)
        gen = project_work_record_generation_locked(lib, cleaned_pid)
        state = _load_finish_state_locked(lib, cleaned_pid, current_generation=gen)

        # Idempotent request_id replay check BEFORE mutating or re-rejecting paused state
        if cleaned_req_id is not None:
            if project.get('work_record_enabled'):
                det_entry_id = stable('wre_disc', cleaned_pid, cleaned_req_id)
                existing_entry = _find_committed_entry_locked(wr_store, cleaned_pid, det_entry_id)
                if existing_entry is not None:
                    existing_fp = (existing_entry.get('details') or {}).get('request_fingerprint')
                    if existing_fp is not None and existing_fp != req_fp:
                        raise ValueError('That request_id was already used for different AI disclosure wording.')
                    recorded_entry = existing_entry
                    duplicate = True
            if not duplicate:
                hist_hit = _lookup_disclosure_request_history(state['steps']['disclosure'], cleaned_req_id)
                if hist_hit is not None:
                    saved_fp = hist_hit.get('fingerprint')
                    if saved_fp is not None and saved_fp != req_fp:
                        raise ValueError('That request_id was already used for different AI disclosure wording.')
                    if project.get('work_record_enabled') and hist_hit.get('entry_id'):
                        recorded_entry = _find_committed_entry_locked(
                            wr_store, cleaned_pid, str(hist_hit['entry_id'])
                        )
                    duplicate = True

        if not duplicate:
            if project.get('archived'):
                raise ValueError('Restore this archived project before saving AI disclosure wording.')
            project = _preflight_project_activity_locked(
                lib,
                cleaned_pid,
                wr_store,
                require_enabled=False,
                return_disabled=True,
            )
            assert project is not None
            ver = wr_store.verify(project['id'])
            if not ver.valid:
                first_msg = ver.issues[0].message if ver.issues else 'Work-record integrity verification failed.'
                raise WorkRecordIntegrityError(
                    f"Cannot save AI disclosure on a tampered Project work record for “{project['title']}”: {first_msg}",
                    verification=ver,
                )

            entries = wr_store.entries(project['id'])
            wr_enabled = bool(project.get('work_record_enabled'))
            include_pref = bool(project.get('include_assistive_technology_disclosure', False))
            tpl = build_guided_disclosure_template(
                project=project,
                entries=entries,
                work_record_enabled=wr_enabled,
                include_assistive_technology_disclosure=include_pref,
                latest_check_summary=state['steps']['ready_check'].get('last_report_summary'),
            )
            customized = cleaned_text != tpl['text']
            saved_ts = now()
            saved_entry_id: str | None = None
            saved_seq: int | None = None

            if wr_enabled:
                latest_existing = derive_latest_disclosure_entry(entries)
                latest_seal = derive_submission_seals(entries)['latest_submission']
                latest_seal_seq = (
                    int(latest_seal['seq'])
                    if isinstance(latest_seal, dict) and latest_seal.get('seq')
                    else 0
                )
                latest_seal_disc = (
                    str(latest_seal.get('disclosure_text') or '').strip()
                    if isinstance(latest_seal, dict)
                    else ''
                )
                superseded_by_newer_seal = bool(
                    latest_existing is not None
                    and latest_seal_seq > int(latest_existing['seq'])
                    and latest_seal_disc
                    and latest_seal_disc != cleaned_text
                )
                same_as_latest = (
                    latest_existing is not None
                    and not superseded_by_newer_seal
                    and latest_existing['disclosure_text'] == cleaned_text
                    and latest_existing['include_assistive_technology_disclosure'] == include_pref
                )
                if same_as_latest and latest_existing is not None:
                    saved_entry_id = latest_existing['entry_id']
                    saved_seq = latest_existing['seq']
                    recorded_entry = _find_committed_entry_locked(wr_store, cleaned_pid, saved_entry_id)
                else:
                    entry_id = stable('wre_disc', cleaned_pid, cleaned_req_id) if cleaned_req_id else None
                    details: dict[str, Any] = {
                        'disclosure_text': cleaned_text,
                        'customized': customized,
                        'template_sha256': tpl['template_sha256'],
                        'include_assistive_technology_disclosure': include_pref,
                    }
                    if req_fp is not None:
                        details['request_fingerprint'] = req_fp
                    recorded_entry = record_project_activity(
                        lib,
                        cleaned_pid,
                        actor=Actor.user(),
                        entry_type='ai_disclosure_finalized',
                        summary=(
                            'Recorded author-edited final AI disclosure wording.'
                            if customized
                            else 'Confirmed final AI disclosure wording from local template.'
                        ),
                        details=details,
                        producer=cleaned_producer,
                        category='author_work',
                        attestation='user_attested',
                        entry_id=entry_id,
                        _writer_held=True,
                        _idempotent=bool(entry_id),
                        _flush_pending=False,
                    )
                    if recorded_entry is not None:
                        saved_entry_id = str(recorded_entry.get('entry_id') or '') or None
                        saved_seq = int(recorded_entry['seq']) if recorded_entry.get('seq') else None
                        saved_ts = str(recorded_entry.get('timestamp') or saved_ts)

            next_history = _record_disclosure_request_history(
                state['steps']['disclosure'],
                request_id=cleaned_req_id,
                req_fp=req_fp,
                entry_id=saved_entry_id,
            )
            state['last_active_step'] = 'disclosure'
            state['steps']['disclosure'] = {
                'skipped': False,
                'skipped_at': None,
                'final_text': cleaned_text,
                'saved_at': saved_ts,
                'saved_entry_id': saved_entry_id,
                'saved_work_record_head_seq': saved_seq,
                'saved_template_sha256': tpl['template_sha256'],
                'customized': customized,
                'last_request_id': cleaned_req_id,
                'last_request_fingerprint': req_fp,
                'request_history': next_history,
            }
            _save_finish_state_locked(lib, cleaned_pid, state)
        else:
            if recorded_entry is not None and not state['steps']['disclosure'].get('final_text'):
                state['steps']['disclosure']['saved_entry_id'] = str(recorded_entry.get('entry_id') or '') or None
                state['steps']['disclosure']['saved_work_record_head_seq'] = (
                    int(recorded_entry['seq']) if recorded_entry.get('seq') else None
                )
                state['steps']['disclosure']['final_text'] = cleaned_text
                state['steps']['disclosure']['saved_at'] = str(recorded_entry.get('timestamp') or now())
                state['steps']['disclosure']['skipped'] = False
                state['steps']['disclosure']['skipped_at'] = None
                state['steps']['disclosure']['request_history'] = _record_disclosure_request_history(
                    state['steps']['disclosure'],
                    request_id=cleaned_req_id,
                    req_fp=req_fp,
                    entry_id=state['steps']['disclosure']['saved_entry_id'],
                )
                _save_finish_state_locked(lib, cleaned_pid, state)

    page_state = finish_submit_page_data(lib, cleaned_pid)
    msg = (
        'Step 2 done: final AI disclosure wording saved and recorded in this project work record.'
        if page_state['work_record_enabled']
        else 'Step 2 done: final AI disclosure wording saved for this project (work record is off).'
    )
    return {
        'ok': True,
        'duplicate': duplicate,
        'entry': recorded_entry,
        'message': msg,
        'state': page_state,
    }


def finish_submit_create_stamp(
    lib: Any,
    project_id: str,
    *,
    note: str = '',
    producer: str = 'reading_room_ui',
) -> dict[str, Any]:
    """Produce a pre-seal Record stamp via existing machinery and persist Step 3 state."""
    cleaned_pid = _clean_id(project_id, 'project')
    cleaned_note = validate_multiline(
        '' if note is None else note,
        'Record stamp note',
        maximum=MAX_FINGERPRINT_NOTE,
        required=False,
    )
    get_project(lib, cleaned_pid)
    with _work_records_writer(lib):
        gen_pre = project_work_record_generation_locked(lib, cleaned_pid)
        _load_finish_state_locked(lib, cleaned_pid, current_generation=gen_pre)
    produced = produce_work_record_fingerprint(
        lib,
        cleaned_pid,
        note=cleaned_note,
        producer=producer,
    )
    copy_line = format_disclosure_reference_line(produced['fingerprint'])
    mailto_href = build_mailto_stamp_href(
        project_title=str(produced.get('project_title') or cleaned_pid),
        stamp_line=produced['fingerprint'],
        spoken_summary=str(produced.get('spoken_summary') or ''),
    )
    entry = produced.get('entry') if isinstance(produced.get('entry'), dict) else {}

    with _work_records_writer(lib):
        gen = project_work_record_generation_locked(lib, cleaned_pid)
        if gen == gen_pre:
            state = _load_finish_state_locked(lib, cleaned_pid, current_generation=gen)
            state['last_active_step'] = 'stamp'
            state['steps']['stamp'] = {
                'skipped': False,
                'skipped_at': None,
                'stamped_at': str(entry.get('timestamp') or now()),
                'stamp_entry_id': str(entry.get('entry_id') or '') or None,
                'stamp_seq': int(entry['seq']) if entry.get('seq') else None,
                'copied_at': None,
                'emailed_at': None,
            }
            _save_finish_state_locked(lib, cleaned_pid, state)

    page_state = finish_submit_page_data(lib, cleaned_pid)
    return {
        'ok': True,
        'message': (
            f"Step 3 done: created Record stamp (sequence #{produced['fingerprinted_seq']}). "
            'Copy the line for your disclosure or email it to yourself before exporting and sealing.'
        ),
        'stamp': {
            **produced,
            'copy_line': copy_line,
            'mailto_href': mailto_href,
        },
        'state': page_state,
    }


def finish_submit_seal_submission(
    lib: Any,
    project_id: str,
    *,
    disclosure_text: str | None = None,
    source_path: Path | str | None = None,
    file_bytes: bytes | None = None,
    filename: str | None = None,
    no_file: bool = False,
    note: str = '',
    producer: str = 'reading_room_ui',
) -> dict[str, Any]:
    """Seal the exact exported .docx or .pdf via existing machinery and persist Step 4 state."""
    cleaned_pid = _clean_id(project_id, 'project')
    cleaned_note = validate_multiline(
        '' if note is None else note,
        'Submission note',
        maximum=MAX_SUBMISSION_NOTE,
        required=False,
    )
    has_source_path = bool(source_path is not None and str(source_path).strip())
    has_file_bytes = file_bytes is not None
    if no_file and (has_source_path or has_file_bytes):
        raise ValueError('Choose either sealing without an attached file or selecting a .docx/.pdf file, not both.')
    if has_source_path and has_file_bytes:
        raise ValueError('Provide either a local file path or an uploaded file, not both.')
    if not no_file and not has_source_path and not has_file_bytes:
        raise ValueError(
            'Choose an exported .docx or .pdf file, enter a local file path, or check sealing without a file.'
        )

    get_project(lib, cleaned_pid)
    with _work_records_writer(lib):
        gen_pre = project_work_record_generation_locked(lib, cleaned_pid)
        _load_finish_state_locked(lib, cleaned_pid, current_generation=gen_pre)

    # Resolve disclosure text from argument or persisted Step 2 final wording
    resolved_disclosure = (disclosure_text or '').strip()
    if not resolved_disclosure:
        cur_data = finish_submit_page_data(lib, cleaned_pid)
        resolved_disclosure = str(cur_data['disclosure'].get('final_text') or '').strip()
    if not resolved_disclosure:
        raise ValueError('Save your finalized AI disclosure wording in Step 2 before sealing.')

    sealed = seal_project_submission(
        lib,
        cleaned_pid,
        disclosure_text=resolved_disclosure,
        source_path=None if no_file else source_path,
        file_bytes=None if no_file else file_bytes,
        filename=None if no_file else filename,
        note=cleaned_note,
        producer=producer,
    )
    sub = sealed['submission']
    sealed_ts = str(sealed['seal_entry'].get('timestamp') or now())

    with _work_records_writer(lib):
        gen = project_work_record_generation_locked(lib, cleaned_pid)
        if gen == gen_pre:
            state = _load_finish_state_locked(lib, cleaned_pid, current_generation=gen)
            state['last_active_step'] = 'seal'
            state['steps']['seal'] = {
                'skipped': False,
                'skipped_at': None,
                'last_submission_id': str(sealed['submission_id']),
                'sealed_at': sealed_ts,
                'sealed_filename': str(sub.get('raw_filename') or '') or None,
            }
            if not state['steps']['disclosure'].get('final_text'):
                state['steps']['disclosure']['final_text'] = resolved_disclosure
                state['steps']['disclosure']['saved_at'] = sealed_ts
                state['steps']['disclosure']['saved_work_record_head_seq'] = (
                    int(sealed['seal_entry']['seq']) if sealed.get('seal_entry', {}).get('seq') else None
                )
                state['steps']['disclosure']['skipped'] = False
                state['steps']['disclosure']['skipped_at'] = None
            _save_finish_state_locked(lib, cleaned_pid, state)

    page_state = finish_submit_page_data(lib, cleaned_pid)
    if sub.get('has_submitted_file'):
        msg = f"Step 4 done: sealed {sub.get('raw_filename')} locally. {SEAL_UPLOAD_EXACT_FILE_NOTICE}"
    else:
        msg = 'Step 4 done: sealed work record without an attached file.'
    return {
        'ok': True,
        'message': msg,
        'sealed': sealed,
        'state': page_state,
    }


def finish_submit_update_step(
    lib: Any,
    project_id: str,
    *,
    step_id: str,
    action: str,
    export_scope: str = 'all',
    exported_head_seq: int | None = None,
    exported_submission_id: str | None = None,
    stamp_entry_id: str | None = None,
) -> dict[str, Any]:
    """Update per-project checklist skip/resume/copy/email/packet-saved markers."""
    cleaned_pid = _clean_id(project_id, 'project')
    clean_step = step_id.strip().lower() if isinstance(step_id, str) else ''
    if clean_step not in FINISH_SUBMIT_STEP_IDS:
        raise ValueError(f"Unsupported finish-and-submit step {step_id!r}.")
    clean_action = action.strip().lower() if isinstance(action, str) else ''
    if clean_action not in STEP_ACTIONS:
        raise ValueError(f"Unsupported finish-and-submit step action {action!r}.")
    if clean_action in ('mark_copied', 'mark_emailed') and clean_step != 'stamp':
        raise ValueError(f"Action {clean_action!r} is only valid for the 'stamp' step.")
    if clean_action == 'mark_packet_saved' and clean_step != 'packet':
        raise ValueError("Action 'mark_packet_saved' is only valid for the 'packet' step.")

    clean_scope = (export_scope or 'all').strip() or 'all'
    if len(clean_scope) > 80:
        raise ValueError('Export scope must be 80 characters or fewer.')
    if exported_head_seq is not None and (type(exported_head_seq) is not int or exported_head_seq < 0):
        raise ValueError('Exported head sequence must be a non-negative integer.')
    cleaned_stamp_id: str | None = None
    if stamp_entry_id is not None and str(stamp_entry_id).strip():
        cleaned_stamp_id = validate_identifier(str(stamp_entry_id).strip(), 'stamp entry')

    project = get_project(lib, cleaned_pid)
    if project.get('archived') and clean_action != 'mark_packet_saved':
        raise ValueError('Restore this archived project before changing Finish and submit checklist steps.')

    wr_store = work_record_store(lib)
    with _work_records_writer(lib):
        gen = project_work_record_generation_locked(lib, cleaned_pid)
        state = _load_finish_state_locked(lib, cleaned_pid, current_generation=gen)
        ts = now()
        step_obj = state['steps'][clean_step]
        state['last_active_step'] = clean_step

        if clean_action == 'skip':
            step_obj['skipped'] = True
            step_obj['skipped_at'] = ts
            msg = f"Marked Step {FINISH_SUBMIT_STEP_IDS.index(clean_step) + 1} as skipped."
        elif clean_action == 'unskip':
            step_obj['skipped'] = False
            step_obj['skipped_at'] = None
            msg = f"Resumed Step {FINISH_SUBMIT_STEP_IDS.index(clean_step) + 1}."
        elif clean_action in ('mark_copied', 'mark_emailed'):
            ver_s = wr_store.verify(cleaned_pid)
            entries_s = wr_store.entries(cleaned_pid) if ver_s.valid else []
            stamps_s = derive_pre_seal_stamps(entries_s)
            latest_ps = stamps_s['latest_pre_seal_stamp']
            target_stamp_id = cleaned_stamp_id or (
                str(latest_ps['entry_id']) if isinstance(latest_ps, dict) else None
            )
            if not target_stamp_id:
                raise ValueError('Create a Record stamp before marking it copied or emailed.')
            known_stamp_ids = {str(s['entry_id']) for s in stamps_s['pre_seal_stamps']}
            if target_stamp_id not in known_stamp_ids:
                raise ValueError('That Record stamp identifier was not found on this project work record.')
            if step_obj.get('stamp_entry_id') != target_stamp_id:
                step_obj['stamp_entry_id'] = target_stamp_id
                step_obj['copied_at'] = None
                step_obj['emailed_at'] = None
            if clean_action == 'mark_copied':
                step_obj['copied_at'] = ts
                msg = 'Copied Work record reference line for your disclosure.'
            else:
                step_obj['emailed_at'] = ts
                msg = 'Opened prepared email draft in your mail app.'
        elif clean_action == 'mark_packet_saved':
            ver = wr_store.verify(cleaned_pid)
            if not ver.valid:
                first_msg = ver.issues[0].message if ver.issues else 'Work-record integrity verification failed.'
                raise WorkRecordIntegrityError(
                    f"Cannot record packet export on a tampered Project work record for “{project['title']}”: {first_msg}",
                    verification=ver,
                )
            entries = wr_store.entries(cleaned_pid)
            seals_state = derive_submission_seals(entries)
            all_subs = seals_state['submissions']
            latest_sub = seals_state['latest_submission']

            if exported_head_seq is not None:
                if exported_head_seq > int(ver.head_seq):
                    raise ValueError('Exported head sequence exceeds the current project work record.')
                recorded_head_seq = exported_head_seq
            else:
                recorded_head_seq = int(ver.head_seq)

            if exported_submission_id is not None:
                trimmed_sub = exported_submission_id.strip()
                if trimmed_sub == '':
                    recorded_sub_id: str | None = None
                else:
                    matching_sub = next(
                        (s for s in all_subs if str(s.get('submission_id') or '') == trimmed_sub),
                        None,
                    )
                    if matching_sub is None:
                        raise ValueError('Exported submission seal identifier was not found on this project work record.')
                    if int(matching_sub.get('seq') or 0) > recorded_head_seq:
                        raise ValueError('Exported submission seal sequence exceeds the exported head sequence.')
                    recorded_sub_id = trimmed_sub
            else:
                sub_at_seq = [s for s in all_subs if int(s.get('seq') or 0) <= recorded_head_seq]
                recorded_sub_id = (
                    str(sub_at_seq[-1]['submission_id'])
                    if sub_at_seq
                    else (str(latest_sub['submission_id']) if exported_head_seq is None and isinstance(latest_sub, dict) else None)
                )

            step_obj['skipped'] = False
            step_obj['skipped_at'] = None
            step_obj['last_exported_at'] = ts
            step_obj['last_export_scope'] = clean_scope
            step_obj['last_export_submission_id'] = recorded_sub_id
            step_obj['last_export_head_seq'] = recorded_head_seq
            msg = 'Step 5 done: Record packet saved.'
        else:
            msg = f"Focused Step {FINISH_SUBMIT_STEP_IDS.index(clean_step) + 1}."

        _save_finish_state_locked(lib, cleaned_pid, state)

    page_state = finish_submit_page_data(lib, cleaned_pid)
    if clean_action == 'mark_packet_saved' and page_state['packet'].get('outdated'):
        msg = (
            'Record packet saved, though the project work record changed during export. '
            'Save an updated Record packet to include the latest changes.'
        )
    return {
        'ok': True,
        'message': msg,
        'state': page_state,
    }


__all__ = [
    'FINISH_SUBMIT_DIRNAME',
    'FINISH_SUBMIT_SCHEMA_VERSION',
    'STEP_ACTIONS',
    'finish_submit_create_stamp',
    'finish_submit_dir',
    'finish_submit_page_data',
    'finish_submit_run_check',
    'finish_submit_save_disclosure',
    'finish_submit_seal_submission',
    'finish_submit_state_path',
    'finish_submit_update_step',
    'read_verifier_html_bytes',
    'resolve_verifier_html_path',
]
