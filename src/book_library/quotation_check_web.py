"""Local-only web and JSON routes for Project-scoped quotation checking."""
from __future__ import annotations

import base64
import binascii
from copy import deepcopy
import hmac
import json
import re
from typing import Any

from fastapi import HTTPException, Request
from pydantic import JsonValue, ValidationError

from .ai_policy import PolicyConfigurationError, reject_json_constant, validate_json_depth
from .projects import ProjectNotFoundError
from .quotation_check import (
    MAX_DOCX_BYTES,
    MAX_TEXT_DRAFT_BYTES,
    QuotationCheckError,
)
from .ui_models import QuotationCheckAckResponse, UiAction, UiError
from .work_record import WorkRecordIntegrityError

COOKIE = 'book_library_csrf'
MAX_QUOTATION_UPLOAD_BODY = 28 * 1024 * 1024  # Allows up to 20 MiB .docx base64-encoded in JSON.

_QUOTATION_ACK_POST_OPENAPI: dict[str, Any] = {
    'requestBody': {
        'required': True,
        'content': {'application/json': {'schema': deepcopy(UiAction.model_json_schema())}},
    },
    'parameters': [{'in': 'header', 'name': 'X-CSRF-Token', 'required': True, 'schema': {'type': 'string'}}],
}

_QUOTATION_ACK_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid quotation-check acknowledgment payload'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
    404: {'model': UiError, 'description': 'Unknown project'},
    409: {'model': UiError, 'description': 'Tampered Project work record'},
}


async def _parse_quotation_upload_form(request: Request) -> dict[str, str]:
    content_type = request.headers.get('content-type', '').split(';')[0].strip().lower()
    if content_type != 'application/json':
        raise HTTPException(415, 'Submit this draft using the Reading Room controls.')
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_QUOTATION_UPLOAD_BODY:
            raise HTTPException(413, 'The submitted draft file exceeds the safety size limit.')
    try:
        raw_text = bytes(body).decode('utf-8')
        parsed = json.loads(raw_text, parse_constant=reject_json_constant)
        validate_json_depth(parsed, 'Quotation check submission')
        action = UiAction.model_validate(parsed)
    except (UnicodeDecodeError, ValueError, PolicyConfigurationError, ValidationError, RecursionError):
        raise HTTPException(400, 'The submitted draft could not be read.') from None

    token = request.headers.get('x-csrf-token', '')
    cookie = request.cookies.get(COOKIE, '')
    if not re.fullmatch(r'[a-f0-9]{64}', cookie) or not hmac.compare_digest(token, cookie):
        raise HTTPException(403, 'This form has expired. Open the page again and retry.')

    data: dict[str, str] = {}
    for key, value in action.fields.items():
        if isinstance(value, list):
            data[key] = value[-1] if value else ''
        else:
            data[key] = value
    return data


