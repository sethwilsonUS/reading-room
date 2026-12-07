"""Local-only web and JSON routes for private and project AI assistant chats (ADRs 0017–0019).

Security invariants:
- GET routes (/chat, /chat/{chat_id}, /api/chat, /api/chat/{chat_id},
  /projects/{project_id}/chat, /projects/{project_id}/chat/{chat_id},
  /api/projects/{project_id}/chats, /api/projects/{project_id}/chats/{chat_id}) are
  strictly read-only: they never spend money, mutate storage, or contact external providers.
- Every state-changing or billable route is POST with application/json,
  streaming body-size enforcement, strict JSON depth/constant checks, and
  localhost Host, Origin/Referer, and CSRF verification.
- Matched Local only text cannot be bypassed (no ``send anyway`` value accepted).
- Project chats have no off-the-record toggle and cannot be deleted individually while
  the project's work record is enabled or contains recorded chat turns.
"""
from __future__ import annotations

import asyncio
import contextvars
from copy import deepcopy
import hmac
import json
import re
import threading
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from .agent_checkpoint import PolicyStateError
from .ai_policy import PolicyConfigurationError, reject_json_constant, validate_json_depth
from .assistant.budget import AssistantBudgetExceededError
from .assistant.chat import (
    PrivateChatConflictError,
    PrivateChatError,
    PrivateChatNotFoundError,
    PrivateChatStorageError,
    cancel_chat_request,
    chat_workspace_view,
    confirm_chat_selection_suggestion,
    continue_private_chat,
    create_private_chat,
    delete_private_chat,
    dismiss_chat_selection_suggestion,
    error_payload_from_exception,
    get_private_chat,
    rename_private_chat,
    send_private_chat_message,
    set_private_chat_level,
    stream_continue_private_chat,
    stream_private_chat_message,
    validate_chat_id,
    validate_continuation_id,
    validate_continue_action,
    validate_suggestion_id,
)
from .assistant.course_chat import (
    course_chat_workspace_view,
    create_course_chat,
    delete_course_chat,
    get_course_chat,
    link_chat_to_project,
    regenerate_course_chat_reply,
    rename_course_chat,
    send_course_chat_message,
    set_course_chat_level,
    start_project_from_chat,
    stream_course_chat_message,
    stream_course_chat_regenerate,
    validate_course_id,
)
from .assistant.keychain import KeychainError
from .assistant.project_chat import (
    confirm_project_chat_selection_suggestion,
    continue_project_chat,
    create_project_chat,
    delete_project_chat,
    dismiss_project_chat_selection_suggestion,
    get_project_chat,
    project_chat_workspace_view,
    regenerate_project_chat_reply,
    rename_project_chat,
    send_project_chat_message,
    set_project_chat_level,
    stream_continue_project_chat,
    stream_project_chat_message,
    stream_project_chat_regenerate,
    validate_project_id,
)
from .assistant.provider import (
    AssistantBudgetRequiredError,
    AssistantDisabledError,
    ProviderError,
)
from .budget import PaidRequestsDisabledError
from .outgoing_check import (
    OUTGOING_DECISIONS,
    OutgoingCheckBypassProhibitedError,
    OutgoingCheckError,
    OutgoingCheckPermissionError,
)
from .projects import ProjectNotFoundError
from .ui_models import (
    ChatCancelRequest,
    ChatCancelResponse,
    ChatContinueRequest,
    ChatCreateRequest,
    ChatDeleteRequest,
    ChatDeleteResponse,
    ChatLevelRequest,
    ChatLinkResponse,
    ChatLinkToProjectRequest,
    ChatRenameRequest,
    ChatSendRequest,
    ChatSendResponse,
    ChatStartProjectResponse,
    ChatSuggestionConfirmRequest,
    ChatSuggestionDismissRequest,
    ChatWorkspaceResponse,
    CourseChatDetail,
    CourseChatSendResponse,
    CourseChatStartProjectRequest,
    CourseChatWorkspaceResponse,
    PrivateChatDetail,
    PrivateChatStartProjectRequest,
    PrivateChatSuggestionDecisionResponse,
    ProjectChatDetail,
    ProjectChatRegenerateRequest,
    ProjectChatSendRequest,
    ProjectChatSendResponse,
    ProjectChatSuggestionDecisionResponse,
    ProjectChatWorkspaceResponse,
    UiError,
)
from .work_record.models import WorkRecordIntegrityError

COOKIE = 'book_library_csrf'
MAX_CHAT_BODY = 256 * 1024  # Allows multi-paragraph chat prompts while keeping JSON bounded.

CHAT_UI_GET_ROUTES = frozenset({
    'ui_chat_page',
    'ui_chat_detail_page',
    'ui_project_chat_page',
    'ui_project_chat_detail_page',
    'ui_course_chat_page',
    'ui_course_chat_detail_page',
})

_PARTIAL_LINK_FORBIDDEN_KEYS = frozenset({
    'turn_ids',
    'selected_turn_ids',
    'selected_turns',
    'partial',
    'turn_indices',
    'only_turns',
    'turns',
    'from_turn_id',
    'to_turn_id',
})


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


_CHAT_GET_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid chat identifier or assistant settings'},
    404: {'model': UiError, 'description': 'Private chat not found'},
    409: {'model': UiError, 'description': 'Private chat was already linked to a project'},
    500: {'model': UiError, 'description': 'Private chat storage unavailable'},
}

_CHAT_MUTATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid private chat request'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
    404: {'model': UiError, 'description': 'Private chat not found'},
    409: {'model': UiError, 'description': 'Chat conflict, assistant disabled, budget paused, or permission check failed'},
    413: {'model': UiError, 'description': 'Request body too large'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
    500: {'model': UiError, 'description': 'Private chat storage error'},
}

_CHAT_SEND_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_CHAT_MUTATION_RESPONSES,
    424: {'model': UiError, 'description': 'Configured model unavailable on provider account (no silent substitution)'},
    429: {'model': UiError, 'description': 'Provider rate-limited the request'},
    502: {'model': UiError, 'description': 'Provider request failed'},
    503: {'model': UiError, 'description': 'macOS Keychain unavailable or locked'},
}


_PROJECT_CHAT_GET_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid project or chat identifier, or invalid assistant settings'},
    404: {'model': UiError, 'description': 'Project or project chat not found'},
    500: {'model': UiError, 'description': 'Project chat storage unavailable'},
}

_PROJECT_CHAT_MUTATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid project chat request'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
    404: {'model': UiError, 'description': 'Project or project chat not found'},
    409: {'model': UiError, 'description': 'Project chat conflict, archived project, policy restriction, assistant disabled, budget paused, or work-record check failed'},
    413: {'model': UiError, 'description': 'Request body too large'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
    500: {'model': UiError, 'description': 'Project chat storage error'},
}

_PROJECT_CHAT_SEND_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_PROJECT_CHAT_MUTATION_RESPONSES,
    424: {'model': UiError, 'description': 'Configured model unavailable on provider account (no silent substitution)'},
    429: {'model': UiError, 'description': 'Provider rate-limited the request'},
    502: {'model': UiError, 'description': 'Provider request failed'},
    503: {'model': UiError, 'description': 'macOS Keychain unavailable or locked'},
}


_COURSE_CHAT_GET_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid course or chat identifier, or invalid assistant settings'},
    404: {'model': UiError, 'description': 'Course or course chat not found'},
    409: {'model': UiError, 'description': 'Course chat was already linked to a project'},
    500: {'model': UiError, 'description': 'Course chat storage unavailable'},
}

_COURSE_CHAT_MUTATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid course chat request'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
    404: {'model': UiError, 'description': 'Course, project, or course chat not found'},
    409: {'model': UiError, 'description': 'Course chat conflict, retention window active, archived course or project, already linked, scope mismatch, policy restriction, assistant disabled, or budget paused'},
    413: {'model': UiError, 'description': 'Request body too large'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
    500: {'model': UiError, 'description': 'Course chat storage error'},
}

_COURSE_CHAT_SEND_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_COURSE_CHAT_MUTATION_RESPONSES,
    424: {'model': UiError, 'description': 'Configured model unavailable on provider account (no silent substitution)'},
    429: {'model': UiError, 'description': 'Provider rate-limited the request'},
    502: {'model': UiError, 'description': 'Provider request failed'},
    503: {'model': UiError, 'description': 'macOS Keychain unavailable or locked'},
}


