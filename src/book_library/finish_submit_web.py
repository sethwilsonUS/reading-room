"""Web and typed JSON routes for the guided per-project 'Finish and submit' flow."""
from __future__ import annotations

import base64
import binascii
from copy import deepcopy
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import Response

from .ai_policy import PolicyConfigurationError
from .finish_submit import read_verifier_html_bytes
from .projects import ProjectNotFoundError
from .quotation_check import MAX_DOCX_BYTES, MAX_TEXT_DRAFT_BYTES, QuotationCheckError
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
    FinishSubmitCheckResponse,
    FinishSubmitData,
    FinishSubmitMutationResponse,
    FinishSubmitSealResponse,
    FinishSubmitStampResponse,
    UiAction,
    UiError,
)
from .work_record import (
    MAX_FINGERPRINT_NOTE,
    MAX_SOURCE_PATH,
    MAX_SUBMISSION_BYTES,
    MAX_SUBMISSION_NOTE,
    WorkRecordIntegrityError,
)

_FINISH_POST_OPENAPI: dict[str, Any] = {
    'requestBody': {
        'required': True,
        'content': {'application/json': {'schema': deepcopy(UiAction.model_json_schema())}},
    },
    'parameters': [{'in': 'header', 'name': 'X-CSRF-Token', 'required': True, 'schema': {'type': 'string'}}],
}

_FINISH_GET_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid project identifier'},
    404: {'model': UiError, 'description': 'Unknown project'},
}

_FINISH_CHECK_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid or unsupported draft upload or archived project'},
    403: {'model': UiError, 'description': 'CSRF/origin failure or Downloads folder permission denied'},
    404: {'model': UiError, 'description': 'Unknown project or draft missing from Downloads'},
    409: {'model': UiError, 'description': 'Tampered Project work record or Downloads draft changed'},
    413: {'model': UiError, 'description': 'Submitted draft exceeds safety size limit'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
}

_FINISH_MUTATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid input, archived project, or request conflict'},
    403: {'model': UiError, 'description': 'CSRF/origin check failed'},
    404: {'model': UiError, 'description': 'Unknown project'},
    409: {'model': UiError, 'description': 'Tampered Project work record'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
}

_FINISH_SEAL_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid submission input, archived project, or paused work record'},
    403: {'model': UiError, 'description': 'CSRF/origin check failed'},
    404: {'model': UiError, 'description': 'Unknown project'},
    409: {'model': UiError, 'description': 'Tampered Project work record'},
    413: {'model': UiError, 'description': 'Submitted file exceeds safety size limit'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
}


def _parse_optional_bool_field(raw: str, label: str) -> bool | None:
    cleaned = raw.strip().lower()
    if cleaned == '':
        return None
    if cleaned in ('true', 'on', '1', 'yes'):
        return True
    if cleaned in ('false', 'off', '0', 'no'):
        return False
    raise HTTPException(400, f'Invalid value for {label}.')


async def _parse_finish_json_or_form(request: Request, form: Any) -> dict[str, str]:
    content_type = request.headers.get('content-type', '').split(';')[0].strip().lower()
    if content_type == 'application/json':
        return await _parse_quotation_upload_form(request)
    if content_type == 'application/x-www-form-urlencoded':
        return await form(request)
    raise HTTPException(415, 'Submit this form using the Reading Room controls.')


