"""CLI commands for Courses, Series, and Projects (`library course|series|project`)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .projects import REQUIREMENT_LEVELS

MAX_POLICY_FILE_BYTES = 200_000
MAX_READING_LIST_FILE_BYTES = 1_000_000


def _read_text_file(path: Path, *, maximum: int, label: str) -> str:
    if not path.is_file():
        raise ValueError(f'{label} must be an existing readable file.')
    if path.stat().st_size > maximum:
        raise ValueError(f'{label} must be at most {maximum:,} bytes.')
    try:
        return path.read_text(encoding='utf-8')
    except UnicodeDecodeError:
        raise ValueError(f'{label} must be UTF-8 text.') from None


def _read_reading_list_file(path: Path) -> list[dict[str, Any]]:
    raw = _read_text_file(path, maximum=MAX_READING_LIST_FILE_BYTES, label='Reading list file')
    try:
        data = json.loads(raw)
    except ValueError:
        raise ValueError('Reading list file must contain valid JSON.') from None
    if not isinstance(data, list):
        raise ValueError('Reading list file must contain a JSON list of reading entries.')
    return data


def _require_id(value: str | None, label: str) -> str:
    if not value:
        raise ValueError(f'Provide the {label} ID.')
    return value


def _resolve_ai_policy(args, *, required_absent_default: Any = None) -> Any:
    if getattr(args, 'ai_policy', None) is not None and getattr(args, 'ai_policy_file', None) is not None:
        raise ValueError('Use either --ai-policy or --ai-policy-file, not both.')
    if getattr(args, 'ai_policy_file', None) is not None:
        return _read_text_file(args.ai_policy_file, maximum=MAX_POLICY_FILE_BYTES, label='AI policy file')
    if getattr(args, 'ai_policy', None) is not None:
        return args.ai_policy
    return required_absent_default


def add_parsers(subparsers):
    course = subparsers.add_parser(
        'course',
        help='Create, list, rename, update, or archive a Course (term, AI policy, and reading list)',
    )
    course.add_argument(
        'action',
        nargs='?',
        choices=['list', 'show', 'create', 'rename', 'update', 'archive', 'unarchive',
                 'reading-add', 'reading-update', 'reading-remove'],
        default='list',
    )
    course.add_argument('id', nargs='?', help='Course ID')
    course.add_argument('--term', default=None, help='Course term, such as Spring 2027')
    course.add_argument('--title', default=None, help='Course title (or reading title for reading-add/reading-update)')
    course.add_argument('--ai-policy', default=None, help='Pasted syllabus Project AI policy text')
    course.add_argument('--ai-policy-file', type=Path, default=None, help='UTF-8 text file with syllabus Project AI policy text')
    course.add_argument('--reading-list-file', type=Path, default=None, help='JSON list of initial reading entries for create')
    course.add_argument('--reading-id', default=None, help='Reading list entry ID for reading-update/reading-remove')
    course.add_argument('--author', default=None, help='Reading list entry author')
    course.add_argument('--edition', default=None, help='Reading list entry edition')
    course.add_argument('--isbn', default=None, help='Reading list entry ISBN')
    course.add_argument('--requirement', choices=list(REQUIREMENT_LEVELS), default=None, help='Whether a reading is required or recommended')
    course.add_argument('--include-archived', action='store_true', help='Include archived courses when listing')

    series = subparsers.add_parser(
        'series',
        help='Create, list, rename, update, or archive a Series (recurring work without a syllabus)',
    )
    series.add_argument(
        'action',
        nargs='?',
        choices=['list', 'show', 'create', 'rename', 'update', 'archive', 'unarchive'],
        default='list',
    )
    series.add_argument('id', nargs='?', help='Series ID')
    series.add_argument('--title', default=None, help='Series title')
    series.add_argument('--description', default=None, help='Optional series description')
    series_wr = series.add_mutually_exclusive_group()
    series_wr.add_argument('--work-record', dest='work_record', action='store_true', default=None, help='Enable Project work records by default for projects in this Series')
    series_wr.add_argument('--no-work-record', dest='work_record', action='store_false', help='Keep Project work records off by default for projects in this Series')
    series.add_argument('--include-archived', action='store_true', help='Include archived series when listing')

    project = subparsers.add_parser(
        'project',
        help='Create, list, rename, update, or archive a Project (standalone or inside a Course or Series)',
    )
    project.add_argument(
        'action',
        nargs='?',
        choices=['list', 'show', 'create', 'rename', 'update', 'archive', 'unarchive'],
        default='list',
    )
    project.add_argument('id', nargs='?', help='Project ID')
    project.add_argument('--title', default=None, help='Project title')
    project.add_argument('--description', default=None, help='Optional project description')
    parent = project.add_mutually_exclusive_group()
    parent.add_argument('--course', dest='course_id', default=None, help='Parent Course ID')
    parent.add_argument('--series', dest='series_id', default=None, help='Parent Series ID')
    parent.add_argument('--standalone', action='store_true', help='Standalone project (filter for list; detach parent for update)')
    project_wr = project.add_mutually_exclusive_group()
    project_wr.add_argument('--work-record', dest='work_record_mode', action='store_const', const='on', default=None, help='Enable Project work record for this Project')
    project_wr.add_argument('--no-work-record', dest='work_record_mode', action='store_const', const='off', help='Disable Project work record for this Project')
    project_wr.add_argument('--work-record-default', dest='work_record_mode', action='store_const', const='default', help='Follow parent default for Project work record (update only)')
    project.add_argument('--ai-policy', default=None, help='Optional Project AI policy note')
    project.add_argument('--ai-policy-file', type=Path, default=None, help='UTF-8 text file with Project AI policy note')
    project.add_argument('--include-archived', action='store_true', help='Include archived projects when listing')

    return subparsers


def _run_course(lib, args):
    action = args.action
    if action == 'list':
        return lib.list_courses(include_archived=args.include_archived)
    if action == 'create':
        if args.term is None:
            raise ValueError('Provide --term when creating a course.')
        if args.title is None:
            raise ValueError('Provide --title when creating a course.')
        policy = _resolve_ai_policy(args, required_absent_default='')
        readings = _read_reading_list_file(args.reading_list_file) if args.reading_list_file else None
        return lib.create_course(term=args.term, title=args.title, ai_policy=policy, reading_list=readings)
    course_id = _require_id(args.id, 'course')
    if action == 'show':
        course = lib.course(course_id)
        return {**course, 'projects': lib.list_projects(course_id=course_id, include_archived=True)}
    if action == 'rename':
        if args.title is None:
            raise ValueError('Provide --title when renaming a course.')
        return lib.rename_course(course_id, args.title)
    if action == 'update':
        updates: dict[str, Any] = {}
        if args.title is not None:
            updates['title'] = args.title
        if args.term is not None:
            updates['term'] = args.term
        policy = _resolve_ai_policy(args, required_absent_default=None)
        if policy is not None:
            updates['ai_policy'] = policy
        if not updates:
            raise ValueError('Provide at least one field to update (--title, --term, --ai-policy, or --ai-policy-file).')
        return lib.update_course(course_id, **updates)
    if action == 'archive':
        return lib.archive_course(course_id)
    if action == 'unarchive':
        return lib.unarchive_course(course_id)
    if action == 'reading-add':
        if args.title is None:
            raise ValueError('Provide --title for the reading list entry.')
        return lib.add_course_reading(
            course_id,
            title=args.title,
            author=args.author or '',
            edition=args.edition or '',
            isbn=args.isbn or '',
            requirement=args.requirement or 'required',
        )
    if action == 'reading-update':
        reading_id = _require_id(args.reading_id, 'reading list entry (--reading-id)')
        updates = {}
        for key in ('title', 'author', 'edition', 'isbn', 'requirement'):
            value = getattr(args, key)
            if value is not None:
                updates[key] = value
        if not updates:
            raise ValueError('Provide at least one reading field to update (--title, --author, --edition, --isbn, --requirement).')
        return lib.update_course_reading(course_id, reading_id, **updates)
    if action == 'reading-remove':
        reading_id = _require_id(args.reading_id, 'reading list entry (--reading-id)')
        return lib.remove_course_reading(course_id, reading_id)
    raise ValueError('Unknown course action.')


def _run_series(lib, args):
    action = args.action
    if action == 'list':
        return lib.list_series(include_archived=args.include_archived)
    if action == 'create':
        if args.title is None:
            raise ValueError('Provide --title when creating a series.')
        return lib.create_series(
            title=args.title,
            description=args.description or '',
            work_record_enabled=bool(args.work_record) if args.work_record is not None else False,
        )
    series_id = _require_id(args.id, 'series')
    if action == 'show':
        series = lib.series(series_id)
        return {**series, 'projects': lib.list_projects(series_id=series_id, include_archived=True)}
    if action == 'rename':
        if args.title is None:
            raise ValueError('Provide --title when renaming a series.')
        return lib.rename_series(series_id, args.title)
    if action == 'update':
        updates: dict[str, Any] = {}
        if args.title is not None:
            updates['title'] = args.title
        if args.description is not None:
            updates['description'] = args.description
        if args.work_record is not None:
            updates['work_record_enabled'] = args.work_record
        if not updates:
            raise ValueError('Provide at least one field to update (--title, --description, --work-record, or --no-work-record).')
        return lib.update_series(series_id, **updates)
    if action == 'archive':
        return lib.archive_series(series_id)
    if action == 'unarchive':
        return lib.unarchive_series(series_id)
    raise ValueError('Unknown series action.')


def _run_project(lib, args):
    action = args.action
    if action == 'list':
        return lib.list_projects(
            include_archived=args.include_archived,
            course_id=args.course_id,
            series_id=args.series_id,
            standalone=args.standalone,
        )
    if action == 'create':
        if args.title is None:
            raise ValueError('Provide --title when creating a project.')
        policy = _resolve_ai_policy(args, required_absent_default='')
        work_record_opt: bool | None = None
        if args.work_record_mode == 'on':
            work_record_opt = True
        elif args.work_record_mode == 'off':
            work_record_opt = False
        return lib.create_project(
            title=args.title,
            course_id=args.course_id,
            series_id=args.series_id,
            description=args.description or '',
            ai_policy=policy,
            work_record_enabled=work_record_opt,
        )
    project_id = _require_id(args.id, 'project')
    if action == 'show':
        project = lib.project(project_id)
        return {
            **project,
            'usage_entries': lib.usage(limit=50, project_id=project_id),
            'work_record': lib.project_work_record(project_id),
        }
    if action == 'rename':
        if args.title is None:
            raise ValueError('Provide --title when renaming a project.')
        return lib.rename_project(project_id, args.title)
    if action == 'update':
        updates: dict[str, Any] = {}
        if args.title is not None:
            updates['title'] = args.title
        if args.description is not None:
            updates['description'] = args.description
        policy = _resolve_ai_policy(args, required_absent_default=None)
        if policy is not None:
            updates['ai_policy'] = policy
        if args.course_id is not None:
            updates['course_id'] = args.course_id
        elif args.series_id is not None:
            updates['series_id'] = args.series_id
        elif args.standalone:
            updates['course_id'] = None
            updates['series_id'] = None
        if not updates and args.work_record_mode is None:
            raise ValueError('Provide at least one field to update (--title, --description, --course, --series, --standalone, --ai-policy, --ai-policy-file, --work-record, --no-work-record, or --work-record-default).')
        if args.work_record_mode is not None:
            current = lib.project(project_id)
            if current.get('archived'):
                raise ValueError('Restore this archived project before changing its Project work record setting.')
            verification = lib.verify_work_record(project_id)
            if not verification['valid']:
                from .work_record import WorkRecordIntegrityError
                first_msg = verification['issues'][0]['message'] if verification['issues'] else 'Hash-chain verification failed.'
                raise WorkRecordIntegrityError(
                    f'Cannot change recording state on a tampered Project work record: {first_msg}',
                )
        updated = lib.update_project(project_id, **updates) if updates else lib.project(project_id)
        if args.work_record_mode is not None:
            desired: bool | None = True if args.work_record_mode == 'on' else (False if args.work_record_mode == 'off' else None)
            updated = lib.set_project_work_record(project_id, enabled=desired, producer='reading_room_cli')['project']
        return updated
    if action == 'archive':
        return lib.archive_project(project_id)
    if action == 'unarchive':
        return lib.unarchive_project(project_id)
    raise ValueError('Unknown project action.')


def run(lib, args):
    if args.command == 'course':
        return _run_course(lib, args)
    if args.command == 'series':
        return _run_series(lib, args)
    if args.command == 'project':
        return _run_project(lib, args)
    raise ValueError('Unknown project command.')
