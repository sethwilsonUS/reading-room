"""Durable, explicitly authorized intake; reading progress never starts work.

One worker claim covers one bounded stage or target. Provider calls run outside
the shared metadata writer lock. Results are saved before application so a
restart can finish a correction without repeating a paid request.
"""
from __future__ import annotations

import contextlib
import copy
import errno
import fcntl
import json
import logging
import os
import re
import stat
from pathlib import Path

from .storage import atomic_json, digest, now, read_json, stable, uid, writer
from .intake_scope import capture_scope, scope_current
from .ai_permissions import (
    ExternalAIProhibitedError,
    LOCAL_ONLY,
    _acquisitions_by_work,
    _files_by_work,
    _has_unreconciled_unreadable_acquisitions,
    _is_safe_id,
    _read_store,
    acquisition_permission,
    bind_acquisition_to_work,
    is_external_semantic_engine,
    is_licensed_library_context,
    is_local_only_work,
    normalize_permission,
    parse_context_permission,
    permission_write_guard,
    plan_intake_initial_permission,
    probe_work_dispatch_lock,
    required_write_lock_work_ids_for_acquisition,
    restrictive_bind_work_ids,
    set_acquisition_permission,
    set_intake_initial_permission,
    unavailable_permission,
)

LOG = logging.getLogger(__name__)

POLICY_VERSION = 'intake-1'
_SKIP_REASON_NEEDS_OCR = 'No readable text layer; this PDF requires OCR.'
_SKIP_REASON_TEXT_UNAVAILABLE = 'No readable text could be extracted from this source.'
_TEXT_UNAVAILABLE_SKIP_REASONS = frozenset({_SKIP_REASON_NEEDS_OCR, _SKIP_REASON_TEXT_UNAVAILABLE})
REFRESH_BATCH_SIZE = 25
TERMINAL = {'applied', 'no_change', 'needs_evidence', 'incomplete', 'non_substantive', 'failed', 'stale'}
_SOURCE_CHECKS = {}


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', value):
        raise ValueError('Choose a valid intake identifier.')
    return value


def _path(lib, intake_id):
    return lib.state / 'intakes' / (_identifier(intake_id) + '.json')


def _load(lib, intake_id):
    job = read_json(_path(lib, intake_id))
    if not isinstance(job, dict):
        raise ValueError('That intake is not available.')
    return job


def _save(lib, job):
    job['version'] = job.get('version', 0) + 1
    job['updated_at'] = now()
    atomic_json(_path(lib, job['id']), job)
    return job


def _check_version(job, expected_version):
    if expected_version is not None and (type(expected_version) is not int or expected_version != job['version']):
        raise ValueError('Intake progress changed. Reload before making this choice.')


def _job_permission(
    lib,
    job,
    *,
    catalog=None,
    perm_store=None,
    acquisitions_by_work=None,
    files_by_work=None,
    unreadable_acquisitions=None,
):
    raw_work_ids = job.get('work_ids')
    work_ids = [w for w in raw_work_ids if isinstance(w, str) and w] if isinstance(raw_work_ids, list) else None
    raw_acq_id = job.get('acquisition_id')
    acq_id = raw_acq_id if isinstance(raw_acq_id, str) and raw_acq_id else None
    return acquisition_permission(
        lib,
        acq_id,
        work_ids=work_ids,
        catalog=catalog,
        store=perm_store,
        acquisitions_by_work=acquisitions_by_work,
        files_by_work=files_by_work,
        fallback_context=job if isinstance(job, dict) else None,
        unreadable_acquisitions=unreadable_acquisitions,
    )


def _safe_job_permission(
    lib,
    job,
    *,
    catalog=None,
    perm_store=None,
    acquisitions_by_work=None,
    files_by_work=None,
    unreadable_acquisitions=None,
):
    try:
        return _job_permission(
            lib,
            job,
            catalog=catalog,
            perm_store=perm_store,
            acquisitions_by_work=acquisitions_by_work,
            files_by_work=files_by_work,
            unreadable_acquisitions=unreadable_acquisitions,
        )
    except (OSError, ValueError):
        return unavailable_permission()


def _safe_work_local_only(lib, work_id) -> bool:
    try:
        return is_local_only_work(lib, work_id)
    except (OSError, ValueError):
        return True


def _checkpoint_has_reusable_responses(checkpoint) -> bool:
    if not isinstance(checkpoint, dict) or checkpoint.get('in_flight'):
        return False
    responses = checkpoint.get('responses')
    return isinstance(responses, dict) and responses.get('local') is not None


def can_retry_semantic(job, ai_permission, semantic_engine) -> bool:
    if (job.get('readiness') or {}).get('text') in {'needs_ocr', 'unavailable'}:
        return False
    return bool(
        job.get('status') == 'complete'
        and (job.get('readiness') or {}).get('semantic') == 'pending'
        and not job.get('semantic_disarmed_by_permission_change')
        and not (
            bool((ai_permission or {}).get('is_local_only'))
            and is_external_semantic_engine(semantic_engine)
        )
    )


def can_request_review(job, ai_permission) -> bool:
    if (ai_permission or {}).get('is_local_only'):
        return False
    if (job.get('readiness') or {}).get('text') in {'needs_ocr', 'unavailable'}:
        return False
    targets = job.get('targets') or []
    has_unrequested = any(
        isinstance(target, dict) and target.get('status') in ('not_requested', 'skipped_local_only')
        for target in targets
    )
    has_disarmed_retry = bool(job.get('review_disarmed_by_permission_change')) and any(
        isinstance(target, dict) and target.get('status') in ('interrupted', 'retry_pending')
        for target in targets
    )
    if not _review_authorized(job):
        return True
    if has_unrequested or has_disarmed_retry:
        return True
    if (job.get('readiness') or {}).get('metadata_review') == 'not_requested':
        return not targets or bool(job.get('review_disarmed_by_permission_change'))
    return False


def _summary(job, *, detail=False, permission=None):
    result = copy.deepcopy(job)
    targets = result.get('targets', [])
    result['counts'] = {
        'total': len(targets), 'reviewed': sum(t['status'] in TERMINAL for t in targets),
        'queued': sum(t['status'] in {'queued', 'running', 'generated'} for t in targets),
        'needs_attention': sum(t['status'] in {'needs_evidence', 'incomplete', 'failed', 'stale'} for t in targets),
        'skipped_local_only': sum(t['status'] == 'skipped_local_only' for t in targets),
        'eligible_unreviewed': sum(t['status'] in {'not_requested', 'queued', 'running', 'generated'} for t in targets),
        'automatic_changes': sum(len(t.get('application', {}).get('fields', [])) for t in targets),
        'attempted': sum(t.get('attempts', 0) > 0 for t in targets),
        'fully_inspected': sum(t.get('coverage', {}).get('complete') is True and t['status'] in {'applied', 'no_change', 'needs_evidence'} for t in targets),
    }
    if permission is not None:
        result['ai_processing_permission'] = copy.deepcopy(permission)
    result['url'] = '/intake/' + result['id']
    result['status_label'] = {'queued': 'Waiting to start', 'running': 'In progress', 'paused': 'Paused',
                              'complete': 'Finished', 'needs_attention': 'Needs attention'}.get(result['status'], result['status'])
    result['review_urls'] = ['/review/' + work_id for work_id in result.get('work_ids', [])]
    if not detail:
        result.pop('targets', None)
        result.pop('files', None)
        result.pop('history', None)
    return result


def _is_paid_blocker(
    lib,
    job,
    *,
    catalog=None,
    perm_store=None,
    acquisitions_by_work=None,
    files_by_work=None,
    unreadable_acquisitions=None,
    semantic_cfg=None,
):
    if not isinstance(job, dict) or job.get('status') != 'paused' or job.get('reason_code') not in {'budget', 'provider', 'credentials', 'uncertain'}:
        return False
    if lib is None:
        return True
    perm = _safe_job_permission(
        lib,
        job,
        catalog=catalog,
        perm_store=perm_store,
        acquisitions_by_work=acquisitions_by_work,
        files_by_work=files_by_work,
        unreadable_acquisitions=unreadable_acquisitions,
    )
    if perm.get('is_local_only'):
        return False
    sem_cfg = semantic_cfg if semantic_cfg is not None else _semantic_config(lib.state)
    sem_engine = sem_cfg.get('engine') if isinstance(sem_cfg.get('engine'), str) else None
    readiness = job.get('readiness') if isinstance(job.get('readiness'), dict) else {}
    sem_status = readiness.get('semantic')
    rev_status = readiness.get('metadata_review')
    stage = job.get('stage')
    has_paid_semantic = bool(
        not job.get('semantic_disarmed_by_permission_change')
        and is_external_semantic_engine(sem_engine)
        and sem_cfg.get('enabled') is True
        and sem_cfg.get('full_build_approved') is True
        and (
            sem_status == 'pending'
            or (
                _semantic_authorized(job)
                and sem_status not in ('ready', 'skipped_local_only', 'not_requested', 'disabled', 'unavailable')
                and (
                    stage in ('registered', 'indexing', 'semantic', 'semantic_running')
                    or job.get('semantic_refresh_pending')
                    or job.get('semantic_retry_required')
                )
            )
        )
    )
    has_paid_review = bool(
        _review_authorized(job)
        and not job.get('review_disarmed_by_permission_change')
        and rev_status not in ('complete', 'skipped_local_only', 'not_requested', 'unavailable')
    )
    return has_paid_semantic or has_paid_review


def _paid_blocker(
    jobs,
    lib=None,
    *,
    catalog=None,
    perm_store=None,
    acquisitions_by_work=None,
    files_by_work=None,
    unreadable_acquisitions=None,
    semantic_cfg=None,
):
    return next(
        (
            job
            for job in jobs
            if _is_paid_blocker(
                lib,
                job,
                catalog=catalog,
                perm_store=perm_store,
                acquisitions_by_work=acquisitions_by_work,
                files_by_work=files_by_work,
                unreadable_acquisitions=unreadable_acquisitions,
                semantic_cfg=semantic_cfg,
            )
        ),
        None,
    )


def _with_blocker(result, blocker):
    if (blocker and result.get('id') != blocker['id'] and result.get('status') in {'queued', 'running'}
            and not result.get('ai_processing_permission', {}).get('is_local_only')
            and (_review_authorized(result) or _semantic_authorized(result))):
        result['paid_blocked_by'] = {'id': blocker['id'], 'url': '/intake/' + blocker['id'],
                                     'reason': blocker['reason'], 'reason_code': blocker['reason_code']}
    return result


def intake_status(lib, intake_id=None):
    """A read-only snapshot. Never recover, enqueue, reserve, or run on GET."""
    jobs = [read_json(path) for path in sorted((lib.state / 'intakes').glob('*.json'))]
    jobs = sorted((job for job in jobs if isinstance(job, dict)), key=lambda j: j['created_at'], reverse=True)
    cat = lib._catalog()
    sem_cfg = _semantic_config(lib.state)
    by_work = _acquisitions_by_work(cat)
    files_by_work = _files_by_work(cat)
    unreadable_acqs = _has_unreconciled_unreadable_acquisitions(lib.state, cat)
    try:
        perm_store = _read_store(lib.state)
        store_unreadable = False
    except (OSError, ValueError):
        perm_store = None
        store_unreadable = True

    def _status_perm(target_job):
        if store_unreadable:
            return unavailable_permission()
        return _safe_job_permission(
            lib,
            target_job,
            catalog=cat,
            perm_store=perm_store,
            acquisitions_by_work=by_work,
            files_by_work=files_by_work,
            unreadable_acquisitions=unreadable_acqs,
        )

    blocker = (
        None
        if store_unreadable
        else _paid_blocker(
            jobs,
            lib,
            catalog=cat,
            perm_store=perm_store,
            acquisitions_by_work=by_work,
            files_by_work=files_by_work,
            unreadable_acquisitions=unreadable_acqs,
            semantic_cfg=sem_cfg,
        )
    )
    worker_active = _worker_active(lib)
    if intake_id:
        job = _load(lib, intake_id)
        return {**_with_blocker(_summary(job, detail=True, permission=_status_perm(job)), blocker), 'worker_active': worker_active}
    return {
        'intakes': [
            _with_blocker(
                _summary(job, permission=_status_perm(job)),
                blocker,
            )
            for job in jobs
        ],
        'worker_active': worker_active,
        **({'paid_blocked_by': {'id': blocker['id'], 'url': '/intake/' + blocker['id'], 'reason': blocker['reason']}} if blocker else {}),
    }


