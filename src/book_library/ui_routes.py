"""Adapt the shared web operations to JSON and serve the built React shell."""
from __future__ import annotations

from copy import deepcopy
from functools import wraps
import inspect
from pathlib import Path
import re
import secrets
from typing import Any, get_type_hints

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import ResponseValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import TypeAdapter, ValidationError

from .assistant_web import (
    ASSISTANT_CONFLICT_ROUTES,
    ASSISTANT_KEY_ROUTES,
    ASSISTANT_POST_ROUTES,
)
from .chat_web import CHAT_UI_GET_ROUTES
from .ui_models import (
    BookPage,
    EvaluationPage,
    IntakeDetailPage,
    PAGE_ADAPTER,
    ProjectPage,
    UiAction,
    UiBootstrap,
    UiError,
    UiResponse,
)
from .work_record_web import (
    CONVERSATION_UI_JSON_SCHEMAS,
    FINGERPRINT_UI_JSON_SCHEMAS,
    HYBRID_UI_JSON_SCHEMAS,
    PRE_SUBMISSION_UI_JSON_SCHEMAS,
    REDACTION_UI_JSON_SCHEMAS,
    SUBMISSION_UI_JSON_SCHEMAS,
)

COOKIE = "book_library_csrf"
NONCE_PLACEHOLDER = "__READING_ROOM_NONCE__"
_UI_ACTION_SCHEMA = UiAction.model_json_schema()
_UI_RESPONSE_ADAPTER = TypeAdapter(UiResponse)
_UI_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": UiError},
    403: {"model": UiError},
    404: {"model": UiError},
    409: {"model": UiResponse | UiError},
}
_UI_DISK_GUARD_ROUTES = {"ui_sync", "ui_annotate", "ui_intake_action"}
_UI_PAGE_400_MODELS: dict[str, Any] = {
    "ui_update_book_ai_permission": BookPage | UiError,
    "ui_intake_action": IntakeDetailPage | UiError,
    "ui_evaluation_judge": EvaluationPage | UiError,
    "ui_evaluation_refresh_candidates": EvaluationPage | UiError,
    "ui_evaluation_add": EvaluationPage | UiError,
    "ui_evaluation_import_baseline": EvaluationPage | UiError,
    "ui_verify_work_record_fingerprint": ProjectPage | UiError,
}


def page_response(template: str, context: dict, status_code: int = 200) -> JSONResponse:
    """Validate serializable presentation data and discard template-only helpers."""
    values = {key: value for key, value in context.items() if not callable(value)}
    payload = {
        "page": template.removesuffix(".html"),
        "title": values.pop("title", "The Reading Room"),
        "nav": values.pop("nav", ""),
        "data": jsonable_encoder(values),
    }
    page = PAGE_ADAPTER.validate_python(payload)
    return JSONResponse(page.model_dump(mode="json"), status_code=status_code)


def _api_endpoint(endpoint, *, validate_response: bool = False):
    @wraps(endpoint)
    async def dispatch(*args, **kwargs):
        response = await endpoint(*args, **kwargs)
        if isinstance(response, RedirectResponse):
            return JSONResponse({"redirect": response.headers["location"]})
        if validate_response and not isinstance(response, Response):
            try:
                validated = _UI_RESPONSE_ADAPTER.validate_python(response)
            except ValidationError as exc:
                raise ResponseValidationError(errors=exc.errors(), body=response) from exc
            return JSONResponse(validated.model_dump(mode="json"))
        return response

    # Wrapped closures belong to several modules, and may use postponed
    # annotations. Resolve them in their defining globals before registration.
    hints = get_type_hints(endpoint)
    original = inspect.signature(endpoint)
    dispatch.__signature__ = original.replace(
        parameters=[parameter.replace(annotation=hints.get(name, parameter.annotation))
                    for name, parameter in original.parameters.items()],
        return_annotation=Any,
    )
    return dispatch


