"""Complete-unit reading and explicit, source-anchored selection actions."""
from __future__ import annotations

import json
from urllib.parse import quote, urlencode

from fastapi import HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from .citation_web import load_target_witnesses, parse_witness_revoke_fields
from .page_witness import witness_payload_from_fields
from .project_web import optional_project_choices
from .projects import ProjectNotFoundError
from .work_record import WorkRecordIntegrityError


def register_unit_routes(app, library, page, form, call, identifier, reading_tables):
    def clean(value, maximum=4000):
        if len(value) > maximum:
            raise HTTPException(400, f"Please keep this field to {maximum:,} characters or fewer.")
        return value.strip()

    async def get_reading(unit_id, anchor=None, cursor=0, selection_id=None, match=None):
        selection = await call('selection', identifier(selection_id)) if selection_id else None
        anchor_offset = None
        if selection:
            if selection.get('unit_id') != unit_id:
                raise HTTPException(400, 'This selection belongs to a different reading unit.')
            if selection.get('available') is False:
                raise HTTPException(409, selection.get('error') or 'This saved selection no longer matches the current source. Review its saved quotation before continuing.')
            if not anchor and selection.get('source_ranges'):
                anchor = selection['source_ranges'][0]['block_id']
                anchor_offset = selection['source_ranges'][0]['start']
        options = {'match': match} if match else {}
        if anchor_offset is not None:
            options['anchor_offset'] = anchor_offset
        reading = reading_tables(await call('read_unit', identifier(unit_id), anchor=identifier(anchor) if anchor else None, cursor=cursor, **options))
        if callable(getattr(library, '_ensure_http_ai_permission', None)):
            reading = library._ensure_http_ai_permission(reading)
        reading['selection'] = selection
        return reading

    @app.get('/units/{unit_id}')
    async def unit_page(request: Request, unit_id: str, anchor: str = Query('', max_length=160), cursor: int = Query(0, ge=0), selection: str = Query('', max_length=160), match: str = Query('', max_length=160), start: int = Query(0, ge=0), end: int | None = Query(None, ge=0), saved: bool = False):
        match_range = {'passage_id': identifier(match), 'start': start, 'end': end} if match else None
        reading = await get_reading(unit_id, anchor or None, cursor, selection or None, match_range)
        projects, projects_error = await optional_project_choices(library, call)
        return page(request, 'unit.html', title=reading['unit']['title'], nav='books', reading=reading, saved=saved, projects=projects, projects_error=projects_error)

    @app.get('/api/contents/{work_id}')
    async def api_contents(work_id: str, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
        return await call('contents', identifier(work_id), offset=offset, limit=limit)

    @app.get('/api/units/{unit_id}')
    async def api_unit(unit_id: str, anchor: str = Query('', max_length=160), cursor: int = Query(0, ge=0), match: str = Query('', max_length=160), start: int = Query(0, ge=0), end: int | None = Query(None, ge=0)):
        match_range = {'passage_id': identifier(match), 'start': start, 'end': end} if match else None
        reading = await call('read_unit', identifier(unit_id), anchor=identifier(anchor) if anchor else None, cursor=cursor, **({'match': match_range} if match_range else {}))
        if callable(getattr(library, '_ensure_http_ai_permission', None)):
            reading = library._ensure_http_ai_permission(reading)
        return reading

    async def make_selection(request):
        data = await form(request)
        action = data.get('action', 'cite')
        if action not in ('cite', 'record'):
            raise HTTPException(400, 'Choose citation or research use for this selection.')
        try:
            ranges = json.loads(data.get('source_ranges', ''))
        except (ValueError, TypeError):
            raise HTTPException(400, 'Highlight source text in the reader, then choose an action.') from None
        project_id = clean(data.get('project_id', ''), 160)
        if project_id:
            identifier(project_id)
        try:
            if project_id:
                result = await call(
                    'create_selection',
                    identifier(data.get('unit_id', '')),
                    ranges,
                    project_id=project_id,
                    producer='reading_room_ui',
                )
            else:
                result = await call('create_selection', identifier(data.get('unit_id', '')), ranges)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return result, action, project_id

    @app.post('/selections')
    async def create_selection(request: Request):
        result, action, project_id = await make_selection(request)
        params = {'action': action}
        if project_id:
            params['project_id'] = project_id
        return RedirectResponse('/selections/' + quote(result['id'], safe='') + '?' + urlencode(params), status_code=303)

    @app.post('/api/selections')
    async def api_create_selection(request: Request):
        result, action, project_id = await make_selection(request)
        params = {'action': action}
        if project_id:
            params['project_id'] = project_id
        return {**result, 'preview_url': '/selections/' + quote(result['id'], safe='') + '?' + urlencode(params)}

    async def _resolve_receipt(raw_receipt: str):
        cleaned = raw_receipt.strip()
        if not cleaned:
            raise ValueError('Enter a quotation receipt ID, selection ID, or JSON receipt.')
        if not cleaned.startswith('{'):
            cleaned = identifier(cleaned)
        if hasattr(library, 'resolve_selection_receipt'):
            return await call('resolve_selection_receipt', cleaned)
        if cleaned.startswith('{'):
            raise ValueError('Quotation receipt JSON resolution requires the library service.')
        try:
            return await call('selection', cleaned)
        except ValueError as exc:
            return {
                'resolved': False,
                'status': 'unresolved',
                'available': False,
                'unresolved_reason': 'unknown_receipt',
                'error': str(exc),
                'receipt_id': cleaned if cleaned.startswith('receipt_') else None,
                'selection_id': None if cleaned.startswith('receipt_') else cleaned,
                'target_scope': 'selection',
            }

    @app.get('/selections/resolve')
    async def resolve_selection_page(request: Request, receipt: str = Query('', max_length=20000)):
        cleaned = receipt.strip()
        resolution = None
        if cleaned:
            try:
                resolution = await _resolve_receipt(cleaned)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
        return page(
            request,
            'selection_resolve.html',
            title='Resolve quotation receipt',
            nav='books',
            query=cleaned,
            resolution=resolution,
            error='',
        )

    @app.post('/selections/resolve')
    async def resolve_selection_submit(request: Request):
        data = await form(request)
        raw_receipt = clean(data.get('receipt', ''), 50000)
        try:
            resolution = await _resolve_receipt(raw_receipt)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return page(
            request,
            'selection_resolve.html',
            title='Resolve quotation receipt',
            nav='books',
            query=raw_receipt,
            resolution=resolution,
            error='',
        )

    @app.get('/api/selections/resolve/{receipt_id}')
    async def api_resolve_selection_get(receipt_id: str):
        try:
            return await _resolve_receipt(identifier(receipt_id))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post('/api/selections/resolve')
    async def api_resolve_selection_post(request: Request):
        data = await form(request)
        raw_receipt = clean(data.get('receipt', ''), 50000)
        try:
            return await _resolve_receipt(raw_receipt)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/selections/{selection_id}')
    async def api_selection(selection_id: str):
        return await call('selection', identifier(selection_id))

    @app.get('/selections/{selection_id}')
    async def selection_page(request: Request, selection_id: str, action: str = 'cite', saved: bool = False):
        if action not in ('cite', 'record'):
            raise HTTPException(400, 'Choose citation or research use for this selection.')
        selection = await call('selection', identifier(selection_id))
        multiple_components = (
            bool(await call('selection_has_multiple_components', selection['id']))
            if selection.get('available') and hasattr(library, 'selection_has_multiple_components')
            else False
        )
        projects, projects_error = await optional_project_choices(library, call)
        return page(
            request,
            'selection.html',
            title='Review selected text',
            nav='books',
            selection=selection,
            action=action,
            saved=saved,
            multiple_components=multiple_components,
            projects=projects,
            projects_error=projects_error,
        )

    async def citation_page(request, scope, target_id, locator=None, *, message='', witness_saved=False, witness_revoked=False):
        clean_target = identifier(target_id)
        citation = await call('cite_unit' if scope == 'unit' else 'cite_selection', clean_target, locator=locator)
        multiple_components = False
        if scope == 'selection':
            selection = await call('selection', clean_target)
            title = selection.get('title') or 'Selected source text'
            back = '/units/' + quote(selection['unit_id'], safe='') + '?' + urlencode({'selection': clean_target})
            multiple_components = bool(citation.get('component_citations') or citation.get('metadata_scope') == 'mixed')
        else:
            unit = (await call('read_unit', clean_target, max_chars=500))['unit']
            title, back = unit['title'], '/units/' + quote(clean_target, safe='')
            if hasattr(library, 'unit_has_multiple_components'):
                multiple_components = bool(await call('unit_has_multiple_components', clean_target))
        projects, projects_error = await optional_project_choices(library, call)
        active_witness, witness_history = await load_target_witnesses(library, call, scope, clean_target)
        return page(
            request,
            'unit_citation.html',
            title='Cite selected text' if scope == 'selection' else 'Cite this reading unit',
            nav='books',
            citation=citation,
            scope=scope,
            target_id=clean_target,
            target_title=title,
            back_url=back,
            locator=locator or {},
            multiple_components=multiple_components,
            projects=projects,
            projects_error=projects_error,
            message=message,
            page_witness=active_witness,
            witness_history=witness_history,
            witness_saved=witness_saved,
            witness_revoked=witness_revoked,
        )

    @app.get('/cite/unit/{unit_id}')
    async def cite_unit(request: Request, unit_id: str, witness_saved: bool = False, witness_revoked: bool = False):
        return await citation_page(request, 'unit', unit_id, witness_saved=witness_saved, witness_revoked=witness_revoked)

    @app.get('/cite/selection/{selection_id}')
    async def cite_selection(request: Request, selection_id: str, witness_saved: bool = False, witness_revoked: bool = False):
        return await citation_page(request, 'selection', selection_id, witness_saved=witness_saved, witness_revoked=witness_revoked)

    @app.get('/api/cite/unit/{unit_id}')
    async def api_cite_unit(unit_id: str):
        return await call('cite_unit', identifier(unit_id))

    @app.get('/api/cite/selection/{selection_id}')
    async def api_cite_selection(selection_id: str):
        return await call('cite_selection', identifier(selection_id))

    @app.post('/cite/{scope}/{target_id}/page-witness')
    async def record_target_witness(request: Request, scope: str, target_id: str):
        if scope not in ('unit', 'selection'):
            raise HTTPException(404, 'Unknown citation scope.')
        clean_target = identifier(target_id)
        data = await form(request)
        payload = witness_payload_from_fields(data, target_scope=scope, target_id=clean_target)
        try:
            await call('record_page_witness', payload)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return RedirectResponse(
            '/cite/' + scope + '/' + quote(clean_target, safe='') + '?witness_saved=true#citation-location',
            status_code=303,
        )

    @app.post('/cite/{scope}/{target_id}/page-witness/revoke')
    async def revoke_target_witness(request: Request, scope: str, target_id: str):
        if scope not in ('unit', 'selection'):
            raise HTTPException(404, 'Unknown citation scope.')
        clean_target = identifier(target_id)
        data = await form(request)
        witness_id, reason, req_id = parse_witness_revoke_fields(data, identifier)
        try:
            await call('revoke_page_witness', witness_id, reason=reason, request_id=req_id, target_scope=scope, target_id=clean_target)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return RedirectResponse(
            '/cite/' + scope + '/' + quote(clean_target, safe='') + '?witness_revoked=true#citation-location',
            status_code=303,
        )

    @app.post('/cite/{scope}/{target_id}/preview')
    async def preview_citation(request: Request, scope: str, target_id: str):
        if scope not in ('unit', 'selection'):
            raise HTTPException(404, 'Unknown citation scope.')
        data = await form(request)
        value = clean(data.get('locator_value', ''), 300)
        locator = {'type': data.get('locator_type', 'section'), 'value': value, 'verified': data.get('locator_verified') == 'yes', 'evidence': clean(data.get('locator_evidence', ''))} if value else None
        project_id = clean(data.get('project_id', ''), 160)
        if project_id:
            identifier(project_id)
        request_id = clean(data.get('request_id', ''), 160)
        if request_id:
            identifier(request_id)
        message = ''
        recorded = None
        if project_id and locator and locator.get('verified') is True and hasattr(library, 'record_quotation_verification'):
            try:
                verify_kwargs = {
                    'selection_id': identifier(target_id) if scope == 'selection' else None,
                    'unit_id': identifier(target_id) if scope == 'unit' else None,
                    'locator': locator,
                    'evidence': locator.get('evidence', ''),
                    'producer': 'reading_room_ui',
                }
                if request_id:
                    verify_kwargs['request_id'] = request_id
                recorded = await call(
                    'record_quotation_verification',
                    project_id,
                    **verify_kwargs,
                )
            except ProjectNotFoundError as exc:
                raise HTTPException(404, str(exc)) from None
            except WorkRecordIntegrityError as exc:
                raise HTTPException(409, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            message = recorded.get('message') or ''
        try:
            return await citation_page(request, scope, target_id, locator, message=message)
        except (ValueError, LookupError, OSError) as exc:
            if isinstance(recorded, dict) and recorded.get('recorded'):
                projects, projects_error = await optional_project_choices(library, call)
                entry = recorded.get('entry')
                details = entry.get('details') if isinstance(entry, dict) and isinstance(entry.get('details'), dict) else {}
                clean_target = identifier(target_id)
                warning_text = (
                    'The source file is currently unavailable; your earlier verification remains saved.'
                    if isinstance(exc, OSError)
                    else str(exc)
                )
                fallback_citation = {
                    'full_note': details.get('full_note', ''),
                    'short_note': '',
                    'bibliography': '',
                    'needs_review': True,
                    'missing_fields': [],
                    'review_fields': [],
                    'warnings': [warning_text],
                    'locator': locator or {},
                    'work_id': details.get('work_id', ''),
                    'quotation': details.get('quotation', ''),
                }
                fallback_title = details.get('unit_title') or details.get('work_title') or clean_target
                unit_ref = details.get('unit_id') or (clean_target if scope == 'unit' else '')
                back_url = '/units/' + quote(unit_ref, safe='') if unit_ref else '/books'
                return page(
                    request,
                    'unit_citation.html',
                    title='Cite selected text' if scope == 'selection' else 'Cite this reading unit',
                    nav='books',
                    citation=fallback_citation,
                    scope=scope,
                    target_id=clean_target,
                    target_title=fallback_title,
                    back_url=back_url,
                    locator=locator or {},
                    multiple_components=False,
                    projects=projects,
                    projects_error=projects_error,
                    message=message,
                )
            raise

    @app.post('/usage/target')
    async def target_usage(request: Request):
        data = await form(request)
        scope, target = data.get('scope'), identifier(data.get('target_id', ''))
        if scope not in ('unit', 'selection'):
            raise HTTPException(400, 'Choose the whole reading unit or a source selection.')
        purpose, kind = data.get('purpose', 'research'), data.get('kind', 'inspected')
        if purpose not in ('research', 'class-prep', 'substack', 'efm') or kind not in ('inspected', 'offered', 'recommended', 'selected', 'used'):
            raise HTTPException(400, 'Choose a valid research purpose and activity.')
        project_id = clean(data.get('project_id', ''), 160)
        if project_id:
            identifier(project_id)
        request_id = clean(data.get('request_id', ''), 160)
        if request_id:
            identifier(request_id)
        destination = clean(data.get('destination', ''), 1000)
        notes = clean(data.get('notes', ''))
        event = {'purpose': purpose, 'kind': kind, 'notes': notes, 'evidence': notes or f'User explicitly recorded this {scope} as {kind} in the Reading Room.'}
        if project_id:
            event['project_id'] = project_id
        if request_id:
            event['request_id'] = request_id
        if destination:
            event['destination'] = destination
        try:
            if project_id:
                await call('record_target_usage', scope, target, event, producer='reading_room_ui')
            else:
                await call('record_target_usage', scope, target, event)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        redirect_base = '/units/' if scope == 'unit' else '/selections/'
        suffix = '?saved=true#research-record' if scope == 'unit' else '?action=record&saved=true#research-record'
        return RedirectResponse(redirect_base + quote(target, safe='') + suffix, status_code=303)