def _review_authorized(job):
    return job.get('authorization', {}).get('review') == 'every_indexed_heading'


def _semantic_authorized(job):
    # Missing field belongs to legacy jobs, whose semantic work followed the
    # library's existing explicit engine approval. New jobs always snapshot it.
    return job.get('authorization', {}).get('semantic', True) is True


def _semantic_config(state) -> dict:
    """Safely read semantic settings; return {} if missing, null, or malformed."""
    try:
        cfg = read_json(Path(state) / 'config.json', {})
    except (OSError, ValueError):
        return {}
    if not isinstance(cfg, dict):
        return {}
    sem = cfg.get('semantic')
    return sem if isinstance(sem, dict) else {}


def _semantic_engine_from_config(state) -> str | None:
    engine = _semantic_config(state).get('engine')
    return engine if isinstance(engine, str) else None


def _apply_local_only_to_job(job, semantic_engine):
    """Ensure queued/pending external AI work is honestly marked skipped_local_only."""
    changed = False
    readiness = job.get('readiness')
    if is_external_semantic_engine(semantic_engine):
        if isinstance(readiness, dict) and readiness.get('semantic') in ('pending', 'not_requested'):
            readiness['semantic'] = 'skipped_local_only'
            changed = True
        if job.get('semantic_refresh_pending'):
            job['semantic_refresh_pending'] = False
            changed = True
    if isinstance(readiness, dict) and readiness.get('metadata_review') in ('pending', 'not_requested'):
        readiness['metadata_review'] = 'skipped_local_only'
        changed = True
    for target in job.get('targets', []):
        if isinstance(target, dict) and target.get('status') in ('queued', 'not_requested'):
            if target.get('status') == 'queued' and target.get('continuation_pending'):
                continue
            target['status'] = 'skipped_local_only'
            target['reason'] = 'Skipped because this source is marked local-only (AI processing permission).'
            changed = True
    return changed


def _reconcile_job_permission(job, is_local_only, semantic_engine):
    """Keep a job's readiness and targets aligned with its AI processing permission."""
    if is_local_only:
        return _apply_local_only_to_job(job, semantic_engine)
    changed = False
    readiness = job.get('readiness')
    text_readiness = readiness.get('text') if isinstance(readiness, dict) else None
    text_unavailable = text_readiness in ('needs_ocr', 'unavailable')
    if isinstance(readiness, dict) and readiness.get('semantic') == 'skipped_local_only':
        readiness['semantic'] = 'unavailable' if text_unavailable else 'not_requested'
        # Preserve the saved authorization record while disarming automatic semantic dispatch
        # until an explicit user action requests semantic indexing.
        job['semantic_disarmed_by_permission_change'] = True
        job['semantic_refresh_pending'] = False
        if job.get('stage') == 'semantic':
            job['stage'] = 'reviewing'
        changed = True
    if isinstance(readiness, dict) and readiness.get('metadata_review') == 'skipped_local_only':
        readiness['metadata_review'] = 'unavailable' if text_unavailable else 'not_requested'
        job['review_disarmed_by_permission_change'] = True
        changed = True
    for target in job.get('targets', []):
        if isinstance(target, dict) and target.get('status') == 'skipped_local_only':
            if text_unavailable:
                target['status'] = 'skipped'
                target['reason'] = (
                    'No readable text layer; this PDF requires OCR.'
                    if text_readiness == 'needs_ocr'
                    else 'No readable text could be extracted from this source.'
                )
            else:
                target['status'] = 'not_requested'
                target.pop('reason', None)
            changed = True
    return changed


def reconcile_intake_jobs_for_work(lib, work_id, *, catalog=None, locked=False, exclude_intake_id=None):
    """Reconcile linked intake jobs when a work's AI permission changes via Book page, intake, or CLI."""
    from .ai_permissions import _MISSING, _assert_not_symlink, _iter_json_dir, _read_json_nofollow
    with contextlib.nullcontext() if locked else writer(lib.state):
        cat = catalog if catalog is not None else lib._catalog()
        cat_acquisitions = cat.get('acquisitions') if isinstance(cat, dict) else {}
        if not isinstance(cat_acquisitions, dict):
            cat_acquisitions = {}
        acq_ids = {
            acq['id']
            for acq in cat_acquisitions.values()
            if isinstance(acq, dict) and acq.get('work_id') == work_id and isinstance(acq.get('id'), str) and acq['id']
        }
        semantic_engine = _semantic_engine_from_config(lib.state)
        for path in _iter_json_dir(Path(lib.state) / 'intakes', label='Intake directory'):
            try:
                job = _read_json_nofollow(path, _MISSING, label='Intake record')
            except (OSError, ValueError):
                continue
            if not isinstance(job, dict) or not job.get('id'):
                continue
            if exclude_intake_id and job.get('id') == exclude_intake_id:
                continue
            job_work_ids = job.get('work_ids')
            job_acq_id = job.get('acquisition_id')
            in_works = isinstance(job_work_ids, list) and any(
                isinstance(wid, str) and wid == work_id for wid in job_work_ids
            )
            in_acqs = isinstance(job_acq_id, str) and job_acq_id in acq_ids
            in_existing_acq_works = False
            if not in_works and not in_acqs and isinstance(job_acq_id, str) and _is_safe_id(job_acq_id):
                try:
                    acquisitions_dir = Path(lib.state) / 'acquisitions'
                    _assert_not_symlink(acquisitions_dir, 'Acquisitions directory', require_dir=True)
                    raw_acq = _read_json_nofollow(
                        acquisitions_dir / (job_acq_id + '.json'),
                        _MISSING,
                        label='Acquisition record',
                    )
                except (OSError, ValueError):
                    raw_acq = _MISSING
                if isinstance(raw_acq, dict):
                    raw_existing = raw_acq.get('existing_work_ids')
                    in_existing_acq_works = isinstance(raw_existing, list) and any(
                        isinstance(wid, str) and wid == work_id for wid in raw_existing
                    )
            if not in_works and not in_acqs and not in_existing_acq_works:
                continue
            effective = _job_permission(lib, job, catalog=cat)
            if _reconcile_job_permission(job, effective['is_local_only'], semantic_engine):
                _save(lib, job)


def enqueue_intake(
    lib,
    path,
    context=None,
    *,
    review_metadata=None,
    local_only=False,
    ai_permission=None,
    ai_permission_reason=None,
    ai_permission_origin=None,
    confirm_less_restrictive=False,
):
    from .public_config import initialize, read_settings, require_budget
    if review_metadata is not None and type(review_metadata) is not bool:
        raise ValueError('Choose whether metadata review is requested.')
    if type(local_only) is not bool or (local_only and review_metadata is not None):
        raise ValueError('Use --local-only by itself, without metadata-review overrides.')
    normalized_ai_permission = normalize_permission(ai_permission) if ai_permission is not None else None
    if normalized_ai_permission == LOCAL_ONLY and review_metadata is True:
        raise ExternalAIProhibitedError(
            'Cannot request external AI metadata review for a source marked local-only.'
        )
    if ai_permission is None and (ai_permission_reason is not None or ai_permission_origin is not None):
        raise ValueError('Supply --ai-permission when setting an AI permission reason or origin.')
    from .intake_registration import (
        _prepare_intake_files,
        commit_intake_registration,
        resolve_intake_registration,
    )
    prepared = _prepare_intake_files(lib, path, context)
    context_perm = prepared['supplied'].get('ai_processing_permission')
    if normalized_ai_permission is None and isinstance(context_perm, dict) and context_perm.get('permission') == LOCAL_ONLY and review_metadata is True:
        raise ExternalAIProhibitedError(
            'Cannot request external AI metadata review for a source marked local-only.'
        )
    locked_wids: list[str] = []
    while True:
        with permission_write_guard(lib.state, locked_wids):
            with writer(lib.state):
                config = read_settings(lib.state)
                review_requested = False if local_only else (review_metadata if review_metadata is not None else (config.get('metadata_review') or {}).get('enabled') is True)
                semantic_settings = config.get('semantic') if isinstance(config.get('semantic'), dict) else {}
                semantic_requested = not local_only and (
                    semantic_settings.get('enabled') is True
                    and semantic_settings.get('full_build_approved') is True
                )
                acquisition, pending_registration = resolve_intake_registration(lib, prepared)
                is_repeat_acquisition = pending_registration.get('record') is None
                perm_plan = plan_intake_initial_permission(
                    lib,
                    acquisition,
                    permission=ai_permission,
                    reason=ai_permission_reason,
                    origin=ai_permission_origin,
                    confirm_less_restrictive=confirm_less_restrictive,
                    is_repeat_acquisition=is_repeat_acquisition,
                )
                if perm_plan['write'] and perm_plan['write']['permission'] == LOCAL_ONLY:
                    needed = required_write_lock_work_ids_for_acquisition(
                        lib,
                        acquisition['id'],
                        work_ids=perm_plan['linked_works'],
                        acquisition=acquisition,
                    )
                    missing = [wid for wid in needed if wid not in locked_wids]
                    if missing:
                        locked_wids = sorted(set(locked_wids) | set(missing))
                        continue
                if perm_plan['effective']['is_local_only']:
                    if review_metadata is True:
                        raise ExternalAIProhibitedError(
                            'Cannot request external AI metadata review for a local-only source.'
                        )
                    review_requested = False
                    if is_external_semantic_engine(semantic_settings.get('engine')):
                        semantic_requested = False
                elif review_requested:
                    require_budget(lib.state)
                # All validation passed; persist initialization and requested permission BEFORE
                # publishing the acquisition record so an interrupted registration can never
                # publish an acquisition that resolves as unrestricted.
                initialize(lib, locked=True)
                config = read_settings(lib.state)
                semantic_settings = config.get('semantic') if isinstance(config.get('semantic'), dict) else {}
                resolved_perm = set_intake_initial_permission(
                    lib,
                    acquisition,
                    permission=ai_permission,
                    reason=ai_permission_reason,
                    origin=ai_permission_origin,
                    confirm_less_restrictive=confirm_less_restrictive,
                    locked=True,
                    is_repeat_acquisition=is_repeat_acquisition,
                )
                commit_intake_registration(lib, pending_registration)
                identity = acquisition.get('identity') or acquisition['id']
                known_acq_ids = {acquisition['id']}
                for cand_aid in acquisition.get('replaces_acquisition_ids') or ():
                    if isinstance(cand_aid, str) and cand_aid:
                        known_acq_ids.add(cand_aid)
                from .ai_permissions import _iter_json_dir, _read_json_nofollow
                for acq_path in _iter_json_dir(Path(lib.state) / 'acquisitions'):
                    try:
                        acq_rec = _read_json_nofollow(acq_path, None, label='Acquisition record')
                    except (OSError, ValueError):
                        continue
                    if isinstance(acq_rec, dict) and acq_rec.get('identity') == identity:
                        aid = acq_rec.get('id')
                        if isinstance(aid, str) and (acq_rec.get('superseded_by') in known_acq_ids or aid in known_acq_ids):
                            known_acq_ids.add(aid)
                legacy_intake_id = stable('intake', identity, POLICY_VERSION)
                legacy_existing = read_json(_path(lib, legacy_intake_id))
                if isinstance(legacy_existing, dict) and legacy_existing.get('acquisition_id') in known_acq_ids:
                    intake_id = legacy_intake_id
                    existing = legacy_existing
                else:
                    existing = None
                    intake_id = stable('intake', identity, acquisition['id'], POLICY_VERSION)
                    for candidate_aid in [acquisition['id'], *sorted(known_acq_ids - {acquisition['id']})]:
                        cand_id = stable('intake', identity, candidate_aid, POLICY_VERSION)
                        candidate_existing = read_json(_path(lib, cand_id))
                        if isinstance(candidate_existing, dict) and candidate_existing.get('acquisition_id') in known_acq_ids:
                            intake_id = cand_id
                            existing = candidate_existing
                            break
                if isinstance(existing, dict):
                    changed = False
                    if existing.get('acquisition_id') != acquisition['id']:
                        existing['acquisition_id'] = acquisition['id']
                        if acquisition.get('provider'):
                            existing['provider'] = acquisition['provider']
                        changed = True
                    if not _sources_current(existing, lib):
                        _pause(existing, 'source_changed', 'The source changed since this intake. Resume explicitly to review the updated book.')
                        changed = True
                    if _reconcile_job_permission(existing, resolved_perm['is_local_only'], semantic_settings.get('engine')):
                        changed = True
                    if changed:
                        _save(lib, existing)
                    return _summary(existing, detail=True, permission=resolved_perm)
                existing_work_ids = set(acquisition.get('existing_work_ids', []))
                monitored_files = copy.deepcopy(acquisition['files'])
                if existing_work_ids:
                    catalog_files = [file for file in lib._catalog()['files'].values() if file['work_id'] in existing_work_ids]
                    requested_hashes = {(file['path'], digest(file['path']) if Path(file['path']).is_file() else None) for file in catalog_files}
                    monitored_files = [{'path': file['path'], 'sha256': digest(file['path']), 'sequence': file.get('sequence', 0)} for file in catalog_files]
                    for prior_path in _iter_json_dir(Path(lib.state) / 'intakes'):
                        try:
                            prior = _read_json_nofollow(prior_path, None, label='Intake record')
                        except (OSError, ValueError):
                            continue
                        if not isinstance(prior, dict):
                            continue
                        if (prior.get('acquisition_id') in known_acq_ids and
                                set(prior.get('work_ids') or []) == existing_work_ids and
                                {(file['path'], file.get('sha256')) for file in (prior.get('files') or []) if isinstance(file, dict) and 'path' in file} == requested_hashes):
                            changed = False
                            if prior.get('acquisition_id') != acquisition['id']:
                                prior['acquisition_id'] = acquisition['id']
                                if acquisition.get('provider'):
                                    prior['provider'] = acquisition['provider']
                                changed = True
                            if _reconcile_job_permission(prior, resolved_perm['is_local_only'], semantic_settings.get('engine')):
                                changed = True
                            if changed:
                                _save(lib, prior)
                            return _summary(prior, detail=True, permission=resolved_perm)
                semantic_readiness = (
                    'skipped_local_only'
                    if resolved_perm['is_local_only'] and is_external_semantic_engine(semantic_settings.get('engine'))
                    else ('pending' if semantic_requested else 'not_requested')
                )
                review_readiness = (
                    'skipped_local_only'
                    if resolved_perm['is_local_only']
                    else ('pending' if review_requested else 'not_requested')
                )
                job = {'id': intake_id, 'version': 0, 'policy_version': POLICY_VERSION,
                       'authorization': {'kind': 'explicit_intake', 'review': 'every_indexed_heading' if review_requested else None,
                                         'semantic': semantic_requested, 'local_only': local_only,
                                         'review_source': 'source_local_only' if resolved_perm['is_local_only'] else 'local_only' if local_only else 'explicit_override' if review_metadata is not None else 'library_default',
                                         'review_approval_evidence': (config.get('metadata_review', {}).get('approval_evidence') if review_metadata is None else 'Explicit per-intake review choice') if review_requested else None,
                                         'automatic_changes': 'supported_provisional' if review_requested else None, 'created_at': now()},
                       'status': 'queued', 'stage': 'registered', 'reason': '', 'reason_code': None,
                       'created_at': now(), 'updated_at': now(), 'acquisition_id': acquisition['id'],
                       'provider': acquisition.get('provider', 'local'),
                       'source_label': acquisition.get('source_label', acquisition.get('provider', 'Local copy')),
                       'duplicate_candidates': copy.deepcopy(acquisition.get('duplicate_candidates', [])),
                       'discrepancies': copy.deepcopy(acquisition.get('discrepancies', [])),
                       'path': acquisition.get('path', str(path)), 'files': monitored_files,
                       'source_scope': capture_scope(lib, monitored_files, requested_path=path),
                       'requested_files': copy.deepcopy(acquisition.get('requested_files', acquisition['files'])),
                       'work_ids': [], 'work_titles': [], 'targets': [], 'history': [],
                       'readiness': {'text': 'pending', 'semantic': semantic_readiness,
                                     'metadata_review': review_readiness},
                       'refresh_pending': False, 'reviewed_since_refresh': 0, 'active_operation': None}
                _save(lib, job)
                break
    return _summary(job, detail=True, permission=resolved_perm)


