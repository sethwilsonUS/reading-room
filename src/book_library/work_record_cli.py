"""CLI commands for Project work records (`library work-record`)."""
from __future__ import annotations

from collections.abc import Mapping
import ctypes
import errno
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
from typing import Any
import uuid
import zipfile
import zlib

from .agent_checkpoint import assert_author_only_cli, resolve_agent_cli_checkpoint
from .ai_policy import read_strict_text, validate_json_depth
from .work_record import (
    ACTOR_KINDS,
    ATTACHMENT_KINDS,
    Actor,
    CATEGORIES,
    GLOBAL_EXPORT_SCOPE,
    WORK_NOTE_CATEGORIES,
    build_bundle_failure_result,
    parse_proofread_payload_json,
    validate_work_note_category,
    verify_bundle_directory,
    verify_bundle_zip,
)
from .work_records import CLI_PRODUCER, evaluate_work_record_retention

MAX_TEXT_FILE_BYTES = 200_000
MAX_EDITS_FILE_BYTES = 2 * 1024 * 1024
_DARWIN_RENAME_EXCL = 0x00000004
_LINUX_AT_FDCWD = -100
_LINUX_RENAME_NOREPLACE = 1

WORK_RECORD_ACTION_ALIASES: dict[str, str] = {
    'stamp': 'fingerprint',
    'ready-to-submit-check': 'pre-submission-check',
    'acknowledge-ready-to-submit': 'acknowledge-pre-submission',
    'unacknowledge-ready-to-submit': 'unacknowledge-pre-submission',
    'export-packet': 'export-bundle',
    'verify-packet': 'verify-bundle',
    'sample-bundle': 'sample-packet',
}


def canonical_work_record_action(action: str) -> str:
    """Resolve plain-language CLI aliases to their canonical work-record action."""
    return WORK_RECORD_ACTION_ALIASES.get(action, action)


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


def _read_json_input(
    *,
    inline_value: str | None,
    file_path: Path | None,
    inline_flag: str,
    file_flag: str,
    label: str,
    allow_stdin: bool = False,
) -> Any:
    if inline_value is not None and file_path is not None:
        raise ValueError(f'Use either {inline_flag} or {file_flag}, not both.')
    if file_path is not None:
        raw = read_strict_text(file_path, label, max_bytes=MAX_EDITS_FILE_BYTES)
        if raw is None:
            raise ValueError(f'{label} must be an existing readable file.')
        return parse_proofread_payload_json(raw, label=label)
    if inline_value is None:
        raise ValueError(f'Provide {inline_flag} or {file_flag}.')
    if allow_stdin and inline_value.strip() == '-':
        raw = sys.stdin.read(MAX_EDITS_FILE_BYTES + 1)
        if len(raw.encode('utf-8', errors='replace')) > MAX_EDITS_FILE_BYTES:
            raise ValueError(f'{label} from stdin exceeds {MAX_EDITS_FILE_BYTES:,} bytes.')
        return parse_proofread_payload_json(raw, label=f'{label} (stdin)')
    return parse_proofread_payload_json(inline_value, label=inline_flag)


def _resolve_single_project_id(args, *, action_label: str = 'command') -> str | None:
    positional = args.project_id
    flagged = list(args.projects or [])
    for item in flagged:
        if not str(item).strip():
            raise ValueError('Provide a valid project ID for --project.')
    unique_flagged = list(dict.fromkeys(flagged))
    if len(unique_flagged) > 1:
        raise ValueError(f'Provide only one --project ID for work-record {action_label}.')
    if positional and unique_flagged:
        if positional != unique_flagged[0]:
            raise ValueError(f'Conflicting project IDs between positional argument and --project on {action_label}.')
        return positional
    if unique_flagged:
        return unique_flagged[0]
    if positional:
        return positional
    env_project = os.environ.get('LIBRARY_PROJECT')
    if env_project is not None and env_project != '':
        if not env_project.strip():
            raise ValueError('LIBRARY_PROJECT must be a valid project ID.')
        return env_project
    return None


def _require_single_project_id(args, *, action_label: str) -> str:
    resolved = _resolve_single_project_id(args, action_label=action_label)
    if not resolved:
        raise ValueError(f'Provide --project <id> (or project_id) for work-record {action_label}.')
    return resolved


def _read_text_file(path: Path, *, label: str) -> str:
    content = read_strict_text(path, label, max_bytes=MAX_TEXT_FILE_BYTES)
    if content is None:
        raise ValueError(f'{label} must be an existing readable file.')
    return content


def _write_export_bytes(path: Path, raw: bytes) -> int:
    resolved = path.expanduser()
    if resolved.is_symlink() or resolved.is_dir():
        raise ValueError('Export --output must point to a new ordinary file path, not a directory or link.')
    if resolved.exists():
        raise ValueError(
            f'Export destination already exists ({resolved}). Choose a new file path instead of overwriting an existing file.'
        )
    resolved.parent.mkdir(parents=True, exist_ok=True)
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
                if rename_exc.errno in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EXDEV, errno.EINVAL, errno.ENOSYS):
                    raise ValueError(
                        f'Cannot atomically write export without overwriting on this filesystem ({resolved}). '
                        'Choose a local filesystem path or omit --output to write to stdout.'
                    ) from None
                raise
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return len(raw)


def _write_export_file(path: Path, content: str) -> int:
    return _write_export_bytes(path, content.encode('utf-8'))


