"""Local-only JSON routes for the outgoing-text check and Withheld quotations (ADR 0018)."""
from __future__ import annotations

import base64
import binascii
from copy import deepcopy
import hmac
import json
import re
from typing import Any

from fastapi import HTTPException, Request
from pydantic import ValidationError

from .ai_policy import PolicyConfigurationError, reject_json_constant, validate_json_depth
from .outgoing_check import (
    OUTGOING_DECISIONS,
    OutgoingCheckBypassProhibitedError,
    OutgoingCheckError,
    OutgoingCheckPermissionError,
)
from .projects import ProjectNotFoundError
from .quotation_check import MAX_DOCX_BYTES, MAX_TEXT_DRAFT_BYTES
from .ui_models import (
    OutgoingCheckRequest,
    OutgoingCheckResponse,
    OutgoingEventRecordRequest,
    OutgoingEventRecordResponse,
    OutgoingPrepareRequest,
    OutgoingPrepareResponse,
    OutgoingRestoreRequest,
    OutgoingRestoreResponse,
    UiError,
)
from .work_record import WorkRecordIntegrityError

COOKIE = 'book_library_csrf'
MAX_OUTGOING_CHECK_BODY = 28 * 1024 * 1024  # Allows up to 20 MiB .docx base64-encoded in JSON.
MAX_OUTGOING_EVENT_BODY = 256 * 1024


def _json_post_openapi(model: type[Any]) -> dict[str, Any]:
    schema = deepcopy(model.model_json_schema(ref_template='#/components/schemas/{model}'))
    schema.pop('$defs', None)
    return {
        'requestBody': {
            'required': True,
            'content': {'application/json': {'schema': schema}},
        },
        'parameters': [
            {
                'in': 'header',
                'name': 'X-CSRF-Token',
                'required': True,
                'schema': {'type': 'string'},
            }
        ],
    }


_OUTGOING_CHECK_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid outgoing-text check request or prohibited bypass'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
    404: {'model': UiError, 'description': 'Unknown project'},
    409: {'model': UiError, 'description': 'Unverifiable Local only permissions, unavailable local index, or tampered Project work record'},
    413: {'model': UiError, 'description': 'Submitted text or draft exceeds the safety size limit'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
}

_OUTGOING_RESTORE_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid restore map, text, or structured proposals'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
    413: {'model': UiError, 'description': 'Submitted restore payload exceeds the safety size limit'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
}

_OUTGOING_EVENT_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid outgoing-check event payload'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
    404: {'model': UiError, 'description': 'Unknown project'},
    409: {'model': UiError, 'description': 'Tampered Project work record'},
    413: {'model': UiError, 'description': 'Submitted event payload exceeds the safety size limit'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
}


async def _parse_json_body(
    request: Request,
    *,
    max_bytes: int,
    label: str,
) -> Any:
    content_type = request.headers.get('content-type', '').split(';')[0].strip().lower()
    if content_type != 'application/json':
        raise HTTPException(415, 'Submit this request as application/json from the Reading Room.')

    token = request.headers.get('x-csrf-token', '')
    cookie = request.cookies.get(COOKIE, '')
    if not re.fullmatch(r'[a-f0-9]{64}', cookie) or not hmac.compare_digest(token, cookie):
        raise HTTPException(403, 'This session token has expired. Open the Reading Room again and retry.')

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > max_bytes:
            raise HTTPException(413, f'{label} exceeds the safety size limit.')

    try:
        raw_text = bytes(body).decode('utf-8')
        parsed = json.loads(raw_text, parse_constant=reject_json_constant)
        validate_json_depth(parsed, label)
    except (UnicodeDecodeError, ValueError, PolicyConfigurationError, RecursionError):
        raise HTTPException(400, f'{label} could not be read as valid JSON.') from None
    return parsed