def register_quotation_check_routes(app, library, page, form, call, identifier) -> None:
    async def render_quotation_check(
        request: Request,
        project_id: str,
        *,
        report: dict[str, Any] | None = None,
        message: str = '',
        error: str = '',
        status_code: int = 200,
    ):
        clean_pid = identifier(project_id)
        try:
            project_item = await call('project', clean_pid)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        try:
            acknowledgments = await call('quotation_acknowledgments', clean_pid, include_revoked=True)
        except (ValueError, PolicyConfigurationError) as exc:
            acknowledgments = []
            if not error:
                error = str(exc)
        return page(
            request,
            'quotation_check.html',
            status_code=status_code,
            title=f"Quotation check — {project_item['title']}",
            nav='projects',
            project=project_item,
            acknowledgments=acknowledgments,
            report=report,
            message=message,
            error=error,
        )

    @app.get('/projects/{project_id}/quotation-check')
    async def quotation_check_page(request: Request, project_id: str):
        return await render_quotation_check(request, project_id)

    @app.post('/projects/{project_id}/quotation-check')
    async def run_quotation_check(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await _parse_quotation_upload_form(request)
        fmt = data.get('draft_format', 'auto').strip().lower() or 'auto'
        if fmt not in ('auto', 'docx', 'markdown', 'md', 'txt'):
            raise HTTPException(400, 'Choose a supported draft format (auto, docx, markdown, or txt).')
        filename = data.get('draft_filename', '').strip()[:300]
        raw_b64 = data.get('draft_base64', '')
        draft_text = data.get('draft_text', '')

        raw_bytes: bytes | None = None
        if raw_b64:
            if len(raw_b64) > MAX_QUOTATION_UPLOAD_BODY:
                raise HTTPException(413, 'The submitted draft file exceeds the safety size limit.')
            try:
                raw_bytes = base64.b64decode(raw_b64, validate=True)
            except (binascii.Error, ValueError):
                raise HTTPException(400, 'The uploaded draft file could not be decoded.') from None
            limit = MAX_DOCX_BYTES if (fmt == 'docx' or filename.lower().endswith('.docx')) else MAX_TEXT_DRAFT_BYTES
            if len(raw_bytes) > limit:
                raise HTTPException(413, f'The submitted draft exceeds the {limit:,}-byte safety limit.')
        elif not draft_text.strip():
            raise HTTPException(400, 'Choose a .docx, Markdown, or plain-text file, or paste draft text to check.')
        elif len(draft_text.encode('utf-8')) > MAX_TEXT_DRAFT_BYTES:
            raise HTTPException(413, f'The submitted draft exceeds the {MAX_TEXT_DRAFT_BYTES:,}-byte safety limit.')

        try:
            report = await call(
                'check_quotations',
                raw_bytes=raw_bytes,
                text=None if raw_bytes is not None else draft_text,
                fmt=fmt,
                filename=filename or 'Draft text',
                project_id=clean_pid,
            )
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except (QuotationCheckError, PolicyConfigurationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

        total = int(report.get('total_quotations', 0))
        open_disc = int(report.get('open_discrepancies_count', 0))
        summary_msg = (
            f'Checked {total} {"quotation" if total == 1 else "quotations"}: '
            f'{open_disc} open {"discrepancy" if open_disc == 1 else "discrepancies"}.'
        )
        if report.get('truncated'):
            total_found = int(report.get('total_quotations_found', total))
            summary_msg += f' Partial coverage: {total_found} quotations found; checked only the first {total}.'
        return await render_quotation_check(
            request,
            clean_pid,
            report=report,
            message=summary_msg,
        )

    @app.post(
        '/api/projects/{project_id}/quotation-check/acknowledge',
        response_model=QuotationCheckAckResponse,
        openapi_extra=_QUOTATION_ACK_POST_OPENAPI,
        responses=_QUOTATION_ACK_RESPONSES,
    )
    async def api_acknowledge_quotation(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await form(request)
        quote_text = data.get('quote_text')
        quote_sha256 = data.get('quote_sha256', '').strip() or None
        cited_locator = data.get('cited_locator', '')
        locator_sha256 = data.get('locator_sha256', '').strip() or None
        issue_status = data.get('issue_status', '').strip()
        reason = data.get('reason', '')
        draft_label = data.get('draft_label', '').strip()
        source_work_id = data.get('source_work_id', '').strip() or None
        source_passage_id = data.get('source_passage_id', '').strip() or None
        request_id = data.get('request_id', '').strip() or None
        if source_work_id:
            identifier(source_work_id)
        if source_passage_id:
            identifier(source_passage_id)
        if request_id:
            identifier(request_id)

        try:
            result = await call(
                'acknowledge_quotation_discrepancy',
                clean_pid,
                quote_text=quote_text if quote_text else None,
                quote_sha256=quote_sha256,
                cited_locator=cited_locator or None,
                locator_sha256=locator_sha256,
                issue_status=issue_status,
                reason=reason,
                draft_label=draft_label,
                source_work_id=source_work_id,
                source_passage_id=source_passage_id,
                producer='reading_room_ui',
                request_id=request_id,
            )
            acknowledgments = await call('quotation_acknowledgments', clean_pid, include_revoked=True)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409, str(exc)) from None
        except (ValueError, PolicyConfigurationError) as exc:
            raise HTTPException(400, str(exc)) from None

        return {
            'ok': True,
            'message': str(result.get('message') or 'Acknowledged discrepancy.'),
            'acknowledgment': result.get('acknowledgment'),
            'acknowledgments': acknowledgments,
            'work_record_entry': result.get('work_record_entry'),
        }

    @app.post(
        '/api/projects/{project_id}/quotation-check/revoke',
        response_model=QuotationCheckAckResponse,
        openapi_extra=_QUOTATION_ACK_POST_OPENAPI,
        responses=_QUOTATION_ACK_RESPONSES,
    )
    async def api_revoke_quotation_ack(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        data = await form(request)
        ack_id = identifier(data.get('acknowledgment_id', '').strip())
        reason = data.get('reason', '').strip()
        request_id = data.get('request_id', '').strip() or None
        if request_id:
            identifier(request_id)
        try:
            result = await call(
                'revoke_quotation_acknowledgment',
                clean_pid,
                ack_id,
                reason=reason,
                producer='reading_room_ui',
                request_id=request_id,
            )
            acknowledgments = await call('quotation_acknowledgments', clean_pid, include_revoked=True)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409, str(exc)) from None
        except (ValueError, PolicyConfigurationError) as exc:
            raise HTTPException(400, str(exc)) from None

        return {
            'ok': True,
            'message': str(result.get('message') or 'Reopened discrepancy.'),
            'acknowledgment': result.get('acknowledgment'),
            'acknowledgments': acknowledgments,
            'work_record_entry': result.get('work_record_entry'),
        }