def _write_export_directory(dir_path: Path, files: Mapping[str, bytes]) -> int:
    """Atomically write all bundle files into a fresh directory without overwriting existing paths."""
    resolved = dir_path.expanduser()
    if resolved.is_symlink() or resolved.exists():
        raise ValueError(
            f'Record packet output directory already exists ({resolved}). Choose a new directory path instead of overwriting an existing directory.'
        )
    resolved.parent.mkdir(parents=True, exist_ok=True)
    staging = resolved.parent / f'.{resolved.name}.staging-{uuid.uuid4().hex[:8]}'
    staging.mkdir(mode=0o700)
    os.chmod(staging, 0o700)
    total_bytes = 0
    try:
        for relpath in sorted(files):
            parts = [p for p in relpath.split('/') if p]
            if not parts or any(p in ('.', '..') for p in parts):
                raise ValueError(f'Unsafe relative bundle path: {relpath!r}')
            curr_dir = staging
            for part in parts[:-1]:
                curr_dir = curr_dir / part
                if not curr_dir.exists():
                    curr_dir.mkdir(mode=0o700)
                    os.chmod(curr_dir, 0o700)
            target = curr_dir / parts[-1]
            fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                raw = files[relpath]
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                total_bytes += len(raw)
        try:
            _atomic_rename_no_clobber(str(staging), resolved)
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EXDEV, errno.EINVAL, errno.ENOSYS):
                raise ValueError(
                    f'Cannot atomically write export directory without overwriting on this filesystem ({resolved}). '
                    'Choose a local filesystem path.'
                ) from None
            raise
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return total_bytes