def _sources_current(job, lib=None):
    if lib is not None and job.get('work_ids'):
        current_files = {file['path'] for file in lib._catalog()['files'].values() if file['work_id'] in job['work_ids']}
        if current_files != {source['path'] for source in job['files']}:
            return False
    for source in job['files']:
        try:
            path = Path(source['path'])
            if path.is_symlink() or not path.is_file():
                return False
            stat = path.stat()
            identity = (str(path), source['sha256'])
            signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            if _SOURCE_CHECKS.get(identity) != signature:
                if digest(path) != source['sha256']:
                    return False
                if len(_SOURCE_CHECKS) >= 2048:
                    _SOURCE_CHECKS.clear()
                _SOURCE_CHECKS[identity] = signature
        except OSError:
            return False
    return True


def _pause(job, code, message):
    job.update(status='paused', reason_code=code, reason=message)


def pause_intake(lib, intake_id, expected_version=None):
    with writer(lib.state):
        job = _load(lib, intake_id)
        _check_version(job, expected_version)
        if job['status'] not in ('complete', 'needs_attention'):
            _pause(job, 'user', 'Paused at your request. Any request already in progress may finish; no next paid request will start.')
            _save(lib, job)
        perm = _safe_job_permission(lib, job)
    return _summary(job, detail=True, permission=perm)


def resume_intake(lib, intake_id, expected_version=None):
    with writer(lib.state):
        job = _load(lib, intake_id)
        _check_version(job, expected_version)
        if not scope_current(lib, job):
            raise ValueError('Unselected book files appeared beside this intake. Move them out of this book’s folder or submit a new intake with an explicit complete selection before resuming.')
        if job.get('active_operation') and _worker_busy(lib):
            raise ValueError('The current intake request is still finishing. Resume after it completes.')
        perm = _safe_job_permission(lib, job)
        sem_cfg = _semantic_config(lib.state)
        semantic_engine = sem_cfg.get('engine') if isinstance(sem_cfg.get('engine'), str) else None
        sources_current = _sources_current(job, lib)
        if job['status'] == 'complete' and sources_current:
            if can_retry_semantic(job, perm, semantic_engine):
                job['stage'] = 'semantic'
            else:
                return _summary(job, detail=True, permission=perm)
        if not sources_current:
            # This explicit resume authorizes examining the new bytes, without
            # transferring old target identities or results onto new content.
            updated = []
            sources = {source['path']: source for source in job['files']}
            for source in sources.values():
                path = Path(source['path'])
                if path.is_symlink() or not path.is_file():
                    raise ValueError('Restore the missing source files before resuming intake.')
                updated.append({**source, 'sha256': digest(path)})
            job['history'].append({'finished_at': now(), 'reason': 'source_changed', 'targets': job['targets'], 'files': job['files']})
            job.update(files=updated, targets=[], stage='registered', work_ids=[], work_titles=[])
            job['readiness'] = {
                'text': 'pending',
                'semantic': (
                    'skipped_local_only'
                    if perm['is_local_only'] and is_external_semantic_engine(semantic_engine)
                    else ('pending' if (_semantic_authorized(job) and not job.get('semantic_disarmed_by_permission_change')) else 'not_requested')
                ),
                'metadata_review': (
                    'skipped_local_only'
                    if perm['is_local_only']
                    else ('pending' if (_review_authorized(job) and not job.get('review_disarmed_by_permission_change')) else 'not_requested')
                ),
            }
        elif job.get('reason_code') == 'source_changed':
            # A timestamp-only change still needs the exact index's source
            # stat refreshed, but must not repeat completed paid reviews.
            job.update(stage='indexing', preserve_targets_on_index=True)
        elif (
            job.get('reason_code') in ('needs_ocr', 'partial_ocr', 'text_unavailable')
            or (job.get('readiness') or {}).get('text') in ('needs_ocr', 'unavailable')
            or (
                job.get('stage') == 'complete'
                and (job.get('readiness') or {}).get('text') == 'partial'
                and job.get('needs_ocr')
            )
        ):
            # Re-check indexing without discarding or replaying any completed paid reviews.
            job.update(stage='indexing', preserve_targets_on_index=True)
            readiness = job.setdefault('readiness', {})
            if readiness.get('semantic') == 'unavailable':
                readiness['semantic'] = (
                    'skipped_local_only'
                    if perm['is_local_only'] and is_external_semantic_engine(semantic_engine)
                    else ('pending' if (_semantic_authorized(job) and not job.get('semantic_disarmed_by_permission_change')) else 'not_requested')
                )
            if readiness.get('metadata_review') == 'unavailable':
                readiness['metadata_review'] = (
                    'skipped_local_only'
                    if perm['is_local_only']
                    else ('pending' if (_review_authorized(job) and not job.get('review_disarmed_by_permission_change')) else 'not_requested')
                )
        review_disarmed = bool(
            job.get('review_disarmed_by_permission_change')
            or job.get('readiness', {}).get('metadata_review') == 'not_requested'
            or not _review_authorized(job)
        )
        for target in job['targets']:
            if target['status'] in {'interrupted', 'retry_pending'}:
                # Every retry has a fresh durable request identity. Previous
                # uncertain reservations remain in the shared provider ledger.
                if perm['is_local_only']:
                    target['status'] = 'skipped_local_only'
                    target['continuation_pending'] = False
                elif not review_disarmed:
                    target['status'] = 'queued'
                    target['continuation_pending'] = False
        if perm['is_local_only']:
            _apply_local_only_to_job(job, semantic_engine)
        if job.get('stage') == 'semantic_running':
            job['stage'] = 'semantic'
        if job.get('semantic_refresh_pending') and job['stage'] not in ('registered', 'indexing'):
            if (
                not job.get('semantic_disarmed_by_permission_change')
                and not (perm['is_local_only'] and is_external_semantic_engine(semantic_engine))
            ):
                job['stage'] = 'semantic'
        from .disk_guard import check_build_space, exact_build_needed, semantic_build_needed
        if job.get('stage') in ('registered', 'indexing') or job.get('refresh_pending'):
            if exact_build_needed(lib):
                check_build_space(lib, 'exact')
        elif job.get('stage') == 'semantic':
            if (
                not (perm['is_local_only'] and is_external_semantic_engine(semantic_engine))
                and _semantic_authorized(job)
                and not job.get('semantic_disarmed_by_permission_change')
                and job.get('readiness', {}).get('semantic') != 'not_requested'
                and sem_cfg.get('enabled') is True
                and sem_cfg.get('full_build_approved') is True
            ):
                from .semantic_library import intake_source_bindings
                try:
                    bindings = intake_source_bindings(lib, job['files'])
                    file_ids = sorted(bindings)
                    need_sem = semantic_build_needed(
                        lib,
                        allowed_file_ids=file_ids,
                        source_bindings=bindings,
                    )
                except ValueError:
                    file_ids = None
                    need_sem = False
                if (need_sem or job.get('reason_code') == 'semantic_journal') and file_ids is not None:
                    check_build_space(
                        lib,
                        'semantic',
                        engine=sem_cfg.get('engine'),
                        scope='intake',
                        allowed_file_ids=file_ids,
                    )
        job.pop('semantic_retry_required', None)
        job.pop('refresh_error', None)
        job.pop('disk_guard', None)
        job.update(status='queued', reason='', reason_code=None, active_operation=None)
        _save(lib, job)
    return _summary(job, detail=True, permission=perm)


def authorize_review(lib, intake_id, expected_version=None):
    """Explicitly add review to an existing intake without changing its identity."""
    from .public_config import require_budget
    with writer(lib.state):
        job = _load(lib, intake_id)
        _check_version(job, expected_version)
        perm = _job_permission(lib, job)
        if perm['is_local_only']:
            raise ExternalAIProhibitedError(
                'Cannot authorize external AI metadata review for a local-only source '
                f"({perm['origin_label']}: {perm['reason']}). Change its AI processing "
                'permission with explicit confirmation before requesting AI review.'
            )
        if job.get('readiness', {}).get('text') == 'needs_ocr':
            raise ValueError(
                'This PDF has no readable text layer and requires OCR before AI metadata review can run.'
            )
        if job.get('readiness', {}).get('text') == 'unavailable':
            raise ValueError(
                'No readable text could be extracted from this source; resolve extraction errors before AI metadata review can run.'
            )
        require_budget(lib.state)
        if not can_request_review(job, perm):
            return _summary(job, detail=True, permission=perm)
        if job.get('active_operation'):
            raise ValueError('Wait for the current intake operation to finish before requesting metadata review.')
        if not scope_current(lib, job) or not _sources_current(job, lib):
            raise ValueError('The selected source files changed. Resolve and resume that intake before authorizing review.')
        was_disarmed = bool(job.pop('review_disarmed_by_permission_change', None))
        job['authorization'].update(review='every_indexed_heading', automatic_changes='supported_provisional',
                                    review_source='explicit_later_request', review_authorized_at=now(),
                                    review_approval_evidence='Explicit request to review this existing intake')
        requeue_statuses = ('not_requested', 'skipped_local_only', 'interrupted', 'retry_pending') if was_disarmed else ('not_requested', 'skipped_local_only')
        for target in job['targets']:
            if target['status'] in requeue_statuses:
                target['status'] = 'queued'
                target['continuation_pending'] = False
                target.pop('reason', None)
                target.pop('skipped_reason_code', None)
        job['readiness']['metadata_review'] = 'pending'
        if job['status'] == 'complete' or (
            job['status'] == 'needs_attention'
            and job.get('reason_code') == 'partial_ocr'
            and job.get('stage') == 'complete'
        ):
            job.update(status='queued', stage='reviewing', reason='', reason_code=None)
            job.pop('finished_at', None)
        _save(lib, job)
    return _summary(job, detail=True, permission=perm)