def _decode_optional_draft_bytes(
    *,
    draft_base64: str | None,
    text: str | None,
    fmt: str,
    filename: str,
) -> bytes | None:
    if draft_base64 is not None and text is not None:
        raise HTTPException(400, 'Provide either text or draft_base64, not both.')
    if draft_base64 is None:
        if text is None:
            raise HTTPException(400, 'Provide text or draft_base64 to check.')
        if len(text.encode('utf-8', errors='replace')) > MAX_TEXT_DRAFT_BYTES:
            raise HTTPException(413, f'Submitted text exceeds the {MAX_TEXT_DRAFT_BYTES:,}-byte safety limit.')
        return None
    if not draft_base64:
        raise HTTPException(400, 'Uploaded draft data cannot be empty.')
    if len(draft_base64) > MAX_OUTGOING_CHECK_BODY:
        raise HTTPException(413, 'The submitted draft exceeds the safety size limit.')
    try:
        raw_bytes = base64.b64decode(draft_base64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, 'The uploaded draft could not be decoded.') from None
    clean_fmt = (fmt or '').strip().lower()
    is_docx = clean_fmt == 'docx' or (
        clean_fmt in ('', 'auto')
        and (filename.lower().endswith('.docx') or raw_bytes.startswith(b'PK\x03\x04'))
    )
    limit = MAX_DOCX_BYTES if is_docx else MAX_TEXT_DRAFT_BYTES
    if len(raw_bytes) > limit:
        raise HTTPException(413, f'The submitted draft exceeds the {limit:,}-byte safety limit.')
    return raw_bytes


def _check_raw_bypass_attempt(parsed: Any) -> None:
    if not isinstance(parsed, dict):
        return
    raw_decision = parsed.get('decision')
    if raw_decision is not None:
        if not isinstance(raw_decision, str) or raw_decision.strip().lower() not in OUTGOING_DECISIONS:
            raise HTTPException(
                400,
                "Matched Local only text cannot be sent as-is. Choose 'withhold' to replace "
                "matched quotations with placeholders, or 'remove' to remove the matched text before sending.",
            )
    raw_map = parsed.get('match_decisions')
    if isinstance(raw_map, dict):
        for val in raw_map.values():
            if not isinstance(val, str) or val.strip().lower() not in OUTGOING_DECISIONS:
                raise HTTPException(
                    400,
                    "Matched Local only text cannot be sent as-is. Choose 'withhold' to replace "
                    "matched quotations with placeholders, or 'remove' to remove the matched text before sending.",
                )