def add_parsers(subparsers):
    wr = subparsers.add_parser(
        'work-record',
        help='Inspect, enable, record into, import/link conversations, redact, verify, export, or explicitly delete a Project work record',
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
            'add-note',
            'confirm-note',
            'edit-note',
            'dismiss-note',
            'attach-evidence',
            'unlink-evidence',
            'list-evidence',
            'add-manual',
            'add-entry',
            'import-conversation',
            'link-conversation',
            'unlink-conversation',
            'list-conversations',
            'redact',
            'unredact',
            'stamp',
            'fingerprint',
            'verify',
            'export',
            'delete',
            'snapshot-draft',
            'record-proofread',
            'reconcile-proofread',
            'confirm-proofread',
            'ready-to-submit-check',
            'pre-submission-check',
            'acknowledge-ready-to-submit',
            'acknowledge-pre-submission',
            'unacknowledge-ready-to-submit',
            'unacknowledge-pre-submission',
            'seal-submission',
            'export-packet',
            'export-bundle',
            'verify-packet',
            'verify-bundle',
            'sample-packet',
            'sample-bundle',
        ],
        help='Work-record action to run (Ready-to-submit check: ready-to-submit-check; Record stamp: stamp; Record packet: export-packet, verify-packet, sample-packet)',
    )
    wr.add_argument('project_id', nargs='?', default=None, help='Project ID (optional for conversation archive commands or when LIBRARY_PROJECT is set)')
    wr.add_argument('--agent-name', default=None, help='Agent identity name enabling Agent CLI attribution for add-note and enforcing author-only guards (overrides LIBRARY_AGENT_NAME)')
    wr.add_argument('--unit', dest='unit_id', default=None, help='Reading unit ID (mark-read / verify-quotation)')
    wr.add_argument('--passage', dest='passage_id', default=None, help='Passage ID (mark-read / verify-quotation)')
    wr.add_argument('--selection', dest='selection_id', default=None, help='Selection ID (verify-quotation)')
    wr.add_argument('--segment', dest='segment_id', default=None, help='Source component segment ID for multi-component passages (verify-quotation)')
    wr.add_argument('--evidence', default=None, help='Verification evidence (verify-quotation)')
    wr.add_argument('--locator', default=None, help='Optional JSON verified locator object (verify-quotation)')
    wr.add_argument('--project', dest='projects', action='append', default=[], help='Project ID to link/unlink or scope proofreading actions (repeatable for multi-project linking)')
    wr.add_argument('--file', dest='conversation_file', type=Path, default=None, help='Path to transcript JSONL (import-conversation) or evidence file .md/.txt/.json/.html/.pdf (attach-evidence)')
    wr.add_argument('--conversation', '--conversation-id', dest='conversation_id', default=None, help='Archived conversation ID (link-conversation / unlink-conversation / redact / record-proofread)')
    wr.add_argument('--attachment', '--attachment-id', dest='attachment_id', default=None, help='Archived evidence attachment ID (unlink-evidence / redact / record-proofread)')
    wr.add_argument('--draft', dest='draft_path', type=Path, default=None, help='Path to exported .docx, .md, or .txt draft (snapshot-draft / record-proofread / reconcile-proofread / ready-to-submit-check)')
    assistive_group = wr.add_mutually_exclusive_group()
    assistive_group.add_argument(
        '--include-assistive-tech',
        dest='include_assistive_tech',
        action='store_true',
        default=None,
        help='Turn on and remember the optional neutral assistive-technology disclosure sentence for this Project (ready-to-submit-check, author-only)',
    )
    assistive_group.add_argument(
        '--no-include-assistive-tech',
        dest='include_assistive_tech',
        action='store_false',
        help='Turn off and remember omitting the optional assistive-technology disclosure sentence for this Project (ready-to-submit-check, author-only)',
    )
    wr.add_argument('--finding-kind', default=None, help='Ready-to-submit finding kind to acknowledge (acknowledge-ready-to-submit)')
    wr.add_argument('--target-key', default=None, help='Ready-to-submit finding target key (acknowledge-ready-to-submit)')
    wr.add_argument('--target-sha256', default=None, help='Ready-to-submit finding target digest (acknowledge-ready-to-submit)')
    wr.add_argument('--finding-label', default='', help='Optional ready-to-submit finding label (acknowledge-ready-to-submit)')
    wr.add_argument('--acknowledgment-id', default=None, help='Ready-to-submit acknowledgment ID to reopen (unacknowledge-ready-to-submit)')
    wr.add_argument('--request-id', default=None, help='Optional idempotency request ID')
    wr.add_argument('--snapshot', dest='snapshot_id', default=None, help='Baseline snapshot ID from snapshot-draft (record-proofread)')
    wr.add_argument('--edits', default=None, help='Structured proofreading JSON payload or "-" to read from stdin (record-proofread)')
    wr.add_argument('--edits-file', type=Path, default=None, help='UTF-8 JSON file of structured proofreading edits and comments (record-proofread)')
    wr.add_argument('--pass', dest='pass_id', default=None, help='Target proofreading pass ID (reconcile-proofread / confirm-proofread)')
    wr.add_argument('--decisions', default=None, help='JSON object mapping edit_id -> adopted|rejected|rewritten (confirm-proofread)')
    wr.add_argument('--decisions-file', type=Path, default=None, help='UTF-8 JSON file mapping edit_id -> adopted|rejected|rewritten (confirm-proofread)')
    wr.add_argument('--entry', dest='entry_id', default=None, help='Target work-record entry ID (redact)')
    wr.add_argument('--turn', dest='turn_index', type=int, default=None, help='1-based conversation turn index (redact)')
    wr.add_argument('--field', default=None, help='Target field to redact (summary, details.<key>, text, thinking, tool_call.<n>.args, or content)')
    wr.add_argument('--start', type=int, default=None, help='Inclusive character start offset of redacted span (redact)')
    wr.add_argument('--end', type=int, default=None, help='Exclusive character end offset of redacted span (redact)')
    wr.add_argument('--redaction', dest='redaction_id', default=None, help='Active redaction ID to remove (unredact)')
    wr.add_argument('--export-scope', dest='export_scope', default=None, help="Export scope label ('all' or a named export profile for redact / export)")
    wr.add_argument('--title', default='', help='Optional conversation title (import-conversation)')
    wr.add_argument('--note', default='', help='Optional note (mark-read / verify-quotation / confirm-note / edit-note / attach-evidence / conversation link / stamp entries)')
    wr.add_argument('--against', default=None, help='Record stamp (work record reference) string to verify against this Project work record (verify / verify-packet)')
    wr.add_argument('--packet', '--bundle', dest='bundle_path', type=Path, default=None, help='Path to an unzipped Record packet directory or .zip archive (verify-packet)')
    wr.add_argument('--reason', default='', help='Optional reason recorded on dismiss-note, unlink-evidence, conversation unlink, or redaction entries')
    wr.add_argument('--resume', action='store_true', help='Recover pending records and skip targets already linked/unlinked (link-conversation / unlink-conversation)')
    wr.add_argument('--date', dest='event_date', default=None, help='Date in YYYY-MM-DD format (add-manual / add-note / edit-note / attach-evidence)')
    wr.add_argument('--tool', default=None, help='AI tool or platform name (add-manual)')
    wr.add_argument('--description', default=None, help='Description of AI assistance (add-manual)')
    wr.add_argument('--description-file', type=Path, default=None, help='UTF-8 text file describing AI assistance (add-manual)')
    wr.add_argument('--note-id', dest='note_id', default=None, help='Work note identifier (confirm-note / edit-note / dismiss-note)')
    wr.add_argument('--text', dest='note_text', default=None, help='Concise Work note text (add-note / edit-note)')
    wr.add_argument('--text-file', dest='note_text_file', type=Path, default=None, help='UTF-8 text file containing Work note text (add-note / edit-note)')
    wr.add_argument('--source', dest='source_label', default=None, help='Optional Work note surface (add-note / edit-note) or required Evidence source label (attach-evidence)')
    wr.add_argument('--clear-source', action='store_true', help='Clear an existing Work note source/surface label (edit-note)')
    wr.add_argument('--kind', dest='attachment_kind', choices=list(ATTACHMENT_KINDS), default=None, help='Evidence attachment kind: external_chat or process_evidence (attach-evidence)')
    wr.add_argument('--type', dest='entry_type', default=None, help='Entry type identifier (add-entry)')
    wr.add_argument('--summary', default=None, help='Concise entry summary (add-entry)')
    wr.add_argument('--category', default=None, help='Work note category (reading|drafting|research|discussion) or entry category (author_work|ai_assistance|record_event)')
    wr.add_argument('--actor-kind', choices=list(ACTOR_KINDS), default='user', help='Actor attribution kind (add-entry / conversation links / redactions)')
    wr.add_argument('--actor-name', default=None, help='Actor display name; required when --actor-kind agent')
    wr.add_argument('--actor-id', default=None, help='Optional stable actor identifier (add-entry / conversation links / redactions)')
    wr.add_argument('--producer', default='reading_room_cli', help='Producer identifier')
    wr.add_argument('--details', default=None, help='Optional JSON object of structured entry details (add-entry)')
    wr.add_argument('--details-file', type=Path, default=None, help='Optional JSON file of structured entry details (add-entry)')
    wr.add_argument('--disclosure', default=None, help='Finalized AI disclosure statement (seal-submission)')
    wr.add_argument('--disclosure-file', type=Path, default=None, help='UTF-8 text file containing finalized AI disclosure statement (seal-submission)')
    wr.add_argument('--no-file', action='store_true', help='Explicitly seal submission without attaching a .docx/.pdf file (seal-submission)')
    wr.add_argument('--format', dest='format_arg', default=None, help='Export format (html|markdown|md) or transcript format (auto|antigravity|codex)')
    wr.add_argument('--output', type=Path, default=None, help='Write exported HTML/Markdown or Record packet .zip to this file path (export / export-packet / sample-packet)')
    wr.add_argument('--output-dir', dest='output_dir', type=Path, default=None, help='Write unpacked Record packet directory to this path (export-packet / sample-packet)')
    wr.add_argument('--tampered-dir', dest='tampered_dir', type=Path, default=None, help='Write a deliberately tampered copy of the synthetic sample Record packet to this path (sample-packet)')
    wr.add_argument('--confirm-delete', dest='confirm_delete', default=None, help='Explicit project ID confirmation required for non-interactive deletion (delete)')
    wr.add_argument('--acknowledge-retention-risk', dest='acknowledge_retention_risk', action='store_true', help='Explicitly acknowledge Course or retention-window risk when deleting a work record (delete)')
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
    action = canonical_work_record_action(args.action)
    project_id = args.project_id
    explicit_agent = getattr(args, 'agent_name', None)

    if getattr(args, 'against', None) is not None and action not in ('verify', 'verify-bundle'):
        raise ValueError('--against is only supported on work-record verify and verify-packet (verify-bundle).')
    if getattr(args, 'tampered_dir', None) is not None and action != 'sample-packet':
        raise ValueError('--tampered-dir is only supported on work-record sample-packet.')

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
            agent_name=explicit_agent,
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
            agent_name=explicit_agent,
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
            agent_name=explicit_agent,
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
            agent_name=explicit_agent,
            command_name='work-record list-conversations',
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('work-record list-conversations')
        return lib.list_work_record_conversations(
            project_id=target_project,
        )

    if action == 'snapshot-draft':
        target_project = _require_single_project_id(args, action_label='snapshot-draft')
        resolved_agent = explicit_agent if explicit_agent is not None else os.environ.get('LIBRARY_AGENT_NAME')
        if resolved_agent is not None and not str(resolved_agent).strip():
            raise ValueError('Agent name cannot be blank.')
        if resolved_agent:
            checkpoint = resolve_agent_cli_checkpoint(
                lib,
                project_id=target_project,
                agent_name=str(resolved_agent),
                command_name='snapshot-draft',
            )
            assert checkpoint is not None
            checkpoint.enforce_project_policy('snapshot-draft')
        if args.draft_path is None:
            raise ValueError('Provide --draft with the path to a .docx, .md, or .txt draft file.')
        return lib.snapshot_proofread_draft(
            target_project,
            draft_path=args.draft_path,
            agent_name=str(resolved_agent) if resolved_agent else None,
            producer=args.producer,
        )

    if action == 'record-proofread':
        target_project = _require_single_project_id(args, action_label='record-proofread')
        resolved_agent = explicit_agent if explicit_agent is not None else os.environ.get('LIBRARY_AGENT_NAME')
        if not resolved_agent or not str(resolved_agent).strip():
            raise ValueError('Provide --agent-name (or set LIBRARY_AGENT_NAME) naming the local agent for this proofreading pass.')
        # Enforce Project AI policy BEFORE touching --draft or --edits-file on disk.
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            project_id=target_project,
            agent_name=str(resolved_agent),
            command_name='record-proofread',
        )
        assert checkpoint is not None
        checkpoint.enforce_project_policy('record-proofread')
        if (args.draft_path is None) == (args.snapshot_id is None or not str(args.snapshot_id).strip()):
            raise ValueError('Provide either --draft or --snapshot naming a baseline draft snapshot.')
        edits_payload = _read_json_input(
            inline_value=args.edits,
            file_path=args.edits_file,
            inline_flag='--edits',
            file_flag='--edits-file',
            label='Proofread edits JSON',
            allow_stdin=True,
        )
        return lib.record_proofread_pass(
            target_project,
            agent_name=str(resolved_agent),
            draft_path=args.draft_path,
            snapshot_id=args.snapshot_id,
            edits_payload=edits_payload,
            conversation_id=args.conversation_id,
            attachment_id=args.attachment_id,
            producer=args.producer,
        )

    if action == 'reconcile-proofread':
        target_project = _require_single_project_id(args, action_label='reconcile-proofread')
        resolved_agent = explicit_agent if explicit_agent is not None else os.environ.get('LIBRARY_AGENT_NAME')
        if resolved_agent is not None and not str(resolved_agent).strip():
            raise ValueError('Agent name cannot be blank.')
        if resolved_agent:
            checkpoint = resolve_agent_cli_checkpoint(
                lib,
                project_id=target_project,
                agent_name=str(resolved_agent),
                command_name='reconcile-proofread',
            )
            assert checkpoint is not None
            checkpoint.enforce_project_policy('reconcile-proofread')
        if args.draft_path is None:
            raise ValueError('Provide --draft with the path to the current .docx, .md, or .txt draft file.')
        return lib.reconcile_proofread_pass(
            target_project,
            draft_path=args.draft_path,
            pass_id=args.pass_id,
            agent_name=str(resolved_agent) if resolved_agent else None,
            producer=args.producer,
        )

    if action == 'confirm-proofread':
        assert_author_only_cli(
            'work-record confirm-proofread',
            action_label='confirming author editorial decisions',
            agent_name=explicit_agent,
        )
        target_project = _require_single_project_id(args, action_label='confirm-proofread')
        if not args.pass_id:
            raise ValueError('Provide --pass naming the proofreading pass ID to confirm.')
        decisions_payload = _read_json_input(
            inline_value=args.decisions,
            file_path=args.decisions_file,
            inline_flag='--decisions',
            file_flag='--decisions-file',
            label='Editorial decisions JSON',
            allow_stdin=False,
        )
        if not isinstance(decisions_payload, dict):
            raise ValueError('Editorial decisions must be a JSON object mapping edit_id to classification.')
        return lib.confirm_proofread_decisions(
            target_project,
            pass_id=args.pass_id,
            decisions=decisions_payload,
            note=args.note or '',
            producer=args.producer,
        )

    if action == 'pre-submission-check':
        target_project = _require_single_project_id(args, action_label='pre-submission-check')
        resolved_agent = explicit_agent if explicit_agent is not None else os.environ.get('LIBRARY_AGENT_NAME')
        if resolved_agent is not None and not str(resolved_agent).strip():
            raise ValueError('Agent name cannot be blank.')
        if resolved_agent:
            if args.include_assistive_tech is not None:
                assert_author_only_cli(
                    'work-record pre-submission-check --include-assistive-tech',
                    action_label='changing assistive-technology disclosure preferences',
                    agent_name=str(resolved_agent),
                )
            checkpoint = resolve_agent_cli_checkpoint(
                lib,
                project_id=target_project,
                agent_name=str(resolved_agent),
                command_name='work-record pre-submission-check',
            )
            assert checkpoint is not None
            checkpoint.enforce_project_policy('work-record pre-submission-check')
        if args.draft_path is None:
            raise ValueError('Provide --draft with the path to an exported .docx, .md, or .txt draft file.')
        return lib.pre_submission_check(
            target_project,
            file_path=args.draft_path,
            agent_name=str(resolved_agent) if resolved_agent else None,
            include_assistive_tech=args.include_assistive_tech,
            producer=CLI_PRODUCER if resolved_agent else args.producer,
        )

    if action == 'acknowledge-pre-submission':
        assert_author_only_cli(
            'work-record acknowledge-pre-submission',
            action_label='acknowledging a ready-to-submit finding',
            agent_name=explicit_agent,
        )
        target_project = _require_single_project_id(args, action_label='acknowledge-ready-to-submit')
        if not args.finding_kind or not args.target_key or not args.target_sha256:
            raise ValueError('Provide --finding-kind, --target-key, and --target-sha256 to acknowledge a ready-to-submit finding.')
        if not args.reason or not args.reason.strip():
            raise ValueError('Provide --reason explaining why you are acknowledging this ready-to-submit finding.')
        return lib.acknowledge_pre_submission_finding(
            target_project,
            finding_kind=args.finding_kind,
            target_key=args.target_key,
            target_sha256=args.target_sha256,
            reason=args.reason,
            finding_label=args.finding_label or '',
            actor=_resolve_actor(args),
            producer=args.producer,
            request_id=args.request_id,
        )

    if action == 'unacknowledge-pre-submission':
        assert_author_only_cli(
            'work-record unacknowledge-pre-submission',
            action_label='reopening a ready-to-submit acknowledgment',
            agent_name=explicit_agent,
        )
        target_project = _require_single_project_id(args, action_label='unacknowledge-ready-to-submit')
        if not args.acknowledgment_id:
            raise ValueError('Provide --acknowledgment-id to reopen a ready-to-submit acknowledgment.')
        return lib.revoke_pre_submission_acknowledgment(
            target_project,
            args.acknowledgment_id,
            reason=args.reason or '',
            actor=_resolve_actor(args),
            producer=args.producer,
            request_id=args.request_id,
        )

    if action == 'redact':
        assert_author_only_cli(
            'work-record redact',
            action_label='redacting Project work-record spans',
            agent_name=explicit_agent,
        )
    elif action == 'unredact':
        assert_author_only_cli(
            'work-record unredact',
            action_label='removing Project work-record redactions',
            agent_name=explicit_agent,
        )
    elif action == 'delete':
        assert_author_only_cli(
            'work-record delete',
            action_label='permanently deleting a Project work record',
            agent_name=explicit_agent,
        )

    if action == 'add-note':
        resolved_project = _resolve_single_project_id(args)
        if not resolved_project:
            raise ValueError('Provide a project_id (or --project / LIBRARY_PROJECT) for work-record add-note.')
        if args.note_text is not None and args.note_text_file is not None:
            raise ValueError('Use either --text or --text-file, not both.')
        if args.category is None:
            raise ValueError(f"Provide --category ({', '.join(WORK_NOTE_CATEGORIES)}) for a Work note.")
        note_cat = validate_work_note_category(args.category)
        note_text = (
            _read_text_file(args.note_text_file, label='Work note text file')
            if args.note_text_file is not None
            else args.note_text
        )
        if note_text is None:
            raise ValueError('Provide --text or --text-file for a Work note.')
        if args.actor_name is not None or args.actor_id is not None or args.actor_kind != 'user':
            raise ValueError('Use --agent-name or LIBRARY_AGENT_NAME for agent-dictated Work notes; direct CLI notes are attributed to the author.')
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            project_id=resolved_project,
            agent_name=explicit_agent,
            command_name='work-record add-note',
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('work-record add-note')
            entry = lib.add_work_note(
                resolved_project,
                note_category=note_cat,
                text=note_text,
                note_date=args.event_date,
                source=args.source_label or '',
                actor=checkpoint.actor,
                producer=args.producer,
            )
            proj_cap = checkpoint._project_excerpt_cap()
            if proj_cap is not None:
                checkpoint._bound_work_record_entry_dict(entry, proj_cap)
            return entry
        return lib.add_work_note(
            resolved_project,
            note_category=note_cat,
            text=note_text,
            note_date=args.event_date,
            source=args.source_label or '',
            actor=Actor.user(),
            producer=args.producer,
        )

    if action == 'sample-packet':
        if project_id is not None:
            raise ValueError(
                'work-record sample-packet does not take a project_id; it builds an isolated synthetic project.'
            )
        if args.output is None and args.output_dir is None and args.tampered_dir is None:
            raise ValueError(
                'Provide --output-dir <packet_dir>, --output <packet.zip>, and/or --tampered-dir <tampered_dir> for sample-packet.'
            )
        targets_to_check: list[tuple[str, Path, Path]] = []
        for flag_name, raw_target, is_dir in (
            ('--output', args.output, False),
            ('--output-dir', args.output_dir, True),
            ('--tampered-dir', args.tampered_dir, True),
        ):
            if raw_target is None:
                continue
            raw_str = str(raw_target)
            if not raw_str.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_str):
                raise ValueError(f'Sample Record packet destination for {flag_name} must be a valid path.')
            expanded = raw_target.expanduser()
            try:
                os.lstat(expanded)
            except FileNotFoundError:
                pass
            except OSError as exc:
                reason = exc.strerror or str(exc)
                raise ValueError(
                    f'Could not inspect sample Record packet destination for {flag_name}: {reason}'
                ) from None
            else:
                kind_word = 'directory' if is_dir else 'file'
                raise ValueError(
                    f'Sample Record packet destination for {flag_name} already exists or is a symlink ({expanded}). '
                    f'Choose a new {kind_word} path instead of overwriting an existing path.'
                )
            resolved = expanded.resolve(strict=False)
            cmp_path = (
                Path(*[part.casefold() for part in resolved.parts])
                if sys.platform == 'darwin'
                else resolved
            )
            targets_to_check.append((flag_name, resolved, cmp_path))
        for idx, (flag_a, path_a, cmp_a) in enumerate(targets_to_check):
            for flag_b, path_b, cmp_b in targets_to_check[idx + 1:]:
                if path_a == path_b or cmp_a == cmp_b:
                    raise ValueError(f'{flag_a} and {flag_b} must be distinct destination paths.')
                if (
                    path_b.is_relative_to(path_a)
                    or path_a.is_relative_to(path_b)
                    or cmp_b.is_relative_to(cmp_a)
                    or cmp_a.is_relative_to(cmp_b)
                ):
                    raise ValueError(f'{flag_a} and {flag_b} cannot be nested inside each other.')

        from .sample_packet import generate_sample_packet_artifacts

        generated = generate_sample_packet_artifacts()
        out_summary: dict[str, Any] = {
            'project_id': generated['project_id'],
            'project_title': generated['project_title'],
            'export_scope': generated['export_scope'],
            'early_stamp': generated['early_stamp'],
            'disclosure_stamp': generated['disclosure_stamp'],
            'disclosure_reference_line': generated['disclosure_reference_line'],
            'post_seal_stamp': generated['post_seal_stamp'],
            'active_redaction_count': generated['active_redaction_count'],
            'redacted_entry_count': generated['redacted_entry_count'],
            'redacted_attachment_count': generated['redacted_attachment_count'],
            'withheld_quotation_count': generated['withheld_quotation_count'],
            'file_count': len(generated['files']),
            'verification': {
                'valid': generated['verification']['valid'],
                'status': generated['verification']['status'],
                'headline': generated['verification']['report']['overall']['headline'],
            },
            'disclosure_stamp_verification': {
                'valid': generated['disclosure_stamp_verification']['valid'],
                'status': generated['disclosure_stamp_verification']['status'],
                'headline': generated['disclosure_stamp_verification']['report']['overall']['headline'],
                'fingerprint_summary': generated['disclosure_stamp_verification']['report']['fingerprint']['summary'],
            },
            'tampered_verification': {
                'valid': generated['tampered_verification']['valid'],
                'status': generated['tampered_verification']['status'],
                'headline': generated['tampered_verification']['report']['overall']['headline'],
                'causes': generated['tampered_verification']['report']['overall']['causes'],
            },
        }
        if args.output is not None:
            zip_bytes_written = _write_export_bytes(args.output, generated['zip_bytes'])
            out_summary['output_zip'] = str(args.output)
            out_summary['zip_bytes_written'] = zip_bytes_written
        if args.output_dir is not None:
            dir_bytes_written = _write_export_directory(args.output_dir, generated['files'])
            out_summary['output_dir'] = str(args.output_dir)
            out_summary['dir_bytes_written'] = dir_bytes_written
        if args.tampered_dir is not None:
            tampered_bytes_written = _write_export_directory(args.tampered_dir, generated['tampered_files'])
            out_summary['tampered_dir'] = str(args.tampered_dir)
            out_summary['tampered_bytes_written'] = tampered_bytes_written
        return out_summary

    if action == 'verify-bundle':
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            project_id=None,
            agent_name=explicit_agent,
            command_name='work-record verify-bundle',
            readonly=True,
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('work-record verify-bundle')
        candidates: list[Path] = []
        if getattr(args, 'bundle_path', None) is not None:
            candidates.append(args.bundle_path)
        if getattr(args, 'conversation_file', None) is not None:
            candidates.append(args.conversation_file)
        if project_id is not None:
            candidates.append(Path(project_id))
        if len(candidates) != 1:
            raise ValueError('Provide exactly one Record packet path (positional path, --packet, --bundle, or --file) for verify-packet.')
        target = candidates[0].expanduser()
        raw_str = str(target)
        if not raw_str.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_str):
            raise ValueError('Record packet path must be a valid file or directory path.')
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            raise ValueError(f'Record packet path does not exist: {target}') from None
        if stat.S_ISLNK(st.st_mode):
            raise ValueError('Record packet path cannot be a symbolic link.')
        if stat.S_ISDIR(st.st_mode):
            try:
                return verify_bundle_directory(target, fingerprint=args.against)
            except (UnicodeDecodeError, ValueError, OSError) as exc:
                return build_bundle_failure_result(
                    'unreadable_bundle',
                    'altered',
                    f'Could not read Record packet directory: {exc}',
                )
        if stat.S_ISREG(st.st_mode):
            if target.suffix.lower() != '.zip':
                raise ValueError('Record packet file must be an unzipped directory or a .zip archive.')
            try:
                return verify_bundle_zip(target, fingerprint=args.against)
            except (zipfile.BadZipFile, zlib.error, EOFError, UnicodeDecodeError, ValueError, OSError) as exc:
                return build_bundle_failure_result(
                    'unreadable_bundle',
                    'altered',
                    f'Could not read Record packet archive: {exc}',
                )
        raise ValueError('Record packet path must be an ordinary directory or .zip file.')

    if not project_id:
        project_id = _resolve_single_project_id(args) if action in ('show', 'verify', 'list-evidence') else project_id
    if not project_id:
        raise ValueError(f'Provide a project_id for work-record {action}.')

    if action == 'show':
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            project_id=project_id,
            agent_name=explicit_agent,
            command_name='work-record show',
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('work-record show')
            return checkpoint.apply_work_record_bounds(lib.project_work_record(project_id))
        return lib.project_work_record(project_id)
    if action == 'list-evidence':
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            project_id=project_id,
            agent_name=explicit_agent,
            command_name='work-record list-evidence',
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('work-record list-evidence')
            return checkpoint.apply_attachment_list_bounds(lib.list_work_record_attachments(project_id))
        return lib.list_work_record_attachments(project_id)
    if action == 'enable':
        assert_author_only_cli(
            'work-record enable',
            action_label='changing Project work record recording state',
            agent_name=explicit_agent,
        )
        return lib.set_project_work_record(project_id, enabled=True, producer=args.producer)
    if action == 'disable':
        assert_author_only_cli(
            'work-record disable',
            action_label='changing Project work record recording state',
            agent_name=explicit_agent,
        )
        return lib.set_project_work_record(project_id, enabled=False, producer=args.producer)
    if action == 'default':
        assert_author_only_cli(
            'work-record default',
            action_label='changing Project work record recording state',
            agent_name=explicit_agent,
        )
        return lib.set_project_work_record(project_id, enabled=None, producer=args.producer)
    if action == 'fingerprint':
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            project_id=project_id,
            agent_name=args.agent_name,
            command_name='work-record fingerprint',
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('work-record fingerprint')
            return lib.produce_work_record_fingerprint(
                project_id,
                note=args.note,
                actor=checkpoint.actor,
                producer=CLI_PRODUCER,
            )
        return lib.produce_work_record_fingerprint(
            project_id,
            note=args.note,
            producer=args.producer,
        )
    if action == 'verify':
        checkpoint = resolve_agent_cli_checkpoint(
            lib,
            project_id=project_id,
            agent_name=explicit_agent,
            command_name='work-record verify',
            readonly=True,
        )
        if checkpoint is not None:
            checkpoint.enforce_project_policy('work-record verify')
        return lib.verify_work_record(project_id, against=args.against)

    if action == 'confirm-note':
        assert_author_only_cli(
            'work-record confirm-note',
            action_label='confirming a pending Work note as author work',
            agent_name=explicit_agent,
        )
        if not args.note_id:
            raise ValueError('Provide --note-id for work-record confirm-note.')
        return lib.confirm_work_note(
            project_id,
            args.note_id,
            note=args.note or '',
            actor=_resolve_actor(args),
            producer=args.producer,
        )

    if action == 'edit-note':
        assert_author_only_cli(
            'work-record edit-note',
            action_label='revising a Work note as author work',
            agent_name=explicit_agent,
        )
        if not args.note_id:
            raise ValueError('Provide --note-id for work-record edit-note.')
        if args.note_text is not None and args.note_text_file is not None:
            raise ValueError('Use either --text or --text-file, not both.')
        note_text = (
            _read_text_file(args.note_text_file, label='Work note text file')
            if args.note_text_file is not None
            else args.note_text
        )
        note_cat = validate_work_note_category(args.category) if args.category is not None else None
        return lib.edit_work_note(
            project_id,
            args.note_id,
            note_date=args.event_date,
            note_category=note_cat,
            text=note_text,
            source=args.source_label,
            clear_source=bool(args.clear_source),
            revision_note=args.note or '',
            actor=_resolve_actor(args),
            producer=args.producer,
        )

    if action == 'dismiss-note':
        assert_author_only_cli(
            'work-record dismiss-note',
            action_label='dismissing a pending agent-dictated Work note',
            agent_name=explicit_agent,
        )
        if not args.note_id:
            raise ValueError('Provide --note-id for work-record dismiss-note.')
        return lib.dismiss_work_note(
            project_id,
            args.note_id,
            reason=args.reason or '',
            actor=_resolve_actor(args),
            producer=args.producer,
        )

    if action == 'attach-evidence':
        assert_author_only_cli(
            'work-record attach-evidence',
            action_label='attaching archived evidence to a Project work record',
            agent_name=explicit_agent,
        )
        if args.conversation_file is None:
            raise ValueError('Provide --file with an evidence file (.md, .txt, .json, .html, or .pdf).')
        if not args.attachment_kind:
            raise ValueError('Provide --kind (external_chat or process_evidence) for attach-evidence.')
        if not args.source_label:
            raise ValueError('Provide --source with the source label for attach-evidence.')
        return lib.attach_work_record_evidence(
            project_id,
            args.conversation_file,
            kind=args.attachment_kind,
            source_label=args.source_label,
            event_date=args.event_date,
            note=args.note or '',
            actor=_resolve_actor(args),
            producer=args.producer,
        )

    if action == 'unlink-evidence':
        assert_author_only_cli(
            'work-record unlink-evidence',
            action_label='unlinking an archived evidence attachment from a Project work record',
            agent_name=explicit_agent,
        )
        if not args.attachment_id:
            raise ValueError('Provide --attachment with an evidence attachment ID.')
        return lib.unlink_work_record_evidence(
            project_id,
            args.attachment_id,
            reason=args.reason or '',
            actor=_resolve_actor(args),
            producer=args.producer,
        )

    if action == 'mark-read':
        assert_author_only_cli(
            'work-record mark-read',
            action_label='marking a source as read by the author',
            agent_name=explicit_agent,
        )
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
            agent_name=explicit_agent,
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
        assert_author_only_cli(
            'work-record add-manual',
            action_label='recording an author-attested Manual AI entry',
            agent_name=explicit_agent,
        )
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
        assert_author_only_cli(
            'work-record add-entry',
            action_label='writing manual work-record entries',
            agent_name=explicit_agent,
        )
        if args.category is not None and args.category not in CATEGORIES:
            raise ValueError(f"Category for add-entry must be one of: {', '.join(CATEGORIES)}.")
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

    if action == 'redact':
        target_flags = sum(1 for val in (args.entry_id, args.conversation_id, args.attachment_id) if val)
        if target_flags != 1:
            raise ValueError('Provide exactly one of --entry, --conversation, or --attachment when recording a redaction.')
        if args.start is None or args.end is None:
            raise ValueError('Provide both --start and --end character offsets when recording a redaction.')
        scope = args.export_scope if args.export_scope is not None else GLOBAL_EXPORT_SCOPE
        actor = _resolve_actor(args)
        if args.entry_id:
            if args.turn_index is not None:
                raise ValueError('--turn applies only when redacting a conversation, not an entry.')
            if not args.field:
                raise ValueError("Provide --field (for example, 'summary' or 'details.description') when redacting an entry.")
            return lib.redact_work_record_entry(
                project_id,
                entry_id=args.entry_id,
                field=args.field,
                start=args.start,
                end=args.end,
                reason=args.reason or '',
                export_scope=scope,
                actor=actor,
                producer=args.producer,
            )
        if args.attachment_id:
            if args.turn_index is not None:
                raise ValueError('--turn applies only when redacting a conversation, not an attachment.')
            return lib.redact_work_record_attachment(
                project_id,
                attachment_id=args.attachment_id,
                start=args.start,
                end=args.end,
                field=args.field or 'content',
                reason=args.reason or '',
                export_scope=scope,
                actor=actor,
                producer=args.producer,
            )
        if args.turn_index is None:
            raise ValueError('Provide --turn (1-based turn number) when redacting an archived conversation.')
        return lib.redact_work_record_conversation_turn(
            project_id,
            conversation_id=args.conversation_id,
            turn_index=args.turn_index,
            start=args.start,
            end=args.end,
            field=args.field or 'text',
            reason=args.reason or '',
            export_scope=scope,
            actor=actor,
            producer=args.producer,
        )

    if action == 'unredact':
        if not args.redaction_id:
            raise ValueError('Provide --redaction with an active redaction ID to remove.')
        return lib.remove_work_record_redaction(
            project_id,
            args.redaction_id,
            reason=args.reason or '',
            actor=_resolve_actor(args),
            producer=args.producer,
        )

    if action == 'delete':
        if args.confirm_delete is not None:
            return lib.delete_work_record(
                project_id,
                confirm=True,
                confirm_project_id=args.confirm_delete,
                acknowledge_retention_risk=bool(args.acknowledge_retention_risk),
            )
        if not sys.stdin.isatty():
            project_item = lib.project(project_id)
            retention = evaluate_work_record_retention(project_item)
            if retention.get('warn_on_delete'):
                raise ValueError(
                    f"{retention.get('warning_message', 'This work record is within a retention warning window.')} "
                    f'Pass --confirm-delete {project_item["id"]} --acknowledge-retention-risk to delete it.'
                )
            raise ValueError(
                'Deleting a Project work record requires explicit confirmation. '
                f'Pass --confirm-delete {project_item["id"]} (or run interactively in a terminal).'
            )
        wr_info = lib.project_work_record(project_id)
        retention = wr_info.get('retention', {})
        warn_on_delete = bool(retention.get('warn_on_delete'))
        if not wr_info.get('has_record_files'):
            raise ValueError(f'Work record {wr_info["project_id"]!r} has no stored files to delete.')
        count = wr_info.get('verification', {}).get('entry_count', 0)
        print(
            f'About to permanently delete the Project work record for "{wr_info["project_title"]}" '
            f'({wr_info["project_id"]}, {count} recorded entries). '
            'The Project itself and any shared archived conversations remain intact.',
            file=sys.stderr,
        )
        if warn_on_delete:
            print(f'WARNING — {retention.get("warning_title", "Retention warning")}:', file=sys.stderr)
            print(retention.get('warning_message', ''), file=sys.stderr)
        try:
            typed_id = input(
                f'Type the exact project ID ({wr_info["project_id"]}) to confirm permanent deletion: '
            ).strip()
        except (EOFError, KeyboardInterrupt):
            raise ValueError('Deletion cancelled; work record was not deleted.') from None
        if typed_id != wr_info['project_id']:
            raise ValueError('Confirmation did not match the project ID; work record was not deleted.')
        ack_risk = bool(args.acknowledge_retention_risk)
        if warn_on_delete and not ack_risk:
            try:
                typed_ack = input('Type ACKNOWLEDGE to delete despite the retention warning: ').strip()
            except (EOFError, KeyboardInterrupt):
                raise ValueError('Deletion cancelled; work record was not deleted.') from None
            if typed_ack != 'ACKNOWLEDGE':
                raise ValueError('Retention warning was not acknowledged; work record was not deleted.')
            ack_risk = True
        return lib.delete_work_record(
            project_id,
            confirm=True,
            confirm_project_id=typed_id,
            acknowledge_retention_risk=ack_risk,
        )

    if action == 'export':
        assert_author_only_cli(
            'work-record export',
            action_label='exporting a Project work record',
            agent_name=explicit_agent,
        )
        export_fmt = args.format_arg or 'html'
        exported = lib.export_work_record(project_id, fmt=export_fmt, export_scope=args.export_scope)
        if args.output is not None:
            written_bytes = _write_export_file(args.output, exported['content'])
            return {
                'project_id': exported['project_id'],
                'project_title': exported['project_title'],
                'format': exported['format'],
                'export_scope': exported['export_scope'],
                'active_redaction_count': exported['active_redaction_count'],
                'filename': exported['filename'],
                'output_path': str(args.output),
                'bytes_written': written_bytes,
                'verification': exported['verification'],
            }
        return exported

    if action == 'seal-submission':
        assert_author_only_cli(
            'work-record seal-submission',
            action_label='marking a project submitted and sealing its work record',
            agent_name=explicit_agent,
        )
        target_project = _require_single_project_id(args, action_label='seal-submission')
        if args.disclosure is not None and args.disclosure_file is not None:
            raise ValueError('Provide either --disclosure or --disclosure-file, not both.')
        if args.disclosure_file is not None:
            disclosure_text = _read_text_file(args.disclosure_file, label='Finalized AI disclosure statement')
        elif args.disclosure is not None:
            disclosure_text = args.disclosure
        else:
            raise ValueError('Provide --disclosure or --disclosure-file with your finalized AI disclosure statement.')
        if args.conversation_file is not None and args.draft_path is not None:
            raise ValueError('Use either --file or --draft for the submitted file path, not both.')
        submitted_file = args.conversation_file if args.conversation_file is not None else args.draft_path
        if args.no_file and submitted_file is not None:
            raise ValueError('Cannot combine --no-file with --file or --draft.')
        actor = _resolve_actor(args)
        if actor.kind != 'user':
            raise ValueError('Marking a project submitted requires --actor-kind user.')
        return lib.seal_work_record_submission(
            target_project,
            disclosure_text=disclosure_text,
            source_path=None if args.no_file else submitted_file,
            note=args.note or '',
            actor=actor,
            producer=args.producer,
        )

    if action == 'export-bundle':
        assert_author_only_cli(
            'work-record export-bundle',
            action_label='exporting a Record packet',
            agent_name=explicit_agent,
        )
        target_project = _require_single_project_id(args, action_label='export-packet')
        if args.output is None and args.output_dir is None:
            raise ValueError('Provide --output <packet.zip> and/or --output-dir <packet_dir> for export-packet.')
        fmt = 'zip' if args.output is not None else 'dir'
        exported = lib.export_submission_bundle(
            target_project,
            fmt=fmt,
            export_scope=args.export_scope,
        )
        out_summary: dict[str, Any] = {
            'project_id': exported['project_id'],
            'project_title': exported['project_title'],
            'export_scope': exported['export_scope'],
            'active_redaction_count': exported['active_redaction_count'],
            'redacted_entry_count': exported['redacted_entry_count'],
            'redacted_attachment_count': exported['redacted_attachment_count'],
            'content_withheld': exported['content_withheld'],
            'file_count': len(exported['files']),
            'verification': exported['verification'],
        }
        if args.output is not None:
            zip_bytes_written = _write_export_bytes(args.output, exported['zip_bytes'])
            out_summary['output_zip'] = str(args.output)
            out_summary['zip_bytes_written'] = zip_bytes_written
        if args.output_dir is not None:
            dir_bytes_written = _write_export_directory(args.output_dir, exported['files'])
            out_summary['output_dir'] = str(args.output_dir)
            out_summary['dir_bytes_written'] = dir_bytes_written
        return out_summary

    raise ValueError('Unknown work-record action.')
