"""CLI commands for Project work records (`library work-record`)."""
from __future__ import annotations

import ctypes
import errno
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

from .agent_checkpoint import assert_author_only_cli, resolve_agent_cli_checkpoint
from .ai_policy import read_strict_text, validate_json_depth
from .work_record import ACTOR_KINDS, Actor, CATEGORIES

MAX_TEXT_FILE_BYTES = 200_000
_DARWIN_RENAME_EXCL = 0x00000004
_LINUX_AT_FDCWD = -100
_LINUX_RENAME_NOREPLACE = 1


def _atomic_rename_no_clobber(src: str, dst: Path) -> None:
    """Atomically publish ``src`` to ``dst`` without overwriting, or raise OSError(EOPNOTSUPP)."""
    src_b = os.fsencode(src)
    dst_b = os.fsencode(dst)
    if sys.platform == 'darwin':
        libc = ctypes.CDLL(None, use_errno=True)
        fn = getattr(libc, 'renamex_np', None)
        if fn is None:
            raise OSError(errno.EOPNOTSUPP, 'Atomic no-clobber rename is unavailable.')
        fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        if fn(src_b, dst_b, _DARWIN_RENAME_EXCL) != 0:
            err = ctypes.get_errno()
            if err == errno.EEXIST:
                raise FileExistsError(err, os.strerror(err), str(dst))
            raise OSError(err, os.strerror(err))
        return
    if sys.platform.startswith('linux'):
        libc = ctypes.CDLL(None, use_errno=True)
        fn = getattr(libc, 'renameat2', None)
        if fn is None:
            raise OSError(errno.EOPNOTSUPP, 'Atomic no-clobber rename is unavailable.')
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        fn.restype = ctypes.c_int
        if fn(_LINUX_AT_FDCWD, src_b, _LINUX_AT_FDCWD, dst_b, _LINUX_RENAME_NOREPLACE) != 0:
            err = ctypes.get_errno()
            if err == errno.EEXIST:
                raise FileExistsError(err, os.strerror(err), str(dst))
            raise OSError(err, os.strerror(err))
        return
    raise OSError(errno.EOPNOTSUPP, 'Atomic no-clobber rename is unavailable on this platform.')


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f'Invalid JSON constant {token!r}.')


def _read_text_file(path: Path, *, label: str) -> str:
    content = read_strict_text(path, label, max_bytes=MAX_TEXT_FILE_BYTES)
    if content is None:
        raise ValueError(f'{label} must be an existing readable file.')
    return content


def _write_export_file(path: Path, content: str) -> int:
    resolved = path.expanduser()
    if resolved.is_symlink() or resolved.is_dir():
        raise ValueError('Export --output must point to a new ordinary file path, not a directory or link.')
    if resolved.exists():
        raise ValueError(
            f'Export destination already exists ({resolved}). Choose a new file path instead of overwriting an existing file.'
        )
    resolved.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode('utf-8')
    fd, temp_name = tempfile.mkstemp(prefix='.' + resolved.name + '.', dir=resolved.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp_name, resolved)
        except FileExistsError:
            raise ValueError(
                f'Export destination already exists ({resolved}). Choose a new file path instead of overwriting an existing file.'
            ) from None
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV):
                raise
            try:
                _atomic_rename_no_clobber(temp_name, resolved)
            except FileExistsError:
                raise ValueError(
                    f'Export destination already exists ({resolved}). Choose a new file path instead of overwriting an existing file.'
                ) from None
            except OSError as rename_exc:
                if rename_exc.errno in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.EINVAL, errno.ENOSYS):
                    raise ValueError(
                        f'Cannot atomically write export without overwriting on this filesystem ({resolved}). '
                        'Choose a local filesystem path or omit --output to write to stdout.'
                    ) from None
                raise
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return len(raw)