def set_intake_permission(
    lib,
    intake_id,
    permission,
    *,
    reason,
    origin='user_choice',
    confirm_less_restrictive=False,
    expected_version=None,
):
    """Update the durable source AI processing permission from an intake view.

    Changing to less restrictive requires explicit confirmation and never
    automatically starts paid semantic indexing or AI metadata review.
    """
    normalized_permission = normalize_permission(permission)
    locked_wids: list[str] = []
    if normalized_permission == LOCAL_ONLY:
        try:
            pre_job = _load(lib, intake_id)
            raw_pre_wids = pre_job.get('work_ids')
            pre_wids = [w for w in raw_pre_wids if isinstance(w, str) and w] if isinstance(raw_pre_wids, list) else []
            locked_wids = required_write_lock_work_ids_for_acquisition(
                lib,
                pre_job['acquisition_id'],
                work_ids=pre_wids,
            )
        except (OSError, ValueError):
            locked_wids = []
    while True:
        dispatch_ctx = permission_write_guard(lib.state, locked_wids) if normalized_permission == LOCAL_ONLY else contextlib.nullcontext()
        with dispatch_ctx:
            with writer(lib.state):
                job = _load(lib, intake_id)
                raw_job_wids = job.get('work_ids')
                safe_job_wids = [w for w in raw_job_wids if isinstance(w, str) and w] if isinstance(raw_job_wids, list) else []
                cat = lib._catalog()
                needed_lock_wids = required_write_lock_work_ids_for_acquisition(
                    lib,
                    job['acquisition_id'],
                    work_ids=safe_job_wids,
                    catalog=cat,
                )
                linked_works = list(dict.fromkeys([*safe_job_wids, *needed_lock_wids]))
                if normalized_permission == LOCAL_ONLY:
                    missing = [wid for wid in needed_lock_wids if wid not in locked_wids]
                    if missing:
                        locked_wids = sorted(set(locked_wids) | set(missing))
                        continue
                updated = set_acquisition_permission(
                    lib,
                    job['acquisition_id'],
                    permission,
                    reason=reason,
                    origin=origin,
                    confirm_less_restrictive=confirm_less_restrictive,
                    expected_version=expected_version,
                    work_ids=safe_job_wids,
                    locked=True,
                )
                reconciliation_warning = None
                try:
                    semantic_engine = _semantic_engine_from_config(lib.state)
                    if _reconcile_job_permission(job, updated['is_local_only'], semantic_engine):
                        _save(lib, job)
                    for wid in linked_works:
                        reconcile_intake_jobs_for_work(lib, wid, catalog=cat, locked=True, exclude_intake_id=job['id'])
                except Exception as exc:
                    LOG.warning(
                        'Linked intake reconciliation failed after committing AI permission for intake %s (%s).',
                        intake_id,
                        type(exc).__name__,
                    )
                    reconciliation_warning = (
                        'Linked intake jobs could not all be updated immediately; '
                        'permission guards still enforce this saved permission.'
                    )
                if reconciliation_warning:
                    updated = {**updated, 'reconciliation_warning': reconciliation_warning}
                return _summary(job, detail=True, permission=updated)


def undo_intake(lib, intake_id, event_id=None, expected_version=None):
    from .intake_curation import undo_automatic
    if expected_version is None:
        expected_version = _load(lib, intake_id)['version']
    return undo_automatic(lib, intake_id, event_id, expected_version=expected_version)


_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)


def _open_worker_lock(lock_path: Path):
    """Open an intake worker lock file without following symlinks, creating at 0o600."""
    from .ai_permissions import _assert_not_symlink
    state_dir = lock_path.parent
    _assert_not_symlink(state_dir, 'Library state directory', require_dir=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    _assert_not_symlink(lock_path, 'Intake worker lock', require_regular=True)
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_APPEND | _NOFOLLOW, 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, 'EMLINK', errno.ELOOP)):
            raise ValueError('Intake worker lock cannot be a symbolic link.') from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Intake worker lock must be a regular file.')
    except Exception:
        os.close(fd)
        raise
    return os.fdopen(fd, 'a+')


