"""Compact, read-only intake views and protected workflow actions."""
from __future__ import annotations

from copy import deepcopy
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool

from .review_web import display_value
from .ui_models import UiAction, UiError

PAGE_SIZE = 25
STATUS_LABELS = {
    'not_requested': 'Not requested', 'disabled': 'Turned off',
    'queued': 'Waiting to start', 'pending': 'Waiting to start',
    'running': 'In progress', 'paused': 'Paused', 'complete': 'Finished',
    'needs_attention': 'Needs your attention', 'needs_review': 'Needs your decision',
    'needs_evidence': 'Needs more evidence', 'no_change': 'No change needed',
    'reviewed': 'Reviewed', 'applied': 'Automatic changes saved',
    'saved': 'Automatic changes saved', 'result_saved': 'Review saved; changes pending',
    'suggestions_saved': 'Suggestions ready', 'skipped': 'No readable content to review',
    'skipped_local_only': 'Skipped (local-only source)',
    'non_substantive': 'Heading or navigation only', 'failed': 'Could not finish',
    'stale': 'Source changed; recheck needed', 'budget_blocked': 'Paused at the monthly allowance',
    'ready': 'Ready', 'available': 'Ready', 'not_started': 'Waiting to start',
    'unsupported': 'Not supported', 'unavailable': 'Unavailable', 'undone': 'Undone',
    'superseded': 'Changed since this intake', 'active': 'Automatically saved',
    'generated': 'Review saved; changes pending', 'incomplete': 'Only part of the text inspected',
    'interrupted': 'Interrupted; needs your decision', 'retry_pending': 'Partial results saved; retry needed',
    'partial': 'Some text is available', 'needs_ocr': 'Needs OCR (image-only PDF)',
    'pending_engine_review': 'Waiting for indexing setup',
}
FIELD_LABELS = {
    'title': 'Displayed title', 'author': 'Displayed book credit', 'attribution': 'Section credit',
    'text_type': 'Kind of writing', 'bibliography.title': 'Citation title',
    'bibliography.authors': 'Citation writers', 'bibliography.editors': 'Book editors',
    'bibliography.translators': 'Translators', 'bibliography.year': 'Publication year',
    'bibliography.publisher': 'Publisher', 'bibliography.edition': 'Edition statement',
    'bibliography.format': 'Copy format', 'bibliography.type': 'Citation format',
}


def _label(value):
    if isinstance(value, dict):
        value = value.get('status', value.get('state', 'pending'))
    if value is True:
        return 'Ready'
    if value is False or value is None:
        return 'Waiting to start'
    return STATUS_LABELS.get(str(value), str(value).replace('_', ' ').capitalize())


def _url(identity, **query):
    base = '/intake/' + quote(identity, safe='')
    query = {key: value for key, value in query.items() if value not in (None, '', 0)}
    return base + ('?' + urlencode(query) if query else '')


def _version(data):
    try:
        value = int(data.get('version', ''))
        if value < 0:
            raise ValueError
        return value
    except (ValueError, TypeError):
        raise ValueError('Reload this intake to use its current controls.') from None


