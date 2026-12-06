"""Accessible web routes for reviewing private golden-set judgments and viewing evaluation baselines/reports.

GET routes are strictly read-only and never run searches or paid requests.
POST routes use the shared localhost Origin + CSRF boundary and optimistic version checks.
"""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool

from . import evaluation as ev
from .ui_models import EvaluationPage, UiError

_EVAL_POST_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': EvaluationPage | UiError, 'description': 'Invalid evaluation form input'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
    404: {'model': UiError, 'description': 'Unknown evaluation question'},
    409: {'model': EvaluationPage | UiError, 'description': 'Concurrent golden-set version conflict'},
}
_EVAL_ADD_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': EvaluationPage | UiError, 'description': 'Invalid evaluation form input'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
    409: {'model': EvaluationPage | UiError, 'description': 'Concurrent golden-set version conflict'},
}
_EVAL_BASELINE_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': EvaluationPage | UiError, 'description': 'Pilot baseline file missing, unreadable, or malformed'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
}

_NOTICES = {
    'approved': 'Judgment approved and saved privately.',
    'saved': 'Judgment saved privately.',
    'skipped': 'Question skipped for now.',
    'refreshed': 'Refreshed local candidate passages without paid requests.',
    'added': 'Added question to the private golden set.',
    'baseline_imported': 'Imported frozen pilot baseline reference read-only.',
}


def _eval_url(*, status: str = 'pending', query_type: str = '', query_id: str = '', saved: bool = False, notice: str = '') -> str:
    params: dict[str, str] = {}
    if status and status != 'pending':
        params['status'] = status
    if query_type:
        params['query_type'] = query_type
    if query_id:
        params['query_id'] = query_id
    if saved:
        params['saved'] = 'true'
    if notice and notice in _NOTICES:
        params['notice'] = notice
    return '/evaluation' + ('?' + urlencode(params) if params else '')


def _parse_version(data: dict[str, str]) -> int:
    raw = data.get('version', '').strip()
    if not raw:
        raise ValueError('Reload this evaluation page before saving.')
    try:
        value = int(raw)
        if value < 0:
            raise ValueError
        return value
    except ValueError:
        raise ValueError('Reload this evaluation page before saving.') from None


def _split_ids(raw: str) -> list[str]:
    return list(dict.fromkeys(part.strip() for part in re.split(r'[\n,]+', raw or '') if part.strip()))