def install_ui_routes(app: FastAPI, bundle_dir: Path) -> None:
    """Retain operation handlers, replace their browser GETs with the SPA shell.

    The explicit route list prevents a broad SPA fallback from concealing missing
    APIs, downloads, or static assets. Original non-UI API shapes are untouched.
    """
    original_routes = list(app.router.routes)
    app.router.routes.clear()
    public_resources = {
        "source_image", "work_cover", "export_citation", "export_verified_citation",
        "export_work_record", "download_work_record",
        "export_submission_bundle", "download_submission_bundle",
        "download_finish_verifier",
        "review_state",
    }
    public_pages: list[APIRoute] = []
    ui_routes: list[APIRoute] = []
    for route in original_routes:
        if not isinstance(route, APIRoute) or route.path.startswith("/api/"):
            app.router.routes.append(route)
            continue
        ui_routes.append(route)
        if route.name in public_resources or "GET" not in route.methods:
            app.router.routes.append(route)
        else:
            public_pages.append(route)

    @app.get("/api/ui/bootstrap", response_model=UiBootstrap)
    async def bootstrap(request: Request):
        token = request.cookies.get(COOKIE, "")
        if not re.fullmatch(r"[a-f0-9]{64}", token):
            token = secrets.token_hex(32)
        response = JSONResponse({"csrf": token})
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https", path="/")
        return response

    schema_specs: dict[int, tuple[Any, str, Any, set[str], Any, type[Response], str, str, bool]] = {}
    for route in ui_routes:
        path = "/api/ui" + route.path
        binary = route.name in {
            "source_image", "work_cover", "export_citation", "export_verified_citation",
            "export_work_record", "download_work_record",
            "export_submission_bundle", "download_submission_bundle",
            "download_finish_verifier",
        }
        status_only = route.path.endswith("/state")
        response_model = None if binary or status_only else UiResponse
        response_class = Response if binary else JSONResponse
        endpoint = _api_endpoint(route.endpoint, validate_response=response_model is not None)
        name = "ui_" + route.name
        operation_id = "ui_" + route.name + "_" + next(iter(sorted(route.methods))).lower() + "_" + re.sub(r"\W+", "_", route.path).strip("_")
        # Defer OpenAPI response_model/responses TypeAdapter compilation until
        # app.openapi() is requested; _api_endpoint still validates non-Response returns.
        app.add_api_route(
            path, endpoint, methods=route.methods,
            response_model=None,
            response_class=response_class,
            name=name, operation_id=operation_id,
        )
        registered_route = app.router.routes[-1]
        schema_specs[id(registered_route)] = (
            registered_route,
            path,
            endpoint,
            set(route.methods),
            response_model,
            response_class,
            name,
            operation_id,
            bool(route.methods.intersection({"POST", "PUT", "PATCH", "DELETE"})),
        )

    # Register static resources before the explicit shell routes. Assets never
    # fall through to HTML, including before the first frontend build exists.
    if (bundle_dir / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=bundle_dir / "assets"), name="frontend-assets")
    else:
        @app.get("/assets/{asset_path:path}", include_in_schema=False)
        async def missing_asset(asset_path: str):
            raise HTTPException(404, "That asset is not available.")

    @app.get("/reading-room-mark.svg", include_in_schema=False)
    async def frontend_mark():
        path = bundle_dir / "reading-room-mark.svg"
        if not path.is_file():
            path = Path(__file__).parent / "static" / "reading-room-mark.svg"
        if not path.is_file():
            raise HTTPException(404, "That asset is not available.")
        return FileResponse(path, media_type="image/svg+xml")

    @app.get("/theme-init.js", include_in_schema=False)
    async def theme_script():
        path = bundle_dir / "theme-init.js"
        if not path.is_file():
            raise HTTPException(404, "That asset is not available.")
        return FileResponse(path, media_type="text/javascript")

    async def shell(request: Request):
        path = bundle_dir / "index.html"
        if not path.is_file():
            return HTMLResponse(
                '<!doctype html><html lang="en"><meta charset="utf-8"><title>Build the Reading Room</title>'
                '<main><h1>The frontend needs a build</h1><p>Run <code>npm --prefix frontend run build</code> '
                'from the application directory, then reload this page.</p></main></html>', status_code=503)
        nonce = secrets.token_urlsafe(24)
        response = HTMLResponse(path.read_text(encoding="utf-8").replace(NONCE_PLACEHOLDER, nonce))
        response.headers["X-Reading-Room-Nonce"] = nonce
        return response

    for route in public_pages:
        app.add_api_route(route.path, shell, methods=["GET"], name="frontend_" + route.name, include_in_schema=False)

    cached_routes: tuple[Any, ...] | None = None

    def openapi():
        nonlocal cached_routes
        current_routes = tuple(app.routes)
        if (
            app.openapi_schema is not None
            and cached_routes is not None
            and len(cached_routes) == len(current_routes)
            and all(previous is current for previous, current in zip(cached_routes, current_routes))
        ):
            return app.openapi_schema
        schema_router = APIRouter()
        schema_routes = []
        for route in current_routes:
            spec = schema_specs.get(id(route))
            if spec is None or spec[0] is not route:
                schema_routes.append(route)
                continue
            _, path, endpoint, methods, response_model, response_class, name, operation_id, is_mutation = spec
            extra = None
            if is_mutation:
                action_schema = deepcopy(
                    CONVERSATION_UI_JSON_SCHEMAS.get(
                        name,
                        REDACTION_UI_JSON_SCHEMAS.get(
                            name,
                            FINGERPRINT_UI_JSON_SCHEMAS.get(
                                name,
                                HYBRID_UI_JSON_SCHEMAS.get(
                                    name,
                                    PRE_SUBMISSION_UI_JSON_SCHEMAS.get(
                                        name,
                                        SUBMISSION_UI_JSON_SCHEMAS.get(name, _UI_ACTION_SCHEMA),
                                    ),
                                ),
                            ),
                        ),
                    )
                )
                extra = {
                    "requestBody": {"required": True, "content": {"application/json": {"schema": action_schema}}},
                    "parameters": [{"in": "header", "name": "X-CSRF-Token", "required": True, "schema": {"type": "string"}}],
                }
            responses = {status: dict(entry) for status, entry in _UI_ERROR_RESPONSES.items()}
            if name in _UI_PAGE_400_MODELS:
                responses[400] = {"model": _UI_PAGE_400_MODELS[name]}
            if name in _UI_DISK_GUARD_ROUTES:
                responses[507] = {"model": UiResponse | UiError}
            if name in CONVERSATION_UI_JSON_SCHEMAS:
                responses[413] = {"model": UiError, "description": "Request body too large"}
                responses[415] = {"model": UiError, "description": "Unsupported request content type"}
                responses[500] = {
                    "model": UiError,
                    "description": "Uncertain commit or partial work-record durability failure",
                }
            elif (
                name in REDACTION_UI_JSON_SCHEMAS
                or name in FINGERPRINT_UI_JSON_SCHEMAS
                or name in HYBRID_UI_JSON_SCHEMAS
                or name in PRE_SUBMISSION_UI_JSON_SCHEMAS
                or name in SUBMISSION_UI_JSON_SCHEMAS
            ):
                responses[413] = {"model": UiError, "description": "Request body too large"}
                responses[415] = {"model": UiError, "description": "Unsupported request content type"}
            elif name == "ui_run_quotation_check":
                responses[413] = {"model": UiError, "description": "Submitted draft exceeds safety size limit"}
                responses[415] = {"model": UiError, "description": "Unsupported request content type"}
            if name in {"ui_evaluation_judge", "ui_evaluation_refresh_candidates"}:
                responses[409] = {"model": EvaluationPage | UiError}
            elif name == "ui_evaluation_add":
                responses[409] = {"model": EvaluationPage | UiError}
                responses.pop(404, None)
            elif name == "ui_evaluation_import_baseline":
                responses.pop(404, None)
                responses.pop(409, None)
            elif name == "ui_evaluation_page":
                responses.pop(409, None)
            elif name == "ui_ai_settings_page":
                responses.pop(404, None)
                responses.pop(409, None)
            elif name in {"ui_welcome_page", "ui_help_page"}:
                responses.pop(404, None)
                responses.pop(409, None)
            elif name in CHAT_UI_GET_ROUTES:
                if name == "ui_chat_page":
                    responses.pop(404, None)
                    responses.pop(409, None)
                elif name == "ui_chat_detail_page":
                    responses[409] = {"model": UiError, "description": "Private chat was already linked to a project"}
                elif name == "ui_course_chat_page":
                    responses.pop(409, None)
                    responses[404] = {"model": UiError, "description": "Course not found"}
                elif name == "ui_course_chat_detail_page":
                    responses[404] = {"model": UiError, "description": "Course or course chat not found"}
                    responses[409] = {"model": UiError, "description": "Course chat was already linked to a project"}
                else:
                    responses.pop(409, None)
                    responses[404] = {"model": UiError, "description": "Project or project chat not found"}
                is_project_chat = name in ("ui_project_chat_page", "ui_project_chat_detail_page")
                is_course_chat = name in ("ui_course_chat_page", "ui_course_chat_detail_page")
                responses[500] = {
                    "model": UiError,
                    "description": (
                        "Project chat storage unavailable"
                        if is_project_chat
                        else "Course chat storage unavailable"
                        if is_course_chat
                        else "Private chat storage unavailable"
                    ),
                }
            elif name in ASSISTANT_POST_ROUTES:
                responses.pop(404, None)
                if name in ASSISTANT_CONFLICT_ROUTES:
                    responses[409] = {"model": UiError, "description": "Assistant budget must be accepted first"}
                else:
                    responses.pop(409, None)
                responses[413] = {"model": UiError, "description": "Request body too large"}
                responses[415] = {"model": UiError, "description": "Unsupported request content type"}
                if name in ASSISTANT_KEY_ROUTES:
                    responses[503] = {"model": UiError, "description": "macOS Keychain unavailable or locked"}
            schema_router.add_api_route(
                path, endpoint, methods=methods,
                response_model=response_model,
                response_class=response_class,
                name=name, operation_id=operation_id,
                responses=responses,
                openapi_extra=extra,
            )
            schema_routes.append(schema_router.routes[-1])
        schema = get_openapi(
            title=app.title,
            version=app.version,
            openapi_version=app.openapi_version,
            summary=app.summary,
            description=app.description,
            terms_of_service=app.terms_of_service,
            contact=app.contact,
            license_info=app.license_info,
            routes=schema_routes,
            webhooks=app.webhooks.routes,
            tags=app.openapi_tags,
            servers=app.servers,
            separate_input_output_schemas=app.separate_input_output_schemas,
            external_docs=app.openapi_external_docs,
        )
        components = schema.setdefault("components", {}).setdefault("schemas", {})
        page_schema = PAGE_ADAPTER.json_schema(ref_template="#/components/schemas/{model}")
        components.update(page_schema.pop("$defs", {}))
        components["UiPage"] = page_schema
        components["UiAction"] = deepcopy(_UI_ACTION_SCHEMA)
        # Endpoints that convert validation errors into HTTP 400 UiError never emit HTTP 422;
        # remove FastAPI's auto-injected 422 response from those operations.
        for activity_path, method in (
            ("/api/projects/{project_id}/work-record/mark-read", "post"),
            ("/api/projects/{project_id}/work-record/verify-quotation", "post"),
            ("/api/projects/{project_id}/work-record/conversations", "get"),
            ("/api/projects/{project_id}/work-record/conversations/{conversation_id}/turns", "get"),
            ("/api/projects/{project_id}/work-record/attachments", "get"),
            ("/api/projects/{project_id}/work-record/attachments/{attachment_id}/text", "get"),
            ("/projects/{project_id}/work-record/notes", "post"),
            ("/projects/{project_id}/work-record/notes/confirm", "post"),
            ("/projects/{project_id}/work-record/notes/edit", "post"),
            ("/projects/{project_id}/work-record/notes/dismiss", "post"),
            ("/projects/{project_id}/work-record/attachments/attach", "post"),
            ("/projects/{project_id}/work-record/attachments/unlink", "post"),
            ("/projects/{project_id}/work-record/conversations/import", "post"),
            ("/projects/{project_id}/work-record/conversations/link", "post"),
            ("/projects/{project_id}/work-record/conversations/unlink", "post"),
            ("/projects/{project_id}/work-record/redactions", "post"),
            ("/projects/{project_id}/work-record/redactions/remove", "post"),
            ("/projects/{project_id}/work-record/delete", "post"),
            ("/projects/{project_id}/work-record/fingerprint", "post"),
            ("/projects/{project_id}/work-record/verify-fingerprint", "post"),
            ("/projects/{project_id}/work-record/seal-submission", "post"),
            ("/projects/{project_id}/ai-policy/overrides", "post"),
            ("/projects/{project_id}/ai-policy/overrides/revoke", "post"),
            ("/projects/{project_id}/work-record/proofread/record", "post"),
            ("/projects/{project_id}/work-record/proofread/reconcile", "post"),
            ("/projects/{project_id}/work-record/proofread/confirm", "post"),
            ("/projects/{project_id}/work-record/pre-submission-check", "post"),
            ("/projects/{project_id}/work-record/pre-submission-check/assistive-tech", "post"),
            ("/api/projects/{project_id}/work-record/pre-submission-check", "post"),
            ("/api/projects/{project_id}/work-record/pre-submission-check/acknowledge", "post"),
            ("/api/projects/{project_id}/work-record/pre-submission-check/revoke", "post"),
            ("/api/ui/projects/{project_id}/work-record/pre-submission-check", "post"),
            ("/api/ui/projects/{project_id}/work-record/pre-submission-check/assistive-tech", "post"),
            ("/api/projects/{project_id}/work-record/verify", "get"),
            ("/api/ui/projects/{project_id}/ai-policy/overrides", "post"),
            ("/api/ui/projects/{project_id}/ai-policy/overrides/revoke", "post"),
            ("/api/ui/projects/{project_id}/work-record/notes", "post"),
            ("/api/ui/projects/{project_id}/work-record/notes/confirm", "post"),
            ("/api/ui/projects/{project_id}/work-record/notes/edit", "post"),
            ("/api/ui/projects/{project_id}/work-record/notes/dismiss", "post"),
            ("/api/ui/projects/{project_id}/work-record/attachments/attach", "post"),
            ("/api/ui/projects/{project_id}/work-record/attachments/unlink", "post"),
            ("/api/ui/projects/{project_id}/work-record/conversations/import", "post"),
            ("/api/ui/projects/{project_id}/work-record/conversations/link", "post"),
            ("/api/ui/projects/{project_id}/work-record/conversations/unlink", "post"),
            ("/api/ui/projects/{project_id}/work-record/redactions", "post"),
            ("/api/ui/projects/{project_id}/work-record/redactions/remove", "post"),
            ("/api/ui/projects/{project_id}/work-record/delete", "post"),
            ("/api/ui/projects/{project_id}/work-record/fingerprint", "post"),
            ("/api/ui/projects/{project_id}/work-record/verify-fingerprint", "post"),
            ("/api/ui/projects/{project_id}/work-record/seal-submission", "post"),
            ("/api/ui/projects/{project_id}/work-record/proofread/record", "post"),
            ("/api/ui/projects/{project_id}/work-record/proofread/reconcile", "post"),
            ("/api/ui/projects/{project_id}/work-record/proofread/confirm", "post"),
            ("/api/ui/evaluation", "get"),
            ("/api/page-witnesses", "get"),
            ("/api/page-witnesses", "post"),
            ("/api/page-witnesses/{witness_id}/revoke", "post"),
            ("/projects/{project_id}/quotation-check", "post"),
            ("/api/ui/projects/{project_id}/quotation-check", "post"),
            ("/api/projects/{project_id}/quotation-check/acknowledge", "post"),
            ("/api/projects/{project_id}/quotation-check/revoke", "post"),
            ("/settings/ai/key", "post"),
            ("/settings/ai/key/delete", "post"),
            ("/settings/ai/consent", "post"),
            ("/settings/ai/budget", "post"),
            ("/settings/ai/budget/raise", "post"),
            ("/settings/ai/step-cap", "post"),
            ("/settings/ai/model", "post"),
            ("/settings/ai/test", "post"),
            ("/api/ui/settings/ai", "get"),
            ("/api/ui/settings/ai/key", "post"),
            ("/api/ui/settings/ai/key/delete", "post"),
            ("/api/ui/settings/ai/consent", "post"),
            ("/api/ui/settings/ai/budget", "post"),
            ("/api/ui/settings/ai/budget/raise", "post"),
            ("/api/ui/settings/ai/step-cap", "post"),
            ("/api/ui/settings/ai/model", "post"),
            ("/api/ui/settings/ai/test", "post"),
            ("/api/assistant/meter", "get"),
            ("/api/assistant/budget/raise", "post"),
            ("/api/ui/projects/{project_id}/studio", "get"),
            ("/api/ui/projects/{project_id}/finish", "get"),
            ("/api/projects/{project_id}/finish", "get"),
            ("/api/projects/{project_id}/finish/check", "post"),
            ("/api/projects/{project_id}/finish/disclosure", "post"),
            ("/api/projects/{project_id}/finish/stamp", "post"),
            ("/api/projects/{project_id}/finish/seal", "post"),
            ("/api/projects/{project_id}/finish/step", "post"),
            ("/projects/{project_id}/finish/verifier", "get"),
            ("/api/ui/projects/{project_id}/finish/verifier", "get"),
            ("/api/projects/{project_id}/studio/latest-download", "get"),
            ("/api/projects/{project_id}/studio/check-quotations", "post"),
            ("/api/projects/{project_id}/studio/snapshot", "post"),
            ("/api/projects/{project_id}/studio/proofread", "post"),
            ("/api/projects/{project_id}/studio/proofread/decision", "post"),
            ("/api/projects/{project_id}/studio/proofread/reconcile", "post"),
            ("/api/projects/{project_id}/studio/proofread/confirm", "post"),
            ("/api/outgoing-check/check", "post"),
            ("/api/outgoing-check/prepare", "post"),
            ("/api/outgoing-check/restore", "post"),
            ("/api/projects/{project_id}/outgoing-check/events", "post"),
            ("/api/intake/provenance", "get"),
            ("/api/intake/provenance/{work_id}", "post"),
            ("/api/ui/chat", "get"),
            ("/api/ui/chat/{chat_id}", "get"),
            ("/api/chat", "get"),
            ("/api/chat", "post"),
            ("/api/chat/{chat_id}", "get"),
            ("/api/chat/{chat_id}/rename", "post"),
            ("/api/chat/{chat_id}/level", "post"),
            ("/api/chat/{chat_id}/delete", "post"),
            ("/api/chat/{chat_id}/cancel", "post"),
            ("/api/chat/{chat_id}/link", "post"),
            ("/api/chat/{chat_id}/start-project", "post"),
            ("/api/chat/{chat_id}/messages", "post"),
            ("/api/chat/{chat_id}/messages/stream", "post"),
            ("/api/chat/{chat_id}/continue", "post"),
            ("/api/chat/{chat_id}/continue/stream", "post"),
            ("/api/ui/projects/{project_id}/chat", "get"),
            ("/api/ui/projects/{project_id}/chat/{chat_id}", "get"),
            ("/api/projects/{project_id}/chats", "get"),
            ("/api/projects/{project_id}/chats", "post"),
            ("/api/projects/{project_id}/chats/{chat_id}", "get"),
            ("/api/projects/{project_id}/chats/{chat_id}/rename", "post"),
            ("/api/projects/{project_id}/chats/{chat_id}/level", "post"),
            ("/api/projects/{project_id}/chats/{chat_id}/delete", "post"),
            ("/api/projects/{project_id}/chats/{chat_id}/cancel", "post"),
            ("/api/projects/{project_id}/chats/{chat_id}/messages", "post"),
            ("/api/projects/{project_id}/chats/{chat_id}/messages/stream", "post"),
            ("/api/projects/{project_id}/chats/{chat_id}/regenerate", "post"),
            ("/api/projects/{project_id}/chats/{chat_id}/regenerate/stream", "post"),
            ("/api/projects/{project_id}/chats/{chat_id}/continue", "post"),
            ("/api/projects/{project_id}/chats/{chat_id}/continue/stream", "post"),
            ("/api/ui/courses/{course_id}/chat", "get"),
            ("/api/ui/courses/{course_id}/chat/{chat_id}", "get"),
            ("/api/courses/{course_id}/chats", "get"),
            ("/api/courses/{course_id}/chats", "post"),
            ("/api/courses/{course_id}/chats/{chat_id}", "get"),
            ("/api/courses/{course_id}/chats/{chat_id}/rename", "post"),
            ("/api/courses/{course_id}/chats/{chat_id}/level", "post"),
            ("/api/courses/{course_id}/chats/{chat_id}/delete", "post"),
            ("/api/courses/{course_id}/chats/{chat_id}/cancel", "post"),
            ("/api/courses/{course_id}/chats/{chat_id}/link", "post"),
            ("/api/courses/{course_id}/chats/{chat_id}/start-project", "post"),
            ("/api/courses/{course_id}/chats/{chat_id}/messages", "post"),
            ("/api/courses/{course_id}/chats/{chat_id}/messages/stream", "post"),
            ("/api/courses/{course_id}/chats/{chat_id}/regenerate", "post"),
            ("/api/courses/{course_id}/chats/{chat_id}/regenerate/stream", "post"),
            ("/api/ui/welcome", "get"),
            ("/api/ui/help", "get"),
            ("/api/welcome", "get"),
            ("/api/welcome/progress", "post"),
            ("/api/welcome/books-folder", "post"),
            ("/api/welcome/complete", "post"),
            ("/api/welcome/skip", "post"),
            ("/api/welcome/demo", "get"),
            ("/api/welcome/demo/search", "get"),
            ("/api/welcome/demo/read/{passage_id}", "get"),
            ("/api/welcome/demo/cite/{passage_id}", "get"),
        ):
            op = schema.get("paths", {}).get(activity_path, {}).get(method)
            if isinstance(op, dict) and isinstance(op.get("responses"), dict):
                op["responses"].pop("422", None)
        app.openapi_schema = schema
        cached_routes = current_routes
        return schema

    app.openapi = openapi
