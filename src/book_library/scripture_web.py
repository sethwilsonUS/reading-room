"""Local-only web and JSON routes for Scripture passage lookup."""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Query, Request

from .passage_segments import TEXT_TYPES
from .scripture_refs import VERSIFICATION, VERSIFICATION_NOTE
from .ui_models import ScripturePassageResponse, UiError

_PASSAGE_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {'model': UiError, 'description': 'Invalid Scripture reference or filter'},
}


def register_scripture_routes(app, library, page, call, identifier) -> None:
    """Register the Scripture Passage View page and JSON query API."""

    @app.get('/scripture')
    async def scripture_page(
        request: Request,
        ref: str = Query('', max_length=500),
        book: str = Query('', max_length=200),
        work_id: str = Query('', max_length=160),
        source_kind: str = Query('', max_length=40),
        text_type: str = Query('', max_length=40),
        resolution_kind: str = Query('all', max_length=20),
    ):
        clean_work_id = ''
        if work_id.strip():
            clean_work_id = identifier(work_id.strip())
        return page(
            request,
            'scripture.html',
            title='Scripture passages',
            nav='scripture',
            ref=ref,
            book=book,
            work_id=clean_work_id,
            source_kind=source_kind,
            text_type=text_type,
            resolution_kind=resolution_kind.strip() or 'all',
            versification=VERSIFICATION,
            versification_note=VERSIFICATION_NOTE,
            text_types=[
                {
                    'value': tt,
                    'label': tt.replace('_', ' ').capitalize(),
                }
                for tt in TEXT_TYPES
            ],
        )

    @app.get(
        '/api/scripture/passage',
        response_model=ScripturePassageResponse,
        response_model_exclude_unset=True,
        responses=_PASSAGE_ERROR_RESPONSES,
    )
    async def api_scripture_passage(
        ref: str = Query('', max_length=500),
        book: str = Query('', max_length=200),
        work_id: str = Query('', max_length=160),
        source_kind: str = Query('', max_length=40),
        text_type: str = Query('', max_length=40),
        resolution_kind: str = Query('all', max_length=20),
        limit: int = Query(100, ge=1, le=500),
    ):
        if not ref.strip():
            raise HTTPException(
                400,
                'Enter a Scripture reference to look up (for example, "John 3:16" or "Rom 8:25").',
            )
        clean_work_id = identifier(work_id.strip()) if work_id.strip() else None
        clean_book = book.strip() or None
        clean_source_kind = source_kind.strip() or None
        clean_text_type = text_type.strip() or None
        clean_resolution_kind = resolution_kind.strip() or 'all'
        try:
            return await call(
                'scripture_passage',
                ref,
                book=clean_book,
                work_id=clean_work_id,
                limit=limit,
                source_kind=clean_source_kind,
                text_type=clean_text_type,
                resolution_kind=clean_resolution_kind,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
