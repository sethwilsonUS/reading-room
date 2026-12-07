"""CLI commands for Courses and Projects (`library course|project`)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from .agent_checkpoint import assert_author_only_cli, resolve_agent_cli_checkpoint
from .ai_policy import (
    ALL_OVERRIDABLE_POLICY_RULES,
    SUPPORTED_CITATION_STYLES,
    read_strict_text,
    reject_json_constant,
    validate_json_depth,
)
from .projects import REQUIREMENT_LEVELS

MAX_POLICY_FILE_BYTES = 200_000
MAX_RESTRICTIONS_FILE_BYTES = 50_000
MAX_READING_LIST_FILE_BYTES = 1_000_000
STANDALONE_WORK_RECORD_PROMPT = 'Keep a work record for this project?'
STANDALONE_WORK_RECORD_EXPLANATION = (
    'Keeps a dated record of your reading, notes, and AI assistance for this project; you can change it later.'
)
_ACTIVITY_CLI_FLAG_TO_KEY: tuple[tuple[str, str, str], ...] = (
    ('activity_brainstorming', '--brainstorming', 'brainstorming_and_qa'),
    ('activity_outlining', '--outlining', 'outlining'),
    ('activity_draft_feedback', '--draft-feedback', 'draft_feedback'),
    ('activity_writing_paper_text', '--writing-paper-text', 'writing_paper_text'),
)


def _read_text_file(path: Path, *, maximum: int, label: str) -> str:
    content = read_strict_text(path, label, max_bytes=maximum)
    if content is None:
        raise ValueError(f'{label} must be an existing readable file.')
    return content


def _read_reading_list_file(path: Path) -> list[dict[str, Any]]:
    raw = _read_text_file(path, maximum=MAX_READING_LIST_FILE_BYTES, label='Reading list file')
    try:
        data = json.loads(raw, parse_constant=reject_json_constant)
        validate_json_depth(data, 'Reading list file')
    except (ValueError, RecursionError):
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


def _resolve_course_syllabus(args, *, required_absent_default: Any = None) -> Any:
    provided = [
        name
        for name, present in (
            ('--ai-policy', getattr(args, 'ai_policy', None) is not None),
            ('--ai-policy-file', getattr(args, 'ai_policy_file', None) is not None),
            ('--syllabus-ai-statement', getattr(args, 'syllabus_ai_statement', None) is not None),
            ('--syllabus-ai-statement-file', getattr(args, 'syllabus_ai_statement_file', None) is not None),
        )
        if present
    ]
    if len(provided) > 1:
        raise ValueError(
            'Use only one of --ai-policy, --ai-policy-file, '
            '--syllabus-ai-statement, or --syllabus-ai-statement-file.'
        )
    if getattr(args, 'syllabus_ai_statement_file', None) is not None:
        return _read_text_file(
            args.syllabus_ai_statement_file,
            maximum=MAX_POLICY_FILE_BYTES,
            label='Syllabus AI statement file',
        )
    if getattr(args, 'syllabus_ai_statement', None) is not None:
        return args.syllabus_ai_statement
    if getattr(args, 'ai_policy_file', None) is not None:
        return _read_text_file(args.ai_policy_file, maximum=MAX_POLICY_FILE_BYTES, label='AI policy file')
    if getattr(args, 'ai_policy', None) is not None:
        return args.ai_policy
    return required_absent_default


def _resolve_activity_rules(args) -> tuple[dict[str, Any] | None, dict[str, bool] | None]:
    raw_str = getattr(args, 'activity_rules', None)
    raw_file = getattr(args, 'activity_rules_file', None)
    if raw_str is not None and raw_file is not None:
        raise ValueError('Use either --activity-rules or --activity-rules-file, not both.')
    individual: dict[str, bool] = {}
    for attr, _flag, key in _ACTIVITY_CLI_FLAG_TO_KEY:
        val = getattr(args, attr, None)
        if val is not None:
            individual[key] = val == 'allow'
    if (raw_str is not None or raw_file is not None) and individual:
        raise ValueError(
            'Use either --activity-rules/--activity-rules-file or individual '
            'activity flags (--brainstorming, --outlining, --draft-feedback, --writing-paper-text), not both.'
        )
    if raw_file is not None:
        raw_str = _read_text_file(raw_file, maximum=MAX_RESTRICTIONS_FILE_BYTES, label='AI activity rules file')
    if raw_str is not None:
        try:
            parsed = json.loads(raw_str, parse_constant=reject_json_constant)
            validate_json_depth(parsed, 'AI activity rules')
        except (ValueError, RecursionError):
            raise ValueError('AI activity rules must be valid JSON.') from None
        if not isinstance(parsed, dict):
            raise ValueError('AI activity rules must be a JSON object.')
        return parsed, None
    if individual:
        return None, individual
    return None, None


def _reject_disallowed_policy_flags(args, *, action: str, check_syllabus: bool) -> None:
    if action in ('create', 'update'):
        return
    bad: list[str] = []
    if check_syllabus:
        if getattr(args, 'syllabus_ai_statement', None) is not None:
            bad.append('--syllabus-ai-statement')
        if getattr(args, 'syllabus_ai_statement_file', None) is not None:
            bad.append('--syllabus-ai-statement-file')
    if getattr(args, 'citation_style', None) is not None:
        bad.append('--citation-style')
    if getattr(args, 'activity_rules', None) is not None:
        bad.append('--activity-rules')
    if getattr(args, 'activity_rules_file', None) is not None:
        bad.append('--activity-rules-file')
    for attr, flag, _key in _ACTIVITY_CLI_FLAG_TO_KEY:
        if getattr(args, attr, None) is not None:
            bad.append(flag)
    if bad:
        raise ValueError(f"Option(s) {', '.join(bad)} can only be used with create or update.")


def _resolve_ai_restrictions(args) -> dict[str, Any] | None:
    raw_str = getattr(args, 'ai_restrictions', None)
    raw_file = getattr(args, 'ai_restrictions_file', None)
    if raw_str is not None and raw_file is not None:
        raise ValueError('Use either --ai-restrictions or --ai-restrictions-file, not both.')
    if raw_file is not None:
        raw_str = _read_text_file(raw_file, maximum=MAX_RESTRICTIONS_FILE_BYTES, label='AI restrictions file')
    if raw_str is None:
        return None
    try:
        parsed = json.loads(raw_str, parse_constant=reject_json_constant)
        validate_json_depth(parsed, 'AI policy restrictions')
    except (ValueError, RecursionError):
        raise ValueError('AI policy restrictions must be valid JSON.') from None
    if not isinstance(parsed, dict):
        raise ValueError('AI policy restrictions must be a JSON object.')
    return parsed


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
    course.add_argument('--ai-policy', default=None, help='Pasted syllabus AI statement / Project AI policy text')
    course.add_argument('--ai-policy-file', type=Path, default=None, help='UTF-8 text file with syllabus AI statement text')
    course.add_argument('--syllabus-ai-statement', default=None, help='Pasted syllabus AI policy wording for this Course')
    course.add_argument('--syllabus-ai-statement-file', type=Path, default=None, help='UTF-8 text file with syllabus AI policy wording for this Course')
    course.add_argument(
        '--citation-style',
        default=None,
        help=f"Required citation style for this Course (supported: {', '.join(SUPPORTED_CITATION_STYLES)}; more styles planned)",
    )
    course.add_argument('--ai-restrictions', default=None, help='JSON object of code-enforced tool AI policy restrictions (replaces stored restrictions)')
    course.add_argument('--ai-restrictions-file', type=Path, default=None, help='UTF-8 JSON file with code-enforced tool AI policy restrictions')
    course.add_argument('--activity-rules', default=None, help='JSON object of chat-activity rules (instructions the assistant follows; replaces stored activity rules and reverts omitted keys to defaults; use individual flags for partial updates)')
    course.add_argument('--activity-rules-file', type=Path, default=None, help='UTF-8 JSON file with chat-activity rules (instructions the assistant follows; replaces stored activity rules and reverts omitted keys to defaults)')
    course.add_argument('--brainstorming', dest='activity_brainstorming', choices=['allow', 'disallow'], default=None, help='Set Brainstorming and Q&A activity rule (instruction the assistant follows; Course default: allow)')
    course.add_argument('--outlining', dest='activity_outlining', choices=['allow', 'disallow'], default=None, help='Set Outlining activity rule (instruction the assistant follows; Course default: disallow)')
    course.add_argument('--draft-feedback', dest='activity_draft_feedback', choices=['allow', 'disallow'], default=None, help='Set Feedback on your draft activity rule (instruction the assistant follows; Course default: allow)')
    course.add_argument('--writing-paper-text', dest='activity_writing_paper_text', choices=['allow', 'disallow'], default=None, help='Set Writing text for your paper activity rule (instruction the assistant follows; Course default: disallow)')
    course_retain = course.add_mutually_exclusive_group()
    course_retain.add_argument('--retain-until', default=None, help='Optional YYYY-MM-DD end of the course work-record retention window (never auto-deletes)')
    course_retain.add_argument('--clear-retain-until', action='store_true', help='Clear the course work-record retention end date (update only)')
    course.add_argument('--reading-list-file', type=Path, default=None, help='JSON list of initial reading entries for create')
    course.add_argument('--reading-id', default=None, help='Reading list entry ID for reading-update/reading-remove')
    course.add_argument('--author', default=None, help='Reading list entry author')
    course.add_argument('--edition', default=None, help='Reading list entry edition')
    course.add_argument('--isbn', default=None, help='Reading list entry ISBN')
    course.add_argument('--requirement', choices=list(REQUIREMENT_LEVELS), default=None, help='Whether a reading is required or recommended')
    course.add_argument('--include-archived', action='store_true', help='Include archived courses when listing')
    course.add_argument('--with-holdings', action='store_true', help='With course show: match reading list entries against local holdings (read-only)')

    project = subparsers.add_parser(
        'project',
        help='Create, list, rename, update, or archive a Project (standalone or inside a Course)',
    )
    project.add_argument(
        'action',
        nargs='?',
        choices=['list', 'show', 'create', 'rename', 'update', 'archive', 'unarchive',
                 'ai-policy', 'override-add', 'override-revoke'],
        default='list',
    )
    project.add_argument('id', nargs='?', help='Project ID')
    project.add_argument('--title', default=None, help='Project title')
    project.add_argument('--description', default=None, help='Optional project description')
    parent = project.add_mutually_exclusive_group()
    parent.add_argument('--course', dest='course_id', default=None, help='Parent Course ID')
    parent.add_argument('--standalone', action='store_true', help='Standalone project (filter for list; detach parent for update)')
    project_wr = project.add_mutually_exclusive_group()
    project_wr.add_argument('--work-record', dest='work_record_mode', action='store_const', const='on', default=None, help='Keep a Project work record for this Project (default: on for Course projects, off for standalone)')
    project_wr.add_argument('--no-work-record', dest='work_record_mode', action='store_const', const='off', help='Keep Project work record off for this Project')
    project_wr.add_argument('--work-record-default', dest='work_record_mode', action='store_const', const='default', help='Follow default for Project work record (update only)')
    project.add_argument('--ai-policy', default=None, help='Optional Project AI policy note')
    project.add_argument('--ai-policy-file', type=Path, default=None, help='UTF-8 text file with Project AI policy note')
    project.add_argument(
        '--citation-style',
        default=None,
        help=f"Citation style for standalone projects (supported: {', '.join(SUPPORTED_CITATION_STYLES)}; Course projects use their Course setting; more styles planned)",
    )
    project.add_argument('--ai-restrictions', default=None, help='JSON object of code-enforced tool AI policy restrictions (replaces stored restrictions)')
    project.add_argument('--ai-restrictions-file', type=Path, default=None, help='UTF-8 JSON file with code-enforced tool AI policy restrictions')
    project.add_argument('--activity-rules', default=None, help='JSON object of project chat-activity rules (instructions the assistant follows; replaces stored project activity rules and reverts omitted keys to defaults; can narrow Course policy, never broaden it; use individual flags for partial updates)')
    project.add_argument('--activity-rules-file', type=Path, default=None, help='UTF-8 JSON file with project chat-activity rules (instructions the assistant follows; replaces stored project activity rules and reverts omitted keys to defaults)')
    project.add_argument('--brainstorming', dest='activity_brainstorming', choices=['allow', 'disallow'], default=None, help='Set Brainstorming and Q&A activity rule (instruction the assistant follows)')
    project.add_argument('--outlining', dest='activity_outlining', choices=['allow', 'disallow'], default=None, help='Set Outlining activity rule (instruction the assistant follows)')
    project.add_argument('--draft-feedback', dest='activity_draft_feedback', choices=['allow', 'disallow'], default=None, help='Set Feedback on your draft activity rule (instruction the assistant follows)')
    project.add_argument('--writing-paper-text', dest='activity_writing_paper_text', choices=['allow', 'disallow'], default=None, help='Set Writing text for your paper activity rule (instruction the assistant follows)')
    project.add_argument('--rule', default=None, help='Project AI policy rule to override (supported: ' + ', '.join(ALL_OVERRIDABLE_POLICY_RULES) + ')')
    project.add_argument('--reason', default=None, help='Author-recorded reason for adding or revoking a Project AI policy override')
    project.add_argument('--override-id', default=None, help='Override ID for override-revoke')
    project.add_argument('--actor-name', default='Author', help='Author display name recorded on a Project AI policy override')
    project_retain = project.add_mutually_exclusive_group()
    project_retain.add_argument('--retain-until', default=None, help='Optional YYYY-MM-DD end of this project work-record retention window (never auto-deletes)')
    project_retain.add_argument('--clear-retain-until', action='store_true', help='Clear this project work-record retention override (update only)')
    project_assistive = project.add_mutually_exclusive_group()
    project_assistive.add_argument(
        '--include-assistive-tech',
        dest='include_assistive_tech',
        action='store_true',
        default=None,
        help='Include and remember the optional assistive-technology disclosure sentence (update only)',
    )
    project_assistive.add_argument(
        '--no-include-assistive-tech',
        dest='include_assistive_tech',
        action='store_false',
        help='Omit and remember omitting the optional assistive-technology disclosure sentence (update only)',
    )
    project.add_argument('--include-archived', action='store_true', help='Include archived projects when listing')

    return subparsers


def _run_course(lib, args):
    action = args.action
    if action not in ('list', 'show'):
        assert_author_only_cli(f'course {action}', action_label='modifying Course records or AI policies')
    if getattr(args, 'retain_until', None) is not None and getattr(args, 'clear_retain_until', False):
        raise ValueError('Use either --retain-until or --clear-retain-until, not both.')
    if getattr(args, 'clear_retain_until', False) and action != 'update':
        raise ValueError('--clear-retain-until can only be used with update.')
    if getattr(args, 'with_holdings', False) and action != 'show':
        raise ValueError('--with-holdings can only be used with show.')
    _reject_disallowed_policy_flags(args, action=action, check_syllabus=True)
    if action == 'list':
        return lib.list_courses(include_archived=args.include_archived)
    if action == 'create':
        if args.term is None:
            raise ValueError('Provide --term when creating a course.')
        if args.title is None:
            raise ValueError('Provide --title when creating a course.')
        policy = _resolve_course_syllabus(args, required_absent_default='')
        restrictions = _resolve_ai_restrictions(args)
        activity_rules, activity_updates = _resolve_activity_rules(args)
        readings = _read_reading_list_file(args.reading_list_file) if args.reading_list_file else None
        return lib.create_course(
            term=args.term,
            title=args.title,
            syllabus_ai_statement=policy,
            ai_policy_restrictions=restrictions,
            ai_activity_rules=activity_rules,
            ai_activity_rule_updates=activity_updates,
            citation_style=args.citation_style,
            reading_list=readings,
            retain_until=args.retain_until,
        )
    course_id = _require_id(args.id, 'course')
    if action == 'show':
        course = lib.course(course_id, with_holdings=bool(getattr(args, 'with_holdings', False)))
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
        policy = _resolve_course_syllabus(args, required_absent_default=None)
        if policy is not None:
            updates['syllabus_ai_statement'] = policy
        restrictions = _resolve_ai_restrictions(args)
        if restrictions is not None:
            updates['ai_policy_restrictions'] = restrictions
        activity_rules, activity_updates = _resolve_activity_rules(args)
        if activity_rules is not None:
            updates['ai_activity_rules'] = activity_rules
        elif activity_updates is not None:
            updates['ai_activity_rule_updates'] = activity_updates
        if args.citation_style is not None:
            updates['citation_style'] = args.citation_style
        if args.retain_until is not None:
            updates['retain_until'] = args.retain_until
        elif args.clear_retain_until:
            updates['retain_until'] = None
        if not updates:
            raise ValueError(
                'Provide at least one field to update (--title, --term, --syllabus-ai-statement, '
                '--syllabus-ai-statement-file, --ai-policy, --ai-policy-file, --citation-style, '
                '--ai-restrictions, --ai-restrictions-file, --activity-rules, --activity-rules-file, '
                '--brainstorming, --outlining, --draft-feedback, --writing-paper-text, '
                '--retain-until, or --clear-retain-until).'
            )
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


def _prompt_standalone_work_record() -> bool | None:
    print(STANDALONE_WORK_RECORD_EXPLANATION, file=sys.stderr)
    sys.stderr.write(f'{STANDALONE_WORK_RECORD_PROMPT} [y/N]: ')
    sys.stderr.flush()
    try:
        raw = input('').strip().lower()
    except EOFError:
        return None
    if raw in ('', 'n', 'no'):
        return None
    if raw in ('y', 'yes'):
        return True
    raise ValueError('Answer yes or no, or pass --work-record or --no-work-record.')


def _run_project(lib, args):
    action = args.action
    if action not in ('list', 'show', 'ai-policy'):
        assert_author_only_cli(
            f'project {action}',
            action_label='modifying Project records, AI policies, or overrides',
        )
    if getattr(args, 'retain_until', None) is not None and getattr(args, 'clear_retain_until', False):
        raise ValueError('Use either --retain-until or --clear-retain-until, not both.')
    if getattr(args, 'clear_retain_until', False) and action != 'update':
        raise ValueError('--clear-retain-until can only be used with update.')
    if getattr(args, 'with_holdings', False) and action != 'show':
        raise ValueError('--with-holdings can only be used with show.')
    _reject_disallowed_policy_flags(args, action=action, check_syllabus=False)
    if action == 'list':
        return lib.list_projects(
            include_archived=args.include_archived,
            course_id=args.course_id,
            standalone=args.standalone,
        )
    if action == 'create':
        if args.title is None:
            raise ValueError('Provide --title when creating a project.')
        if args.work_record_mode == 'default':
            raise ValueError('--work-record-default can only be used with update.')
        policy = _resolve_ai_policy(args, required_absent_default='')
        restrictions = _resolve_ai_restrictions(args)
        activity_rules, activity_updates = _resolve_activity_rules(args)
        work_record_opt: bool | None = None
        if args.work_record_mode == 'on':
            work_record_opt = True
        elif args.work_record_mode == 'off':
            work_record_opt = False
        elif args.course_id is None and not getattr(args, 'json', False) and sys.stdin.isatty():
            work_record_opt = _prompt_standalone_work_record()
        return lib.create_project(
            title=args.title,
            course_id=args.course_id,
            description=args.description or '',
            ai_policy=policy,
            ai_policy_restrictions=restrictions,
            ai_activity_rules=activity_rules,
            ai_activity_rule_updates=activity_updates,
            citation_style=args.citation_style,
            work_record_enabled=work_record_opt,
            retain_until=args.retain_until,
        )
    project_id = _require_id(args.id, 'project')
    if action == 'show':
        checkpoint = resolve_agent_cli_checkpoint(lib, project_id=project_id, command_name='project show')
        if checkpoint is not None:
            checkpoint.enforce_project_policy('project show')
            project = lib.project(project_id)
            shared_budget: dict[str, int] = {}
            shared_blocks: dict[str, int] = {}
            usage_items = lib.usage(limit=50, project_id=project_id)
            wr_snapshot = lib.project_work_record(project_id)
            from .agent_checkpoint import _LazySelectionCache

            shared_selections = _LazySelectionCache(lib)
            return {
                **project,
                'usage_entries': checkpoint.apply_usage_list_bounds(
                    usage_items,
                    work_used_chars=shared_budget,
                    work_used_blocks=shared_blocks,
                    selections_by_id=shared_selections,
                ),
                'work_record': checkpoint.apply_work_record_bounds(
                    wr_snapshot,
                    work_used_chars=shared_budget,
                    work_used_blocks=shared_blocks,
                    selections_by_id=shared_selections,
                ),
            }
        project = lib.project(project_id)
        return {
            **project,
            'usage_entries': lib.usage(limit=50, project_id=project_id),
            'work_record': lib.project_work_record(project_id),
        }
    if action == 'ai-policy':
        return lib.project_ai_policy(project_id)
    if action == 'override-add':
        if not args.rule:
            raise ValueError('Provide --rule naming the Project AI policy restriction to override.')
        if not args.reason or not args.reason.strip():
            raise ValueError('Provide --reason explaining why the author is overriding this Project AI policy rule.')
        return lib.record_project_ai_override(
            project_id,
            rule=args.rule,
            reason=args.reason,
            actor_name=args.actor_name,
            producer='reading_room_cli',
        )
    if action == 'override-revoke':
        override_id = _require_id(args.override_id, 'policy override (--override-id)')
        return lib.revoke_project_ai_override(
            project_id,
            override_id,
            reason=args.reason or '',
            actor_name=args.actor_name,
            producer='reading_room_cli',
        )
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
        restrictions = _resolve_ai_restrictions(args)
        if restrictions is not None:
            updates['ai_policy_restrictions'] = restrictions
        activity_rules, activity_updates = _resolve_activity_rules(args)
        if activity_rules is not None:
            updates['ai_activity_rules'] = activity_rules
        elif activity_updates is not None:
            updates['ai_activity_rule_updates'] = activity_updates
        if args.citation_style is not None:
            updates['citation_style'] = args.citation_style
        if args.course_id is not None:
            updates['course_id'] = args.course_id
        elif args.standalone:
            updates['course_id'] = None
        if args.retain_until is not None:
            updates['retain_until'] = args.retain_until
        elif args.clear_retain_until:
            updates['retain_until'] = None
        if args.work_record_mode is not None:
            desired: bool | None = True if args.work_record_mode == 'on' else (False if args.work_record_mode == 'off' else None)
            updates['work_record_enabled'] = desired
            updates['producer'] = 'reading_room_cli'
        if getattr(args, 'include_assistive_tech', None) is not None:
            updates['include_assistive_technology_disclosure'] = bool(args.include_assistive_tech)
        if not updates:
            raise ValueError(
                'Provide at least one field to update (--title, --description, --course, --standalone, '
                '--ai-policy, --ai-policy-file, --citation-style, --ai-restrictions, --ai-restrictions-file, '
                '--activity-rules, --activity-rules-file, --brainstorming, --outlining, --draft-feedback, '
                '--writing-paper-text, --retain-until, --clear-retain-until, --work-record, --no-work-record, '
                '--work-record-default, --include-assistive-tech, or --no-include-assistive-tech).'
            )
        return lib.update_project(project_id, **updates)
    if action == 'archive':
        return lib.archive_project(project_id)
    if action == 'unarchive':
        return lib.unarchive_project(project_id)
    raise ValueError('Unknown project action.')


def run(lib, args):
    if args.command == 'course':
        return _run_course(lib, args)
    if args.command == 'project':
        return _run_project(lib, args)
    raise ValueError('Unknown project command.')