async def _parse_chat_json_body(
    request: Request,
    *,
    max_bytes: int = MAX_CHAT_BODY,
    label: str = 'Chat request',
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


def _check_raw_chat_bypass_attempt(parsed: Any, *, is_project: bool = False) -> None:
    if not isinstance(parsed, dict):
        return
    if is_project:
        for forbidden_key in ('off_the_record', 'unrecorded', 'skip_work_record', 'private_mode'):
            if forbidden_key in parsed:
                raise HTTPException(
                    400,
                    'Project chats do not have an off-the-record mode. Use Private chat for unrecorded conversations.',
                )
    raw_decision = parsed.get('outgoing_decision')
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


def _check_raw_partial_link_attempt(parsed: Any) -> None:
    if not isinstance(parsed, dict):
        return
    for key in _PARTIAL_LINK_FORBIDDEN_KEYS:
        if key in parsed:
            raise HTTPException(
                400,
                'Selected turns can never be linked. Linking always attaches the whole chat '
                'with every turn and its original timestamp preserved.',
            )


def _json_error_from_exc(exc: Exception, library: Any) -> JSONResponse:
    payload = error_payload_from_exception(exc, lib=library)
    status_code = int(payload.pop('status_code', 500))
    payload.pop('type', None)
    return JSONResponse(payload, status_code=status_code)


def register_chat_routes(app: Any, library: Any, page: Any) -> None:
    """Register private chat SPA shell and JSON routes before install_ui_routes."""

    def _render_chat_page(
        request: Request,
        view: dict[str, Any],
        *,
        status_code: int = 200,
        message: str = '',
        error: str = '',
    ) -> Any:
        active = view.get('active_chat')
        page_title = (
            f"{active['title']} · Private chat"
            if isinstance(active, dict) and active.get('title')
            else 'Private chat'
        )
        return page(
            request,
            'chat.html',
            status_code=status_code,
            title=page_title,
            nav='chat',
            **view,
            message=message,
            error=error,
        )

    @app.get('/chat', name='chat_page')
    async def chat_page(request: Request) -> Any:
        try:
            view = await run_in_threadpool(chat_workspace_view, library)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return _render_chat_page(request, view)

    @app.get('/chat/{chat_id}', name='chat_detail_page')
    async def chat_detail_page(request: Request, chat_id: str) -> Any:
        try:
            clean_id = validate_chat_id(chat_id)
            view = await run_in_threadpool(chat_workspace_view, library, chat_id=clean_id)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            raise HTTPException(409, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
        return _render_chat_page(request, view)

    @app.get(
        '/api/chat',
        name='api_chat_workspace',
        response_model=ChatWorkspaceResponse,
        responses=deepcopy(_CHAT_GET_RESPONSES),
    )
    async def api_chat_workspace() -> dict[str, Any]:
        """Read-only snapshot of private chats, assistant readiness, levels, and budget meter."""
        try:
            return await run_in_threadpool(chat_workspace_view, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get(
        '/api/chat/{chat_id}',
        name='api_chat_detail',
        response_model=PrivateChatDetail,
        responses=deepcopy(_CHAT_GET_RESPONSES),
    )
    async def api_chat_detail(chat_id: str) -> dict[str, Any]:
        """Read-only fetch of one private chat and its recorded turns."""
        try:
            clean_id = validate_chat_id(chat_id)
            return await run_in_threadpool(get_private_chat, library, clean_id)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/chat',
        name='api_chat_create',
        response_model=PrivateChatDetail,
        openapi_extra=_json_post_openapi(ChatCreateRequest),
        responses=deepcopy(_CHAT_MUTATION_RESPONSES),
    )
    async def api_chat_create(request: Request) -> dict[str, Any]:
        parsed = await _parse_chat_json_body(request, label='Create private chat request')
        try:
            payload = ChatCreateRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid create private chat payload.') from None
        try:
            return await run_in_threadpool(
                create_private_chat,
                library,
                title=payload.title,
                level=payload.level,
            )
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/chat/{chat_id}/rename',
        name='api_chat_rename',
        response_model=PrivateChatDetail,
        openapi_extra=_json_post_openapi(ChatRenameRequest),
        responses=deepcopy(_CHAT_MUTATION_RESPONSES),
    )
    async def api_chat_rename(request: Request, chat_id: str) -> dict[str, Any]:
        parsed = await _parse_chat_json_body(request, label='Rename private chat request')
        try:
            payload = ChatRenameRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Enter a valid title for this private chat.') from None
        try:
            clean_id = validate_chat_id(chat_id)
            return await run_in_threadpool(rename_private_chat, library, clean_id, payload.title)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/chat/{chat_id}/level',
        name='api_chat_level',
        response_model=PrivateChatDetail,
        openapi_extra=_json_post_openapi(ChatLevelRequest),
        responses=deepcopy(_CHAT_MUTATION_RESPONSES),
    )
    async def api_chat_level(request: Request, chat_id: str) -> Any:
        parsed = await _parse_chat_json_body(request, label='Update chat level request')
        try:
            payload = ChatLevelRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Choose Everyday, Careful, or your configured custom model.') from None
        try:
            clean_id = validate_chat_id(chat_id)
            return await run_in_threadpool(set_private_chat_level, library, clean_id, payload.level)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/chat/{chat_id}/delete',
        name='api_chat_delete',
        response_model=ChatDeleteResponse,
        openapi_extra=_json_post_openapi(ChatDeleteRequest),
        responses=deepcopy(_CHAT_MUTATION_RESPONSES),
    )
    async def api_chat_delete(request: Request, chat_id: str) -> Any:
        parsed = await _parse_chat_json_body(request, label='Delete private chat request')
        try:
            payload = ChatDeleteRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Confirm deletion before removing this private chat.') from None
        try:
            clean_id = validate_chat_id(chat_id)
            return await run_in_threadpool(
                delete_private_chat,
                library,
                clean_id,
                confirmed=payload.confirmed,
            )
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/chat/{chat_id}/link',
        name='api_chat_link',
        response_model=ChatLinkResponse,
        openapi_extra=_json_post_openapi(ChatLinkToProjectRequest),
        responses=deepcopy(_CHAT_MUTATION_RESPONSES),
    )
    async def api_chat_link(request: Request, chat_id: str) -> Any:
        """Link a private chat whole to an existing non-archived project (becomes non-deletable)."""
        parsed = await _parse_chat_json_body(request, label='Link private chat request')
        _check_raw_partial_link_attempt(parsed)
        try:
            payload = ChatLinkToProjectRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Choose a valid project to link this chat to.') from None
        try:
            clean_cid = validate_chat_id(chat_id)
            clean_pid = validate_project_id(payload.project_id)
            return await run_in_threadpool(
                link_chat_to_project,
                library,
                clean_cid,
                clean_pid,
                expected_source_kind='private',
                request_id=payload.request_id,
            )
        except (PrivateChatNotFoundError, ProjectNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from None
        except (PrivateChatConflictError, WorkRecordIntegrityError) as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/chat/{chat_id}/start-project',
        name='api_chat_start_project',
        response_model=ChatStartProjectResponse,
        openapi_extra=_json_post_openapi(PrivateChatStartProjectRequest),
        responses=deepcopy(_CHAT_MUTATION_RESPONSES),
    )
    async def api_chat_start_project(request: Request, chat_id: str) -> Any:
        """Start a new project from a private chat, linking the whole chat with original timestamps preserved."""
        parsed = await _parse_chat_json_body(request, label='Start project from private chat request')
        _check_raw_partial_link_attempt(parsed)
        try:
            payload = PrivateChatStartProjectRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Enter a project title and valid options before starting a project.') from None
        try:
            clean_cid = validate_chat_id(chat_id)
            return await run_in_threadpool(
                start_project_from_chat,
                library,
                clean_cid,
                title=payload.title,
                course_id=payload.course_id,
                description=payload.description,
                ai_policy=payload.ai_policy,
                work_record_enabled=payload.work_record_enabled,
                retain_until=payload.retain_until,
                expected_source_kind='private',
                request_id=payload.request_id,
            )
        except (PrivateChatNotFoundError, ProjectNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from None
        except (PrivateChatConflictError, WorkRecordIntegrityError) as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/chat/{chat_id}/cancel',
        name='api_chat_cancel',
        response_model=ChatCancelResponse,
        openapi_extra=_json_post_openapi(ChatCancelRequest),
        responses=deepcopy(_CHAT_MUTATION_RESPONSES),
    )
    async def api_chat_cancel(request: Request, chat_id: str) -> dict[str, Any]:
        parsed = await _parse_chat_json_body(request, label='Cancel chat request')
        try:
            payload = ChatCancelRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Provide a valid request_id to stop.') from None
        try:
            clean_id = validate_chat_id(chat_id)
            return await run_in_threadpool(cancel_chat_request, clean_id, payload.request_id)
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/chat/{chat_id}/messages',
        name='api_chat_send_message',
        response_model=ChatSendResponse,
        openapi_extra=_json_post_openapi(ChatSendRequest),
        responses=deepcopy(_CHAT_SEND_RESPONSES),
    )
    async def api_chat_send_message(request: Request, chat_id: str) -> Any:
        """Send one private chat message (all-at-once default reply mode)."""
        parsed = await _parse_chat_json_body(request, label='Chat message request')
        _check_raw_chat_bypass_attempt(parsed)
        try:
            payload = ChatSendRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid chat message request payload.') from None
        try:
            clean_id = validate_chat_id(chat_id)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None
        cancel_evt = threading.Event()
        done_flag = False

        async def _watch_disconnect() -> None:
            while not done_flag:
                if await request.is_disconnected():
                    cancel_evt.set()
                    return
                await asyncio.sleep(0.05)

        watcher = asyncio.create_task(_watch_disconnect())
        try:
            return await run_in_threadpool(
                send_private_chat_message,
                library,
                clean_id,
                payload.message,
                level=payload.level,
                outgoing_decision=payload.outgoing_decision,
                match_decisions=payload.match_decisions,
                request_id=payload.request_id,
                cancel_event=cancel_evt,
            )
        except (
            AssistantBudgetExceededError,
            AssistantBudgetRequiredError,
            AssistantDisabledError,
            PaidRequestsDisabledError,
            KeychainError,
            OutgoingCheckPermissionError,
            OutgoingCheckBypassProhibitedError,
            OutgoingCheckError,
            PolicyStateError,
            ProviderError,
            PrivateChatNotFoundError,
            PrivateChatConflictError,
            PrivateChatStorageError,
            PrivateChatError,
            ValueError,
        ) as exc:
            return _json_error_from_exc(exc, library)
        finally:
            done_flag = True
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass

    @app.post(
        '/api/chat/{chat_id}/messages/stream',
        name='api_chat_send_message_stream',
        openapi_extra=_json_post_openapi(ChatSendRequest),
        responses={
            200: {
                'content': {'application/x-ndjson': {'schema': {'type': 'string'}}},
                'description': 'Newline-delimited JSON events for streaming private chat replies',
            },
            **deepcopy(_CHAT_SEND_RESPONSES),
        },
    )
    async def api_chat_send_message_stream(request: Request, chat_id: str) -> Any:
        """Send one private chat message with opt-in NDJSON streaming delivery."""
        parsed = await _parse_chat_json_body(request, label='Streaming chat message request')
        _check_raw_chat_bypass_attempt(parsed)
        try:
            payload = ChatSendRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid chat message request payload.') from None
        try:
            clean_id = validate_chat_id(chat_id)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None

        cancel_evt = threading.Event()
        loop = asyncio.get_running_loop()
        event_q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        def _enqueue(kind: str, item: Any) -> None:
            try:
                loop.call_soon_threadsafe(event_q.put_nowait, (kind, item))
            except RuntimeError:
                cancel_evt.set()

        def _producer() -> None:
            try:
                for ev in stream_private_chat_message(
                    library,
                    clean_id,
                    payload.message,
                    level=payload.level,
                    outgoing_decision=payload.outgoing_decision,
                    match_decisions=payload.match_decisions,
                    stream=True,
                    request_id=payload.request_id,
                    cancel_event=cancel_evt,
                ):
                    _enqueue('event', ev)
            except Exception as exc:
                err_ev = error_payload_from_exception(exc, lib=library)
                _enqueue('event', err_ev)
            finally:
                _enqueue('end', None)

        producer_ctx = contextvars.copy_context()
        worker = threading.Thread(target=producer_ctx.run, args=(_producer,), daemon=True)
        worker.start()

        async def _ndjson_stream():
            finished_cleanly = False
            try:
                while True:
                    kind, item = await event_q.get()
                    if kind == 'end':
                        finished_cleanly = True
                        break
                    yield (json.dumps(item, ensure_ascii=False) + '\n').encode('utf-8')
            finally:
                if not finished_cleanly:
                    cancel_evt.set()

        return StreamingResponse(
            _ndjson_stream(),
            media_type='application/x-ndjson',
            headers={'X-Accel-Buffering': 'no'},
        )

    @app.post(
        '/api/chat/{chat_id}/continue',
        name='api_chat_continue',
        response_model=ChatSendResponse,
        openapi_extra=_json_post_openapi(ChatContinueRequest),
        responses=deepcopy(_CHAT_SEND_RESPONSES),
    )
    async def api_chat_continue(request: Request, chat_id: str) -> Any:
        """Continue, answer with gathered sources, or stop a paused private chat tool-step loop."""
        parsed = await _parse_chat_json_body(request, label='Continue private chat request')
        try:
            payload = ChatContinueRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid continue chat request payload.') from None
        try:
            clean_id = validate_chat_id(chat_id)
            clean_cont_id = validate_continuation_id(payload.continuation_id)
            clean_action = validate_continue_action(payload.action)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None
        cancel_evt = threading.Event()
        done_flag = False

        async def _watch_disconnect() -> None:
            while not done_flag:
                if await request.is_disconnected():
                    cancel_evt.set()
                    return
                await asyncio.sleep(0.05)

        watcher = asyncio.create_task(_watch_disconnect())
        try:
            return await run_in_threadpool(
                continue_private_chat,
                library,
                clean_id,
                clean_cont_id,
                action=clean_action,
                request_id=payload.request_id,
                cancel_event=cancel_evt,
            )
        except (
            AssistantBudgetExceededError,
            AssistantBudgetRequiredError,
            AssistantDisabledError,
            PaidRequestsDisabledError,
            KeychainError,
            OutgoingCheckPermissionError,
            OutgoingCheckBypassProhibitedError,
            OutgoingCheckError,
            PolicyStateError,
            ProviderError,
            PrivateChatNotFoundError,
            PrivateChatConflictError,
            PrivateChatStorageError,
            PrivateChatError,
            ValueError,
        ) as exc:
            return _json_error_from_exc(exc, library)
        finally:
            done_flag = True
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass

    @app.post(
        '/api/chat/{chat_id}/continue/stream',
        name='api_chat_continue_stream',
        openapi_extra=_json_post_openapi(ChatContinueRequest),
        responses={
            200: {
                'content': {'application/x-ndjson': {'schema': {'type': 'string'}}},
                'description': 'Newline-delimited JSON events while continuing a paused private chat',
            },
            **deepcopy(_CHAT_SEND_RESPONSES),
        },
    )
    async def api_chat_continue_stream(request: Request, chat_id: str) -> Any:
        """Continue, finish-now, or stop a paused private chat with NDJSON step/reply updates."""
        parsed = await _parse_chat_json_body(request, label='Streaming continue private chat request')
        try:
            payload = ChatContinueRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid continue chat request payload.') from None
        try:
            clean_id = validate_chat_id(chat_id)
            clean_cont_id = validate_continuation_id(payload.continuation_id)
            clean_action = validate_continue_action(payload.action)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None

        cancel_evt = threading.Event()
        loop = asyncio.get_running_loop()
        event_q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        def _enqueue(kind: str, item: Any) -> None:
            try:
                loop.call_soon_threadsafe(event_q.put_nowait, (kind, item))
            except RuntimeError:
                cancel_evt.set()

        def _producer() -> None:
            try:
                for ev in stream_continue_private_chat(
                    library,
                    clean_id,
                    clean_cont_id,
                    action=clean_action,
                    stream=True,
                    request_id=payload.request_id,
                    cancel_event=cancel_evt,
                ):
                    _enqueue('event', ev)
            except Exception as exc:
                err_ev = error_payload_from_exception(exc, lib=library)
                _enqueue('event', err_ev)
            finally:
                _enqueue('end', None)

        producer_ctx = contextvars.copy_context()
        worker = threading.Thread(target=producer_ctx.run, args=(_producer,), daemon=True)
        worker.start()

        async def _ndjson_stream():
            finished_cleanly = False
            try:
                while True:
                    kind, item = await event_q.get()
                    if kind == 'end':
                        finished_cleanly = True
                        break
                    yield (json.dumps(item, ensure_ascii=False) + '\n').encode('utf-8')
            finally:
                if not finished_cleanly:
                    cancel_evt.set()

        return StreamingResponse(
            _ndjson_stream(),
            media_type='application/x-ndjson',
            headers={'X-Accel-Buffering': 'no'},
        )

    # ------------------------------------------------------------------
    # Project chats (live-recorded when project work record is enabled)
    # ------------------------------------------------------------------

    def _render_project_chat_page(
        request: Request,
        view: dict[str, Any],
        *,
        status_code: int = 200,
        message: str = '',
        error: str = '',
    ) -> Any:
        project_info = view.get('project') if isinstance(view.get('project'), dict) else {}
        project_title = str(project_info.get('title') or 'Project')
        active = view.get('active_chat')
        page_title = (
            f"{active['title']} · {project_title} · Project chat"
            if isinstance(active, dict) and active.get('title')
            else f'{project_title} · Project chats'
        )
        return page(
            request,
            'project_chat.html',
            status_code=status_code,
            title=page_title,
            nav='projects',
            **view,
            message=message,
            error=error,
        )

    @app.get('/projects/{project_id}/chat', name='project_chat_page')
    async def project_chat_page(request: Request, project_id: str) -> Any:
        try:
            clean_pid = validate_project_id(project_id)
            view = await run_in_threadpool(project_chat_workspace_view, library, clean_pid)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
        return _render_project_chat_page(request, view)

    @app.get('/projects/{project_id}/chat/{chat_id}', name='project_chat_detail_page')
    async def project_chat_detail_page(request: Request, project_id: str, chat_id: str) -> Any:
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
            view = await run_in_threadpool(
                project_chat_workspace_view,
                library,
                clean_pid,
                chat_id=clean_cid,
            )
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
        return _render_project_chat_page(request, view)

    @app.get(
        '/api/projects/{project_id}/chats',
        name='api_project_chat_workspace',
        response_model=ProjectChatWorkspaceResponse,
        responses=deepcopy(_PROJECT_CHAT_GET_RESPONSES),
    )
    async def api_project_chat_workspace(project_id: str) -> dict[str, Any]:
        """Read-only snapshot of one project's chats, work-record status, assistant readiness, and budget meter."""
        try:
            clean_pid = validate_project_id(project_id)
            return await run_in_threadpool(project_chat_workspace_view, library, clean_pid)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get(
        '/api/projects/{project_id}/chats/{chat_id}',
        name='api_project_chat_detail',
        response_model=ProjectChatDetail,
        responses=deepcopy(_PROJECT_CHAT_GET_RESPONSES),
    )
    async def api_project_chat_detail(project_id: str, chat_id: str) -> dict[str, Any]:
        """Read-only fetch of one project chat with latest path and all recorded branch turns."""
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
            return await run_in_threadpool(get_project_chat, library, clean_pid, clean_cid)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/chats',
        name='api_project_chat_create',
        response_model=ProjectChatDetail,
        openapi_extra=_json_post_openapi(ChatCreateRequest),
        responses=deepcopy(_PROJECT_CHAT_MUTATION_RESPONSES),
    )
    async def api_project_chat_create(request: Request, project_id: str) -> dict[str, Any]:
        parsed = await _parse_chat_json_body(request, label='Create project chat request')
        _check_raw_chat_bypass_attempt(parsed, is_project=True)
        try:
            payload = ChatCreateRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid create project chat payload.') from None
        try:
            clean_pid = validate_project_id(project_id)
            return await run_in_threadpool(
                create_project_chat,
                library,
                clean_pid,
                title=payload.title,
                level=payload.level,
            )
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            raise HTTPException(409, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/chats/{chat_id}/rename',
        name='api_project_chat_rename',
        response_model=ProjectChatDetail,
        openapi_extra=_json_post_openapi(ChatRenameRequest),
        responses=deepcopy(_PROJECT_CHAT_MUTATION_RESPONSES),
    )
    async def api_project_chat_rename(request: Request, project_id: str, chat_id: str) -> dict[str, Any]:
        parsed = await _parse_chat_json_body(request, label='Rename project chat request')
        try:
            payload = ChatRenameRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Enter a valid title for this project chat.') from None
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
            return await run_in_threadpool(rename_project_chat, library, clean_pid, clean_cid, payload.title)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            raise HTTPException(409, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/chats/{chat_id}/level',
        name='api_project_chat_level',
        response_model=ProjectChatDetail,
        openapi_extra=_json_post_openapi(ChatLevelRequest),
        responses=deepcopy(_PROJECT_CHAT_MUTATION_RESPONSES),
    )
    async def api_project_chat_level(request: Request, project_id: str, chat_id: str) -> dict[str, Any]:
        parsed = await _parse_chat_json_body(request, label='Update project chat level request')
        try:
            payload = ChatLevelRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Choose Everyday, Careful, or your configured custom model.') from None
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
            return await run_in_threadpool(set_project_chat_level, library, clean_pid, clean_cid, payload.level)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            raise HTTPException(409, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/chats/{chat_id}/delete',
        name='api_project_chat_delete',
        response_model=ChatDeleteResponse,
        openapi_extra=_json_post_openapi(ChatDeleteRequest),
        responses=deepcopy(_PROJECT_CHAT_MUTATION_RESPONSES),
    )
    async def api_project_chat_delete(request: Request, project_id: str, chat_id: str) -> dict[str, Any]:
        parsed = await _parse_chat_json_body(request, label='Delete project chat request')
        try:
            payload = ChatDeleteRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Confirm deletion before removing this project chat.') from None
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
            return await run_in_threadpool(
                delete_project_chat,
                library,
                clean_pid,
                clean_cid,
                confirmed=payload.confirmed,
            )
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            raise HTTPException(409, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/chats/{chat_id}/cancel',
        name='api_project_chat_cancel',
        response_model=ChatCancelResponse,
        openapi_extra=_json_post_openapi(ChatCancelRequest),
        responses=deepcopy(_PROJECT_CHAT_MUTATION_RESPONSES),
    )
    async def api_project_chat_cancel(request: Request, project_id: str, chat_id: str) -> dict[str, Any]:
        parsed = await _parse_chat_json_body(request, label='Cancel project chat request')
        try:
            payload = ChatCancelRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Provide a valid request_id to stop.') from None
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
            return await run_in_threadpool(
                cancel_chat_request,
                clean_cid,
                payload.request_id,
                project_id=clean_pid,
            )
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/projects/{project_id}/chats/{chat_id}/messages',
        name='api_project_chat_send_message',
        response_model=ProjectChatSendResponse,
        openapi_extra=_json_post_openapi(ProjectChatSendRequest),
        responses=deepcopy(_PROJECT_CHAT_SEND_RESPONSES),
    )
    async def api_project_chat_send_message(request: Request, project_id: str, chat_id: str) -> Any:
        """Send or edit-and-resend a project chat prompt (all-at-once default reply mode)."""
        parsed = await _parse_chat_json_body(request, label='Project chat message request')
        _check_raw_chat_bypass_attempt(parsed, is_project=True)
        try:
            payload = ProjectChatSendRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid project chat message request payload.') from None
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None
        cancel_evt = threading.Event()
        done_flag = False

        async def _watch_disconnect() -> None:
            while not done_flag:
                if await request.is_disconnected():
                    cancel_evt.set()
                    return
                await asyncio.sleep(0.05)

        watcher = asyncio.create_task(_watch_disconnect())
        try:
            return await run_in_threadpool(
                send_project_chat_message,
                library,
                clean_pid,
                clean_cid,
                payload.message,
                level=payload.level,
                parent_turn_id=payload.parent_turn_id,
                replaces_turn_id=payload.replaces_turn_id,
                outgoing_decision=payload.outgoing_decision,
                match_decisions=payload.match_decisions,
                request_id=payload.request_id,
                cancel_event=cancel_evt,
            )
        except (
            AssistantBudgetExceededError,
            AssistantBudgetRequiredError,
            AssistantDisabledError,
            PaidRequestsDisabledError,
            KeychainError,
            OutgoingCheckPermissionError,
            OutgoingCheckBypassProhibitedError,
            OutgoingCheckError,
            PolicyStateError,
            ProviderError,
            WorkRecordIntegrityError,
            PrivateChatNotFoundError,
            PrivateChatConflictError,
            PrivateChatStorageError,
            PrivateChatError,
            ValueError,
        ) as exc:
            return _json_error_from_exc(exc, library)
        finally:
            done_flag = True
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass

    @app.post(
        '/api/projects/{project_id}/chats/{chat_id}/messages/stream',
        name='api_project_chat_send_message_stream',
        openapi_extra=_json_post_openapi(ProjectChatSendRequest),
        responses={
            200: {
                'content': {'application/x-ndjson': {'schema': {'type': 'string'}}},
                'description': 'Newline-delimited JSON events for streaming project chat replies',
            },
            **deepcopy(_PROJECT_CHAT_SEND_RESPONSES),
        },
    )
    async def api_project_chat_send_message_stream(request: Request, project_id: str, chat_id: str) -> Any:
        """Send or edit-and-resend a project chat prompt with opt-in NDJSON streaming delivery."""
        parsed = await _parse_chat_json_body(request, label='Streaming project chat message request')
        _check_raw_chat_bypass_attempt(parsed, is_project=True)
        try:
            payload = ProjectChatSendRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid project chat message request payload.') from None
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None

        cancel_evt = threading.Event()
        loop = asyncio.get_running_loop()
        event_q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        def _enqueue(kind: str, item: Any) -> None:
            try:
                loop.call_soon_threadsafe(event_q.put_nowait, (kind, item))
            except RuntimeError:
                cancel_evt.set()

        def _producer() -> None:
            try:
                for ev in stream_project_chat_message(
                    library,
                    clean_pid,
                    clean_cid,
                    payload.message,
                    level=payload.level,
                    parent_turn_id=payload.parent_turn_id,
                    replaces_turn_id=payload.replaces_turn_id,
                    outgoing_decision=payload.outgoing_decision,
                    match_decisions=payload.match_decisions,
                    stream=True,
                    request_id=payload.request_id,
                    cancel_event=cancel_evt,
                ):
                    _enqueue('event', ev)
            except Exception as exc:
                err_ev = error_payload_from_exception(exc, lib=library)
                _enqueue('event', err_ev)
            finally:
                _enqueue('end', None)

        producer_ctx = contextvars.copy_context()
        worker = threading.Thread(target=producer_ctx.run, args=(_producer,), daemon=True)
        worker.start()

        async def _ndjson_stream():
            finished_cleanly = False
            try:
                while True:
                    kind, item = await event_q.get()
                    if kind == 'end':
                        finished_cleanly = True
                        break
                    yield (json.dumps(item, ensure_ascii=False) + '\n').encode('utf-8')
            finally:
                if not finished_cleanly:
                    cancel_evt.set()

        return StreamingResponse(
            _ndjson_stream(),
            media_type='application/x-ndjson',
            headers={'X-Accel-Buffering': 'no'},
        )

    @app.post(
        '/api/projects/{project_id}/chats/{chat_id}/regenerate',
        name='api_project_chat_regenerate',
        response_model=ProjectChatSendResponse,
        openapi_extra=_json_post_openapi(ProjectChatRegenerateRequest),
        responses=deepcopy(_PROJECT_CHAT_SEND_RESPONSES),
    )
    async def api_project_chat_regenerate(request: Request, project_id: str, chat_id: str) -> Any:
        """Regenerate an assistant reply (or retry an unanswered prompt) all-at-once, preserving prior branches."""
        parsed = await _parse_chat_json_body(request, label='Regenerate project chat reply request')
        _check_raw_chat_bypass_attempt(parsed, is_project=True)
        try:
            payload = ProjectChatRegenerateRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid regenerate project chat request payload.') from None
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None
        cancel_evt = threading.Event()
        done_flag = False

        async def _watch_disconnect() -> None:
            while not done_flag:
                if await request.is_disconnected():
                    cancel_evt.set()
                    return
                await asyncio.sleep(0.05)

        watcher = asyncio.create_task(_watch_disconnect())
        try:
            return await run_in_threadpool(
                regenerate_project_chat_reply,
                library,
                clean_pid,
                clean_cid,
                payload.turn_id,
                level=payload.level,
                outgoing_decision=payload.outgoing_decision,
                match_decisions=payload.match_decisions,
                request_id=payload.request_id,
                cancel_event=cancel_evt,
            )
        except (
            AssistantBudgetExceededError,
            AssistantBudgetRequiredError,
            AssistantDisabledError,
            PaidRequestsDisabledError,
            KeychainError,
            OutgoingCheckPermissionError,
            OutgoingCheckBypassProhibitedError,
            OutgoingCheckError,
            PolicyStateError,
            ProviderError,
            WorkRecordIntegrityError,
            PrivateChatNotFoundError,
            PrivateChatConflictError,
            PrivateChatStorageError,
            PrivateChatError,
            ValueError,
        ) as exc:
            return _json_error_from_exc(exc, library)
        finally:
            done_flag = True
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass

    @app.post(
        '/api/projects/{project_id}/chats/{chat_id}/regenerate/stream',
        name='api_project_chat_regenerate_stream',
        openapi_extra=_json_post_openapi(ProjectChatRegenerateRequest),
        responses={
            200: {
                'content': {'application/x-ndjson': {'schema': {'type': 'string'}}},
                'description': 'Newline-delimited JSON events for streaming project chat regeneration',
            },
            **deepcopy(_PROJECT_CHAT_SEND_RESPONSES),
        },
    )
    async def api_project_chat_regenerate_stream(request: Request, project_id: str, chat_id: str) -> Any:
        """Regenerate an assistant reply with opt-in NDJSON streaming delivery, preserving prior branches."""
        parsed = await _parse_chat_json_body(request, label='Streaming regenerate project chat request')
        _check_raw_chat_bypass_attempt(parsed, is_project=True)
        try:
            payload = ProjectChatRegenerateRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid regenerate project chat request payload.') from None
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None

        cancel_evt = threading.Event()
        loop = asyncio.get_running_loop()
        event_q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        def _enqueue(kind: str, item: Any) -> None:
            try:
                loop.call_soon_threadsafe(event_q.put_nowait, (kind, item))
            except RuntimeError:
                cancel_evt.set()

        def _producer() -> None:
            try:
                for ev in stream_project_chat_regenerate(
                    library,
                    clean_pid,
                    clean_cid,
                    payload.turn_id,
                    level=payload.level,
                    outgoing_decision=payload.outgoing_decision,
                    match_decisions=payload.match_decisions,
                    stream=True,
                    request_id=payload.request_id,
                    cancel_event=cancel_evt,
                ):
                    _enqueue('event', ev)
            except Exception as exc:
                err_ev = error_payload_from_exception(exc, lib=library)
                _enqueue('event', err_ev)
            finally:
                _enqueue('end', None)

        producer_ctx = contextvars.copy_context()
        worker = threading.Thread(target=producer_ctx.run, args=(_producer,), daemon=True)
        worker.start()

        async def _ndjson_stream():
            finished_cleanly = False
            try:
                while True:
                    kind, item = await event_q.get()
                    if kind == 'end':
                        finished_cleanly = True
                        break
                    yield (json.dumps(item, ensure_ascii=False) + '\n').encode('utf-8')
            finally:
                if not finished_cleanly:
                    cancel_evt.set()

        return StreamingResponse(
            _ndjson_stream(),
            media_type='application/x-ndjson',
            headers={'X-Accel-Buffering': 'no'},
        )

    @app.post(
        '/api/projects/{project_id}/chats/{chat_id}/continue',
        name='api_project_chat_continue',
        response_model=ProjectChatSendResponse,
        openapi_extra=_json_post_openapi(ChatContinueRequest),
        responses=deepcopy(_PROJECT_CHAT_SEND_RESPONSES),
    )
    async def api_project_chat_continue(request: Request, project_id: str, chat_id: str) -> Any:
        """Continue, answer with gathered sources, or stop a paused project chat tool-step loop."""
        parsed = await _parse_chat_json_body(request, label='Continue project chat request')
        try:
            payload = ChatContinueRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid continue project chat request payload.') from None
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
            clean_cont_id = validate_continuation_id(payload.continuation_id)
            clean_action = validate_continue_action(payload.action)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None
        cancel_evt = threading.Event()
        done_flag = False

        async def _watch_disconnect() -> None:
            while not done_flag:
                if await request.is_disconnected():
                    cancel_evt.set()
                    return
                await asyncio.sleep(0.05)

        watcher = asyncio.create_task(_watch_disconnect())
        try:
            return await run_in_threadpool(
                continue_project_chat,
                library,
                clean_pid,
                clean_cid,
                clean_cont_id,
                action=clean_action,
                request_id=payload.request_id,
                cancel_event=cancel_evt,
            )
        except (
            AssistantBudgetExceededError,
            AssistantBudgetRequiredError,
            AssistantDisabledError,
            PaidRequestsDisabledError,
            KeychainError,
            OutgoingCheckPermissionError,
            OutgoingCheckBypassProhibitedError,
            OutgoingCheckError,
            PolicyStateError,
            ProviderError,
            WorkRecordIntegrityError,
            PrivateChatNotFoundError,
            PrivateChatConflictError,
            PrivateChatStorageError,
            PrivateChatError,
            ValueError,
        ) as exc:
            return _json_error_from_exc(exc, library)
        finally:
            done_flag = True
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass

    @app.post(
        '/api/projects/{project_id}/chats/{chat_id}/continue/stream',
        name='api_project_chat_continue_stream',
        openapi_extra=_json_post_openapi(ChatContinueRequest),
        responses={
            200: {
                'content': {'application/x-ndjson': {'schema': {'type': 'string'}}},
                'description': 'Newline-delimited JSON events while continuing a paused project chat',
            },
            **deepcopy(_PROJECT_CHAT_SEND_RESPONSES),
        },
    )
    async def api_project_chat_continue_stream(request: Request, project_id: str, chat_id: str) -> Any:
        """Continue, finish-now, or stop a paused project chat with NDJSON step/reply updates."""
        parsed = await _parse_chat_json_body(request, label='Streaming continue project chat request')
        try:
            payload = ChatContinueRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid continue project chat request payload.') from None
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
            clean_cont_id = validate_continuation_id(payload.continuation_id)
            clean_action = validate_continue_action(payload.action)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None

        cancel_evt = threading.Event()
        loop = asyncio.get_running_loop()
        event_q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        def _enqueue(kind: str, item: Any) -> None:
            try:
                loop.call_soon_threadsafe(event_q.put_nowait, (kind, item))
            except RuntimeError:
                cancel_evt.set()

        def _producer() -> None:
            try:
                for ev in stream_continue_project_chat(
                    library,
                    clean_pid,
                    clean_cid,
                    clean_cont_id,
                    action=clean_action,
                    stream=True,
                    request_id=payload.request_id,
                    cancel_event=cancel_evt,
                ):
                    _enqueue('event', ev)
            except Exception as exc:
                err_ev = error_payload_from_exception(exc, lib=library)
                _enqueue('event', err_ev)
            finally:
                _enqueue('end', None)

        producer_ctx = contextvars.copy_context()
        worker = threading.Thread(target=producer_ctx.run, args=(_producer,), daemon=True)
        worker.start()

        async def _ndjson_stream():
            finished_cleanly = False
            try:
                while True:
                    kind, item = await event_q.get()
                    if kind == 'end':
                        finished_cleanly = True
                        break
                    yield (json.dumps(item, ensure_ascii=False) + '\n').encode('utf-8')
            finally:
                if not finished_cleanly:
                    cancel_evt.set()

        return StreamingResponse(
            _ndjson_stream(),
            media_type='application/x-ndjson',
            headers={'X-Accel-Buffering': 'no'},
        )

    @app.post(
        '/api/chat/{chat_id}/suggestions/{suggestion_id}/confirm',
        name='api_chat_suggestion_confirm',
        response_model=PrivateChatSuggestionDecisionResponse,
        openapi_extra=_json_post_openapi(ChatSuggestionConfirmRequest),
        responses=deepcopy(_CHAT_MUTATION_RESPONSES),
    )
    async def api_chat_suggestion_confirm(request: Request, chat_id: str, suggestion_id: str) -> Any:
        """Confirm one assistant-suggested selection in a private chat as the author's Selection."""
        parsed = await _parse_chat_json_body(request, max_bytes=16 * 1024, label='Confirm suggested selection request')
        try:
            ChatSuggestionConfirmRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid confirm suggested selection payload.') from None
        try:
            clean_cid = validate_chat_id(chat_id)
            clean_sid = validate_suggestion_id(suggestion_id)
            result = await run_in_threadpool(
                confirm_chat_selection_suggestion,
                library,
                clean_cid,
                clean_sid,
            )
        except (
            PrivateChatNotFoundError,
            PrivateChatConflictError,
            PrivateChatStorageError,
            PrivateChatError,
            PolicyConfigurationError,
            WorkRecordIntegrityError,
            ValueError,
        ) as exc:
            return _json_error_from_exc(exc, library)
        return JSONResponse(result)

    @app.post(
        '/api/chat/{chat_id}/suggestions/{suggestion_id}/dismiss',
        name='api_chat_suggestion_dismiss',
        response_model=PrivateChatSuggestionDecisionResponse,
        openapi_extra=_json_post_openapi(ChatSuggestionDismissRequest),
        responses=deepcopy(_CHAT_MUTATION_RESPONSES),
    )
    async def api_chat_suggestion_dismiss(request: Request, chat_id: str, suggestion_id: str) -> Any:
        """Dismiss one assistant-suggested selection in a private chat without creating a Selection."""
        parsed = await _parse_chat_json_body(request, max_bytes=16 * 1024, label='Dismiss suggested selection request')
        try:
            payload = ChatSuggestionDismissRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid dismiss suggested selection payload.') from None
        try:
            clean_cid = validate_chat_id(chat_id)
            clean_sid = validate_suggestion_id(suggestion_id)
            result = await run_in_threadpool(
                dismiss_chat_selection_suggestion,
                library,
                clean_cid,
                clean_sid,
                reason=payload.reason,
            )
        except (
            PrivateChatNotFoundError,
            PrivateChatConflictError,
            PrivateChatStorageError,
            PrivateChatError,
            PolicyConfigurationError,
            WorkRecordIntegrityError,
            ValueError,
        ) as exc:
            return _json_error_from_exc(exc, library)
        return JSONResponse(result)

    @app.post(
        '/api/projects/{project_id}/chats/{chat_id}/suggestions/{suggestion_id}/confirm',
        name='api_project_chat_suggestion_confirm',
        response_model=ProjectChatSuggestionDecisionResponse,
        openapi_extra=_json_post_openapi(ChatSuggestionConfirmRequest),
        responses=deepcopy(_PROJECT_CHAT_MUTATION_RESPONSES),
    )
    async def api_project_chat_suggestion_confirm(
        request: Request,
        project_id: str,
        chat_id: str,
        suggestion_id: str,
    ) -> Any:
        """Confirm one assistant-suggested selection in a project chat as the author's Selection."""
        parsed = await _parse_chat_json_body(request, max_bytes=16 * 1024, label='Confirm suggested selection request')
        try:
            ChatSuggestionConfirmRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid confirm suggested selection payload.') from None
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
            clean_sid = validate_suggestion_id(suggestion_id)
            result = await run_in_threadpool(
                confirm_project_chat_selection_suggestion,
                library,
                clean_pid,
                clean_cid,
                clean_sid,
            )
        except (
            PrivateChatNotFoundError,
            PrivateChatConflictError,
            PrivateChatStorageError,
            PrivateChatError,
            PolicyConfigurationError,
            WorkRecordIntegrityError,
            KeyError,
            ValueError,
        ) as exc:
            return _json_error_from_exc(exc, library)
        return JSONResponse(result)

    @app.post(
        '/api/projects/{project_id}/chats/{chat_id}/suggestions/{suggestion_id}/dismiss',
        name='api_project_chat_suggestion_dismiss',
        response_model=ProjectChatSuggestionDecisionResponse,
        openapi_extra=_json_post_openapi(ChatSuggestionDismissRequest),
        responses=deepcopy(_PROJECT_CHAT_MUTATION_RESPONSES),
    )
    async def api_project_chat_suggestion_dismiss(
        request: Request,
        project_id: str,
        chat_id: str,
        suggestion_id: str,
    ) -> Any:
        """Dismiss one assistant-suggested selection in a project chat (recorded in project work record)."""
        parsed = await _parse_chat_json_body(request, max_bytes=16 * 1024, label='Dismiss suggested selection request')
        try:
            payload = ChatSuggestionDismissRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid dismiss suggested selection payload.') from None
        try:
            clean_pid = validate_project_id(project_id)
            clean_cid = validate_chat_id(chat_id)
            clean_sid = validate_suggestion_id(suggestion_id)
            result = await run_in_threadpool(
                dismiss_project_chat_selection_suggestion,
                library,
                clean_pid,
                clean_cid,
                clean_sid,
                reason=payload.reason,
            )
        except (
            PrivateChatNotFoundError,
            PrivateChatConflictError,
            PrivateChatStorageError,
            PrivateChatError,
            PolicyConfigurationError,
            WorkRecordIntegrityError,
            KeyError,
            ValueError,
        ) as exc:
            return _json_error_from_exc(exc, library)
        return JSONResponse(result)

    # ------------------------------------------------------------------
    # Course chats (course-scoped, governed by course policy & retention,
    # linkable whole into projects in the same course)
    # ------------------------------------------------------------------

    def _render_course_chat_page(
        request: Request,
        view: dict[str, Any],
        *,
        status_code: int = 200,
        message: str = '',
        error: str = '',
    ) -> Any:
        crs_title = str((view.get('course') or {}).get('title') or 'Course')
        active = view.get('active_chat')
        page_title = (
            f"{active['title']} · {crs_title} chat"
            if isinstance(active, dict) and active.get('title')
            else f'{crs_title} · Course chats'
        )
        return page(
            request,
            'course_chat.html',
            status_code=status_code,
            title=page_title,
            nav='projects',
            **view,
            message=message,
            error=error,
        )

    @app.get('/courses/{course_id}/chat', name='course_chat_page')
    async def course_chat_page(request: Request, course_id: str) -> Any:
        try:
            clean_course_id = validate_course_id(course_id)
            view = await run_in_threadpool(course_chat_workspace_view, library, clean_course_id)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
        return _render_course_chat_page(request, view)

    @app.get('/courses/{course_id}/chat/{chat_id}', name='course_chat_detail_page')
    async def course_chat_detail_page(request: Request, course_id: str, chat_id: str) -> Any:
        try:
            clean_course_id = validate_course_id(course_id)
            clean_chat_id = validate_chat_id(chat_id)
            view = await run_in_threadpool(
                course_chat_workspace_view,
                library,
                clean_course_id,
                chat_id=clean_chat_id,
            )
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            raise HTTPException(409, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
        return _render_course_chat_page(request, view)

    @app.get(
        '/api/courses/{course_id}/chats',
        name='api_course_chat_workspace',
        response_model=CourseChatWorkspaceResponse,
        responses=deepcopy(_COURSE_CHAT_GET_RESPONSES),
    )
    async def api_course_chat_workspace(course_id: str) -> dict[str, Any]:
        """Read-only snapshot of one course's chats, policy, retention window, assistant readiness, and budget meter."""
        try:
            clean_course_id = validate_course_id(course_id)
            return await run_in_threadpool(course_chat_workspace_view, library, clean_course_id)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get(
        '/api/courses/{course_id}/chats/{chat_id}',
        name='api_course_chat_detail',
        response_model=CourseChatDetail,
        responses=deepcopy(_COURSE_CHAT_GET_RESPONSES),
    )
    async def api_course_chat_detail(course_id: str, chat_id: str) -> Any:
        """Read-only fetch of one unlinked course chat with latest path and complete branch turns."""
        try:
            clean_course_id = validate_course_id(course_id)
            clean_chat_id = validate_chat_id(chat_id)
            return await run_in_threadpool(get_course_chat, library, clean_course_id, clean_chat_id)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/courses/{course_id}/chats',
        name='api_course_chat_create',
        response_model=CourseChatDetail,
        openapi_extra=_json_post_openapi(ChatCreateRequest),
        responses=deepcopy(_COURSE_CHAT_MUTATION_RESPONSES),
    )
    async def api_course_chat_create(request: Request, course_id: str) -> Any:
        parsed = await _parse_chat_json_body(request, label='Create course chat request')
        try:
            payload = ChatCreateRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid create course chat payload.') from None
        try:
            clean_course_id = validate_course_id(course_id)
            return await run_in_threadpool(
                create_course_chat,
                library,
                clean_course_id,
                title=payload.title,
                level=payload.level,
            )
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/courses/{course_id}/chats/{chat_id}/rename',
        name='api_course_chat_rename',
        response_model=CourseChatDetail,
        openapi_extra=_json_post_openapi(ChatRenameRequest),
        responses=deepcopy(_COURSE_CHAT_MUTATION_RESPONSES),
    )
    async def api_course_chat_rename(request: Request, course_id: str, chat_id: str) -> Any:
        parsed = await _parse_chat_json_body(request, label='Rename course chat request')
        try:
            payload = ChatRenameRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Enter a valid title for this course chat.') from None
        try:
            clean_course_id = validate_course_id(course_id)
            clean_chat_id = validate_chat_id(chat_id)
            return await run_in_threadpool(
                rename_course_chat,
                library,
                clean_course_id,
                clean_chat_id,
                payload.title,
            )
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/courses/{course_id}/chats/{chat_id}/level',
        name='api_course_chat_level',
        response_model=CourseChatDetail,
        openapi_extra=_json_post_openapi(ChatLevelRequest),
        responses=deepcopy(_COURSE_CHAT_MUTATION_RESPONSES),
    )
    async def api_course_chat_level(request: Request, course_id: str, chat_id: str) -> Any:
        parsed = await _parse_chat_json_body(request, label='Update course chat level request')
        try:
            payload = ChatLevelRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Choose Everyday, Careful, or your configured custom model.') from None
        try:
            clean_course_id = validate_course_id(course_id)
            clean_chat_id = validate_chat_id(chat_id)
            return await run_in_threadpool(
                set_course_chat_level,
                library,
                clean_course_id,
                clean_chat_id,
                payload.level,
            )
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/courses/{course_id}/chats/{chat_id}/delete',
        name='api_course_chat_delete',
        response_model=ChatDeleteResponse,
        openapi_extra=_json_post_openapi(ChatDeleteRequest),
        responses=deepcopy(_COURSE_CHAT_MUTATION_RESPONSES),
    )
    async def api_course_chat_delete(request: Request, course_id: str, chat_id: str) -> Any:
        parsed = await _parse_chat_json_body(request, label='Delete course chat request')
        try:
            payload = ChatDeleteRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Confirm deletion before removing this course chat.') from None
        try:
            clean_course_id = validate_course_id(course_id)
            clean_chat_id = validate_chat_id(chat_id)
            return await run_in_threadpool(
                delete_course_chat,
                library,
                clean_course_id,
                clean_chat_id,
                confirmed=payload.confirmed,
            )
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/courses/{course_id}/chats/{chat_id}/cancel',
        name='api_course_chat_cancel',
        response_model=ChatCancelResponse,
        openapi_extra=_json_post_openapi(ChatCancelRequest),
        responses=deepcopy(_COURSE_CHAT_MUTATION_RESPONSES),
    )
    async def api_course_chat_cancel(request: Request, course_id: str, chat_id: str) -> dict[str, Any]:
        parsed = await _parse_chat_json_body(request, label='Cancel course chat request')
        try:
            payload = ChatCancelRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Provide a valid request_id to stop.') from None
        try:
            clean_course_id = validate_course_id(course_id)
            clean_chat_id = validate_chat_id(chat_id)
            await run_in_threadpool(get_course_chat, library, clean_course_id, clean_chat_id)
            return await run_in_threadpool(cancel_chat_request, clean_chat_id, payload.request_id)
        except PrivateChatNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except PrivateChatConflictError as exc:
            raise HTTPException(409, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/courses/{course_id}/chats/{chat_id}/link',
        name='api_course_chat_link',
        response_model=ChatLinkResponse,
        openapi_extra=_json_post_openapi(ChatLinkToProjectRequest),
        responses=deepcopy(_COURSE_CHAT_MUTATION_RESPONSES),
    )
    async def api_course_chat_link(request: Request, course_id: str, chat_id: str) -> Any:
        """Link a course chat whole to an existing non-archived project in the same course."""
        parsed = await _parse_chat_json_body(request, label='Link course chat request')
        _check_raw_partial_link_attempt(parsed)
        try:
            payload = ChatLinkToProjectRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Choose a valid project in this course to link this chat to.') from None
        try:
            clean_course_id = validate_course_id(course_id)
            clean_chat_id = validate_chat_id(chat_id)
            clean_pid = validate_project_id(payload.project_id)
            return await run_in_threadpool(
                link_chat_to_project,
                library,
                clean_chat_id,
                clean_pid,
                expected_source_kind='course',
                expected_course_id=clean_course_id,
                request_id=payload.request_id,
            )
        except (PrivateChatNotFoundError, ProjectNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from None
        except (PrivateChatConflictError, WorkRecordIntegrityError) as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/courses/{course_id}/chats/{chat_id}/start-project',
        name='api_course_chat_start_project',
        response_model=ChatStartProjectResponse,
        openapi_extra=_json_post_openapi(CourseChatStartProjectRequest),
        responses=deepcopy(_COURSE_CHAT_MUTATION_RESPONSES),
    )
    async def api_course_chat_start_project(request: Request, course_id: str, chat_id: str) -> Any:
        """Start a new project inside this course from a course chat, linking the whole chat."""
        parsed = await _parse_chat_json_body(request, label='Start project from course chat request')
        _check_raw_partial_link_attempt(parsed)
        try:
            payload = CourseChatStartProjectRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Enter a project title and valid options before starting a project.') from None
        try:
            clean_course_id = validate_course_id(course_id)
            clean_chat_id = validate_chat_id(chat_id)
            return await run_in_threadpool(
                start_project_from_chat,
                library,
                clean_chat_id,
                title=payload.title,
                course_id=clean_course_id,
                description=payload.description,
                ai_policy=payload.ai_policy,
                work_record_enabled=payload.work_record_enabled,
                retain_until=payload.retain_until,
                expected_source_kind='course',
                expected_course_id=clean_course_id,
                request_id=payload.request_id,
            )
        except (PrivateChatNotFoundError, ProjectNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from None
        except (PrivateChatConflictError, WorkRecordIntegrityError) as exc:
            return _json_error_from_exc(exc, library)
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/courses/{course_id}/chats/{chat_id}/messages',
        name='api_course_chat_send_message',
        response_model=CourseChatSendResponse,
        openapi_extra=_json_post_openapi(ProjectChatSendRequest),
        responses=deepcopy(_COURSE_CHAT_SEND_RESPONSES),
    )
    async def api_course_chat_send_message(request: Request, course_id: str, chat_id: str) -> Any:
        """Send or edit-and-resend a course chat prompt all-at-once (default delivery mode)."""
        parsed = await _parse_chat_json_body(request, label='Course chat message request')
        _check_raw_chat_bypass_attempt(parsed, is_project=False)
        try:
            payload = ProjectChatSendRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid course chat message request payload.') from None
        try:
            clean_course_id = validate_course_id(course_id)
            clean_chat_id = validate_chat_id(chat_id)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None
        cancel_evt = threading.Event()
        done_flag = False

        async def _watch_disconnect() -> None:
            while not done_flag:
                if await request.is_disconnected():
                    cancel_evt.set()
                    return
                await asyncio.sleep(0.05)

        watcher = asyncio.create_task(_watch_disconnect())
        try:
            return await run_in_threadpool(
                send_course_chat_message,
                library,
                clean_course_id,
                clean_chat_id,
                payload.message,
                level=payload.level,
                parent_turn_id=payload.parent_turn_id,
                replaces_turn_id=payload.replaces_turn_id,
                outgoing_decision=payload.outgoing_decision,
                match_decisions=payload.match_decisions,
                request_id=payload.request_id,
                cancel_event=cancel_evt,
            )
        except (
            AssistantBudgetExceededError,
            AssistantBudgetRequiredError,
            AssistantDisabledError,
            PaidRequestsDisabledError,
            KeychainError,
            OutgoingCheckPermissionError,
            OutgoingCheckBypassProhibitedError,
            OutgoingCheckError,
            ProviderError,
            PrivateChatNotFoundError,
            PrivateChatConflictError,
            PrivateChatStorageError,
            PrivateChatError,
            ValueError,
        ) as exc:
            return _json_error_from_exc(exc, library)
        finally:
            done_flag = True
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass

    @app.post(
        '/api/courses/{course_id}/chats/{chat_id}/messages/stream',
        name='api_course_chat_send_message_stream',
        openapi_extra=_json_post_openapi(ProjectChatSendRequest),
        responses={
            200: {
                'content': {'application/x-ndjson': {'schema': {'type': 'string'}}},
                'description': 'Newline-delimited JSON events for streaming course chat replies',
            },
            **deepcopy(_COURSE_CHAT_SEND_RESPONSES),
        },
    )
    async def api_course_chat_send_message_stream(request: Request, course_id: str, chat_id: str) -> Any:
        """Send or edit-and-resend a course chat prompt with opt-in NDJSON streaming delivery."""
        parsed = await _parse_chat_json_body(request, label='Streaming course chat message request')
        _check_raw_chat_bypass_attempt(parsed, is_project=False)
        try:
            payload = ProjectChatSendRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid course chat message request payload.') from None
        try:
            clean_course_id = validate_course_id(course_id)
            clean_chat_id = validate_chat_id(chat_id)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None

        cancel_evt = threading.Event()
        loop = asyncio.get_running_loop()
        event_q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        def _enqueue(kind: str, item: Any) -> None:
            try:
                loop.call_soon_threadsafe(event_q.put_nowait, (kind, item))
            except RuntimeError:
                cancel_evt.set()

        def _producer() -> None:
            try:
                for ev in stream_course_chat_message(
                    library,
                    clean_course_id,
                    clean_chat_id,
                    payload.message,
                    level=payload.level,
                    parent_turn_id=payload.parent_turn_id,
                    replaces_turn_id=payload.replaces_turn_id,
                    outgoing_decision=payload.outgoing_decision,
                    match_decisions=payload.match_decisions,
                    stream=True,
                    request_id=payload.request_id,
                    cancel_event=cancel_evt,
                ):
                    _enqueue('event', ev)
            except Exception as exc:
                err_ev = error_payload_from_exception(exc, lib=library)
                _enqueue('event', err_ev)
            finally:
                _enqueue('end', None)

        producer_ctx = contextvars.copy_context()
        worker = threading.Thread(target=producer_ctx.run, args=(_producer,), daemon=True)
        worker.start()

        async def _ndjson_stream():
            finished_cleanly = False
            try:
                while True:
                    kind, item = await event_q.get()
                    if kind == 'end':
                        finished_cleanly = True
                        break
                    yield (json.dumps(item, ensure_ascii=False) + '\n').encode('utf-8')
            finally:
                if not finished_cleanly:
                    cancel_evt.set()

        return StreamingResponse(
            _ndjson_stream(),
            media_type='application/x-ndjson',
            headers={'X-Accel-Buffering': 'no'},
        )

    @app.post(
        '/api/courses/{course_id}/chats/{chat_id}/regenerate',
        name='api_course_chat_regenerate',
        response_model=CourseChatSendResponse,
        openapi_extra=_json_post_openapi(ProjectChatRegenerateRequest),
        responses=deepcopy(_COURSE_CHAT_SEND_RESPONSES),
    )
    async def api_course_chat_regenerate(request: Request, course_id: str, chat_id: str) -> Any:
        """Regenerate a course chat reply (or retry an unanswered prompt) all-at-once, preserving prior branches."""
        parsed = await _parse_chat_json_body(request, label='Regenerate course chat reply request')
        _check_raw_chat_bypass_attempt(parsed, is_project=False)
        try:
            payload = ProjectChatRegenerateRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid regenerate course chat request payload.') from None
        try:
            clean_course_id = validate_course_id(course_id)
            clean_chat_id = validate_chat_id(chat_id)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None
        cancel_evt = threading.Event()
        done_flag = False

        async def _watch_disconnect() -> None:
            while not done_flag:
                if await request.is_disconnected():
                    cancel_evt.set()
                    return
                await asyncio.sleep(0.05)

        watcher = asyncio.create_task(_watch_disconnect())
        try:
            return await run_in_threadpool(
                regenerate_course_chat_reply,
                library,
                clean_course_id,
                clean_chat_id,
                payload.turn_id,
                level=payload.level,
                outgoing_decision=payload.outgoing_decision,
                match_decisions=payload.match_decisions,
                request_id=payload.request_id,
                cancel_event=cancel_evt,
            )
        except (
            AssistantBudgetExceededError,
            AssistantBudgetRequiredError,
            AssistantDisabledError,
            PaidRequestsDisabledError,
            KeychainError,
            OutgoingCheckPermissionError,
            OutgoingCheckBypassProhibitedError,
            OutgoingCheckError,
            ProviderError,
            PrivateChatNotFoundError,
            PrivateChatConflictError,
            PrivateChatStorageError,
            PrivateChatError,
            ValueError,
        ) as exc:
            return _json_error_from_exc(exc, library)
        finally:
            done_flag = True
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass

    @app.post(
        '/api/courses/{course_id}/chats/{chat_id}/regenerate/stream',
        name='api_course_chat_regenerate_stream',
        openapi_extra=_json_post_openapi(ProjectChatRegenerateRequest),
        responses={
            200: {
                'content': {'application/x-ndjson': {'schema': {'type': 'string'}}},
                'description': 'Newline-delimited JSON events for streaming course chat regeneration',
            },
            **deepcopy(_COURSE_CHAT_SEND_RESPONSES),
        },
    )
    async def api_course_chat_regenerate_stream(request: Request, course_id: str, chat_id: str) -> Any:
        """Regenerate a course chat reply with opt-in NDJSON streaming delivery, preserving prior branches."""
        parsed = await _parse_chat_json_body(request, label='Streaming regenerate course chat request')
        _check_raw_chat_bypass_attempt(parsed, is_project=False)
        try:
            payload = ProjectChatRegenerateRequest.model_validate(parsed)
        except ValidationError:
            raise HTTPException(400, 'Invalid regenerate course chat request payload.') from None
        try:
            clean_course_id = validate_course_id(course_id)
            clean_chat_id = validate_chat_id(chat_id)
        except PrivateChatError as exc:
            raise HTTPException(400, str(exc)) from None

        cancel_evt = threading.Event()
        loop = asyncio.get_running_loop()
        event_q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        def _enqueue(kind: str, item: Any) -> None:
            try:
                loop.call_soon_threadsafe(event_q.put_nowait, (kind, item))
            except RuntimeError:
                cancel_evt.set()

        def _producer() -> None:
            try:
                for ev in stream_course_chat_regenerate(
                    library,
                    clean_course_id,
                    clean_chat_id,
                    payload.turn_id,
                    level=payload.level,
                    outgoing_decision=payload.outgoing_decision,
                    match_decisions=payload.match_decisions,
                    stream=True,
                    request_id=payload.request_id,
                    cancel_event=cancel_evt,
                ):
                    _enqueue('event', ev)
            except Exception as exc:
                err_ev = error_payload_from_exception(exc, lib=library)
                _enqueue('event', err_ev)
            finally:
                _enqueue('end', None)

        producer_ctx = contextvars.copy_context()
        worker = threading.Thread(target=producer_ctx.run, args=(_producer,), daemon=True)
        worker.start()

        async def _ndjson_stream():
            finished_cleanly = False
            try:
                while True:
                    kind, item = await event_q.get()
                    if kind == 'end':
                        finished_cleanly = True
                        break
                    yield (json.dumps(item, ensure_ascii=False) + '\n').encode('utf-8')
            finally:
                if not finished_cleanly:
                    cancel_evt.set()

        return StreamingResponse(
            _ndjson_stream(),
            media_type='application/x-ndjson',
            headers={'X-Accel-Buffering': 'no'},
        )