def register_outgoing_check_routes(app, library, call, identifier) -> None:
    @app.post(
        '/api/outgoing-check/check',
        response_model=OutgoingCheckResponse,
        openapi_extra=_json_post_openapi(OutgoingCheckRequest),
        responses=_OUTGOING_CHECK_RESPONSES,
    )
    async def api_outgoing_check(request: Request):
        parsed = await _parse_json_body(
            request,
            max_bytes=MAX_OUTGOING_CHECK_BODY,
            label='Outgoing-text check request',
        )
        try:
            payload = OutgoingCheckRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid outgoing-text check request payload.') from None

        if payload.project_id is not None:
            identifier(payload.project_id)
        if payload.request_id is not None:
            identifier(payload.request_id)

        raw_bytes = _decode_optional_draft_bytes(
            draft_base64=payload.draft_base64,
            text=payload.text,
            fmt=payload.fmt,
            filename=payload.filename,
        )
        try:
            return await call(
                'check_outgoing_text',
                raw_bytes=raw_bytes,
                text=None if raw_bytes is not None else payload.text,
                fmt=payload.fmt,
                filename=payload.filename,
                input_kind=payload.input_kind,
                project_id=payload.project_id,
                record_events=payload.record_events,
                request_id=payload.request_id,
                producer='reading_room_ui',
            )
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except (WorkRecordIntegrityError, OutgoingCheckPermissionError) as exc:
            raise HTTPException(409, str(exc)) from None
        except (OutgoingCheckError, PolicyConfigurationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/outgoing-check/prepare',
        response_model=OutgoingPrepareResponse,
        openapi_extra=_json_post_openapi(OutgoingPrepareRequest),
        responses=_OUTGOING_CHECK_RESPONSES,
    )
    async def api_outgoing_prepare(request: Request):
        parsed = await _parse_json_body(
            request,
            max_bytes=MAX_OUTGOING_CHECK_BODY,
            label='Outgoing-text prepare request',
        )
        _check_raw_bypass_attempt(parsed)
        try:
            payload = OutgoingPrepareRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid outgoing-text prepare request payload.') from None

        if payload.project_id is not None:
            identifier(payload.project_id)
        if payload.request_id is not None:
            identifier(payload.request_id)

        raw_bytes = _decode_optional_draft_bytes(
            draft_base64=payload.draft_base64,
            text=payload.text,
            fmt=payload.fmt,
            filename=payload.filename,
        )
        try:
            return await call(
                'prepare_outgoing_text',
                raw_bytes=raw_bytes,
                text=None if raw_bytes is not None else payload.text,
                fmt=payload.fmt,
                filename=payload.filename,
                input_kind=payload.input_kind,
                decision=payload.decision,
                match_decisions=payload.match_decisions,
                project_id=payload.project_id,
                record_events=payload.record_events,
                request_id=payload.request_id,
                producer='reading_room_ui',
            )
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except (WorkRecordIntegrityError, OutgoingCheckPermissionError) as exc:
            raise HTTPException(409, str(exc)) from None
        except (OutgoingCheckBypassProhibitedError, OutgoingCheckError, PolicyConfigurationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/outgoing-check/restore',
        response_model=OutgoingRestoreResponse,
        openapi_extra=_json_post_openapi(OutgoingRestoreRequest),
        responses=_OUTGOING_RESTORE_RESPONSES,
    )
    async def api_outgoing_restore(request: Request):
        parsed = await _parse_json_body(
            request,
            max_bytes=MAX_OUTGOING_CHECK_BODY,
            label='Outgoing-text restore request',
        )
        try:
            payload = OutgoingRestoreRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid outgoing-text restore request payload.') from None
        if payload.text is None and payload.proposals is None:
            raise HTTPException(400, 'Provide text and/or proposals to restore.')
        try:
            return await call(
                'restore_withheld_quotations',
                restore_map=payload.restore_map,
                text=payload.text,
                proposals=payload.proposals,
            )
        except (OutgoingCheckError, PolicyConfigurationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/outgoing-check/events',
        response_model=OutgoingEventRecordResponse,
        openapi_extra=_json_post_openapi(OutgoingEventRecordRequest),
        responses=_OUTGOING_EVENT_RESPONSES,
    )
    async def api_record_outgoing_check_event(request: Request, project_id: str):
        clean_pid = identifier(project_id)
        parsed = await _parse_json_body(
            request,
            max_bytes=MAX_OUTGOING_EVENT_BODY,
            label='Outgoing-check event request',
        )
        try:
            payload = OutgoingEventRecordRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid outgoing-check event request payload.') from None
        if payload.request_id is not None:
            identifier(payload.request_id)
        try:
            return await call(
                'record_outgoing_check_event',
                clean_pid,
                event_type=payload.event_type,
                check_id=payload.check_id,
                input_kind=payload.input_kind,
                matches=payload.matches,
                total_match_count=payload.total_match_count,
                handled_count=payload.handled_count,
                matches_truncated=payload.matches_truncated,
                draft_name=payload.draft_name,
                receipt=payload.receipt,
                require_receipt=True,
                request_id=payload.request_id,
                producer='reading_room_ui',
                require_enabled=payload.require_enabled,
            )
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except WorkRecordIntegrityError as exc:
            raise HTTPException(409, str(exc)) from None
        except (OutgoingCheckError, PolicyConfigurationError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