def _page(items, offset):
    total = len(items)
    offset = min(max(0, offset // PAGE_SIZE * PAGE_SIZE), max(0, (total - 1) // PAGE_SIZE * PAGE_SIZE))
    return {'items': items[offset:offset + PAGE_SIZE], 'offset': offset, 'total': total,
            'start': offset + 1 if total else 0, 'end': min(offset + PAGE_SIZE, total),
            'previous': offset - PAGE_SIZE if offset else None,
            'next': offset + PAGE_SIZE if offset + PAGE_SIZE < total else None}


def _summary(job):
    job = deepcopy(job)
    titles = job.get('work_titles') or []
    if isinstance(titles, dict):
        titles = list(titles.values())
    job['display_title'] = ' · '.join(str(value) for value in titles[:2]) or job.get('title') or 'Book intake'
    if len(titles) > 2:
        job['display_title'] += f' and {len(titles) - 2} more'
    job['url'] = _url(job['id'])
    job['status_label'] = _label(job.get('status', 'queued'))
    readiness = job.get('readiness') or {}
    job['text_label'] = _label(readiness.get('text'))
    job['semantic_label'] = _label(readiness.get('semantic'))
    job['review_label'] = _label(readiness.get('metadata_review', 'not_requested' if job.get('authorization', {}).get('review') in (None, False, 'not_requested') else 'pending'))
    return job


def _target(target):
    target = deepcopy(target)
    target['title'] = target.get('title') or ('Book details' if target.get('scope') == 'work' else 'Untitled section')
    target['status_label'] = _label(target.get('status', 'queued'))
    target['review_url'] = '/review/' + quote(target['id'], safe='')
    coverage = target.get('coverage') or {}
    supplied = coverage.get('target_blocks_supplied', coverage.get('supplied'))
    total = coverage.get('target_blocks_total', coverage.get('total'))
    target['coverage_text'] = f'{supplied} of {total} source blocks supplied.' if supplied is not None and total is not None else ''
    target['incomplete'] = target.get('status') != 'non_substantive' and bool(
        coverage.get('target_truncated') or coverage.get('complete') is False or
        supplied is not None and total is not None and supplied < total)
    return target


def _change(change):
    change = deepcopy(change)
    key = change.get('field', '')
    change['field_label'] = change.get('field_label') or FIELD_LABELS.get(key, key.replace('profile.', '').replace('bibliography.', '').replace('_', ' ').capitalize())
    before = change.get('before')
    if isinstance(before, dict) and 'value' in before:
        before = before['value']
    change['before_display'] = display_value(change.get('before_display', before))
    change['after_display'] = display_value(change.get('after', change.get('value')))
    change['event_id'] = change.get('event_id') or change.get('id')
    change['status_label'] = _label(change.get('status', 'active'))
    change['review_url'] = '/review/' + quote(change.get('target_id', ''), safe='')
    return change


NEEDS_ATTENTION_STATUSES = {
    'needs_attention', 'needs_review', 'needs_evidence', 'incomplete',
    'failed', 'stale', 'budget_blocked', 'interrupted', 'retry_pending',
}


def _intake_view_state(job, ai_permission, *, work='', view='all', offset=0, identity='', terminal=None, semantic_engine=None):
    from .intake import TERMINAL, can_request_review as _can_request_review, can_retry_semantic
    if terminal is None:
        terminal = TERMINAL
    all_targets = [_target(target) for target in job.get('targets', [])]
    work_ids = job.get('work_ids') or list(dict.fromkeys(target.get('work_id') for target in all_targets if target.get('work_id')))
    effective_work = work if work and work in work_ids else ''
    targets = [target for target in all_targets if not effective_work or target.get('work_id') == effective_work]
    headings = [target for target in targets if target.get('scope') == 'section']
    counts = {
        'total': len(headings),
        'reviewed': sum(target.get('status') in terminal for target in headings),
        'skipped_local_only': sum(target.get('status') == 'skipped_local_only' for target in headings),
        'eligible_unreviewed': sum(target.get('status') in {'not_requested', 'queued', 'running', 'generated'} for target in headings),
        'needs_attention': sum(target.get('status') in NEEDS_ATTENTION_STATUSES for target in targets),
        'incomplete': sum(target['incomplete'] for target in targets),
    }
    target_page = _page(
        [target for target in targets if view == 'all' or target.get('status') in NEEDS_ATTENTION_STATUSES],
        offset,
    )
    if identity:
        for direction in ('previous', 'next'):
            target_page[direction + '_url'] = (
                _url(identity, work=effective_work, view=view, offset=target_page[direction])
                if target_page[direction] is not None
                else ''
            )
    else:
        target_page['previous_url'] = ''
        target_page['next_url'] = ''
    can_pause = job.get('status') in {'queued', 'running'}
    retry_semantic = can_retry_semantic(job, ai_permission, semantic_engine)
    can_resume = job.get('status') in {'paused', 'needs_attention'} or retry_semantic
    can_request_review = _can_request_review(job, ai_permission)
    return {
        'all_targets': all_targets,
        'work_ids': work_ids,
        'targets': targets,
        'counts': counts,
        'target_page': target_page,
        'work_targets': [target for target in all_targets if target.get('scope') == 'work'],
        'can_pause': can_pause,
        'retry_semantic': retry_semantic,
        'can_resume': can_resume,
        'can_request_review': can_request_review,
    }


def register_intake_routes(app, library, page, form, call, identifier):
    async def status(identity=None):
        from .intake import intake_status
        try:
            return await run_in_threadpool(intake_status, library, identity)
        except (KeyError, FileNotFoundError, ValueError):
            raise HTTPException(404, 'This intake could not be found.') from None

    @app.get('/intake')
    async def intake_list(request: Request, offset: int = Query(0, ge=0)):
        result = await status()
        rows = result.get('intakes', []) if isinstance(result, dict) else result
        listing = _page([_summary(row) for row in rows], offset)
        return page(request, 'intake_list.html', title='Book intake', nav='intake', listing=listing)

    async def render(request, identity, *, offset=0, changes_offset=0, work='', view='all', message='', error='', permission_message='', permission_error='', saved_permission=None, allow_stale_work=False, status_code=200, skipped=None):
        from .intake_curation import automatic_changes
        from .intake import TERMINAL, _semantic_engine_from_config
        if view not in {'all', 'attention'}:
            raise HTTPException(404, 'Choose all outcomes or questions needing attention.')
        job = _summary(await status(identity))
        semantic_engine = await run_in_threadpool(_semantic_engine_from_config, library.state)
        catalog = await run_in_threadpool(library._catalog) if job.get('duplicate_candidates') else {'works': {}}
        candidates = [candidate for candidate in job.get('duplicate_candidates', []) if candidate in catalog['works']]
        duplicate_links = [{'title': catalog['works'][candidate].get('title') or 'Existing library record',
                            'url': '/books/' + quote(candidate, safe='')} for candidate in candidates[:10]]
        discrepancies = [str(item.get('reason') or item.get('message') or item.get('description') or display_value(item))
                         if isinstance(item, dict) else str(item) for item in job.get('discrepancies', [])[:20]]
        ai_permission = job.get('ai_processing_permission') or {}
        if saved_permission is not None and isinstance(ai_permission, dict):
            if ai_permission.get('unavailable'):
                permission_message = (
                    'Your AI processing permission change was saved, but the current permission state '
                    'could not be verified on refresh. Reload before making another change.'
                )
            elif (
                ai_permission.get('version') != saved_permission.get('version')
                or ai_permission.get('permission') != saved_permission.get('permission')
            ):
                current_label = ai_permission.get('permission_label') or (
                    'Local only' if ai_permission.get('is_local_only') else 'External AI allowed'
                )
                permission_message = (
                    f'Your AI processing permission change was saved, but a newer edit superseded it; '
                    f'showing the current permission ({current_label}).'
                )
        view_state = _intake_view_state(
            job, ai_permission, work=work, view=view, offset=offset, identity=identity,
            terminal=TERMINAL, semantic_engine=semantic_engine,
        )
        if work and work not in view_state['work_ids']:
            if allow_stale_work:
                work = ''
                view_state = _intake_view_state(
                    job, ai_permission, work=work, view=view, offset=offset, identity=identity,
                    terminal=TERMINAL, semantic_engine=semantic_engine,
                )
            else:
                raise HTTPException(404, 'This book is not part of this intake.')
        targets = view_state['targets']
        counts = view_state['counts']
        target_page = view_state['target_page']
        refresh_failed = False
        if saved_permission is not None:
            try:
                changes = [_change(change) for change in await run_in_threadpool(automatic_changes, library, identity)]
            except OSError:
                changes = []
                refresh_failed = True
                if permission_message and 'reload before making another change' not in permission_message.lower():
                    permission_message = (
                        permission_message
                        + ' The page could not refresh every detail; reload before making another change.'
                    )
        else:
            changes = [_change(change) for change in await run_in_threadpool(automatic_changes, library, identity)]
        if work:
            target_ids = {target['id'] for target in targets}
            changes = [change for change in changes if change.get('target_id') in target_ids]
        change_page = _page(changes, changes_offset)
        for direction in ('previous', 'next'):
            change_page[direction + '_url'] = _url(identity, work=work, view=view, changes_offset=change_page[direction]) if change_page[direction] is not None else ''
        return page(request, 'intake_detail.html', status_code=status_code, title='Book intake', nav='intake',
                    job=job, ai_permission=ai_permission, counts=counts, target_page=target_page, change_page=change_page, work=work, view=view,
                    duplicate_links=duplicate_links, duplicate_count=len(candidates), discrepancies=discrepancies,
                    work_targets=view_state['work_targets'],
                    can_pause=view_state['can_pause'], can_resume=view_state['can_resume'],
                    retry_semantic=view_state['retry_semantic'],
                    can_request_review=view_state['can_request_review'],
                    can_undo=any(change.get('undoable') for change in changes),
                    message=message, error=error, permission_message=permission_message, permission_error=permission_error, skipped=skipped or [],
                    **({'refresh_failed': True} if refresh_failed else {}),
                    attention_url=_url(identity, work=work, view='attention') + '#intake-targets',
                    all_outcomes_url=_url(identity, work=work) + '#intake-targets',
                    refresh_url=_url(identity, offset=target_page['offset'], changes_offset=change_page['offset'], work=work, view=view))

    @app.get('/intake/{intake_id}')
    async def intake_detail(request: Request, intake_id: str, offset: int = Query(0, ge=0),
                            changes_offset: int = Query(0, ge=0), work: str = '', view: str = 'all',
                            notice: str = '', undone: int = Query(0, ge=0), protected: int = Query(0, ge=0)):
        identifier(intake_id)
        messages = {
            'paused': 'Intake paused. An active request may finish; saved work is kept.',
            'resumed': 'Intake resumed. Only unfinished, authorized work will continue within the shared allowance.',
            'resume_unchanged': 'No additional work was queued to resume for this intake.',
            'semantic_retry': 'Semantic indexing queued to retry. Completed heading reviews are kept.',
            'review_requested': 'Metadata review authorized for this intake. Saved results and source scope are preserved.',
            'review_unchanged': 'No additional metadata review work needed to be queued for this intake.',
            'undone': f'{undone} automatic change' + ('s' if undone != 1 else '') + ' undone. Later edits are preserved.',
        }
        skipped = ([{'reason': f'{protected} change' + ('s were' if protected != 1 else ' was') + ' kept because later edits are protected.'}]
                   if notice == 'undone' and protected else [])
        return await render(request, intake_id, offset=offset, changes_offset=changes_offset, work=work, view=view,
                            message=messages.get(notice, ''), skipped=skipped)

    @app.post('/intake/{intake_id}/{action}')
    async def intake_action(request: Request, intake_id: str, action: str):
        identifier(intake_id)
        if action not in {'pause', 'resume', 'undo', 'review', 'ai-permission'}:
            raise HTTPException(404, 'That intake action is not available.')
        data = await form(request)
        current = await status(intake_id)
        if action == 'ai-permission':
            from .ai_permissions import PermissionConflictError
            def _nonneg_int(raw_value):
                try:
                    parsed = int(raw_value or '0')
                    return parsed if parsed >= 0 else 0
                except (ValueError, TypeError):
                    return 0
            view_offset = _nonneg_int(data.get('offset', request.query_params.get('offset', '0')))
            view_changes_offset = _nonneg_int(data.get('changes_offset', request.query_params.get('changes_offset', '0')))
            raw_work = str(data.get('work', request.query_params.get('work', '')) or '')
            current_work_ids = set(
                _intake_view_state(
                    _summary(current),
                    current.get('ai_processing_permission') or {},
                    work='',
                    view='all',
                    offset=0,
                    identity=intake_id,
                )['work_ids']
            )
            view_work = raw_work if raw_work in current_work_ids else ''
            raw_view = str(data.get('view', request.query_params.get('view', 'all')) or 'all')
            view_mode = raw_view if raw_view in {'all', 'attention'} else 'all'
            render_kwargs = {
                'offset': view_offset,
                'changes_offset': view_changes_offset,
                'work': view_work,
                'view': view_mode,
                'allow_stale_work': True,
            }
            try:
                perm_version = int(data.get('version', ''))
                if perm_version < 0:
                    raise ValueError
            except (ValueError, TypeError):
                return await render(
                    request, intake_id,
                    **render_kwargs,
                    permission_error='Reload this intake before changing its AI processing permission.',
                    status_code=409,
                )
            permission = data.get('permission', '')
            origin = data.get('origin', 'user_choice')
            reason = data.get('reason', '').strip()
            confirm = data.get('confirm_less_restrictive') == 'yes'
            try:
                updated_job = await run_in_threadpool(
                    library.set_intake_ai_permission,
                    intake_id,
                    permission,
                    reason=reason,
                    origin=origin,
                    confirm_less_restrictive=confirm,
                    expected_version=perm_version,
                )
            except PermissionConflictError as exc:
                return await render(request, intake_id, **render_kwargs, permission_error=str(exc), status_code=409)
            except ValueError as exc:
                return await render(request, intake_id, **render_kwargs, permission_error=str(exc), status_code=400)
            updated_perm = updated_job.get('ai_processing_permission') or {}
            saved_acq_perm = updated_perm.get('saved_acquisition_permission')
            if isinstance(saved_acq_perm, dict) and updated_perm.get('is_local_only') and not saved_acq_perm.get('is_local_only'):
                msg = (
                    'Saved External AI allowed for this acquisition, but the book remains Local only '
                    'because another linked copy is still restricted. Edit the book’s AI processing '
                    'permission to review all copies.'
                )
            else:
                msg = (
                    'AI processing permission saved as Local only. This source will not be sent to external AI providers.'
                    if updated_perm.get('is_local_only')
                    else 'AI processing permission saved as External AI allowed. No paid processing was started automatically.'
                )
            reconcile_warning = str(updated_perm.get('reconciliation_warning') or '')
            try:
                return await render(
                    request,
                    intake_id,
                    **render_kwargs,
                    permission_message=msg,
                    permission_error=reconcile_warning,
                    saved_permission=updated_perm,
                )
            except Exception as exc:
                from pydantic import ValidationError
                if isinstance(exc, ValidationError):
                    raise
                summary_job = _summary(updated_job)
                from .ai_permissions import acquisition_permission, unavailable_permission
                from .intake import _semantic_engine_from_config
                fallback_semantic_engine = await run_in_threadpool(_semantic_engine_from_config, library.state)
                raw_fallback_wids = updated_job.get('work_ids')
                fallback_wids = [w for w in raw_fallback_wids if isinstance(w, str) and w] if isinstance(raw_fallback_wids, list) else None
                try:
                    refreshed_perm = await run_in_threadpool(
                        acquisition_permission,
                        library,
                        updated_job.get('acquisition_id'),
                        work_ids=fallback_wids,
                    )
                except (OSError, ValueError):
                    refreshed_perm = None
                if isinstance(refreshed_perm, dict) and not refreshed_perm.get('unavailable'):
                    fallback_perm = refreshed_perm
                    if (
                        refreshed_perm.get('version') != updated_perm.get('version')
                        or refreshed_perm.get('permission') != updated_perm.get('permission')
                    ):
                        current_label = refreshed_perm.get('permission_label') or (
                            'Local only' if refreshed_perm.get('is_local_only') else 'External AI allowed'
                        )
                        fallback_msg = (
                            f'Your AI processing permission change was saved, but a newer edit superseded it; '
                            f'showing the current permission ({current_label}). '
                            'The page could not refresh every detail; reload before making another change.'
                        )
                    else:
                        fallback_msg = (
                            msg + ' The page could not refresh every detail; reload before making another change.'
                        )
                else:
                    fallback_perm = unavailable_permission(
                        'Your AI processing permission change was saved, but the current permission state '
                        'could not be verified on refresh. Reload before making another change.'
                    )
                    fallback_msg = (
                        'Your AI processing permission change was saved, but the current permission state '
                        'could not be verified on refresh. Reload before making another change.'
                    )
                summary_job['ai_processing_permission'] = fallback_perm
                fallback_state = _intake_view_state(
                    summary_job,
                    fallback_perm,
                    work=view_work,
                    view=view_mode,
                    offset=view_offset,
                    identity=intake_id,
                    semantic_engine=fallback_semantic_engine,
                )
                empty_changes = {**_page([], 0), 'previous_url': '', 'next_url': ''}
                fallback_discrepancies = [
                    str(item.get('reason') or item.get('message') or item.get('description') or display_value(item))
                    if isinstance(item, dict) else str(item)
                    for item in summary_job.get('discrepancies', [])[:20]
                ]
                fallback_work = view_work if view_work in fallback_state['work_ids'] else ''
                return page(
                    request,
                    'intake_detail.html',
                    status_code=200,
                    title='Book intake',
                    nav='intake',
                    job=summary_job,
                    ai_permission=fallback_perm,
                    counts=fallback_state['counts'],
                    target_page=fallback_state['target_page'],
                    change_page=empty_changes,
                    work=fallback_work,
                    view=view_mode,
                    duplicate_links=[],
                    duplicate_count=0,
                    discrepancies=fallback_discrepancies,
                    work_targets=fallback_state['work_targets'],
                    can_pause=fallback_state['can_pause'],
                    can_resume=fallback_state['can_resume'],
                    retry_semantic=fallback_state['retry_semantic'],
                    can_request_review=fallback_state['can_request_review'],
                    can_undo=False,
                    message='',
                    error='',
                    permission_message=fallback_msg,
                    permission_error=reconcile_warning,
                    refresh_failed=True,
                    skipped=[],
                    attention_url=_url(intake_id, work=fallback_work, view='attention') + '#intake-targets',
                    all_outcomes_url=_url(intake_id, work=fallback_work) + '#intake-targets',
                    refresh_url=_url(intake_id, offset=fallback_state['target_page']['offset'], changes_offset=view_changes_offset, work=fallback_work, view=view_mode),
                )
        try:
            version = _version(data)
            notice, undone, protected = '', 0, 0
            if action == 'review':
                updated = await run_in_threadpool(library.review_intake, intake_id, expected_version=version)
                notice = 'review_requested' if updated.get('version') != version else 'review_unchanged'
            elif action == 'undo':
                from .intake import undo_intake
                event = data.get('event_id') or None
                if event:
                    identifier(event)
                result = await run_in_threadpool(undo_intake, library, intake_id, event_id=event, expected_version=version)
                notice, undone, protected = 'undone', len(result.get('undone', [])), len(result.get('skipped', []))
            else:
                from .intake import pause_intake, resume_intake
                result = await run_in_threadpool(
                    pause_intake if action == 'pause' else resume_intake,
                    library,
                    intake_id,
                    expected_version=version,
                )
                if action == 'pause':
                    notice = 'paused'
                elif result.get('version') == version:
                    notice = 'resume_unchanged'
                elif current.get('status') == 'complete' and result.get('stage') == 'semantic':
                    notice = 'semantic_retry'
                else:
                    notice = 'resumed'
            return RedirectResponse(_url(intake_id, notice=notice, undone=undone, protected=protected) + '#intake-feedback', status_code=303)
        except Exception as exc:
            from .disk_guard import InsufficientDiskSpace
            if isinstance(exc, InsufficientDiskSpace):
                return await render(request, intake_id, error=str(exc), status_code=507)
            if isinstance(exc, ValueError):
                return await render(request, intake_id, error=str(exc), status_code=409)
            raise

    _PROVENANCE_GET_RESPONSES: dict[int | str, dict[str, Any]] = {
        400: {'model': UiError, 'description': 'Invalid provenance audit parameters or store state'},
    }
    _PROVENANCE_POST_RESPONSES: dict[int | str, dict[str, Any]] = {
        400: {'model': UiError, 'description': 'Invalid provenance provider or provider_id'},
        403: {'model': UiError, 'description': 'CSRF or origin check failed'},
        404: {'model': UiError, 'description': 'Unknown book identifier'},
        409: {'model': UiError, 'description': 'Conflicting existing provenance without replace=true'},
        507: {'model': UiError, 'description': 'Not enough free disk space for metadata refresh'},
    }
    _PROVENANCE_POST_OPENAPI: dict[str, Any] = {
        'requestBody': {'required': True, 'content': {'application/json': {'schema': deepcopy(UiAction.model_json_schema())}}},
        'parameters': [{'in': 'header', 'name': 'X-CSRF-Token', 'required': True, 'schema': {'type': 'string'}}],
    }

    @app.get('/api/intake/provenance', responses=deepcopy(_PROVENANCE_GET_RESPONSES))
    async def api_intake_provenance_audit(missing_only: bool = False) -> Any:
        try:
            return await call('audit_intake_provenance', missing_only=missing_only)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/intake/provenance/{work_id}',
        responses=deepcopy(_PROVENANCE_POST_RESPONSES),
        openapi_extra=deepcopy(_PROVENANCE_POST_OPENAPI),
    )
    async def api_intake_provenance_set(request: Request, work_id: str) -> Any:
        from .intake_provenance import ProvenanceConflictError
        data = await form(request)
        identifier(work_id)
        provider = str(data.get('provider') or '').strip()
        if not provider:
            raise HTTPException(400, 'Provide a provenance provider name.')
        provider_id = data.get('provider_id')
        if provider_id is None or not str(provider_id).strip():
            raise HTTPException(400, 'Provide a provenance provider_id.')
        raw_url = data.get('source_url')
        source_url = str(raw_url).strip() if raw_url is not None and str(raw_url).strip() else None
        raw_label = data.get('source_label')
        source_label = str(raw_label).strip() if raw_label is not None and str(raw_label).strip() else None
        raw_replace = str(data.get('replace', '')).strip().lower()
        if raw_replace in ('', 'false', '0', 'no'):
            replace = False
        elif raw_replace in ('true', '1', 'yes'):
            replace = True
        else:
            raise HTTPException(400, 'Choose true or false for replace.')
        try:
            return await call(
                'set_work_provenance',
                work_id,
                provider=provider,
                provider_id=str(provider_id),
                source_url=source_url,
                source_label=source_label,
                replace=replace,
            )
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ProvenanceConflictError as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
