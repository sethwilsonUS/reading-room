"""Local-only service logic for the per-project Check & Proofread Studio shell.

Brings exported drafts into a project via upload (drop zone or file picker) or
the newest ``.docx`` / ``.md`` file in the user's Downloads folder, runs the
existing quotation check, stores private draft snapshots through the existing
work-record snapshot archive, and lists earlier proofreading passes and
reconciliations. Makes zero external network calls and runs no AI.
"""
from __future__ import annotations

from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Any, Literal

from .ai_policy import PolicyConfigurationError
from .assistant.budget import assistant_budget_summary
from .assistant.catalog import (
    careful_relative_cost_multiple_for_provider,
    get_provider_info,
)
from .assistant.settings import assistant_config_summary
from .citation_styles import get_citation_style_profile
from .footnote_check import FOOTNOTE_FINDING_KINDS
from .projects import ProjectNotFoundError, _require_project, load_store
from .quotation_check import (
    MAX_DOCX_BYTES,
    MAX_TEXT_DRAFT_BYTES,
    QuotationCheckError,
)
from .storage import stable
from .work_record import (
    Actor,
    SNAPSHOTS_DIRNAME,
    WorkRecordIntegrityError,
    extract_draft_text,
    validate_identifier,
    validate_multiline,
    validate_producer,
)
from .work_record.models import _assert_utf8_encodable, is_strict_int
from .work_record.proofreading import ExtractedDraft
from .work_records import (
    MAX_NOTE,
    _clip_line,
    _find_committed_entry_locked,
    _flush_pending_activities_locked,
    _flush_pending_delete_locked,
    _flush_pending_governance_locked,
    _preflight_project_activity_locked,
    _work_records_writer,
    work_record_store,
)

ALLOWED_STUDIO_EXTENSIONS = frozenset({'.docx', '.md', '.markdown', '.txt'})
DOWNLOADS_DRAFT_EXTENSIONS = frozenset({'.docx', '.md', '.markdown'})
_READ_CHUNK_BYTES = 65_536

MACOS_DOWNLOADS_PERMISSION_SHORT = 'Permission to read your Downloads folder was denied.'
MACOS_DOWNLOADS_PERMISSION_EXPLANATION = (
    'The Reading Room could not read your Downloads folder because macOS or the operating system '
    'denied folder access. On macOS, grant Downloads access in System Settings → Privacy & Security '
    '→ Files and Folders (for the Reading Room app or the terminal running it), then try again — '
    'or use the drop zone or file picker above to choose your draft directly.'
)


class DownloadsPermissionError(PermissionError):
    """Raised when the OS denies access to the Downloads folder or a draft inside it."""

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or MACOS_DOWNLOADS_PERMISSION_EXPLANATION)


class DownloadsNotFoundError(FileNotFoundError):
    """Raised when the Downloads folder or a previously previewed draft file is missing."""


class DraftChangedError(ValueError):
    """Raised when a Downloads draft changed between preview and check/snapshot."""


class DraftSizeLimitError(ValueError):
    """Raised when a draft file exceeds the quotation-upload byte safety limit."""


def resolve_downloads_dir(lib: Any) -> Path:
    """Resolve the local Downloads directory, honoring test/library injection."""
    override = getattr(lib, '_downloads_dir', None)
    if override is not None and str(override).strip():
        return Path(override).expanduser()
    env_dir = os.environ.get('LIBRARY_DOWNLOADS_DIR', '').strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / 'Downloads'


def validate_studio_filename(
    filename: str,
    *,
    allowed_extensions: frozenset[str] = ALLOWED_STUDIO_EXTENSIONS,
    preserve_whitespace: bool = False,
) -> tuple[str, Literal['docx', 'md', 'txt']]:
    """Validate a draft filename and return ``(clean_filename, canonical_format)``."""
    if not isinstance(filename, str):
        raise ValueError('Choose a supported draft file (.docx, .md, or .txt).')
    _assert_utf8_encodable(filename, 'Draft filename')
    cleaned = filename if preserve_whitespace else filename.strip()
    if not cleaned or not cleaned.strip():
        raise ValueError('Choose a supported draft file (.docx, .md, or .txt).')
    if len(cleaned) > 300:
        raise ValueError('Draft filename must be 300 characters or fewer.')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError('Draft filename cannot contain control characters.')
    if '/' in cleaned or '\\' in cleaned or cleaned in ('.', '..'):
        raise ValueError('Draft filename must be a file name without folder paths.')
    suffix = Path(cleaned).suffix.lower()
    if suffix not in allowed_extensions:
        if allowed_extensions == DOWNLOADS_DRAFT_EXTENSIONS:
            raise ValueError('Latest draft in Downloads supports .docx or .md files only.')
        raise ValueError('Unsupported file type. Choose a .docx, .md, or .txt draft file.')
    if suffix == '.docx':
        return cleaned, 'docx'
    if suffix in ('.md', '.markdown'):
        return cleaned, 'md'
    return cleaned, 'txt'


def size_limit_for_format(draft_format: str) -> int:
    """Return the exact quotation-upload byte limit for a normalized draft format."""
    if draft_format == 'docx':
        return MAX_DOCX_BYTES
    if draft_format in ('md', 'markdown', 'txt'):
        return MAX_TEXT_DRAFT_BYTES
    raise ValueError('Unsupported draft format. Choose a .docx, .md, or .txt file.')