def register_finish_submit_routes(
    app: Any,
    library: Any,
    page: Any,
    form: Any,
    call: Any,
    identifier: Any,
) -> None:
    @app.get('/projects/{project_id}/finish')
    async def finish_submit_page(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        try:
            data = await call('finish_submit_page_data', clean_pid)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except (ValueError, PolicyConfigurationError) as exc:
            raise HTTPException(400, str(exc)) from None
        project_title = str(data['project'].get('title') or 'Project')
        return page(
            request,
            'finish_submit.html',
            title=f'Finish and submit — {project_title}',
            nav='projects',
            **data,
        )

    @app.get(
        '/projects/{project_id}/finish/verifier',
        name='download_finish_verifier',
        response_class=Response,
        responses={
            200: {'content': {'text/html': {}}, 'description': 'Standalone offline verifier HTML'},
            **_FINISH_GET_RESPONSES,
        },
    )
    async def download_finish_verifier(project_id: str):
        clean_pid = identifier(project_id)
        try:
            await call('project', clean_pid)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except (ValueError, PolicyConfigurationError) as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            raw_html = read_verifier_html_bytes()
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(500, str(exc)) from None
        return Response(
            content=raw_html,
            media_type='text/html; charset=utf-8',
            headers={
                'Content-Disposition': 'attachment; filename="work-record-verifier.html"',
                'Cache-Control': 'no-store',
                'X-Content-Type-Options': 'nosniff',
            },
        )

    @app.get(
        '/api/projects/{project_id}/finish',
        response_model=FinishSubmitData,
        responses=_FINISH_GET_RESPONSES,
    )
    async def api_finish_submit_state(project_id: str):
        clean_pid = identifier(project_id)
        try:
            return await call('finish_submit_page_data', clean_pid)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except (ValueError, PolicyConfigurationError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/finish/check',
        response_model=FinishSubmitCheckResponse,
        openapi_extra=_FINISH_POST_OPENAPI,
        responses=_FINISH_CHECK_RESPONSES,
    )
    async def api_finish_submit_check(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await _parse_finish_json_or_form(request, form)
        draft_source = data.get('draft_source', 'upload').strip().lower() or 'upload'
        if draft_source not in ('upload', 'downloads', 'text'):
            raise HTTPException(400, 'Choose upload, downloads, or pasted text for the draft.')

        include_assistive = _parse_optional_bool_field(
            data.get('include_assistive_tech', ''),
            'assistive-technology disclosure toggle',
        )

        kwargs: dict[str, Any] = {
            'draft_source': draft_source,
            'include_assistive_tech': include_assistive,
            'producer': 'reading_room_ui',
        }
        if draft_source == 'downloads':
            dl_name = data.get('download_filename', '')
            if not dl_name.strip():
                raise HTTPException(400, 'Select a draft from Downloads before running the check.')
            kwargs['download_filename'] = dl_name
            kwargs['expected_mtime_ns'] = data.get('expected_mtime_ns', '').strip() or None
            kwargs['expected_size'] = data.get('expected_size', '').strip() or None
        elif draft_source == 'text':
            draft_text = data.get('draft_text', '')
            if not draft_text.strip():
                raise HTTPException(400, 'Paste draft text before running the ready-to-submit check.')
            if len(draft_text.encode('utf-8')) > MAX_TEXT_DRAFT_BYTES:
                raise HTTPException(413, f'The submitted draft exceeds the {MAX_TEXT_DRAFT_BYTES:,}-byte safety limit.')
            fmt = data.get('draft_format', 'md').strip().lower() or 'md'
            if fmt not in ('md', 'markdown', 'txt', 'auto'):
                raise HTTPException(400, 'Pasted draft text supports Markdown or plain text.')
            kwargs['text'] = draft_text
            kwargs['fmt'] = 'md' if fmt in ('auto', 'markdown') else fmt
            kwargs['filename'] = data.get('draft_filename', '').strip()[:300] or 'Draft text'
        else:
            raw_b64 = data.get('draft_base64', '')
            draft_filename = data.get('draft_filename', '').strip()[:300]
            fmt = data.get('draft_format', 'auto').strip().lower() or 'auto'
            if raw_b64:
                try:
                    clean_name, file_fmt = validate_studio_filename(draft_filename)
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from None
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
                kwargs['raw_bytes'] = raw_bytes
                kwargs['filename'] = clean_name
                kwargs['fmt'] = fmt
            else:
                draft_path = data.get('draft_path', '').strip()
                if not draft_path:
                    raise HTTPException(400, 'Choose a .docx, .md, or .txt draft file before running the check.')
                if len(draft_path) > MAX_SOURCE_PATH:
                    raise HTTPException(400, f'Please keep the file path to {MAX_SOURCE_PATH:,} characters or fewer.')
                kwargs['file_path'] = draft_path
                kwargs['filename'] = draft_filename
                kwargs['fmt'] = fmt

        try:
            return await call('finish_submit_run_check', clean_pid, **kwargs)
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
        '/api/projects/{project_id}/finish/disclosure',
        response_model=FinishSubmitMutationResponse,
        openapi_extra=_FINISH_POST_OPENAPI,
        responses=_FINISH_MUTATION_RESPONSES,
    )
    async def api_finish_submit_save_disclosure(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await form(request)
        disclosure_text = data.get('disclosure_text', '')
        include_assistive = _parse_optional_bool_field(
            data.get('include_assistive_tech', ''),
            'assistive-technology disclosure toggle',
        )
        request_id = data.get('request_id', '').strip() or None
        if request_id:
            identifier(request_id)
        try:
            return await call(
                'finish_submit_save_disclosure',
                clean_pid,
                disclosure_text=disclosure_text,
                include_assistive_tech=include_assistive,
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
        '/api/projects/{project_id}/finish/stamp',
        response_model=FinishSubmitStampResponse,
        openapi_extra=_FINISH_POST_OPENAPI,
        responses=_FINISH_MUTATION_RESPONSES,
    )
    async def api_finish_submit_create_stamp(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await form(request)
        note = data.get('note', '').strip()
        if len(note) > MAX_FINGERPRINT_NOTE:
            raise HTTPException(400, f'Keep the Record stamp note to {MAX_FINGERPRINT_NOTE:,} characters or fewer.')
        try:
            return await call(
                'finish_submit_create_stamp',
                clean_pid,
                note=note,
                producer='reading_room_ui',
            )
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409, str(exc)) from None
        except (PolicyConfigurationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/finish/seal',
        response_model=FinishSubmitSealResponse,
        openapi_extra=_FINISH_POST_OPENAPI,
        responses=_FINISH_SEAL_RESPONSES,
    )
    async def api_finish_submit_seal(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await _parse_finish_json_or_form(request, form)
        disclosure_text = data.get('disclosure_text', '')
        note = data.get('note', '').strip()
        if len(note) > MAX_SUBMISSION_NOTE:
            raise HTTPException(400, f'Keep the submission note to {MAX_SUBMISSION_NOTE:,} characters or fewer.')
        raw_source_path = data.get('source_path', '').strip()
        if len(raw_source_path) > MAX_SOURCE_PATH:
            raise HTTPException(400, f'Please keep the file path to {MAX_SOURCE_PATH:,} characters or fewer.')
        raw_b64 = data.get('submitted_base64', '')
        submitted_filename = data.get('submitted_filename', '').strip()[:255]
        no_file = bool(_parse_optional_bool_field(data.get('no_file', ''), 'no_file'))

        file_bytes: bytes | None = None
        if raw_b64:
            if len(raw_b64) > MAX_QUOTATION_UPLOAD_BODY:
                raise HTTPException(413, 'The submitted file exceeds the safety size limit.')
            try:
                file_bytes = base64.b64decode(raw_b64, validate=True)
            except (binascii.Error, ValueError):
                raise HTTPException(400, 'The uploaded submission file could not be decoded.') from None
            if len(file_bytes) > MAX_SUBMISSION_BYTES:
                raise HTTPException(413, f'The submitted file exceeds the {MAX_SUBMISSION_BYTES:,}-byte safety limit.')
        if no_file and (raw_source_path or file_bytes is not None):
            raise HTTPException(400, 'Choose either sealing without an attached file or attaching a .docx/.pdf file, not both.')
        if raw_source_path and file_bytes is not None:
            raise HTTPException(400, 'Provide either a local file path or an uploaded file, not both.')
        if not no_file and not raw_source_path and file_bytes is None:
            raise HTTPException(
                400,
                'Choose an exported .docx or .pdf file, enter a local file path, or check sealing without a file.',
            )

        try:
            return await call(
                'finish_submit_seal_submission',
                clean_pid,
                disclosure_text=disclosure_text or None,
                source_path=None if no_file else (raw_source_path or None),
                file_bytes=None if no_file else file_bytes,
                filename=submitted_filename or None,
                no_file=no_file,
                note=note,
                producer='reading_room_ui',
            )
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409, str(exc)) from None
        except (PolicyConfigurationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/finish/step',
        response_model=FinishSubmitMutationResponse,
        openapi_extra=_FINISH_POST_OPENAPI,
        responses=_FINISH_MUTATION_RESPONSES,
    )
    async def api_finish_submit_step(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await form(request)
        step_id = data.get('step_id', '').strip()
        action = data.get('action', '').strip()
        export_scope = data.get('export_scope', 'all').strip() or 'all'
        raw_head_seq = data.get('exported_head_seq', '').strip()
        exported_head_seq: int | None = None
        if raw_head_seq != '':
            if not raw_head_seq.isdigit():
                raise HTTPException(400, 'Invalid exported_head_seq.')
            exported_head_seq = int(raw_head_seq)
        exported_submission_id: str | None = None
        if 'exported_submission_id' in data:
            exported_submission_id = data.get('exported_submission_id', '').strip()
        raw_stamp_id = data.get('stamp_entry_id', '').strip() or None
        if raw_stamp_id is not None:
            identifier(raw_stamp_id)
        try:
            return await call(
                'finish_submit_update_step',
                clean_pid,
                step_id=step_id,
                action=action,
                export_scope=export_scope,
                exported_head_seq=exported_head_seq,
                exported_submission_id=exported_submission_id,
                stamp_entry_id=raw_stamp_id,
            )
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409, str(exc)) from None
        except (PolicyConfigurationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