def _compact_report(report: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(report, dict):
        return None
    cfg = report.get('config') if isinstance(report.get('config'), dict) else {}
    return {
        'report_id': report.get('report_id'),
        'created_at': report.get('created_at'),
        'query_count': report.get('query_count', 0),
        'answerable_query_count': report.get('answerable_query_count', 0),
        'no_support_query_count': report.get('no_support_query_count', 0),
        'paid_requests_made': report.get('paid_requests_made', 0),
        'config': cfg,
        'plan_configurations': report.get('plan_configurations') if isinstance(report.get('plan_configurations'), dict) else None,
        'warnings': report.get('warnings', []) if isinstance(report.get('warnings'), list) else [],
        'engines': report.get('engines', {}) if isinstance(report.get('engines'), dict) else {},
        'comparisons': report.get('comparisons', []) if isinstance(report.get('comparisons'), list) else [],
    }


def _build_view_payload(
    library,
    *,
    status: str = 'pending',
    query_type: str = '',
    query_id: str = '',
    saved: bool = False,
    notice: str = '',
    error: str = '',
    allow_missing_query_id: bool = False,
) -> dict[str, Any]:
    if status != 'all' and status not in ev.QUERY_STATUSES:
        raise HTTPException(400, 'Choose pending, approved, skipped, or all questions.')
    if query_type and query_type not in ev.QUERY_TYPES:
        raise HTTPException(400, 'Choose a supported query type filter.')

    snapshot = ev.evaluation_view_snapshot(library, include_cache_scan=False)
    summary = snapshot['status']
    golden = snapshot['golden']
    latest_report = snapshot['latest_report']
    filtered = [
        item for item in golden['queries']
        if (status == 'all' or item['status'] == status)
        and (not query_type or item['query_type'] == query_type)
    ]

    selected_index = -1
    if query_id:
        for idx, item in enumerate(filtered):
            if item['id'] == query_id:
                selected_index = idx
                break
        if selected_index == -1:
            # Allow opening an explicitly requested query even if it moved out of the current status filter.
            direct = next((q for q in golden['queries'] if q['id'] == query_id), None)
            if direct is None:
                if not allow_missing_query_id:
                    raise HTTPException(404, 'That evaluation question is not in the golden set.')
            else:
                filtered = [direct, *filtered]
                selected_index = 0
    if selected_index == -1 and filtered:
        selected_index = 0

    current_query = None
    previous_url = None
    next_url = None
    if selected_index >= 0:
        raw_current = filtered[selected_index]
        rel_set = set(raw_current['relevant_passage_ids'])
        not_rel_set = set(raw_current['not_relevant_passage_ids'])
        enriched_candidates = []
        for cand in raw_current['candidates']:
            pid = cand['passage_id']
            judgment = 'relevant' if pid in rel_set else ('not_relevant' if pid in not_rel_set else 'unjudged')
            read_offset = cand.get('read_offset', 0)
            read_url = '/read/' + quote(pid, safe='') + (
                f'?offset={read_offset}'
                if isinstance(read_offset, int) and not isinstance(read_offset, bool) and read_offset > 0
                else ''
            )
            enriched_candidates.append({
                **cand,
                'judgment': judgment,
                'read_url': read_url,
            })
        cand_ids = {c['passage_id'] for c in enriched_candidates}
        extra_relevant_ids = [pid for pid in raw_current['relevant_passage_ids'] if pid not in cand_ids]
        extra_not_relevant_ids = [pid for pid in raw_current['not_relevant_passage_ids'] if pid not in cand_ids]
        current_query = {
            **raw_current,
            'candidates': enriched_candidates,
            'extra_relevant_ids': extra_relevant_ids,
            'extra_not_relevant_ids': extra_not_relevant_ids,
        }
        if selected_index > 0:
            previous_url = _eval_url(status=status, query_type=query_type, query_id=filtered[selected_index - 1]['id'])
        if selected_index + 1 < len(filtered):
            next_url = _eval_url(status=status, query_type=query_type, query_id=filtered[selected_index + 1]['id'])

    queue = [
        {
            'id': item['id'],
            'query': item['query'],
            'query_type': item['query_type'],
            'status': item['status'],
            'relevant_count': len(item['relevant_passage_ids']),
            'has_cached_embedding': item['has_cached_embedding'],
            'url': _eval_url(status=status, query_type=query_type, query_id=item['id']),
        }
        for item in filtered[:150]
    ]

    return {
        'status': {
            'golden_set_exists': summary['golden_set_exists'],
            'version': summary['version'],
            'total_queries': summary['total_queries'],
            'status_counts': summary['status_counts'],
            'query_type_counts': summary['query_type_counts'],
            'cached_embedding_queries': summary['cached_embedding_queries'],
            'cache': summary['cache'],
            'baseline_imported': summary['baseline_imported'],
            'baseline_error': summary.get('baseline_error', ''),
            'latest_report_error': summary.get('latest_report_error', ''),
            'warnings': summary.get('warnings', []),
            'registered_engines': summary['registered_engines'],
        },
        'filter_status': status,
        'filter_query_type': query_type,
        'query_types': [{'key': key, 'label': ev.QUERY_TYPE_LABELS[key]} for key in ev.QUERY_TYPES],
        'queue_total': len(filtered),
        'queue_index': selected_index + 1 if selected_index >= 0 else 0,
        'queue': queue,
        'current_query': current_query,
        'previous_url': previous_url,
        'next_url': next_url,
        'version': golden['version'],
        'baseline': summary['baseline_reference'],
        'latest_report': _compact_report(latest_report),
        'saved': saved,
        'message': _NOTICES.get(notice, ''),
        'error': error,
    }


def _eval_identifier(identifier, value: str) -> str:
    checked = identifier(value)
    try:
        return ev._validate_identifier(checked, 'query ID')
    except ValueError:
        raise HTTPException(400, 'That item identifier is not valid.') from None


def register_evaluation_routes(app, library, page, form, call, identifier):
    async def render(
        request: Request,
        *,
        status: str = 'pending',
        query_type: str = '',
        query_id: str = '',
        saved: bool = False,
        notice: str = '',
        error: str = '',
        status_code: int = 200,
        allow_missing_query_id: bool = False,
    ):
        payload = await run_in_threadpool(
            _build_view_payload,
            library,
            status=status,
            query_type=query_type,
            query_id=query_id,
            saved=saved,
            notice=notice,
            error=error,
            allow_missing_query_id=allow_missing_query_id,
        )
        return page(
            request,
            'evaluation.html',
            status_code=status_code,
            title='Retrieval evaluation',
            nav='status',
            **payload,
        )

    @app.get('/evaluation')
    async def evaluation_page(
        request: Request,
        status: str = Query('pending', max_length=20),
        query_type: str = Query('', max_length=32),
        query_id: str = Query('', max_length=160),
        saved: bool = False,
        notice: str = Query('', max_length=40),
    ):
        if query_id:
            _eval_identifier(identifier, query_id)
        return await render(
            request,
            status=status,
            query_type=query_type,
            query_id=query_id,
            saved=saved,
            notice=notice,
        )

    @app.post('/evaluation/judge', status_code=303, response_class=RedirectResponse, responses=deepcopy(_EVAL_POST_RESPONSES))
    async def evaluation_judge(request: Request):
        data = await form(request)
        query_id = _eval_identifier(identifier, data.get('query_id', ''))
        filter_status = data.get('filter_status', 'pending') or 'pending'
        filter_query_type = data.get('filter_query_type', '') or ''
        if filter_status != 'all' and filter_status not in ev.QUERY_STATUSES:
            filter_status = 'pending'
        if filter_query_type and filter_query_type not in ev.QUERY_TYPES:
            filter_query_type = ''

        action = data.get('action', 'save')
        if action not in {'save', 'approve_next', 'skip_next'}:
            raise HTTPException(400, 'Choose save, approve, or skip.')
        next_status = 'approved' if action == 'approve_next' else ('skipped' if action == 'skip_next' else (data.get('status') or None))
        query_type = data.get('query_type') or None
        notes = data.get('notes', '')
        relevant_ids = _split_ids(data.get('relevant_ids', '')) + _split_ids(data.get('manual_relevant_ids', ''))
        not_relevant_ids = _split_ids(data.get('not_relevant_ids', '')) + _split_ids(data.get('manual_not_relevant_ids', ''))
        explicit_section_ids = _split_ids(data.get('explicit_section_ids', '')) if 'explicit_section_ids' in data else None

        def _filtered_ids(golden_data: dict[str, Any]) -> list[str]:
            return [
                item['id']
                for item in golden_data['queries']
                if (filter_status == 'all' or item['status'] == filter_status)
                and (not filter_query_type or item['query_type'] == filter_query_type)
            ]

        # Compute next item across the full golden set without 500-item truncation,
        # and isolate post-commit read failures so committed saves always 303-redirect.
        def _save_and_next():
            version = _parse_version(data)
            before_ids = _filtered_ids(ev.load_golden_set(library))
            ev.update_judgment(
                library,
                query_id,
                query_type=query_type,
                status=next_status,
                relevant_passage_ids=relevant_ids,
                not_relevant_passage_ids=not_relevant_ids,
                relevant_section_ids=explicit_section_ids,
                notes=notes,
                expected_version=version,
            )
            if action == 'save':
                return query_id
            try:
                after_ids = _filtered_ids(ev.load_golden_set(library))
            except (OSError, ValueError):
                return ''
            if not after_ids:
                return ''
            after_set = set(after_ids)
            if query_id in before_ids:
                pos = before_ids.index(query_id)
                for candidate_id in before_ids[pos + 1:]:
                    if candidate_id in after_set:
                        return candidate_id
            return after_ids[0]

        try:
            next_id = await run_in_threadpool(_save_and_next)
        except ev.EvaluationConflictError as exc:
            return await render(
                request,
                status=filter_status,
                query_type=filter_query_type,
                query_id=query_id,
                error=str(exc),
                status_code=409,
                allow_missing_query_id=True,
            )
        except ev.EvaluationNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            return await render(
                request,
                status=filter_status,
                query_type=filter_query_type,
                query_id=query_id,
                error=str(exc),
                status_code=400,
                allow_missing_query_id=True,
            )

        notice = 'approved' if action == 'approve_next' else ('skipped' if action == 'skip_next' else 'saved')
        return RedirectResponse(
            _eval_url(
                status=filter_status,
                query_type=filter_query_type,
                query_id=next_id,
                saved=True,
                notice=notice,
            ),
            status_code=303,
        )

    @app.post('/evaluation/refresh-candidates', status_code=303, response_class=RedirectResponse, responses=deepcopy(_EVAL_POST_RESPONSES))
    async def evaluation_refresh_candidates(request: Request):
        data = await form(request)
        query_id = _eval_identifier(identifier, data.get('query_id', ''))
        filter_status = data.get('filter_status', 'pending') or 'pending'
        filter_query_type = data.get('filter_query_type', '') or ''
        if filter_status != 'all' and filter_status not in ev.QUERY_STATUSES:
            filter_status = 'pending'
        if filter_query_type and filter_query_type not in ev.QUERY_TYPES:
            filter_query_type = ''
        try:
            version = _parse_version(data)
            await run_in_threadpool(ev.refresh_query_candidates, library, query_id, expected_version=version)
        except ev.EvaluationConflictError as exc:
            return await render(
                request,
                status=filter_status,
                query_type=filter_query_type,
                query_id=query_id,
                error=str(exc),
                status_code=409,
                allow_missing_query_id=True,
            )
        except ev.EvaluationNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            return await render(
                request,
                status=filter_status,
                query_type=filter_query_type,
                query_id=query_id,
                error=str(exc),
                status_code=400,
                allow_missing_query_id=True,
            )
        return RedirectResponse(
            _eval_url(status=filter_status, query_type=filter_query_type, query_id=query_id, notice='refreshed'),
            status_code=303,
        )

    @app.post('/evaluation/add', status_code=303, response_class=RedirectResponse, responses=deepcopy(_EVAL_ADD_RESPONSES))
    async def evaluation_add(request: Request):
        data = await form(request)
        filter_status = data.get('filter_status', 'pending') or 'pending'
        filter_query_type = data.get('filter_query_type', '') or ''
        query_id = data.get('query_id', '').strip()
        if query_id:
            _eval_identifier(identifier, query_id)
        if filter_status != 'all' and filter_status not in ev.QUERY_STATUSES:
            filter_status = 'pending'
        if filter_query_type and filter_query_type not in ev.QUERY_TYPES:
            filter_query_type = ''
        query_text = data.get('query', '').strip()
        query_type = data.get('query_type', '').strip() or None
        notes = data.get('notes', '')
        try:
            version = _parse_version(data)
            added = await run_in_threadpool(
                ev.add_query,
                library,
                query_text,
                query_type=query_type,
                notes=notes,
                status='pending',
                expected_version=version,
            )
        except ev.EvaluationConflictError as exc:
            return await render(
                request,
                status=filter_status,
                query_type=filter_query_type,
                query_id=query_id,
                error=str(exc),
                status_code=409,
                allow_missing_query_id=True,
            )
        except ValueError as exc:
            return await render(
                request,
                status=filter_status,
                query_type=filter_query_type,
                query_id=query_id,
                error=str(exc),
                status_code=400,
                allow_missing_query_id=True,
            )
        return RedirectResponse(
            _eval_url(status='pending', query_type='', query_id=added['query']['id'], saved=True, notice='added'),
            status_code=303,
        )

    @app.post('/evaluation/baseline/import', status_code=303, response_class=RedirectResponse, responses=deepcopy(_EVAL_BASELINE_RESPONSES))
    async def evaluation_import_baseline(request: Request):
        data = await form(request)
        filter_status = data.get('filter_status', 'pending') or 'pending'
        filter_query_type = data.get('filter_query_type', '') or ''
        query_id = data.get('query_id', '').strip()
        if query_id:
            _eval_identifier(identifier, query_id)
        if filter_status != 'all' and filter_status not in ev.QUERY_STATUSES:
            filter_status = 'pending'
        if filter_query_type and filter_query_type not in ev.QUERY_TYPES:
            filter_query_type = ''
        try:
            await run_in_threadpool(ev.import_pilot_baseline, library, save=True)
        except ValueError as exc:
            return await render(
                request,
                status=filter_status,
                query_type=filter_query_type,
                query_id=query_id,
                error=str(exc),
                status_code=400,
                allow_missing_query_id=True,
            )
        except OSError:
            return await render(
                request,
                status=filter_status,
                query_type=filter_query_type,
                query_id=query_id,
                error='Could not read the frozen pilot evaluation report.',
                status_code=400,
                allow_missing_query_id=True,
            )
        return RedirectResponse(
            _eval_url(status=filter_status, query_type=filter_query_type, query_id=query_id, saved=True, notice='baseline_imported'),
            status_code=303,
        )