def _normalize_explicit_format(fmt: str | None) -> Literal['docx', 'md', 'txt'] | None:
    if fmt is None:
        return None
    cleaned = str(fmt).strip().lower()
    if not cleaned or cleaned == 'auto':
        return None
    if cleaned == 'docx':
        return 'docx'
    if cleaned in ('md', 'markdown'):
        return 'md'
    if cleaned in ('txt', 'text', 'plain', 'plain_text'):
        return 'txt'
    raise ValueError('Choose a supported draft format (auto, docx, markdown, or txt).')


def _format_utc_mtime(mtime_ns: int) -> str:
    dt = datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _parse_optional_nonneg_int(raw: int | str | None, label: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f'{label} must be a non-negative integer.')
    if isinstance(raw, int):
        if raw < 0:
            raise ValueError(f'{label} must be a non-negative integer.')
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        if not cleaned.isdigit():
            raise ValueError(f'{label} must be a non-negative integer.')
        return int(cleaned)
    raise ValueError(f'{label} must be a non-negative integer.')


def _is_permission_error(exc: OSError) -> bool:
    return isinstance(exc, PermissionError) or exc.errno in (errno.EACCES, errno.EPERM)


def find_latest_download_draft(lib: Any) -> dict[str, Any]:
    """Find the newest regular ``.docx`` or ``.md`` file in the Downloads directory.

    Uses ``os.scandir`` (never ``Path.glob``) so permission denials surface
    explicitly, ignores symlinks, hidden dotfiles, and Office lock files
    (``~$...``), and never mutates any file in Downloads.
    """
    downloads_dir = resolve_downloads_dir(lib)
    best: tuple[int, str, str, Literal['docx', 'md'], int] | None = None
    try:
        with os.scandir(downloads_dir) as entries:
            for entry in entries:
                name = entry.name
                if not name or name.startswith('.') or name.startswith('~$'):
                    continue
                try:
                    valid_name, fmt = validate_studio_filename(
                        name,
                        allowed_extensions=DOWNLOADS_DRAFT_EXTENSIONS,
                        preserve_whitespace=True,
                    )
                except ValueError:
                    continue
                assert fmt in ('docx', 'md')
                try:
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    if exc.errno == errno.ENOENT:
                        continue
                    raise
                if not stat.S_ISREG(st.st_mode):
                    continue
                candidate_key = (st.st_mtime_ns, valid_name.casefold(), valid_name)
                if best is None or candidate_key > (best[0], best[1], best[2]):
                    best = (st.st_mtime_ns, valid_name.casefold(), valid_name, fmt, st.st_size)
    except OSError as exc:
        if _is_permission_error(exc):
            return {
                'status': 'permission_denied',
                'message': MACOS_DOWNLOADS_PERMISSION_SHORT,
                'explanation': MACOS_DOWNLOADS_PERMISSION_EXPLANATION,
                'candidate': None,
            }
        if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT:
            return {
                'status': 'folder_missing',
                'message': 'Your Downloads folder was not found.',
                'explanation': (
                    'No Downloads folder is available at the configured location. '
                    'Use the drop zone or file picker above to choose your draft directly.'
                ),
                'candidate': None,
            }
        if isinstance(exc, NotADirectoryError) or exc.errno == errno.ENOTDIR:
            return {
                'status': 'unreadable',
                'message': 'Your Downloads location is not a readable folder.',
                'explanation': (
                    'Use the drop zone or file picker above to choose your draft directly.'
                ),
                'candidate': None,
            }
        reason = exc.strerror or 'unexpected error'
        return {
            'status': 'unreadable',
            'message': f'Could not inspect your Downloads folder ({reason}).',
            'explanation': 'Use the drop zone or file picker above to choose your draft directly.',
            'candidate': None,
        }

    if best is None:
        return {
            'status': 'empty',
            'message': 'No .docx or .md drafts were found in your Downloads folder.',
            'explanation': (
                'Export a .docx or .md draft from your writing editor, or use the drop zone '
                'or file picker above.'
            ),
            'candidate': None,
        }

    mtime_ns, _, filename, fmt, byte_size = best
    limit = size_limit_for_format(fmt)
    oversized = byte_size > limit
    modified_at = _format_utc_mtime(mtime_ns)
    if oversized:
        message = (
            f'Newest draft in Downloads is “{filename}”, but it exceeds the '
            f'{limit:,}-byte safety limit for .{fmt} files.'
        )
        explanation = (
            f'File size is {byte_size:,} bytes (limit: {limit:,} bytes). '
            'Export a smaller copy or remove large embedded media before checking.'
        )
    else:
        message = f'Found latest draft in Downloads: “{filename}”.'
        explanation = 'Confirm this file before running a quotation check or saving a draft snapshot.'
    return {
        'status': 'found',
        'message': message,
        'explanation': explanation,
        'candidate': {
            'filename': filename,
            'draft_format': fmt,
            'byte_size': byte_size,
            'size_limit_bytes': limit,
            'oversized': oversized,
            'modified_at': modified_at,
            'mtime_ns': str(mtime_ns),
        },
    }


