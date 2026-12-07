"""Local-only web and typed JSON routes for the Welcome tour, Help page, and read-only demo preview.

Security and privacy invariants:
- GET routes are strictly read-only: they never write files inside the user's
  library, never contact macOS Keychain, and never invoke paid AI providers.
- POST routes enforce localhost Host/Origin, body-size limits, and CSRF tokens,
  and never enable any paid AI feature.
- Demo preview endpoints run exact-only local search on a disposable synthetic
  book kept strictly separate from the user's books folder.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from fastapi import HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from .ui_models import (
    UiAction,
    UiError,
    WelcomeData,
    WelcomeDemoCiteResponse,
    WelcomeDemoOverviewResponse,
    WelcomeDemoReadResponse,
    WelcomeDemoSearchResponse,
    WelcomeMutationResponse,
)
from .welcome import (
    MAX_DEMO_QUERY_LEN,
    complete_welcome,
    confirm_or_change_books_folder,
    demo_cite,
    demo_overview,
    demo_read,
    demo_search,
    help_state,
    skip_welcome,
    update_welcome_progress,
    welcome_state,
)

_WELCOME_POST_OPENAPI: dict[str, Any] = {
    'requestBody': {
        'required': True,
        'content': {'application/json': {'schema': deepcopy(UiAction.model_json_schema())}},
    },
    'parameters': [{'in': 'header', 'name': 'X-CSRF-Token', 'required': True, 'schema': {'type': 'string'}}],
}

_WELCOME_POST_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid welcome input or folder path'},
    403: {'model': UiError, 'description': 'CSRF or origin check failed'},
    413: {'model': UiError, 'description': 'Request body too large'},
    415: {'model': UiError, 'description': 'Unsupported request content type'},
}

_DEMO_SEARCH_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid demo search query'},
}

_DEMO_ITEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid demonstration passage identifier'},
    404: {'model': UiError, 'description': 'Demonstration passage not found'},
}


def register_welcome_routes(
    app: Any,
    library: Any,
    page: Any,
    form: Any,
    call: Any,
    identifier: Any,
) -> None:
    @app.get('/welcome')
    async def welcome_page(request: Request):
        data = await run_in_threadpool(welcome_state, library)
        return page(
            request,
            'welcome.html',
            title='Welcome to The Reading Room',
            nav='help',
            **data,
        )

    @app.get('/help')
    async def help_page(request: Request):
        data = await run_in_threadpool(help_state, library)
        return page(
            request,
            'help.html',
            title='Help',
            nav='help',
            **data,
        )

    @app.get('/api/welcome', response_model=WelcomeData)
    async def api_welcome_state():
        return await run_in_threadpool(welcome_state, library)

    @app.post(
        '/api/welcome/progress',
        response_model=WelcomeMutationResponse,
        openapi_extra=_WELCOME_POST_OPENAPI,
        responses=_WELCOME_POST_RESPONSES,
    )
    async def api_welcome_progress(request: Request):
        data = await form(request)
        current_step = data.get('current_step', '').strip()
        completed_step = data.get('completed_step', '').strip() or None
        try:
            return await run_in_threadpool(
                update_welcome_progress,
                library,
                current_step=current_step,
                completed_step=completed_step,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/welcome/books-folder',
        response_model=WelcomeMutationResponse,
        openapi_extra=_WELCOME_POST_OPENAPI,
        responses=_WELCOME_POST_RESPONSES,
    )
    async def api_welcome_books_folder(request: Request):
        data = await form(request)
        folder_path = data['folder_path'] if 'folder_path' in data else None
        try:
            return await run_in_threadpool(
                confirm_or_change_books_folder,
                library,
                folder_path=folder_path,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/welcome/complete',
        response_model=WelcomeMutationResponse,
        openapi_extra=_WELCOME_POST_OPENAPI,
        responses=_WELCOME_POST_RESPONSES,
    )
    async def api_welcome_complete(request: Request):
        await form(request)
        try:
            return await run_in_threadpool(complete_welcome, library)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post(
        '/api/welcome/skip',
        response_model=WelcomeMutationResponse,
        openapi_extra=_WELCOME_POST_OPENAPI,
        responses=_WELCOME_POST_RESPONSES,
    )
    async def api_welcome_skip(request: Request):
        await form(request)
        try:
            return await run_in_threadpool(skip_welcome, library)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/welcome/demo', response_model=WelcomeDemoOverviewResponse)
    async def api_welcome_demo_overview():
        return await run_in_threadpool(demo_overview)

    @app.get(
        '/api/welcome/demo/search',
        response_model=WelcomeDemoSearchResponse,
        responses=_DEMO_SEARCH_RESPONSES,
    )
    async def api_welcome_demo_search(q: str = Query('', max_length=MAX_DEMO_QUERY_LEN + 50)):
        try:
            return await run_in_threadpool(demo_search, q)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get(
        '/api/welcome/demo/read/{passage_id}',
        response_model=WelcomeDemoReadResponse,
        responses=_DEMO_ITEM_RESPONSES,
    )
    async def api_welcome_demo_read(passage_id: str):
        clean_id = identifier(passage_id)
        try:
            return await run_in_threadpool(demo_read, clean_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get(
        '/api/welcome/demo/cite/{passage_id}',
        response_model=WelcomeDemoCiteResponse,
        responses=_DEMO_ITEM_RESPONSES,
    )
    async def api_welcome_demo_cite(passage_id: str):
        clean_id = identifier(passage_id)
        try:
            return await run_in_threadpool(demo_cite, clean_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