def _probe_lock_held(lock_path: Path) -> bool:
    """Return True if an existing lock file is currently flock-held, without creating files."""
    try:
        fd = os.open(lock_path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            raise ValueError('Intake worker lock must be an ordinary regular file.') from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Intake worker lock must be an ordinary regular file.')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


@contextlib.contextmanager
def _worker_claim(lib):
    with _open_worker_lock(lib.state / 'intake-worker.lock') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _worker_busy(lib):
    return _probe_lock_held(lib.state / 'intake-worker.lock')


def _worker_active(lib):
    return _probe_lock_held(lib.state / 'intake-worker-alive.lock') or _worker_busy(lib)


def _result_path(lib, job, target):
    return lib.state / 'intake-results' / job['id'] / (_identifier(target['attempt_id']) + '.json')


def _checkpoint_path(lib, job, target):
    return _result_path(lib, job, target).with_suffix('.checkpoint.json')


def _checkpoint(lib, job, target):
    try:
        value = read_json(_checkpoint_path(lib, job, target))
    except (ValueError, OSError):
        return None
    return value if isinstance(value, dict) else None


def _persist_checkpoint(lib, intake_id, target_id, value):
    with writer(lib.state):
        job = _load(lib, intake_id)
        target = _target(job, target_id)
        atomic_json(_checkpoint_path(lib, job, target), value)


def _targets(lib, job, *, locked_work_ids=None, unlockable_wids=None):
    catalog = lib._catalog()
    requested = {source['path'] for source in job['files']}
    files = [file for file in catalog['files'].values() if file['path'] in requested]
    work_ids = list(dict.fromkeys(file['work_id'] for file in files))
    if not work_ids:
        raise ValueError('The selected files did not produce an indexed book.')
    job['work_ids'] = work_ids
    # A path can name one part of an already indexed split book. Reviewing the
    # whole work requires monitoring every part, not merely the selected path.
    files = [file for file in catalog['files'].values() if file['work_id'] in work_ids]
    allowed = set(job.get('source_scope', {}).get('allowed_paths', requested))
    if any(file['path'] not in allowed for file in files):
        raise ValueError('The indexed work includes files outside this intake’s explicit selection.')
    job['files'] = [{'path': file['path'], 'sha256': file.get('sha256'), 'sequence': file.get('sequence', 0)} for file in files]
    job['work_titles'] = [catalog['works'][work_id]['title'] for work_id in work_ids]
    targets = []
    with lib._db() as db:
        for work_id in work_ids:
            title = catalog['works'][work_id]['title']
            targets.append({'id': work_id, 'work_id': work_id, 'scope': 'work', 'title': title,
                            'status': 'queued', 'attempts': 0, 'review_url': '/review/' + work_id})
            for section in db.execute('SELECT id,title,ordinal FROM sections WHERE work_id=? ORDER BY ordinal', (work_id,)):
                targets.append({'id': section['id'], 'work_id': work_id, 'scope': 'section', 'title': section['title'],
                                'ordinal': section['ordinal'], 'status': 'queued', 'attempts': 0,
                                'review_url': '/review/' + section['id']})
    ready = [f for f in files if f.get('available') and f.get('state') == 'ready']
    needs_ocr = [f for f in files if f.get('available') and f.get('state') == 'needs_ocr']
    partial_ocr = [f for f in ready if (f.get('pdf_text_layer') or {}).get('status') == 'partial']
    ocr_unresolved = needs_ocr + partial_ocr
    ocr_involved = [
        f for f in files
        if f in ocr_unresolved
        or isinstance((f.get('pdf_text_layer') or {}).get('ocr'), dict)
        or int((f.get('pdf_text_layer') or {}).get('pages_recognized_by_ocr', 0)) > 0
    ]
    if job.pop('preserve_targets_on_index', False):
        previous = {target['id']: target for target in job['targets']}
        targets = [copy.deepcopy(previous.get(target['id'], target)) for target in targets]
    cat_acqs = catalog.get('acquisitions') if isinstance(catalog, dict) else {}
    acq_id = job.get('acquisition_id')
    acq_record = cat_acqs.get(acq_id) if isinstance(cat_acqs, dict) and isinstance(acq_id, str) else None
    unlockable = unlockable_wids or {}
    need_locks_set: set[str] = set()
    store_load_err = None
    try:
        perm_store = _read_store(lib.state)
    except (OSError, ValueError) as exc:
        perm_store = None
        store_load_err = exc
    if locked_work_ids is not None:
        bindings = [(acq_id, work_id, acq_record) for work_id in work_ids]
        need_locks = (
            restrictive_bind_work_ids(lib, bindings, store=perm_store)
            if perm_store is not None
            else []
        )
        need_locks_set = set(need_locks)
        missing = [wid for wid in need_locks if wid not in locked_work_ids and wid not in unlockable]
        if missing:
            return missing
        for wid in sorted(need_locks_set & set(unlockable)):
            if not _safe_work_local_only(lib, wid):
                raise unlockable[wid]
    acqs_by_work = _acquisitions_by_work(catalog) if isinstance(catalog, dict) else {}
    for work_id in work_ids:
        if work_id in need_locks_set and work_id in unlockable:
            LOG.warning(
                'Could not acquire AI permission coordination lock during intake indexing for %s (%s); external AI remains blocked.',
                work_id,
                type(unlockable[work_id]).__name__,
            )
            continue
        if store_load_err is not None:
            LOG.warning(
                'Could not bind AI processing permission during intake indexing for %s (%s).',
                work_id,
                type(store_load_err).__name__,
            )
            continue
        try:
            if perm_store is None:
                perm_store = _read_store(lib.state)
            bind_acquisition_to_work(
                lib,
                acq_id,
                work_id,
                acquisition_record=acq_record,
                catalog=catalog,
                acquisitions_by_work=acqs_by_work,
                store=perm_store,
                locked=True,
            )
        except (OSError, ValueError) as exc:
            perm_store = None
            LOG.warning(
                'Could not bind AI processing permission during intake indexing for %s (%s).',
                work_id,
                type(exc).__name__,
            )
    if ready:
        # Requeue zero-attempt targets that were skipped solely because text was previously unavailable.
        targets = [
            {**{k: v for k, v in target.items() if k not in ('reason', 'skipped_reason_code')}, 'status': 'queued'}
            if (
                target.get('status') == 'skipped'
                and target.get('attempts', 0) == 0
                and (
                    target.get('skipped_reason_code') == 'needs_ocr'
                    or target.get('reason') in _TEXT_UNAVAILABLE_SKIP_REASONS
                )
            )
            else target
            for target in targets
        ]
    perm = _safe_job_permission(lib, job, catalog=catalog)
    if perm['is_local_only']:
        skip_reason = (
            'Skipped because the AI processing permission store could not be verified.'
            if perm.get('unavailable')
            else 'Skipped because this source is marked local-only (AI processing permission).'
        )
        targets = [
            {**target, 'status': 'skipped_local_only', 'reason': skip_reason}
            if target.get('status') in ('queued', 'not_requested') else target
            for target in targets
        ]
        job['readiness']['metadata_review'] = 'skipped_local_only'
        if is_external_semantic_engine(_semantic_engine_from_config(lib.state)):
            job['readiness']['semantic'] = 'skipped_local_only'
    elif (
        not _review_authorized(job)
        or job.get('review_disarmed_by_permission_change')
        or job.get('readiness', {}).get('metadata_review') == 'not_requested'
    ):
        targets = [
            {**{k: v for k, v in target.items() if k not in ('reason', 'skipped_reason_code')}, 'status': 'not_requested'}
            if target.get('status') in ('queued', 'skipped_local_only') else target
            for target in targets
        ]
    if needs_ocr and not ready:
        job['readiness']['text'] = 'needs_ocr'
        targets = [
            {**target, 'status': 'skipped', 'skipped_reason_code': 'needs_ocr', 'reason': _SKIP_REASON_NEEDS_OCR}
            if target.get('status') == 'queued' else target
            for target in targets
        ]
    elif len(ready) == len(files) and not partial_ocr:
        job['readiness']['text'] = 'ready'
    elif ready:
        job['readiness']['text'] = 'partial'
    else:
        job['readiness']['text'] = 'unavailable'
        targets = [
            {**target, 'status': 'skipped', 'reason': _SKIP_REASON_TEXT_UNAVAILABLE}
            if target.get('status') == 'queued' else target
            for target in targets
        ]
    job['targets'] = targets
    if ocr_unresolved:
        job['needs_ocr'] = True
    else:
        job.pop('needs_ocr', None)
    if ocr_involved:
        reports = []
        for f in ocr_involved:
            pdf_info = f.get('pdf_text_layer') or {}
            ocr = pdf_info.get('ocr') if isinstance(pdf_info.get('ocr'), dict) else {}
            pages_rec = int(pdf_info.get('pages_recognized_by_ocr', ocr.get('pages_recognized', 0)))
            pages_need = int(pdf_info.get('pages_needing_ocr', 0))
            duration_ms = int(ocr.get('duration_ms', 0))
            low_blocks = int(ocr.get('low_confidence_block_count', 0))
            low_pages = int(ocr.get('low_confidence_page_count', 0))
            low_folio_pages = int(ocr.get('low_confidence_folio_page_count', 0))
            if f.get('error'):
                message = f['error']
            elif pages_need > 0 and ocr.get('status') == 'unavailable':
                message = ocr.get('unavailable_reason') or 'Some PDF pages lack a text layer and on-device OCR is unavailable on this platform.'
            elif pages_need > 0 and ocr.get('skipped_limit_pages'):
                message = f"Recognized {pages_rec} scanned page(s) on-device; {len(ocr['skipped_limit_pages'])} page(s) exceeded the per-PDF OCR page limit."
            elif pages_need > 0 and ocr.get('timed_out_pages'):
                message = f"Recognized {pages_rec} scanned page(s) on-device; {len(ocr['timed_out_pages'])} page(s) timed out."
            elif pages_need > 0:
                message = 'Some PDF pages lack recognized text and still require OCR.'
            else:
                if low_blocks > 0 and low_folio_pages > 0:
                    flag_note = (
                        f" ({low_blocks} low-confidence {'block' if low_blocks == 1 else 'blocks'} and "
                        f"{low_folio_pages} low-confidence printed {'folio' if low_folio_pages == 1 else 'folios'} flagged)."
                    )
                elif low_blocks > 0:
                    flag_note = f" ({low_blocks} low-confidence {'block' if low_blocks == 1 else 'blocks'} flagged)."
                elif low_pages > 0:
                    flag_note = (
                        f" (low-confidence printed {'folio' if low_pages == 1 else 'folios'} on "
                        f"{low_pages} {'page' if low_pages == 1 else 'pages'} flagged)."
                    )
                else:
                    flag_note = '.'
                message = (
                    f"Recognized {pages_rec} scanned {'page' if pages_rec == 1 else 'pages'} on-device "
                    f"in {duration_ms / 1000.0:.2f}s{flag_note}"
                )
            reports.append({
                'path': f['path'],
                'status': pdf_info.get('status', 'missing_needs_ocr'),
                'page_count': int(pdf_info.get('page_count', 0)),
                'pages_with_text': int(pdf_info.get('pages_with_text', 0)),
                'pages_with_native_text': int(pdf_info.get('pages_with_native_text', 0)),
                'pages_recognized_by_ocr': pages_rec,
                'pages_needing_ocr': pages_need,
                'image_only_pages': list(pdf_info.get('image_only_pages', []))[:50],
                'ocr_pages': list(pdf_info.get('ocr_pages', []))[:50],
                'ocr_status': ocr.get('status'),
                'engine': ocr.get('engine'),
                'local_only': bool(ocr.get('local_only', True)),
                'recognition_level_requested': ocr.get('recognition_level_requested'),
                'recognition_level_used': ocr.get('recognition_level_used'),
                'fallback_reason': ocr.get('fallback_reason'),
                'cached': bool(ocr.get('cached', False)),
                'ocr_duration_ms': duration_ms,
                'ocr_duration_seconds': round(duration_ms / 1000.0, 3),
                'low_confidence_threshold': ocr.get('low_confidence_threshold'),
                'low_confidence_page_count': low_pages,
                'low_confidence_pages': list(ocr.get('low_confidence_pages', []))[:50],
                'low_confidence_folio_page_count': low_folio_pages,
                'low_confidence_block_count': low_blocks,
                'ocr_block_count': int(ocr.get('ocr_block_count', 0)),
                'mean_confidence': ocr.get('mean_confidence'),
                'min_confidence': ocr.get('min_confidence'),
                'failed_pages': list(ocr.get('failed_pages', []))[:50],
                'timed_out_pages': list(ocr.get('timed_out_pages', []))[:50],
                'skipped_limit_pages': list(ocr.get('skipped_limit_pages', []))[:50],
                'limits': copy.deepcopy(ocr.get('limits', {})),
                'limits_hit': list(ocr.get('limits_hit', [])),
                'unavailable_reason': ocr.get('unavailable_reason'),
                'message': message,
            })
        total_ms = sum(r['ocr_duration_ms'] for r in reports)
        all_limits_hit = list(dict.fromkeys(hit for r in reports for hit in r['limits_hit']))
        sample_limits = next((r['limits'] for r in reports if r['limits']), {})
        job['ocr_report'] = reports
        job['ocr_coverage'] = {
            'files_with_ocr': sum(r['pages_recognized_by_ocr'] > 0 for r in reports),
            'files_needing_ocr': sum(r['pages_needing_ocr'] > 0 for r in reports),
            'pages_with_native_text': sum(r['pages_with_native_text'] for r in reports),
            'pages_recognized': sum(r['pages_recognized_by_ocr'] for r in reports),
            'pages_needing_ocr': sum(r['pages_needing_ocr'] for r in reports),
            'low_confidence_pages': sum(r['low_confidence_page_count'] for r in reports),
            'low_confidence_folio_pages': sum(r['low_confidence_folio_page_count'] for r in reports),
            'low_confidence_blocks': sum(r['low_confidence_block_count'] for r in reports),
            'ocr_blocks': sum(r['ocr_block_count'] for r in reports),
            'ocr_duration_ms': total_ms,
            'ocr_duration_seconds': round(total_ms / 1000.0, 3),
            'cached_files': sum(bool(r['cached']) for r in reports),
            'engines': sorted({r['engine'] for r in reports if r.get('engine')}),
            'local_only': True,
            'limits': copy.deepcopy(sample_limits),
            'limits_hit': all_limits_hit,
        }
    else:
        job.pop('ocr_report', None)
        job.pop('ocr_coverage', None)
    job['extraction_errors'] = [{'path': f['path'], 'error': f.get('error', 'Source text is unavailable.')} for f in files if f not in ready]
    return []


def _recover(lib, job):
    """Called only while owning the cross-process worker claim."""
    changed = False
    for target in job['targets']:
        if target['status'] != 'running':
            continue
        checkpoint = _checkpoint(lib, job, target) if target.get('attempt_id') else None
        if target.get('attempt_id') and _result_path(lib, job, target).is_file() and not (checkpoint and checkpoint.get('in_flight')):
            target['status'] = 'generated'
            try:
                saved_result = read_json(_result_path(lib, job, target), {})
                target['continuation_pending'] = isinstance(saved_result, dict) and saved_result.get('failure_reason') == 'paused'
            except (ValueError, OSError):
                pass  # _review reports an unreadable saved result without retry.
        elif checkpoint and not checkpoint.get('in_flight'):
            # Completed provider responses are durable before the next stage.
            # Reconstruct them and continue only genuinely unstarted work.
            target.update(status='queued', continuation_pending=True)
        else:
            target['status'] = 'interrupted'
            _pause(job, 'uncertain', 'A review was interrupted before its result was saved. Its possible cost remains reserved. Resume explicitly to try again.')
        # No provider remains active under this process-wide worker claim,
        # including after a crash between saving a partial result and closing
        # its foreground generation segment.
        journal_path = lib.state / 'review-jobs' / (target['id'] + '.json')
        journal = read_json(journal_path, {})
        previous = journal.get('requests', {}).get(target.get('generation_id', target.get('attempt_id')))
        if previous and previous.get('status') == 'running':
            previous.update(status='interrupted', finished_at=now())
            atomic_json(journal_path, journal)
        changed = True
    if job['stage'] == 'semantic_running':
        _pause(job, 'uncertain', 'Semantic indexing was interrupted. Existing text remains available; resume explicitly to continue metered work.')
        changed = True
    if changed:
        job['active_operation'] = None
        _save(lib, job)
    return changed


def _refresh(lib, intake_id):
    with writer(lib.state):
        job = _load(lib, intake_id)
        if not job.get('refresh_pending'):
            return
        if not scope_current(lib, job) or not _sources_current(job, lib):
            changed_scope = not scope_current(lib, job)
            _pause(job, 'scope_changed' if changed_scope else 'source_changed',
                   'The selected source files changed before search refresh. Saved corrections are retained; resolve the source selection before resuming.')
            _save(lib, job)
            return
        job['active_operation'] = {'kind': 'refresh', 'pid': os.getpid()}
        _save(lib, job)
    from .disk_guard import InsufficientDiskSpace
    try:
        lib.sync(semantic=False)
    except InsufficientDiskSpace as exc:
        with writer(lib.state):
            job = _load(lib, intake_id)
            job['refresh_error'] = str(exc)
            job['disk_guard'] = exc.details
            job['active_operation'] = None
            _pause(job, 'disk_space', 'Saved changes are retained, but refreshing the search index could not start. ' + str(exc))
            _save(lib, job)
        return
    except Exception:
        with writer(lib.state):
            job = _load(lib, intake_id)
            job['refresh_error'] = 'Saved changes are retained, but the search refresh did not finish.'
            job['active_operation'] = None
            _save(lib, job)
        return
    with writer(lib.state):
        job = _load(lib, intake_id)
        job.update(refresh_pending=False, reviewed_since_refresh=0, active_operation=None)
        job.pop('refresh_error', None)
        job.pop('disk_guard', None)
        settings = _semantic_config(lib.state)
        perm = _safe_job_permission(lib, job)
        if perm['is_local_only'] and is_external_semantic_engine(settings.get('engine')):
            job['readiness']['semantic'] = 'skipped_local_only'
            job['semantic_refresh_pending'] = False
        elif (
            _semantic_authorized(job)
            and not job.get('semantic_disarmed_by_permission_change')
            and job.get('readiness', {}).get('semantic') != 'not_requested'
            and settings.get('enabled') is True
            and settings.get('full_build_approved') is True
        ):
            job['readiness']['semantic'] = 'pending'
            job['semantic_refresh_pending'] = True
            if job['status'] in {'queued', 'running'} and not job.get('semantic_retry_required'):
                job['stage'] = 'semantic'
        _save(lib, job)


def _index(lib, intake_id, *, scoped=False):
    with writer(lib.state):
        job = _load(lib, intake_id)
        if job['status'] == 'paused':
            return
        if not scope_current(lib, job):
            _pause(job, 'scope_changed', 'Unselected book files appeared in this book’s folder. Move them out or submit an explicit complete selection; intake has not expanded to include them.')
            _save(lib, job)
            return
        job.update(stage='indexing', status='running', active_operation={'kind': 'indexing', 'pid': os.getpid()})
        _save(lib, job)
    from .disk_guard import InsufficientDiskSpace
    failure_stage = 'exact_sync'
    try:
        if scoped:
            scoped_paths = [
                source['path']
                for source in (job.get('files') or [])
                if isinstance(source, dict) and isinstance(source.get('path'), str) and source['path']
            ]
            lib._sync_exact(job['path'], rebuild=False, scope_paths=scoped_paths or None)
        else:
            lib.sync(job['path'], semantic=False)
        failure_stage = 'review_targets'
        locked_wids: list[str] = []
        unlockable_wids: dict[str, Exception] = {}
        while True:
            attempt_lock_wids = [wid for wid in locked_wids if wid not in unlockable_wids]
            with contextlib.ExitStack() as stack:
                try:
                    stack.enter_context(permission_write_guard(lib.state, attempt_lock_wids))
                except (OSError, ValueError) as lock_exc:
                    if len(attempt_lock_wids) == 1:
                        unlockable_wids[attempt_lock_wids[0]] = lock_exc
                    else:
                        found_any = False
                        for wid in attempt_lock_wids:
                            probe_err = probe_work_dispatch_lock(lib.state, wid)
                            if probe_err is not None:
                                unlockable_wids[wid] = probe_err
                                found_any = True
                        if not found_any:
                            for wid in attempt_lock_wids:
                                unlockable_wids[wid] = lock_exc
                    continue
                with writer(lib.state):
                    job = _load(lib, intake_id)
                    missing_locks = _targets(lib, job, locked_work_ids=attempt_lock_wids, unlockable_wids=unlockable_wids)
                    if missing_locks:
                        locked_wids = sorted(set(locked_wids) | set(missing_locks))
                        continue
                    job.pop('indexing_error', None)
                    job.pop('disk_guard', None)
                    if job.get('readiness', {}).get('text') == 'needs_ocr':
                        if job['readiness'].get('semantic') == 'pending':
                            job['readiness']['semantic'] = 'unavailable'
                        if job['readiness'].get('metadata_review') == 'pending':
                            job['readiness']['metadata_review'] = 'unavailable'
                        ocr_cov = job.get('ocr_coverage') or {}
                        hits = ocr_cov.get('limits_hit') or []
                        if 'platform_unavailable' in hits:
                            needs_ocr_reason = (
                                'No readable text layer was found in this PDF. Image-only scans require on-device '
                                'macOS Vision OCR, which is unavailable on this platform.'
                            )
                        elif 'timeout' in hits:
                            needs_ocr_reason = (
                                'No readable text layer was found in this PDF, and on-device OCR timed out '
                                'before recognizing readable text.'
                            )
                        elif any(r.get('ocr_status') == 'no_text_recognized' for r in job.get('ocr_report', [])):
                            needs_ocr_reason = (
                                'No readable text layer was found in this PDF, and on-device OCR recognized '
                                'no readable text on the scanned pages.'
                            )
                        else:
                            needs_ocr_reason = (
                                'No readable text layer was found in this PDF. Image-only scans require OCR '
                                'before their text can be read or searched.'
                            )
                        job.update(
                            status='needs_attention',
                            stage='complete',
                            reason_code='needs_ocr',
                            reason=needs_ocr_reason,
                            active_operation=None,
                            finished_at=now(),
                        )
                    elif job.get('readiness', {}).get('text') == 'unavailable':
                        if job['readiness'].get('semantic') == 'pending':
                            job['readiness']['semantic'] = 'unavailable'
                        if job['readiness'].get('metadata_review') == 'pending':
                            job['readiness']['metadata_review'] = 'unavailable'
                        job.update(
                            status='needs_attention',
                            stage='complete',
                            reason_code='text_unavailable',
                            reason=(
                                'No readable text could be extracted from the selected source files. '
                                'Check the extraction errors before trying again.'
                            ),
                            active_operation=None,
                            finished_at=now(),
                        )
                    else:
                        perm = _safe_job_permission(lib, job)
                        if job['readiness'].get('semantic') == 'unavailable':
                            job['readiness']['semantic'] = (
                                'skipped_local_only'
                                if perm['is_local_only'] and is_external_semantic_engine(_semantic_engine_from_config(lib.state))
                                else (
                                    'pending'
                                    if _semantic_authorized(job) and not job.get('semantic_disarmed_by_permission_change')
                                    else 'not_requested'
                                )
                            )
                        if job['readiness'].get('metadata_review') == 'unavailable':
                            job['readiness']['metadata_review'] = (
                                'skipped_local_only'
                                if perm['is_local_only']
                                else (
                                    'pending'
                                    if _review_authorized(job) and not job.get('review_disarmed_by_permission_change')
                                    else 'not_requested'
                                )
                            )
                        job.update(stage='semantic', active_operation=None)
                    _save(lib, job)
                    break
    except InsufficientDiskSpace as exc:
        with writer(lib.state):
            job = _load(lib, intake_id)
            job['indexing_error'] = {'stage': failure_stage, 'error_type': type(exc).__name__[:120],
                                     'occurred_at': now()}
            job['disk_guard'] = exc.details
            _pause(job, 'disk_space', str(exc))
            job.update(stage='registered', active_operation=None)
            _save(lib, job)
    except Exception as exc:
        with writer(lib.state):
            job = _load(lib, intake_id)
            # Sync also builds and publishes the index; a failure here does not
            # establish an extraction defect. Keep a bounded diagnostic without
            # exception messages, tracebacks, book text, or credential values.
            job['indexing_error'] = {'stage': failure_stage, 'error_type': type(exc).__name__[:120],
                                     'occurred_at': now()}
            _pause(job, 'indexing', 'Text indexing did not finish. Verified files are retained; resume to retry indexing without downloading again.')
            job.update(stage='registered', active_operation=None)
            _save(lib, job)


def _semantic(lib, intake_id):
    settings = _semantic_config(lib.state)
    external_semantic = is_external_semantic_engine(settings.get('engine'))
    with writer(lib.state):
        job = _load(lib, intake_id)
        if job['status'] == 'paused':
            return
        perm = _safe_job_permission(lib, job)
        if perm['is_local_only'] and external_semantic:
            job['readiness']['semantic'] = 'skipped_local_only'
            job['semantic_refresh_pending'] = False
            job['stage'] = 'reviewing'
            _save(lib, job)
            return
        disarmed = bool(
            not _semantic_authorized(job)
            or job.get('semantic_disarmed_by_permission_change')
            or job.get('readiness', {}).get('semantic') == 'not_requested'
        )
        if disarmed or settings.get('enabled') is not True or settings.get('full_build_approved') is not True:
            job['readiness']['semantic'] = 'not_requested' if disarmed else 'disabled'
            job['stage'] = 'reviewing'
            _save(lib, job)
            return
        job.update(stage='semantic_running', active_operation={'kind': 'semantic', 'pid': os.getpid()})
        job['status'] = 'running'
        _save(lib, job)
    from .disk_guard import InsufficientDiskSpace
    observed_external: dict[str, bool | None] = {'value': None}

    def _semantic_continue(*, engine=None):
        live_engine = engine if engine is not None else _semantic_engine_from_config(lib.state)
        is_ext = is_external_semantic_engine(live_engine)
        observed_external['value'] = is_ext
        return _may_continue(lib, intake_id, external_provider=is_ext, stage='semantic')

    try:
        from .semantic_library import build_index, intake_source_bindings
        bindings = intake_source_bindings(lib, job['files'])
        build_index(lib, should_continue=_semantic_continue, budget_scope='monthly',
                    allowed_file_ids=sorted(bindings), source_bindings=bindings)
    except InsufficientDiskSpace as exc:
        with writer(lib.state):
            job = _load(lib, intake_id)
            job['readiness']['semantic'] = 'pending'
            job.update(stage='semantic', active_operation=None)
            job['semantic_retry_required'] = True
            job['semantic_reason'] = str(exc)
            job['disk_guard'] = exc.details
            _pause(job, 'disk_space', str(exc))
            _save(lib, job)
        return
    except ExternalAIProhibitedError:
        with writer(lib.state):
            job = _load(lib, intake_id)
            if _safe_job_permission(lib, job)['is_local_only']:
                job['readiness']['semantic'] = 'skipped_local_only'
                job['semantic_refresh_pending'] = False
                job.pop('disk_guard', None)
                job.update(stage='reviewing', active_operation=None)
                _save(lib, job)
                return
            if job.get('semantic_disarmed_by_permission_change'):
                job['readiness']['semantic'] = 'not_requested'
                job['semantic_refresh_pending'] = False
                job.pop('disk_guard', None)
                job.update(stage='reviewing', active_operation=None)
                _save(lib, job)
                return
            job['readiness']['semantic'] = 'pending'
            job['semantic_retry_required'] = True
            job['semantic_reason'] = (
                'Semantic indexing stopped because another source in the shared generation changed to local-only. '
                'This book remains eligible; resume to rebuild without the restricted source.'
            )
            job.pop('disk_guard', None)
            job.update(stage='semantic', active_operation=None)
            _pause(
                job,
                'semantic_permission_changed',
                'Semantic indexing paused because another source in the shared semantic generation became local-only. '
                'This book remains eligible; resume to rebuild without the restricted source.',
            )
            _save(lib, job)
        return
    except Exception as exc:
        from .budget import BudgetExceeded
        from .semantic_library import ExactGenerationChanged, SemanticPaused, SemanticPermissionChanged
        from .semantic_retention import SemanticJournalError
        with writer(lib.state):
            job = _load(lib, intake_id)
            if isinstance(exc, SemanticPaused):
                is_ext_now = (
                    observed_external['value']
                    if observed_external['value'] is not None
                    else is_external_semantic_engine(_semantic_engine_from_config(lib.state))
                )
                if is_ext_now and _safe_job_permission(lib, job)['is_local_only']:
                    job['readiness']['semantic'] = 'skipped_local_only'
                    job['semantic_refresh_pending'] = False
                    job.pop('disk_guard', None)
                    job.update(stage='reviewing', active_operation=None)
                    _save(lib, job)
                    return
                if is_ext_now and job.get('semantic_disarmed_by_permission_change'):
                    job['readiness']['semantic'] = 'not_requested'
                    job['semantic_refresh_pending'] = False
                    job.pop('disk_guard', None)
                    job.update(stage='reviewing', active_operation=None)
                    _save(lib, job)
                    return
                job['readiness']['semantic'] = 'pending'
                job.update(stage='semantic', active_operation=None)
                if job['status'] != 'paused':
                    _pause(job, 'user', 'Semantic indexing paused. Completed indexing work is retained.')
                _save(lib, job)
                return
            if isinstance(exc, SemanticPermissionChanged):
                is_ext_now = is_external_semantic_engine(_semantic_engine_from_config(lib.state))
                if is_ext_now and _safe_job_permission(lib, job)['is_local_only']:
                    job['readiness']['semantic'] = 'skipped_local_only'
                    job['semantic_refresh_pending'] = False
                    job.pop('disk_guard', None)
                    job.update(stage='reviewing', active_operation=None)
                    _save(lib, job)
                    return
                if is_ext_now and job.get('semantic_disarmed_by_permission_change'):
                    job['readiness']['semantic'] = 'not_requested'
                    job['semantic_refresh_pending'] = False
                    job.pop('disk_guard', None)
                    job.update(stage='reviewing', active_operation=None)
                    _save(lib, job)
                    return
                job['readiness']['semantic'] = 'pending'
                job['semantic_retry_required'] = True
                job['semantic_reason'] = str(exc)
                job.pop('disk_guard', None)
                job.update(stage='semantic', active_operation=None)
                _pause(
                    job,
                    'semantic_permission_changed',
                    'Semantic indexing paused because source AI permissions changed during indexing. '
                    'Cached vectors are safe; resume to publish a current index.',
                )
                _save(lib, job)
                return
            job['readiness']['semantic'] = 'pending'
            job.update(stage='semantic', active_operation=None)
            if isinstance(exc, ExactGenerationChanged):
                job['semantic_retry_required'] = True
                job['semantic_reason'] = str(exc)
                _pause(job, 'exact_index_changed', 'The exact text index changed before semantic indexing started. Existing text remains available and no paid requests were started; resume to check disk space and continue.')
                _save(lib, job)
                return
            if isinstance(exc, SemanticJournalError):
                job['semantic_retry_required'] = True
                safe_reason = (
                    'Semantic indexing paused because semantic operation journals could not be verified. '
                    'Existing text remains available. Inspect or repair semantic state and resume explicitly; '
                    'uncertain provider charges remain reserved.'
                )
                job['semantic_reason'] = safe_reason
                _pause(job, 'semantic_journal', safe_reason)
                _save(lib, job)
                return
            job['semantic_retry_required'] = True
            job['semantic_reason'] = 'Semantic indexing did not finish. Existing text remains available; resume indexing explicitly to retry.'
            _pause(job, 'budget' if isinstance(exc, BudgetExceeded) else 'provider',
                   'Semantic indexing is pending. Text remains available. Resume explicitly when the budget or provider issue is resolved; uncertain provider charges remain reserved.')
            _save(lib, job)
        return
    with writer(lib.state):
        job = _load(lib, intake_id)
        is_ext_now = is_external_semantic_engine(_semantic_engine_from_config(lib.state))
        if is_ext_now and _safe_job_permission(lib, job)['is_local_only']:
            job['readiness']['semantic'] = 'skipped_local_only'
        elif is_ext_now and job.get('semantic_disarmed_by_permission_change'):
            job['readiness']['semantic'] = 'not_requested'
        else:
            job['readiness']['semantic'] = 'ready'
        job['semantic_refresh_pending'] = False
        job.pop('semantic_retry_required', None)
        job.pop('semantic_reason', None)
        job.pop('disk_guard', None)
        job.update(stage='reviewing', active_operation=None)
        _save(lib, job)


def _target(job, target_id):
    return next(target for target in job['targets'] if target['id'] == target_id)


def _finish_target(lib, intake_id, target_id, **updates):
    with writer(lib.state):
        job = _load(lib, intake_id)
        target = _target(job, target_id)
        was_terminal = target['status'] in TERMINAL
        target.update(**updates, finished_at=now())
        if not was_terminal and target['status'] in TERMINAL:
            job['reviewed_since_refresh'] += 1
        job['active_operation'] = None
        _save(lib, job)


def _may_continue(lib, intake_id, *, external_provider=True, stage='review'):
    """Recheck authorization between provider stages, never during a request."""
    with writer(lib.state):
        job = _load(lib, intake_id)
        if job['status'] == 'paused':
            return False
        if external_provider:
            perm = _safe_job_permission(lib, job)
            if perm.get('unavailable'):
                if stage == 'review':
                    _pause(
                        job,
                        'permission_unavailable',
                        'AI processing permission could not be verified because permission or acquisition state is unreadable. Saved review stages are retained; repair state and resume explicitly.',
                    )
                    _save(lib, job)
                return False
            if perm['is_local_only']:
                return False
            if stage == 'semantic' and job.get('semantic_disarmed_by_permission_change'):
                return False
            if stage == 'review' and job.get('review_disarmed_by_permission_change'):
                return False
            if _paid_blocker([read_json(path, {}) for path in (lib.state / 'intakes').glob('*.json')], lib):
                return False
        if not scope_current(lib, job):
            _pause(job, 'scope_changed', 'Unselected files appeared beside this book. No further paid request will start until its scope is resolved.')
            _save(lib, job)
            return False
        if not _sources_current(job, lib):
            _pause(job, 'source_changed', 'The source changed during this review. Its completed results are retained; resume against the updated source.')
            _save(lib, job)
            return False
    return True


def _may_start_stage_locked(lib, intake_id) -> bool:
    """Check saved intake pause and disarm state while caller holds writer(lib.state)."""
    try:
        job = _load(lib, intake_id)
    except (OSError, ValueError, LookupError):
        return False
    if job.get('status') == 'paused':
        return False
    if _safe_job_permission(lib, job)['is_local_only']:
        return False
    if job.get('review_disarmed_by_permission_change'):
        return False
    return True


def _review(lib, intake_id, target_id):
    from .review_ai import suggest
    from .review_jobs import begin_generation, finish_generation
    with writer(lib.state):
        job = _load(lib, intake_id)
        if not _review_authorized(job):
            return
        target = _target(job, target_id)
        source_local_only = _safe_job_permission(lib, job)['is_local_only'] or _safe_work_local_only(lib, target['work_id'])
        continuing = bool(target.get('continuation_pending'))
        checkpoint = _checkpoint(lib, job, target) if continuing else None
        result = None
        if target['status'] == 'generated':
            try:
                saved_result = read_json(_result_path(lib, job, target))
            except (ValueError, OSError):
                saved_result = None
            valid_saved = (
                isinstance(saved_result, dict)
                and isinstance(saved_result.get('suggestions'), list)
                and isinstance(saved_result.get('unresolved'), list)
                and saved_result.get('status') in {'complete', 'partial', 'unavailable', 'failed'}
            )
            if valid_saved and saved_result.get('failure_reason') != 'paused':
                # An already-saved completed result requires no external provider call;
                # allow local recovery and application even if the source is now local-only.
                result = saved_result
            elif not valid_saved:
                if source_local_only:
                    target.update(
                        status='skipped_local_only',
                        reason='Skipped because this source is marked local-only (AI processing permission).',
                        finished_at=now(),
                    )
                    job['readiness']['metadata_review'] = 'skipped_local_only'
                    job['active_operation'] = None
                    _save(lib, job)
                    return
                target['status'] = 'interrupted'
                _pause(job, 'result_missing', 'A saved review result is missing or unreadable. No new paid request was made. Resume explicitly if you want to request a replacement.')
                _save(lib, job)
                return
            else:
                checkpoint = _checkpoint(lib, job, target)
                if source_local_only and not _checkpoint_has_reusable_responses(checkpoint):
                    target.update(
                        status='skipped_local_only',
                        reason='Skipped because this source is marked local-only (AI processing permission).',
                        finished_at=now(),
                    )
                    job['readiness']['metadata_review'] = 'skipped_local_only'
                    job['active_operation'] = None
                    _save(lib, job)
                    return
                if checkpoint is None:
                    target['status'] = 'interrupted'
                    _pause(job, 'result_missing', 'The paused review’s saved stages are unavailable. Resume explicitly to request a replacement.')
                    _save(lib, job)
                    return
                continuing = True
                result = None
        elif source_local_only and not (continuing and _checkpoint_has_reusable_responses(checkpoint)):
            target.update(
                status='skipped_local_only',
                reason='Skipped because this source is marked local-only (AI processing permission).',
                finished_at=now(),
            )
            job['readiness']['metadata_review'] = 'skipped_local_only'
            job['active_operation'] = None
            _save(lib, job)
            return
    if result is None:
        try:
            context = lib.review_context(target_id)
        except (ValueError, KeyError):
            _finish_target(lib, intake_id, target_id, status='stale', reason='This source target is unavailable. Review its updated structure before retrying.')
            return
        if not context.get('source_current'):
            with writer(lib.state):
                job = _load(lib, intake_id)
                _pause(job, 'source_changed', 'The source changed. Resume to re-index it before continuing reviews.')
                _save(lib, job)
            return
        if continuing and (checkpoint is None or checkpoint.get('revision') != context['revision']):
            _finish_target(lib, intake_id, target_id, status='stale', reason='The information changed while this review was paused. Saved stages were retained without sending another request; review the updated information manually.')
            return
        target_evidence = [source for source in context.get('evidence', []) if source.get('in_target')]
        coverage = copy.deepcopy(context.get('coverage', {}))
        coverage['complete'] = bool(context.get('coverage_complete'))
        if target['scope'] == 'section' and not any(source.get('kind') not in ('heading', 'pagebreak') and source.get('text', '').strip() for source in target_evidence):
            _finish_target(lib, intake_id, target_id, status='non_substantive', coverage=coverage,
                           reason='This indexed heading has no substantive target text. It was accounted for without a paid review.')
            return
        if target['scope'] == 'section':
            book_draft = read_json(lib.state / 'reviews' / (_identifier(target['work_id']) + '.json'), {})
            context['intake_book_assessments'] = [copy.deepcopy(assessment) for assessment in book_draft.get('assessments', [])
                if assessment.get('kind') == 'edition' and not assessment.get('stale')
                and assessment.get('book_revision') == context.get('book_revision')][:4]
        with writer(lib.state):
            job = _load(lib, intake_id)
            if job['status'] == 'paused' or not _review_authorized(job):
                return
            target = _target(job, target_id)
            rechecked_local_only = _safe_job_permission(lib, job)['is_local_only'] or _safe_work_local_only(lib, target['work_id'])
            reusable_checkpoint = continuing and _checkpoint_has_reusable_responses(checkpoint)
            review_disarmed = bool(
                job.get('review_disarmed_by_permission_change')
                or job.get('readiness', {}).get('metadata_review') == 'not_requested'
            )
            if target.get('status') not in ('queued', 'generated'):
                return
            if review_disarmed and not reusable_checkpoint:
                target.update(status='not_requested', continuation_pending=False)
                target.pop('reason', None)
                job['active_operation'] = None
                _save(lib, job)
                return
            if rechecked_local_only and not reusable_checkpoint:
                return
            if not continuing:
                target.update(attempts=target['attempts'] + 1, attempt_id=uid('intake_attempt'),
                              revision=context['revision'], coverage=coverage, started_at=now())
            target.update(status='running', generation_id=uid('intake_continuation') if continuing else target['attempt_id'])
            job['active_operation'] = {'kind': 'review', 'target_id': target_id, 'pid': os.getpid()}
            job.update(status='running', reason='', reason_code=None)
            _save(lib, job)
            attempt_id = target['attempt_id']
            generation_id = target['generation_id']
        try:
            claim = begin_generation(lib, target_id, context['revision'], generation_id)
            if claim.get('replay'):
                raise ValueError('This paid review attempt has already been claimed.')
            result = suggest(lib, context, allow_external=target['scope'] == 'work',
                             should_continue=lambda: _may_continue(lib, intake_id),
                             should_start_locked=lambda: _may_start_stage_locked(lib, intake_id),
                             checkpoint=checkpoint,
                             on_checkpoint=lambda value: _persist_checkpoint(lib, intake_id, target_id, value))
        except ExternalAIProhibitedError:
            try:
                finish_generation(lib, target_id, generation_id, status='skipped_local_only')
            except Exception:
                pass
            with writer(lib.state):
                job = _load(lib, intake_id)
                _target(job, target_id).update(
                    status='skipped_local_only',
                    reason='Skipped because this source is marked local-only (AI processing permission).',
                    finished_at=now(),
                )
                job['readiness']['metadata_review'] = 'skipped_local_only'
                job['active_operation'] = None
                _save(lib, job)
            return
        except Exception:
            with writer(lib.state):
                job = _load(lib, intake_id)
                _target(job, target_id)['status'] = 'interrupted'
                job['active_operation'] = None
                _pause(job, 'uncertain', 'This review was interrupted. Possible provider costs remain reserved; resume explicitly to retry.')
                _save(lib, job)
            return
        if target['scope'] == 'section':
            # A local section pass must not replace the book's stronger shared
            # ISBN investigation with a fresh unknown/local-only fallback.
            result = copy.deepcopy(result)
            result['assessments'] = [assessment for assessment in result.get('assessments', []) if assessment.get('kind') != 'edition']
            result['unresolved'] = [finding for finding in result.get('unresolved', [])
                if finding.get('category') != 'edition_conflict' and finding.get('field') not in
                {'bibliography.publisher', 'bibliography.year', 'bibliography.edition', 'isbn'}]
        with writer(lib.state):
            job = _load(lib, intake_id)
            target = _target(job, target_id)
            disarmed_stop = (
                result.get('failure_reason') == 'paused'
                and bool(
                    job.get('review_disarmed_by_permission_change')
                    or job.get('readiness', {}).get('metadata_review') == 'not_requested'
                )
            )
            # The deterministic attempt filename also recovers a crash between
            # these writes, before the compact queue record says generated.
            atomic_json(_result_path(lib, job, target), result)
            target.update(
                status='generated',
                result_file=str(_result_path(lib, job, target).relative_to(lib.state)),
                continuation_pending=(result.get('failure_reason') == 'paused' and not disarmed_stop),
            )
            job['active_operation'] = None
            _save(lib, job)
        finish_generation(lib, target_id, generation_id, status=result.get('status', 'complete'))
    else:
        disarmed_stop = False
        # Recover a crash after the result's atomic write but before closing its
        # provider journal. Closing it never releases an uncertain reservation.
        finish_generation(lib, target_id, target.get('generation_id', target['attempt_id']), status=result.get('status', 'complete'))
    # Read again: Pause or a manual field edit may have arrived during the call.
    local_only_pause = False
    with writer(lib.state):
        job = _load(lib, intake_id)
        target = _target(job, target_id)
        if job['status'] == 'paused' and job.get('reason_code') == 'user':
            return
        if result.get('failure_reason') == 'paused':
            disarmed_stop = disarmed_stop or bool(
                job.get('review_disarmed_by_permission_change')
                or job.get('readiness', {}).get('metadata_review') == 'not_requested'
            )
            if not disarmed_stop:
                if job['status'] != 'paused':
                    perm_now = _safe_job_permission(lib, job)
                    if perm_now.get('unavailable'):
                        _pause(
                            job,
                            'permission_unavailable',
                            'AI processing permission could not be verified because permission or acquisition state is unreadable. Saved review stages are retained; repair state and resume explicitly.',
                        )
                        _save(lib, job)
                        return
                    if perm_now['is_local_only']:
                        local_only_pause = True
                    else:
                        job.update(status='queued', reason_code='continuation',
                                   reason='Saved review stages are queued to continue when paid work is available.')
                        _save(lib, job)
                        return
                else:
                    return
    revision = target['revision']
    try:
        lib.store_review_suggestions(target_id, result, revision=revision)
    except (ValueError, KeyError):
        _finish_target(lib, intake_id, target_id, status='stale', reason='These suggestions no longer match the available fields. The original result is retained in intake history.')
        return
    from .intake_curation import apply_automatic
    try:
        receipt = apply_automatic(lib, target_id, result, intake_id=intake_id,
                                  request_id=target['attempt_id'], revision=revision)
    except (ValueError, KeyError):
        _finish_target(lib, intake_id, target_id, status='stale', reason='The information changed before automatic saving. Suggestions remain available for review.')
        return
    failure = result.get('failure_reason')
    local_only_stopped = (failure == 'local_only') or local_only_pause
    disarmed_stopped = bool(disarmed_stop)
    failed_request = (
        not local_only_stopped
        and not disarmed_stopped
        and (result.get('status') in ('partial', 'unavailable', 'failed') or bool(failure))
    )
    if receipt.get('needs_review') or result.get('unresolved'):
        outcome = 'needs_evidence'
    elif not target.get('coverage', {}).get('complete'):
        outcome = 'incomplete'
    else:
        outcome = 'applied' if receipt.get('saved') else 'no_change'
    compact_receipt = {key: copy.deepcopy(receipt.get(key)) for key in ('request_id', 'saved', 'fields', 'needs_review', 'refresh_required')}
    with writer(lib.state):
        job = _load(lib, intake_id)
        target = _target(job, target_id)
        target.update(
            status='retry_pending' if failed_request else 'not_requested' if disarmed_stopped else outcome,
            continuation_pending=False,
            application=compact_receipt,
            reason=(
                'Partial results were preserved. Resume explicitly to try the unfinished review again.'
                if failed_request
                else 'Saved review stages were applied; remaining external review stages were not started because review was disarmed after a permission change. Request review explicitly to continue.'
                if disarmed_stopped
                else 'Remaining external review stages were skipped because this source is now local-only; saved local-stage results were preserved.'
                if local_only_stopped
                else ''
            ),
            finished_at=now(),
        )
        job['reviewed_since_refresh'] += 1
        job['refresh_pending'] = job['refresh_pending'] or bool(receipt.get('refresh_required'))
        job['active_operation'] = None
        if failed_request:
            code = failure if failure in {'budget', 'credentials', 'provider', 'uncertain', 'source_changed'} else 'provider'
            _pause(job, code, 'The review stopped before completing. Saved results and changes are retained. Resume explicitly when the issue is resolved.')
        _save(lib, job)


def _finalize_complete_job(lib, job, perm):
    """Mark an intake job complete or partial_ocr once no authorized paid stages remain."""
    if job.get('needs_ocr') and job.get('readiness', {}).get('text') == 'partial':
        ocr_cov = job.get('ocr_coverage') or {}
        ocr_reports = job.get('ocr_report') or []
        hits = ocr_cov.get('limits_hit') or []
        has_native = (
            int(ocr_cov.get('pages_with_native_text') or 0) > 0
            or any(
                int(r.get('pages_with_native_text') or 0) > 0
                for r in ocr_reports
                if isinstance(r, dict)
            )
        )
        has_ocr = int(ocr_cov.get('pages_recognized') or 0) > 0
        if 'platform_unavailable' in hits:
            partial_reason = (
                'Readable text-layer pages were indexed, but one or more image-only PDF pages '
                'require OCR and macOS Vision OCR is unavailable on this platform.'
                if has_native
                else (
                    'Readable pages were indexed, but one or more image-only PDF pages '
                    'require OCR and macOS Vision OCR is unavailable on this platform.'
                )
            )
        elif 'max_pages' in hits or 'timeout' in hits:
            partial_reason = (
                'Readable pages were indexed, but on-device OCR reached its page or timeout limit '
                'before covering every image-only page.'
            )
        elif has_ocr and not has_native:
            partial_reason = (
                'Recognized scanned pages were indexed, but one or more image-only PDF pages '
                'yielded no readable text from on-device OCR and still require attention.'
            )
        elif has_ocr and has_native:
            partial_reason = (
                'Readable text-layer and OCR-recognized pages were indexed, but one or more PDF pages '
                'still lack recognized text and require OCR.'
            )
        else:
            partial_reason = (
                'Readable text-layer pages were indexed, but one or more PDF pages '
                'appear to be image-only scans and require OCR.'
            )
        job.update(
            status='needs_attention',
            stage='complete',
            reason_code='partial_ocr',
            reason=partial_reason,
            active_operation=None,
            finished_at=now(),
        )
    else:
        job.update(status='complete', stage='complete', active_operation=None, finished_at=now())
    if perm['is_local_only']:
        job['readiness']['metadata_review'] = 'skipped_local_only'
        if is_external_semantic_engine(_semantic_engine_from_config(lib.state)):
            job['readiness']['semantic'] = 'skipped_local_only'
    else:
        review_disarmed = bool(
            job.get('review_disarmed_by_permission_change')
            or job.get('readiness', {}).get('metadata_review') == 'not_requested'
        )
        job['readiness']['metadata_review'] = (
            'complete' if (_review_authorized(job) and not review_disarmed) else 'not_requested'
        )


def run_exact(lib, intake_id):
    """Synchronously execute incremental exact indexing for one intake without paid stages."""
    _identifier(intake_id)
    with _worker_claim(lib) as claimed:
        if not claimed:
            raise ValueError('Another intake worker operation is currently running; try again after it finishes.')
        with writer(lib.state):
            job = _load(lib, intake_id)
            _recover(lib, job)
            if job['status'] == 'paused':
                raise ValueError('This intake is paused; resume it before running exact indexing.')
            needs_exact = job.get('stage') in ('registered', 'indexing')
            if needs_exact:
                if not scope_current(lib, job):
                    _pause(job, 'scope_changed', 'Unselected book files appeared in this book’s folder. Move them out or submit an explicit complete selection before running exact indexing.')
                    _save(lib, job)
                    return _summary(job, detail=True, permission=_safe_job_permission(lib, job))
                if not _sources_current(job, lib):
                    _pause(job, 'source_changed', 'The source changed since this intake. Resume explicitly to review the updated book.')
                    _save(lib, job)
                    return _summary(job, detail=True, permission=_safe_job_permission(lib, job))
        if needs_exact:
            _index(lib, intake_id, scoped=True)
            with writer(lib.state):
                job = _load(lib, intake_id)
                if job['status'] == 'running' and job['stage'] == 'semantic':
                    readiness = job.get('readiness') or {}
                    perm = _safe_job_permission(lib, job)
                    sem_cfg = _semantic_config(lib.state)
                    sem_ext = is_external_semantic_engine(sem_cfg.get('engine'))
                    if perm['is_local_only'] and sem_ext:
                        readiness['semantic'] = 'skipped_local_only'
                    elif (
                        not _semantic_authorized(job)
                        or job.get('semantic_disarmed_by_permission_change')
                        or readiness.get('semantic') == 'not_requested'
                        or sem_cfg.get('enabled') is not True
                        or sem_cfg.get('full_build_approved') is not True
                    ):
                        if readiness.get('semantic') == 'pending':
                            readiness['semantic'] = (
                                'not_requested'
                                if (not _semantic_authorized(job) or job.get('semantic_disarmed_by_permission_change'))
                                else 'disabled'
                            )
                    has_pending_semantic = readiness.get('semantic') == 'pending'
                    has_pending_review = any(
                        isinstance(t, dict) and t.get('status') in ('queued', 'generated')
                        for t in job.get('targets', [])
                    )
                    if has_pending_semantic or has_pending_review or job.get('refresh_pending'):
                        job['status'] = 'queued'
                        job['stage'] = 'semantic' if has_pending_semantic else 'reviewing'
                        job['active_operation'] = None
                    else:
                        _finalize_complete_job(lib, job, perm)
                    _save(lib, job)
    return intake_status(lib, intake_id)


def run_next(lib):
    """Perform one stage/target from an authorized queue; return whether busy."""
    with _worker_claim(lib) as claimed:
        if not claimed:
            return False
        jobs = [read_json(path) for path in (lib.state / 'intakes').glob('*.json')]
        recovered = []
        for candidate in jobs:
            if not isinstance(candidate, dict) or candidate.get('authorization', {}).get('kind') != 'explicit_intake':
                continue
            with writer(lib.state):
                job = _load(lib, candidate['id'])
                _recover(lib, job)
                recovered.append(job)
        jobs = recovered
        def priority(job):
            pending = next((target for target in job.get('targets', []) if target['status'] in {'queued', 'generated', 'running'}), {})
            stage = 0 if job['stage'] in {'registered', 'indexing', 'semantic', 'semantic_running'} else 1 if pending.get('scope') == 'work' else 2
            # New books become searchable and get their book details checked
            # before a long book's thousands of headings monopolize the queue.
            return stage, job.get('updated_at', job['created_at']), job['created_at']
        jobs = sorted((job for job in jobs if isinstance(job, dict) and job.get('authorization', {}).get('kind') == 'explicit_intake'), key=priority)
        blocker = _paid_blocker(jobs, lib)
        for candidate in jobs:
            with writer(lib.state):
                job = _load(lib, candidate['id'])
                _recover(lib, job)
            if _is_paid_blocker(lib, job):
                blocker = job
            if job['status'] in {'paused', 'complete', 'needs_attention'}:
                if job.get('refresh_pending') and not job.get('refresh_error') and job.get('reason_code') not in {'source_changed', 'scope_changed', 'disk_space'}:
                    _refresh(lib, job['id'])
                    return True
                continue
            if job['status'] not in {'queued', 'running'}:
                continue
            if not scope_current(lib, job):
                with writer(lib.state):
                    job = _load(lib, job['id'])
                    _pause(job, 'scope_changed', 'Unselected book files appeared in this book’s folder. Move them out or submit a new explicit complete selection before resuming.')
                    _save(lib, job)
                return True
            if not _sources_current(job, lib):
                with writer(lib.state):
                    job = _load(lib, job['id'])
                    _pause(job, 'source_changed', 'The source files changed. Resume explicitly to re-index and review their current contents.')
                    _save(lib, job)
                return True
            if job.get('refresh_pending') and not job.get('refresh_error') and job.get('reviewed_since_refresh', 0) >= REFRESH_BATCH_SIZE:
                _refresh(lib, job['id'])
                return True
            if job['stage'] in ('registered', 'indexing'):
                _index(lib, job['id'])
                return True
            if job['stage'] == 'semantic':
                configured = _semantic_config(lib.state)
                if (
                    blocker
                    and is_external_semantic_engine(configured.get('engine'))
                    and _semantic_authorized(job)
                    and not job.get('semantic_disarmed_by_permission_change')
                    and job.get('readiness', {}).get('semantic') != 'not_requested'
                    and configured.get('enabled') is True
                    and configured.get('full_build_approved') is True
                    and not _safe_job_permission(lib, job)['is_local_only']
                ):
                    continue
                _semantic(lib, job['id'])
                return True
            pending = next((target for target in job['targets'] if target['status'] in ('queued', 'generated')), None)
            if pending:
                if (blocker and (pending['status'] != 'generated' or pending.get('continuation_pending'))
                        and not _safe_job_permission(lib, job)['is_local_only']):
                    continue
                _review(lib, job['id'], pending['id'])
                return True
            if job.get('refresh_pending') and not job.get('refresh_error'):
                _refresh(lib, job['id'])
                return True
            with writer(lib.state):
                job = _load(lib, job['id'])
                perm = _safe_job_permission(lib, job)
                _finalize_complete_job(lib, job, perm)
                _save(lib, job)
            return True
        return False


def flush_pending_refreshes(lib):
    """Best-effort local publication on graceful shutdown, never provider work."""
    with _worker_claim(lib) as claimed:
        if not claimed:
            return
        for path in (lib.state / 'intakes').glob('*.json'):
            job = read_json(path)
            if (job and job.get('authorization', {}).get('kind') == 'explicit_intake'
                    and job.get('refresh_pending') and job.get('reason_code') not in {'source_changed', 'scope_changed', 'disk_space'}):
                _refresh(lib, job['id'])