def add_parsers(subparsers):
    wr = subparsers.add_parser(
        'work-record',
        help='Inspect, enable, record into, import/link conversations for, verify, or export a Project work record',
    )
    wr.add_argument(
        'action',
        choices=[
            'show',
            'enable',
            'disable',
            'default',
            'mark-read',
            'verify-quotation',
            'add-manual',
            'add-entry',
            'import-conversation',
            'link-conversation',
            'unlink-conversation',
            'list-conversations',
            'verify',
            'export',
        ],
        help='Work-record action to run',
    )
    wr.add_argument('project_id', nargs='?', default=None, help='Project ID (optional for conversation archive commands)')
    wr.add_argument('--unit', dest='unit_id', default=None, help='Reading unit ID (mark-read / verify-quotation)')
    wr.add_argument('--passage', dest='passage_id', default=None, help='Passage ID (mark-read / verify-quotation)')
    wr.add_argument('--selection', dest='selection_id', default=None, help='Selection ID (verify-quotation)')
    wr.add_argument('--segment', dest='segment_id', default=None, help='Source component segment ID for multi-component passages (verify-quotation)')
    wr.add_argument('--evidence', default=None, help='Verification evidence (verify-quotation)')
    wr.add_argument('--locator', default=None, help='Optional JSON verified locator object (verify-quotation)')
    wr.add_argument('--project', dest='projects', action='append', default=[], help='Project ID to link/unlink (repeatable for multi-project linking)')
    wr.add_argument('--file', dest='conversation_file', type=Path, default=None, help='Path to full Antigravity transcript_full.jsonl or Codex session JSONL file (import-conversation)')
    wr.add_argument('--conversation', dest='conversation_id', default=None, help='Archived conversation ID (link-conversation / unlink-conversation)')
    wr.add_argument('--title', default='', help='Optional conversation title (import-conversation)')
    wr.add_argument('--note', default='', help='Optional note (mark-read / verify-quotation / conversation link entries)')
    wr.add_argument('--reason', default='', help='Optional reason recorded on conversation unlink entries')
    wr.add_argument('--resume', action='store_true', help='Recover pending records and skip targets already linked/unlinked (link-conversation / unlink-conversation)')
    wr.add_argument('--date', dest='event_date', default=None, help='Date of AI use in YYYY-MM-DD format (add-manual)')
    wr.add_argument('--tool', default=None, help='AI tool or platform name (add-manual)')
    wr.add_argument('--description', default=None, help='Description of AI assistance (add-manual)')
    wr.add_argument('--description-file', type=Path, default=None, help='UTF-8 text file describing AI assistance (add-manual)')
    wr.add_argument('--type', dest='entry_type', default=None, help='Entry type identifier (add-entry)')
    wr.add_argument('--summary', default=None, help='Concise entry summary (add-entry)')
    wr.add_argument('--category', choices=list(CATEGORIES), default=None, help='Entry section category (add-entry)')
    wr.add_argument('--actor-kind', choices=list(ACTOR_KINDS), default='user', help='Actor attribution kind (add-entry / conversation links)')
    wr.add_argument('--actor-name', default=None, help='Actor display name; required when --actor-kind agent')
    wr.add_argument('--actor-id', default=None, help='Optional stable actor identifier (add-entry / conversation links)')
    wr.add_argument('--producer', default='reading_room_cli', help='Producer identifier')
    wr.add_argument('--details', default=None, help='Optional JSON object of structured entry details (add-entry)')
    wr.add_argument('--details-file', type=Path, default=None, help='Optional JSON file of structured entry details (add-entry)')
    wr.add_argument('--format', dest='format_arg', default=None, help='Export format (html|markdown|md) or transcript format (auto|antigravity|codex)')
    wr.add_argument('--output', type=Path, default=None, help='Write exported HTML or Markdown to this file path (export)')
    return wr


def _resolve_actor(args) -> Actor:
    if args.actor_kind == 'agent':
        if not args.actor_name:
            raise ValueError('Provide --actor-name when recording an agent-attributed entry.')
        return Actor.agent(args.actor_name, actor_id=args.actor_id)
    return Actor.user(
        name=args.actor_name or 'Author',
        actor_id=args.actor_id or 'author',
    )


def _collect_project_ids(args) -> list[str]:
    ids: list[str] = []
    if args.project_id:
        ids.append(args.project_id)
    for pid in args.projects or []:
        if pid not in ids:
            ids.append(pid)
    return ids


