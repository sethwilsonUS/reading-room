"""Local-only web and typed UI routes for Courses and Projects."""
from __future__ import annotations

import json
from typing import Any

from fastapi import HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from .ai_policy import ACTIVITY_RULE_KEYS, reject_json_constant, validate_json_depth
from .assistant.chat import (
    PrivateChatConflictError,
    PrivateChatError,
    PrivateChatNotFoundError,
    PrivateChatStorageError,
    validate_chat_id,
)
from .assistant.course_chat import list_course_chats, list_unlinked_course_chats_by_course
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
    _clean_multiline,
)
from .work_record.models import WorkRecordIntegrityError
from .work_records import evaluate_course_chat_retention

_PARTIAL_LINK_FORM_KEYS = frozenset({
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
        normalized = value.replace('\r\n', '\n').replace('\r', '\n')
        if len(normalized) > maximum:
            raise HTTPException(400, f'Please keep this field to {maximum:,} characters or fewer.')
        return normalized.strip()

    def parse_raw_bounded(value: str, maximum: int) -> str:
        normalized = value.replace('\r\n', '\n').replace('\r', '\n')
        if len(normalized) > maximum:
            raise HTTPException(400, f'Please keep this field to {maximum:,} characters or fewer.')
        return value

    def parse_course_syllabus(data: dict[str, str]) -> tuple[bool, str]:
        has_policy = 'ai_policy' in data
        has_statement = 'syllabus_ai_statement' in data
        if not has_policy and not has_statement:
            return False, ''
        try:
            cleaned_policy = (
                _clean_multiline(data.get('ai_policy', ''), 'Syllabus AI statement', maximum=MAX_AI_POLICY)
                if has_policy
                else None
            )
            cleaned_stmt = (
                _clean_multiline(data.get('syllabus_ai_statement', ''), 'Syllabus AI statement', maximum=MAX_AI_POLICY)
                if has_statement
                else None
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if has_policy and has_statement and cleaned_policy != cleaned_stmt:
            raise HTTPException(400, 'Provide either ai_policy or syllabus_ai_statement, not conflicting values.')
        return True, (cleaned_stmt if cleaned_stmt is not None else (cleaned_policy or ''))

    def parse_activity_rules(data: dict[str, str]) -> tuple[dict[str, Any] | None, dict[str, bool] | None]:
        has_json = 'ai_activity_rules' in data
        allowed_fields = {f'activity_{key}' for key in ACTIVITY_RULE_KEYS}
        unknown_fields = sorted(
            field for field in data if field.startswith('activity_') and field not in allowed_fields
        )
        if unknown_fields:
            raise HTTPException(
                400,
                f"Unsupported activity rule field(s): {', '.join(unknown_fields)}. "
                f"Supported fields: {', '.join(sorted(allowed_fields))}.",
            )
        individual: dict[str, bool] = {}
        for key in ACTIVITY_RULE_KEYS:
            field_name = f'activity_{key}'
            if field_name in data:
                raw_field = data[field_name]
                if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_field):
                    raise HTTPException(400, f'Choose allow or disallow for activity rule {key}.')
                raw_val = raw_field.strip().lower()
                if raw_val in ('allow', 'true', 'on', '1', 'yes'):
                    individual[key] = True
                elif raw_val in ('disallow', 'false', 'off', '0', 'no'):
                    individual[key] = False
                else:
                    raise HTTPException(400, f'Choose allow or disallow for activity rule {key}.')
        if has_json and individual:
            raise HTTPException(
                400,
                'Submit either ai_activity_rules JSON or individual activity_* fields, not both.',
            )
        if has_json:
            raw_json = data['ai_activity_rules']
            if len(raw_json) > 50_000:
                raise HTTPException(400, 'AI activity rules payload is too large.')
            try:
                parsed = json.loads(raw_json, parse_constant=reject_json_constant)
                validate_json_depth(parsed, 'AI activity rules')
            except (ValueError, RecursionError):
                raise HTTPException(400, 'AI activity rules must be valid JSON.') from None
            if not isinstance(parsed, dict):
                raise HTTPException(400, 'AI activity rules must be a JSON object.')
            return parsed, None
        if individual:
            return None, individual
        return None, None

    def parse_return_to(data: dict[str, str]) -> tuple[str, bool]:
        target = data.get('return_to', '').strip()
        if target not in ('', 'index', 'detail'):
            raise HTTPException(400, 'Choose a valid page destination.')
        show_archived = data.get('show_archived', '').strip().lower() == 'true'
        return target, show_archived

    def parse_link_chat_ids(data: dict[str, str]) -> list[str]:
        for key in _PARTIAL_LINK_FORM_KEYS:
            if key in data and str(data.get(key) or '').strip():
                raise HTTPException(
                    400,
                    'Selected turns can never be linked. Linking always attaches whole course chats.',
                )
        raw = data.get('link_chat_ids', '')
        if not raw or not raw.strip():
            return []
        seen: set[str] = set()
        result: list[str] = []
        for token in raw.replace(',', '\n').splitlines():
            item = token.strip()
            if not item:
                continue
            try:
                cid = validate_chat_id(item)
            except PrivateChatError as exc:
                raise HTTPException(400, str(exc)) from None
            if cid not in seen:
                seen.add(cid)
                result.append(cid)
        if len(result) > 100:
            raise HTTPException(400, 'Please select 100 or fewer course chats to link at once.')
        return result

    async def render_index(request: Request, *, show_archived: bool = False, message: str = '', error: str = ''):
        courses = await call('list_courses', include_archived=show_archived)
        projects = await call('list_projects', include_archived=show_archived)
        active_courses = [c for c in courses if not c.get('archived')] if show_archived else courses
        course_chats_by_course: dict[str, list[dict[str, Any]]] = {}
        course_chats_unavailable = False
        course_chats_error = ''
        try:
            course_chats_by_course = await run_in_threadpool(list_unlinked_course_chats_by_course, library)
        except (PrivateChatStorageError, OSError, ValueError) as exc:
            course_chats_unavailable = True
            course_chats_error = str(exc)
        return page(
            request,
            'projects.html',
            title='Courses and projects',
            nav='projects',
            courses=courses,
            projects=projects,
            active_courses=active_courses,
            course_chats_by_course=course_chats_by_course,
            course_chats_unavailable=course_chats_unavailable,
            course_chats_error=course_chats_error,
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
        course_chat_retention = evaluate_course_chat_retention(course)
        course_chats: list[dict[str, Any]] = []
        linked_course_chats: list[dict[str, Any]] = []
        course_chats_unavailable = False
        course_chats_error = ''
        try:
            listed = await run_in_threadpool(list_course_chats, library, course['id'], include_linked=True)
            assert isinstance(listed, tuple)
            course_chats, linked_course_chats = listed
        except (PrivateChatStorageError, PrivateChatError, OSError, ValueError) as exc:
            course_chats_unavailable = True
            course_chats_error = str(exc)
        return page(
            request,
            'course.html',
            title=f"{course['title']} ({course['term']})",
            nav='projects',
            course=course,
            projects=projects,
            course_chats=course_chats,
            linked_course_chats=linked_course_chats,
            course_chat_retention=course_chat_retention,
            course_chats_unavailable=course_chats_unavailable,
            course_chats_error=course_chats_error,
            message=message,
            error=error,
        )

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
        return page(
            request,
            'project.html',
            title=project_item['title'],
            nav='projects',
            project=project_item,
            usage_entries=usage_entries,
            work_record=work_record,
            quotation_acknowledgments=quotation_acks,
            message=message,
            error=error,
        )

    async def run_mutation(method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            return await call(method, *args, **kwargs)
        except (ProjectNotFoundError, PrivateChatNotFoundError) as exc:
            raise HTTPException(404, str(exc)) from None
        except (PrivateChatConflictError, WorkRecordIntegrityError) as exc:
            raise HTTPException(409, str(exc)) from None
        except PrivateChatStorageError as exc:
            raise HTTPException(500, str(exc)) from None
        except (PrivateChatError, ValueError) as exc:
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
        _, syllabus_statement = parse_course_syllabus(data)
        citation_style = parse_raw_bounded(data['citation_style'], 80) if 'citation_style' in data else None
        activity_rules, activity_updates = parse_activity_rules(data)
        retain_until = clean(data.get('retain_until', ''), 20) or None
        created = await run_mutation(
            'create_course',
            term=term,
            title=title,
            syllabus_ai_statement=syllabus_statement,
            ai_activity_rules=activity_rules,
            ai_activity_rule_updates=activity_updates,
            citation_style=citation_style,
            retain_until=retain_until,
        )
        return await render_index(
            request,
            show_archived=show_archived,
            message=f"Created course “{created['title']}” ({created['term']}).",
        )

    @app.post('/projects')
    async def create_project(request: Request):
        data = await form(request)
        _, show_archived = parse_return_to(data)
        title = clean(data.get('title', ''), MAX_TITLE)
        description = clean(data.get('description', ''), MAX_DESCRIPTION)
        ai_policy = parse_raw_bounded(data.get('ai_policy', ''), MAX_AI_POLICY)
        citation_style = parse_raw_bounded(data['citation_style'], 80) if 'citation_style' in data else None
        activity_rules, activity_updates = parse_activity_rules(data)
        work_record_enabled = (
            parse_optional_work_record(data['work_record_enabled'])
            if 'work_record_enabled' in data
            else None
        )
        retain_until = clean(data.get('retain_until', ''), 20) or None
        parent = data.get('parent', '').strip()
        course_id: str | None = None
        if data.get('series_id', '').strip():
            raise HTTPException(400, 'Choose a valid Course or standalone project option.')
        if parent:
            if parent == 'standalone':
                pass
            elif parent.startswith('course:'):
                course_id = identifier(parent.removeprefix('course:'))
            else:
                raise HTTPException(400, 'Choose a valid Course or standalone project option.')
        else:
            raw_course = data.get('course_id', '').strip()
            course_id = identifier(raw_course) if raw_course else None
        link_chat_ids = parse_link_chat_ids(data)
        created = await run_mutation(
            'create_project',
            title=title,
            course_id=course_id,
            description=description,
            ai_policy=ai_policy,
            ai_activity_rules=activity_rules,
            ai_activity_rule_updates=activity_updates,
            citation_style=citation_style,
            work_record_enabled=work_record_enabled,
            retain_until=retain_until,
            link_chat_ids=link_chat_ids,
        )
        wr_label = 'work record on' if created.get('work_record_enabled') else 'work record off'
        linked_cnt = len(created.get('linked_chats') or [])
        link_suffix = (
            f' and linked {linked_cnt} course {"chat" if linked_cnt == 1 else "chats"} whole'
            if linked_cnt > 0
            else ''
        )
        return await render_index(
            request,
            show_archived=show_archived,
            message=f"Created project “{created['title']}” ({wr_label}){link_suffix}.",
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
        has_syllabus, syllabus_statement = parse_course_syllabus(data)
        if has_syllabus:
            updates['syllabus_ai_statement'] = syllabus_statement
        if 'citation_style' in data:
            updates['citation_style'] = parse_raw_bounded(data.get('citation_style', ''), 80)
        activity_rules, activity_updates = parse_activity_rules(data)
        if activity_rules is not None:
            updates['ai_activity_rules'] = activity_rules
        elif activity_updates is not None:
            updates['ai_activity_rule_updates'] = activity_updates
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
        activity_rules, activity_updates = parse_activity_rules(data)
        citation_style = parse_raw_bounded(data['citation_style'], 80) if 'citation_style' in data else None
        link_chat_ids = parse_link_chat_ids(data)
        created = await run_mutation(
            'create_project',
            title=clean(data.get('title', ''), MAX_TITLE),
            course_id=identifier(course_id),
            description=clean(data.get('description', ''), MAX_DESCRIPTION),
            ai_policy=parse_raw_bounded(data.get('ai_policy', ''), MAX_AI_POLICY),
            ai_activity_rules=activity_rules,
            ai_activity_rule_updates=activity_updates,
            citation_style=citation_style,
            retain_until=clean(data.get('retain_until', ''), 20) or None,
            link_chat_ids=link_chat_ids,
        )
        linked_cnt = len(created.get('linked_chats') or [])
        link_suffix = (
            f' and linked {linked_cnt} course {"chat" if linked_cnt == 1 else "chats"} whole'
            if linked_cnt > 0
            else ''
        )
        return await render_course(
            request,
            identifier(course_id),
            message=f"Created project “{created['title']}” in this course{link_suffix}.",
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
            updates['description'] = clean(data.get('description', ''), MAX_DESCRIPTION + 300)
        if 'ai_policy' in data:
            updates['ai_policy'] = parse_raw_bounded(data.get('ai_policy', ''), MAX_AI_POLICY)
        if 'citation_style' in data:
            updates['citation_style'] = parse_raw_bounded(data.get('citation_style', ''), 80)
        activity_rules, activity_updates = parse_activity_rules(data)
        if activity_rules is not None:
            updates['ai_activity_rules'] = activity_rules
        elif activity_updates is not None:
            updates['ai_activity_rule_updates'] = activity_updates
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
        course_chat_retention = evaluate_course_chat_retention(course)
        course_chats: list[dict[str, Any]] = []
        linked_course_chats: list[dict[str, Any]] = []
        course_chats_unavailable = False
        course_chats_error = ''
        try:
            listed = await run_in_threadpool(list_course_chats, library, course['id'], include_linked=True)
            assert isinstance(listed, tuple)
            course_chats, linked_course_chats = listed
        except (PrivateChatStorageError, PrivateChatError, OSError, ValueError) as exc:
            course_chats_unavailable = True
            course_chats_error = str(exc)
        return {
            **course,
            'projects': await call('list_projects', course_id=course['id'], include_archived=True),
            'course_chats': course_chats,
            'linked_course_chats': linked_course_chats,
            'course_chat_retention': course_chat_retention,
            'course_chats_unavailable': course_chats_unavailable,
            'course_chats_error': course_chats_error,
        }

    @app.get('/api/projects')
    async def api_projects(
        request: Request,
        include_archived: bool = False,
        course_id: str = Query('', max_length=160),
        standalone: bool = False,
    ) -> Any:
        if 'series_id' in request.query_params:
            raise HTTPException(
                400,
                'Series filtering has been removed. Filter by course_id or standalone instead.',
            )
        try:
            return await call(
                'list_projects',
                include_archived=include_archived,
                course_id=identifier(course_id) if course_id else None,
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
