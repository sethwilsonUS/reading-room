"""Local-only web and typed UI routes for Courses, Series, and Projects."""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Query, Request

from .projects import (
    MAX_AI_POLICY,
    MAX_DESCRIPTION,
    MAX_READING_AUTHOR,
    MAX_READING_EDITION,
    MAX_READING_ISBN,
    MAX_READING_TITLE,
    MAX_TERM,
    MAX_TITLE,
    ProjectNotFoundError,
)


PROJECTS_UNAVAILABLE_MESSAGE = (
    'Project choices could not be loaded from the private projects store. '
    'You can still read this source and save an unlinked research note, '
    'or check Courses & projects before linking this note to a Project.'
)


async def optional_project_choices(library, call) -> tuple[list[dict[str, Any]], str]:
    """Load optional Project selector choices without blocking reading views."""
    if not hasattr(library, 'list_projects'):
        return [], ''
    try:
        return await call('list_projects'), ''
    except (ValueError, OSError):
        return [], PROJECTS_UNAVAILABLE_MESSAGE


def register_project_routes(app, library, page, form, call, identifier):
    def clean(value: str, maximum: int = 4000) -> str:
        if len(value) > maximum:
            raise HTTPException(400, f'Please keep this field to {maximum:,} characters or fewer.')
        return value.strip()

    def parse_return_to(data: dict[str, str]) -> tuple[str, bool]:
        target = data.get('return_to', '').strip()
        if target not in ('', 'index', 'detail'):
            raise HTTPException(400, 'Choose a valid page destination.')
        show_archived = data.get('show_archived', '').strip().lower() == 'true'
        return target, show_archived

    async def render_index(request: Request, *, show_archived: bool = False, message: str = '', error: str = ''):
        courses = await call('list_courses', include_archived=show_archived)
        series_list = await call('list_series', include_archived=show_archived)
        projects = await call('list_projects', include_archived=show_archived)
        active_courses = [c for c in courses if not c.get('archived')] if show_archived else courses
        active_series = [s for s in series_list if not s.get('archived')] if show_archived else series_list
        return page(
            request,
            'projects.html',
            title='Courses, series, and projects',
            nav='projects',
            courses=courses,
            series=series_list,
            projects=projects,
            active_courses=active_courses,
            active_series=active_series,
            show_archived=show_archived,
            message=message,
            error=error,
        )

    async def render_course(request: Request, course_id: str, *, message: str = '', error: str = ''):
        try:
            course = await call('course', identifier(course_id))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        projects = await call('list_projects', course_id=course['id'], include_archived=True)
        return page(
            request,
            'course.html',
            title=f"{course['title']} ({course['term']})",
            nav='projects',
            course=course,
            projects=projects,
            message=message,
            error=error,
        )

    async def render_series(request: Request, series_id: str, *, message: str = '', error: str = ''):
        try:
            series_item = await call('series', identifier(series_id))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        projects = await call('list_projects', series_id=series_item['id'], include_archived=True)
        return page(
            request,
            'series.html',
            title=series_item['title'],
            nav='projects',
            series=series_item,
            projects=projects,
            message=message,
            error=error,
        )

    def parse_bool_field(value: str, label: str) -> bool:
        cleaned = value.strip().lower()
        if cleaned in ('true', 'on', '1', 'yes'):
            return True
        if cleaned in ('false', 'off', '0', 'no', ''):
            return False
        raise HTTPException(400, f'Choose a valid {label} value.')

    def parse_optional_work_record(value: str) -> bool | None:
        cleaned = value.strip().lower()
        if cleaned in ('', 'default'):
            return None
        if cleaned in ('true', 'on', '1', 'yes'):
            return True
        if cleaned in ('false', 'off', '0', 'no'):
            return False
        raise HTTPException(400, 'Choose a valid Project work record setting.')

    async def render_project(request: Request, project_id: str, *, message: str = '', error: str = ''):
        try:
            project_item = await call('project', identifier(project_id))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        usage_entries = await call('usage', limit=100, project_id=project_item['id'])
        work_record = await call('project_work_record', project_item['id'])
        quotation_acks = (
            await call('quotation_acknowledgments', project_item['id'], include_revoked=False)
            if hasattr(library, 'quotation_acknowledgments')
            else []
        )
        pre_sub_acks = (
            await call('pre_submission_acknowledgments', project_item['id'], include_revoked=False)
            if hasattr(library, 'pre_submission_acknowledgments')
            else []
        )
        return page(
            request,
            'project.html',
            title=project_item['title'],
            nav='projects',
            project=project_item,
            usage_entries=usage_entries,
            work_record=work_record,
            quotation_acknowledgments=quotation_acks,
            pre_submission_acknowledgments=pre_sub_acks,
            message=message,
            error=error,
        )

    async def run_mutation(method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return await call(method, *args, **kwargs)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    # ------------------------------------------------------------------
    # Index & creation routes
    # ------------------------------------------------------------------

    @app.get('/projects')
    async def projects_page(request: Request, archived: bool = False):
        return await render_index(request, show_archived=archived)

    @app.post('/courses')
    async def create_course(request: Request):
        data = await form(request)
        _, show_archived = parse_return_to(data)
        term = clean(data.get('term', ''), MAX_TERM)
        title = clean(data.get('title', ''), MAX_TITLE)
        ai_policy = clean(data.get('ai_policy', ''), MAX_AI_POLICY)
        retain_until = clean(data.get('retain_until', ''), 20) or None
        created = await run_mutation(
            'create_course',
            term=term,
            title=title,
            ai_policy=ai_policy,
            retain_until=retain_until,
        )
        return await render_index(
            request,
            show_archived=show_archived,
            message=f"Created course “{created['title']}” ({created['term']}).",
        )

    @app.post('/series')
    async def create_series(request: Request):
        data = await form(request)
        _, show_archived = parse_return_to(data)
        title = clean(data.get('title', ''), MAX_TITLE)
        description = clean(data.get('description', ''), MAX_DESCRIPTION)
        work_record_enabled = (
            parse_bool_field(data['work_record_enabled'], 'Project work record')
            if 'work_record_enabled' in data
            else False
        )
        created = await run_mutation(
            'create_series',
            title=title,
            description=description,
            work_record_enabled=work_record_enabled,
        )
        return await render_index(
            request,
            show_archived=show_archived,
            message=f"Created series “{created['title']}”.",
        )

    @app.post('/projects')
    async def create_project(request: Request):
        data = await form(request)
        _, show_archived = parse_return_to(data)
        title = clean(data.get('title', ''), MAX_TITLE)
        description = clean(data.get('description', ''), MAX_DESCRIPTION)
        ai_policy = clean(data.get('ai_policy', ''), MAX_AI_POLICY)
        work_record_enabled = (
            parse_optional_work_record(data['work_record_enabled'])
            if 'work_record_enabled' in data
            else None
        )
        retain_until = clean(data.get('retain_until', ''), 20) or None
        parent = data.get('parent', '').strip()
        course_id: str | None = None
        series_id: str | None = None
        if parent:
            if parent == 'standalone':
                pass
            elif parent.startswith('course:'):
                course_id = identifier(parent.removeprefix('course:'))
            elif parent.startswith('series:'):
                series_id = identifier(parent.removeprefix('series:'))
            else:
                raise HTTPException(400, 'Choose a valid Course, Series, or standalone project option.')
        else:
            raw_course = data.get('course_id', '').strip()
            raw_series = data.get('series_id', '').strip()
            if raw_course and raw_series:
                raise HTTPException(400, 'A project may belong to a course or a series, not both.')
            course_id = identifier(raw_course) if raw_course else None
            series_id = identifier(raw_series) if raw_series else None
        created = await run_mutation(
            'create_project',
            title=title,
            course_id=course_id,
            series_id=series_id,
            description=description,
            ai_policy=ai_policy,
            work_record_enabled=work_record_enabled,
            retain_until=retain_until,
        )
        return await render_index(
            request,
            show_archived=show_archived,
            message=f"Created project “{created['title']}”.",
        )

    # ------------------------------------------------------------------
    # Course detail & mutations
    # ------------------------------------------------------------------

    @app.get('/courses/{course_id}')
    async def course_page(request: Request, course_id: str):
        return await render_course(request, course_id)

    @app.post('/courses/{course_id}/update')
    async def update_course(request: Request, course_id: str):
        data = await form(request)
        target, show_archived = parse_return_to(data)
        updates: dict[str, Any] = {}
        if 'title' in data:
            updates['title'] = clean(data.get('title', ''), MAX_TITLE)
        if 'term' in data:
            updates['term'] = clean(data.get('term', ''), MAX_TERM)
        if 'ai_policy' in data:
            updates['ai_policy'] = clean(data.get('ai_policy', ''), MAX_AI_POLICY)
        if 'retain_until' in data:
            updates['retain_until'] = clean(data.get('retain_until', ''), 20) or None
        if not updates:
            raise HTTPException(400, 'Provide at least one course detail to save.')
        updated = await run_mutation('update_course', identifier(course_id), **updates)
        verb = f"Renamed course to “{updated['title']}”." if set(updates) == {'title'} else f"Saved course “{updated['title']}”."
        if target == 'index':
            return await render_index(request, show_archived=show_archived, message=verb)
        return await render_course(request, updated['id'], message=verb)

    @app.post('/courses/{course_id}/archive')
    async def archive_course(request: Request, course_id: str):
        data = await form(request)
        target, show_archived = parse_return_to(data)
        updated = await run_mutation('archive_course', identifier(course_id))
        message = f"Archived course “{updated['title']}”."
        if target == 'index':
            return await render_index(request, show_archived=show_archived, message=message)
        return await render_course(request, updated['id'], message=message)

    @app.post('/courses/{course_id}/unarchive')
    async def unarchive_course(request: Request, course_id: str):
        data = await form(request)
        target, show_archived = parse_return_to(data)
        updated = await run_mutation('unarchive_course', identifier(course_id))
        message = f"Restored course “{updated['title']}”."
        if target == 'index':
            return await render_index(request, show_archived=show_archived, message=message)
        return await render_course(request, updated['id'], message=message)

    @app.post('/courses/{course_id}/readings')
    async def add_course_reading(request: Request, course_id: str):
        data = await form(request)
        result = await run_mutation(
            'add_course_reading',
            identifier(course_id),
            title=clean(data.get('title', ''), MAX_READING_TITLE),
            author=clean(data.get('author', ''), MAX_READING_AUTHOR),
            edition=clean(data.get('edition', ''), MAX_READING_EDITION),
            isbn=clean(data.get('isbn', ''), MAX_READING_ISBN),
            requirement=clean(data.get('requirement', 'required'), 40),
        )
        return await render_course(
            request,
            result['course']['id'],
            message=f"Added “{result['reading']['title']}” to the reading list.",
        )

    @app.post('/courses/{course_id}/readings/{reading_id}/update')
    async def update_course_reading(request: Request, course_id: str, reading_id: str):
        data = await form(request)
        updates: dict[str, Any] = {}
        limits = {
            'title': MAX_READING_TITLE,
            'author': MAX_READING_AUTHOR,
            'edition': MAX_READING_EDITION,
            'isbn': MAX_READING_ISBN,
            'requirement': 40,
        }
        for key, limit in limits.items():
            if key in data:
                updates[key] = clean(data.get(key, ''), limit)
        if not updates:
            raise HTTPException(400, 'Provide at least one reading list field to save.')
        result = await run_mutation('update_course_reading', identifier(course_id), identifier(reading_id), **updates)
        return await render_course(
            request,
            result['course']['id'],
            message=f"Updated “{result['reading']['title']}” in the reading list.",
        )

    @app.post('/courses/{course_id}/readings/{reading_id}/remove')
    async def remove_course_reading(request: Request, course_id: str, reading_id: str):
        await form(request)
        result = await run_mutation('remove_course_reading', identifier(course_id), identifier(reading_id))
        return await render_course(
            request,
            result['course']['id'],
            message=f"Removed “{result['removed_reading']['title']}” from the reading list.",
        )

    @app.post('/courses/{course_id}/projects')
    async def create_course_project(request: Request, course_id: str):
        data = await form(request)
        created = await run_mutation(
            'create_project',
            title=clean(data.get('title', ''), MAX_TITLE),
            course_id=identifier(course_id),
            description=clean(data.get('description', ''), MAX_DESCRIPTION),
            ai_policy=clean(data.get('ai_policy', ''), MAX_AI_POLICY),
            retain_until=clean(data.get('retain_until', ''), 20) or None,
        )
        return await render_course(
            request,
            identifier(course_id),
            message=f"Created project “{created['title']}” in this course.",
        )

    # ------------------------------------------------------------------
    # Series detail & mutations
    # ------------------------------------------------------------------

    @app.get('/series/{series_id}')
    async def series_page(request: Request, series_id: str):
        return await render_series(request, series_id)

    @app.post('/series/{series_id}/update')
    async def update_series(request: Request, series_id: str):
        data = await form(request)
        target, show_archived = parse_return_to(data)
        updates: dict[str, Any] = {}
        if 'title' in data:
            updates['title'] = clean(data.get('title', ''), MAX_TITLE)
        if 'description' in data:
            updates['description'] = clean(data.get('description', ''), MAX_DESCRIPTION)
        if 'work_record_enabled' in data:
            updates['work_record_enabled'] = parse_bool_field(data['work_record_enabled'], 'Project work record')
        if not updates:
            raise HTTPException(400, 'Provide at least one series detail to save.')
        updated = await run_mutation('update_series', identifier(series_id), **updates)
        verb = f"Renamed series to “{updated['title']}”." if set(updates) == {'title'} else f"Saved series “{updated['title']}”."
        if target == 'index':
            return await render_index(request, show_archived=show_archived, message=verb)
        return await render_series(request, updated['id'], message=verb)

    @app.post('/series/{series_id}/archive')
    async def archive_series(request: Request, series_id: str):
        data = await form(request)
        target, show_archived = parse_return_to(data)
        updated = await run_mutation('archive_series', identifier(series_id))
        message = f"Archived series “{updated['title']}”."
        if target == 'index':
            return await render_index(request, show_archived=show_archived, message=message)
        return await render_series(request, updated['id'], message=message)

    @app.post('/series/{series_id}/unarchive')
    async def unarchive_series(request: Request, series_id: str):
        data = await form(request)
        target, show_archived = parse_return_to(data)
        updated = await run_mutation('unarchive_series', identifier(series_id))
        message = f"Restored series “{updated['title']}”."
        if target == 'index':
            return await render_index(request, show_archived=show_archived, message=message)
        return await render_series(request, updated['id'], message=message)

    @app.post('/series/{series_id}/projects')
    async def create_series_project(request: Request, series_id: str):
        data = await form(request)
        created = await run_mutation(
            'create_project',
            title=clean(data.get('title', ''), MAX_TITLE),
            series_id=identifier(series_id),
            description=clean(data.get('description', ''), MAX_DESCRIPTION),
            ai_policy=clean(data.get('ai_policy', ''), MAX_AI_POLICY),
            retain_until=clean(data.get('retain_until', ''), 20) or None,
        )
        return await render_series(
            request,
            identifier(series_id),
            message=f"Created project “{created['title']}” in this series.",
        )

    # ------------------------------------------------------------------
    # Project detail & mutations
    # ------------------------------------------------------------------

    @app.get('/projects/{project_id}')
    async def project_page(request: Request, project_id: str):
        return await render_project(request, project_id)

    @app.post('/projects/{project_id}/update')
    async def update_project(request: Request, project_id: str):
        data = await form(request)
        target, show_archived = parse_return_to(data)
        updates: dict[str, Any] = {}
        if 'title' in data:
            updates['title'] = clean(data.get('title', ''), MAX_TITLE)
        if 'description' in data:
            updates['description'] = clean(data.get('description', ''), MAX_DESCRIPTION)
        if 'ai_policy' in data:
            updates['ai_policy'] = clean(data.get('ai_policy', ''), MAX_AI_POLICY)
        if 'retain_until' in data:
            updates['retain_until'] = clean(data.get('retain_until', ''), 20) or None
        if not updates:
            raise HTTPException(400, 'Provide at least one project detail to save.')
        updated = await run_mutation('update_project', identifier(project_id), **updates)
        verb = f"Renamed project to “{updated['title']}”." if set(updates) == {'title'} else f"Saved project “{updated['title']}”."
        if target == 'index':
            return await render_index(request, show_archived=show_archived, message=verb)
        return await render_project(request, updated['id'], message=verb)

    @app.post('/projects/{project_id}/archive')
    async def archive_project(request: Request, project_id: str):
        data = await form(request)
        target, show_archived = parse_return_to(data)
        updated = await run_mutation('archive_project', identifier(project_id))
        message = f"Archived project “{updated['title']}”."
        if target == 'index':
            return await render_index(request, show_archived=show_archived, message=message)
        return await render_project(request, updated['id'], message=message)

    @app.post('/projects/{project_id}/unarchive')
    async def unarchive_project(request: Request, project_id: str):
        data = await form(request)
        target, show_archived = parse_return_to(data)
        updated = await run_mutation('unarchive_project', identifier(project_id))
        message = f"Restored project “{updated['title']}”."
        if target == 'index':
            return await render_index(request, show_archived=show_archived, message=message)
        return await render_project(request, updated['id'], message=message)

    @app.post('/projects/{project_id}/ai-policy/overrides')
    async def add_project_ai_override(request: Request, project_id: str):
        data = await form(request)
        rule = clean(data.get('rule', ''), 120)
        reason = clean(data.get('reason', ''), 2000)
        actor_name = clean(data.get('actor_name', 'Author') or 'Author', 160) or 'Author'
        result = await run_mutation(
            'record_project_ai_override',
            identifier(project_id),
            rule=rule,
            reason=reason,
            actor_name=actor_name,
            producer='reading_room_ui',
        )
        updated = result['project']
        return await render_project(
            request,
            updated['id'],
            message=f"Recorded author override for Project AI policy rule “{rule}”.",
        )

    @app.post('/projects/{project_id}/ai-policy/overrides/revoke')
    async def revoke_project_ai_override(request: Request, project_id: str):
        data = await form(request)
        override_id = identifier(clean(data.get('override_id', ''), 160))
        reason = clean(data.get('reason', ''), 2000)
        result = await run_mutation(
            'revoke_project_ai_override',
            identifier(project_id),
            override_id,
            reason=reason,
            producer='reading_room_ui',
        )
        updated = result['project']
        return await render_project(
            request,
            updated['id'],
            message=f'Revoked Project AI policy override {override_id}.',
        )

    # ------------------------------------------------------------------
    # Read-only JSON APIs
    # ------------------------------------------------------------------

    @app.get('/api/courses')
    async def api_courses(include_archived: bool = False) -> Any:
        return await call('list_courses', include_archived=include_archived)

    @app.get('/api/courses/{course_id}')
    async def api_course(course_id: str, with_holdings: bool = False) -> Any:
        try:
            course = await call('course', identifier(course_id), with_holdings=with_holdings)
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        return {**course, 'projects': await call('list_projects', course_id=course['id'], include_archived=True)}

    @app.get('/api/series')
    async def api_series_list(include_archived: bool = False) -> Any:
        return await call('list_series', include_archived=include_archived)

    @app.get('/api/series/{series_id}')
    async def api_series_detail(series_id: str) -> Any:
        try:
            series_item = await call('series', identifier(series_id))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        return {**series_item, 'projects': await call('list_projects', series_id=series_item['id'], include_archived=True)}

    @app.get('/api/projects')
    async def api_projects(
        include_archived: bool = False,
        course_id: str = Query('', max_length=160),
        series_id: str = Query('', max_length=160),
        standalone: bool = False,
    ) -> Any:
        try:
            return await call(
                'list_projects',
                include_archived=include_archived,
                course_id=identifier(course_id) if course_id else None,
                series_id=identifier(series_id) if series_id else None,
                standalone=standalone,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/projects/{project_id}')
    async def api_project(project_id: str) -> Any:
        try:
            project_item = await call('project', identifier(project_id))
        except ProjectNotFoundError as exc:
            raise HTTPException(404, str(exc)) from None
        return {
            **project_item,
            'usage_entries': await call('usage', limit=100, project_id=project_item['id']),
            'work_record': await call('project_work_record', project_item['id']),
        }