def run(lib, args) -> dict[str, Any]:
    action = args.action
    project_id = args.project_id

    if getattr(args, 'resume', False):
        if action == 'import-conversation':
            raise ValueError(
                '--resume is not supported on import-conversation because the source transcript file may have '
                'changed since archival. To finish a partial multi-project link for an already-archived snapshot, '
                'run link-conversation --conversation <conversation_id> --project <project_id> --resume using the '
                'archived conversation ID reported by the partial operation.'
            )
        if action not in ('link-conversation', 'unlink-conversation'):
            raise ValueError(
                '--resume is only supported on link-conversation and unlink-conversation.'
            )

    if action == 'import-conversation':
        assert_author_only_cli(
            'work-record import-conversation',
            action_label='importing or linking agent conversations',
        )
        if args.conversation_file is None:
            raise ValueError('Provide --file with the path to an Antigravity transcript or Codex session log.')
        fmt = args.format_arg or 'auto'
        target_projects = _collect_project_ids(args)
        actor = _resolve_actor(args) if target_projects else None
        return lib.import_work_record_conversation(
            args.conversation_file,
            fmt=fmt,
            title=args.title or '',
            project_ids=target_projects or None,
            note=args.note or '',
            actor=actor,
            producer=args.producer,
        )

    if action == 'link-conversation':
        assert_author_only_cli(
            'work-record link-conversation',
            action_label='linking archived conversations to projects',
        )
        if not args.conversation_id:
            raise ValueError('Provide --conversation with an archived conversation ID.')
        target_projects = _collect_project_ids(args)
        if not target_projects:
            raise ValueError('Provide one or more projects via project_id or --project.')
        return lib.link_work_record_conversation(
            args.conversation_id,
            target_projects,
            note=args.note or '',
            actor=_resolve_actor(args),
            producer=args.producer,
            resume=bool(args.resume),
        )

    if action == 'unlink-conversation':
        assert_author_only_cli(
            'work-record unlink-conversation',
            action_label='unlinking archived conversations from projects',
        )
        if not args.conversation_id:
            raise ValueError('Provide --conversation with an archived conversation ID.')
        target_projects = _collect_project_ids(args)
        if not target_projects:
            raise ValueError('Provide one or more projects via project_id or --project.')
        return lib.unlink_work_record_conversation(
            args.conversation_id,
            target_projects,
            reason=args.reason or '',
            actor=_resolve_actor(args),
            producer=args.producer,
            resume=bool(args.resume),
        )

    if action == 'list-conversations':
        target_projects = _collect_project_ids(args)
        if len(target_projects) > 1:
            raise ValueError('Provide at most one project ID when listing project conversations.')
        target_project = target_projects[0] if target_projects else None
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            project_id=target_project,
            command_name='work-record list-conversations',
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('work-record list-conversations')
        return lib.list_work_record_conversations(
            project_id=target_project,
        )

    if not project_id:
        raise ValueError(f'Provide a project_id for work-record {action}.')

    if action == 'show':
        checkpoint = resolve_agent_cli_checkpoint(lib, project_id=project_id, command_name='work-record show')
        if checkpoint is not None:
            checkpoint.enforce_project_policy('work-record show')
            return checkpoint.apply_work_record_bounds(lib.project_work_record(project_id))
        return lib.project_work_record(project_id)
    if action == 'enable':
        assert_author_only_cli('work-record enable', action_label='changing Project work record recording state')
        return lib.set_project_work_record(project_id, enabled=True, producer=args.producer)
    if action == 'disable':
        assert_author_only_cli('work-record disable', action_label='changing Project work record recording state')
        return lib.set_project_work_record(project_id, enabled=False, producer=args.producer)
    if action == 'default':
        assert_author_only_cli('work-record default', action_label='changing Project work record recording state')
        return lib.set_project_work_record(project_id, enabled=None, producer=args.producer)
    if action == 'verify':
        return lib.verify_work_record(project_id)

    if action == 'mark-read':
        assert_author_only_cli('work-record mark-read', action_label='marking a source as read by the author')
        if args.selection_id is not None:
            raise ValueError('--selection is not supported for mark-read; specify --unit or --passage.')
        if args.segment_id is not None:
            raise ValueError('--segment is not supported for mark-read; specify --unit or --passage.')
        if args.locator is not None or args.evidence is not None:
            raise ValueError('--locator and --evidence apply to verify-quotation, not mark-read.')
        return lib.mark_read(
            project_id,
            unit_id=args.unit_id,
            passage_id=args.passage_id,
            note=args.note,
            producer=args.producer,
        )

    if action == 'verify-quotation':
        assert_author_only_cli(
            'work-record verify-quotation',
            action_label='recording author quotation or citation verification',
        )
        locator: dict[str, Any] | None = None
        if args.locator is not None:
            try:
                parsed_locator = json.loads(args.locator, parse_constant=_reject_json_constant)
                validate_json_depth(parsed_locator, '--locator')
            except (ValueError, RecursionError):
                raise ValueError('--locator must be a valid JSON object.') from None
            if not isinstance(parsed_locator, dict):
                raise ValueError('--locator must be a valid JSON object.')
            locator = parsed_locator
        return lib.record_quotation_verification(
            project_id,
            selection_id=args.selection_id,
            passage_id=args.passage_id,
            unit_id=args.unit_id,
            segment_id=args.segment_id,
            locator=locator,
            evidence=args.evidence or '',
            note=args.note,
            producer=args.producer,
        )

    if action == 'add-manual':
        assert_author_only_cli('work-record add-manual', action_label='recording an author-attested Manual AI entry')
        if args.description is not None and args.description_file is not None:
            raise ValueError('Use either --description or --description-file, not both.')
        if args.event_date is None:
            raise ValueError('Provide --date YYYY-MM-DD for a Manual AI entry.')
        if args.tool is None:
            raise ValueError('Provide --tool for a Manual AI entry.')
        description = (
            _read_text_file(args.description_file, label='Description file')
            if args.description_file is not None
            else args.description
        )
        if description is None:
            raise ValueError('Provide --description or --description-file for a Manual AI entry.')
        return lib.add_manual_ai_entry(
            project_id,
            event_date=args.event_date,
            tool=args.tool,
            description=description,
            producer=args.producer,
        )

    if action == 'add-entry':
        assert_author_only_cli('work-record add-entry', action_label='writing manual work-record entries')
        if args.details is not None and args.details_file is not None:
            raise ValueError('Use either --details or --details-file, not both.')
        if not args.entry_type:
            raise ValueError('Provide --type when recording a work-record entry.')
        if not args.summary:
            raise ValueError('Provide --summary when recording a work-record entry.')
        actor = _resolve_actor(args)
        details: dict[str, Any] | None = None
        if args.details_file is not None:
            raw_details = _read_text_file(args.details_file, label='Details file')
            try:
                parsed_details = json.loads(raw_details, parse_constant=_reject_json_constant)
                validate_json_depth(parsed_details, 'Details file')
            except (ValueError, RecursionError):
                raise ValueError('Details file must contain valid JSON.') from None
            if not isinstance(parsed_details, dict):
                raise ValueError('Details file must contain a JSON object.')
            details = parsed_details
        elif args.details is not None:
            try:
                parsed_details = json.loads(args.details, parse_constant=_reject_json_constant)
                validate_json_depth(parsed_details, '--details')
            except (ValueError, RecursionError):
                raise ValueError('--details must be a valid JSON object.') from None
            if not isinstance(parsed_details, dict):
                raise ValueError('--details must be a valid JSON object.')
            details = parsed_details
        return lib.record_work_entry(
            project_id,
            actor=actor,
            entry_type=args.entry_type,
            summary=args.summary,
            category=args.category,
            details=details,
            producer=args.producer,
        )

    if action == 'export':
        assert_author_only_cli('work-record export', action_label='exporting a Project work record')
        export_fmt = args.format_arg or 'html'
        exported = lib.export_work_record(project_id, fmt=export_fmt)
        if args.output is not None:
            written_bytes = _write_export_file(args.output, exported['content'])
            return {
                'project_id': exported['project_id'],
                'project_title': exported['project_title'],
                'format': exported['format'],
                'filename': exported['filename'],
                'output_path': str(args.output),
                'bytes_written': written_bytes,
                'verification': exported['verification'],
            }
        return exported

    raise ValueError('Unknown work-record action.')
