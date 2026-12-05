"""Reviewable, reversible migration of legacy research-use labels into Series and Projects.

Workflow:
1. `propose_usage_migration` scans `usage.jsonl` (read-only on `usage.jsonl` and
   `projects.json`), clusters drifted label shapes with generic, configurable rules,
   and writes a private JSON plan plus a human-readable Markdown review summary
   under `<library_root>/.library/usage-migrations/`.
2. The researcher reviews and optionally edits the JSON plan file, and may run
   `validate_usage_migration` to verify every field and coverage rule without
   modifying any library state.
3. `apply_usage_migration(..., confirm=True)` validates the reviewed plan strictly,
   records an automatic verified backup snapshot of `usage.jsonl` and `projects.json`,
   creates or reuses target Series and Projects, attaches verified `project_id` links
   (or explicit `unassigned` status) while preserving all original legacy labels and
   fields untouched, and records a durable confirmation receipt in `history.jsonl`.
   Re-applying the same confirmed plan is a clean no-op.
4. `rollback_usage_migration` verifies backup integrity and atomically restores the
   pre-migration `usage.jsonl` and `projects.json` snapshots.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import copy
import datetime as dt
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import stat
import tempfile
from typing import Any
import unicodedata

from .ai_policy import MAX_JSON_DEPTH, PolicyConfigurationError
from .projects import (
    MAX_TITLE,
    SCHEMA_VERSION as PROJECTS_SCHEMA_VERSION,
    STORE_FILENAME as PROJECTS_STORE_FILENAME,
    _ID_RE,
    _build_project_record_locked,
    _clean_id,
    _clean_line,
    _empty_store as _empty_projects_store,
    validate_store_data as validate_projects_store_data,
)
from .storage import now, uid, writer
from .work_record_cli import _atomic_rename_no_clobber

PLAN_SCHEMA_VERSION = 1
BACKUP_SCHEMA_VERSION = 1
MIGRATIONS_DIRNAME = 'usage-migrations'
BACKUPS_DIRNAME = 'backups'
HISTORY_FILENAME = 'history.jsonl'
PENDING_APPLY_FILENAME = '.pending-apply.json'
PENDING_ROLLBACK_FILENAME = '.pending-rollback.json'
GENERATION_FLOORS_FILENAME = '.work-record-generations.json'
USAGE_FILENAME = 'usage.jsonl'

VALID_BACKUP_STATUSES = frozenset({
    'pre_apply',
    'applying',
    'applied',
    'failed_reverted',
    'failed_revert_error',
})

MAX_PLAN_BYTES = 10 * 1024 * 1024
MAX_RULES_BYTES = 512 * 1024
MAX_REASON_CHARS = 1_000
MAX_NOTE_CHARS = 2_000
MAX_CONFIRMED_BY_CHARS = 240
MAX_SAMPLE_IDS = 5
MAX_ALTERNATE_LABELS = 10

VALID_PLAN_STATUSES = frozenset({'proposed', 'confirmed'})
VALID_MAPPING_ACTIONS = frozenset({'map', 'unassigned'})
VALID_PARENT_TYPES = frozenset({'series', 'course', 'standalone'})
VALID_CONFIDENCES = frozenset({'high', 'proposed', 'needs_review'})

ALLOWED_PLAN_KEYS = frozenset({
    'schema_version',
    'migration_id',
    'created_at',
    'status',
    'source_snapshot',
    'review_instructions',
    'mappings',
    'summary',
    'review_markdown_path',
})
ALLOWED_SNAPSHOT_KEYS = frozenset({
    'usage_events_total',
    'already_assigned_events',
    'already_unassigned_events',
    'unmigrated_events',
    'target_events',
    'target_labels',
    'include_unassigned',
    'unmigrated_events_sha256',
})
ALLOWED_MAPPING_KEYS = frozenset({
    'legacy_label',
    'unlabeled',
    'event_count',
    'sample_event_ids',
    'label_fields',
    'alternate_labels',
    'action',
    'target',
    'reason',
    'confidence',
    'match_rule',
    'review_note',
})
ALLOWED_TARGET_KEYS = frozenset({
    'parent_type',
    'series_id',
    'series_title',
    'course_id',
    'project_id',
    'project_title',
    'project_date',
})
ALLOWED_RULES_KEYS = frozenset({
    'series_aliases',
    'standalone_labels',
    'unassigned_labels',
    'ignore_path_segments',
})

GENERIC_ROOT_SEGMENTS = frozenset({
    'users', 'home', 'tmp', 'temp', 'var', 'private', 'volumes', 'mnt', 'opt',
    'etc', 'usr', 'dev', 'work', 'workspace', 'workspaces', 'documents',
    'desktop', 'downloads', 'dropbox', 'icloud', 'onedrive', 'repos', 'repo',
    'git', 'src', 'projects', 'code', '_work', 'output', 'build', 'dist',
    'data', 'library', 'shared', 'public',
})
TRANSPARENT_SUBDIRS = frozenset({
    'lessons', 'lesson', 'sessions', 'session', 'notes', 'note', 'drafts',
    'draft', 'archive', 'archives', 'materials', 'episodes', 'issues',
    'entries', 'posts', 'readings', 'weeks', 'units', 'modules',
    'supplements', 'files', 'daily-inspiration',
})
MINOR_TITLE_WORDS = frozenset({
    'a', 'an', 'and', 'as', 'at', 'by', 'for', 'from', 'in', 'of', 'on',
    'or', 'the', 'to', 'with',
})

_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_WINDOWS_DRIVE_RE = re.compile(r'^[A-Za-z]:[\\/]')
_URL_RE = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*://')
_DATE_CANDIDATE_RE = re.compile(r'(?<!\d)((?:19|20)\d{2})([-_./])(\d{1,2})\2(\d{1,2})(?!\d)')
_COMPACT_DATE_RE = re.compile(r'(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)')
_FILE_EXT_RE = re.compile(r'\.(?:json|jsonl|md|txt|docx|epub|pdf|html|htm|csv|yaml|yml)$', re.IGNORECASE)


# ---------------------------------------------------------------------------
# Atomic I/O and path / symlink safety guards
# ---------------------------------------------------------------------------

def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fsync_dir(path: Path) -> None:
    """Flush directory entry changes (mkdir, link, rename, unlink) to stable storage."""
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    try:
        dir_fd = os.open(path, flags)
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise OSError(exc.errno, f'Directory fsync failed: {detail}') from None
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise OSError(exc.errno, f'Directory fsync failed: {detail}') from None
    finally:
        os.close(dir_fd)


def _lstat_optional(path: Path, *, label: str) -> os.stat_result | None:
    """Return `os.lstat(path)`, or `None` if absent, mapping other OS errors to `ValueError`."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ValueError(f'{label} cannot be accessed safely ({detail}).') from None


def _scandir_sorted(path: Path, *, label: str) -> list[os.DirEntry[str]]:
    """List directory entries sorted by name, redacting filesystem paths on OSError."""
    try:
        with os.scandir(path) as entries:
            return sorted(entries, key=lambda item: item.name)
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ValueError(f'{label} cannot be listed safely ({detail}).') from None


def _split_jsonl_lines(text: str) -> list[str]:
    """Split JSONL strictly on physical LF boundaries (never Unicode U+2028/U+2029/U+0085)."""
    return [raw_line.rstrip('\r') for raw_line in text.split('\n')]


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f'non-standard JSON constant {token!r} is not allowed')


def _mkdir_durable(path: Path, *, exist_ok: bool = True, stop_at: Path | None = None) -> None:
    """Create a directory (and any missing parents) and fsync newly created parent directories."""
    path = Path(path)
    missing: list[Path] = []
    cur = path
    while True:
        try:
            cur_st = os.lstat(cur)
        except FileNotFoundError:
            cur_st = None
        except NotADirectoryError:
            if cur.parent == cur:
                raise ValueError(f'Directory path {cur.name!r} must be a directory, not a file.') from None
            cur = cur.parent
            continue
        except OSError as exc:
            detail = exc.strerror or type(exc).__name__
            raise ValueError(f'Directory path {cur.name!r} cannot be accessed safely ({detail}).') from None
        if cur_st is not None:
            if stat.S_ISLNK(cur_st.st_mode):
                raise ValueError(f'Directory path {cur.name!r} cannot be a symbolic link.')
            if not stat.S_ISDIR(cur_st.st_mode):
                raise ValueError(f'Directory path {cur.name!r} must be a directory, not a file.')
            break
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    if stop_at is not None:
        stop_path = Path(stop_at)
        if path.is_relative_to(stop_path):
            rel = path.relative_to(stop_path)
            if rel.parts:
                _check_no_symlinks_under(stop_path, rel, f'Directory path {path.name!r}')
                leaf_st = _lstat_optional(path, label=f'Directory path {path.name!r}')
                if leaf_st is not None and not stat.S_ISDIR(leaf_st.st_mode):
                    raise ValueError(f'Directory path {path.name!r} must be a directory, not a file.')
    if not missing:
        if not exist_ok:
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), path.name)
        return
    for folder in reversed(missing):
        folder.mkdir(exist_ok=(True if folder != path else exist_ok))
        _fsync_dir(folder.parent)


def _unlink_if_exists_durable(path: Path) -> None:
    """Unlink `path` if present and fsync its parent directory."""
    try:
        path.unlink()
    except FileNotFoundError:
        return
    _fsync_dir(path.parent)


def _atomic_bytes(path: Path, data: bytes) -> None:
    path = Path(path)
    st = _lstat_optional(path, label=f'Target path {path.name!r}')
    if st is not None and stat.S_ISLNK(st.st_mode):
        raise ValueError(f'Target path {path.name!r} cannot be a symbolic link.')
    _mkdir_durable(path.parent, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    temp_removed = False
    try:
        with os.fdopen(fd, 'wb') as stream:
            fd = -1
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        temp_removed = True
        _fsync_dir(path.parent)
    finally:
        if fd >= 0:
            os.close(fd)
        if not temp_removed:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


def _atomic_bytes_no_clobber(path: Path, data: bytes, *, label: str) -> None:
    """Atomically create `path` without overwriting any existing file or symlink."""
    path = Path(path)
    if _lstat_optional(path, label=label) is not None:
        raise ValueError(f'{label} already exists ({path.name}). Choose a new filename instead of overwriting.')
    _mkdir_durable(path.parent, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    linked = False
    temp_removed = False
    try:
        with os.fdopen(fd, 'wb') as stream:
            fd = -1
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp_name, path)
            linked = True
        except FileExistsError:
            raise ValueError(
                f'{label} already exists ({path.name}). Choose a new filename instead of overwriting.'
            ) from None
        except OSError as exc:
            enotsup = getattr(errno, 'ENOTSUP', errno.EOPNOTSUPP)
            if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, enotsup, errno.EXDEV):
                raise
            try:
                _atomic_rename_no_clobber(temp_name, path)
                temp_removed = True
            except FileExistsError:
                raise ValueError(
                    f'{label} already exists ({path.name}). Choose a new filename instead of overwriting.'
                ) from None
            except OSError as rename_exc:
                if rename_exc.errno in (errno.EPERM, errno.EOPNOTSUPP, enotsup, errno.EXDEV, errno.EINVAL, errno.ENOSYS):
                    raise ValueError(
                        f'Cannot atomically write {label} without overwriting on this filesystem ({path.name}).'
                    ) from None
                raise
        if linked:
            os.unlink(temp_name)
            temp_removed = True
        _fsync_dir(path.parent)
    finally:
        if fd >= 0:
            os.close(fd)
        if not temp_removed:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


def _atomic_json_fsync(path: Path, data: Any) -> None:
    payload = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    _atomic_bytes(path, payload)


def _read_regular_bytes_nofollow(
    path: Path,
    *,
    max_bytes: int | None = None,
    label: str,
    allow_missing: bool = False,
) -> bytes | None:
    """Open `path` with O_NOFOLLOW, verify regular file via fstat, and enforce streaming byte bounds."""
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if allow_missing:
            return None
        raise ValueError(f'{label} does not exist or is not a readable regular file.') from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f'{label} cannot be a symbolic link.') from None
        if exc.errno == errno.EISDIR:
            raise ValueError(f'{label} must refer to a regular file, not a directory.') from None
        if exc.errno == getattr(errno, 'ENXIO', -1):
            raise ValueError(f'{label} must refer to a regular file.') from None
        detail = exc.strerror or type(exc).__name__
        raise OSError(exc.errno, f'{label}: {detail}') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'{label} must refer to a regular file.')
        if max_bytes is not None and st.st_size > max_bytes:
            raise ValueError(f'{label} must be at most {max_bytes:,} bytes.')
        with os.fdopen(fd, 'rb') as stream:
            fd = -1
            if max_bytes is None:
                return stream.read()
            data = stream.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError(f'{label} must be at most {max_bytes:,} bytes.')
            return data
    finally:
        if fd >= 0:
            os.close(fd)


def _check_utf8_text(value: str, label: str) -> str:
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError(f'{label} cannot contain unpaired UTF-16 surrogate characters.') from None
    return value


def _check_no_surrogates_recursive(obj: Any, label: str, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    stack: list[tuple[Any, int]] = [(obj, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise PolicyConfigurationError(f'{label} exceeds maximum JSON nesting depth ({max_depth}).')
        if isinstance(current, str):
            _check_utf8_text(current, label)
        elif isinstance(current, float) and not math.isfinite(current):
            raise ValueError(f'{label} cannot contain non-finite floating-point numbers.')
        elif isinstance(current, dict):
            next_depth = depth + 1
            for k, v in current.items():
                if isinstance(k, str):
                    _check_utf8_text(k, label)
                stack.append((v, next_depth))
        elif isinstance(current, list):
            next_depth = depth + 1
            for item in current:
                stack.append((item, next_depth))


def _is_non_bool_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_iso_date(value: Any, label: str = 'Date') -> str:
    if not isinstance(value, str):
        raise ValueError(f'{label} must use YYYY-MM-DD format.')
    _check_utf8_text(value, label)
    if not _ISO_DATE_RE.fullmatch(value):
        raise ValueError(f'{label} must use YYYY-MM-DD format.')
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        raise ValueError(f'{label} {value!r} is not a valid calendar date.') from None
    return value


def _parse_iso_timestamp(value: Any, label: str = 'Timestamp') -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label} must be an ISO-8601 timestamp string.')
    _check_utf8_text(value, label)
    if len(value) > 10 and value[10] not in ('T', 't', ' '):
        raise ValueError(f'{label} {value!r} is not a valid ISO-8601 timestamp.')
    try:
        dt.datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f'{label} {value!r} is not a valid ISO-8601 timestamp.') from None
    return value


def _check_no_symlinks_under(anchor: Path, rel: Path, label: str) -> Path:
    current = anchor
    parts = rel.parts
    for idx, part in enumerate(parts):
        current = current / part
        st = _lstat_optional(current, label=label)
        if st is None:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f'{label} cannot traverse or reference a symbolic link.')
        if idx < len(parts) - 1 and not stat.S_ISDIR(st.st_mode):
            raise ValueError(f'{label} parent {part!r} must be a directory, not a file.')
    return current


def _check_state_dir(lib) -> None:
    state_st = _lstat_optional(lib.state, label='Private library directory (.library)')
    if state_st is None:
        return
    if stat.S_ISLNK(state_st.st_mode) or not stat.S_ISDIR(state_st.st_mode):
        raise ValueError('Research-use migration requires an ordinary .library directory.')
    for filename in ('writer.lock', USAGE_FILENAME, PROJECTS_STORE_FILENAME):
        path = lib.state / filename
        st = _lstat_optional(path, label=f'Private library file {filename!r}')
        if st is not None and (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)):
            raise ValueError(f'Private library file {filename!r} must be an ordinary regular file.')
    work_records_dir = lib.state / 'work-records'
    wr_st = _lstat_optional(work_records_dir, label="Private directory 'work-records'")
    if wr_st is not None and (stat.S_ISLNK(wr_st.st_mode) or not stat.S_ISDIR(wr_st.st_mode)):
        raise ValueError("Private directory 'work-records' must be an ordinary directory.")
    mig_dir = lib.state / MIGRATIONS_DIRNAME
    mig_st = _lstat_optional(mig_dir, label=f'Private directory {MIGRATIONS_DIRNAME!r}')
    if mig_st is None:
        return
    if stat.S_ISLNK(mig_st.st_mode) or not stat.S_ISDIR(mig_st.st_mode):
        raise ValueError(f'Private directory {MIGRATIONS_DIRNAME!r} must be an ordinary directory.')
    backups_dir = mig_dir / BACKUPS_DIRNAME
    bak_st = _lstat_optional(backups_dir, label='Migration backups directory')
    if bak_st is not None and (stat.S_ISLNK(bak_st.st_mode) or not stat.S_ISDIR(bak_st.st_mode)):
        raise ValueError('Migration backups directory must be an ordinary directory.')
    history_path = mig_dir / HISTORY_FILENAME
    hist_st = _lstat_optional(history_path, label='Migration history log')
    if hist_st is not None and (stat.S_ISLNK(hist_st.st_mode) or not stat.S_ISREG(hist_st.st_mode)):
        raise ValueError('Migration history log must be an ordinary regular file.')
    pending_apply_path = mig_dir / PENDING_APPLY_FILENAME
    apply_st = _lstat_optional(pending_apply_path, label='Pending migration apply state')
    if apply_st is not None and (stat.S_ISLNK(apply_st.st_mode) or not stat.S_ISREG(apply_st.st_mode)):
        raise ValueError('Pending migration apply state must be an ordinary regular file.')
    pending_rb_path = mig_dir / PENDING_ROLLBACK_FILENAME
    rb_st = _lstat_optional(pending_rb_path, label='Pending migration rollback state')
    if rb_st is not None and (stat.S_ISLNK(rb_st.st_mode) or not stat.S_ISREG(rb_st.st_mode)):
        raise ValueError('Pending migration rollback state must be an ordinary regular file.')


def _load_projects_store_strict(lib) -> dict[str, Any]:
    """Read and strictly validate `projects.json` in memory, failing closed on JSON `null`, symlinks, or surrogates."""
    projects_path = lib.state / PROJECTS_STORE_FILENAME
    raw_bytes = _read_regular_bytes_nofollow(
        projects_path,
        label=f'Private projects store ({PROJECTS_STORE_FILENAME})',
        allow_missing=True,
    )
    if raw_bytes is None:
        return _empty_projects_store()
    try:
        text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError:
        raise PolicyConfigurationError('The private projects store must be valid UTF-8 text.') from None
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise PolicyConfigurationError(f'The private projects store contains invalid JSON: {exc.msg}.') from None
    except RecursionError:
        raise PolicyConfigurationError('The private projects store contains excessively nested JSON.') from None
    except ValueError as exc:
        raise PolicyConfigurationError(f'The private projects store contains invalid JSON: {exc}.') from None
    try:
        _check_no_surrogates_recursive(parsed, 'Private projects store')
    except PolicyConfigurationError:
        raise
    except ValueError as exc:
        raise PolicyConfigurationError(str(exc)) from None
    if not isinstance(parsed, dict):
        raise PolicyConfigurationError('The private projects store must be a JSON object.')
    return validate_projects_store_data(parsed)


def _flush_all_pending_work_records_locked(lib, store: dict[str, Any], *, force: bool = False) -> bool:
    """Flush any pending work-record deletion or governance events on existing projects (caller holds writer(lib.state))."""
    pending_projects = [
        proj
        for proj in store['projects'].values()
        if proj.get('work_record_pending_delete') or proj.get('work_record_pending_event')
    ]
    if not pending_projects:
        return False
    from .work_record.models import WorkRecordIntegrityError
    from .work_records import _flush_pending_governance_locked, work_record_store
    wr_store = work_record_store(lib)
    flushed_any = False
    for proj in pending_projects:
        try:
            _flush_pending_governance_locked(lib, store, proj, wr_store)
            flushed_any = True
        except (ValueError, OSError, WorkRecordIntegrityError):
            if not force:
                raise
    return flushed_any


def _flush_all_pending_activities_locked(lib, *, force: bool = False) -> bool:
    """Flush any staged per-project work-record dual-log activities (caller holds writer(lib.state))."""
    from .work_record.models import WorkRecordIntegrityError, validate_identifier
    from .work_records import (
        PENDING_ACTIVITIES_PREFIX,
        WORK_RECORDS_DIRNAME,
        _flush_pending_activities_locked,
        work_record_store,
    )
    wr_dir = lib.state / WORK_RECORDS_DIRNAME
    wr_st = _lstat_optional(wr_dir, label='Work-record store directory')
    if wr_st is None:
        return False
    if stat.S_ISLNK(wr_st.st_mode):
        raise ValueError('Work-record store directory cannot be a symbolic link.')
    if not stat.S_ISDIR(wr_st.st_mode):
        raise ValueError('Work-record store directory must be a directory, not a file.')
    entries = _scandir_sorted(wr_dir, label='Work-record store directory')
    pending_project_ids: list[str] = []
    for entry in entries:
        name = entry.name
        if not (name.startswith(PENDING_ACTIVITIES_PREFIX) and name.endswith('.json')):
            continue
        candidate_pid = name[len(PENDING_ACTIVITIES_PREFIX):-len('.json')]
        try:
            cleaned_pid = validate_identifier(candidate_pid, 'project')
        except ValueError:
            continue
        if cleaned_pid != candidate_pid:
            continue
        entry_st = _lstat_optional(Path(entry.path), label='Pending work-record activity file')
        if entry_st is None:
            continue
        if stat.S_ISLNK(entry_st.st_mode):
            raise ValueError('Pending work-record activity file cannot be a symbolic link.')
        if not stat.S_ISREG(entry_st.st_mode):
            continue
        pending_project_ids.append(cleaned_pid)
    if not pending_project_ids:
        return False
    wr_store = work_record_store(lib)
    flushed_any = False
    for pid in pending_project_ids:
        try:
            if _flush_pending_activities_locked(lib, wr_store, project_id=pid):
                flushed_any = True
        except (ValueError, OSError, WorkRecordIntegrityError):
            if not force:
                raise
    return flushed_any


_RESERVED_PLAN_NAMES = frozenset({'.library', MIGRATIONS_DIRNAME.casefold(), BACKUPS_DIRNAME.casefold()})


def _validate_safe_id(value: Any, label: str) -> str:
    """Validate an identifier used in migration records and filesystem paths."""
    if not isinstance(value, str):
        raise ValueError(f'Invalid {label} identifier.')
    if (
        not value
        or value != value.strip()
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
        or '/' in value
        or '\\' in value
        or '..' in value
        or value in ('.', '..')
        or value.startswith('.')
        or not _ID_RE.fullmatch(value)
    ):
        raise ValueError(f'Invalid {label} identifier.')
    return value


