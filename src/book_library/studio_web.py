"""Local-only web and typed JSON routes for the Check & Proofread Studio shell."""
from __future__ import annotations

import base64
import binascii
from copy import deepcopy
from typing import Any

from fastapi import HTTPException, Request

from .ai_policy import PolicyConfigurationError
from .projects import ProjectNotFoundError
from .quotation_check import QuotationCheckError
from .quotation_check_web import MAX_QUOTATION_UPLOAD_BODY, _parse_quotation_upload_form
from .studio import (
    DownloadsNotFoundError,
    DownloadsPermissionError,
    DraftChangedError,
    DraftSizeLimitError,
    size_limit_for_format,
    validate_studio_filename,
)
from .ui_models import (
    StudioLatestDownloadResponse,
    StudioQuotationCheckResponse,
    StudioSnapshotResponse,
    UiAction,
    UiError,
)
from .work_record import WorkRecordIntegrityError

_STUDIO_POST_OPENAPI: dict[str, Any] = {
    'requestBody': {
        'required': True,
        'content': {'application/json': {'schema': deepcopy(UiAction.model_json_schema())}},
    },
    'parameters': [{'in': 'header', 'name': 'X-CSRF-Token', 'required': True, 'schema': {'type': 'string'}}],
}

_STUDIO_LATEST_DOWNLOAD_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid project identifier'},
    404: {'model': UiError, 'description': 'Unknown project'},
}

_STUDIO_CHECK_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid or unsupported draft upload'},
    403: {'model': UiError, 'description': 'CSRF/origin failure or Downloads folder permission denied'},
    404: {'model': UiError, 'description': 'Unknown project or draft missing from Downloads'},
    409: {'model': UiError, 'description': 'Downloads draft changed since preview'},
    413: {'model': UiError, 'description': 'Submitted draft exceeds safety size limit'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
}

_STUDIO_SNAPSHOT_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid draft, archived project, paused work record, or request conflict'},
    403: {'model': UiError, 'description': 'CSRF/origin failure or Downloads folder permission denied'},
    404: {'model': UiError, 'description': 'Unknown project or draft missing from Downloads'},
    409: {'model': UiError, 'description': 'Tampered Project work record or Downloads draft changed since preview'},
    413: {'model': UiError, 'description': 'Submitted draft exceeds safety size limit'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
}


def _extract_studio_draft_fields(data: dict[str, str]) -> dict[str, Any]:
    draft_source = data.get('draft_source', 'upload').strip().lower() or 'upload'
    if draft_source not in ('upload', 'downloads'):
        raise HTTPException(400, 'Choose a valid draft source (upload or downloads).')

    if draft_source == 'downloads':
        download_filename = data.get('download_filename', '')
        if not download_filename.strip():
            raise HTTPException(400, 'Select a draft from Downloads before continuing.')
        expected_mtime_ns = data.get('expected_mtime_ns', '').strip() or None
        expected_size = data.get('expected_size', '').strip() or None
        return {
            'draft_source': 'downloads',
            'raw_bytes': None,
            'filename': '',
            'draft_format': None,
            'download_filename': download_filename,
            'expected_mtime_ns': expected_mtime_ns,
            'expected_size': expected_size,
        }

    filename = data.get('draft_filename', '').strip()
    fmt = data.get('draft_format', 'auto').strip().lower() or 'auto'
    try:
        clean_name, file_fmt = validate_studio_filename(filename)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

    raw_b64 = data.get('draft_base64', '')
    if not raw_b64:
        raise HTTPException(400, 'Choose a .docx, .md, or .txt draft file before continuing.')
    limit = size_limit_for_format(file_fmt)
    max_b64_len = ((limit + 2) // 3) * 4
    if len(raw_b64) > MAX_QUOTATION_UPLOAD_BODY or len(raw_b64) > max_b64_len:
        raise HTTPException(413, f'The submitted draft exceeds the {limit:,}-byte safety limit.')
    try:
        raw_bytes = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, 'The uploaded draft file could not be decoded.') from None
    if len(raw_bytes) == 0:
        raise HTTPException(400, 'The submitted draft file is empty.')
    if len(raw_bytes) > limit:
        raise HTTPException(413, f'The submitted draft exceeds the {limit:,}-byte safety limit.')
    return {
        'draft_source': 'upload',
        'raw_bytes': raw_bytes,
        'filename': clean_name,
        'draft_format': fmt,
        'download_filename': None,
        'expected_mtime_ns': None,
        'expected_size': None,
    }


def register_studio_routes(app: Any, library: Any, page: Any, form: Any, call: Any, identifier: Any) -> None:
    @app.get('/projects/{project_id}/studio')
    async def studio_page(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        try:
            data = await call('studio_page_data', clean_pid)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except (ValueError, PolicyConfigurationError) as exc:
            raise HTTPException(400, str(exc)) from None
        project_title = str(data['project'].get('title') or 'Project')
        return page(
            request,
            'studio.html',
            title=f'Check & Proofread Studio — {project_title}',
            nav='projects',
            **data,
        )

    @app.get(
        '/api/projects/{project_id}/studio/latest-download',
        response_model=StudioLatestDownloadResponse,
        responses=_STUDIO_LATEST_DOWNLOAD_RESPONSES,
    )
    async def api_studio_latest_download(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        try:
            await call('project', clean_pid)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        return await call('studio_latest_download')

    @app.post(
        '/api/projects/{project_id}/studio/check-quotations',
        response_model=StudioQuotationCheckResponse,
        openapi_extra=_STUDIO_POST_OPENAPI,
        responses=_STUDIO_CHECK_RESPONSES,
    )
    async def api_studio_check_quotations(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await _parse_quotation_upload_form(request)
        draft_fields = _extract_studio_draft_fields(data)
        try:
            return await call(
                'studio_check_quotations',
                clean_pid,
                **draft_fields,
            )
        except (ProjectNotFoundError, DownloadsNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from None
        except DownloadsPermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except DraftChangedError as exc:
            raise HTTPException(409, str(exc)) from None
        except DraftSizeLimitError as exc:
            raise HTTPException(413, str(exc)) from None
        except (QuotationCheckError, PolicyConfigurationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/studio/snapshot',
        response_model=StudioSnapshotResponse,
        openapi_extra=_STUDIO_POST_OPENAPI,
        responses=_STUDIO_SNAPSHOT_RESPONSES,
    )
    async def api_studio_save_snapshot(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await _parse_quotation_upload_form(request)
        draft_fields = _extract_studio_draft_fields(data)
        note = data.get('note', '')
        request_id = data.get('request_id', '').strip() or None
        if request_id:
            identifier(request_id)
        try:
            return await call(
                'studio_save_draft_snapshot',
                clean_pid,
                **draft_fields,
                note=note,
                request_id=request_id,
                producer='reading_room_ui',
            )
        except (ProjectNotFoundError, DownloadsNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from None
        except DownloadsPermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except (WorkRecordIntegrityError, DraftChangedError) as exc:
            raise HTTPException(409, str(exc)) from None
        except DraftSizeLimitError as exc:
            raise HTTPException(413, str(exc)) from None
        except (QuotationCheckError, PolicyConfigurationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
