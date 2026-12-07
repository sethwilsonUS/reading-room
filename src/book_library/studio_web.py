"""Web and typed JSON routes for the Check & Proofread Studio and in-app proofreading pass."""
from __future__ import annotations

import base64
import binascii
from copy import deepcopy
from typing import Any

from fastapi import HTTPException, Request

from .agent_checkpoint import PolicyRefusalError
from .ai_policy import PolicyConfigurationError
from .assistant.budget import AssistantBudgetExceededError
from .assistant.keychain import KeychainError
from .assistant.provider import (
    AssistantBudgetRequiredError,
    AssistantDisabledError,
    ProviderError,
    ProviderNetworkError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from .outgoing_check import OutgoingCheckError, OutgoingCheckPermissionError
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
from .studio_proofread import ProofreadInProgressError
from .ui_models import (
    StudioLatestDownloadResponse,
    StudioProofreadConfirmResponse,
    StudioProofreadDecisionResponse,
    StudioProofreadReconcileResponse,
    StudioProofreadResponse,
    StudioQuotationCheckResponse,
    StudioSnapshotResponse,
    UiAction,
    UiError,
)
from .work_record import WorkRecordIntegrityError, parse_proofread_payload_json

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

_STUDIO_PROOFREAD_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid draft, paused work record, assistant off, or request conflict'},
    403: {'model': UiError, 'description': 'CSRF/origin failure, Project AI policy refusal, or Downloads permission denied'},
    404: {'model': UiError, 'description': 'Unknown project or draft missing from Downloads'},
    409: {'model': UiError, 'description': 'Tampered work record, pass already in progress, assistant budget not accepted or limit reached, permission check failed, or Downloads draft changed'},
    413: {'model': UiError, 'description': 'Submitted draft exceeds safety size limit'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
    429: {'model': UiError, 'description': 'AI provider rate limit reached'},
    502: {'model': UiError, 'description': 'AI provider rejected or failed the proofreading request'},
    503: {'model': UiError, 'description': 'AI provider network or macOS Keychain unavailable'},
    504: {'model': UiError, 'description': 'AI provider request timed out'},
}

_STUDIO_DECISION_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid pass, proposal ID, decision, archived project, paused work record, or request conflict'},
    403: {'model': UiError, 'description': 'CSRF/origin check failed'},
    404: {'model': UiError, 'description': 'Unknown project'},
    409: {'model': UiError, 'description': 'Tampered Project work record'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
}

_STUDIO_RECONCILE_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid draft, unknown pass, archived project, or paused work record'},
    403: {'model': UiError, 'description': 'CSRF/origin failure or Downloads folder permission denied'},
    404: {'model': UiError, 'description': 'Unknown project or draft missing from Downloads'},
    409: {'model': UiError, 'description': 'Tampered Project work record or Downloads draft changed since preview'},
    413: {'model': UiError, 'description': 'Submitted draft exceeds safety size limit'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
}

_STUDIO_CONFIRM_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid pass, decisions JSON, archived project, or paused work record'},
    403: {'model': UiError, 'description': 'CSRF/origin check failed'},
    404: {'model': UiError, 'description': 'Unknown project'},
    409: {'model': UiError, 'description': 'Tampered Project work record'},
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

    @app.post(
        '/api/projects/{project_id}/studio/proofread',
        response_model=StudioProofreadResponse,
        openapi_extra=_STUDIO_POST_OPENAPI,
        responses=_STUDIO_PROOFREAD_RESPONSES,
    )
    async def api_studio_proofread(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await _parse_quotation_upload_form(request)
        draft_fields = _extract_studio_draft_fields(data)
        level = data.get('level', 'careful').strip().lower() or 'careful'
        note = data.get('note', '')
        request_id = data.get('request_id', '').strip() or None
        if request_id:
            identifier(request_id)
        try:
            return await call(
                'studio_proofread_draft',
                clean_pid,
                **draft_fields,
                level=level,
                note=note,
                request_id=request_id,
            )
        except (ProjectNotFoundError, DownloadsNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from None
        except PolicyRefusalError as exc:
            raise HTTPException(403, str(exc.refusal.get('explanation') or str(exc))) from None
        except DownloadsPermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except (
            WorkRecordIntegrityError,
            DraftChangedError,
            ProofreadInProgressError,
            OutgoingCheckPermissionError,
            AssistantBudgetRequiredError,
            AssistantBudgetExceededError,
        ) as exc:
            raise HTTPException(409, str(exc)) from None
        except DraftSizeLimitError as exc:
            raise HTTPException(413, str(exc)) from None
        except ProviderRateLimitError as exc:
            raise HTTPException(429, exc.user_message) from None
        except ProviderTimeoutError as exc:
            raise HTTPException(504, exc.user_message) from None
        except ProviderNetworkError as exc:
            raise HTTPException(503, exc.user_message) from None
        except KeychainError as exc:
            raise HTTPException(503, str(exc)) from None
        except ProviderError as exc:
            raise HTTPException(502, exc.user_message) from None
        except (
            AssistantDisabledError,
            OutgoingCheckError,
            QuotationCheckError,
            PolicyConfigurationError,
            ValueError,
        ) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/studio/proofread/decision',
        response_model=StudioProofreadDecisionResponse,
        openapi_extra=_STUDIO_POST_OPENAPI,
        responses=_STUDIO_DECISION_RESPONSES,
    )
    async def api_studio_proofread_decision(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await form(request)
        pass_id = data.get('pass_id', '').strip()
        if not pass_id:
            raise HTTPException(400, 'Choose a proofreading pass before recording a decision.')
        identifier(pass_id)
        edit_id = data.get('edit_id', '').strip() or None
        comment_id = data.get('comment_id', '').strip() or None
        decision = data.get('decision', '').strip()
        note = data.get('note', '')
        request_id = data.get('request_id', '').strip() or None
        if request_id:
            identifier(request_id)
        try:
            return await call(
                'studio_record_proofread_decision',
                clean_pid,
                pass_id=pass_id,
                edit_id=edit_id,
                comment_id=comment_id,
                decision=decision,
                note=note,
                request_id=request_id,
                producer='reading_room_ui',
            )
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409, str(exc)) from None
        except (PolicyConfigurationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/studio/proofread/reconcile',
        response_model=StudioProofreadReconcileResponse,
        openapi_extra=_STUDIO_POST_OPENAPI,
        responses=_STUDIO_RECONCILE_RESPONSES,
    )
    async def api_studio_proofread_reconcile(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await _parse_quotation_upload_form(request)
        draft_fields = _extract_studio_draft_fields(data)
        pass_id = data.get('pass_id', '').strip()
        if not pass_id:
            raise HTTPException(400, 'Choose a proofreading pass to reconcile against.')
        identifier(pass_id)
        request_id = data.get('request_id', '').strip() or None
        if request_id:
            identifier(request_id)
        try:
            return await call(
                'studio_reconcile_proofread',
                clean_pid,
                pass_id=pass_id,
                **draft_fields,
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

    @app.post(
        '/api/projects/{project_id}/studio/proofread/confirm',
        response_model=StudioProofreadConfirmResponse,
        openapi_extra=_STUDIO_POST_OPENAPI,
        responses=_STUDIO_CONFIRM_RESPONSES,
    )
    async def api_studio_proofread_confirm(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await form(request)
        pass_id = data.get('pass_id', '').strip()
        if not pass_id:
            raise HTTPException(400, 'Choose a proofreading pass to confirm.')
        identifier(pass_id)
        raw_decisions = data.get('decisions_json', '').strip()
        if not raw_decisions:
            raise HTTPException(400, 'Provide editorial decisions JSON before confirming.')
        try:
            parsed_decisions = parse_proofread_payload_json(
                raw_decisions,
                label='Editorial decisions JSON',
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if not isinstance(parsed_decisions, dict):
            raise HTTPException(400, 'Editorial decisions JSON must be an object mapping edit IDs to classifications.')
        note = data.get('note', '')
        checked_draft_sha256 = data.get('checked_draft_sha256', '').strip() or None
        request_id = data.get('request_id', '').strip() or None
        if request_id:
            identifier(request_id)
        try:
            return await call(
                'studio_confirm_proofread',
                clean_pid,
                pass_id=pass_id,
                decisions=parsed_decisions,
                note=note,
                checked_draft_sha256=checked_draft_sha256,
                request_id=request_id,
                producer='reading_room_ui',
            )
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except (WorkRecordIntegrityError, DraftChangedError) as exc:
            raise HTTPException(409, str(exc)) from None
        except (PolicyConfigurationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