def _resolve_plan_path(lib, raw_plan: str | Path, *, for_write: bool = False, label: str = 'Migration plan path') -> Path:
    """Resolve a migration plan path strictly inside `lib.state`, rejecting traversal and symlinks."""
    _check_state_dir(lib)
    if isinstance(raw_plan, Path):
        raw_text = str(raw_plan)
    elif isinstance(raw_plan, str):
        raw_text = raw_plan
    else:
        raise ValueError(f'{label} must be a path or migration ID.')
    stripped = raw_text.strip()
    if not stripped:
        raise ValueError(f'{label} is required.')
    _check_utf8_text(raw_text, label)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_text):
        raise ValueError(f'{label} cannot contain control characters.')
    if stripped.endswith(('/', '\\')):
        raise ValueError(f'{label} must name a file or migration ID, not a directory.')
    raw_segments = [seg for seg in re.split(r'[/\\]+', stripped) if seg != '']
    if not raw_segments or any(seg in ('.', '..') for seg in raw_segments):
        raise ValueError(f'{label} cannot contain dot (.) or parent-directory traversal (..) segments.')

    candidate_input = Path(stripped)
    if '..' in candidate_input.parts:
        raise ValueError(f'{label} cannot contain parent-directory traversal (..).')

    state_resolved = lib.state.resolve()
    rel: Path
    if candidate_input.is_absolute():
        if candidate_input.is_relative_to(lib.state):
            rel = candidate_input.relative_to(lib.state)
        elif candidate_input.is_relative_to(state_resolved):
            rel = candidate_input.relative_to(state_resolved)
        else:
            raise ValueError(f'{label} must stay inside the library private .library directory.')
    else:
        parts = candidate_input.parts
        if not parts:
            raise ValueError(f'{label} must name a file inside .library.')
        if len(parts) == 1:
            name = parts[0]
            if name.casefold() in _RESERVED_PLAN_NAMES:
                raise ValueError(f'{label} cannot use reserved directory name {name!r}.')
            if not name.lower().endswith('.json'):
                try:
                    name = _validate_safe_id(name, 'migration')
                except ValueError:
                    raise ValueError(f'{label} must be a valid migration ID or .json filename.') from None
                name = f'{name}-plan.json'
            rel = Path(MIGRATIONS_DIRNAME) / name
        elif parts[0] == '.library' and len(parts) >= 2:
            rel = Path(*parts[1:])
        elif parts[0] == MIGRATIONS_DIRNAME:
            rel = candidate_input
        else:
            raise ValueError(
                f'{label} must be a migration ID, a filename, or a path inside .library/{MIGRATIONS_DIRNAME}.'
            )

    if not rel.parts or rel.parts == ('.',):
        raise ValueError(f'{label} must name a file inside .library.')
    if for_write:
        if rel.parts[0] != MIGRATIONS_DIRNAME:
            raise ValueError(f'{label} must write inside .library/{MIGRATIONS_DIRNAME}.')
        if (
            rel.name.casefold() in {
                HISTORY_FILENAME.casefold(),
                PENDING_APPLY_FILENAME.casefold(),
                PENDING_ROLLBACK_FILENAME.casefold(),
                GENERATION_FLOORS_FILENAME.casefold(),
            }
            or rel.name.startswith('.')
            or (len(rel.parts) >= 2 and rel.parts[1].casefold() == BACKUPS_DIRNAME.casefold())
        ):
            raise ValueError(f'{label} cannot overwrite migration history, internal state, or backup snapshots.')
    if rel.suffix.lower() != '.json':
        raise ValueError(f'{label} must refer to a .json file.')

    target = _check_no_symlinks_under(lib.state, rel, label)
    target_st = _lstat_optional(target, label=label)
    if target_st is not None:
        if not stat.S_ISREG(target_st.st_mode):
            raise ValueError(f'{label} must refer to a regular file.')
        if not target.resolve().is_relative_to(state_resolved):
            raise ValueError(f'{label} must stay inside the library private .library directory.')
    else:
        parent_resolved = target.parent.resolve()
        if not parent_resolved.is_relative_to(state_resolved):
            raise ValueError(f'{label} must stay inside the library private .library directory.')
    return target


def _read_bounded_json_file(path: Path, *, max_bytes: int, label: str, reject_symlink: bool = True) -> tuple[bytes, Any]:
    if reject_symlink:
        st = _lstat_optional(path, label=label)
        if st is not None and stat.S_ISLNK(st.st_mode):
            raise ValueError(f'{label} cannot be a symbolic link.')
    raw_bytes = _read_regular_bytes_nofollow(path, max_bytes=max_bytes, label=label)
    assert raw_bytes is not None
    try:
        text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError(f'{label} must be valid UTF-8 text.') from None
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise ValueError(f'{label} contains invalid JSON: {exc.msg}.') from None
    except RecursionError:
        raise ValueError(f'{label} contains excessively nested JSON.') from None
    except ValueError as exc:
        raise ValueError(f'{label} contains invalid JSON: {exc}.') from None
    _check_no_surrogates_recursive(parsed, label)
    return raw_bytes, parsed


def _load_rules_file(path: Path) -> dict[str, Any]:
    raw_path_text = str(path)
    _check_utf8_text(raw_path_text, 'Rules file path')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path_text):
        raise ValueError('Rules file path cannot contain control characters.')
    st = _lstat_optional(path, label='Rules file')
    if st is not None and stat.S_ISLNK(st.st_mode):
        raise ValueError('Rules file cannot be a symbolic link.')
    _, parsed = _read_bounded_json_file(path, max_bytes=MAX_RULES_BYTES, label='Migration rules file')
    if parsed is None:
        raise ValueError('Migration rules file must contain a JSON object, not null.')
    return _validate_rules(parsed)


def _validate_rules(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {
            'series_aliases': {},
            'canonical_alias_titles': {},
            'standalone_labels': set(),
            'unassigned_labels': set(),
            'ignore_path_segments': set(),
        }
    if not isinstance(raw, dict):
        raise ValueError('Migration rules must be a JSON object.')
    _check_no_surrogates_recursive(raw, 'Migration rules')
    unknown = sorted(set(raw) - ALLOWED_RULES_KEYS)
    if unknown:
        raise ValueError(f"Unknown migration rules field(s): {', '.join(unknown)}.")

    aliases: dict[str, str] = {}
    canonical_alias_titles: dict[str, str] = {}
    alias_titles_by_casefold: dict[str, str] = {}
    raw_aliases = raw.get('series_aliases', {})
    if not isinstance(raw_aliases, dict):
        raise ValueError("Migration rules 'series_aliases' must be a JSON object mapping stems to titles.")
    for key, title in raw_aliases.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Each key in 'series_aliases' must be a non-empty string.")
        cleaned_title = _clean_line(title, 'Series alias title', maximum=MAX_TITLE, required=True)
        slug = _slugify(key)
        if not slug:
            raise ValueError(f'Series alias key {key!r} must contain letters or digits.')
        prev_slug = aliases.get(slug)
        if prev_slug is not None and prev_slug != cleaned_title:
            raise ValueError(
                f"Conflicting series_aliases titles for normalized key {slug!r}: {prev_slug!r} vs {cleaned_title!r}."
            )
        canon = _slugify(cleaned_title) or slug
        prev_canon = canonical_alias_titles.get(canon)
        if prev_canon is not None and prev_canon != cleaned_title:
            raise ValueError(
                f"Conflicting series_aliases titles for canonical series {canon!r}: {prev_canon!r} vs {cleaned_title!r}."
            )
        prev_cf = alias_titles_by_casefold.get(cleaned_title.casefold())
        if prev_cf is not None and prev_cf != cleaned_title:
            raise ValueError(
                f"Conflicting capitalization in series_aliases: {prev_cf!r} vs {cleaned_title!r}."
            )
        aliases[slug] = cleaned_title
        canonical_alias_titles[canon] = cleaned_title
        alias_titles_by_casefold[cleaned_title.casefold()] = cleaned_title

    def _string_set(field: str) -> set[str]:
        items = raw.get(field, [])
        if not isinstance(items, list):
            raise ValueError(f"Migration rules {field!r} must be a JSON list of strings.")
        out: set[str] = set()
        for item in items:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f'Every entry in {field!r} must be a non-empty string.')
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in item):
                raise ValueError(f'Entries in {field!r} cannot contain control characters.')
            out.add(item.strip().casefold())
        return out

    return {
        'series_aliases': aliases,
        'canonical_alias_titles': canonical_alias_titles,
        'standalone_labels': _string_set('standalone_labels'),
        'unassigned_labels': _string_set('unassigned_labels'),
        'ignore_path_segments': _string_set('ignore_path_segments'),
    }


# ---------------------------------------------------------------------------
# Strict usage.jsonl reading and event classification
# ---------------------------------------------------------------------------

def _read_usage_events_strict(lib) -> tuple[list[dict[str, Any]], bytes | None]:
    """Read `usage.jsonl` strictly via O_NOFOLLOW without silently dropping corrupt lines."""
    path = lib.state / USAGE_FILENAME
    raw_bytes = _read_regular_bytes_nofollow(path, label=USAGE_FILENAME, allow_missing=True)
    if raw_bytes is None:
        return [], None
    try:
        text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError('usage.jsonl must be valid UTF-8 before running migration.') from None
    events: list[dict[str, Any]] = []
    for lineno, line in enumerate(_split_jsonl_lines(text), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f'usage.jsonl line {lineno} contains invalid JSON ({exc.msg}); repair before migrating.'
            ) from None
        except RecursionError:
            raise ValueError(
                f'usage.jsonl line {lineno} contains excessively nested JSON; repair before migrating.'
            ) from None
        except ValueError as exc:
            raise ValueError(
                f'usage.jsonl line {lineno} contains invalid JSON ({exc}); repair before migrating.'
            ) from None
        _check_no_surrogates_recursive(obj, f'usage.jsonl line {lineno}')
        if not isinstance(obj, dict):
            raise ValueError(f'usage.jsonl line {lineno} must be a JSON object.')
        if 'project_id' in obj and obj['project_id'] is not None:
            if not isinstance(obj['project_id'], str) or not obj['project_id'].strip():
                raise ValueError(f'usage.jsonl line {lineno} has an invalid project_id value.')
        for field in ('project', 'destination'):
            if field in obj and obj[field] is not None and not isinstance(obj[field], str):
                raise ValueError(f'usage.jsonl line {lineno} field {field!r} must be text.')
        if 'project_migration' in obj and obj['project_migration'] is not None:
            mig = obj['project_migration']
            if not isinstance(mig, dict):
                raise ValueError(f'usage.jsonl line {lineno} field project_migration must be an object.')
            status = mig.get('status')
            if status is not None and status not in ('assigned', 'unassigned'):
                raise ValueError(f'usage.jsonl line {lineno} has invalid project_migration status {status!r}.')
        events.append(obj)
    return events, raw_bytes


def _extract_event_label(event: dict[str, Any]) -> tuple[str, str | None, str | None]:
    """Return `(primary_label, primary_field, alternate_label)` matching `enrich_usage_event`."""
    raw_project = event.get('project')
    raw_dest = event.get('destination')
    proj = raw_project.strip() if isinstance(raw_project, str) and raw_project.strip() else ''
    dest = raw_dest.strip() if isinstance(raw_dest, str) and raw_dest.strip() else ''
    if proj:
        alt = dest if dest and dest != proj else None
        return proj, 'project', alt
    if dest:
        return dest, 'destination', None
    return '', None, None


def _classify_event(event: dict[str, Any]) -> str:
    project_id = event.get('project_id')
    if isinstance(project_id, str) and project_id.strip():
        return 'assigned'
    mig = event.get('project_migration')
    if isinstance(mig, dict) and mig.get('status') == 'unassigned':
        return 'unassigned'
    return 'unmigrated'