def read_downloads_draft(
    lib: Any,
    filename: str,
    *,
    expected_mtime_ns: int | str | None = None,
    expected_size: int | str | None = None,
) -> tuple[bytes, str, Literal['docx', 'md'], str, str, str]:
    """Safely read a validated ``.docx`` or ``.md`` file from the Downloads folder.

    Returns ``(raw_bytes, sha256_hex, draft_format, clean_filename, modified_at, mtime_ns_str)``.
    Never follows symlinks, never reads outside Downloads, enforces exact
    quotation-upload byte caps while streaming, and detects TOCTOU edits when
    ``expected_mtime_ns`` / ``expected_size`` are supplied.
    """
    clean_name, fmt = validate_studio_filename(
        filename,
        allowed_extensions=DOWNLOADS_DRAFT_EXTENSIONS,
        preserve_whitespace=True,
    )
    if clean_name.startswith('.') or clean_name.startswith('~$'):
        raise ValueError('Choose an ordinary exported .docx or .md draft from Downloads.')
    assert fmt in ('docx', 'md')
    parsed_mtime = _parse_optional_nonneg_int(expected_mtime_ns, 'expected_mtime_ns')
    parsed_size = _parse_optional_nonneg_int(expected_size, 'expected_size')
    limit = size_limit_for_format(fmt)
    downloads_dir = resolve_downloads_dir(lib)

    dir_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    try:
        dir_fd = os.open(downloads_dir, dir_flags)
    except OSError as exc:
        if _is_permission_error(exc):
            raise DownloadsPermissionError() from None
        if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT:
            raise DownloadsNotFoundError('Your Downloads folder was not found.') from None
        if isinstance(exc, NotADirectoryError) or exc.errno == errno.ENOTDIR:
            raise ValueError('Your Downloads location is not a readable folder.') from None
        raise ValueError(f'Could not open your Downloads folder ({exc.strerror or "error"}).') from None

    fd = -1
    try:
        try:
            link_st = os.lstat(clean_name, dir_fd=dir_fd)
        except OSError as exc:
            if _is_permission_error(exc):
                raise DownloadsPermissionError() from None
            if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT:
                raise DownloadsNotFoundError(
                    f'Draft “{clean_name}” is no longer in your Downloads folder. Check Downloads again.'
                ) from None
            if exc.errno == errno.ELOOP:
                raise ValueError('Draft file in Downloads must be an ordinary regular file, not a symlink.') from None
            raise ValueError(f'Could not inspect draft in Downloads ({exc.strerror or "error"}).') from None

        if stat.S_ISLNK(link_st.st_mode):
            raise ValueError('Draft file in Downloads must be an ordinary regular file, not a symlink.')
        if not stat.S_ISREG(link_st.st_mode):
            raise ValueError('Draft file in Downloads must be an ordinary regular file.')

        open_flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        try:
            fd = os.open(clean_name, open_flags, dir_fd=dir_fd)
        except OSError as exc:
            if _is_permission_error(exc):
                raise DownloadsPermissionError() from None
            if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT:
                raise DownloadsNotFoundError(
                    f'Draft “{clean_name}” is no longer in your Downloads folder. Check Downloads again.'
                ) from None
            if exc.errno == errno.ELOOP:
                raise ValueError('Draft file in Downloads must be an ordinary regular file, not a symlink.') from None
            if exc.errno == errno.ENXIO:
                raise ValueError('Draft file in Downloads must be an ordinary regular file.') from None
            raise ValueError(f'Could not read draft in Downloads ({exc.strerror or "error"}).') from None

        try:
            st = os.fstat(fd)
        except OSError as exc:
            if _is_permission_error(exc):
                raise DownloadsPermissionError() from None
            raise ValueError(
                f'Could not inspect draft in Downloads ({exc.strerror or "error"}).'
            ) from None
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Draft file in Downloads must be an ordinary regular file.')
        if parsed_mtime is not None and st.st_mtime_ns != parsed_mtime:
            raise DraftChangedError(
                'The draft in Downloads changed since you previewed it. Check Downloads again to load the updated file.'
            )
        if parsed_size is not None and st.st_size != parsed_size:
            raise DraftChangedError(
                'The draft in Downloads changed since you previewed it. Check Downloads again to load the updated file.'
            )
        if st.st_size > limit:
            raise DraftSizeLimitError(f'The selected draft exceeds the {limit:,}-byte safety limit.')
        if st.st_size == 0:
            raise ValueError('The selected draft file is empty.')

        hasher = hashlib.sha256()
        chunks: list[bytes] = []
        total = 0
        try:
            while True:
                chunk = os.read(fd, _READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise DraftSizeLimitError(f'The selected draft exceeds the {limit:,}-byte safety limit.')
                hasher.update(chunk)
                chunks.append(chunk)
            st_after = os.fstat(fd)
        except OSError as exc:
            if _is_permission_error(exc):
                raise DownloadsPermissionError() from None
            raise ValueError(
                f'Could not read draft in Downloads ({exc.strerror or "error"}).'
            ) from None
        if total == 0:
            raise ValueError('The selected draft file is empty.')
        if parsed_size is not None and total != parsed_size:
            raise DraftChangedError(
                'The draft in Downloads changed while reading it. Check Downloads again to load the updated file.'
            )
        if st_after.st_mtime_ns != st.st_mtime_ns or st_after.st_size != total:
            raise DraftChangedError(
                'The draft in Downloads changed while reading it. Check Downloads again to load the updated file.'
            )
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(dir_fd)

    raw_bytes = b''.join(chunks)
    return raw_bytes, hasher.hexdigest(), fmt, clean_name, _format_utc_mtime(st.st_mtime_ns), str(st.st_mtime_ns)


def _resolve_uploaded_draft(
    *,
    raw_bytes: bytes | None,
    filename: str,
    draft_format: str | None = None,
) -> tuple[bytes, str, Literal['docx', 'md', 'txt'], str]:
    """Validate an uploaded draft's filename, format, and quotation-upload byte cap."""
    clean_name, file_fmt = validate_studio_filename(filename, allowed_extensions=ALLOWED_STUDIO_EXTENSIONS)
    explicit_fmt = _normalize_explicit_format(draft_format)
    if explicit_fmt is not None and explicit_fmt != file_fmt:
        raise ValueError(
            f'Draft format {explicit_fmt!r} does not match file extension for “{clean_name}”.'
        )
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise ValueError('Choose a .docx, .md, or .txt draft file before continuing.')
    payload = bytes(raw_bytes)
    if len(payload) == 0:
        raise ValueError('The submitted draft file is empty.')
    limit = size_limit_for_format(file_fmt)
    if len(payload) > limit:
        raise DraftSizeLimitError(f'The submitted draft exceeds the {limit:,}-byte safety limit.')
    return payload, hashlib.sha256(payload).hexdigest(), file_fmt, clean_name


def derive_draft_snapshots(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Derive recorded draft snapshots (standalone and pass-linked) newest-first."""
    snapshots: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get('entry_type') != 'draft_snapshot':
            continue
        details = entry.get('details')
        if not isinstance(details, dict):
            details = {}
        entry_id = entry.get('entry_id') if isinstance(entry.get('entry_id'), str) else ''
        raw_seq = entry.get('seq')
        seq = raw_seq if is_strict_int(raw_seq) else 0
        timestamp = entry.get('timestamp') if isinstance(entry.get('timestamp'), str) else ''
        snapshot_id = details.get('snapshot_id') if isinstance(details.get('snapshot_id'), str) else ''
        snapshot_date = details.get('snapshot_date') if isinstance(details.get('snapshot_date'), str) else timestamp[:10]
        captured_at = details.get('captured_at') if isinstance(details.get('captured_at'), str) else timestamp
        draft_format = details.get('draft_format') if isinstance(details.get('draft_format'), str) else ''
        filename = details.get('filename') if isinstance(details.get('filename'), str) else ''
        source_origin = details.get('source_origin') if isinstance(details.get('source_origin'), str) else ''
        content_sha256 = details.get('content_sha256') if isinstance(details.get('content_sha256'), str) else ''
        pass_id = details.get('pass_id') if isinstance(details.get('pass_id'), str) else ''
        note = details.get('note') if isinstance(details.get('note'), str) else ''
        summary = entry.get('summary') if isinstance(entry.get('summary'), str) else ''
        raw_size = details.get('byte_size')
        raw_bp = details.get('body_paragraph_count')
        raw_fn = details.get('footnote_count')
        raw_cc = details.get('char_count')
        managed_archive = details.get('managed_snapshot_archive') is True
        snapshots.append({
            'entry_id': entry_id,
            'seq': seq,
            'timestamp': timestamp,
            'snapshot_id': snapshot_id,
            'snapshot_date': snapshot_date,
            'captured_at': captured_at,
            'draft_format': draft_format,
            'filename': filename,
            'source_origin': source_origin,
            'content_sha256': content_sha256,
            'byte_size': raw_size if is_strict_int(raw_size) and raw_size >= 0 else None,
            'body_paragraph_count': raw_bp if is_strict_int(raw_bp) and raw_bp >= 0 else None,
            'footnote_count': raw_fn if is_strict_int(raw_fn) and raw_fn >= 0 else None,
            'char_count': raw_cc if is_strict_int(raw_cc) and raw_cc >= 0 else None,
            'managed_snapshot_archive': managed_archive,
            'pass_id': pass_id,
            'note': note,
            'summary': summary,
        })
    snapshots.reverse()
    return snapshots


def _extract_work_record_studio_state(lib: Any, project_id: str) -> dict[str, Any]:
    """Load work-record verification, snapshots, and proofreading passes honestly."""
    try:
        wr = lib.project_work_record(project_id)
    except (OSError, ValueError, PolicyConfigurationError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        return {
            'work_record_valid': False,
            'work_record_status': 'unavailable',
            'work_record_verification_unavailable': True,
            'work_record_error': f'Could not load project work record ({reason}).',
            'draft_snapshots': [],
            'proofreading_passes': [],
        }

    verification = wr.get('verification') if isinstance(wr.get('verification'), dict) else {}
    status = verification.get('status') if isinstance(verification.get('status'), str) else 'unknown'
    unavailable = bool(wr.get('verification_unavailable')) or status == 'unavailable'
    valid = bool(verification.get('valid', False)) and not unavailable
    raw_issues = verification.get('issues') if isinstance(verification.get('issues'), list) else []
    first_issue = ''
    for item in raw_issues:
        if isinstance(item, dict) and isinstance(item.get('message'), str) and item['message'].strip():
            first_issue = item['message'].strip()
            break
    if unavailable:
        wr_error = first_issue or 'Work-record verification is currently unavailable.'
        return {
            'work_record_valid': False,
            'work_record_status': status,
            'work_record_verification_unavailable': True,
            'work_record_error': wr_error,
            'draft_snapshots': [],
            'proofreading_passes': [],
        }

    raw_entries = wr.get('entries') if isinstance(wr.get('entries'), list) else []
    raw_passes = wr.get('proofreading_passes') if isinstance(wr.get('proofreading_passes'), list) else []
    wr_error = ''
    if not valid:
        wr_error = first_issue or 'Work-record hash-chain verification failed.'
    return {
        'work_record_valid': valid,
        'work_record_status': status,
        'work_record_verification_unavailable': False,
        'work_record_error': wr_error,
        'draft_snapshots': derive_draft_snapshots(raw_entries),
        'proofreading_passes': list(reversed(raw_passes)),
    }


def _studio_assistant_status(lib: Any) -> dict[str, Any]:
    """Build a read-only, zero-Keychain assistant readiness summary for Studio."""
    summary = assistant_config_summary(lib.state)
    provider_id = str(summary.get('provider') or 'openai')
    try:
        info = get_provider_info(provider_id)
        provider_display = info.display_name
        careful = info.levels['careful']
        everyday = info.levels['everyday']
        careful_id = careful.model_id
        careful_label = f'{careful.label} ({careful.display_name})'
        everyday_id = everyday.model_id
        everyday_label = f'{everyday.label} ({everyday.display_name})'
        careful_multiple = careful_relative_cost_multiple_for_provider(info)
    except (ValueError, KeyError):
        provider_display = provider_id
        careful_id = ''
        careful_label = 'Careful'
        everyday_id = ''
        everyday_label = 'Everyday'
        careful_multiple = None

    budget_info = assistant_budget_summary(lib.state)
    budget_accepted: bool | None = (
        bool(budget_info['accepted']) if not budget_info.get('unavailable') else None
    )
    budget_at_limit = bool(budget_info.get('at_limit', False))
    budget_summary_text = str(budget_info.get('summary_text') or '')

    custom_active = bool(summary.get('custom_model_active', False))
    custom_model_id = str(summary.get('active_model_id') or '') if custom_active else None

    return {
        'enabled': bool(summary.get('enabled', False)),
        'unavailable': bool(summary.get('unavailable', False)),
        'error': str(summary.get('error') or ''),
        'provider': provider_id,
        'provider_display_name': provider_display,
        'default_proofread_level': 'careful',
        'careful_model_id': careful_id,
        'careful_model_label': careful_label,
        'careful_relative_cost_multiple': careful_multiple,
        'everyday_model_id': everyday_id,
        'everyday_model_label': everyday_label,
        'custom_model_active': custom_active,
        'custom_model_id': custom_model_id,
        'instruction_version': 'proofread-v1',
        'budget_accepted': budget_accepted,
        'budget_at_limit': budget_at_limit,
        'budget_summary_text': budget_summary_text,
    }


def studio_page_data(lib: Any, project_id: str) -> dict[str, Any]:
    """Assemble typed page data for the per-project Check & Proofread Studio."""
    clean_pid = validate_identifier(project_id, 'project')
    project_item = lib.project(clean_pid)
    wr_state = _extract_work_record_studio_state(lib, project_item['id'])

    acks: list[dict[str, Any]] = []
    acks_unavailable = False
    acks_error = ''
    try:
        raw_acks = lib.quotation_acknowledgments(project_item['id'], include_revoked=True)
        acks = list(raw_acks) if isinstance(raw_acks, list) else []
    except (OSError, ValueError, PolicyConfigurationError) as exc:
        acks_unavailable = True
        acks_error = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)

    fn_acks: list[dict[str, Any]] = []
    fn_acks_unavailable = False
    fn_acks_error = ''
    try:
        raw_pre_acks = lib.pre_submission_acknowledgments(project_item['id'], include_revoked=True)
        fn_acks = [
            item for item in (raw_pre_acks if isinstance(raw_pre_acks, list) else [])
            if isinstance(item, dict) and item.get('finding_kind') in FOOTNOTE_FINDING_KINDS
        ]
    except (OSError, ValueError, PolicyConfigurationError) as exc:
        fn_acks_unavailable = True
        fn_acks_error = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)

    active_style_id = str(
        project_item.get('effective_citation_style') or project_item.get('citation_style') or ''
    ).strip()
    style_profile = get_citation_style_profile(active_style_id) if active_style_id else None

    return {
        'project': project_item,
        'work_record_enabled': bool(project_item.get('work_record_enabled', False)),
        'work_record_valid': wr_state['work_record_valid'],
        'work_record_status': wr_state['work_record_status'],
        'work_record_verification_unavailable': wr_state['work_record_verification_unavailable'],
        'work_record_error': wr_state['work_record_error'],
        'acknowledgments': acks,
        'acknowledgments_unavailable': acks_unavailable,
        'acknowledgments_error': acks_error,
        'footnote_acknowledgments': fn_acks,
        'footnote_acknowledgments_unavailable': fn_acks_unavailable,
        'footnote_acknowledgments_error': fn_acks_error,
        'draft_snapshots': wr_state['draft_snapshots'],
        'proofreading_passes': wr_state['proofreading_passes'],
        'assistant_status': _studio_assistant_status(lib),
        'citation_style_profile': style_profile.to_public_dict() if style_profile is not None else None,
        'upload_limits': {
            'docx_bytes': MAX_DOCX_BYTES,
            'text_bytes': MAX_TEXT_DRAFT_BYTES,
        },
        'report': None,
        'footnote_report': None,
        'message': '',
        'error': '',
    }


def run_studio_quotation_check(
    lib: Any,
    project_id: str,
    *,
    draft_source: str = 'upload',
    raw_bytes: bytes | None = None,
    filename: str = '',
    draft_format: str | None = None,
    download_filename: str | None = None,
    expected_mtime_ns: int | str | None = None,
    expected_size: int | str | None = None,
) -> dict[str, Any]:
    """Run the existing quotation check on a Studio draft (upload or Downloads)."""
    clean_pid = validate_identifier(project_id, 'project')
    # Verify the project exists before inspecting files.
    lib.project(clean_pid)

    if draft_source not in ('upload', 'downloads'):
        raise ValueError('Choose a valid draft source (upload or downloads).')

    if draft_source == 'downloads':
        if not isinstance(download_filename, str) or not download_filename.strip():
            raise ValueError('Select a draft from Downloads before checking quotations.')
        payload_bytes, _, file_fmt, clean_name, _, _ = read_downloads_draft(
            lib,
            download_filename,
            expected_mtime_ns=expected_mtime_ns,
            expected_size=expected_size,
        )
    else:
        payload_bytes, _, file_fmt, clean_name = _resolve_uploaded_draft(
            raw_bytes=raw_bytes,
            filename=filename,
            draft_format=draft_format,
        )

    qc_fmt = 'markdown' if file_fmt == 'md' else file_fmt
    report = lib.check_quotations(
        raw_bytes=payload_bytes,
        text=None,
        fmt=qc_fmt,
        filename=clean_name,
        project_id=clean_pid,
    )
    footnote_report = lib.check_footnotes(
        raw_bytes=payload_bytes,
        text=None,
        fmt=qc_fmt,
        filename=clean_name,
        project_id=clean_pid,
        quotation_report=report,
    )

    acks: list[dict[str, Any]] = []
    acks_unavailable = False
    acks_error = ''
    try:
        raw_acks = lib.quotation_acknowledgments(clean_pid, include_revoked=True)
        acks = list(raw_acks) if isinstance(raw_acks, list) else []
    except (OSError, ValueError, PolicyConfigurationError) as exc:
        acks_unavailable = True
        acks_error = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)

    fn_acks: list[dict[str, Any]] = []
    fn_acks_unavailable = False
    fn_acks_error = ''
    try:
        raw_pre_acks = lib.pre_submission_acknowledgments(clean_pid, include_revoked=True)
        fn_acks = [
            item for item in (raw_pre_acks if isinstance(raw_pre_acks, list) else [])
            if isinstance(item, dict) and item.get('finding_kind') in FOOTNOTE_FINDING_KINDS
        ]
    except (OSError, ValueError, PolicyConfigurationError) as exc:
        fn_acks_unavailable = True
        fn_acks_error = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)

    total = int(report.get('total_quotations', 0))
    open_disc = int(report.get('open_discrepancies_count', 0))
    fn_total = int(footnote_report.get('total_notes', 0))
    fn_mismatches = int(footnote_report.get('open_mismatches_count', 0))
    fn_uncertain = int(footnote_report.get('uncertain_count', 0))
    fn_outside = int(footnote_report.get('not_in_library_count', 0))
    summary_msg = (
        f'Checked {total} {"quotation" if total == 1 else "quotations"} '
        f'({open_disc} open {"discrepancy" if open_disc == 1 else "discrepancies"}) '
        f'and {fn_total} {"footnote" if fn_total == 1 else "footnotes"} '
        f'({fn_mismatches} bibliographic {"mismatch" if fn_mismatches == 1 else "mismatches"}'
        + (f', {fn_uncertain} uncertain' if fn_uncertain > 0 else '')
        + (f', {fn_outside} not in library' if fn_outside > 0 else '')
        + f') in “{clean_name}”.'
    )
    if report.get('truncated'):
        total_found = int(report.get('total_quotations_found', total))
        summary_msg += f' Partial quotation coverage: {total_found} quotations found; checked only the first {total}.'
    if footnote_report.get('truncated'):
        fn_found = int(footnote_report.get('total_notes_found', fn_total))
        summary_msg += f' Partial footnote coverage: {fn_found} notes found; checked only the first {fn_total}.'

    return {
        'ok': True,
        'message': summary_msg,
        'report': report,
        'footnote_report': footnote_report,
        'acknowledgments': acks,
        'acknowledgments_unavailable': acks_unavailable,
        'acknowledgments_error': acks_error,
        'footnote_acknowledgments': fn_acks,
        'footnote_acknowledgments_unavailable': fn_acks_unavailable,
        'footnote_acknowledgments_error': fn_acks_error,
    }


def _studio_snapshot_fingerprint(
    *,
    actor: Actor,
    filename: str,
    draft_format: str,
    content_sha256: str,
    byte_size: int,
    source_origin: str,
    source_mtime_ns: str = '',
    note: str,
) -> str:
    payload = json.dumps(
        {
            'actor': actor.to_dict(),
            'filename': filename,
            'draft_format': draft_format,
            'content_sha256': content_sha256,
            'byte_size': byte_size,
            'source_origin': source_origin,
            'source_mtime_ns': source_mtime_ns,
            'note': note,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _build_snapshot_response_from_entry(
    entry: dict[str, Any],
    *,
    already_archived: bool,
    replayed: bool,
    draft_snapshots: list[dict[str, Any]],
    refresh_failed: bool,
) -> dict[str, Any]:
    details = entry.get('details') if isinstance(entry.get('details'), dict) else {}
    snapshot_id = str(details.get('snapshot_id') or '')
    draft_format = str(details.get('draft_format') or 'md')
    filename = str(details.get('filename') or 'draft')
    byte_size = details.get('byte_size') if is_strict_int(details.get('byte_size')) else 0
    content_sha256 = str(details.get('content_sha256') or '')
    captured_at = str(details.get('captured_at') or entry.get('timestamp') or '')
    snapshot_date = str(details.get('snapshot_date') or captured_at[:10])
    body_para = details.get('body_paragraph_count') if is_strict_int(details.get('body_paragraph_count')) else 0
    fn_count = details.get('footnote_count') if is_strict_int(details.get('footnote_count')) else 0
    if replayed:
        msg = f'Draft snapshot “{filename}” ({snapshot_id}) was already saved to the work record.'
    else:
        msg = f'Saved .{draft_format} draft snapshot “{filename}” ({snapshot_id}, {byte_size:,} bytes) to the project work record.'
    if refresh_failed:
        msg += ' Reload the page if the saved snapshots list did not update.'
    return {
        'ok': True,
        'message': msg,
        'snapshot_id': snapshot_id,
        'draft_format': draft_format,
        'filename': filename,
        'byte_size': byte_size,
        'content_sha256': content_sha256,
        'captured_at': captured_at,
        'snapshot_date': snapshot_date,
        'body_paragraph_count': body_para,
        'footnote_count': fn_count,
        'already_archived': already_archived,
        'replayed': replayed,
        'refresh_failed': refresh_failed,
        'entry': entry,
        'draft_snapshots': draft_snapshots,
    }


def save_studio_draft_snapshot(
    lib: Any,
    project_id: str,
    *,
    draft_source: str = 'upload',
    raw_bytes: bytes | None = None,
    filename: str = '',
    draft_format: str | None = None,
    download_filename: str | None = None,
    expected_mtime_ns: int | str | None = None,
    expected_size: int | str | None = None,
    note: str = '',
    request_id: str | None = None,
    producer: str = 'reading_room_ui',
) -> dict[str, Any]:
    """Store the exact draft file privately via WorkRecordStore and record a chained entry."""
    clean_pid = validate_identifier(project_id, 'project')
    lib.project(clean_pid)
    cleaned_producer = validate_producer(producer)
    cleaned_note = validate_multiline(
        '' if note is None else note,
        'Snapshot note',
        maximum=MAX_NOTE,
        required=False,
    )
    cleaned_req_id: str | None = None
    if request_id is not None and str(request_id).strip():
        cleaned_req_id = validate_identifier(str(request_id).strip(), 'request')
    if draft_source not in ('upload', 'downloads'):
        raise ValueError('Choose a valid draft source (upload or downloads).')

    author_actor = Actor.user()
    entry_id = (
        stable('wre_ds', clean_pid, cleaned_req_id)
        if cleaned_req_id is not None
        else None
    )

    # Validate file metadata early and resolve payload bytes outside the writer lock.
    # For Downloads retries with an explicit request_id, remember any read error so an
    # already-committed idempotent entry can still be recovered safely even if the
    # source file in Downloads changed or was removed after commit.
    payload_bytes: bytes | None = None
    sha256_hex: str | None = None
    extracted_draft: ExtractedDraft | None = None
    resolved_mtime_ns_str = ''
    file_fmt: Literal['docx', 'md', 'txt']
    clean_name: str
    deferred_downloads_error: Exception | None = None
    parsed_expected_mtime_ns = _parse_optional_nonneg_int(expected_mtime_ns, 'expected_mtime_ns')
    parsed_expected_size = _parse_optional_nonneg_int(expected_size, 'expected_size')

    if draft_source == 'downloads':
        if not isinstance(download_filename, str) or not download_filename.strip():
            raise ValueError('Select a draft from Downloads before saving a snapshot.')
        clean_name, file_fmt = validate_studio_filename(
            download_filename,
            allowed_extensions=DOWNLOADS_DRAFT_EXTENSIONS,
            preserve_whitespace=True,
        )
        try:
            payload_bytes, sha256_hex, dl_fmt, clean_name, _, resolved_mtime_ns_str = read_downloads_draft(
                lib,
                clean_name,
                expected_mtime_ns=expected_mtime_ns,
                expected_size=expected_size,
            )
            file_fmt = dl_fmt
            extracted_draft = extract_draft_text(payload_bytes, file_fmt)
        except (DownloadsNotFoundError, DraftChangedError, DownloadsPermissionError) as exc:
            if entry_id is None:
                raise
            deferred_downloads_error = exc
    else:
        payload_bytes, sha256_hex, file_fmt, clean_name = _resolve_uploaded_draft(
            raw_bytes=raw_bytes,
            filename=filename,
            draft_format=draft_format,
        )
        extracted_draft = extract_draft_text(payload_bytes, file_fmt)

    request_fingerprint: str | None = None
    if cleaned_req_id is not None and payload_bytes is not None and sha256_hex is not None:
        request_fingerprint = _studio_snapshot_fingerprint(
            actor=author_actor,
            filename=clean_name,
            draft_format=file_fmt,
            content_sha256=sha256_hex,
            byte_size=len(payload_bytes),
            source_origin=draft_source,
            source_mtime_ns=resolved_mtime_ns_str if draft_source == 'downloads' else '',
            note=cleaned_note,
        )

    def _check_snapshot_conflict(existing_entry: dict[str, Any]) -> None:
        existing_details = existing_entry.get('details')
        if (
            existing_entry.get('entry_type') != 'draft_snapshot'
            or existing_entry.get('actor') != author_actor.to_dict()
            or not isinstance(existing_details, dict)
        ):
            raise ValueError('That request_id was already used for a different draft snapshot.')
        if (
            draft_source == 'downloads'
            and parsed_expected_mtime_ns is not None
            and existing_details.get('source_mtime_ns') != str(parsed_expected_mtime_ns)
        ):
            raise ValueError('That request_id was already used for a different draft snapshot.')
        saved_fp = existing_details.get('request_fingerprint')
        if request_fingerprint is not None and isinstance(saved_fp, str) and saved_fp:
            if saved_fp != request_fingerprint:
                raise ValueError('That request_id was already used for a different draft snapshot.')
            return
        if (
            existing_details.get('filename') != clean_name
            or existing_details.get('draft_format') != file_fmt
            or existing_details.get('source_origin', '') != draft_source
            or existing_details.get('note', '') != cleaned_note
            or (parsed_expected_size is not None and existing_details.get('byte_size') != parsed_expected_size)
            or (sha256_hex is not None and existing_details.get('content_sha256') != sha256_hex)
        ):
            raise ValueError('That request_id was already used for a different draft snapshot.')

    wr_store = work_record_store(lib)
    replayed = False
    already_archived = False

    with _work_records_writer(lib):
        from .usage_migration import recover_pending_migrations_if_needed_locked

        recover_pending_migrations_if_needed_locked(lib)
        if entry_id is not None:
            store = load_store(lib)
            raw_project = _require_project(store, clean_pid)
            if raw_project.get('work_record_pending_delete'):
                _flush_pending_delete_locked(lib, store, raw_project, wr_store)
            elif not raw_project.get('archived') and raw_project.get('work_record_pending_event'):
                _flush_pending_governance_locked(lib, store, raw_project, wr_store)
            if not raw_project.get('archived'):
                _flush_pending_activities_locked(lib, wr_store, project_id=clean_pid)
            existing_entry = _find_committed_entry_locked(wr_store, clean_pid, entry_id)
            if existing_entry is not None:
                _check_snapshot_conflict(existing_entry)
                replayed = True
                already_archived = True
                committed_entry = existing_entry

        if not replayed:
            if deferred_downloads_error is not None:
                raise deferred_downloads_error
            assert payload_bytes is not None
            project = _preflight_project_activity_locked(
                lib,
                clean_pid,
                wr_store,
                require_enabled=True,
            )
            assert project is not None
            archived = wr_store.archive_draft_snapshot_bytes(
                payload_bytes,
                draft_format=file_fmt,
                filename=clean_name,
                source_path=f'studio:{draft_source}',
                extracted=extracted_draft,
            )
            snap = archived['snapshot']
            already_archived = bool(archived['already_archived'])
            wr_store.record_draft_capture(project['id'], snap)

            captured_at = str(snap['archived_at'])
            snapshot_date = captured_at[:10]
            archive_relpath = f"{SNAPSHOTS_DIRNAME}/{snap['snapshot_id']}/{snap['archive_filename']}"
            details: dict[str, Any] = {
                'snapshot_id': snap['snapshot_id'],
                'snapshot_date': snapshot_date,
                'captured_at': captured_at,
                'draft_format': snap['draft_format'],
                'filename': snap['raw_filename'],
                'source_origin': draft_source,
                'content_sha256': snap['content_sha256'],
                'byte_size': snap['byte_size'],
                'archive_relpath': archive_relpath,
                'managed_snapshot_archive': True,
                'extracted_text_sha256': snap['extracted_text_sha256'],
                'body_paragraph_count': snap['body_paragraph_count'],
                'footnote_count': snap['footnote_count'],
                'char_count': snap['char_count'],
            }
            if draft_source == 'downloads' and resolved_mtime_ns_str:
                details['source_mtime_ns'] = resolved_mtime_ns_str
            if cleaned_note:
                details['note'] = cleaned_note
            if request_fingerprint is not None:
                details['request_fingerprint'] = request_fingerprint

            summary = _clip_line(
                f"Saved .{snap['draft_format']} draft snapshot ({snap['byte_size']:,} bytes) "
                'in Check & Proofread Studio.'
            )
            written = wr_store.append(
                project['id'],
                actor=author_actor,
                entry_type='draft_snapshot',
                category='author_work',
                attestation='system_recorded',
                producer=cleaned_producer,
                summary=summary,
                details=details,
                entry_id=entry_id,
            )
            committed_entry = written.to_dict()

    refresh_failed = False
    draft_snapshots: list[dict[str, Any]] = []
    try:
        wr_state = _extract_work_record_studio_state(lib, clean_pid)
        if wr_state['work_record_verification_unavailable']:
            refresh_failed = True
        else:
            draft_snapshots = wr_state['draft_snapshots']
    except (OSError, ValueError):
        refresh_failed = True

    return _build_snapshot_response_from_entry(
        committed_entry,
        already_archived=already_archived,
        replayed=replayed,
        draft_snapshots=draft_snapshots,
        refresh_failed=refresh_failed,
    )


__all__ = [
    'ALLOWED_STUDIO_EXTENSIONS',
    'DOWNLOADS_DRAFT_EXTENSIONS',
    'DownloadsNotFoundError',
    'DownloadsPermissionError',
    'DraftChangedError',
    'DraftSizeLimitError',
    'MACOS_DOWNLOADS_PERMISSION_EXPLANATION',
    'MACOS_DOWNLOADS_PERMISSION_SHORT',
    'derive_draft_snapshots',
    'find_latest_download_draft',
    'read_downloads_draft',
    'resolve_downloads_dir',
    'run_studio_quotation_check',
    'save_studio_draft_snapshot',
    'size_limit_for_format',
    'studio_page_data',
    'validate_studio_filename',
]