def _target_events_fingerprint(events: list[dict[str, Any]], *, include_unassigned: bool) -> str:
    """Stable digest over the exact multiset of events targeted by a migration plan."""
    rows: list[list[Any]] = []
    for index, event in enumerate(events):
        state = _classify_event(event)
        if state == 'unmigrated' or (include_unassigned and state == 'unassigned'):
            label, field, _ = _extract_event_label(event)
            mig = event.get('project_migration') if state == 'unassigned' and isinstance(event.get('project_migration'), dict) else None
            mig_plan_sha = mig.get('plan_sha256') if mig and isinstance(mig.get('plan_sha256'), str) else ''
            mig_reason = mig.get('reason') if mig and isinstance(mig.get('reason'), str) else ''
            rows.append([
                event.get('id') if isinstance(event.get('id'), str) else f'idx:{index}',
                state,
                label,
                field,
                event.get('kind') if isinstance(event.get('kind'), str) else '',
                event.get('created_at') if isinstance(event.get('created_at'), str) else '',
                event.get('evidence') if isinstance(event.get('evidence'), str) else '',
                mig_plan_sha,
                mig_reason,
            ])
    payload = json.dumps(rows, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return _sha256_bytes(payload)


def _applied_events_fingerprint(events: list[dict[str, Any]], plan_sha256: str) -> tuple[int, int, str]:
    """Return `(assigned_count, unassigned_count, sha256)` over events stamped with `plan_sha256`."""
    rows: list[list[Any]] = []
    assigned = 0
    unassigned = 0
    for event in events:
        mig = event.get('project_migration')
        if not isinstance(mig, dict) or mig.get('plan_sha256') != plan_sha256:
            continue
        status = mig.get('status')
        pid = event.get('project_id') if isinstance(event.get('project_id'), str) else ''
        if status == 'assigned' and pid:
            assigned += 1
        elif status == 'unassigned' and not pid:
            unassigned += 1
        rows.append([
            event.get('id') if isinstance(event.get('id'), str) else '',
            status if isinstance(status, str) else '',
            pid,
            event.get('legacy_project_label') if isinstance(event.get('legacy_project_label'), str) else '',
            mig.get('reason') if isinstance(mig.get('reason'), str) else '',
            event.get('evidence') if isinstance(event.get('evidence'), str) else '',
        ])
    rows.sort()
    payload = json.dumps(rows, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return assigned, unassigned, _sha256_bytes(payload)


# ---------------------------------------------------------------------------
# Generic label parsing and two-pass clustering
# ---------------------------------------------------------------------------

def _slugify(value: str) -> str:
    """Normalize text with Unicode NFKC + casefold and join alphanumeric tokens with hyphens."""
    normalized = unicodedata.normalize('NFKC', value).casefold()
    tokens: list[str] = []
    current: list[str] = []
    for ch in normalized:
        if ch.isalnum():
            current.append(ch)
        elif current:
            tokens.append(''.join(current))
            current = []
    if current:
        tokens.append(''.join(current))
    return '-'.join(tokens)


def _collapse_title_chars(value: str) -> str:
    """Replace control characters with spaces and collapse whitespace without truncating."""
    chars = [' ' if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in value]
    return ' '.join(''.join(chars).split())


def _sanitize_for_title(value: str) -> tuple[str, bool]:
    """Remove control characters and clamp to MAX_TITLE, reporting whether modification occurred."""
    had_issue = False
    chars: list[str] = []
    for ch in value:
        code = ord(ch)
        if code < 32 or code == 127:
            had_issue = True
            chars.append(' ')
        else:
            chars.append(ch)
    collapsed = ' '.join(''.join(chars).split())
    if len(collapsed) > MAX_TITLE:
        had_issue = True
        collapsed = collapsed[:MAX_TITLE].rstrip()
    return collapsed, had_issue


def _humanize_title_full(raw: str) -> tuple[str, str, bool]:
    """Humanize a raw label segment, returning ``(clamped_title, full_untruncated_title, was_truncated)``."""
    collapsed = _collapse_title_chars(raw)
    spaced = re.sub(r'[-_]+', ' ', collapsed)
    words = [w for w in spaced.split() if w]
    if not words:
        return '', '', False
    out: list[str] = []
    last = len(words) - 1
    for i, word in enumerate(words):
        if any(ch.isupper() for ch in word):
            out.append(word)
        elif 0 < i < last and word.lower() in MINOR_TITLE_WORDS:
            out.append(word.lower())
        else:
            out.append(word[:1].upper() + word[1:])
    full_joined = ' '.join(out)
    truncated = len(collapsed) > MAX_TITLE or len(full_joined) > MAX_TITLE
    clamped = full_joined[:MAX_TITLE].rstrip() if len(full_joined) > MAX_TITLE else full_joined
    return clamped, full_joined, truncated


def _humanize_title_checked(raw: str) -> tuple[str, bool]:
    """Humanize a raw label segment and report whether clamping to MAX_TITLE truncated it."""
    clamped, _full, truncated = _humanize_title_full(raw)
    return clamped, truncated


def _humanize_title(raw: str) -> str:
    return _humanize_title_checked(raw)[0]


def _compose_titled_pair(prefix: str, suffix: str, *, sep: str = ' — ') -> tuple[str, bool, bool]:
    """Compose ``prefix + sep + suffix`` within MAX_TITLE, reserving room for the distinguishing suffix.

    Returns ``(title, prefix_truncated, suffix_truncated)``.
    """
    raw_prefix = _collapse_title_chars(prefix)
    raw_suffix = _collapse_title_chars(suffix)
    if not raw_prefix:
        clean_s, _ = _sanitize_for_title(raw_suffix)
        return clean_s, False, len(raw_suffix) > MAX_TITLE
    if not raw_suffix:
        clean_p, _ = _sanitize_for_title(raw_prefix)
        return clean_p, len(raw_prefix) > MAX_TITLE, False
    combined = f'{raw_prefix}{sep}{raw_suffix}'
    if len(combined) <= MAX_TITLE:
        return combined, False, False
    # Reserve room for sep + suffix first so distinguishing dates or subtitles are preserved.
    room_for_prefix = MAX_TITLE - len(sep) - len(raw_suffix)
    if room_for_prefix >= 16:
        short_prefix = raw_prefix[:room_for_prefix].rstrip()
        if short_prefix:
            return f'{short_prefix}{sep}{raw_suffix}', True, False
    # Suffix itself is very long: allocate up to one-third for the prefix and preserve as much suffix as fits.
    prefix_budget = min(len(raw_prefix), max(16, (MAX_TITLE - len(sep)) // 3))
    short_prefix = raw_prefix[:prefix_budget].rstrip()
    suffix_budget = max(1, MAX_TITLE - len(sep) - len(short_prefix))
    short_suffix = raw_suffix[:suffix_budget].rstrip()
    return (
        f'{short_prefix}{sep}{short_suffix}',
        len(short_prefix) < len(raw_prefix),
        len(short_suffix) < len(raw_suffix),
    )


def _extract_date_from_text(text: str) -> tuple[str | None, str, str, str | None]:
    """Extract a valid calendar date as `(iso_date, before, after, invalid_candidate)`.

    Returns `(None, text, '', invalid_token)` if a date-like token was invalid
    (such as `2026-02-30`).
    """
    invalid_candidate: str | None = None
    for match in _DATE_CANDIDATE_RE.finditer(text):
        year, month, day = int(match.group(1)), int(match.group(3)), int(match.group(4))
        try:
            iso = dt.date(year, month, day).isoformat()
        except ValueError:
            if invalid_candidate is None:
                invalid_candidate = match.group(0)
            continue
        before = text[:match.start()].strip(' -_./:')
        after = text[match.end():].strip(' -_./:')
        return iso, before, after, None
    for match in _COMPACT_DATE_RE.finditer(text):
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        try:
            iso = dt.date(year, month, day).isoformat()
        except ValueError:
            if invalid_candidate is None:
                invalid_candidate = match.group(0)
            continue
        before = text[:match.start()].strip(' -_./:')
        after = text[match.end():].strip(' -_./:')
        return iso, before, after, None
    return None, text, '', invalid_candidate


def _looks_like_path(label: str) -> bool:
    if _URL_RE.match(label):
        return False
    if label.startswith(('/', '~/', './', '../')) or _WINDOWS_DRIVE_RE.match(label):
        return True
    if '/' in label or '\\' in label:
        parts = [p for p in re.split(r'[\\/]+', label) if p]
        return len(parts) >= 2
    return False


def _parse_path_label(label: str, *, extra_ignore: set[str]) -> dict[str, Any]:
    normalized = label
    if _WINDOWS_DRIVE_RE.match(normalized):
        normalized = normalized[2:]
    raw_parts = [p for p in re.split(r'[\\/]+', normalized) if p and p not in ('.', '~')]
    # Strip OS home root + username (`/Users/<name>/...` or `/home/<name>/...`).
    filtered_parts: list[str] = []
    idx = 0
    while idx < len(raw_parts):
        seg = raw_parts[idx]
        low = seg.casefold()
        if idx == 0 and low in ('users', 'home'):
            idx += 2
            continue
        if seg.startswith('.') and len(seg) > 1:
            idx += 1
            continue
        filtered_parts.append(seg)
        idx += 1

    # Step up past trailing filename or transparent artifact leaf if present.
    while len(filtered_parts) > 1 and (
        _FILE_EXT_RE.search(filtered_parts[-1])
        or filtered_parts[-1].casefold() in TRANSPARENT_SUBDIRS
        or filtered_parts[-1].casefold() == '_work'
    ):
        filtered_parts.pop()

    if not filtered_parts:
        return {'shape': 'ambiguous', 'review_note': 'Filesystem path contained no recognizable project folder.'}

    leaf = filtered_parts[-1]
    ancestors = filtered_parts[:-1]
    ignore = GENERIC_ROOT_SEGMENTS | extra_ignore

    # Partition ancestors into specific folders vs transparent folders, ignoring punctuation-only segments.
    meaningful_ancestors = [a for a in ancestors if a.casefold() not in ignore and _slugify(a)]
    specific_ancestors = [a for a in meaningful_ancestors if a.casefold() not in TRANSPARENT_SUBDIRS]

    date_iso, before, after, invalid_date = _extract_date_from_text(leaf)

    series_raw: str | None = None
    used_transparent_parent = False
    if specific_ancestors:
        series_raw = specific_ancestors[-1]
    elif meaningful_ancestors:
        series_raw = meaningful_ancestors[-1]
        used_transparent_parent = True

    if date_iso:
        # If leaf had a meaningful prefix before date and no specific ancestor, prefer leaf prefix.
        if not specific_ancestors and before and before.casefold() not in ignore and before.casefold() not in TRANSPARENT_SUBDIRS:
            series_raw = before
            used_transparent_parent = False
        review_note = ''
        if used_transparent_parent and series_raw:
            review_note = (
                f'Path only contained a generic parent folder ({series_raw!r}); '
                'confirm or rename the target Series.'
            )
        elif not series_raw:
            review_note = 'Path contained a dated folder without a named parent series; confirm placement.'
        return {
            'shape': 'path_date',
            'series_stem': _slugify(series_raw) if series_raw else None,
            'series_raw': series_raw,
            'date': date_iso,
            'sub_raw': after or None,
            'ancestor_slugs': [_slugify(a) for a in specific_ancestors if _slugify(a)],
            'ancestor_raw_by_slug': {_slugify(a): a for a in specific_ancestors if _slugify(a)},
            'needs_review': bool(review_note),
            'review_note': review_note,
        }

    # Undated path: if we have a parent series folder and a leaf, treat as series + sub-project.
    if series_raw:
        review_note = ''
        if invalid_date:
            review_note = f'Label contains a date-like token {invalid_date!r} that is not a valid calendar date.'
        elif used_transparent_parent:
            review_note = (
                f'Path only contained a generic parent folder ({series_raw!r}); '
                'confirm or rename the target Series.'
            )
        return {
            'shape': 'path_sub',
            'series_stem': _slugify(series_raw),
            'series_raw': series_raw,
            'date': None,
            'sub_raw': leaf,
            'ancestor_slugs': [_slugify(a) for a in specific_ancestors if _slugify(a)],
            'ancestor_raw_by_slug': {_slugify(a): a for a in specific_ancestors if _slugify(a)},
            'needs_review': bool(review_note),
            'review_note': review_note,
        }

    review_note = f'Label contains a date-like token {invalid_date!r} that is not a valid calendar date.' if invalid_date else ''
    return {
        'shape': 'path_leaf',
        'series_stem': None,
        'series_raw': None,
        'date': None,
        'sub_raw': leaf,
        'needs_review': True,
        'review_note': review_note or 'Path had no specific parent series directory; confirm target project.',
    }


def _parse_single_label(label: str, *, rules: dict[str, Any]) -> dict[str, Any]:
    if not label:
        return {
            'shape': 'unlabeled',
            'needs_review': True,
            'review_note': 'Event had no legacy project or destination label.',
        }

    had_control_chars = any(ord(ch) < 32 or ord(ch) == 127 for ch in label)
    sanitized = _collapse_title_chars(label)
    had_sanitization = had_control_chars or len(sanitized) > MAX_TITLE
    if not sanitized or not _slugify(sanitized):
        return {
            'shape': 'unusable',
            'needs_review': True,
            'review_note': 'Label contains no usable letters or digits; assign a target project or leave unassigned.',
        }

    if _URL_RE.match(sanitized):
        return {
            'shape': 'ambiguous',
            'raw_title': _sanitize_for_title(sanitized)[0],
            'needs_review': True,
            'review_note': 'URL-shaped label requires manual review to assign a Series/Project or leave unassigned.',
        }

    if _looks_like_path(sanitized):
        parsed = _parse_path_label(sanitized, extra_ignore=rules['ignore_path_segments'])
        if had_sanitization:
            parsed['needs_review'] = True
            extra = 'Original label contained control characters or exceeded title length.'
            parsed['review_note'] = f"{parsed.get('review_note', '')} {extra}".strip()
        return parsed

    # Colon-separated `prefix:rest`
    if ':' in sanitized:
        prefix, rest = sanitized.split(':', 1)
        prefix = prefix.strip()
        rest = rest.strip()
        prefix_slug = _slugify(prefix)
        if prefix_slug and rest:
            date_iso, before, after, invalid_date = _extract_date_from_text(rest)
            if date_iso:
                note = ''
                if had_sanitization:
                    note = 'Original label contained control characters or exceeded title length.'
                return {
                    'shape': 'colon_date',
                    'series_stem': prefix_slug,
                    'series_raw': prefix,
                    'date': date_iso,
                    'sub_raw': ' '.join(p for p in (before, after) if p) or None,
                    'needs_review': bool(note),
                    'review_note': note,
                }
            note_parts = []
            if invalid_date:
                note_parts.append(f'Label contains a date-like token {invalid_date!r} that is not a valid calendar date.')
            if had_sanitization:
                note_parts.append('Original label contained control characters or exceeded title length.')
            return {
                'shape': 'colon_sub',
                'series_stem': prefix_slug,
                'series_raw': prefix,
                'date': None,
                'sub_raw': rest,
                'needs_review': bool(note_parts),
                'review_note': ' '.join(note_parts),
            }

    # Date-prefixed or date-suffixed without path or colon
    date_iso, before, after, invalid_date = _extract_date_from_text(sanitized)
    if date_iso:
        before_slug = _slugify(before) if before else ''
        after_slug = _slugify(after) if after else ''
        if before_slug:
            note = 'Original label contained control characters or exceeded title length.' if had_sanitization else ''
            return {
                'shape': 'dated_suffix',
                'series_stem': before_slug,
                'series_raw': before,
                'date': date_iso,
                'sub_raw': after or None,
                'needs_review': bool(note),
                'review_note': note,
            }
        if after_slug:
            note = 'Original label contained control characters or exceeded title length.' if had_sanitization else ''
            return {
                'shape': 'dated_prefix',
                'candidate_stem': after_slug,
                'candidate_raw': after,
                'date': date_iso,
                'needs_review': bool(note),
                'review_note': note,
            }
        return {
            'shape': 'date_only',
            'date': date_iso,
            'needs_review': True,
            'review_note': 'Label contains only a date without a series or project name.',
        }

    note_parts = []
    if invalid_date:
        note_parts.append(f'Label contains a date-like token {invalid_date!r} that is not a valid calendar date.')
    if had_sanitization:
        note_parts.append('Original label contained control characters or exceeded title length.')
    return {
        'shape': 'bare',
        'raw_slug': _slugify(sanitized),
        'raw_text': sanitized,
        'needs_review': bool(note_parts),
        'review_note': ' '.join(note_parts),
    }


def _resolve_existing_candidate(
    candidates: list[dict[str, Any]],
    raw_titles: list[str],
    *,
    entity_label: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Select an unambiguous existing active entity or report candidate IDs when colliding titles match."""
    if not candidates:
        return None, None
    ordered = sorted(candidates, key=lambda item: (str(item.get('id', '')), str(item.get('title', ''))))
    if len(ordered) == 1:
        return ordered[0], None
    cleaned_raw = [
        unicodedata.normalize('NFKC', _sanitize_for_title(t)[0])
        for t in raw_titles
        if isinstance(t, str) and t.strip()
    ]
    exact_set = set(cleaned_raw)
    if exact_set:
        exact_matches = [
            c for c in ordered
            if unicodedata.normalize('NFKC', str(c.get('title', ''))) in exact_set
        ]
        if len(exact_matches) == 1:
            return exact_matches[0], None
        ci_set = {t.casefold() for t in exact_set}
        ci_matches = [
            c for c in ordered
            if unicodedata.normalize('NFKC', str(c.get('title', ''))).casefold() in ci_set
        ]
        if len(ci_matches) == 1:
            return ci_matches[0], None
    cand_ids = ', '.join(str(c['id']) for c in ordered)
    return None, (
        f'Multiple existing active {entity_label} records share this normalized title ({cand_ids}); '
        'specify the intended target ID explicitly or keep as a new entry.'
    )


def _choose_series_title(
    stem: str,
    surface_forms: list[str],
    *,
    rules: dict[str, Any],
    existing_series_by_slug: dict[str, list[dict[str, Any]]],
) -> str:
    existing_candidates = existing_series_by_slug.get(stem, [])
    if len(existing_candidates) == 1:
        return existing_candidates[0]['title']
    if len(existing_candidates) > 1:
        resolved, _ = _resolve_existing_candidate(existing_candidates, surface_forms, entity_label='Series')
        if resolved is not None:
            return resolved['title']
    canonical_aliases = rules.get('canonical_alias_titles', {})
    if stem in canonical_aliases:
        return canonical_aliases[stem]
    if stem in rules['series_aliases']:
        return rules['series_aliases'][stem]
    # Prefer a surface form that carries intentional uppercase (e.g. "ARC" or "PaR" or "Harbor Journal").
    cased = Counter(
        _sanitize_for_title(form)[0]
        for form in surface_forms
        if form and any(ch.isupper() for ch in form)
    )
    if cased:
        best = sorted(cased.items(), key=lambda item: (-item[1], item[0]))[0][0]
        return _humanize_title(best)
    return _humanize_title(stem)


def _match_prefix_stem(raw_slug: str, established_stems: list[str]) -> tuple[str, str] | None:
    """Match the longest established series stem on a hyphen boundary (`stem-rest`)."""
    for stem in established_stems:
        if raw_slug == stem:
            return stem, ''
        if len(stem) < 2:
            continue
        prefix = stem + '-'
        if raw_slug.startswith(prefix) and len(raw_slug) > len(prefix):
            return stem, raw_slug[len(prefix):]
    return None


def _build_proposed_mappings(
    label_buckets: dict[str, dict[str, Any]],
    store: dict[str, Any],
    rules: dict[str, Any],
) -> list[dict[str, Any]]:
    # Lookup tables for existing active (and archived for notes) entities in projects.json.
    active_series_by_slug: dict[str, list[dict[str, Any]]] = defaultdict(list)
    archived_series_by_slug: dict[str, dict[str, Any]] = {}
    for item in sorted(store['series'].values(), key=lambda rec: str(rec.get('id', ''))):
        slug = _slugify(item.get('title', ''))
        if not slug:
            continue
        if item.get('archived'):
            archived_series_by_slug.setdefault(slug, item)
        else:
            active_series_by_slug[slug].append(item)

    active_projects_by_key: dict[tuple[str, str | None, str], list[dict[str, Any]]] = defaultdict(list)
    active_standalone_by_slug: dict[str, list[dict[str, Any]]] = defaultdict(list)
    archived_projects_by_slug: dict[str, dict[str, Any]] = {}
    for item in sorted(store['projects'].values(), key=lambda rec: str(rec.get('id', ''))):
        slug = _slugify(item.get('title', ''))
        if not slug:
            continue
        if item.get('archived'):
            archived_projects_by_slug.setdefault(slug, item)
            continue
        if item.get('course_id'):
            active_projects_by_key[('course', item['course_id'], slug)].append(item)
        elif item.get('series_id'):
            active_projects_by_key[('series', item['series_id'], slug)].append(item)
        else:
            active_projects_by_key[('standalone', None, slug)].append(item)
            active_standalone_by_slug[slug].append(item)

    # Pass 1: parse each distinct label independently.
    parsed_by_label: dict[str, dict[str, Any]] = {}
    for label in sorted(label_buckets):
        parsed_by_label[label] = _parse_single_label(label, rules=rules)

    # Pass 2: discover established Series stems across the whole library.
    alias_canonical_slug: dict[str, str] = {
        alias_slug: _slugify(title) or alias_slug
        for alias_slug, title in rules['series_aliases'].items()
    }

    def _canon_stem(stem: str | None) -> str | None:
        if not stem:
            return None
        return alias_canonical_slug.get(stem, stem)

    established: set[str] = set()
    stem_surface_forms: dict[str, list[str]] = defaultdict(list)

    # Existing active series and rule aliases are immediately known stems.
    for slug in active_series_by_slug:
        established.add(slug)
    for alias_slug, canonical_title in rules['series_aliases'].items():
        canon = _canon_stem(alias_slug)
        if canon:
            established.add(canon)
            stem_surface_forms[canon].append(canonical_title)

    # Count stem occurrences from structured shapes.
    dated_stem_counts: Counter[str] = Counter()
    bare_slugs: set[str] = set()
    for label, info in parsed_by_label.items():
        low_label = label.casefold()
        if low_label in rules['unassigned_labels'] or low_label in rules['standalone_labels']:
            continue
        shape = info['shape']
        if shape in ('colon_date', 'colon_sub', 'path_date', 'path_sub'):
            stem = _canon_stem(info.get('series_stem'))
            if stem:
                established.add(stem)
                if info.get('series_raw'):
                    stem_surface_forms[stem].append(info['series_raw'])
        elif shape == 'dated_suffix':
            stem = _canon_stem(info.get('series_stem'))
            if stem:
                dated_stem_counts[stem] += 1
                if info.get('series_raw'):
                    stem_surface_forms[stem].append(info['series_raw'])
        elif shape == 'dated_prefix':
            stem = _canon_stem(info.get('candidate_stem'))
            if stem:
                dated_stem_counts[stem] += 1
                if info.get('candidate_raw'):
                    stem_surface_forms[stem].append(info['candidate_raw'])
        elif shape == 'bare':
            slug = _canon_stem(info.get('raw_slug'))
            if slug:
                bare_slugs.add(slug)
                stem_surface_forms[slug].append(info['raw_text'])

    # A stem appearing with dates 2+ times OR paired with a bare label of the same stem is a Series.
    for stem, count in dated_stem_counts.items():
        if count >= 2 or stem in bare_slugs:
            established.add(stem)

    # A bare label `S` (len >= 2) whose delimited children `S-...` also exist establishes Series `S`.
    all_bare_raw_slugs = [
        info['raw_slug']
        for label, info in parsed_by_label.items()
        if info['shape'] == 'bare'
        and label.casefold() not in rules['unassigned_labels']
        and label.casefold() not in rules['standalone_labels']
    ]
    for candidate in sorted(bare_slugs):
        if len(candidate) < 2:
            continue
        if any(other.startswith(candidate + '-') for other in all_bare_raw_slugs if other != candidate):
            established.add(candidate)

    # For path shapes whose ancestors include a known non-path series stem, prefer the known stem!
    for info in parsed_by_label.values():
        if info['shape'] in ('path_date', 'path_sub') and info.get('ancestor_slugs'):
            for anc_slug in reversed(info['ancestor_slugs']):
                canon_anc = _canon_stem(anc_slug)
                if canon_anc in established:
                    info['series_stem'] = canon_anc
                    info['series_raw'] = info['ancestor_raw_by_slug'].get(anc_slug, info.get('series_raw'))
                    break

    matchable_stems = sorted(established | set(rules['series_aliases'].keys()), key=lambda s: (-len(s), s))

    def _series_target(stem: str, raw_candidates: list[str] | None = None) -> tuple[str | None, str, str | None, bool]:
        surface = list(raw_candidates or []) + list(stem_surface_forms.get(stem, []))
        title = _choose_series_title(
            stem,
            surface,
            rules=rules,
            existing_series_by_slug=active_series_by_slug,
        )
        has_alias = stem in rules.get('canonical_alias_titles', {}) or stem in rules['series_aliases']
        series_truncated = (
            not has_alias
            and (
                _slugify(title) != stem
                or any(len(_collapse_title_chars(cand)) > MAX_TITLE for cand in surface if cand)
            )
        )
        if series_truncated:
            candidates = active_series_by_slug.get(stem, [])
        else:
            candidates = active_series_by_slug.get(stem) or active_series_by_slug.get(_slugify(title)) or []
        match_titles = list(raw_candidates) if raw_candidates else [title]
        existing, ambig_note = _resolve_existing_candidate(candidates, match_titles, entity_label='Series')
        if existing is not None:
            return existing['id'], existing['title'], None, False
        return None, title, ambig_note, series_truncated

    def _project_target(
        *,
        parent_type: str,
        series_id: str | None,
        series_title: str | None,
        project_title: str,
        project_date: str | None = None,
        raw_project_titles: list[str] | None = None,
        was_truncated: bool = False,
    ) -> tuple[dict[str, Any], str | None, bool]:
        raw_collapsed = _collapse_title_chars(project_title)
        truncated = was_truncated or len(raw_collapsed) > MAX_TITLE
        clean_title, _ = _sanitize_for_title(raw_collapsed)
        proj_slug = _slugify(clean_title)
        project_id: str | None = None
        ambig_note: str | None = None
        if not truncated:
            match_titles = list(raw_project_titles) if raw_project_titles else [clean_title]
            if parent_type == 'series' and series_id:
                candidates = active_projects_by_key.get(('series', series_id, proj_slug), [])
                existing, ambig_note = _resolve_existing_candidate(candidates, match_titles, entity_label='Project')
                if existing is not None:
                    project_id = existing['id']
                    clean_title = existing['title']
            elif parent_type == 'standalone':
                candidates = active_standalone_by_slug.get(proj_slug, [])
                existing, ambig_note = _resolve_existing_candidate(candidates, match_titles, entity_label='Project')
                if existing is not None:
                    project_id = existing['id']
                    clean_title = existing['title']
        return {
            'parent_type': parent_type,
            'series_id': series_id if parent_type == 'series' else None,
            'series_title': series_title if parent_type == 'series' else None,
            'course_id': None,
            'project_id': project_id,
            'project_title': clean_title,
            'project_date': project_date,
        }, ambig_note, truncated

    # Build final mapping entries.
    mappings: list[dict[str, Any]] = []
    truncated_project_labels: set[str] = set()
    truncated_series_stems: set[str] = set()
    series_stem_by_label: dict[str, str] = {}
    full_project_identity_by_label: dict[str, tuple[str, str | None]] = {}
    for label in sorted(label_buckets, key=lambda s: (s == '', s.casefold(), s)):
        bucket = label_buckets[label]
        info = parsed_by_label[label]
        low_label = label.casefold()
        notes: list[str] = []
        if info.get('review_note'):
            notes.append(info['review_note'])
        if bucket['alternate_labels']:
            alts = ', '.join(sorted(bucket['alternate_labels'])[:3])
            notes.append(f'Some events also carried a distinct destination label: {alts}.')

        action = 'map'
        target: dict[str, Any] | None = None
        reason = ''
        confidence = 'proposed'
        match_rule = info['shape']
        entry_truncated = False
        full_project_id: tuple[str, str | None] | None = None

        if info['shape'] == 'unlabeled':
            action = 'unassigned'
            reason = 'Event had no legacy project or destination label.'
            confidence = 'needs_review'
        elif low_label in rules['unassigned_labels']:
            action = 'unassigned'
            reason = 'Matched migration rules unassigned_labels.'
            confidence = 'high'
            match_rule = 'rule_unassigned'
        elif info['shape'] in ('unusable', 'ambiguous'):
            action = 'unassigned'
            reason = info.get('review_note') or 'Ambiguous label requires manual assignment.'
            confidence = 'needs_review'
        elif low_label in rules['standalone_labels']:
            title, full_title, title_trunc = _humanize_title_full(label)
            if title:
                full_project_id = (full_title.casefold(), None)
                target, p_ambig, entry_truncated = _project_target(
                    parent_type='standalone',
                    series_id=None,
                    series_title=None,
                    project_title=title,
                    raw_project_titles=[label],
                    was_truncated=title_trunc,
                )
                confidence = 'needs_review' if p_ambig else 'high'
                if p_ambig:
                    notes.append(p_ambig)
                match_rule = 'rule_standalone'
            else:
                action = 'unassigned'
                reason = 'Standalone label contained no usable letters or digits; assign manually or leave unassigned.'
                confidence = 'needs_review'
        elif info['shape'] in ('colon_date', 'path_date'):
            stem = _canon_stem(info.get('series_stem'))
            date_iso = info['date']
            full_project_id = (date_iso, date_iso)
            if stem:
                series_id, series_title, s_ambig, s_trunc = _series_target(
                    stem,
                    [info['series_raw']] if info.get('series_raw') else None,
                )
                series_stem_by_label[label] = stem
                if s_trunc:
                    truncated_series_stems.add(stem)
                project_title, _prefix_trunc, suffix_trunc = _compose_titled_pair(series_title, date_iso)
                target, p_ambig, entry_truncated = _project_target(
                    parent_type='series',
                    series_id=series_id,
                    series_title=series_title,
                    project_title=project_title,
                    project_date=date_iso,
                    was_truncated=suffix_trunc,
                )
                for ambig in (s_ambig, p_ambig):
                    if ambig:
                        notes.append(ambig)
                confidence = 'needs_review' if (info.get('needs_review') or s_ambig or p_ambig) else 'high'
            else:
                target, p_ambig, entry_truncated = _project_target(
                    parent_type='standalone',
                    series_id=None,
                    series_title=None,
                    project_title=date_iso,
                    project_date=date_iso,
                )
                if p_ambig:
                    notes.append(p_ambig)
                confidence = 'needs_review'
        elif info['shape'] in ('colon_sub', 'path_sub'):
            stem = _canon_stem(info.get('series_stem'))
            sub_title, full_sub, sub_trunc = _humanize_title_full(info['sub_raw'])
            if stem and sub_title:
                series_id, series_title, s_ambig, s_trunc = _series_target(
                    stem,
                    [info['series_raw']] if info.get('series_raw') else None,
                )
                series_stem_by_label[label] = stem
                if s_trunc:
                    truncated_series_stems.add(stem)
                full_project_id = (full_sub.casefold(), None)
                project_title, _prefix_trunc, suffix_trunc = _compose_titled_pair(series_title, sub_title)
                raw_sub_title = f"{series_title} — {info['sub_raw']}" if info.get('sub_raw') else project_title
                target, p_ambig, entry_truncated = _project_target(
                    parent_type='series',
                    series_id=series_id,
                    series_title=series_title,
                    project_title=project_title,
                    raw_project_titles=[raw_sub_title],
                    was_truncated=sub_trunc or suffix_trunc,
                )
                for ambig in (s_ambig, p_ambig):
                    if ambig:
                        notes.append(ambig)
                confidence = 'needs_review' if (info.get('needs_review') or s_ambig or p_ambig) else 'high'
            else:
                action = 'unassigned'
                reason = 'Could not derive a clean sub-project title; assign manually or leave unassigned.'
                confidence = 'needs_review'
        elif info['shape'] == 'dated_suffix':
            raw_stem = info.get('series_stem')
            stem = _canon_stem(raw_stem)
            date_iso = info['date']
            matched_stem = stem if (stem and stem in established) else None
            if matched_stem is None and raw_stem:
                prefix_hit = _match_prefix_stem(raw_stem, matchable_stems)
                if prefix_hit is not None:
                    matched_stem = _canon_stem(prefix_hit[0])
            if matched_stem is None and stem and stem != raw_stem:
                prefix_hit = _match_prefix_stem(stem, matchable_stems)
                if prefix_hit is not None:
                    matched_stem = _canon_stem(prefix_hit[0])
            if matched_stem is not None:
                series_id, series_title, s_ambig, s_trunc = _series_target(
                    matched_stem,
                    [info['series_raw']] if info.get('series_raw') else None,
                )
                series_stem_by_label[label] = matched_stem
                if s_trunc:
                    truncated_series_stems.add(matched_stem)
                full_project_id = (date_iso, date_iso)
                project_title, _prefix_trunc, suffix_trunc = _compose_titled_pair(series_title, date_iso)
                target, p_ambig, entry_truncated = _project_target(
                    parent_type='series',
                    series_id=series_id,
                    series_title=series_title,
                    project_title=project_title,
                    project_date=date_iso,
                    was_truncated=suffix_trunc,
                )
                for ambig in (s_ambig, p_ambig):
                    if ambig:
                        notes.append(ambig)
                confidence = 'needs_review' if (info.get('needs_review') or s_ambig or p_ambig) else 'high'
            else:
                base_title, full_base, base_trunc = _humanize_title_full(info.get('series_raw') or label)
                if base_title:
                    full_project_id = (full_base.casefold(), date_iso)
                    project_title, prefix_trunc, suffix_trunc = _compose_titled_pair(base_title, date_iso)
                    pair_trunc = prefix_trunc or suffix_trunc
                else:
                    full_project_id = (date_iso, date_iso)
                    project_title, pair_trunc = date_iso, False
                target, p_ambig, entry_truncated = _project_target(
                    parent_type='standalone',
                    series_id=None,
                    series_title=None,
                    project_title=project_title,
                    project_date=date_iso,
                    raw_project_titles=[label],
                    was_truncated=base_trunc or pair_trunc,
                )
                if p_ambig:
                    notes.append(p_ambig)
                confidence = 'needs_review' if (info.get('needs_review') or p_ambig) else 'proposed'
        elif info['shape'] == 'dated_prefix':
            raw_stem = info.get('candidate_stem')
            stem = _canon_stem(raw_stem)
            date_iso = info['date']
            matched_stem = stem if (stem and stem in established) else None
            if matched_stem is None and raw_stem:
                prefix_hit = _match_prefix_stem(raw_stem, matchable_stems)
                if prefix_hit is not None:
                    matched_stem = _canon_stem(prefix_hit[0])
            if matched_stem is None and stem and stem != raw_stem:
                prefix_hit = _match_prefix_stem(stem, matchable_stems)
                if prefix_hit is not None:
                    matched_stem = _canon_stem(prefix_hit[0])
            if matched_stem is not None:
                series_id, series_title, s_ambig, s_trunc = _series_target(
                    matched_stem,
                    [info['candidate_raw']] if info.get('candidate_raw') else None,
                )
                series_stem_by_label[label] = matched_stem
                if s_trunc:
                    truncated_series_stems.add(matched_stem)
                full_project_id = (date_iso, date_iso)
                project_title, _prefix_trunc, suffix_trunc = _compose_titled_pair(series_title, date_iso)
                target, p_ambig, entry_truncated = _project_target(
                    parent_type='series',
                    series_id=series_id,
                    series_title=series_title,
                    project_title=project_title,
                    project_date=date_iso,
                    was_truncated=suffix_trunc,
                )
                for ambig in (s_ambig, p_ambig):
                    if ambig:
                        notes.append(ambig)
                confidence = 'needs_review' if (info.get('needs_review') or s_ambig or p_ambig) else 'high'
            else:
                suffix_title, full_suffix, suf_trunc = _humanize_title_full(info['candidate_raw'])
                if suffix_title:
                    full_project_id = (full_suffix.casefold(), date_iso)
                    combined = f'{date_iso} — {suffix_title}'
                    pair_trunc = len(combined) > MAX_TITLE
                    project_title = combined[:MAX_TITLE].rstrip() if pair_trunc else combined
                else:
                    full_project_id = (date_iso, date_iso)
                    project_title, pair_trunc = date_iso, False
                target, p_ambig, entry_truncated = _project_target(
                    parent_type='standalone',
                    series_id=None,
                    series_title=None,
                    project_title=project_title,
                    project_date=date_iso,
                    raw_project_titles=[label],
                    was_truncated=suf_trunc or pair_trunc,
                )
                if p_ambig:
                    notes.append(p_ambig)
                confidence = 'needs_review' if (info.get('needs_review') or p_ambig) else 'proposed'
        elif info['shape'] == 'date_only':
            date_iso = info['date']
            full_project_id = (date_iso, date_iso)
            target, p_ambig, entry_truncated = _project_target(
                parent_type='standalone',
                series_id=None,
                series_title=None,
                project_title=date_iso,
                project_date=date_iso,
            )
            if p_ambig:
                notes.append(p_ambig)
            confidence = 'needs_review'
        elif info['shape'] == 'path_leaf':
            leaf_title, full_leaf, leaf_trunc = _humanize_title_full(info['sub_raw'])
            if leaf_title:
                full_project_id = (full_leaf.casefold(), None)
                target, p_ambig, entry_truncated = _project_target(
                    parent_type='standalone',
                    series_id=None,
                    series_title=None,
                    project_title=leaf_title,
                    raw_project_titles=[info['sub_raw']],
                    was_truncated=leaf_trunc,
                )
                if p_ambig:
                    notes.append(p_ambig)
                confidence = 'needs_review'
            else:
                action = 'unassigned'
                reason = 'Path leaf contained no usable letters or digits; assign manually or leave unassigned.'
                confidence = 'needs_review'
        elif info['shape'] == 'bare':
            raw_slug = info['raw_slug']
            canon_bare = _canon_stem(raw_slug) or raw_slug
            matched = _match_prefix_stem(raw_slug, matchable_stems)
            if matched is None and canon_bare != raw_slug:
                matched = _match_prefix_stem(canon_bare, matchable_stems)
            if matched is not None:
                hit_stem, remainder = matched
                stem = _canon_stem(hit_stem) or hit_stem
                series_id, series_title, s_ambig, s_trunc = _series_target(stem, [info['raw_text']])
                series_stem_by_label[label] = stem
                if s_trunc:
                    truncated_series_stems.add(stem)
                sub_title, full_sub, sub_trunc = _humanize_title_full(remainder) if remainder else ('', '', False)
                if not sub_title:
                    full_project_id = ('(general)', None)
                    project_title, _prefix_trunc, suffix_trunc = _compose_titled_pair(
                        series_title,
                        '(general)',
                        sep=' ',
                    )
                    confidence = 'needs_review'
                    match_rule = 'bare_series'
                    notes.append(
                        'Bare series label without a specific date or sub-project; review whether to keep '
                        'as a general project in this series, merge into a dated project, or leave unassigned.'
                    )
                else:
                    full_project_id = (full_sub.casefold(), None)
                    project_title, _prefix_trunc, suffix_trunc = _compose_titled_pair(series_title, sub_title)
                    confidence = 'needs_review' if info.get('needs_review') else 'proposed'
                    match_rule = 'prefixed_series_variant'
                target, p_ambig, entry_truncated = _project_target(
                    parent_type='series',
                    series_id=series_id,
                    series_title=series_title,
                    project_title=project_title,
                    was_truncated=sub_trunc or suffix_trunc,
                )
                for ambig in (s_ambig, p_ambig):
                    if ambig:
                        notes.append(ambig)
                        confidence = 'needs_review'
            else:
                standalone_title, full_standalone, standalone_trunc = _humanize_title_full(info['raw_text'])
                if standalone_title:
                    full_project_id = (full_standalone.casefold(), None)
                    target, p_ambig, entry_truncated = _project_target(
                        parent_type='standalone',
                        series_id=None,
                        series_title=None,
                        project_title=standalone_title,
                        raw_project_titles=[info['raw_text'], label],
                        was_truncated=standalone_trunc,
                    )
                    if p_ambig:
                        notes.append(p_ambig)
                    confidence = 'needs_review' if (info.get('needs_review') or p_ambig) else 'proposed'
                    match_rule = 'standalone'
                else:
                    action = 'unassigned'
                    reason = 'Label contained no usable letters or digits; assign manually or leave unassigned.'
                    confidence = 'needs_review'

        if entry_truncated:
            truncated_project_labels.add(label)
        if full_project_id is not None:
            full_project_identity_by_label[label] = full_project_id

        # Note if a proposed new entity collides with an archived entity in projects.json.
        if target is not None:
            if target['parent_type'] == 'series' and target['series_id'] is None and target['series_title']:
                archived_s = archived_series_by_slug.get(_slugify(target['series_title']))
                if archived_s is not None:
                    confidence = 'needs_review'
                    notes.append(
                        f"An archived Series with a matching title exists ({archived_s['id']}); "
                        'restore it first to reuse it, or keep this entry to create a new active Series.'
                    )
            if target['project_id'] is None and target['project_title']:
                archived_p = archived_projects_by_slug.get(_slugify(target['project_title']))
                if archived_p is not None:
                    confidence = 'needs_review'
                    notes.append(
                        f"An archived Project with a matching title exists ({archived_p['id']}); "
                        'restore it first to reuse it, or keep this entry to create a new active Project.'
                    )

        mappings.append({
            'legacy_label': label,
            'unlabeled': label == '',
            'event_count': bucket['count'],
            'sample_event_ids': bucket['sample_ids'],
            'label_fields': sorted(bucket['fields']),
            'alternate_labels': sorted(bucket['alternate_labels']),
            'action': action,
            'target': target,
            'reason': reason,
            'confidence': confidence,
            'match_rule': match_rule,
            'review_note': ' '.join(notes).strip(),
        })

    _canonicalize_proposed_titles(mappings, store)
    _resolve_truncation_collisions(
        mappings,
        store,
        truncated_project_labels=truncated_project_labels,
        truncated_series_stems=truncated_series_stems,
        series_stem_by_label=series_stem_by_label,
        full_project_identity_by_label=full_project_identity_by_label,
    )
    return mappings


def _disambiguate_truncated_title(base_title: str, key_material: str, used_keys: set[str]) -> str:
    """Append a short deterministic hash tag within MAX_TITLE that does not collide with `used_keys`."""
    digest = hashlib.sha256(key_material.encode('utf-8')).hexdigest()
    for length in (6, 8, 12):
        tag = f' ({digest[:length]})'
        candidate = f'{base_title[: max(1, MAX_TITLE - len(tag))].rstrip()}{tag}'
        if candidate.casefold() not in used_keys:
            used_keys.add(candidate.casefold())
            return candidate
    idx = 1
    while True:
        tag = f' ({digest[:6]}-{idx})'
        candidate = f'{base_title[: max(1, MAX_TITLE - len(tag))].rstrip()}{tag}'
        if candidate.casefold() not in used_keys:
            used_keys.add(candidate.casefold())
            return candidate
        idx += 1


def _resolve_truncation_collisions(
    mappings: list[dict[str, Any]],
    store: dict[str, Any],
    *,
    truncated_project_labels: set[str],
    truncated_series_stems: set[str],
    series_stem_by_label: dict[str, str],
    full_project_identity_by_label: dict[str, tuple[str, str | None]],
) -> None:
    """Prevent truncated long titles from silently merging distinct Series or Project groups."""
    def _append_note(entry: dict[str, Any], text: str) -> None:
        existing = (entry.get('review_note') or '').strip()
        if text not in existing:
            entry['review_note'] = f'{existing} {text}'.strip() if existing else text

    # 1. Detect truncated new Series titles colliding with an existing active Series or another Series stem.
    series_by_title: dict[str, list[dict[str, Any]]] = defaultdict(list)
    existing_series_keys: set[str] = {
        item['title'].casefold()
        for item in store['series'].values()
        if not item.get('archived')
    }
    used_series_keys: set[str] = set(existing_series_keys)
    for entry in mappings:
        if entry['action'] != 'map' or not entry['target']:
            continue
        target = entry['target']
        if target['parent_type'] == 'series' and target['series_id'] is None and target['series_title']:
            s_cf = target['series_title'].casefold()
            series_by_title[s_cf].append(entry)
            used_series_keys.add(s_cf)

    for s_cf, group in series_by_title.items():
        stems = {series_stem_by_label.get(e['legacy_label'], '') for e in group} - {''}
        truncated_in_group = {s for s in stems if s in truncated_series_stems}
        collides_existing = bool(truncated_in_group) and s_cf in existing_series_keys
        if not collides_existing and (len(stems) <= 1 or not truncated_in_group):
            continue
        stems_to_rename = (
            truncated_in_group
            if (len(stems) == 1 and collides_existing)
            or (len(stems) > 1 and truncated_in_group and len(stems - truncated_in_group) == 1 and not collides_existing)
            else stems
        )
        stem_titles: dict[str, str] = {}
        for stem in sorted(stems_to_rename):
            base = group[0]['target']['series_title']
            stem_titles[stem] = _disambiguate_truncated_title(base, f'series:{stem}', used_series_keys)
        for entry in group:
            stem = series_stem_by_label.get(entry['legacy_label'], '')
            if stem in stem_titles:
                entry['target']['series_title'] = stem_titles[stem]
                entry['confidence'] = 'needs_review'
                _append_note(
                    entry,
                    f'Long Series title exceeded {MAX_TITLE} characters and collided with an existing or '
                    'proposed Series; assigned a distinct placeholder title for review before applying.',
                )

    # 2. Detect truncated Project titles colliding with an existing active Project or another distinct Project.
    active_series_id_by_title = _unique_active_series_by_title(store)
    proj_groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    existing_proj_by_parent: dict[tuple[str, str], set[str]] = defaultdict(set)
    for pid, item in store['projects'].items():
        if item.get('archived'):
            continue
        if item.get('course_id'):
            p_scope = ('course', item['course_id'])
        elif item.get('series_id'):
            p_scope = ('series', item['series_id'])
        else:
            p_scope = ('standalone', '')
        existing_proj_by_parent[p_scope].add(item['title'].casefold())
    used_proj_by_parent: dict[tuple[str, str], set[str]] = {
        scope: set(titles) for scope, titles in existing_proj_by_parent.items()
    }

    for entry in mappings:
        if entry['action'] != 'map' or not entry['target']:
            continue
        target = entry['target']
        if not target.get('project_title'):
            continue
        parent_type = target['parent_type'] or 'standalone'
        if parent_type == 'course':
            parent_identity = target['course_id'] or ''
        elif parent_type == 'series':
            s_title = target['series_title'] or ''
            effective_sid = target['series_id'] or active_series_id_by_title.get(s_title.casefold())
            parent_identity = effective_sid or ('new:' + s_title.casefold())
        else:
            parent_identity = ''
        proj_cf = target['project_title'].casefold()
        proj_groups[(parent_type, parent_identity, proj_cf)].append(entry)
        used_proj_by_parent.setdefault((parent_type, parent_identity), set()).add(proj_cf)

    for (parent_type, parent_identity, proj_cf), group in proj_groups.items():
        # Group by full untruncated canonical identity so equivalent long labels (e.g. colon vs path
        # spellings of the same Series + subtitle) stay unified as one Project instead of self-colliding.
        entries_by_full_id: dict[tuple[str, str | None], list[dict[str, Any]]] = defaultdict(list)
        for entry in group:
            full_id = full_project_identity_by_label.get(
                entry['legacy_label'],
                (entry['target']['project_title'].casefold(), entry['target'].get('project_date')),
            )
            entries_by_full_id[full_id].append(entry)

        truncated_full_ids = {
            fid
            for fid, fid_entries in entries_by_full_id.items()
            if any(e['legacy_label'] in truncated_project_labels for e in fid_entries)
        }
        has_truncated = bool(truncated_full_ids)
        collides_existing = (
            has_truncated
            and proj_cf in existing_proj_by_parent.get((parent_type, parent_identity), set())
        )
        distinct_dates = {
            e['target'].get('project_date')
            for e in group
            if e['target'].get('project_date')
        }
        if not collides_existing and (
            len(entries_by_full_id) <= 1 or (not has_truncated and len(distinct_dates) <= 1)
        ):
            continue

        used_titles = used_proj_by_parent.setdefault((parent_type, parent_identity), set())
        non_trunc_full_ids = set(entries_by_full_id) - truncated_full_ids
        has_exact_existing = any(
            e['legacy_label'] not in truncated_project_labels and e['target'].get('project_id') is not None
            for e in group
        )
        if len(distinct_dates) <= 1 and (
            (len(entries_by_full_id) == 1 and collides_existing)
            or (has_exact_existing and truncated_full_ids)
            or (len(non_trunc_full_ids) == 1 and truncated_full_ids and not collides_existing)
        ):
            full_ids_to_rename = truncated_full_ids
        else:
            full_ids_to_rename = set(entries_by_full_id)

        title_by_full_id: dict[tuple[str, str | None], str] = {}
        for fid in sorted(full_ids_to_rename, key=lambda item: (item[0], item[1] or '')):
            base = entries_by_full_id[fid][0]['target']['project_title']
            key_material = f"project:{parent_type}:{parent_identity}:{fid[0]}:{fid[1] or ''}"
            title_by_full_id[fid] = _disambiguate_truncated_title(base, key_material, used_titles)

        for fid, fid_entries in entries_by_full_id.items():
            if fid not in title_by_full_id:
                continue
            new_title = title_by_full_id[fid]
            for entry in fid_entries:
                target = entry['target']
                target['project_id'] = None
                target['project_title'] = new_title
                entry['confidence'] = 'needs_review'
                _append_note(
                    entry,
                    f'Long Project title was truncated to fit the {MAX_TITLE}-character limit and collided with '
                    'an existing Project or another legacy label; assigned a distinct placeholder title for review before applying.',
                )


def _pick_canonical_title(counts: Counter[str]) -> str:
    """Deterministically pick one preferred spelling among case-only variants."""
    def _rank(title: str) -> tuple[int, int, int, str]:
        tail = title.split(' — ', 1)[1] if ' — ' in title else title
        has_letters = any(ch.isalpha() for ch in tail)
        not_all_caps = 1 if (not has_letters or not tail.isupper()) else 0
        standard_case = 1 if tail == _humanize_title(tail.lower()) else 0
        return (-not_all_caps, -standard_case, -counts[title], title)

    return sorted(counts, key=_rank)[0]


def _unique_active_series_by_title(store: dict[str, Any]) -> dict[str, str]:
    """Return casefolded title -> series_id only when strictly one active Series has that title."""
    grouped: dict[str, list[str]] = defaultdict(list)
    for sid, item in store['series'].items():
        if not item.get('archived'):
            grouped[item['title'].casefold()].append(sid)
    return {title_cf: sids[0] for title_cf, sids in grouped.items() if len(sids) == 1}


def _unique_active_projects_by_key(store: dict[str, Any]) -> dict[tuple[str, str | None, str], str]:
    """Return (parent_type, parent_id, casefolded title) -> project_id only when strictly one active Project matches."""
    grouped: dict[tuple[str, str | None, str], list[str]] = defaultdict(list)
    for pid, item in store['projects'].items():
        if item.get('archived'):
            continue
        if item.get('course_id'):
            key: tuple[str, str | None, str] = ('course', item['course_id'], item['title'].casefold())
        elif item.get('series_id'):
            key = ('series', item['series_id'], item['title'].casefold())
        else:
            key = ('standalone', None, item['title'].casefold())
        grouped[key].append(pid)
    return {proj_key: pids[0] for proj_key, pids in grouped.items() if len(pids) == 1}


def _canonicalize_proposed_titles(mappings: list[dict[str, Any]], store: dict[str, Any]) -> None:
    """Unify case-only collisions across proposed new Series and Project titles."""
    active_series_id_by_title = _unique_active_series_by_title(store)

    # First unify any case-only collisions on proposed new Series titles.
    series_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    series_counts: dict[str, Counter[str]] = defaultdict(Counter)
    for entry in mappings:
        if entry['action'] != 'map' or not entry['target']:
            continue
        target = entry['target']
        if target['parent_type'] == 'series' and target['series_id'] is None and target['series_title']:
            key = target['series_title'].casefold()
            series_groups[key].append(entry)
            series_counts[key][target['series_title']] += entry['event_count']

    for key, group in series_groups.items():
        if len(series_counts[key]) > 1:
            winner = _pick_canonical_title(series_counts[key])
            for entry in group:
                entry['target']['series_title'] = winner

    # Next unify case-only collisions on proposed new Project titles sharing the same parent.
    project_groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    project_counts: dict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
    for entry in mappings:
        if entry['action'] != 'map' or not entry['target']:
            continue
        target = entry['target']
        if target['project_id'] is not None or not target['project_title']:
            continue
        parent_type = target['parent_type'] or 'standalone'
        if parent_type == 'course':
            parent_identity = target['course_id'] or ''
        elif parent_type == 'series':
            s_title = target['series_title'] or ''
            effective_sid = target['series_id'] or active_series_id_by_title.get(s_title.casefold())
            parent_identity = effective_sid or ('new:' + s_title.casefold())
        else:
            parent_identity = ''
        proj_key = (parent_type, parent_identity, target['project_title'].casefold())
        project_groups[proj_key].append(entry)
        project_counts[proj_key][target['project_title']] += entry['event_count']

    for proj_key, group in project_groups.items():
        if len(project_counts[proj_key]) > 1:
            winner = _pick_canonical_title(project_counts[proj_key])
            for entry in group:
                entry['target']['project_title'] = winner


def _summarize_mappings(mappings: list[dict[str, Any]]) -> dict[str, int]:
    new_series: set[str] = set()
    existing_series: set[str] = set()
    new_projects: set[tuple[str, str, str]] = set()
    existing_projects: set[str] = set()
    mapped_labels = 0
    mapped_events = 0
    unassigned_labels = 0
    unassigned_events = 0
    needs_review_labels = 0

    for entry in mappings:
        count = entry.get('event_count', 0)
        if entry.get('confidence') == 'needs_review':
            needs_review_labels += 1
        if entry['action'] == 'unassigned':
            unassigned_labels += 1
            unassigned_events += count
            continue
        mapped_labels += 1
        mapped_events += count
        target = entry['target']
        parent_type = target.get('parent_type') or 'standalone'
        if parent_type == 'series':
            if target.get('series_id'):
                existing_series.add(target['series_id'])
                parent_key = target['series_id']
            else:
                s_title = (target.get('series_title') or '').strip()
                new_series.add(s_title.casefold())
                parent_key = 'new:' + s_title.casefold()
        elif parent_type == 'course':
            parent_key = target.get('course_id') or ''
        else:
            parent_key = ''
        if target.get('project_id'):
            existing_projects.add(target['project_id'])
        else:
            p_title = (target.get('project_title') or '').strip()
            new_projects.add((parent_type, parent_key, p_title.casefold()))

    return {
        'mapped_labels': mapped_labels,
        'mapped_events': mapped_events,
        'unassigned_labels': unassigned_labels,
        'unassigned_events': unassigned_events,
        'needs_review_labels': needs_review_labels,
        'proposed_new_series': len(new_series),
        'reused_existing_series': len(existing_series),
        'proposed_new_projects': len(new_projects),
        'reused_existing_projects': len(existing_projects),
    }


_MD_INLINE_SPECIAL_RE = re.compile(r'([\\`*_\[\]()<>#!|])')


def _md_escape_inline(value: Any) -> str:
    """Escape inline Markdown punctuation and collapse line breaks for single-line review output."""
    text = str(value if value is not None else '')
    collapsed = re.sub(r'[\r\n\u2028\u2029]+', ' ', text)
    return _MD_INLINE_SPECIAL_RE.sub(r'\\\1', collapsed)


def _md_inline_code(value: Any) -> str:
    """Wrap arbitrary untrusted text in a Markdown inline code span that cannot be broken by backticks."""
    text = re.sub(r'[\r\n\u2028\u2029]+', ' ', str(value if value is not None else ''))
    runs = re.findall(r'`+', text)
    fence = '`' * (max((len(r) for r in runs), default=0) + 1)
    if text.startswith('`') or text.endswith('`') or (text.startswith(' ') and text.endswith(' ') and text.strip()):
        return f'{fence} {text} {fence}'
    return f'{fence}{text}{fence}'


def _render_review_markdown(plan: dict[str, Any], plan_rel_path: str) -> str:
    snap = plan['source_snapshot']
    summary = plan['summary']
    lines = [
        f"# Research-use label migration review ({_md_inline_code(plan['migration_id'])})",
        '',
        f"- Generated: {_md_inline_code(plan['created_at'])}",
        f"- Editable plan file: {_md_inline_code(plan_rel_path)}",
        '- Status: **Dry-run proposal only** — no Series, Projects, or research-use events were modified.',
        '',
        '## Summary',
        '',
        '| Metric | Count |',
        '| --- | ---: |',
        f"| Total research-use events | {snap['usage_events_total']} |",
        f"| Already assigned to a Project | {snap['already_assigned_events']} |",
        f"| Already explicitly unassigned | {snap['already_unassigned_events']} |",
        f"| Events targeted in this plan | {snap['target_events']} |",
        f"| Distinct legacy labels targeted | {snap['target_labels']} |",
        f"| Labels mapped to a Project | {summary['mapped_labels']} ({summary['mapped_events']} events) |",
        f"| Labels marked unassigned | {summary['unassigned_labels']} ({summary['unassigned_events']} events) |",
        f"| Proposed new Series | {summary['proposed_new_series']} |",
        f"| Reused existing Series | {summary['reused_existing_series']} |",
        f"| Proposed new Projects | {summary['proposed_new_projects']} |",
        f"| Reused existing Projects | {summary['reused_existing_projects']} |",
        f"| Entries flagged for review | {summary['needs_review_labels']} |",
        '',
    ]

    needs_review = [m for m in plan['mappings'] if m.get('confidence') == 'needs_review']
    if needs_review:
        lines.extend(['## Entries flagged for review', ''])
        for entry in needs_review:
            label_display = '(unlabeled)' if entry['unlabeled'] else _md_inline_code(entry['legacy_label'])
            if entry['action'] == 'unassigned':
                dest = f"unassigned ({_md_escape_inline(entry.get('reason') or 'no reason given')})"
            else:
                t = entry['target']
                if t['parent_type'] == 'series':
                    dest = f"Series *{_md_escape_inline(t['series_title'])}* -> Project *{_md_escape_inline(t['project_title'])}*"
                elif t['parent_type'] == 'course':
                    dest = f"Course {_md_inline_code(t['course_id'])} -> Project *{_md_escape_inline(t['project_title'])}*"
                else:
                    dest = f"Standalone Project *{_md_escape_inline(t['project_title'])}*"
            note = f" — {_md_escape_inline(entry['review_note'])}" if entry.get('review_note') else ''
            lines.append(f"- {label_display} ({entry['event_count']} events) -> {dest}{note}")
        lines.append('')

    # Group mapped entries by Series -> Project, Course -> Project, Standalone -> Project.
    series_groups: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    standalone_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unassigned_entries: list[dict[str, Any]] = []

    for entry in plan['mappings']:
        if entry['action'] == 'unassigned':
            unassigned_entries.append(entry)
            continue
        t = entry['target']
        if t['parent_type'] == 'series':
            series_key = t['series_title'] or t['series_id'] or '(series)'
            proj_key = t['project_title'] or t['project_id'] or '(project)'
            series_groups[series_key][proj_key].append(entry)
        else:
            proj_key = t['project_title'] or t['project_id'] or '(project)'
            standalone_groups[proj_key].append(entry)

    if series_groups:
        lines.extend(['## Proposed Series and Projects', ''])
        for series_name in sorted(series_groups, key=str.casefold):
            lines.append(f'### Series: {_md_escape_inline(series_name)}')
            lines.append('')
            for proj_name in sorted(series_groups[series_name], key=str.casefold):
                group = series_groups[series_name][proj_name]
                total = sum(item['event_count'] for item in group)
                labels_joined = ', '.join(f"{_md_inline_code(item['legacy_label'])} ({item['event_count']})" for item in group)
                lines.append(f'- **{_md_escape_inline(proj_name)}** ({total} events): {labels_joined}')
            lines.append('')

    if standalone_groups:
        lines.extend(['## Proposed standalone Projects', ''])
        for proj_name in sorted(standalone_groups, key=str.casefold):
            group = standalone_groups[proj_name]
            total = sum(item['event_count'] for item in group)
            labels_joined = ', '.join(f"{_md_inline_code(item['legacy_label'])} ({item['event_count']})" for item in group)
            lines.append(f'- **{_md_escape_inline(proj_name)}** ({total} events): {labels_joined}')
        lines.append('')

    if unassigned_entries:
        lines.extend(['## Explicitly unassigned', ''])
        for entry in unassigned_entries:
            label_display = '(unlabeled)' if entry['unlabeled'] else _md_inline_code(entry['legacy_label'])
            reason = _md_escape_inline(entry.get('reason') or 'Explicitly left unassigned.')
            lines.append(f"- {label_display} ({entry['event_count']} events): {reason}")
        lines.append('')

    quoted_rel_plan = shlex.quote(plan_rel_path)
    validate_cmd = _md_inline_code(f'library usage migrate-validate --plan {quoted_rel_plan} --json')
    apply_cmd = _md_inline_code(f'library usage migrate-apply --plan {quoted_rel_plan} --confirm --json')
    lines.extend([
        '## Next steps',
        '',
        '1. Review and optionally edit the JSON plan file.',
        f'2. Validate your edits without mutating the library: {validate_cmd}',
        f'3. Apply after explicit confirmation: {apply_cmd}',
        '4. To restore pre-migration state at any time: `library usage migrate-rollback --json`',
        '',
    ])
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# History, backup validation & crash recovery helpers
# ---------------------------------------------------------------------------

def _bytes_digest_info(data: bytes | None) -> dict[str, Any]:
    if data is None:
        return {'existed': False, 'sha256': None, 'size': 0}
    return {'existed': True, 'sha256': _sha256_bytes(data), 'size': len(data)}


def _file_digest_info(path: Path) -> dict[str, Any]:
    data = _read_regular_bytes_nofollow(path, label=path.name, allow_missing=True)
    return _bytes_digest_info(data)


def _digest_matches(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
    if actual.get('existed') != expected.get('existed'):
        return False
    if actual.get('sha256') != expected.get('sha256'):
        return False
    if expected.get('existed') and 'size' in expected and actual.get('size') != expected.get('size'):
        return False
    return True


def _validate_file_digest_spec(spec: Any, *, label: str) -> dict[str, Any]:
    if not isinstance(spec, dict) or not isinstance(spec.get('existed'), bool):
        raise ValueError(f'{label} must be an object with a boolean existed field.')
    existed = spec['existed']
    if existed:
        expected_hash = spec.get('sha256')
        if not isinstance(expected_hash, str) or not _SHA256_RE.fullmatch(expected_hash):
            raise ValueError(f'{label} has an invalid SHA-256 digest.')
        size = spec.get('size')
        if not _is_non_bool_int(size) or size < 0:
            raise ValueError(f'{label} has an invalid file size.')
        return {'existed': True, 'sha256': expected_hash, 'size': size}
    if spec.get('sha256') is not None:
        raise ValueError(f'{label} must have sha256 set to null when existed is false.')
    size = spec.get('size', 0)
    if not _is_non_bool_int(size) or size != 0:
        raise ValueError(f'{label} must have size 0 when existed is false.')
    return {'existed': False, 'sha256': None, 'size': 0}


def _validate_backup_manifest(manifest: Any, *, expected_backup_id: str) -> dict[str, Any]:
    expected_backup_id = _validate_safe_id(expected_backup_id, 'backup')
    if not isinstance(manifest, dict):
        raise ValueError('Backup manifest must be a JSON object.')
    if not _is_non_bool_int(manifest.get('schema_version')) or manifest.get('schema_version') != BACKUP_SCHEMA_VERSION:
        raise ValueError('Backup manifest is invalid or uses an unsupported schema version.')
    if manifest.get('backup_id') != expected_backup_id:
        raise ValueError('Backup manifest backup_id does not match the requested backup.')
    migration_id = manifest.get('migration_id')
    try:
        _validate_safe_id(migration_id, 'migration')
    except ValueError:
        raise ValueError('Backup manifest migration_id is invalid.') from None
    _parse_iso_timestamp(manifest.get('created_at'), 'Backup manifest created_at')
    status = manifest.get('status')
    if not isinstance(status, str) or status not in VALID_BACKUP_STATUSES:
        raise ValueError('Backup manifest status is invalid.')
    plan_sha256 = manifest.get('plan_sha256')
    if not isinstance(plan_sha256, str) or not _SHA256_RE.fullmatch(plan_sha256):
        raise ValueError('Backup manifest plan_sha256 is invalid.')
    files_spec = manifest.get('files')
    if not isinstance(files_spec, dict):
        raise ValueError('Backup manifest is missing file records.')
    for filename in (USAGE_FILENAME, PROJECTS_STORE_FILENAME):
        _validate_file_digest_spec(files_spec.get(filename), label=f'Backup manifest entry for {filename!r}')
    post_apply = manifest.get('post_apply_files')
    if post_apply is not None:
        if not isinstance(post_apply, dict):
            raise ValueError('Backup manifest post_apply_files must be an object or null.')
        for filename in (USAGE_FILENAME, PROJECTS_STORE_FILENAME):
            _validate_file_digest_spec(post_apply.get(filename), label=f'Backup manifest post_apply entry for {filename!r}')
    if 'prior_active_backup_id' in manifest and manifest['prior_active_backup_id'] is not None:
        try:
            _validate_safe_id(manifest['prior_active_backup_id'], 'prior_active_backup_id')
        except ValueError:
            raise ValueError('Backup manifest prior_active_backup_id is invalid.') from None
    return manifest


def _validate_history_entry(item: Any, *, label: str) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError(f'{label} must be a JSON object.')
    _check_no_surrogates_recursive(item, label)
    action = item.get('action')
    if action not in ('apply', 'rollback'):
        raise ValueError(f"{label} action must be 'apply' or 'rollback'.")
    try:
        _validate_safe_id(item.get('backup_id'), 'backup')
    except ValueError:
        raise ValueError(f'{label} backup_id is invalid.') from None
    if 'migration_id' in item and item['migration_id'] is not None:
        try:
            _validate_safe_id(item['migration_id'], 'migration')
        except ValueError:
            raise ValueError(f'{label} migration_id is invalid.') from None
    plan_sha256 = item.get('plan_sha256')
    if not isinstance(plan_sha256, str) or not _SHA256_RE.fullmatch(plan_sha256):
        raise ValueError(f'{label} plan_sha256 is invalid.')
    if 'receipt_id' in item:
        receipt_id = item['receipt_id']
        if not isinstance(receipt_id, str) or not receipt_id.strip():
            raise ValueError(f'{label} receipt_id must be a non-empty string.')
    if 'prior_active_backup_id' in item and item['prior_active_backup_id'] is not None:
        try:
            _validate_safe_id(item['prior_active_backup_id'], 'prior_active_backup_id')
        except ValueError:
            raise ValueError(f'{label} prior_active_backup_id is invalid.') from None
    if action == 'apply':
        for field in ('created_series_ids', 'reused_series_ids', 'created_project_ids', 'reused_project_ids'):
            values = item.get(field)
            if not isinstance(values, list) or not all(isinstance(elem, str) and bool(elem) for elem in values):
                raise ValueError(f'{label} field {field!r} must be a list of non-empty strings.')
        if 'applied_events_sha256' in item and item['applied_events_sha256'] is not None:
            applied_sha = item['applied_events_sha256']
            if not isinstance(applied_sha, str) or not _SHA256_RE.fullmatch(applied_sha):
                raise ValueError(f'{label} applied_events_sha256 is invalid.')
    return item


def _parse_history_bytes(raw_bytes: bytes) -> list[dict[str, Any]]:
    try:
        text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError('Migration history log contains invalid UTF-8.') from None
    records: list[dict[str, Any]] = []
    for lineno, line in enumerate(_split_jsonl_lines(text), 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            raise ValueError(f'Migration history line {lineno} contains invalid JSON ({exc.msg}).') from None
        except RecursionError:
            raise ValueError(f'Migration history line {lineno} contains excessively nested JSON.') from None
        except ValueError as exc:
            raise ValueError(f'Migration history line {lineno} contains invalid JSON ({exc}).') from None
        _check_no_surrogates_recursive(item, f'Migration history line {lineno}')
        records.append(_validate_history_entry(item, label=f'Migration history line {lineno}'))
    return records


def _read_history_strict(lib) -> list[dict[str, Any]]:
    path = lib.state / MIGRATIONS_DIRNAME / HISTORY_FILENAME
    raw_bytes = _read_regular_bytes_nofollow(path, label='Migration history log', allow_missing=True)
    if raw_bytes is None:
        return []
    return _parse_history_bytes(raw_bytes)


def _append_history_atomic(lib, record: dict[str, Any], *, dedup: bool = False) -> None:
    """Atomically append a validated migration receipt to `history.jsonl` without torn lines."""
    _validate_history_entry(record, label='Migration history record')
    mig_dir = lib.state / MIGRATIONS_DIRNAME
    _mkdir_durable(mig_dir, exist_ok=True, stop_at=lib.state)
    history_path = mig_dir / HISTORY_FILENAME
    existing_bytes = _read_regular_bytes_nofollow(history_path, label='Migration history log', allow_missing=True)
    if existing_bytes is not None:
        existing_records = _parse_history_bytes(existing_bytes)
        receipt_id = record.get('receipt_id')
        if dedup and receipt_id and any(entry.get('receipt_id') == receipt_id for entry in existing_records):
            return
        prefix = existing_bytes if (not existing_bytes or existing_bytes.endswith(b'\n')) else existing_bytes + b'\n'
    else:
        prefix = b''
    line_bytes = (json.dumps(record, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
    _atomic_bytes(history_path, prefix + line_bytes)


def _active_apply_stack(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return currently active apply receipts in chronological order, reconstructing ancestry across rollbacks."""
    apply_by_backup: dict[str, dict[str, Any]] = {}
    active_applies: list[dict[str, Any]] = []
    for entry in history:
        action = entry.get('action')
        if action == 'apply':
            bid = entry.get('backup_id')
            if isinstance(bid, str):
                apply_by_backup[bid] = entry
            active_applies.append(entry)
        elif action == 'rollback':
            target_backup = entry.get('backup_id')
            idx = next(
                (
                    i
                    for i in range(len(active_applies) - 1, -1, -1)
                    if isinstance(target_backup, str) and active_applies[i].get('backup_id') == target_backup
                ),
                None,
            )
            if idx is not None:
                # Restoring `target_backup` reverts state to before active_applies[idx],
                # invalidating that apply and every later apply recorded prior to the rollback.
                del active_applies[idx:]
            else:
                # Restoring an inactive/previously rolled-back backup reconstructs the restored
                # snapshot's active ancestry by walking `prior_active_backup_id` across all apply receipts.
                rebuilt: list[dict[str, Any]] = []
                seen: set[str] = set()
                cur = entry.get('prior_active_backup_id')
                if cur is None and isinstance(target_backup, str) and target_backup in apply_by_backup:
                    cur = apply_by_backup[target_backup].get('prior_active_backup_id')
                while isinstance(cur, str) and cur in apply_by_backup and cur not in seen:
                    seen.add(cur)
                    ancestor = apply_by_backup[cur]
                    rebuilt.append(ancestor)
                    cur = ancestor.get('prior_active_backup_id')
                rebuilt.reverse()
                active_applies = rebuilt
    return active_applies


def _latest_active_apply_for_plan(history: list[dict[str, Any]], plan_sha256: str) -> dict[str, Any] | None:
    """Return the latest active apply receipt for `plan_sha256`, invalidating applies undone by any rollback."""
    for entry in reversed(_active_apply_stack(history)):
        if entry.get('plan_sha256') == plan_sha256:
            return entry
    return None


def _active_already_applied_receipt(
    history: list[dict[str, Any]],
    plan_sha256: str,
    parsed: Any,
    store: dict[str, Any],
    events: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return the active apply receipt only when its projects and original event decisions remain applied."""
    active_receipt = _latest_active_apply_for_plan(history, plan_sha256)
    if active_receipt is None:
        return None
    receipt_projects = (
        list(active_receipt['created_project_ids'])
        + list(active_receipt['reused_project_ids'])
    )
    if any(pid not in store['projects'] for pid in receipt_projects):
        return None
    receipt_series = (
        list(active_receipt['created_series_ids'])
        + list(active_receipt['reused_series_ids'])
    )
    if any(sid not in store['series'] for sid in receipt_series):
        return None
    live_assigned, live_unassigned, live_applied_fp = _applied_events_fingerprint(events, plan_sha256)
    counts = active_receipt.get('counts')
    if isinstance(counts, dict):
        expected_assigned = counts.get('migrated_to_project')
        expected_unassigned = counts.get('marked_unassigned')
        if _is_non_bool_int(expected_assigned) and live_assigned != expected_assigned:
            return None
        if _is_non_bool_int(expected_unassigned) and live_unassigned != expected_unassigned:
            return None
    expected_applied_fp = active_receipt.get('applied_events_sha256')
    if isinstance(expected_applied_fp, str) and live_applied_fp != expected_applied_fp:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get('source_snapshot'), dict):
        snap = parsed['source_snapshot']
        include_unassigned = snap.get('include_unassigned')
        expected_fp = snap.get('unmigrated_events_sha256')
        if (
            isinstance(include_unassigned, bool)
            and isinstance(expected_fp, str)
            and expected_fp != _target_events_fingerprint([], include_unassigned=include_unassigned)
            and _target_events_fingerprint(events, include_unassigned=include_unassigned) == expected_fp
        ):
            return None
    return active_receipt


def _read_generation_floors_locked(lib) -> dict[str, int]:
    """Read durable monotonic work-record deletion generation floors (caller holds writer(lib.state))."""
    mig_dir = lib.state / MIGRATIONS_DIRNAME
    mig_st = _lstat_optional(mig_dir, label=f'Private directory {MIGRATIONS_DIRNAME!r}')
    if mig_st is None:
        return {}
    if stat.S_ISLNK(mig_st.st_mode) or not stat.S_ISDIR(mig_st.st_mode):
        raise ValueError(f'Private directory {MIGRATIONS_DIRNAME!r} must be an ordinary directory.')
    floors_path = mig_dir / GENERATION_FLOORS_FILENAME
    floors_st = _lstat_optional(floors_path, label='Work-record generation floors')
    if floors_st is None:
        return {}
    if stat.S_ISLNK(floors_st.st_mode) or not stat.S_ISREG(floors_st.st_mode):
        raise ValueError('Work-record generation floors file must be an ordinary regular file.')
    _, raw = _read_bounded_json_file(
        floors_path,
        max_bytes=MAX_PLAN_BYTES,
        label='Work-record generation floors',
    )
    if (
        not isinstance(raw, dict)
        or not _is_non_bool_int(raw.get('schema_version'))
        or raw.get('schema_version') != BACKUP_SCHEMA_VERSION
        or not isinstance(raw.get('generations'), dict)
    ):
        raise ValueError('Work-record generation floors file is invalid.')
    floors: dict[str, int] = {}
    for pid, val in raw['generations'].items():
        if not isinstance(pid, str) or not pid.strip() or not _is_non_bool_int(val) or val <= 0:
            raise ValueError('Work-record generation floors file contains an invalid entry.')
        floors[pid] = val
    return floors


def record_work_record_generation_floors_locked(
    lib,
    generations: dict[str, int],
    *,
    create_dir: bool = False,
) -> dict[str, int]:
    """Durably persist monotonic per-project work-record deletion generation floors (caller holds writer(lib.state))."""
    mig_dir = lib.state / MIGRATIONS_DIRNAME
    mig_st = _lstat_optional(mig_dir, label=f'Private directory {MIGRATIONS_DIRNAME!r}')
    if mig_st is None:
        if not create_dir:
            return {}
        _mkdir_durable(mig_dir, label=f'Private directory {MIGRATIONS_DIRNAME!r}')
    elif stat.S_ISLNK(mig_st.st_mode) or not stat.S_ISDIR(mig_st.st_mode):
        raise ValueError(f'Private directory {MIGRATIONS_DIRNAME!r} must be an ordinary directory.')

    existing = _read_generation_floors_locked(lib)
    merged = dict(existing)
    changed = False
    for pid, raw_gen in generations.items():
        if not isinstance(pid, str) or not pid.strip() or not _is_non_bool_int(raw_gen) or raw_gen <= 0:
            continue
        if raw_gen > merged.get(pid, 0):
            merged[pid] = raw_gen
            changed = True
    if changed:
        floors_path = mig_dir / GENERATION_FLOORS_FILENAME
        _atomic_json_fsync(
            floors_path,
            {
                'schema_version': BACKUP_SCHEMA_VERSION,
                'generations': dict(sorted(merged.items())),
            },
        )
    return merged


def _extract_project_work_record_generations(store: dict[str, Any] | None) -> dict[str, int]:
    """Return monotonic work-record deletion generations (> 0) for projects in `store`."""
    if not isinstance(store, dict):
        return {}
    projects = store.get('projects')
    if not isinstance(projects, dict):
        return {}
    generations: dict[str, int] = {}
    for pid, proj in projects.items():
        if not isinstance(pid, str) or not isinstance(proj, dict):
            continue
        raw_gen = proj.get('work_record_generation', 0)
        gen = raw_gen if _is_non_bool_int(raw_gen) and raw_gen > 0 else 0
        pending_del = proj.get('work_record_pending_delete')
        if isinstance(pending_del, dict):
            raw_target = pending_del.get('target_generation')
            if _is_non_bool_int(raw_target) and raw_target > gen:
                gen = raw_target
        if gen > 0:
            generations[pid] = gen
    return generations


def _apply_preserved_generations_to_projects_bytes(
    backup_projects_bytes: bytes | None,
    min_generations: dict[str, int],
) -> tuple[bytes | None, dict[str, int]]:
    """Preserve monotonic `work_record_generation` on surviving projects when restoring `projects.json`."""
    if backup_projects_bytes is None or not min_generations:
        return backup_projects_bytes, {}
    try:
        parsed = json.loads(backup_projects_bytes.decode('utf-8'), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return backup_projects_bytes, {}
    if not isinstance(parsed, dict) or not isinstance(parsed.get('projects'), dict):
        return backup_projects_bytes, {}
    applied: dict[str, int] = {}
    for pid, live_gen in sorted(min_generations.items()):
        proj = parsed['projects'].get(pid)
        if not isinstance(proj, dict):
            continue
        raw_gen = proj.get('work_record_generation', 0)
        backup_gen = raw_gen if _is_non_bool_int(raw_gen) and raw_gen > 0 else 0
        if live_gen > backup_gen:
            proj['work_record_generation'] = live_gen
            applied[pid] = live_gen
    if not applied:
        return backup_projects_bytes, {}
    adjusted = (json.dumps(parsed, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    return adjusted, applied


def _project_has_subsequent_work_record_locked(lib, project_id: str, wr_store) -> bool:
    """Return True if `project_id` has work-record activity beyond a single opening `work_record_enabled` event."""
    from .work_record.models import WorkRecordIntegrityError
    from .work_records import WORK_RECORDS_DIRNAME, pending_activities_path

    if _lstat_optional(pending_activities_path(lib, project_id), label='Pending work-record activity file') is not None:
        return True
    record_dir = lib.state / WORK_RECORDS_DIRNAME / project_id
    rec_st = _lstat_optional(record_dir, label=f'Work-record directory {project_id}')
    if rec_st is None:
        return False
    if stat.S_ISLNK(rec_st.st_mode) or not stat.S_ISDIR(rec_st.st_mode):
        return True
    try:
        vr = wr_store.verify(project_id)
        if not vr.valid:
            return True
        entries = wr_store.entries(project_id)
    except (ValueError, OSError, WorkRecordIntegrityError):
        return True
    if not entries:
        return False
    if (
        len(entries) == 1
        and entries[0].entry_type == 'work_record_enabled'
        and entries[0].category == 'record_event'
    ):
        return False
    return True


def _list_plan_files_under(mig_dir: Path) -> list[str]:
    """Recursively list non-hidden `.json` plan files under `mig_dir`, skipping `backups/` and symlinks."""
    plans: list[str] = []
    stack: list[tuple[Path, str]] = [(mig_dir, MIGRATIONS_DIRNAME)]
    while stack:
        current_dir, rel_prefix = stack.pop()
        for entry in _scandir_sorted(current_dir, label=f'Private directory {rel_prefix!r}'):
            name = entry.name
            if name.startswith('.'):
                continue
            if current_dir == mig_dir and name.casefold() == BACKUPS_DIRNAME.casefold():
                continue
            entry_path = Path(entry.path)
            entry_rel = f'{rel_prefix}/{name}'
            entry_st = _lstat_optional(entry_path, label=f'Migration path {entry_rel}')
            if entry_st is None or stat.S_ISLNK(entry_st.st_mode):
                continue
            if stat.S_ISDIR(entry_st.st_mode):
                stack.append((entry_path, entry_rel))
            elif stat.S_ISREG(entry_st.st_mode) and name.lower().endswith('.json'):
                plans.append(entry_rel)
    plans.sort()
    return plans


def _restore_file(target: Path, payload: bytes | None) -> None:
    if payload is None:
        _unlink_if_exists_durable(target)
    else:
        _atomic_bytes(target, payload)


def _load_and_verify_backup(lib, backup_id: str) -> tuple[Path, dict[str, Any], dict[str, bytes | None]]:
    """Load a backup manifest and verify every backed-up file via O_NOFOLLOW + SHA-256."""
    backup_id = _validate_safe_id(backup_id, 'backup')
    rel_backup_dir = Path(MIGRATIONS_DIRNAME) / BACKUPS_DIRNAME / backup_id
    backup_dir = _check_no_symlinks_under(lib.state, rel_backup_dir, 'Migration backup')
    backup_st = _lstat_optional(backup_dir, label='Migration backup')
    if backup_st is None or not stat.S_ISDIR(backup_st.st_mode):
        raise ValueError(f'Migration backup {backup_id!r} was not found.')

    manifest_path = _check_no_symlinks_under(lib.state, rel_backup_dir / 'manifest.json', 'Backup manifest')
    _, raw_manifest = _read_bounded_json_file(manifest_path, max_bytes=MAX_PLAN_BYTES, label='Backup manifest')
    manifest = _validate_backup_manifest(raw_manifest, expected_backup_id=backup_id)

    files_spec = manifest['files']
    backup_payloads: dict[str, bytes | None] = {}
    for filename in (USAGE_FILENAME, PROJECTS_STORE_FILENAME):
        spec = files_spec[filename]
        if spec['existed']:
            src = _check_no_symlinks_under(lib.state, rel_backup_dir / filename, f'Backup file {filename}')
            data = _read_regular_bytes_nofollow(src, label=f'Backup file {filename}')
            assert data is not None
            if len(data) != spec['size'] or _sha256_bytes(data) != spec['sha256']:
                raise ValueError(
                    f'Backup file {filename!r} failed SHA-256 integrity verification; refusing rollback.'
                )
            backup_payloads[filename] = data
        else:
            backup_payloads[filename] = None
    return backup_dir, manifest, backup_payloads


def _recover_pending_migrations_locked(lib, *, allow_diverged_backup_id: str | None = None) -> None:
    """Finalize or cleanly revert any interrupted apply/rollback (caller holds writer(lib.state))."""
    usage_path = lib.state / USAGE_FILENAME
    projects_path = lib.state / PROJECTS_STORE_FILENAME
    mig_dir = lib.state / MIGRATIONS_DIRNAME
    mig_st = _lstat_optional(mig_dir, label=f'Private directory {MIGRATIONS_DIRNAME!r}')
    if mig_st is None:
        return
    if stat.S_ISLNK(mig_st.st_mode):
        raise ValueError(f'Private directory {MIGRATIONS_DIRNAME!r} cannot be a symbolic link.')
    if not stat.S_ISDIR(mig_st.st_mode):
        raise ValueError(f'Private directory {MIGRATIONS_DIRNAME!r} must be a directory, not a file.')

    history_entries = _read_history_strict(lib)
    committed_receipt_ids = {
        entry['receipt_id']
        for entry in history_entries
        if isinstance(entry.get('receipt_id'), str) and entry['receipt_id'].strip()
    }
    actions_by_backup: dict[str, list[str]] = defaultdict(list)
    for entry in history_entries:
        actions_by_backup[entry['backup_id']].append(entry['action'])
    rolled_back_only_backups = {
        bid
        for bid, actions in actions_by_backup.items()
        if actions[-1] == 'rollback' and 'apply' not in actions
    }

    # 1. Recover interrupted rollback marker (.pending-rollback.json), if present.
    pending_rb_path = mig_dir / PENDING_ROLLBACK_FILENAME
    if _lstat_optional(pending_rb_path, label='Pending migration rollback state') is not None:
        _, pending_rb = _read_bounded_json_file(
            pending_rb_path,
            max_bytes=MAX_PLAN_BYTES,
            label='Pending migration rollback state',
        )
        if (
            not isinstance(pending_rb, dict)
            or not _is_non_bool_int(pending_rb.get('schema_version'))
            or pending_rb.get('schema_version') != BACKUP_SCHEMA_VERSION
        ):
            raise ValueError('Pending migration rollback state is invalid.')
        pending_backup_id = pending_rb.get('backup_id')
        try:
            pending_backup_id = _validate_safe_id(pending_backup_id, 'backup')
        except ValueError:
            raise ValueError('Pending migration rollback state has an invalid backup_id.') from None
        exp_files = pending_rb.get('expected_restored_files')
        pre_files = pending_rb.get('live_before_files')
        if not isinstance(exp_files, dict) or not isinstance(pre_files, dict):
            raise ValueError('Pending migration rollback state is missing file digests.')
        exp_usage = _validate_file_digest_spec(exp_files.get(USAGE_FILENAME), label='Pending rollback expected usage')
        exp_projects = _validate_file_digest_spec(
            exp_files.get(PROJECTS_STORE_FILENAME),
            label='Pending rollback expected projects',
        )
        pre_usage = _validate_file_digest_spec(pre_files.get(USAGE_FILENAME), label='Pending rollback pre usage')
        pre_projects = _validate_file_digest_spec(
            pre_files.get(PROJECTS_STORE_FILENAME),
            label='Pending rollback pre projects',
        )
        pending_receipt = _validate_history_entry(
            pending_rb.get('pending_receipt'),
            label='Pending rollback receipt',
        )
        if pending_receipt['action'] != 'rollback' or pending_receipt['backup_id'] != pending_backup_id:
            raise ValueError('Pending rollback receipt does not match backup_id.')
        pending_rb_receipt_id = pending_receipt.get('receipt_id')
        if not isinstance(pending_rb_receipt_id, str) or not pending_rb_receipt_id.strip():
            raise ValueError('Pending rollback receipt must include a non-empty receipt_id.')

        if pending_rb_receipt_id in committed_receipt_ids:
            _unlink_if_exists_durable(pending_rb_path)
        else:
            live_usage = _file_digest_info(usage_path)
            live_projects = _file_digest_info(projects_path)
            if _digest_matches(live_usage, exp_usage) and _digest_matches(live_projects, exp_projects):
                _append_history_atomic(lib, pending_receipt, dedup=True)
                committed_receipt_ids.add(pending_rb_receipt_id)
                actions_by_backup[pending_backup_id].append('rollback')
                if 'apply' not in actions_by_backup[pending_backup_id]:
                    rolled_back_only_backups.add(pending_backup_id)
                _unlink_if_exists_durable(pending_rb_path)
            elif _digest_matches(live_usage, pre_usage) and _digest_matches(live_projects, pre_projects):
                _unlink_if_exists_durable(pending_rb_path)
            elif _digest_matches(live_projects, exp_projects) and _digest_matches(live_usage, pre_usage):
                _, manifest, backup_payloads = _load_and_verify_backup(lib, pending_backup_id)
                if not _digest_matches(manifest['files'][USAGE_FILENAME], exp_usage):
                    raise ValueError('Pending rollback backup usage digest does not match expected state.')
                _restore_file(usage_path, backup_payloads[USAGE_FILENAME])
                _append_history_atomic(lib, pending_receipt, dedup=True)
                committed_receipt_ids.add(pending_rb_receipt_id)
                actions_by_backup[pending_backup_id].append('rollback')
                if 'apply' not in actions_by_backup[pending_backup_id]:
                    rolled_back_only_backups.add(pending_backup_id)
                _unlink_if_exists_durable(pending_rb_path)
            elif _digest_matches(live_usage, exp_usage) and _digest_matches(live_projects, pre_projects):
                _, manifest, backup_payloads = _load_and_verify_backup(lib, pending_backup_id)
                raw_preserved = pending_rb.get('preserved_work_record_generations')
                preserved_gens: dict[str, int] = {}
                if raw_preserved is not None:
                    if not isinstance(raw_preserved, dict) or not all(
                        isinstance(k, str) and _is_non_bool_int(v) and v > 0
                        for k, v in raw_preserved.items()
                    ):
                        raise ValueError('Pending rollback preserved_work_record_generations is invalid.')
                    preserved_gens = dict(raw_preserved)
                restored_projects_bytes, _ = _apply_preserved_generations_to_projects_bytes(
                    backup_payloads[PROJECTS_STORE_FILENAME],
                    preserved_gens,
                )
                if not _digest_matches(_bytes_digest_info(restored_projects_bytes), exp_projects):
                    raise ValueError('Pending rollback backup projects digest does not match expected state.')
                _restore_file(projects_path, restored_projects_bytes)
                _append_history_atomic(lib, pending_receipt, dedup=True)
                committed_receipt_ids.add(pending_rb_receipt_id)
                actions_by_backup[pending_backup_id].append('rollback')
                if 'apply' not in actions_by_backup[pending_backup_id]:
                    rolled_back_only_backups.add(pending_backup_id)
                _unlink_if_exists_durable(pending_rb_path)
            elif allow_diverged_backup_id != pending_backup_id:
                raise ValueError(
                    f'Found an interrupted rollback marker ({PENDING_ROLLBACK_FILENAME}) for backup '
                    f'{pending_backup_id!r} whose live files diverged; pass --backup {pending_backup_id} --force to restore it.'
                )

    # 2. Recover any interrupted apply backups (manifest status in {'applying', 'failed_revert_error'}).
    pending_apply_path = mig_dir / PENDING_APPLY_FILENAME
    pending_apply_st = _lstat_optional(pending_apply_path, label='Pending migration apply state')
    if pending_apply_st is not None and (stat.S_ISLNK(pending_apply_st.st_mode) or not stat.S_ISREG(pending_apply_st.st_mode)):
        raise ValueError('Pending migration apply state must be an ordinary regular file.')
    backups_dir = mig_dir / BACKUPS_DIRNAME
    backups_st = _lstat_optional(backups_dir, label='Migration backups directory')
    if backups_st is None:
        if pending_apply_st is not None:
            _unlink_if_exists_durable(pending_apply_path)
        return
    if stat.S_ISLNK(backups_st.st_mode):
        raise ValueError('Migration backups directory cannot be a symbolic link.')
    if not stat.S_ISDIR(backups_st.st_mode):
        raise ValueError('Migration backups directory must be a directory, not a file.')
    backup_entries = _scandir_sorted(backups_dir, label='Migration backups directory')
    any_unresolved_apply = False
    for child in backup_entries:
        child_path = Path(child.path)
        child_st = _lstat_optional(child_path, label=f'Migration backup {child.name}')
        if child_st is None or stat.S_ISLNK(child_st.st_mode) or not stat.S_ISDIR(child_st.st_mode):
            continue
        manifest_path = child_path / 'manifest.json'
        manifest_st = _lstat_optional(manifest_path, label=f'Backup manifest {child.name}')
        if manifest_st is None or stat.S_ISLNK(manifest_st.st_mode) or not stat.S_ISREG(manifest_st.st_mode):
            continue
        try:
            _, raw_manifest = _read_bounded_json_file(
                manifest_path,
                max_bytes=MAX_PLAN_BYTES,
                label=f'Backup manifest {child.name}',
            )
        except ValueError:
            continue
        if not isinstance(raw_manifest, dict) or raw_manifest.get('status') not in ('applying', 'failed_revert_error'):
            continue

        manifest = _validate_backup_manifest(raw_manifest, expected_backup_id=child.name)
        post_files = manifest.get('post_apply_files')
        if post_files is None:
            raise ValueError(f'Incomplete migration backup {child.name!r} is missing post_apply_files.')
        pending_receipt = _validate_history_entry(
            manifest.get('pending_receipt'),
            label=f'Backup {child.name} pending_receipt',
        )
        if pending_receipt['action'] != 'apply' or pending_receipt['backup_id'] != child.name:
            raise ValueError(f'Incomplete migration backup {child.name!r} pending_receipt does not match backup_id.')
        pending_apply_receipt_id = pending_receipt.get('receipt_id')
        if not isinstance(pending_apply_receipt_id, str) or not pending_apply_receipt_id.strip():
            raise ValueError(f'Incomplete migration backup {child.name!r} pending_receipt must include a non-empty receipt_id.')

        if pending_apply_receipt_id in committed_receipt_ids:
            manifest['status'] = 'applied'
            manifest.pop('pending_receipt', None)
            _atomic_json_fsync(manifest_path, manifest)
            continue
        if child.name in rolled_back_only_backups:
            manifest['status'] = 'failed_reverted'
            manifest['post_apply_files'] = None
            manifest.pop('pending_receipt', None)
            _atomic_json_fsync(manifest_path, manifest)
            continue

        pre_files = manifest['files']
        live_usage = _file_digest_info(usage_path)
        live_projects = _file_digest_info(projects_path)

        if _digest_matches(live_usage, post_files[USAGE_FILENAME]) and _digest_matches(
            live_projects, post_files[PROJECTS_STORE_FILENAME]
        ):
            _append_history_atomic(lib, pending_receipt, dedup=True)
            manifest['status'] = 'applied'
            manifest.pop('pending_receipt', None)
            _atomic_json_fsync(manifest_path, manifest)
        elif _digest_matches(live_usage, pre_files[USAGE_FILENAME]) and _digest_matches(
            live_projects, pre_files[PROJECTS_STORE_FILENAME]
        ):
            manifest['status'] = 'failed_reverted'
            manifest['post_apply_files'] = None
            manifest.pop('pending_receipt', None)
            _atomic_json_fsync(manifest_path, manifest)
        elif _digest_matches(live_usage, pre_files[USAGE_FILENAME]) and _digest_matches(
            live_projects, post_files[PROJECTS_STORE_FILENAME]
        ):
            _, _, backup_payloads = _load_and_verify_backup(lib, child.name)
            _restore_file(projects_path, backup_payloads[PROJECTS_STORE_FILENAME])
            manifest['status'] = 'failed_reverted'
            manifest['post_apply_files'] = None
            manifest.pop('pending_receipt', None)
            _atomic_json_fsync(manifest_path, manifest)
        elif _digest_matches(live_usage, post_files[USAGE_FILENAME]) and _digest_matches(
            live_projects, pre_files[PROJECTS_STORE_FILENAME]
        ):
            _, _, backup_payloads = _load_and_verify_backup(lib, child.name)
            _restore_file(usage_path, backup_payloads[USAGE_FILENAME])
            manifest['status'] = 'failed_reverted'
            manifest['post_apply_files'] = None
            manifest.pop('pending_receipt', None)
            _atomic_json_fsync(manifest_path, manifest)
        elif allow_diverged_backup_id != child.name:
            raise ValueError(
                f"Found an incomplete migration backup {child.name!r} (status={manifest['status']!r}) whose live files diverged; "
                f'inspect .library/{MIGRATIONS_DIRNAME} or pass --backup {child.name} --force to restore it.'
            )
        else:
            any_unresolved_apply = True
    if not any_unresolved_apply and _lstat_optional(pending_apply_path, label='Pending migration apply state') is not None:
        _unlink_if_exists_durable(pending_apply_path)


def recover_pending_migrations_if_needed_locked(lib) -> None:
    """O(1) lstat check for pending migration markers; run recovery if present (caller holds writer(lib.state))."""
    mig_dir = lib.state / MIGRATIONS_DIRNAME
    needs_recovery = False
    for name in (PENDING_APPLY_FILENAME, PENDING_ROLLBACK_FILENAME):
        try:
            os.lstat(mig_dir / name)
            needs_recovery = True
            break
        except FileNotFoundError:
            continue
        except OSError:
            needs_recovery = True
            break
    if needs_recovery:
        _check_state_dir(lib)
        _recover_pending_migrations_locked(lib)


# ---------------------------------------------------------------------------
# Strict plan validator
# ---------------------------------------------------------------------------

def _validate_plan_document(
    plan: Any,
    *,
    store: dict[str, Any],
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Validate a reviewed (and optionally hand-edited) migration plan strictly."""
    if not isinstance(plan, dict):
        raise ValueError('Migration plan must be a JSON object.')
    _check_no_surrogates_recursive(plan, 'Migration plan')

    unknown_top = sorted(set(plan) - ALLOWED_PLAN_KEYS)
    if unknown_top:
        raise ValueError(f"Migration plan contains unrecognized field(s): {', '.join(unknown_top)}.")

    schema_version = plan.get('schema_version')
    if not _is_non_bool_int(schema_version) or schema_version != PLAN_SCHEMA_VERSION:
        raise ValueError(f'Migration plan schema_version must be integer {PLAN_SCHEMA_VERSION}.')

    migration_id = _validate_safe_id(plan.get('migration_id'), 'migration')
    created_at = _parse_iso_timestamp(plan.get('created_at'), 'Migration plan created_at')

    status = plan.get('status')
    if not isinstance(status, str) or status not in VALID_PLAN_STATUSES:
        raise ValueError(
            f"Migration plan status must be one of {sorted(VALID_PLAN_STATUSES)!r}; got {status!r}."
        )

    snapshot = plan.get('source_snapshot')
    if not isinstance(snapshot, dict):
        raise ValueError('Migration plan source_snapshot must be a JSON object.')
    unknown_snap = sorted(set(snapshot) - ALLOWED_SNAPSHOT_KEYS)
    if unknown_snap:
        raise ValueError(f"Migration plan source_snapshot has unrecognized field(s): {', '.join(unknown_snap)}.")
    for int_field in (
        'usage_events_total',
        'already_assigned_events',
        'already_unassigned_events',
        'unmigrated_events',
        'target_events',
        'target_labels',
    ):
        val = snapshot.get(int_field)
        if not _is_non_bool_int(val) or val < 0:
            raise ValueError(f'Migration plan source_snapshot.{int_field} must be a non-negative integer.')
    include_unassigned = snapshot.get('include_unassigned')
    if not isinstance(include_unassigned, bool):
        raise ValueError('Migration plan source_snapshot.include_unassigned must be a boolean.')
    expected_fp = snapshot.get('unmigrated_events_sha256')
    if not isinstance(expected_fp, str) or not _SHA256_RE.fullmatch(expected_fp):
        raise ValueError('Migration plan source_snapshot.unmigrated_events_sha256 must be a valid SHA-256 hex digest.')

    if 'review_instructions' in plan and plan['review_instructions'] is not None:
        if not isinstance(plan['review_instructions'], str):
            raise ValueError('Migration plan review_instructions must be text.')
    if 'review_markdown_path' in plan and plan['review_markdown_path'] is not None:
        if not isinstance(plan['review_markdown_path'], str):
            raise ValueError('Migration plan review_markdown_path must be text.')
    if 'summary' in plan and plan['summary'] is not None:
        if not isinstance(plan['summary'], dict):
            raise ValueError('Migration plan summary must be a JSON object.')
        for sum_key, sum_val in plan['summary'].items():
            if not isinstance(sum_key, str) or not _is_non_bool_int(sum_val) or sum_val < 0:
                raise ValueError(f'Migration plan summary.{sum_key!r} must be a non-negative integer.')

    raw_mappings = plan.get('mappings')
    if not isinstance(raw_mappings, list):
        raise ValueError('Migration plan mappings must be a JSON list.')

    validated_mappings: dict[str, dict[str, Any]] = {}
    new_series_casing: dict[str, str] = {}
    new_project_casing: dict[tuple[str, str, str], str] = {}
    active_series_id_by_title = _unique_active_series_by_title(store)

    for idx, entry in enumerate(raw_mappings):
        if not isinstance(entry, dict):
            raise ValueError(f'Mapping entry #{idx + 1} must be a JSON object.')
        unknown_entry = sorted(set(entry) - ALLOWED_MAPPING_KEYS)
        if unknown_entry:
            raise ValueError(
                f"Mapping entry #{idx + 1} contains unrecognized field(s): {', '.join(unknown_entry)}."
            )

        legacy_label = entry.get('legacy_label')
        if not isinstance(legacy_label, str):
            raise ValueError(f'Mapping entry #{idx + 1} field legacy_label must be text.')
        unlabeled = entry.get('unlabeled', legacy_label == '')
        if not isinstance(unlabeled, bool):
            raise ValueError(f'Mapping entry #{idx + 1} field unlabeled must be a boolean.')
        if unlabeled and legacy_label != '':
            raise ValueError(f'Mapping entry #{idx + 1} marks unlabeled=true but has a non-empty legacy_label.')
        if not unlabeled and not legacy_label.strip():
            raise ValueError(f'Mapping entry #{idx + 1} has an empty legacy_label without unlabeled=true.')
        normalized_label = '' if unlabeled else legacy_label.strip()
        if normalized_label in validated_mappings:
            raise ValueError(f'Duplicate mapping entry for legacy label {normalized_label!r}.')

        if 'event_count' in entry:
            if not _is_non_bool_int(entry['event_count']) or entry['event_count'] < 0:
                raise ValueError(f'Mapping entry for {normalized_label!r} event_count must be a non-negative integer.')
        for list_field in ('sample_event_ids', 'label_fields', 'alternate_labels'):
            if list_field in entry and entry[list_field] is not None:
                if not isinstance(entry[list_field], list) or not all(isinstance(v, str) for v in entry[list_field]):
                    raise ValueError(f'Mapping entry for {normalized_label!r} field {list_field!r} must be a list of strings.')
        for opt_text_field in ('match_rule', 'review_note'):
            if opt_text_field in entry and entry[opt_text_field] is not None:
                if not isinstance(entry[opt_text_field], str):
                    raise ValueError(f'Mapping entry for {normalized_label!r} field {opt_text_field!r} must be text.')
        if 'confidence' in entry:
            if not isinstance(entry['confidence'], str) or entry['confidence'] not in VALID_CONFIDENCES:
                raise ValueError(
                    f"Mapping entry for {normalized_label!r} has invalid confidence {entry['confidence']!r}."
                )
        if 'reason' in entry and entry['reason'] is not None:
            reason = _clean_line(entry['reason'], f'Mapping reason for {normalized_label!r}', maximum=MAX_REASON_CHARS)
        else:
            reason = ''

        action = entry.get('action')
        if not isinstance(action, str) or action not in VALID_MAPPING_ACTIONS:
            raise ValueError(
                f"Mapping entry for {normalized_label!r} has invalid action {action!r}; "
                f"must be 'map' or 'unassigned'."
            )

        raw_target = entry.get('target')
        if action == 'unassigned':
            if raw_target is not None:
                raise ValueError(
                    f"Mapping for {normalized_label!r} has action 'unassigned'; set target to null."
                )
            validated_mappings[normalized_label] = {
                'legacy_label': normalized_label,
                'unlabeled': unlabeled,
                'action': 'unassigned',
                'target': None,
                'reason': reason or 'Explicitly left unassigned during migration review.',
            }
            continue

        # action == 'map'
        if not isinstance(raw_target, dict):
            raise ValueError(f"Mapping for {normalized_label!r} with action 'map' requires a target object.")
        unknown_target = sorted(set(raw_target) - ALLOWED_TARGET_KEYS)
        if unknown_target:
            raise ValueError(
                f"Mapping target for {normalized_label!r} has unrecognized field(s): {', '.join(unknown_target)}."
            )

        raw_parent_type = raw_target.get('parent_type')
        if raw_parent_type is None:
            parent_type: str | None = None
        elif isinstance(raw_parent_type, str) and raw_parent_type in VALID_PARENT_TYPES:
            parent_type = raw_parent_type
        else:
            raise ValueError(
                f"Mapping target for {normalized_label!r} has invalid parent_type {raw_parent_type!r}; "
                f"must be 'series', 'course', 'standalone', or null."
            )

        def _opt_str(field: str) -> str | None:
            val = raw_target.get(field)
            if val is None:
                return None
            if not isinstance(val, str):
                raise ValueError(f'Mapping target for {normalized_label!r} field {field!r} must be text or null.')
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
                raise ValueError(
                    f'Mapping target for {normalized_label!r} field {field!r} cannot contain control characters.'
                )
            stripped = val.strip()
            return stripped if stripped else None

        series_id = _opt_str('series_id')
        series_title = _opt_str('series_title')
        course_id = _opt_str('course_id')
        project_id = _opt_str('project_id')
        project_title = _opt_str('project_title')
        project_date = _opt_str('project_date')

        if project_date is not None:
            project_date = _parse_iso_date(project_date, f'project_date for {normalized_label!r}')

        if course_id and (series_id or series_title):
            raise ValueError(
                f'Mapping target for {normalized_label!r} cannot specify both a course and a series.'
            )

        if series_id is not None:
            series_id = _clean_id(series_id, f'series for {normalized_label!r}')
        if course_id is not None:
            course_id = _clean_id(course_id, f'course for {normalized_label!r}')
        if project_id is not None:
            project_id = _clean_id(project_id, f'project for {normalized_label!r}')
        if series_title is not None:
            series_title = _clean_line(
                raw_target['series_title'],
                f'Series title for {normalized_label!r}',
                maximum=MAX_TITLE,
                required=True,
            )
        if project_title is not None:
            project_title = _clean_line(
                raw_target['project_title'],
                f'Project title for {normalized_label!r}',
                maximum=MAX_TITLE,
                required=True,
            )

        # Resolve and validate against existing store records.
        resolved_parent_type: str
        resolved_course_id: str | None = None
        resolved_series_id: str | None = None
        resolved_series_title: str | None = None
        resolved_project_id: str | None = None
        resolved_project_title: str | None = None

        if project_id is not None:
            existing_proj = store['projects'].get(project_id)
            if existing_proj is None:
                raise ValueError(
                    f'Mapping target for {normalized_label!r} references unknown project_id {project_id!r}.'
                )
            if existing_proj.get('archived'):
                raise ValueError(
                    f'Mapping target for {normalized_label!r} references archived project {project_id!r}; '
                    'restore it first or choose an active project.'
                )
            if project_title is not None and project_title != existing_proj['title']:
                raise ValueError(
                    f"Mapping target for {normalized_label!r} sets project_id {project_id!r} "
                    f"with mismatched project_title {project_title!r} (existing title is {existing_proj['title']!r}). "
                    'Set project_id to null to create a new project, or rename the project separately.'
                )
            resolved_project_id = project_id
            resolved_project_title = existing_proj['title']
            existing_parent_type = (
                'course' if existing_proj.get('course_id')
                else 'series' if existing_proj.get('series_id')
                else 'standalone'
            )
            if parent_type is not None and parent_type != existing_parent_type:
                raise ValueError(
                    f'Mapping target for {normalized_label!r} specifies parent_type {parent_type!r}, '
                    f'but existing project {project_id!r} has parent_type {existing_parent_type!r}.'
                )
            if course_id is not None and course_id != existing_proj.get('course_id'):
                raise ValueError(
                    f'Mapping target for {normalized_label!r} course_id does not match existing project {project_id!r}.'
                )
            if series_id is not None and series_id != existing_proj.get('series_id'):
                raise ValueError(
                    f'Mapping target for {normalized_label!r} series_id does not match existing project {project_id!r}.'
                )
            if series_title is not None:
                if existing_parent_type != 'series':
                    raise ValueError(
                        f'Mapping target for {normalized_label!r} sets series_title on non-series project {project_id!r}.'
                    )
                existing_s = store['series'].get(existing_proj['series_id'])
                if existing_s and series_title != existing_s['title']:
                    raise ValueError(
                        f'Mapping target for {normalized_label!r} sets series_title {series_title!r}, '
                        f"which conflicts with project {project_id!r}'s series {existing_s['title']!r}."
                    )
            resolved_parent_type = existing_parent_type
            resolved_course_id = existing_proj.get('course_id')
            resolved_series_id = existing_proj.get('series_id')
            if resolved_series_id and resolved_series_id in store['series']:
                resolved_series_title = store['series'][resolved_series_id]['title']
        else:
            if project_title is None:
                raise ValueError(
                    f'Mapping target for {normalized_label!r} must specify project_id or a non-empty project_title.'
                )
            resolved_project_title = project_title
            if parent_type is None:
                if course_id:
                    resolved_parent_type = 'course'
                elif series_id or series_title:
                    resolved_parent_type = 'series'
                else:
                    resolved_parent_type = 'standalone'
            else:
                resolved_parent_type = parent_type

            if resolved_parent_type == 'course':
                if series_id or series_title:
                    raise ValueError(
                        f'Mapping target for {normalized_label!r} has parent_type course and cannot set series fields.'
                    )
                if not course_id:
                    raise ValueError(
                        f'Mapping target for {normalized_label!r} with parent_type course requires an existing course_id.'
                    )
                existing_course = store['courses'].get(course_id)
                if existing_course is None:
                    raise ValueError(
                        f'Mapping target for {normalized_label!r} references unknown course_id {course_id!r}.'
                    )
                if existing_course.get('archived'):
                    raise ValueError(
                        f'Mapping target for {normalized_label!r} references archived course {course_id!r}; '
                        'restore the course first.'
                    )
                resolved_course_id = course_id
            elif resolved_parent_type == 'series':
                if course_id:
                    raise ValueError(
                        f'Mapping target for {normalized_label!r} has parent_type series and cannot set course_id.'
                    )
                if series_id is not None:
                    existing_series = store['series'].get(series_id)
                    if existing_series is None:
                        raise ValueError(
                            f'Mapping target for {normalized_label!r} references unknown series_id {series_id!r}.'
                        )
                    if existing_series.get('archived'):
                        raise ValueError(
                            f'Mapping target for {normalized_label!r} references archived series {series_id!r}; '
                            'restore the series first.'
                        )
                    if series_title is not None and series_title != existing_series['title']:
                        raise ValueError(
                            f"Mapping target for {normalized_label!r} sets series_id {series_id!r} "
                            f"with mismatched series_title {series_title!r} (existing title is {existing_series['title']!r}). "
                            'Set series_id to null to create a new series, or rename the series separately.'
                        )
                    resolved_series_id = series_id
                    resolved_series_title = existing_series['title']
                else:
                    if not series_title:
                        raise ValueError(
                            f'Mapping target for {normalized_label!r} with parent_type series requires series_id or series_title.'
                        )
                    key = series_title.casefold()
                    prev = new_series_casing.get(key)
                    if prev is not None and prev != series_title:
                        raise ValueError(
                            f'Conflicting capitalization for new series title: {prev!r} vs {series_title!r}.'
                        )
                    new_series_casing[key] = series_title
                    resolved_series_title = series_title
            else:
                if course_id or series_id or series_title:
                    raise ValueError(
                        f'Mapping target for {normalized_label!r} with parent_type standalone cannot set course or series fields.'
                    )

            if resolved_parent_type == 'course':
                parent_identity = resolved_course_id or ''
            elif resolved_parent_type == 'series':
                effective_sid = resolved_series_id or active_series_id_by_title.get(
                    (resolved_series_title or '').casefold()
                )
                parent_identity = effective_sid or ('new:' + (resolved_series_title or '').casefold())
            else:
                parent_identity = ''
            proj_key = (resolved_parent_type, parent_identity, resolved_project_title.casefold())
            prev_proj = new_project_casing.get(proj_key)
            if prev_proj is not None and prev_proj != resolved_project_title:
                raise ValueError(
                    f'Conflicting capitalization for new project title: {prev_proj!r} vs {resolved_project_title!r}.'
                )
            new_project_casing[proj_key] = resolved_project_title

        validated_mappings[normalized_label] = {
            'legacy_label': normalized_label,
            'unlabeled': unlabeled,
            'action': 'map',
            'target': {
                'parent_type': resolved_parent_type,
                'course_id': resolved_course_id,
                'series_id': resolved_series_id,
                'series_title': resolved_series_title,
                'project_id': resolved_project_id,
                'project_title': resolved_project_title,
                'project_date': project_date,
            },
            'reason': reason,
        }

    # Verify freshness and complete coverage of current target events in usage.jsonl.
    live_fp = _target_events_fingerprint(events, include_unassigned=include_unassigned)
    live_labels: Counter[str] = Counter()
    for event in events:
        state = _classify_event(event)
        if state == 'unmigrated' or (include_unassigned and state == 'unassigned'):
            label, _, _ = _extract_event_label(event)
            live_labels[label] += 1

    missing_labels = sorted(set(live_labels) - set(validated_mappings))
    if missing_labels:
        display = ', '.join('(unlabeled)' if lbl == '' else repr(lbl) for lbl in missing_labels[:8])
        raise ValueError(
            f'Migration plan does not cover every legacy label currently in usage.jsonl: {display}. '
            'Re-run migrate-propose or add explicit entries for every label.'
        )

    if live_fp != expected_fp:
        raise ValueError(
            'Legacy research-use events changed since this migration plan was generated; '
            're-run migrate-propose so your review matches the current library history.'
        )

    live_target_events = sum(live_labels.values())
    live_target_labels = len(live_labels)
    if snapshot['target_events'] != live_target_events or snapshot['target_labels'] != live_target_labels:
        raise ValueError(
            'Migration plan source_snapshot counts (target_events/target_labels) do not match the current target events in usage.jsonl; '
            're-run migrate-propose so your review matches the current library history.'
        )

    return {
        'migration_id': migration_id,
        'created_at': created_at,
        'status': status,
        'include_unassigned': include_unassigned,
        'unmigrated_events_sha256': expected_fp,
        'mappings': validated_mappings,
        'live_label_counts': dict(live_labels),
        'live_target_events': live_target_events,
    }


# ---------------------------------------------------------------------------
# Public service operations
# ---------------------------------------------------------------------------

def usage_migration_status(lib) -> dict[str, Any]:
    """Read-only report of legacy label coverage, plans, confirmation receipts, and backups."""
    _check_state_dir(lib)
    events, _ = _read_usage_events_strict(lib)
    store = _load_projects_store_strict(lib)

    assigned = 0
    dangling_project = 0
    unassigned = 0
    unmigrated = 0
    unmigrated_labels: set[str] = set()
    for event in events:
        state = _classify_event(event)
        if state == 'assigned':
            assigned += 1
            if event['project_id'] not in store['projects']:
                dangling_project += 1
        elif state == 'unassigned':
            unassigned += 1
        else:
            unmigrated += 1
            label, _, _ = _extract_event_label(event)
            unmigrated_labels.add(label)

    mig_dir = lib.state / MIGRATIONS_DIRNAME
    plans: list[str] = []
    backups: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    mig_st = _lstat_optional(mig_dir, label=f'Private directory {MIGRATIONS_DIRNAME!r}')
    if mig_st is not None:
        if stat.S_ISLNK(mig_st.st_mode):
            raise ValueError(f'Private directory {MIGRATIONS_DIRNAME!r} cannot be a symbolic link.')
        if not stat.S_ISDIR(mig_st.st_mode):
            raise ValueError(f'Private directory {MIGRATIONS_DIRNAME!r} must be a directory, not a file.')
        plans = _list_plan_files_under(mig_dir)
        history = _read_history_strict(lib)
        backups_dir = mig_dir / BACKUPS_DIRNAME
        backups_st = _lstat_optional(backups_dir, label='Migration backups directory')
        if backups_st is not None:
            if stat.S_ISLNK(backups_st.st_mode):
                raise ValueError('Migration backups directory cannot be a symbolic link.')
            if not stat.S_ISDIR(backups_st.st_mode):
                raise ValueError('Migration backups directory must be a directory, not a file.')
            backup_entries = _scandir_sorted(backups_dir, label='Migration backups directory')
            for child in backup_entries:
                child_path = Path(child.path)
                try:
                    child_st = _lstat_optional(child_path, label=f'Migration backup {child.name}')
                except ValueError:
                    backups.append({'backup_id': child.name, 'valid': False})
                    continue
                if child_st is None or stat.S_ISLNK(child_st.st_mode) or not stat.S_ISDIR(child_st.st_mode):
                    continue
                try:
                    _, manifest, _ = _load_and_verify_backup(lib, child.name)
                except (ValueError, OSError):
                    backups.append({'backup_id': child.name, 'valid': False})
                    continue
                backups.append({
                    'backup_id': manifest['backup_id'],
                    'migration_id': manifest['migration_id'],
                    'created_at': manifest['created_at'],
                    'status': manifest['status'],
                    'valid': True,
                })

    return {
        'events': {
            'total': len(events),
            'assigned': assigned,
            'dangling_project': dangling_project,
            'explicitly_unassigned': unassigned,
            'unmigrated': unmigrated,
            'distinct_unmigrated_labels': len(unmigrated_labels),
        },
        'plans': plans,
        'history': history,
        'backups': backups,
    }


def propose_usage_migration(
    lib,
    *,
    rules: dict[str, Any] | None = None,
    rules_path: Path | str | None = None,
    out: Path | str | None = None,
    include_unassigned: bool = False,
) -> dict[str, Any]:
    """Dry-run proposal: cluster legacy labels and write a private review file in `.library/`."""
    if rules is not None and rules_path is not None:
        raise ValueError('Provide either rules or rules_path, not both.')
    _check_state_dir(lib)
    parsed_rules = _load_rules_file(Path(rules_path)) if rules_path is not None else _validate_rules(rules)

    events, _ = _read_usage_events_strict(lib)
    store = _load_projects_store_strict(lib)

    assigned_count = 0
    unassigned_count = 0
    unmigrated_count = 0
    buckets: dict[str, dict[str, Any]] = {}

    for event in events:
        state = _classify_event(event)
        if state == 'assigned':
            assigned_count += 1
            continue
        if state == 'unassigned':
            unassigned_count += 1
            if not include_unassigned:
                continue
        else:
            unmigrated_count += 1

        label, field, alt = _extract_event_label(event)
        bucket = buckets.setdefault(label, {
            'count': 0,
            'sample_ids': [],
            'fields': set(),
            'alternate_labels': set(),
        })
        bucket['count'] += 1
        ev_id = event.get('id')
        if isinstance(ev_id, str) and len(bucket['sample_ids']) < MAX_SAMPLE_IDS and ev_id not in bucket['sample_ids']:
            bucket['sample_ids'].append(ev_id)
        if field:
            bucket['fields'].add(field)
        if alt and len(bucket['alternate_labels']) < MAX_ALTERNATE_LABELS:
            bucket['alternate_labels'].add(alt)

    migration_id = uid('mig')
    stamp = now()
    target_events_total = sum(b['count'] for b in buckets.values())
    fingerprint = _target_events_fingerprint(events, include_unassigned=include_unassigned)
    mappings = _build_proposed_mappings(buckets, store, parsed_rules)
    summary = _summarize_mappings(mappings)

    plan_path = (
        _resolve_plan_path(lib, out, for_write=True, label='Output plan path')
        if out is not None
        else _resolve_plan_path(lib, migration_id, for_write=True, label='Output plan path')
    )
    rel_plan = plan_path.relative_to(lib.state).as_posix()
    md_name = (
        plan_path.name[:-len('-plan.json')] + '-review.md'
        if plan_path.name.lower().endswith('-plan.json')
        else plan_path.stem + '-review.md'
    )
    md_path = plan_path.with_name(md_name)
    md_st = _lstat_optional(md_path, label='Review Markdown path')
    if md_st is not None and (stat.S_ISLNK(md_st.st_mode) or not stat.S_ISREG(md_st.st_mode)):
        raise ValueError('Review Markdown path must be an ordinary regular file (not a directory or symbolic link).')
    if _lstat_optional(plan_path, label='Migration plan destination') is not None:
        raise ValueError(f'Migration plan destination already exists ({rel_plan}). Choose a new filename.')
    rel_md = md_path.relative_to(lib.state).as_posix()
    if md_st is not None:
        raise ValueError(f'Review Markdown destination already exists ({rel_md}). Choose a new filename.')

    quoted_rel_plan = shlex.quote(rel_plan)
    plan: dict[str, Any] = {
        'schema_version': PLAN_SCHEMA_VERSION,
        'migration_id': migration_id,
        'created_at': stamp,
        'status': 'proposed',
        'source_snapshot': {
            'usage_events_total': len(events),
            'already_assigned_events': assigned_count,
            'already_unassigned_events': unassigned_count,
            'unmigrated_events': unmigrated_count,
            'target_events': target_events_total,
            'target_labels': len(buckets),
            'include_unassigned': bool(include_unassigned),
            'unmigrated_events_sha256': fingerprint,
        },
        'review_instructions': (
            'Review and optionally edit mappings below. Each mapping must set action to "map" '
            '(with a valid target) or "unassigned" (with target set to null). Validate with '
            f'`library usage migrate-validate --plan {quoted_rel_plan} --json`, then apply explicitly with '
            f'`library usage migrate-apply --plan {quoted_rel_plan} --confirm --json`.'
        ),
        'review_markdown_path': rel_md,
        'summary': summary,
        'mappings': mappings,
    }

    # Validate our own generated proposal strictly before saving so we never emit an invalid plan.
    _validate_plan_document(plan, store=store, events=events)

    plan_bytes = (json.dumps(plan, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    if len(plan_bytes) > MAX_PLAN_BYTES:
        raise ValueError(
            f'Generated migration plan ({len(plan_bytes):,} bytes) exceeds the maximum allowed size '
            f'({MAX_PLAN_BYTES:,} bytes). Reduce distinct legacy labels or split the migration before proposing.'
        )
    md_bytes = _render_review_markdown(plan, rel_plan).encode('utf-8')

    _atomic_bytes_no_clobber(plan_path, plan_bytes, label='Migration plan destination')
    try:
        _atomic_bytes_no_clobber(md_path, md_bytes, label='Review Markdown destination')
    except Exception:
        try:
            _unlink_if_exists_durable(plan_path)
        except OSError:
            pass
        raise

    return {
        'dry_run': True,
        'mutated_library_state': False,
        'migration_id': migration_id,
        'plan_path': str(plan_path),
        'plan_relative_path': rel_plan,
        'plan_sha256': _sha256_bytes(plan_bytes),
        'review_markdown_path': str(md_path),
        'review_markdown_relative_path': rel_md,
        'source_snapshot': plan['source_snapshot'],
        'summary': summary,
        'mappings_count': len(mappings),
    }


def validate_usage_migration(lib, plan: str | Path) -> dict[str, Any]:
    """Validate a reviewed (and optionally hand-edited) plan file without mutating state."""
    plan_path = _resolve_plan_path(lib, plan, for_write=False, label='Migration plan')
    raw_bytes, parsed = _read_bounded_json_file(plan_path, max_bytes=MAX_PLAN_BYTES, label='Migration plan')
    plan_sha256 = _sha256_bytes(raw_bytes)

    events, _ = _read_usage_events_strict(lib)
    store = _load_projects_store_strict(lib)
    history = _read_history_strict(lib)
    active_receipt = _active_already_applied_receipt(history, plan_sha256, parsed, store, events)
    if active_receipt is not None:
        remaining = sum(1 for ev in events if _classify_event(ev) == 'unmigrated')
        return {
            'valid': True,
            'already_applied': True,
            'migration_id': active_receipt.get('migration_id'),
            'plan_path': str(plan_path),
            'plan_sha256': plan_sha256,
            'remaining_unmigrated_events': remaining,
            'receipt': active_receipt,
        }

    validated = _validate_plan_document(parsed, store=store, events=events)
    mapped = [m for m in validated['mappings'].values() if m['action'] == 'map']
    unassigned = [m for m in validated['mappings'].values() if m['action'] == 'unassigned']
    counts = validated['live_label_counts']
    return {
        'valid': True,
        'already_applied': False,
        'migration_id': validated['migration_id'],
        'plan_path': str(plan_path),
        'plan_sha256': plan_sha256,
        'target_events': validated['live_target_events'],
        'mapped_labels': len(mapped),
        'mapped_events': sum(counts.get(m['legacy_label'], 0) for m in mapped),
        'unassigned_labels': len(unassigned),
        'unassigned_events': sum(counts.get(m['legacy_label'], 0) for m in unassigned),
    }


def apply_usage_migration(
    lib,
    plan: str | Path,
    *,
    confirm: bool = False,
    confirmed_by: str = '',
    confirmation_note: str = '',
) -> dict[str, Any]:
    """Apply a reviewed and explicitly confirmed migration plan idempotently with automatic backup."""
    if confirm is not True:
        raise ValueError(
            'Migration requires explicit confirmation (--confirm) after reviewing the proposal file. '
            'No library records were modified.'
        )
    if not isinstance(confirmed_by, str):
        raise ValueError('confirmed_by must be text.')
    if not isinstance(confirmation_note, str):
        raise ValueError('confirmation_note must be text.')
    cleaned_by = _check_utf8_text(
        _clean_line(confirmed_by if confirmed_by != '' else 'user', 'confirmed_by', maximum=MAX_CONFIRMED_BY_CHARS, required=True),
        'confirmed_by',
    )
    cleaned_note = _check_utf8_text(
        _clean_line(confirmation_note, 'confirmation_note', maximum=MAX_NOTE_CHARS),
        'confirmation_note',
    )

    # Check state dir, writer.lock, and plan readability BEFORE opening writer(lib.state).
    plan_path = _resolve_plan_path(lib, plan, for_write=False, label='Migration plan')
    state_st = _lstat_optional(lib.state, label='Library state directory')
    if state_st is None or not stat.S_ISDIR(state_st.st_mode):
        raise ValueError('Migration plan does not exist or is not a readable regular file.')
    _read_bounded_json_file(plan_path, max_bytes=MAX_PLAN_BYTES, label='Migration plan')

    with writer(lib.state):
        _check_state_dir(lib)
        _recover_pending_migrations_locked(lib)
        plan_path = _resolve_plan_path(lib, plan, for_write=False, label='Migration plan')
        raw_bytes, parsed = _read_bounded_json_file(plan_path, max_bytes=MAX_PLAN_BYTES, label='Migration plan')
        plan_sha256 = _sha256_bytes(raw_bytes)
        rel_plan = plan_path.relative_to(lib.state).as_posix()

        events, usage_before_bytes = _read_usage_events_strict(lib)
        store = _load_projects_store_strict(lib)
        history = _read_history_strict(lib)

        # Layer 1 idempotency: exact replay of an already-applied confirmed plan (not rolled back).
        active_receipt = _active_already_applied_receipt(history, plan_sha256, parsed, store, events)
        if active_receipt is not None:
            remaining = sum(1 for ev in events if _classify_event(ev) == 'unmigrated')
            return {
                'applied': False,
                'already_applied': True,
                'no_op': True,
                'migration_id': active_receipt.get('migration_id'),
                'plan_path': str(plan_path),
                'plan_sha256': plan_sha256,
                'backup_id': active_receipt.get('backup_id'),
                'remaining_unmigrated_events': remaining,
                'receipt': active_receipt,
            }

        validated = _validate_plan_document(parsed, store=store, events=events)
        include_unassigned = validated['include_unassigned']

        if validated['live_target_events'] == 0:
            return {
                'applied': False,
                'already_applied': False,
                'no_op': True,
                'migration_id': validated['migration_id'],
                'plan_path': str(plan_path),
                'plan_sha256': plan_sha256,
                'reason': 'No unmigrated research-use events match this plan.',
            }

        # Flush any pending work-record governance events and staged dual-log activities before
        # snapshotting or mutating live files, keeping writer(lib.state) -> WorkRecordStore lock order.
        flushed_governance = _flush_all_pending_work_records_locked(lib, store)
        flushed_activities = _flush_all_pending_activities_locked(lib, force=False)
        if flushed_governance or flushed_activities:
            store = _load_projects_store_strict(lib)
            validated = _validate_plan_document(parsed, store=store, events=events)

        stamp = now()
        migration_id = validated['migration_id']

        # Build the complete updated projects store in memory first.
        # Only auto-reuse a pre-existing active Series or Project by casefolded title when strictly one
        # pre-existing active record matches that key; when multiple pre-existing active records collide
        # and the plan leaves series_id/project_id unset, create one new record and reuse it within this apply.
        new_store = copy.deepcopy(store)
        active_series_by_title = _unique_active_series_by_title(new_store)
        active_project_by_key = _unique_active_projects_by_key(new_store)

        created_series_ids: list[str] = []
        reused_series_ids: list[str] = []
        created_project_ids: list[str] = []
        reused_project_ids: list[str] = []
        work_record_init_projects: list[dict[str, Any]] = []
        resolved_label_targets: dict[str, dict[str, Any]] = {}

        # Only materialize series/projects for labels that actually have target events in usage.jsonl.
        live_labels = set(validated['live_label_counts'])
        for label in sorted(live_labels):
            spec = validated['mappings'][label]
            if spec['action'] == 'unassigned':
                resolved_label_targets[label] = {'action': 'unassigned', 'reason': spec['reason']}
                continue

            target = spec['target']
            parent_type = target['parent_type']
            series_id: str | None = target['series_id']
            course_id: str | None = target['course_id']
            project_id: str | None = target['project_id']

            if project_id is not None:
                if project_id not in reused_project_ids:
                    reused_project_ids.append(project_id)
                if series_id and series_id not in reused_series_ids:
                    reused_series_ids.append(series_id)
                resolved_label_targets[label] = {'action': 'map', 'project_id': project_id}
                continue

            if parent_type == 'series':
                if series_id is not None:
                    if series_id not in reused_series_ids:
                        reused_series_ids.append(series_id)
                else:
                    s_title = target['series_title']
                    existing_sid = active_series_by_title.get(s_title.casefold())
                    if existing_sid is not None:
                        series_id = existing_sid
                        if series_id not in created_series_ids and series_id not in reused_series_ids:
                            reused_series_ids.append(series_id)
                    else:
                        series_id = uid('series')
                        new_store['series'][series_id] = {
                            'id': series_id,
                            'title': s_title,
                            'description': '',
                            'work_record_enabled': False,
                            'archived': False,
                            'archived_at': None,
                            'created_at': stamp,
                            'updated_at': stamp,
                        }
                        active_series_by_title[s_title.casefold()] = series_id
                        created_series_ids.append(series_id)

            parent_ref = course_id if parent_type == 'course' else series_id if parent_type == 'series' else None
            p_title = target['project_title']
            proj_key = (parent_type, parent_ref, p_title.casefold())
            existing_pid = active_project_by_key.get(proj_key)
            if existing_pid is not None:
                project_id = existing_pid
                if project_id not in created_project_ids and project_id not in reused_project_ids:
                    reused_project_ids.append(project_id)
            else:
                record, decorated = _build_project_record_locked(
                    new_store,
                    title=p_title,
                    course_id=course_id if parent_type == 'course' else None,
                    series_id=series_id if parent_type == 'series' else None,
                )
                project_id = record['id']
                new_store['projects'][project_id] = record
                active_project_by_key[proj_key] = project_id
                created_project_ids.append(project_id)
                if decorated.get('work_record_enabled'):
                    work_record_init_projects.append(decorated)

            resolved_label_targets[label] = {'action': 'map', 'project_id': project_id}

        # Build the complete updated usage.jsonl event list in memory without losing any original field.
        new_events: list[dict[str, Any]] = []
        already_assigned = 0
        already_unassigned = 0
        migrated_to_project = 0
        marked_unassigned = 0

        for event in events:
            state = _classify_event(event)
            if state == 'assigned':
                already_assigned += 1
                new_events.append(copy.deepcopy(event))
                continue
            if state == 'unassigned' and not include_unassigned:
                already_unassigned += 1
                new_events.append(copy.deepcopy(event))
                continue

            label, label_field, _ = _extract_event_label(event)
            decision = resolved_label_targets[label]
            updated = copy.deepcopy(event)
            if decision['action'] == 'map':
                updated['project_id'] = decision['project_id']
                updated['project_migration'] = {
                    'status': 'assigned',
                    'migration_id': migration_id,
                    'plan_sha256': plan_sha256,
                    'migrated_at': stamp,
                    'original_label': label,
                    'original_label_field': label_field,
                }
                migrated_to_project += 1
            else:
                updated.pop('project_id', None)
                updated['project_migration'] = {
                    'status': 'unassigned',
                    'migration_id': migration_id,
                    'plan_sha256': plan_sha256,
                    'migrated_at': stamp,
                    'original_label': label,
                    'original_label_field': label_field,
                    'reason': decision['reason'],
                }
                marked_unassigned += 1
            new_events.append(updated)

        # Pre-write invariant assertions: zero dropped events, 100% coverage, 100% original label fidelity.
        if len(new_events) != len(events):
            raise RuntimeError('Internal migration invariant failed: event count changed.')
        for old_ev, new_ev in zip(events, new_events):
            if old_ev.get('project') != new_ev.get('project') or old_ev.get('destination') != new_ev.get('destination'):
                raise RuntimeError('Internal migration invariant failed: original legacy label was altered.')
            pid = new_ev.get('project_id')
            if isinstance(pid, str) and pid:
                if pid not in new_store['projects'] and _classify_event(old_ev) != 'assigned':
                    raise RuntimeError('Internal migration invariant failed: assigned project_id is missing.')
            else:
                mig = new_ev.get('project_migration')
                if not isinstance(mig, dict) or mig.get('status') != 'unassigned':
                    raise RuntimeError('Internal migration invariant failed: event left neither assigned nor unassigned.')

        # Create automatic verified pre-migration backup snapshot (no-clobber) BEFORE mutating live files.
        backup_id = uid('bak')
        backups_root = lib.state / MIGRATIONS_DIRNAME / BACKUPS_DIRNAME
        _mkdir_durable(backups_root, exist_ok=True, stop_at=lib.state)
        backup_dir = backups_root / backup_id
        _mkdir_durable(backup_dir, exist_ok=False, stop_at=lib.state)

        projects_path = lib.state / PROJECTS_STORE_FILENAME
        usage_path = lib.state / USAGE_FILENAME
        projects_before_bytes = _read_regular_bytes_nofollow(
            projects_path,
            label=PROJECTS_STORE_FILENAME,
            allow_missing=True,
        )

        files_before = {
            USAGE_FILENAME: _bytes_digest_info(usage_before_bytes),
            PROJECTS_STORE_FILENAME: _bytes_digest_info(projects_before_bytes),
        }
        if usage_before_bytes is not None:
            _atomic_bytes_no_clobber(backup_dir / USAGE_FILENAME, usage_before_bytes, label=f'Backup {USAGE_FILENAME}')
        if projects_before_bytes is not None:
            _atomic_bytes_no_clobber(
                backup_dir / PROJECTS_STORE_FILENAME,
                projects_before_bytes,
                label=f'Backup {PROJECTS_STORE_FILENAME}',
            )
        _atomic_bytes_no_clobber(backup_dir / 'confirmed-plan.json', raw_bytes, label='Backup confirmed-plan.json')

        # Pre-serialize target live payloads and stage full recovery metadata BEFORE mutating live files.
        projects_changed = bool(created_series_ids or created_project_ids)
        if projects_changed:
            new_store['schema_version'] = PROJECTS_SCHEMA_VERSION
            new_store['updated_at'] = stamp
            projects_after_bytes: bytes | None = (
                json.dumps(new_store, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
            ).encode('utf-8')
            projects_after_info = _bytes_digest_info(projects_after_bytes)
        else:
            projects_after_bytes = None
            projects_after_info = files_before[PROJECTS_STORE_FILENAME]
        usage_payload = ''.join(json.dumps(ev, ensure_ascii=False, allow_nan=False) + '\n' for ev in new_events).encode('utf-8')
        files_after = {
            USAGE_FILENAME: _bytes_digest_info(usage_payload),
            PROJECTS_STORE_FILENAME: projects_after_info,
        }
        active_stack = _active_apply_stack(history)
        prior_active_backup_id = active_stack[-1]['backup_id'] if active_stack else None
        _, _, applied_events_sha256 = _applied_events_fingerprint(new_events, plan_sha256)
        receipt = {
            'receipt_id': uid('receipt'),
            'action': 'apply',
            'migration_id': migration_id,
            'plan_relative_path': rel_plan,
            'plan_sha256': plan_sha256,
            'backup_id': backup_id,
            'prior_active_backup_id': prior_active_backup_id,
            'applied_events_sha256': applied_events_sha256,
            'confirmed': True,
            'confirmed_at': stamp,
            'confirmed_by': cleaned_by,
            'confirmation_note': cleaned_note,
            'created_series_ids': created_series_ids,
            'reused_series_ids': reused_series_ids,
            'created_project_ids': created_project_ids,
            'reused_project_ids': reused_project_ids,
            'counts': {
                'total_events': len(new_events),
                'already_assigned': already_assigned,
                'already_unassigned': already_unassigned,
                'migrated_to_project': migrated_to_project,
                'marked_unassigned': marked_unassigned,
                'created_series': len(created_series_ids),
                'created_projects': len(created_project_ids),
            },
            'files_before': files_before,
            'files_after': files_after,
        }
        manifest = {
            'schema_version': BACKUP_SCHEMA_VERSION,
            'backup_id': backup_id,
            'prior_active_backup_id': prior_active_backup_id,
            'migration_id': migration_id,
            'created_at': stamp,
            'status': 'applying',
            'plan_relative_path': rel_plan,
            'plan_sha256': plan_sha256,
            'files': files_before,
            'post_apply_files': files_after,
            'pending_receipt': receipt,
        }
        # Publish .pending-apply.json BEFORE writing the `applying` manifest so any crash between
        # the two writes is always observed and cleaned up on the very next writer operation without
        # leaving an untracked `applying` manifest behind.
        pending_apply_path = lib.state / MIGRATIONS_DIRNAME / PENDING_APPLY_FILENAME
        _atomic_json_fsync(
            pending_apply_path,
            {
                'schema_version': BACKUP_SCHEMA_VERSION,
                'backup_id': backup_id,
                'created_at': stamp,
            },
        )
        try:
            _atomic_json_fsync(backup_dir / 'manifest.json', manifest)
        except Exception:
            if _lstat_optional(backup_dir / 'manifest.json', label='Backup manifest') is None:
                try:
                    _unlink_if_exists_durable(pending_apply_path)
                except Exception:
                    pass
            raise

        # Initialize opening work-record governance entries for newly created projects that inherit
        # work_record_enabled=True (Course projects or enabled Series) BEFORE publishing projects.json,
        # strictly honoring writer(lib.state) -> WorkRecordStore lock order.
        projects_written = False
        try:
            if work_record_init_projects:
                from .work_record import Actor
                from .work_records import work_record_store
                wr_store = work_record_store(lib)
                for decorated_proj in work_record_init_projects:
                    wr_store.append(
                        decorated_proj['id'],
                        actor=Actor.user(),
                        entry_type='work_record_enabled',
                        category='record_event',
                        producer='reading_room',
                        summary='Enabled Project work record.',
                        details={
                            'enabled': True,
                            'source': decorated_proj.get('work_record_source', 'default'),
                        },
                    )
            if projects_changed:
                assert projects_after_bytes is not None
                _atomic_bytes(projects_path, projects_after_bytes)
                projects_written = True
            _atomic_bytes(usage_path, usage_payload)
        except Exception:
            # Best-effort immediate rollback of any live file whose on-disk state diverged
            # (including if directory fsync failed after os.replace succeeded).
            revert_ok = True
            if projects_changed:
                try:
                    if projects_written or not _digest_matches(
                        _file_digest_info(projects_path),
                        files_before[PROJECTS_STORE_FILENAME],
                    ):
                        _restore_file(projects_path, projects_before_bytes)
                except Exception:
                    revert_ok = False
            try:
                if not _digest_matches(_file_digest_info(usage_path), files_before[USAGE_FILENAME]):
                    _restore_file(usage_path, usage_before_bytes)
            except Exception:
                revert_ok = False
            try:
                if revert_ok:
                    manifest['status'] = 'failed_reverted'
                    manifest['post_apply_files'] = None
                    manifest.pop('pending_receipt', None)
                else:
                    manifest['status'] = 'failed_revert_error'
                _atomic_json_fsync(backup_dir / 'manifest.json', manifest)
                if revert_ok:
                    _unlink_if_exists_durable(pending_apply_path)
            except Exception:
                pass
            raise

        # Both live files are now durably committed at `files_after`; finalize history & manifest.
        # Any crash here is finalized cleanly on the next write/apply/rollback via `_recover_pending_migrations_locked`.
        _append_history_atomic(lib, receipt, dedup=True)
        manifest['status'] = 'applied'
        manifest.pop('pending_receipt', None)
        _atomic_json_fsync(backup_dir / 'manifest.json', manifest)
        _unlink_if_exists_durable(pending_apply_path)

        return {
            'applied': True,
            'already_applied': False,
            'no_op': False,
            'migration_id': migration_id,
            'plan_path': str(plan_path),
            'plan_sha256': plan_sha256,
            'backup_id': backup_id,
            'backup_path': str(backup_dir),
            'receipt': receipt,
        }


def rollback_usage_migration(
    lib,
    backup_id: str | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Verify backup integrity and restore pre-migration `usage.jsonl` and `projects.json`."""
    if backup_id is not None:
        backup_id = _validate_safe_id(backup_id, 'backup')

    # Reject symlinked .library / writer.lock and missing state/backup BEFORE acquiring writer(lib.state).
    _check_state_dir(lib)
    state_st = _lstat_optional(lib.state, label='Library state directory')
    if state_st is None or not stat.S_ISDIR(state_st.st_mode):
        if backup_id is not None:
            raise ValueError(f'Migration backup {backup_id!r} was not found.')
        raise ValueError('No active applied migration backup is available to roll back.')
    mig_dir = lib.state / MIGRATIONS_DIRNAME
    mig_st = _lstat_optional(mig_dir, label=f'Private directory {MIGRATIONS_DIRNAME!r}')
    if mig_st is not None and stat.S_ISLNK(mig_st.st_mode):
        raise ValueError(f'Private directory {MIGRATIONS_DIRNAME!r} cannot be a symbolic link.')
    if mig_st is None or not stat.S_ISDIR(mig_st.st_mode):
        if backup_id is not None:
            raise ValueError(f'Migration backup {backup_id!r} was not found.')
        raise ValueError('No active applied migration backup is available to roll back.')
    if backup_id is not None:
        rel_precheck = Path(MIGRATIONS_DIRNAME) / BACKUPS_DIRNAME / backup_id
        precheck_dir = _check_no_symlinks_under(lib.state, rel_precheck, 'Migration backup')
        precheck_st = _lstat_optional(precheck_dir, label=f'Migration backup {backup_id}')
        if precheck_st is None or not stat.S_ISDIR(precheck_st.st_mode):
            raise ValueError(f'Migration backup {backup_id!r} was not found.')
    else:
        history_st = _lstat_optional(mig_dir / HISTORY_FILENAME, label='Migration history')
        if history_st is not None and stat.S_ISLNK(history_st.st_mode):
            raise ValueError('Migration history cannot be a symbolic link.')
        pending_apply_st = _lstat_optional(mig_dir / PENDING_APPLY_FILENAME, label='Pending migration apply state')
        if pending_apply_st is not None and stat.S_ISLNK(pending_apply_st.st_mode):
            raise ValueError('Pending migration apply state cannot be a symbolic link.')
        pending_rb_st = _lstat_optional(mig_dir / PENDING_ROLLBACK_FILENAME, label='Pending migration rollback state')
        if pending_rb_st is not None and stat.S_ISLNK(pending_rb_st.st_mode):
            raise ValueError('Pending migration rollback state cannot be a symbolic link.')
        backups_st = _lstat_optional(mig_dir / BACKUPS_DIRNAME, label='Migration backups directory')
        if backups_st is not None and stat.S_ISLNK(backups_st.st_mode):
            raise ValueError('Migration backups directory cannot be a symbolic link.')
        has_history = history_st is not None
        has_pending_apply = pending_apply_st is not None
        has_pending_rb = pending_rb_st is not None
        has_backups_dir = backups_st is not None and stat.S_ISDIR(backups_st.st_mode)
        if not has_history and not has_pending_apply and not has_pending_rb and not has_backups_dir:
            raise ValueError('No active applied migration backup is available to roll back.')

    with writer(lib.state):
        _check_state_dir(lib)
        _recover_pending_migrations_locked(
            lib,
            allow_diverged_backup_id=backup_id if force else None,
        )
        history = _read_history_strict(lib)
        usage_path = lib.state / USAGE_FILENAME
        projects_path = lib.state / PROJECTS_STORE_FILENAME

        chosen_id = backup_id
        if chosen_id is None:
            active_stack = _active_apply_stack(history)
            if not active_stack:
                if history and history[-1].get('action') == 'rollback':
                    last_rb = history[-1]
                    last_rb_id = last_rb['backup_id']
                    _, last_manifest, _ = _load_and_verify_backup(lib, last_rb_id)
                    current_state = {
                        USAGE_FILENAME: _file_digest_info(usage_path),
                        PROJECTS_STORE_FILENAME: _file_digest_info(projects_path),
                    }
                    last_files = last_rb.get('restored_files') if isinstance(last_rb.get('restored_files'), dict) else last_manifest['files']
                    if all(
                        name in last_files and _digest_matches(current_state[name], last_files[name])
                        for name in (USAGE_FILENAME, PROJECTS_STORE_FILENAME)
                    ):
                        return {
                            'rolled_back': False,
                            'already_rolled_back': True,
                            'no_op': True,
                            'backup_id': last_rb_id,
                            'migration_id': last_manifest.get('migration_id'),
                            'receipt': last_rb,
                        }
                raise ValueError('No active applied migration backup is available to roll back.')
            chosen_id = active_stack[-1]['backup_id']

        backup_dir, manifest, backup_payloads = _load_and_verify_backup(lib, chosen_id)
        files_spec = manifest['files']

        current_state = {
            USAGE_FILENAME: _file_digest_info(usage_path),
            PROJECTS_STORE_FILENAME: _file_digest_info(projects_path),
        }

        # Read-only idempotent rollback check BEFORE flushing or mutating anything:
        # for an explicit backup_id, require live files to match the backup (or prior restored_files)
        # AND the latest action for `chosen_id` to be a rollback with NO newer 'apply' after it in history.
        latest_idx_for_backup = next(
            (i for i in range(len(history) - 1, -1, -1) if history[i].get('backup_id') == chosen_id),
            None,
        )
        latest_rb_files = (
            history[latest_idx_for_backup].get('restored_files')
            if (
                latest_idx_for_backup is not None
                and history[latest_idx_for_backup].get('action') == 'rollback'
                and isinstance(history[latest_idx_for_backup].get('restored_files'), dict)
            )
            else None
        )
        already_matches_backup = all(
            _digest_matches(current_state[name], files_spec[name])
            for name in (USAGE_FILENAME, PROJECTS_STORE_FILENAME)
        ) or (
            latest_rb_files is not None
            and all(
                name in latest_rb_files and _digest_matches(current_state[name], latest_rb_files[name])
                for name in (USAGE_FILENAME, PROJECTS_STORE_FILENAME)
            )
        )
        if (
            already_matches_backup
            and latest_idx_for_backup is not None
            and history[latest_idx_for_backup].get('action') == 'rollback'
            and not any(entry.get('action') == 'apply' for entry in history[latest_idx_for_backup + 1:])
        ):
            return {
                'rolled_back': False,
                'already_rolled_back': True,
                'no_op': True,
                'backup_id': chosen_id,
                'migration_id': manifest.get('migration_id'),
                'receipt': history[latest_idx_for_backup],
            }

        # Reject incomplete backups BEFORE flushing any pending work-record governance events.
        post_apply = manifest.get('post_apply_files')
        if not force:
            if manifest.get('status') != 'applied' or post_apply is None:
                raise ValueError(
                    f"Backup {chosen_id!r} does not record a completed post-apply snapshot (status={manifest.get('status')!r}). "
                    'Pass --force to restore this backup anyway.'
                )

        # Flush any staged work-record governance events and pending dual-log activities on live
        # projects.json / usage.jsonl before checking divergence or overwriting live files so audit
        # entries are never silently lost.
        try:
            live_store = _load_projects_store_strict(lib)
        except (ValueError, OSError):
            if not force:
                raise
            live_store = None
        flushed_governance = bool(
            live_store is not None and _flush_all_pending_work_records_locked(lib, live_store, force=force)
        )
        flushed_activities = _flush_all_pending_activities_locked(lib, force=force)
        if flushed_governance or flushed_activities:
            current_state = {
                USAGE_FILENAME: _file_digest_info(usage_path),
                PROJECTS_STORE_FILENAME: _file_digest_info(projects_path),
            }
            try:
                live_store = _load_projects_store_strict(lib)
            except (ValueError, OSError):
                if not force:
                    raise
                live_store = None

        # Guard against silently discarding post-migration edits or orphaning subsequent work-record
        # entries on migration-created projects unless --force was requested.
        if not force:
            assert post_apply is not None
            diverged = [
                name
                for name in (USAGE_FILENAME, PROJECTS_STORE_FILENAME)
                if not _digest_matches(current_state[name], post_apply[name])
            ]
            if diverged:
                raise ValueError(
                    f"Library file(s) changed after migration ({', '.join(diverged)}). "
                    'Pass --force to restore the backup snapshot anyway (post-migration edits would be reverted).'
                )
            if live_store is not None:
                backup_project_ids: set[str] = set()
                if backup_payloads[PROJECTS_STORE_FILENAME] is not None:
                    backup_store_raw = json.loads(
                        backup_payloads[PROJECTS_STORE_FILENAME].decode('utf-8'),
                        parse_constant=_reject_json_constant,
                    )
                    if isinstance(backup_store_raw, dict) and isinstance(backup_store_raw.get('projects'), dict):
                        backup_project_ids = set(backup_store_raw['projects'].keys())
                removed_project_ids = sorted(set(live_store['projects'].keys()) - backup_project_ids)
                if removed_project_ids:
                    from .work_records import work_record_store
                    wr_store = work_record_store(lib)
                    orphaned = [
                        pid
                        for pid in removed_project_ids
                        if _project_has_subsequent_work_record_locked(lib, pid, wr_store)
                    ]
                    if orphaned:
                        raise ValueError(
                            f"Project(s) created by migration ({', '.join(orphaned)}) have subsequent "
                            'work-record activity that would be orphaned by rollback. '
                            'Pass --force to restore the backup snapshot anyway.'
                        )

        # Preserve monotonic work_record_generation across rollbacks and later restores using both live
        # project generations and the durable monotonic floor so a confirmed deletion can never be undone
        # or resurrected on retry even after a project is removed by an earlier rollback and later restored.
        live_generations = _extract_project_work_record_generations(live_store)
        effective_generations = record_work_record_generation_floors_locked(
            lib,
            live_generations,
            create_dir=True,
        )
        restored_projects_bytes, preserved_generations = _apply_preserved_generations_to_projects_bytes(
            backup_payloads[PROJECTS_STORE_FILENAME],
            effective_generations,
        )

        # Save live bytes in memory via O_NOFOLLOW and stage crash-recovery marker before mutating live files.
        live_before = {
            USAGE_FILENAME: _read_regular_bytes_nofollow(usage_path, label=USAGE_FILENAME, allow_missing=True),
            PROJECTS_STORE_FILENAME: _read_regular_bytes_nofollow(
                projects_path,
                label=PROJECTS_STORE_FILENAME,
                allow_missing=True,
            ),
        }
        live_before_files = {
            USAGE_FILENAME: _bytes_digest_info(live_before[USAGE_FILENAME]),
            PROJECTS_STORE_FILENAME: _bytes_digest_info(live_before[PROJECTS_STORE_FILENAME]),
        }
        expected_restored_files = {
            USAGE_FILENAME: _bytes_digest_info(backup_payloads[USAGE_FILENAME]),
            PROJECTS_STORE_FILENAME: _bytes_digest_info(restored_projects_bytes),
        }

        stamp = now()
        receipt = {
            'receipt_id': uid('receipt'),
            'action': 'rollback',
            'migration_id': manifest.get('migration_id'),
            'backup_id': chosen_id,
            'prior_active_backup_id': manifest.get('prior_active_backup_id'),
            'plan_sha256': manifest.get('plan_sha256'),
            'rolled_back_at': stamp,
            'forced': bool(force),
            'restored_files': expected_restored_files,
        }
        pending_rb_path = lib.state / MIGRATIONS_DIRNAME / PENDING_ROLLBACK_FILENAME
        pending_rb_doc: dict[str, Any] = {
            'schema_version': BACKUP_SCHEMA_VERSION,
            'backup_id': chosen_id,
            'created_at': stamp,
            'expected_restored_files': expected_restored_files,
            'live_before_files': live_before_files,
            'pending_receipt': receipt,
        }
        if preserved_generations:
            pending_rb_doc['preserved_work_record_generations'] = preserved_generations
        _atomic_json_fsync(pending_rb_path, pending_rb_doc)

        projects_restored = False
        try:
            _restore_file(projects_path, restored_projects_bytes)
            projects_restored = True
            _restore_file(usage_path, backup_payloads[USAGE_FILENAME])
        except Exception:
            revert_ok = True
            if projects_restored:
                try:
                    _restore_file(projects_path, live_before[PROJECTS_STORE_FILENAME])
                except Exception:
                    revert_ok = False
                # Only restore usage_path if its state actually diverged (e.g. unlink succeeded before dir fsync).
                try:
                    if not _digest_matches(_file_digest_info(usage_path), live_before_files[USAGE_FILENAME]):
                        _restore_file(usage_path, live_before[USAGE_FILENAME])
                except Exception:
                    revert_ok = False
            else:
                # projects_path failed before usage_path was touched; never rewrite usage_path!
                try:
                    if not _digest_matches(_file_digest_info(projects_path), live_before_files[PROJECTS_STORE_FILENAME]):
                        _restore_file(projects_path, live_before[PROJECTS_STORE_FILENAME])
                except Exception:
                    revert_ok = False
            if revert_ok:
                try:
                    _unlink_if_exists_durable(pending_rb_path)
                except Exception:
                    pass
            raise

        # Both live files are now durably restored; append history atomically and remove pending marker.
        # Any crash here is finalized cleanly on the next apply or rollback via `_recover_pending_migrations_locked`.
        _append_history_atomic(lib, receipt, dedup=True)
        _unlink_if_exists_durable(pending_rb_path)
        if manifest.get('status') in ('applying', 'failed_revert_error'):
            manifest['status'] = 'failed_reverted'
            manifest['post_apply_files'] = None
            manifest.pop('pending_receipt', None)
            _atomic_json_fsync(backup_dir / 'manifest.json', manifest)
            _unlink_if_exists_durable(lib.state / MIGRATIONS_DIRNAME / PENDING_APPLY_FILENAME)

        return {
            'rolled_back': True,
            'already_rolled_back': False,
            'no_op': False,
            'backup_id': chosen_id,
            'migration_id': manifest.get('migration_id'),
            'forced': bool(force),
            'receipt': receipt,
        }
