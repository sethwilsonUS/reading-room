"""Durable per-source AI processing permissions and external-provider guards.

Every source carries an AI processing permission governing whether extracted
text may ever be sent to an external AI provider. Permissions live in private
library state alongside durable curation and survive index rebuilds, storage
compaction, and migrations. Changing a permission to be less restrictive
requires explicit confirmation and never automatically starts paid work.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import copy
import errno
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import stat
import threading
from urllib.parse import urlsplit

from .storage import append_jsonl, atomic_json, fsync_dir, fsync_file, now, uid, writer

LOG = logging.getLogger(__name__)

SCHEMA_VERSION = 1
LOCAL_ONLY = 'local_only'
EXTERNAL_ALLOWED = 'external_allowed'
PERMISSIONS = (LOCAL_ONLY, EXTERNAL_ALLOWED)

PERMISSION_ALIASES = {
    'local_only': LOCAL_ONLY,
    'local-only': LOCAL_ONLY,
    'external_allowed': EXTERNAL_ALLOWED,
    'external-allowed': EXTERNAL_ALLOWED,
}

ORIGINS = (
    'institutional_license',
    'publisher_terms',
    'user_choice',
    'intake_default',
)
EDITABLE_ORIGINS = (
    'institutional_license',
    'publisher_terms',
    'user_choice',
)

PERMISSION_LABELS = {
    LOCAL_ONLY: 'Local only',
    EXTERNAL_ALLOWED: 'External AI allowed',
}

ORIGIN_LABELS = {
    'institutional_license': 'Institutional or library license',
    'publisher_terms': 'Publisher or platform terms',
    'user_choice': 'User choice',
    'intake_default': 'Default on intake',
    'default': 'Library default (unrestricted source)',
}

DEFAULT_UNRESTRICTED_REASON = (
    'No source-specific restriction recorded. External AI still requires '
    'separate feature authorization and accepted spending limits.'
)
LICENSED_LIBRARY_DEFAULT_REASON = (
    'Precautionary local-only default triggered by licensed-library acquisition '
    'metadata; license terms have not been verified for external AI processing.'
)
DEFAULT_LOCAL_ONLY_REASON = 'Marked local-only to keep extracted text off external AI providers.'
DEFAULT_EXTERNAL_ALLOWED_REASON = 'Confirmed eligible for separately authorized external AI processing.'
PDF_UNRECORDED_DEFAULT_REASON = (
    'PDF source has no recorded AI processing permission; kept local-only until explicitly set.'
)

MAX_REASON_LENGTH = 1000

LICENSED_LIBRARY_PROVIDERS = frozenset({
    'library',
    'libraries',
    'institutional_library',
    'academic_library',
    'university_library',
    'college_library',
    'library_eresource',
    'library_license',
    'interlibrary_loan',
    'ill',
    'illiad',
    'course_reserve',
    'course_reading',
    'course_readings',
    'course_packet',
    'canvas',
    'library_database',
    'proquest',
    'ebook_central',
    'ebsco',
    'ebscohost',
    'jstor',
    'hathitrust',
    'overdrive',
    'libby',
    'atla',
    'project_muse',
    'muse',
    'worldcat',
    'oclc',
    'exlibris',
    'alma',
    'primo',
    'smu',
    'smu_libraries',
    'smu_library',
    'smu_bridwell',
    'smu_perkins',
    'smu_ill',
    'smu_canvas',
    'bridwell',
    'bridwell_library',
    'perkins',
})

_LICENSED_PROVIDER_TOKENS = frozenset({
    'library',
    'libraries',
    'institutional',
    'eresource',
    'interlibrary',
    'ill',
    'illiad',
    'reserve',
    'canvas',
    'proquest',
    'ebsco',
    'ebscohost',
    'jstor',
    'hathitrust',
    'overdrive',
    'libby',
    'atla',
    'muse',
    'worldcat',
    'oclc',
    'exlibris',
    'alma',
    'primo',
    'smu',
    'bridwell',
    'perkins',
})

_LICENSED_TEXT_PATTERN = re.compile(
    r'\b(?:'
    r'licensed\s+library|'
    r'library\s+e[\s-]?resources?|'
    r'library\s+licen[cs]es?|'
    r'institutional\s+licen[cs]es?|'
    r'university\s+librar(?:y|ies)|'
    r'academic\s+librar(?:y|ies)|'
    r'college\s+librar(?:y|ies)|'
    r'seminary\s+librar(?:y|ies)|'
    r'public\s+librar(?:y|ies)|'
    r'interlibrary\s+loans?|'
    r'illiad|'
    r'course\s+reserves?|'
    r'course\s+readings?|'
    r'course\s+packets?|'
    r'ebook\s+central|'
    r'proquest|'
    r'ebsco(?:host)?|'
    r'jstor|'
    r'hathitrust|'
    r'project\s+muse|'
    r'atla|'
    r'worldcat|'
    r'ex\s*libris|'
    r'smu|'
    r'southern\s+methodist\s+university|'
    r'bridwell|'
    r'perkins\s+school\s+of\s+theology|'
    r'ezproxy|'
    r'libproxy'
    r')\b',
    re.IGNORECASE,
)

_LICENSED_URL_DOMAINS = (
    'proquest.com',
    'ebsco.com',
    'ebscohost.com',
    'jstor.org',
    'hathitrust.org',
    'overdrive.com',
    'libbyapp.com',
    'smu.edu',
    'oclc.org',
    'muse.jhu.edu',
    'atla.com',
    'exlibrisgroup.com',
    'instructure.com',
)


class ExternalAIProhibitedError(ValueError):
    """Raised when an operation tries to send a local-only source to an external AI provider."""


class PermissionConfirmationRequiredError(ValueError):
    """Raised when changing to a less restrictive AI permission without explicit confirmation."""


class PermissionRequiredError(ValueError):
    """Raised when a new PDF intake lacks an explicit or inferred AI processing permission."""


class PermissionConflictError(ValueError):
    """Raised when an edit references an outdated AI processing permission version."""


_MISSING = object()
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)
_ACTIVE_DISPATCH_LOCKS = threading.local()
_ACTIVE_WRITE_LOCKS = threading.local()


def _store_path(state):
    return Path(state) / 'ai-permissions.json'


def _history_path(state):
    return Path(state) / 'ai-permissions-history.jsonl'


def _dispatch_locks_dir(state):
    return Path(state) / 'permission-locks'


def unavailable_permission(
    reason: str = (
        'AI processing permission state could not be read or verified. '
        'External AI processing is blocked until the permission store is repaired.'
    ),
) -> dict:
    """Explicit fail-closed permission state when durable permission data is unreadable."""
    return {
        'permission': LOCAL_ONLY,
        'permission_label': 'Local only (unavailable)',
        'is_local_only': True,
        'allows_external_ai': False,
        'unavailable': True,
        'reason': reason,
        'origin': 'unavailable',
        'origin_label': 'Unavailable permission state',
        'recorded': False,
        'inferred_licensed_default': False,
        'inferred_pdf_default': False,
        'version': 0,
        'confirmed_less_restrictive': False,
        'created_at': None,
        'updated_at': None,
    }


def _empty_store():
    return {'schema_version': SCHEMA_VERSION, 'works': {}, 'acquisitions': {}}


_SAFE_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$')


def _is_safe_id(value) -> bool:
    return isinstance(value, str) and bool(_SAFE_ID_RE.fullmatch(value)) and '..' not in value


def _require_safe_id(value, label: str) -> str:
    if not _is_safe_id(value):
        raise ValueError(f'Invalid {label}.')
    return value


def _reject_json_constant(token: str) -> None:
    raise ValueError(f'Unsupported JSON constant {token!r}.')


_UNSUPPORTED_FSYNC_ERRNOS = frozenset({
    errno.EINVAL,
    getattr(errno, 'EOPNOTSUPP', errno.EINVAL),
    getattr(errno, 'ENOTSUP', errno.EINVAL),
})


def _safe_error_detail(exc: BaseException) -> str:
    """Format an error detail without leaking host filesystem paths from OSError."""
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return str(exc) or type(exc).__name__


def _str_list(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _assert_not_symlink(
    path: Path,
    label: str,
    *,
    require_regular: bool = False,
    require_dir: bool = False,
) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if require_dir:
            cur = path
            while True:
                parent = cur.parent
                if parent == cur:
                    return
                try:
                    pst = os.lstat(parent)
                except FileNotFoundError:
                    cur = parent
                    continue
                except OSError as exc:
                    raise ValueError(f'{label} parent could not be inspected: {_safe_error_detail(exc)}') from None
                if stat.S_ISLNK(pst.st_mode):
                    raise ValueError(f'{label} cannot be created inside a symbolic link.')
                if not stat.S_ISDIR(pst.st_mode):
                    raise ValueError(f'{label} parent must be a directory.')
                return
        return
    except OSError as exc:
        raise ValueError(f'{label} could not be inspected: {_safe_error_detail(exc)}') from None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'{label} cannot be a symbolic link.')
    if require_dir and not stat.S_ISDIR(st.st_mode):
        raise ValueError(f'{label} must be a directory.')
    if require_regular and not stat.S_ISREG(st.st_mode):
        raise ValueError(f'{label} must be a regular file.')


def _assert_ordinary_state(state) -> None:
    state_path = Path(state)
    _assert_not_symlink(state_path, 'Library state directory', require_dir=True)
    _assert_not_symlink(state_path / 'writer.lock', 'Library writer lock', require_regular=True)
    _assert_not_symlink(_dispatch_locks_dir(state_path), 'AI permission dispatch lock directory', require_dir=True)
    _assert_not_symlink(_store_path(state_path), 'AI processing permission store', require_regular=True)
    _assert_not_symlink(_history_path(state_path), 'AI processing permission history log', require_regular=True)


def _active_dispatch_held() -> dict[tuple[str, str], int]:
    held = getattr(_ACTIVE_DISPATCH_LOCKS, 'held', None)
    if held is None:
        held = {}
        _ACTIVE_DISPATCH_LOCKS.held = held
    return held


def _open_work_dispatch_lock(state_path: Path, work_id: str) -> int:
    _require_safe_id(work_id, 'book identifier')
    _assert_not_symlink(state_path, 'Library state directory', require_dir=True)
    locks_dir = _dispatch_locks_dir(state_path)
    _assert_not_symlink(locks_dir, 'AI permission dispatch lock directory', require_dir=True)
    state_path.mkdir(parents=True, exist_ok=True)
    locks_dir.mkdir(mode=0o700, exist_ok=True)
    _assert_not_symlink(locks_dir, 'AI permission dispatch lock directory', require_dir=True)
    lock_path = locks_dir / f'{work_id}.lock'
    _assert_not_symlink(lock_path, 'AI permission dispatch lock', require_regular=True)
    flags = os.O_CREAT | os.O_RDWR | os.O_APPEND | _NOFOLLOW
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, 'EMLINK', errno.ELOOP)):
            raise ValueError('AI permission dispatch lock cannot be a symbolic link.') from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('AI permission dispatch lock must be a regular file.')
    except Exception:
        os.close(fd)
        raise
    return fd


def _resolve_dispatch_work_ids(
    state,
    *,
    work_ids=None,
    file_ids=None,
    operation: str = 'external AI processing',
) -> list[str]:
    if not work_ids and not file_ids:
        return []
    targets: set[str] = set()
    if work_ids:
        for wid in work_ids:
            if not _is_safe_id(wid):
                raise ExternalAIProhibitedError(
                    f'Cannot verify AI processing permission for {operation} with an invalid work identifier.'
                )
            targets.add(wid)
    if file_ids:
        try:
            raw_catalog = _read_json_nofollow(Path(state) / 'catalog.json', _MISSING, label='Library catalog')
        except (OSError, ValueError) as exc:
            raise ExternalAIProhibitedError(
                f'Cannot verify AI processing permission for {operation} because catalog state could not be read: {_safe_error_detail(exc)}'
            ) from None
        if raw_catalog is _MISSING:
            raise ExternalAIProhibitedError(
                f'Cannot verify AI processing permission for {operation} because catalog state is unavailable.'
            )
        if not isinstance(raw_catalog, dict) or not isinstance(raw_catalog.get('files'), dict):
            raise ExternalAIProhibitedError(
                f'Cannot verify AI processing permission for {operation} because catalog file records are unavailable.'
            )
        files_map = raw_catalog['files']
        for fid in file_ids:
            if not isinstance(fid, str) or not fid.strip():
                raise ExternalAIProhibitedError(
                    f'Cannot verify AI processing permission for {operation} with an invalid source file identifier.'
                )
            record = files_map.get(fid)
            work_id = record.get('work_id') if isinstance(record, dict) else None
            if not _is_safe_id(work_id):
                raise ExternalAIProhibitedError(
                    f'Cannot verify AI processing permission for unknown source file {fid!r}; refusing {operation}.'
                )
            targets.add(work_id)
    return sorted(targets)


@contextmanager
def external_ai_dispatch_guard(
    state,
    *,
    work_ids=None,
    file_ids=None,
    operation: str = 'external AI processing',
):
    """Hold per-work shared dispatch locks across final permission verification and provider call.

    Lock hierarchy: permission-locks/<work_id>.lock (sorted order) ALWAYS before writer(state).
    Provider dispatch holds only LOCK_SH on the targeted work(s), never writer(state), across
    network I/O so unrelated library writes proceed unblocked while restricting permission writes
    for these works cannot commit between the final permission check and request start.
    """
    target_wids = _resolve_dispatch_work_ids(state, work_ids=work_ids, file_ids=file_ids, operation=operation)
    if not target_wids:
        yield []
        return
    state_path = Path(state)
    resolved_state = str(state_path.resolve())
    held = _active_dispatch_held()
    acquired: list[tuple[str, int]] = []
    try:
        for wid in target_wids:
            try:
                fd = _open_work_dispatch_lock(state_path, wid)
            except (OSError, ValueError) as exc:
                raise ExternalAIProhibitedError(
                    f'Cannot coordinate AI processing permission for {operation}: {_safe_error_detail(exc)}'
                ) from None
            try:
                fcntl.flock(fd, fcntl.LOCK_SH)
            except BaseException:
                os.close(fd)
                raise
            acquired.append((wid, fd))
            key = (resolved_state, wid)
            held[key] = held.get(key, 0) + 1
        yield target_wids
    finally:
        for wid, fd in reversed(acquired):
            key = (resolved_state, wid)
            remaining = held.get(key, 1) - 1
            if remaining <= 0:
                held.pop(key, None)
            else:
                held[key] = remaining
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _active_write_held() -> dict[tuple[str, str], int]:
    held = getattr(_ACTIVE_WRITE_LOCKS, 'held', None)
    if held is None:
        held = {}
        _ACTIVE_WRITE_LOCKS.held = held
    return held


def held_permission_write_locks(state) -> set[str]:
    """Return work IDs for which the current thread holds permission_write_guard."""
    resolved_state = str(Path(state).resolve())
    held = _active_write_held()
    return {wid for (st, wid), count in held.items() if st == resolved_state and count > 0}


def _assert_write_locks_held(state, work_ids) -> None:
    required = sorted({wid for wid in (work_ids or []) if _is_safe_id(wid)})
    if not required:
        return
    held = held_permission_write_locks(state)
    missing = [wid for wid in required if wid not in held]
    if missing:
        raise RuntimeError(
            'Restrictive AI permission write attempted without holding permission_write_guard '
            f'for work(s): {", ".join(missing)}.'
        )


def probe_work_dispatch_lock(state, work_id: str) -> Exception | None:
    """Return None if work_id's dispatch lock can be opened, else the OSError/ValueError."""
    if not _is_safe_id(work_id):
        return ValueError('Invalid work identifier for AI permission dispatch lock.')
    try:
        fd = _open_work_dispatch_lock(Path(state), work_id)
    except (OSError, ValueError) as exc:
        return exc
    os.close(fd)
    return None


@contextmanager
def permission_write_guard(state, work_ids):
    """Acquire exclusive per-work dispatch locks BEFORE writer(state) on restricting writes."""
    target_wids = sorted({wid for wid in (work_ids or []) if _is_safe_id(wid)})
    if not target_wids:
        yield
        return
    state_path = Path(state)
    resolved_state = str(state_path.resolve())
    dispatch_held = _active_dispatch_held()
    write_held = _active_write_held()
    acquired: list[tuple[str, int | None]] = []
    try:
        for wid in target_wids:
            key = (resolved_state, wid)
            # Avoid self-deadlock when the exact same thread already holds an exclusive
            # write lock on wid or is inside an active provider call callback on wid.
            if write_held.get(key, 0) > 0 or dispatch_held.get(key, 0) > 0:
                write_held[key] = write_held.get(key, 0) + 1
                acquired.append((wid, None))
                continue
            fd = _open_work_dispatch_lock(state_path, wid)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except BaseException:
                os.close(fd)
                raise
            write_held[key] = write_held.get(key, 0) + 1
            acquired.append((wid, fd))
        yield
    finally:
        for wid, fd in reversed(acquired):
            key = (resolved_state, wid)
            remaining = write_held.get(key, 1) - 1
            if remaining <= 0:
                write_held.pop(key, None)
            else:
                write_held[key] = remaining
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)


def _fsync_dir(directory: Path) -> None:
    """Flush directory entry changes to stable storage, propagating real I/O errors."""
    flags = os.O_RDONLY | _NOFOLLOW | getattr(os, 'O_DIRECTORY', 0)
    fd = os.open(directory, flags)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in _UNSUPPORTED_FSYNC_ERRNOS:
                raise
    finally:
        os.close(fd)


def _read_text_nofollow(path: Path, *, label: str) -> str | object:
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
    except FileNotFoundError:
        return _MISSING
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f'{label} cannot be a symbolic link.') from None
        if exc.errno == errno.ENXIO:
            raise ValueError(f'{label} must be a regular file.') from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'{label} must be a regular file.')
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b''.join(chunks).decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError(f'{label} must be valid UTF-8.') from None
    finally:
        os.close(fd)


def _read_json_nofollow(path: Path, default=_MISSING, *, label: str = 'JSON record'):
    raw_text = _read_text_nofollow(Path(path), label=label)
    if raw_text is _MISSING:
        return default
    try:
        return json.loads(raw_text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError):
        raise ValueError(f'{label} contains invalid JSON.') from None


def _iter_json_dir(directory: Path, *, label: str = 'Library state directory') -> list[Path]:
    """Enumerate *.json files via os.scandir after lstat so symlinks/non-dirs fail closed."""
    try:
        st = os.lstat(directory)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ValueError(f'{label} could not be inspected: {_safe_error_detail(exc)}') from None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'{label} cannot be a symbolic link.')
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f'{label} must be a directory.')
    try:
        with os.scandir(directory) as entries:
            names = sorted(
                entry.name
                for entry in entries
                if entry.name.endswith('.json') and not entry.name.startswith('.')
            )
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ValueError(f'{label} could not be read: {_safe_error_detail(exc)}') from None
    return [directory / name for name in names]


def _validate_stored_record(entry, *, section: str, key: str) -> dict:
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f'AI processing permission store {section} contains an invalid key.')
    if not isinstance(entry, dict):
        raise ValueError(f'AI processing permission store {section}[{key!r}] must be a JSON object.')
    if 'permission' not in entry:
        raise ValueError(f'AI processing permission store {section}[{key!r}] is missing a permission value.')
    normalized_permission = normalize_permission(entry['permission'])
    if 'origin' in entry and entry['origin'] is not None and not isinstance(entry['origin'], str):
        raise ValueError(f'AI processing permission store {section}[{key!r}] has an invalid origin.')
    if 'reason' in entry and entry['reason'] is not None and not isinstance(entry['reason'], str):
        raise ValueError(f'AI processing permission store {section}[{key!r}] has an invalid reason.')
    for ts_key in ('created_at', 'updated_at', 'confirmed_at'):
        if ts_key in entry and entry[ts_key] is not None and not isinstance(entry[ts_key], str):
            raise ValueError(f'AI processing permission store {section}[{key!r}] has an invalid {ts_key}.')
    if 'inferred_licensed_default' in entry and type(entry['inferred_licensed_default']) is not bool:
        raise ValueError(f'AI processing permission store {section}[{key!r}] has an invalid inferred_licensed_default.')
    if 'version' in entry:
        ver = entry['version']
        if type(ver) is not int or ver < 0:
            raise ValueError(f'AI processing permission store {section}[{key!r}] has an invalid version.')
    if 'covered_acquisition_ids' in entry:
        covered = entry['covered_acquisition_ids']
        if not isinstance(covered, list) or any(not isinstance(item, str) or not item.strip() for item in covered):
            raise ValueError(f'AI processing permission store {section}[{key!r}] has invalid covered_acquisition_ids.')
    validated = dict(entry)
    validated['permission'] = normalized_permission
    return validated


def _read_store(state):
    raw = _read_json_nofollow(_store_path(state), _MISSING, label='AI processing permission store')
    if raw is _MISSING:
        return _empty_store()
    if not isinstance(raw, dict):
        raise ValueError('AI processing permission store must be a JSON object.')
    if 'schema_version' in raw:
        sv = raw['schema_version']
        if type(sv) is not int or sv != SCHEMA_VERSION:
            raise ValueError('AI processing permission store has an unsupported schema_version.')
    if 'works' not in raw or not isinstance(raw['works'], dict):
        raise ValueError('AI processing permission store works must be a JSON object.')
    if 'acquisitions' not in raw or not isinstance(raw['acquisitions'], dict):
        raise ValueError('AI processing permission store acquisitions must be a JSON object.')
    pending_history: list[dict] = []
    if 'pending_history' in raw:
        raw_pending = raw['pending_history']
        if not isinstance(raw_pending, list):
            raise ValueError('AI processing permission store pending_history must be a JSON array.')
        for item in raw_pending:
            if not isinstance(item, dict) or not isinstance(item.get('event_id'), str) or not item['event_id'].strip():
                raise ValueError('AI processing permission store pending_history contains an invalid event.')
            pending_history.append(copy.deepcopy(item))
    works = {
        key: _validate_stored_record(val, section='works', key=key)
        for key, val in raw['works'].items()
    }
    acquisitions = {
        key: _validate_stored_record(val, section='acquisitions', key=key)
        for key, val in raw['acquisitions'].items()
    }
    result = {
        'schema_version': SCHEMA_VERSION,
        'works': works,
        'acquisitions': acquisitions,
    }
    if pending_history:
        result['pending_history'] = pending_history
    return result


def _write_store(state, store):
    state_path = Path(state)
    _assert_not_symlink(state_path, 'Library state directory', require_dir=True)
    _assert_not_symlink(_store_path(state_path), 'AI processing permission store', require_regular=True)
    store['schema_version'] = SCHEMA_VERSION
    json.dumps(store, ensure_ascii=False, allow_nan=False)
    atomic_json(_store_path(state_path), store)
    _fsync_dir(state_path)


def normalize_permission(value) -> str:
    if not isinstance(value, str):
        raise ValueError('Choose local-only or external-allowed for AI processing permission.')
    normalized = PERMISSION_ALIASES.get(value.strip().lower())
    if normalized is None:
        raise ValueError('Choose local-only or external-allowed for AI processing permission.')
    return normalized


def normalize_origin(value, *, default: str = 'user_choice') -> str:
    if value is None or value == '':
        return default
    if not isinstance(value, str):
        raise ValueError('Choose a supported AI processing permission origin.')
    normalized = value.strip().lower().replace('-', '_')
    if normalized not in ORIGINS:
        raise ValueError(
            'Choose a supported AI processing permission origin: '
            + ', '.join(ORIGINS)
            + '.'
        )
    return normalized


def normalize_reason(value, *, required: bool = True, default: str = '') -> str:
    if value is None:
        cleaned = default.replace('\r\n', '\n').replace('\r', '\n').strip()
    elif isinstance(value, str):
        cleaned = value.replace('\r\n', '\n').replace('\r', '\n').strip()
    else:
        raise ValueError('AI processing permission reason must be plain text.')
    if not cleaned:
        if required:
            raise ValueError('Provide a brief reason for this AI processing permission.')
        return default.replace('\r\n', '\n').replace('\r', '\n').strip()
    if len(cleaned) > MAX_REASON_LENGTH:
        raise ValueError(f'Keep the AI processing permission reason to {MAX_REASON_LENGTH} characters or fewer.')
    if any((ord(char) < 32 and char not in ('\n', '\t')) or ord(char) == 127 for char in cleaned):
        raise ValueError('AI processing permission reason contains unsupported control characters.')
    try:
        cleaned.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError('AI processing permission reason cannot contain unpaired Unicode surrogate characters.') from None
    return cleaned


def is_less_restrictive(current_permission: str, new_permission: str) -> bool:
    return current_permission == LOCAL_ONLY and new_permission == EXTERNAL_ALLOWED


def is_external_semantic_engine(engine: str | None) -> bool:
    if engine == 'local':
        return False
    if isinstance(engine, str) and engine.startswith('local:'):
        from .local_embeddings import parse_local_candidate_engine
        try:
            return parse_local_candidate_engine(engine) is None
        except ValueError:
            return True
    return True


def _url_is_licensed_library(value) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return False
    host = (parsed.hostname or '').lower()
    if not host:
        return False
    if any(host == domain or host.endswith('.' + domain) for domain in _LICENSED_URL_DOMAINS):
        return True
    labels = host.split('.')
    return any(
        label in {'ezproxy', 'libproxy', 'library', 'libraries'}
        or 'ezproxy' in label
        or 'libproxy' in label
        for label in labels
    )


def is_licensed_library_context(context) -> bool:
    """Return True when acquisition metadata indicates licensed library material."""
    if not isinstance(context, dict):
        return False
    provenance = context.get('provenance') if isinstance(context.get('provenance'), dict) else {}
    metadata = context.get('metadata') if isinstance(context.get('metadata'), dict) else {}
    record = context.get('record') if isinstance(context.get('record'), dict) else {}
    record_provenance = record.get('provenance') if isinstance(record.get('provenance'), dict) else {}
    record_private_provenance = record.get('_provenance') if isinstance(record.get('_provenance'), dict) else {}
    metadata_provenance = metadata.get('provenance') if isinstance(metadata.get('provenance'), dict) else {}

    for container in (context, provenance, metadata, record, record_provenance, record_private_provenance, metadata_provenance):
        if container.get('licensed_library') is True or container.get('institutional_license') is True:
            return True

    providers: list[str] = []
    for container in (context, metadata, record):
        for key in ('provider', 'acquisition_provider', '_provider'):
            provider = container.get(key)
            if isinstance(provider, str) and provider.strip():
                lowered = provider.strip().lower()
                providers.append(lowered)
                if lowered in LICENSED_LIBRARY_PROVIDERS:
                    return True
                tokens = {token for token in re.split(r'[\s_-]+', lowered) if token}
                if tokens & _LICENSED_PROVIDER_TOKENS:
                    return True

    is_bookshare = 'bookshare' in providers or (
        not providers
        and any(
            isinstance(container.get('bookshare_id'), (str, int))
            and not isinstance(container.get('bookshare_id'), bool)
            and bool(str(container.get('bookshare_id')).strip())
            for container in (context, metadata, record)
        )
    )

    text_candidates = [
        context.get('license'),
        context.get('license_type'),
        context.get('source_type'),
        context.get('institution'),
        provenance.get('license'),
        provenance.get('license_type'),
        provenance.get('source_type'),
        provenance.get('institution'),
        metadata.get('institution'),
        record.get('license'),
        record.get('license_type'),
        record.get('source_type'),
        record.get('institution'),
        record_provenance.get('license'),
        record_provenance.get('license_type'),
        record_provenance.get('source_type'),
        record_provenance.get('institution'),
        record_private_provenance.get('license'),
        record_private_provenance.get('license_type'),
        record_private_provenance.get('source_type'),
        record_private_provenance.get('institution'),
        metadata_provenance.get('license'),
        metadata_provenance.get('license_type'),
        metadata_provenance.get('source_type'),
        metadata_provenance.get('institution'),
    ]
    if not is_bookshare:
        text_candidates.extend([
            context.get('source_label'),
            provenance.get('format_reason'),
            metadata.get('acquisition_source_label'),
            record.get('source_label'),
            record.get('acquisition_source_label'),
            record_provenance.get('format_reason'),
            record_private_provenance.get('format_reason'),
            metadata_provenance.get('format_reason'),
        ])
    for candidate in text_candidates:
        if isinstance(candidate, str) and candidate.strip():
            normalized = re.sub(r'[_-]+', ' ', candidate)
            if _LICENSED_TEXT_PATTERN.search(candidate) or _LICENSED_TEXT_PATTERN.search(normalized):
                return True

    url_candidates = [
        context.get('source_url'),
        metadata.get('source_url'),
        provenance.get('source_url'),
        record.get('source_url'),
        record_provenance.get('source_url'),
        record_private_provenance.get('source_url'),
        metadata_provenance.get('source_url'),
    ]
    for candidate in url_candidates:
        if _url_is_licensed_library(candidate):
            return True

    return False


def parse_context_permission(raw) -> dict | None:
    """Validate optional ai_processing_permission supplied in an intake context."""
    if raw is None:
        return None
    if isinstance(raw, str):
        permission = normalize_permission(raw)
        return {
            'permission': permission,
            'origin': 'user_choice',
            'reason': DEFAULT_LOCAL_ONLY_REASON if permission == LOCAL_ONLY else DEFAULT_EXTERNAL_ALLOWED_REASON,
            'confirm_less_restrictive': False,
        }
    if not isinstance(raw, dict):
        raise ValueError('Intake ai_processing_permission must be a permission string or JSON object.')
    if 'permission' not in raw:
        raise ValueError('Intake ai_processing_permission object must include a permission field.')
    permission = normalize_permission(raw.get('permission'))
    origin = normalize_origin(raw.get('origin'), default='institutional_license' if permission == LOCAL_ONLY else 'user_choice')
    default_reason = (
        LICENSED_LIBRARY_DEFAULT_REASON
        if permission == LOCAL_ONLY and origin == 'institutional_license'
        else DEFAULT_LOCAL_ONLY_REASON if permission == LOCAL_ONLY else DEFAULT_EXTERNAL_ALLOWED_REASON
    )
    reason = normalize_reason(raw.get('reason'), required='reason' in raw, default=default_reason)
    confirm = raw.get('confirm_less_restrictive', False)
    if type(confirm) is not bool:
        raise ValueError('confirm_less_restrictive must be true or false.')
    return {
        'permission': permission,
        'origin': origin,
        'reason': reason,
        'confirm_less_restrictive': confirm,
    }


def acquisition_has_pdf(acquisition) -> bool:
    """Return True when an acquisition record references at least one PDF file."""
    if not isinstance(acquisition, dict):
        return False
    files = acquisition.get('files')
    if not isinstance(files, list):
        record = acquisition.get('record')
        files = record.get('files') if isinstance(record, dict) else None
    if not isinstance(files, list):
        return False
    for item in files:
        if not isinstance(item, dict):
            continue
        if str(item.get('format') or '').strip().lower() == 'pdf':
            return True
        path = str(item.get('path') or '')
        if path.lower().endswith('.pdf'):
            return True
    return False


def _file_is_pdf(file_record) -> bool:
    if not isinstance(file_record, dict):
        return False
    path = str(file_record.get('path') or '')
    if path.lower().endswith('.pdf'):
        return True
    meta = file_record.get('catalog_metadata')
    return isinstance(meta, dict) and str(meta.get('format') or '').strip().lower() == 'pdf'


def _files_by_work(catalog: dict) -> dict[str, list[dict]]:
    by_work: dict[str, list[dict]] = {}
    for fid, file_record in _catalog_mapping(catalog, 'files').items():
        if not isinstance(file_record, dict):
            continue
        wid = file_record.get('work_id')
        if isinstance(wid, str) and wid:
            entry = file_record if isinstance(file_record.get('id'), str) and file_record['id'] else {**file_record, 'id': fid}
            by_work.setdefault(wid, []).append(entry)
    return by_work


def is_valid_acquisition_record(record, *, allow_preindex_stub: bool = False) -> bool:
    """Validate durable acquisition JSON shape used by catalog bootstrap and permission checks."""
    if not isinstance(record, dict) or record.get('schema_version') != 1:
        return False
    if not isinstance(record.get('id'), str) or not record['id']:
        return False
    if allow_preindex_stub and 'files' not in record and isinstance(record.get('existing_work_ids'), list):
        return True
    if (
        not isinstance(record.get('metadata'), dict)
        or not isinstance(record.get('files'), list)
        or not record['files']
        or not isinstance(record.get('folder'), str)
        or not record['folder']
    ):
        return False
    if not all(
        isinstance(item, dict) and isinstance(item.get('path'), str) and item['path']
        for item in record['files']
    ):
        return False
    title = record['metadata'].get('title')
    return isinstance(title, str) and bool(title)


def _has_unreconciled_unreadable_acquisitions(state, catalog: dict) -> bool:
    """Return True when .library/acquisitions/ has an unreadable/malformed record not reconciled in catalog."""
    acquisitions_dir = Path(state) / 'acquisitions'
    try:
        paths = _iter_json_dir(acquisitions_dir, label='Acquisitions directory')
    except (OSError, ValueError):
        return True
    if not paths:
        return False
    cat_acquisitions = _catalog_mapping(catalog, 'acquisitions')
    for path in paths:
        try:
            record = _read_json_nofollow(path, _MISSING, label='Acquisition record')
        except (OSError, ValueError):
            if path.stem not in cat_acquisitions:
                return True
            continue
        if record is _MISSING:
            continue
        if not is_valid_acquisition_record(record, allow_preindex_stub=True):
            if path.stem not in cat_acquisitions:
                return True
    return False


def _pdf_file_covered_by_work(work_perm: dict | None, file_record: dict) -> bool:
    if not isinstance(work_perm, dict) or not isinstance(file_record, dict):
        return False
    covered_ids = set(_str_list(work_perm.get('covered_pdf_file_ids')))
    covered_hashes = set(_str_list(work_perm.get('covered_pdf_hashes')))
    fid = file_record.get('id')
    sha = file_record.get('sha256')
    if isinstance(fid, str) and fid and fid in covered_ids:
        if isinstance(sha, str) and sha and covered_hashes:
            return sha in covered_hashes
        return True
    if isinstance(sha, str) and sha and sha in covered_hashes:
        return True
    return False


def _pdf_coverage_fields(
    work_files: list[dict],
    prior_work: dict | None = None,
    *,
    allowed_acquisition_ids: set[str] | None = None,
    acquisition_files: list[dict] | None = None,
) -> dict[str, list[str]]:
    carry_prior = isinstance(prior_work, dict) and prior_work.get('permission') == EXTERNAL_ALLOWED
    covered_ids = set(_str_list(prior_work.get('covered_pdf_file_ids'))) if carry_prior else set()
    covered_hashes = set(_str_list(prior_work.get('covered_pdf_hashes'))) if carry_prior else set()
    acq_pdf_paths: set[str] = set()
    acq_pdf_hashes: set[str] = set()
    for item in acquisition_files or ():
        if not isinstance(item, dict) or not _file_is_pdf(item):
            continue
        item_path = item.get('path')
        if isinstance(item_path, str) and item_path:
            acq_pdf_paths.add(item_path)
        item_sha = item.get('sha256')
        if isinstance(item_sha, str) and item_sha:
            acq_pdf_hashes.add(item_sha)
            covered_hashes.add(item_sha)
    for rec in work_files:
        if not _file_is_pdf(rec):
            continue
        if allowed_acquisition_ids is not None:
            file_aid = rec.get('acquisition_id')
            file_path = rec.get('path')
            file_sha = rec.get('sha256')
            matches_acq = (
                (isinstance(file_aid, str) and file_aid in allowed_acquisition_ids)
                or (isinstance(file_path, str) and file_path in acq_pdf_paths)
                or (isinstance(file_sha, str) and file_sha in acq_pdf_hashes)
            )
            if not matches_acq:
                continue
        fid = rec.get('id')
        if isinstance(fid, str) and fid:
            covered_ids.add(fid)
        sha = rec.get('sha256')
        if isinstance(sha, str) and sha:
            covered_hashes.add(sha)
    fields: dict[str, list[str]] = {}
    if covered_ids:
        fields['covered_pdf_file_ids'] = sorted(covered_ids)
    if covered_hashes:
        fields['covered_pdf_hashes'] = sorted(covered_hashes)
    return fields


def _work_has_pdf(catalog: dict, work_id: str) -> bool:
    files_map = catalog.get('files') if isinstance(catalog, dict) else None
    if not isinstance(files_map, dict):
        return False
    return any(
        isinstance(file_record, dict) and file_record.get('work_id') == work_id and _file_is_pdf(file_record)
        for file_record in files_map.values()
    )


def _decorate(
    record: dict | None,
    *,
    inferred_licensed: bool = False,
    inferred_pdf_default: bool = False,
    inferred_unreadable: bool = False,
) -> dict:
    if record is None:
        if inferred_licensed:
            return {
                'permission': LOCAL_ONLY,
                'permission_label': PERMISSION_LABELS[LOCAL_ONLY],
                'is_local_only': True,
                'allows_external_ai': False,
                'reason': LICENSED_LIBRARY_DEFAULT_REASON,
                'origin': 'institutional_license',
                'origin_label': ORIGIN_LABELS['institutional_license'],
                'recorded': False,
                'inferred_licensed_default': True,
                'inferred_pdf_default': False,
                'version': 0,
                'confirmed_less_restrictive': False,
                'created_at': None,
                'updated_at': None,
            }
        if inferred_pdf_default:
            return {
                'permission': LOCAL_ONLY,
                'permission_label': PERMISSION_LABELS[LOCAL_ONLY],
                'is_local_only': True,
                'allows_external_ai': False,
                'reason': PDF_UNRECORDED_DEFAULT_REASON,
                'origin': 'intake_default',
                'origin_label': ORIGIN_LABELS['intake_default'],
                'recorded': False,
                'inferred_licensed_default': False,
                'inferred_pdf_default': True,
                'version': 0,
                'confirmed_less_restrictive': False,
                'created_at': None,
                'updated_at': None,
            }
        if inferred_unreadable:
            return unavailable_permission(
                'Acquisition metadata could not be read safely; external AI processing is blocked until the acquisition record is verified or repaired.'
            )
        return {
            'permission': EXTERNAL_ALLOWED,
            'permission_label': PERMISSION_LABELS[EXTERNAL_ALLOWED],
            'is_local_only': False,
            'allows_external_ai': True,
            'reason': DEFAULT_UNRESTRICTED_REASON,
            'origin': 'default',
            'origin_label': ORIGIN_LABELS['default'],
            'recorded': False,
            'inferred_licensed_default': False,
            'inferred_pdf_default': False,
            'version': 0,
            'confirmed_less_restrictive': False,
            'created_at': None,
            'updated_at': None,
        }
    if 'permission' not in record:
        raise ValueError('AI processing permission record is missing a permission value.')
    permission = normalize_permission(record['permission'])
    raw_origin = record.get('origin')
    origin = raw_origin if isinstance(raw_origin, str) and raw_origin in ORIGIN_LABELS else 'user_choice'
    raw_version = record.get('version', 1)
    if type(raw_version) is not int or raw_version < 0:
        raise ValueError('AI processing permission record has an invalid version.')
    raw_reason = record.get('reason')
    if raw_reason is not None and not isinstance(raw_reason, str):
        raise ValueError('AI processing permission record has an invalid reason.')
    return {
        'permission': permission,
        'permission_label': PERMISSION_LABELS[permission],
        'is_local_only': permission == LOCAL_ONLY,
        'allows_external_ai': permission == EXTERNAL_ALLOWED,
        'reason': raw_reason or '',
        'origin': origin,
        'origin_label': ORIGIN_LABELS[origin],
        'recorded': True,
        'inferred_licensed_default': bool(record.get('inferred_licensed_default', False)),
        'inferred_pdf_default': False,
        'version': raw_version,
        'confirmed_less_restrictive': bool(record.get('confirmed_less_restrictive', False)),
        'created_at': record.get('created_at'),
        'updated_at': record.get('updated_at'),
        **({'confirmed_at': record['confirmed_at']} if record.get('confirmed_at') else {}),
    }


def _catalog_mapping(catalog: dict, key: str) -> dict:
    if not isinstance(catalog, dict):
        raise ValueError('Library catalog must be a JSON object.')
    if key not in catalog:
        return {}
    mapping = catalog[key]
    if not isinstance(mapping, dict):
        raise ValueError(f'Library catalog {key} must be a JSON object.')
    return mapping


def _acquisitions_by_work(catalog: dict) -> dict[str, list[dict]]:
    by_work: dict[str, list[dict]] = {}
    for acq in _catalog_mapping(catalog, 'acquisitions').values():
        if not isinstance(acq, dict):
            continue
        wid = acq.get('work_id')
        if isinstance(wid, str) and wid:
            by_work.setdefault(wid, []).append(acq)
    return by_work


def _catalog_acquisitions_for_work(catalog: dict, work_id: str) -> list[dict]:
    return [
        acq for acq in _catalog_mapping(catalog, 'acquisitions').values()
        if isinstance(acq, dict) and acq.get('work_id') == work_id
    ]


def _work_revision(
    store: dict,
    work_id: str,
    acquisitions: list[dict],
    work_files: list[dict] | None = None,
) -> int:
    """Return a work-scoped revision that advances whenever the work or any linked copy changes."""
    versions = [0]
    explicit = store['works'].get(work_id)
    if isinstance(explicit, dict):
        versions.append(explicit.get('version', 0))
    for acq in acquisitions:
        aid = acq.get('id')
        if isinstance(aid, str) and aid:
            stored_acq = store['acquisitions'].get(aid)
            if isinstance(stored_acq, dict):
                versions.append(stored_acq.get('version', 0))
    for file_record in work_files or ():
        file_aid = file_record.get('acquisition_id') if isinstance(file_record, dict) else None
        if isinstance(file_aid, str) and file_aid:
            stored_file_acq = store['acquisitions'].get(file_aid)
            if isinstance(stored_file_acq, dict):
                versions.append(stored_file_acq.get('version', 0))
    return max(versions)


def _work_permission_from_store(
    store: dict,
    catalog: dict,
    work_id: str,
    *,
    acquisitions_by_work: dict[str, list[dict]] | None = None,
    files_by_work: dict[str, list[dict]] | None = None,
    unreadable_acquisitions: bool = False,
) -> dict:
    explicit = store['works'].get(work_id)
    works_map = _catalog_mapping(catalog, 'works')
    work_files = (
        files_by_work.get(work_id, [])
        if files_by_work is not None
        else [
            file_record if isinstance(file_record.get('id'), str) and file_record['id'] else {**file_record, 'id': fid}
            for fid, file_record in _catalog_mapping(catalog, 'files').items()
            if isinstance(file_record, dict) and file_record.get('work_id') == work_id
        ]
    )
    acquisitions = (
        acquisitions_by_work.get(work_id, [])
        if acquisitions_by_work is not None
        else _catalog_acquisitions_for_work(catalog, work_id)
    )
    work_rev = _work_revision(store, work_id, acquisitions, work_files)
    unreadable_reason = (
        'One or more acquisition records in .library/acquisitions/ are unreadable or invalid; '
        'external AI processing is blocked until they are repaired.'
    )
    if isinstance(explicit, dict):
        decorated_explicit = _decorate(explicit)
        if decorated_explicit['is_local_only']:
            return {**decorated_explicit, 'version': max(decorated_explicit['version'], work_rev)}
        # Never let an uncovered restricted/licensed/PDF acquisition (or newer restriction) be silently weakened.
        # Enforce strict precedence across all acquisitions and files:
        # recorded LOCAL_ONLY > inferred_licensed_default > inferred_pdf_default.
        has_uncovered_licensed = False
        has_uncovered_pdf = False
        for acq in acquisitions:
            aid = acq.get('id')
            if isinstance(aid, str) and aid:
                stored_acq = store['acquisitions'].get(aid)
                covered = _acquisition_covered_by_work(explicit, aid)
                if (
                    isinstance(stored_acq, dict)
                    and normalize_permission(stored_acq['permission']) == LOCAL_ONLY
                    and (not covered or int(stored_acq.get('version', 0)) > int(explicit.get('version', 0)))
                ):
                    return {**_decorate(stored_acq), 'version': work_rev}
                if not covered and stored_acq is None:
                    if is_licensed_library_context(acq):
                        has_uncovered_licensed = True
                    elif acquisition_has_pdf(acq):
                        has_uncovered_pdf = True
            else:
                if is_licensed_library_context(acq):
                    has_uncovered_licensed = True
                elif acquisition_has_pdf(acq):
                    has_uncovered_pdf = True
        for file_record in work_files:
            file_aid = file_record.get('acquisition_id')
            if isinstance(file_aid, str) and file_aid:
                stored_file_acq = store['acquisitions'].get(file_aid)
                covered = _acquisition_covered_by_work(explicit, file_aid)
                if (
                    isinstance(stored_file_acq, dict)
                    and normalize_permission(stored_file_acq['permission']) == LOCAL_ONLY
                    and (not covered or int(stored_file_acq.get('version', 0)) > int(explicit.get('version', 0)))
                ):
                    return {**_decorate(stored_file_acq), 'version': work_rev}
                if _file_is_pdf(file_record) and not covered and stored_file_acq is None and not _pdf_file_covered_by_work(explicit, file_record):
                    has_uncovered_pdf = True
            elif _file_is_pdf(file_record) and not _pdf_file_covered_by_work(explicit, file_record):
                has_uncovered_pdf = True
        if has_uncovered_licensed:
            return {**_decorate(None, inferred_licensed=True), 'version': work_rev}
        if has_uncovered_pdf:
            return {**_decorate(None, inferred_pdf_default=True), 'version': work_rev}
        if unreadable_acquisitions:
            return {**unavailable_permission(unreadable_reason), 'version': max(decorated_explicit['version'], work_rev)}
        return {**decorated_explicit, 'version': max(decorated_explicit['version'], work_rev)}
    stored_acquisitions = []
    unrecorded_acquisitions = []
    for acq in acquisitions:
        aid = acq.get('id')
        stored_acq = store['acquisitions'].get(aid) if isinstance(aid, str) and aid else None
        if isinstance(stored_acq, dict):
            stored_acquisitions.append(stored_acq)
        else:
            unrecorded_acquisitions.append(acq)
    restricted = next(
        (item for item in stored_acquisitions if normalize_permission(item['permission']) == LOCAL_ONLY),
        None,
    )
    if restricted is not None:
        return {**_decorate(restricted), 'version': work_rev}
    has_unrecorded_pdf_file = False
    for file_record in work_files:
        file_aid = file_record.get('acquisition_id')
        stored_file_acq = store['acquisitions'].get(file_aid) if isinstance(file_aid, str) and file_aid else None
        if isinstance(stored_file_acq, dict) and normalize_permission(stored_file_acq['permission']) == LOCAL_ONLY:
            return {**_decorate(stored_file_acq), 'version': work_rev}
        if _file_is_pdf(file_record) and not isinstance(stored_file_acq, dict):
            has_unrecorded_pdf_file = True
    work = works_map.get(work_id)
    if any(is_licensed_library_context(acq) for acq in unrecorded_acquisitions):
        return {**_decorate(None, inferred_licensed=True), 'version': work_rev}
    if isinstance(work, dict) and is_licensed_library_context(work) and not stored_acquisitions:
        return {**_decorate(None, inferred_licensed=True), 'version': work_rev}
    if any(acquisition_has_pdf(acq) for acq in unrecorded_acquisitions) or has_unrecorded_pdf_file:
        return {**_decorate(None, inferred_pdf_default=True), 'version': work_rev}
    if unreadable_acquisitions:
        return {**unavailable_permission(unreadable_reason), 'version': work_rev}
    if stored_acquisitions:
        return {**_decorate(stored_acquisitions[0]), 'version': work_rev}
    return {**_decorate(None), 'version': work_rev}


def _catalog_for(lib, catalog: dict | None = None) -> dict:
    if catalog is not None:
        if not isinstance(catalog, dict):
            raise ValueError('Library catalog must be a JSON object.')
        return catalog
    if hasattr(lib, '_catalog'):
        raw = lib._catalog()
        if not isinstance(raw, dict):
            raise ValueError('Library catalog must be a JSON object.')
        return raw
    raw = _read_json_nofollow(Path(lib.state) / 'catalog.json', _MISSING, label='Library catalog')
    if raw is _MISSING:
        return {'works': {}, 'files': {}, 'acquisitions': {}}
    if not isinstance(raw, dict):
        raise ValueError('Library catalog must be a JSON object.')
    return raw


def work_permission(lib, work_id: str, *, catalog: dict | None = None) -> dict:
    """Resolve the current effective AI processing permission for a work."""
    cat = _catalog_for(lib, catalog)
    store = _read_store(lib.state)
    unreadable_acqs = _has_unreconciled_unreadable_acquisitions(lib.state, cat)
    return _work_permission_from_store(store, cat, work_id, unreadable_acquisitions=unreadable_acqs)


def _acquisition_permission_from_store(
    lib,
    store: dict,
    cat: dict,
    acquisition_id: str | None,
    *,
    work_ids: list[str] | None = None,
    acquisition: dict | None = None,
    acquisitions_by_work: dict[str, list[dict]] | None = None,
    files_by_work: dict[str, list[dict]] | None = None,
    fallback_context: dict | None = None,
    unreadable_acquisitions: bool | None = None,
) -> dict:
    cat_works = _catalog_mapping(cat, 'works')
    cat_acquisitions = _catalog_mapping(cat, 'acquisitions')
    acq_record = None
    cat_acq_record = None
    acq_unreadable = False
    if acquisition is not None:
        if isinstance(acquisition, dict) and acquisition:
            acq_record = acquisition
        else:
            acq_unreadable = True
    elif acquisition_id:
        if _is_safe_id(acquisition_id):
            acquisitions_dir = Path(lib.state) / 'acquisitions'
            _assert_not_symlink(acquisitions_dir, 'Acquisitions directory', require_dir=True)
            try:
                raw_acq = _read_json_nofollow(
                    acquisitions_dir / (acquisition_id + '.json'),
                    _MISSING,
                    label='Acquisition record',
                )
            except (OSError, ValueError, TypeError):
                acq_unreadable = True
            else:
                if raw_acq is not _MISSING:
                    if isinstance(raw_acq, dict) and raw_acq:
                        acq_record = raw_acq
                    else:
                        acq_unreadable = True
        cat_acq = cat_acquisitions.get(acquisition_id)
        if isinstance(cat_acq, dict) and cat_acq:
            cat_acq_record = cat_acq
        elif cat_acq is not None:
            acq_unreadable = True
    effective_acq = acq_record if acq_record is not None else cat_acq_record
    linked_works = (
        _collect_linked_works_for_acquisition(
            acquisition_id,
            cat_works,
            cat_acquisitions,
            work_ids=work_ids,
            acquisition=effective_acq,
        )
        if acquisition_id
        else [wid for wid in (work_ids or []) if isinstance(wid, str) and wid]
    )
    stored_acq = store['acquisitions'].get(acquisition_id) if acquisition_id else None
    rev_candidates = [0]
    if isinstance(stored_acq, dict):
        rev_candidates.append(stored_acq.get('version', 0))
    if linked_works:
        has_unreadable_acqs = (
            unreadable_acquisitions
            if unreadable_acquisitions is not None
            else _has_unreconciled_unreadable_acquisitions(lib.state, cat)
        )
        resolved = [
            _work_permission_from_store(
                store,
                cat,
                wid,
                acquisitions_by_work=acquisitions_by_work,
                files_by_work=files_by_work,
                unreadable_acquisitions=has_unreadable_acqs,
            )
            for wid in linked_works
        ]
        rev_candidates.extend(item['version'] for item in resolved)
        effective_rev = max(rev_candidates)
        restricted = next((item for item in resolved if item['is_local_only']), None)
        if restricted is not None:
            return {**restricted, 'version': effective_rev}
        if (
            isinstance(stored_acq, dict)
            and normalize_permission(stored_acq['permission']) == LOCAL_ONLY
            and any(
                not _acquisition_covered_by_work(store['works'].get(wid), acquisition_id)
                or int(stored_acq.get('version', 0)) > int((store['works'].get(wid) or {}).get('version', 0))
                for wid in linked_works
            )
        ):
            return {**_decorate(stored_acq), 'version': effective_rev}
        uncovered_linked = not all(
            _acquisition_covered_by_work(store['works'].get(wid), acquisition_id)
            for wid in linked_works
        )
        if (
            stored_acq is None
            and uncovered_linked
            and (
                is_licensed_library_context(acq_record)
                or is_licensed_library_context(cat_acq_record)
                or (acq_record is None and cat_acq_record is None and is_licensed_library_context(fallback_context))
            )
        ):
            return {**_decorate(None, inferred_licensed=True), 'version': effective_rev}
        if (
            stored_acq is None
            and uncovered_linked
            and (
                acquisition_has_pdf(acq_record)
                or acquisition_has_pdf(cat_acq_record)
                or acquisition_has_pdf(fallback_context)
            )
        ):
            return {**_decorate(None, inferred_pdf_default=True), 'version': effective_rev}
        if acq_unreadable:
            return {**_decorate(None, inferred_unreadable=True), 'version': effective_rev}
        recorded = next((item for item in resolved if item['recorded']), None)
        if recorded is not None:
            return {**recorded, 'version': effective_rev}
    if isinstance(stored_acq, dict):
        decorated_stored = _decorate(stored_acq)
        if decorated_stored['is_local_only'] or not acq_unreadable:
            return {**decorated_stored, 'version': max(rev_candidates)}
        return {**_decorate(None, inferred_unreadable=True), 'version': max(rev_candidates)}
    if (
        is_licensed_library_context(acq_record)
        or is_licensed_library_context(cat_acq_record)
        or (acq_record is None and cat_acq_record is None and is_licensed_library_context(fallback_context))
    ):
        return {**_decorate(None, inferred_licensed=True), 'version': max(rev_candidates)}
    if (
        acquisition_has_pdf(acq_record)
        or acquisition_has_pdf(cat_acq_record)
        or acquisition_has_pdf(fallback_context)
    ):
        return {**_decorate(None, inferred_pdf_default=True), 'version': max(rev_candidates)}
    if acq_unreadable or (
        acq_record is None and cat_acq_record is None and acquisition_id and fallback_context is not None
    ):
        return {**_decorate(None, inferred_unreadable=True), 'version': max(rev_candidates)}
    return {**_decorate(None), 'version': max(rev_candidates)}


def acquisition_permission(
    lib,
    acquisition_id: str | None,
    *,
    work_ids: list[str] | None = None,
    catalog: dict | None = None,
    acquisition: dict | None = None,
    store: dict | None = None,
    acquisitions_by_work: dict[str, list[dict]] | None = None,
    files_by_work: dict[str, list[dict]] | None = None,
    fallback_context: dict | None = None,
    unreadable_acquisitions: bool | None = None,
) -> dict:
    """Resolve the current effective AI processing permission for an acquisition/intake."""
    if acquisition_id is not None and acquisition_id != '':
        _require_safe_id(acquisition_id, 'acquisition identifier')
    cat = _catalog_for(lib, catalog)
    perm_store = store if store is not None else _read_store(lib.state)
    return _acquisition_permission_from_store(
        lib,
        perm_store,
        cat,
        acquisition_id,
        work_ids=work_ids,
        acquisition=acquisition,
        acquisitions_by_work=acquisitions_by_work,
        files_by_work=files_by_work,
        fallback_context=fallback_context,
        unreadable_acquisitions=unreadable_acquisitions,
    )


def is_local_only_work(lib, work_id: str, *, catalog: dict | None = None) -> bool:
    return work_permission(lib, work_id, catalog=catalog)['is_local_only']


def allows_external_ai(lib, work_id: str, *, catalog: dict | None = None) -> bool:
    return work_permission(lib, work_id, catalog=catalog)['allows_external_ai']


def local_only_work_ids(lib, *, catalog: dict | None = None) -> set[str]:
    cat = _catalog_for(lib, catalog)
    store = _read_store(lib.state)
    by_work = _acquisitions_by_work(cat)
    files_by_work = _files_by_work(cat)
    unreadable_acqs = _has_unreconciled_unreadable_acquisitions(lib.state, cat)
    return {
        work_id
        for work_id in _catalog_mapping(cat, 'works')
        if _work_permission_from_store(
            store,
            cat,
            work_id,
            acquisitions_by_work=by_work,
            files_by_work=files_by_work,
            unreadable_acquisitions=unreadable_acqs,
        )['is_local_only']
    }


def local_only_file_ids(
    lib,
    *,
    catalog: dict | None = None,
    restricted_works: set[str] | None = None,
) -> set[str]:
    cat = _catalog_for(lib, catalog)
    if restricted_works is None:
        restricted_works = local_only_work_ids(lib, catalog=cat)
    if not restricted_works:
        return set()
    return {
        fid
        for fid, record in _catalog_mapping(cat, 'files').items()
        if isinstance(record, dict) and isinstance(record.get('work_id'), str) and record['work_id'] in restricted_works
    }


def require_external_ai_allowed(
    lib,
    work_id: str,
    *,
    operation: str = 'external AI processing',
    catalog: dict | None = None,
) -> dict:
    """Refuse external AI dispatch when a source is marked local-only or unverifiable."""
    try:
        record = work_permission(lib, work_id, catalog=catalog)
    except (OSError, ValueError) as exc:
        raise ExternalAIProhibitedError(
            f'Cannot verify AI processing permission for {operation}: {_safe_error_detail(exc)}'
        ) from None
    if record['is_local_only']:
        raise ExternalAIProhibitedError(
            f"Cannot run {operation} for this source because its AI processing permission is "
            f"Local only ({record['origin_label']}: {record['reason']}). "
            'Local reading, exact search, and manual editing remain available.'
        )
    return record


def require_sources_external_allowed(
    state,
    *,
    work_ids=None,
    file_ids=None,
    operation: str = 'external AI processing',
) -> None:
    """Verify per-source AI processing permissions directly from library state before provider dispatch."""
    if not work_ids and not file_ids:
        return
    try:
        raw_catalog = _read_json_nofollow(Path(state) / 'catalog.json', _MISSING, label='Library catalog')
    except (OSError, ValueError) as exc:
        raise ExternalAIProhibitedError(
            f'Cannot verify AI processing permission for {operation} because catalog state could not be read: {_safe_error_detail(exc)}'
        ) from None
    if raw_catalog is _MISSING:
        if file_ids:
            raise ExternalAIProhibitedError(
                f'Cannot verify AI processing permission for {operation} because catalog state is unavailable.'
            )
        cat = {'works': {}, 'files': {}, 'acquisitions': {}}
    elif not isinstance(raw_catalog, dict):
        raise ExternalAIProhibitedError(
            f'Cannot verify AI processing permission for {operation} because catalog state is invalid.'
        )
    else:
        cat = raw_catalog
    try:
        store = _read_store(state)
    except (OSError, ValueError) as exc:
        raise ExternalAIProhibitedError(
            f'Cannot verify AI processing permission for {operation} because the permission store could not be read: {_safe_error_detail(exc)}'
        ) from None
    targets: set[str] = set()
    if work_ids:
        for wid in work_ids:
            if not isinstance(wid, str) or not wid.strip():
                raise ExternalAIProhibitedError(
                    f'Cannot verify AI processing permission for {operation} with an invalid work identifier.'
                )
            targets.add(wid)
    if file_ids:
        files_map = cat.get('files')
        if not isinstance(files_map, dict):
            raise ExternalAIProhibitedError(
                f'Cannot verify AI processing permission for {operation} because catalog file records are unavailable.'
            )
        for fid in file_ids:
            if not isinstance(fid, str) or not fid.strip():
                raise ExternalAIProhibitedError(
                    f'Cannot verify AI processing permission for {operation} with an invalid source file identifier.'
                )
            record = files_map.get(fid)
            work_id = record.get('work_id') if isinstance(record, dict) else None
            if not isinstance(work_id, str) or not work_id.strip():
                raise ExternalAIProhibitedError(
                    f'Cannot verify AI processing permission for unknown source file {fid!r}; refusing {operation}.'
                )
            targets.add(work_id)
    try:
        by_work = _acquisitions_by_work(cat)
        files_by_work = _files_by_work(cat)
        unreadable_acqs = _has_unreconciled_unreadable_acquisitions(state, cat)
    except (OSError, ValueError) as exc:
        raise ExternalAIProhibitedError(
            f'Cannot verify AI processing permission for {operation}: {_safe_error_detail(exc)}'
        ) from None
    for wid in sorted(targets):
        try:
            resolved = _work_permission_from_store(
                store,
                cat,
                wid,
                acquisitions_by_work=by_work,
                files_by_work=files_by_work,
                unreadable_acquisitions=unreadable_acqs,
            )
        except (OSError, ValueError) as exc:
            raise ExternalAIProhibitedError(
                f'Cannot verify AI processing permission for {operation}: {_safe_error_detail(exc)}'
            ) from None
        if resolved['is_local_only']:
            raise ExternalAIProhibitedError(
                f"Cannot run {operation} for this source because its AI processing permission is "
                f"Local only ({resolved['origin_label']}: {resolved['reason']}). "
                'Local reading, exact search, and manual editing remain available.'
            )


def _check_expected_version(current: dict, expected_version) -> None:
    if expected_version is None:
        return
    if type(expected_version) is not int or expected_version != current['version']:
        raise PermissionConflictError(
            'AI processing permission changed while this view was open. Reload before saving.'
        )


def _record_history(state, entry: dict) -> None:
    state_path = Path(state)
    history = _history_path(state_path)
    _assert_not_symlink(state_path, 'Library state directory', require_dir=True)
    state_path.mkdir(parents=True, exist_ok=True)
    _assert_not_symlink(history, 'AI processing permission history log', require_regular=True)
    json.dumps(entry, ensure_ascii=False, allow_nan=False)
    created = False
    try:
        fd = os.open(history, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _NOFOLLOW, 0o600)
    except FileExistsError:
        fd = None
    if fd is not None:
        os.close(fd)
        created = True
    try:
        append_jsonl(history, entry)
    except BaseException:
        if created:
            try:
                if history.stat().st_size == 0:
                    history.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _read_history_events(state) -> list[dict]:
    raw = _read_text_nofollow(_history_path(state), label='AI processing permission history log')
    if raw is _MISSING:
        return []
    events: list[dict] = []
    # Split strictly on physical newline characters so Unicode line/paragraph
    # separators (U+2028/U+2029) inside JSON strings never fracture a JSONL row.
    for raw_line in raw.split('\n'):
        line = raw_line.rstrip('\r')
        if not line.strip():
            continue
        try:
            event = json.loads(line, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _flush_pending_history(state, store: dict, *, persist_clear: bool = True) -> bool:
    """Finalize any staged audit events into the append-only history log idempotently."""
    pending = store.get('pending_history')
    if not pending:
        store.pop('pending_history', None)
        return False
    existing_ids = {
        event['event_id']
        for event in _read_history_events(state)
        if isinstance(event.get('event_id'), str) and event['event_id']
    }
    recovered_existing = False
    for event in pending:
        event_id = event.get('event_id')
        if isinstance(event_id, str) and event_id in existing_ids:
            recovered_existing = True
            continue
        _record_history(state, event)
        if isinstance(event_id, str) and event_id:
            existing_ids.add(event_id)
    if recovered_existing:
        # An earlier crash or fsync error may have left a complete row in the log
        # without syncing the file or its directory entry; durably sync before
        # clearing the staged copy from ai-permissions.json.
        state_path = Path(state)
        history = _history_path(state_path)
        _assert_not_symlink(state_path, 'Library state directory', require_dir=True)
        _assert_not_symlink(history, 'AI processing permission history log', require_regular=True)
        fsync_file(history)
        fsync_dir(state_path)
    store.pop('pending_history', None)
    if persist_clear:
        _write_store(state, store)
    return True


def _commit_store_and_history(state, store: dict, history_event: dict | None = None) -> None:
    """Atomically publish permission state with a recoverable staged audit event."""
    if history_event is not None:
        staged = copy.deepcopy(history_event)
        staged.setdefault('event_id', uid('perm_evt'))
        store.setdefault('pending_history', []).append(staged)
    elif not store.get('pending_history'):
        store.pop('pending_history', None)
    _write_store(state, store)
    if store.get('pending_history'):
        try:
            _flush_pending_history(state, store, persist_clear=True)
        except OSError as exc:
            # The permission state and its staged audit event are already durably committed
            # together in ai-permissions.json; the next permission write will finalize the
            # pending audit event before any subsequent mutation proceeds.
            LOG.warning(
                'Deferred AI permission audit log flush after atomic store commit (%s).',
                type(exc).__name__,
            )


def _matches_history_target(event: dict, target_id: str) -> bool:
    return (
        (isinstance(event.get('target_id'), str) and event['target_id'] == target_id)
        or target_id in _str_list(event.get('work_ids'))
        or target_id in _str_list(event.get('acquisition_ids'))
    )


def permission_history(lib, target_id: str) -> list[dict]:
    """Return durable audit history entries for a work or acquisition ID."""
    entries: list[dict] = []
    seen_event_ids: set[str] = set()
    # Read the store before the log: a concurrent flush appends to the log before
    # clearing pending_history, so this order cannot miss an already-committed event.
    try:
        store = _read_store(lib.state)
    except (OSError, ValueError):
        store = None
    for event in _read_history_events(lib.state):
        event_id = event.get('event_id')
        if isinstance(event_id, str) and event_id:
            if event_id in seen_event_ids:
                continue
            seen_event_ids.add(event_id)
        if _matches_history_target(event, target_id):
            entries.append(event)
    if isinstance(store, dict):
        for event in store.get('pending_history') or []:
            event_id = event.get('event_id')
            if isinstance(event_id, str) and event_id in seen_event_ids:
                continue
            if isinstance(event_id, str) and event_id:
                seen_event_ids.add(event_id)
            if _matches_history_target(event, target_id):
                entries.append(copy.deepcopy(event))
    return entries


def set_work_permission(
    lib,
    work_id: str,
    permission: str,
    *,
    reason: str,
    origin: str = 'user_choice',
    confirm_less_restrictive: bool = False,
    expected_version: int | None = None,
    actor: str = 'user',
    locked: bool = False,
) -> dict:
    """Durably update a book's AI processing permission and sync linked acquisitions."""
    _require_safe_id(work_id, 'book identifier')
    normalized_permission = normalize_permission(permission)
    normalized_origin = normalize_origin(origin, default='user_choice')
    normalized_reason = normalize_reason(reason, required=True)
    if type(confirm_less_restrictive) is not bool:
        raise ValueError('confirm_less_restrictive must be true or false.')
    _assert_ordinary_state(lib.state)
    if not locked and work_id not in _catalog_mapping(_catalog_for(lib), 'works'):
        raise LookupError('Unknown book.')
    dispatch_ctx = (
        permission_write_guard(lib.state, [work_id])
        if (not locked and normalized_permission == LOCAL_ONLY)
        else nullcontext()
    )
    with dispatch_ctx:
        with nullcontext() if locked else writer(lib.state):
            if locked and normalized_permission == LOCAL_ONLY:
                _assert_write_locks_held(lib.state, [work_id])
            cat = _catalog_for(lib)
            if work_id not in _catalog_mapping(cat, 'works'):
                raise LookupError('Unknown book.')
            store = _read_store(lib.state)
            _flush_pending_history(lib.state, store, persist_clear=True)
            files_by_work = _files_by_work(cat)
            work_files = files_by_work.get(work_id, [])
            unreadable_acqs = _has_unreconciled_unreadable_acquisitions(lib.state, cat)
            current = _work_permission_from_store(
                store,
                cat,
                work_id,
                files_by_work=files_by_work,
                unreadable_acquisitions=unreadable_acqs,
            )
            _check_expected_version(current, expected_version)
            less_restrictive = is_less_restrictive(current['permission'], normalized_permission)
            if less_restrictive and not confirm_less_restrictive:
                raise PermissionConfirmationRequiredError(
                    'Changing a source from Local only to External AI allowed is less restrictive '
                    'and requires explicit confirmation after checking the source’s license or terms.'
                )
            timestamp = now()
            existing_work = store['works'].get(work_id) or {}
            acquisition_ids = [
                acq['id']
                for acq in _catalog_acquisitions_for_work(cat, work_id)
                if isinstance(acq.get('id'), str) and acq['id']
            ]
            # Also sync any intake acquisition record pointing at this work.
            for path in _iter_json_dir(Path(lib.state) / 'intakes', label='Intake directory'):
                try:
                    job = _read_json_nofollow(path, _MISSING, label='Intake record')
                except (OSError, ValueError):
                    continue
                if isinstance(job, dict) and work_id in _str_list(job.get('work_ids')):
                    aid = job.get('acquisition_id')
                    if isinstance(aid, str) and aid and aid not in acquisition_ids:
                        acquisition_ids.append(aid)
            version_floor = max(
                current['version'],
                existing_work.get('version', 0),
                *(
                    (store['acquisitions'].get(aid) or {}).get('version', 0)
                    for aid in acquisition_ids
                ),
            )
            next_version = version_floor + 1
            covered_acquisitions = sorted(
                {
                    *(existing_work.get('covered_acquisition_ids') or []),
                    *([existing_work['acquisition_id']] if isinstance(existing_work.get('acquisition_id'), str) else []),
                    *acquisition_ids,
                }
            )
            pdf_coverage = (
                _pdf_coverage_fields(work_files, existing_work)
                if normalized_permission == EXTERNAL_ALLOWED
                else {}
            )
            record = {
                'permission': normalized_permission,
                'reason': normalized_reason,
                'origin': normalized_origin,
                'version': next_version,
                'confirmed_less_restrictive': less_restrictive,
                'inferred_licensed_default': False,
                'created_at': existing_work.get('created_at') or current.get('created_at') or timestamp,
                'updated_at': timestamp,
                'work_id': work_id,
                'covered_acquisition_ids': covered_acquisitions,
                **pdf_coverage,
                **({'confirmed_at': timestamp} if less_restrictive else {}),
            }
            store['works'][work_id] = copy.deepcopy(record)
            for aid in acquisition_ids:
                prior_acq = store['acquisitions'].get(aid) or {}
                store['acquisitions'][aid] = {
                    **copy.deepcopy(record),
                    'acquisition_id': aid,
                    **({'source_identity': prior_acq['source_identity']} if prior_acq.get('source_identity') else {}),
                }
            _commit_store_and_history(
                lib.state,
                store,
                {
                    'target_scope': 'work',
                    'target_id': work_id,
                    'work_ids': [work_id],
                    'acquisition_ids': acquisition_ids,
                    'previous_permission': current['permission'],
                    'permission': normalized_permission,
                    'reason': normalized_reason,
                    'origin': normalized_origin,
                    'confirmed_less_restrictive': less_restrictive,
                    'version': next_version,
                    'actor': actor,
                    'created_at': timestamp,
                },
            )
            decorated = _decorate(store['works'][work_id])
            from .intake import reconcile_intake_jobs_for_work
            try:
                reconcile_intake_jobs_for_work(lib, work_id, catalog=cat, locked=True)
            except Exception as exc:
                LOG.warning(
                    'Linked intake reconciliation failed after committing AI permission for %s (%s).',
                    work_id,
                    type(exc).__name__,
                )
                decorated['reconciliation_warning'] = (
                    'Linked intake jobs could not all be updated immediately; '
                    'permission guards still enforce this saved permission.'
                )
            return decorated


def _load_acquisition_for_permission(lib, acquisition_id: str, cat_acquisitions: dict, acquisition: dict | None) -> dict | None:
    if acquisition is not None:
        return acquisition
    cat_acq = cat_acquisitions.get(acquisition_id)
    acquisitions_dir = Path(lib.state) / 'acquisitions'
    _assert_not_symlink(acquisitions_dir, 'Acquisitions directory', require_dir=True)
    raw_acq = _read_json_nofollow(
        acquisitions_dir / (acquisition_id + '.json'),
        _MISSING,
        label='Acquisition record',
    )
    if raw_acq is not _MISSING:
        if not isinstance(raw_acq, dict):
            raise ValueError('Acquisition record must be a JSON object.')
        return raw_acq
    return cat_acq


def _collect_linked_works_for_acquisition(
    acquisition_id: str,
    cat_works: dict,
    cat_acquisitions: dict,
    *,
    work_ids: list[str] | None = None,
    acquisition: dict | None = None,
) -> list[str]:
    linked_works = list(dict.fromkeys(wid for wid in (work_ids or []) if isinstance(wid, str) and wid))
    cat_acq = cat_acquisitions.get(acquisition_id)
    if isinstance(cat_acq, dict) and isinstance(cat_acq.get('work_id'), str) and cat_acq['work_id'] and cat_acq['work_id'] not in linked_works:
        linked_works.append(cat_acq['work_id'])
    if isinstance(acquisition, dict):
        for wid in _str_list(acquisition.get('existing_work_ids')):
            if wid in cat_works and wid not in linked_works:
                linked_works.append(wid)
    return linked_works


def required_write_lock_work_ids_for_acquisition(
    lib,
    acquisition_id: str,
    *,
    work_ids: list[str] | None = None,
    catalog: dict | None = None,
    acquisition: dict | None = None,
) -> list[str]:
    """Return the sorted work IDs that a restrictive acquisition permission write will update."""
    cat = _catalog_for(lib, catalog)
    cat_works = _catalog_mapping(cat, 'works')
    cat_acquisitions = _catalog_mapping(cat, 'acquisitions')
    resolved_acq = _load_acquisition_for_permission(lib, acquisition_id, cat_acquisitions, acquisition)
    linked_works = _collect_linked_works_for_acquisition(
        acquisition_id, cat_works, cat_acquisitions, work_ids=work_ids, acquisition=resolved_acq
    )
    return sorted({wid for wid in linked_works if wid in cat_works and _is_safe_id(wid)})


def _superseded_legacy_acquisitions(
    lib,
    cat: dict,
    store: dict,
    work_id: str,
    acquisition_id: str,
) -> list[str]:
    """Return non-canonical legacy bootstrap acquisition IDs strictly superseded on the exact same files."""
    cat_acquisitions = _catalog_mapping(cat, 'acquisitions')
    cat_files = _catalog_mapping(cat, 'files')
    current_acq = cat_acquisitions.get(acquisition_id)
    if not isinstance(current_acq, dict) or current_acq.get('work_id') != work_id:
        return []
    acq_file_paths = {
        rec['path']
        for rec in cat_files.values()
        if isinstance(rec, dict)
        and rec.get('acquisition_id') == acquisition_id
        and isinstance(rec.get('path'), str)
        and rec['path']
    }
    if not acq_file_paths:
        return []
    acquisitions_dir = Path(lib.state) / 'acquisitions'
    superseded: list[str] = []
    for other_aid, other_acq in cat_acquisitions.items():
        if other_aid == acquisition_id or not isinstance(other_acq, dict):
            continue
        if other_acq.get('work_id') != work_id:
            continue
        if is_licensed_library_context(other_acq):
            continue
        other_record = other_acq.get('record') if isinstance(other_acq.get('record'), dict) else {}
        if other_record.get('_intake_acquisition_id'):
            continue
        if _is_safe_id(other_aid):
            try:
                os.lstat(acquisitions_dir / (other_aid + '.json'))
                continue  # Canonical intake acquisition file exists; never treat as legacy placeholder.
            except FileNotFoundError:
                pass
            except OSError:
                continue
        if (
            other_acq.get('provider') != current_acq.get('provider')
            or other_acq.get('provider_id') != current_acq.get('provider_id')
        ):
            continue
        if any(isinstance(rec, dict) and rec.get('acquisition_id') == other_aid for rec in cat_files.values()):
            continue
        other_files = other_record.get('files') if isinstance(other_record.get('files'), list) else []
        other_paths = {
            item['path']
            for item in other_files
            if isinstance(item, dict) and isinstance(item.get('path'), str) and item['path']
        }
        if not other_paths or not (other_paths <= acq_file_paths):
            continue
        other_store = store['acquisitions'].get(other_aid)
        if isinstance(other_store, dict) and other_store.get('permission') == LOCAL_ONLY:
            if acquisition_id not in _str_list(other_store.get('covered_acquisition_ids')):
                continue
        superseded.append(other_aid)
    return superseded


def _set_acquisition_permission_locked(
    lib,
    cat: dict,
    acquisition_id: str,
    normalized_permission: str,
    *,
    normalized_reason: str,
    normalized_origin: str,
    confirm_less_restrictive: bool,
    expected_version: int | None,
    linked_works: list[str],
    source_identity: str | None,
    acquisition: dict | None,
    actor: str,
    confirmed_override: bool,
    inferred_licensed_default: bool,
    _initial_pdf_choice: bool = False,
) -> dict:
    cat_works = _catalog_mapping(cat, 'works')
    cat_acq = _catalog_mapping(cat, 'acquisitions').get(acquisition_id)
    store = _read_store(lib.state)
    _flush_pending_history(lib.state, store, persist_clear=True)
    by_work = _acquisitions_by_work(cat)
    files_by_work = _files_by_work(cat)
    current = _acquisition_permission_from_store(
        lib,
        store,
        cat,
        acquisition_id,
        work_ids=linked_works,
        acquisition=acquisition,
        acquisitions_by_work=by_work,
        files_by_work=files_by_work,
    )
    _check_expected_version(current, expected_version)
    unrecorded_non_licensed_pdf = (
        _initial_pdf_choice
        and not confirmed_override
        and not linked_works
        and not current['recorded']
        and current.get('inferred_pdf_default') is True
        and not current.get('inferred_licensed_default')
        and not is_licensed_library_context(acquisition)
        and not is_licensed_library_context(cat_acq)
    )
    less_restrictive = (
        False
        if unrecorded_non_licensed_pdf
        else (
            is_less_restrictive(current['permission'], normalized_permission)
            or bool(confirmed_override and normalized_permission == EXTERNAL_ALLOWED)
        )
    )
    if less_restrictive and not confirm_less_restrictive:
        raise PermissionConfirmationRequiredError(
            'Changing a source from Local only to External AI allowed is less restrictive '
            'and requires explicit confirmation after checking the source’s license or terms.'
        )
    timestamp = now()
    prior_acq = store['acquisitions'].get(acquisition_id) or {}
    version_floor = max(
        current['version'],
        prior_acq.get('version', 0),
        *(
            _work_revision(store, wid, by_work.get(wid, []), files_by_work.get(wid, []))
            for wid in linked_works
            if wid in cat_works
        ),
    )
    next_version = version_floor + 1
    record = {
        'permission': normalized_permission,
        'reason': normalized_reason,
        'origin': normalized_origin,
        'version': next_version,
        'confirmed_less_restrictive': less_restrictive,
        'inferred_licensed_default': bool(inferred_licensed_default and normalized_permission == LOCAL_ONLY),
        'created_at': prior_acq.get('created_at') or current.get('created_at') or timestamp,
        'updated_at': timestamp,
        'acquisition_id': acquisition_id,
        **({'source_identity': source_identity or prior_acq.get('source_identity')}
           if (source_identity or prior_acq.get('source_identity')) else {}),
        **({'confirmed_at': timestamp} if less_restrictive else {}),
    }
    store['acquisitions'][acquisition_id] = copy.deepcopy(record)
    synced_aids = [acquisition_id]
    for wid in linked_works:
        if wid in cat_works:
            prior_work = store['works'].get(wid) or {}
            superseded_aids = (
                _superseded_legacy_acquisitions(lib, cat, store, wid, acquisition_id)
                if normalized_permission == EXTERNAL_ALLOWED
                else []
            )
            for legacy_aid in superseded_aids:
                prior_legacy = store['acquisitions'].get(legacy_aid) or {}
                store['acquisitions'][legacy_aid] = {
                    **copy.deepcopy(record),
                    'acquisition_id': legacy_aid,
                    **({'source_identity': prior_legacy['source_identity']} if prior_legacy.get('source_identity') else {}),
                }
                if legacy_aid not in synced_aids:
                    synced_aids.append(legacy_aid)
            if normalized_permission == EXTERNAL_ALLOWED:
                # Never carry forward coverage from a local_only work record or for another
                # acquisition whose own record is still local_only.
                prior_covered = (
                    {
                        *(prior_work.get('covered_acquisition_ids') or []),
                        *([prior_work['acquisition_id']] if isinstance(prior_work.get('acquisition_id'), str) else []),
                    }
                    if prior_work.get('permission') == EXTERNAL_ALLOWED
                    else set()
                )
                covered = sorted(
                    {
                        aid
                        for aid in prior_covered
                        if not (
                            isinstance(store['acquisitions'].get(aid), dict)
                            and store['acquisitions'][aid].get('permission') == LOCAL_ONLY
                        )
                    }
                    | {acquisition_id, *superseded_aids}
                )
            else:
                covered = [acquisition_id]
            acq_files_list = (
                acquisition.get('files')
                if isinstance(acquisition, dict) and isinstance(acquisition.get('files'), list)
                else (
                    acquisition['record'].get('files')
                    if isinstance(acquisition, dict)
                    and isinstance(acquisition.get('record'), dict)
                    and isinstance(acquisition['record'].get('files'), list)
                    else None
                )
            )
            pdf_coverage = (
                _pdf_coverage_fields(
                    files_by_work.get(wid, []),
                    prior_work,
                    allowed_acquisition_ids={acquisition_id, *superseded_aids},
                    acquisition_files=acq_files_list,
                )
                if normalized_permission == EXTERNAL_ALLOWED
                else {}
            )
            store['works'][wid] = {
                **copy.deepcopy(record),
                'work_id': wid,
                'covered_acquisition_ids': covered,
                **pdf_coverage,
            }
    _commit_store_and_history(
        lib.state,
        store,
        {
            'target_scope': 'acquisition',
            'target_id': acquisition_id,
            'work_ids': linked_works,
            'acquisition_ids': synced_aids,
            'previous_permission': current['permission'],
            'permission': normalized_permission,
            'reason': normalized_reason,
            'origin': normalized_origin,
            'confirmed_less_restrictive': less_restrictive,
            'version': next_version,
            'actor': actor,
            'created_at': timestamp,
        },
    )
    saved_acquisition = _decorate(store['acquisitions'][acquisition_id])
    effective = _acquisition_permission_from_store(
        lib,
        store,
        cat,
        acquisition_id,
        work_ids=linked_works,
        acquisition=acquisition,
        acquisitions_by_work=by_work,
        files_by_work=files_by_work,
    )
    if effective['permission'] != saved_acquisition['permission']:
        effective = {
            **effective,
            'saved_acquisition_permission': saved_acquisition,
        }
    return effective


def set_acquisition_permission(
    lib,
    acquisition_id: str,
    permission: str,
    *,
    reason: str,
    origin: str = 'user_choice',
    confirm_less_restrictive: bool = False,
    expected_version: int | None = None,
    work_ids: list[str] | None = None,
    source_identity: str | None = None,
    acquisition: dict | None = None,
    actor: str = 'user',
    locked: bool = False,
    confirmed_override: bool = False,
    inferred_licensed_default: bool = False,
    _initial_pdf_choice: bool = False,
) -> dict:
    """Durably update AI processing permission for an acquisition and any linked works."""
    _require_safe_id(acquisition_id, 'acquisition identifier')
    normalized_permission = normalize_permission(permission)
    normalized_origin = normalize_origin(origin, default='user_choice')
    normalized_reason = normalize_reason(reason, required=True)
    if type(confirm_less_restrictive) is not bool:
        raise ValueError('confirm_less_restrictive must be true or false.')
    _assert_ordinary_state(lib.state)
    if locked or normalized_permission != LOCAL_ONLY:
        with nullcontext() if locked else writer(lib.state):
            cat = _catalog_for(lib)
            cat_works = _catalog_mapping(cat, 'works')
            cat_acquisitions = _catalog_mapping(cat, 'acquisitions')
            resolved_acq = _load_acquisition_for_permission(lib, acquisition_id, cat_acquisitions, acquisition)
            linked_works = _collect_linked_works_for_acquisition(
                acquisition_id, cat_works, cat_acquisitions, work_ids=work_ids, acquisition=resolved_acq
            )
            if locked and normalized_permission == LOCAL_ONLY:
                needed = sorted({wid for wid in linked_works if wid in cat_works and _is_safe_id(wid)})
                _assert_write_locks_held(lib.state, needed)
            return _set_acquisition_permission_locked(
                lib,
                cat,
                acquisition_id,
                normalized_permission,
                normalized_reason=normalized_reason,
                normalized_origin=normalized_origin,
                confirm_less_restrictive=confirm_less_restrictive,
                expected_version=expected_version,
                linked_works=linked_works,
                source_identity=source_identity,
                acquisition=resolved_acq,
                actor=actor,
                confirmed_override=confirmed_override,
                inferred_licensed_default=inferred_licensed_default,
                _initial_pdf_choice=_initial_pdf_choice,
            )
    try:
        pre_cat = _catalog_for(lib)
        pre_works = _catalog_mapping(pre_cat, 'works')
        pre_acqs = _catalog_mapping(pre_cat, 'acquisitions')
        pre_acq = _load_acquisition_for_permission(lib, acquisition_id, pre_acqs, acquisition)
        locked_wids = sorted({
            wid
            for wid in _collect_linked_works_for_acquisition(
                acquisition_id, pre_works, pre_acqs, work_ids=work_ids, acquisition=pre_acq
            )
            if wid in pre_works and _is_safe_id(wid)
        })
    except (OSError, ValueError):
        locked_wids = sorted({wid for wid in (work_ids or []) if _is_safe_id(wid)})
    while True:
        with permission_write_guard(lib.state, locked_wids):
            with writer(lib.state):
                cat = _catalog_for(lib)
                cat_works = _catalog_mapping(cat, 'works')
                cat_acquisitions = _catalog_mapping(cat, 'acquisitions')
                resolved_acq = _load_acquisition_for_permission(lib, acquisition_id, cat_acquisitions, acquisition)
                linked_works = _collect_linked_works_for_acquisition(
                    acquisition_id, cat_works, cat_acquisitions, work_ids=work_ids, acquisition=resolved_acq
                )
                needed = sorted({wid for wid in linked_works if wid in cat_works and _is_safe_id(wid)})
                missing = [wid for wid in needed if wid not in locked_wids]
                if missing:
                    locked_wids = sorted(set(locked_wids) | set(missing))
                    continue
                return _set_acquisition_permission_locked(
                    lib,
                    cat,
                    acquisition_id,
                    normalized_permission,
                    normalized_reason=normalized_reason,
                    normalized_origin=normalized_origin,
                    confirm_less_restrictive=confirm_less_restrictive,
                    expected_version=expected_version,
                    linked_works=linked_works,
                    source_identity=source_identity,
                    acquisition=resolved_acq,
                    actor=actor,
                    confirmed_override=confirmed_override,
                    inferred_licensed_default=inferred_licensed_default,
                    _initial_pdf_choice=_initial_pdf_choice,
                )


def _acquisition_covered_by_work(work_perm: dict | None, acquisition_id: str) -> bool:
    if not isinstance(work_perm, dict):
        return False
    covered = set(work_perm.get('covered_acquisition_ids') or [])
    if isinstance(work_perm.get('acquisition_id'), str):
        covered.add(work_perm['acquisition_id'])
    return acquisition_id in covered


def plan_intake_initial_permission(
    lib,
    acquisition: dict,
    *,
    permission: str | None = None,
    reason: str | None = None,
    origin: str | None = None,
    confirm_less_restrictive: bool = False,
    catalog: dict | None = None,
    is_repeat_acquisition: bool = False,
) -> dict:
    """Resolve and validate initial intake AI permission without mutating durable state."""
    if type(confirm_less_restrictive) is not bool:
        raise ValueError('confirm_less_restrictive must be true or false.')
    context_perm = parse_context_permission(acquisition.get('ai_processing_permission'))
    explicit = permission is not None or context_perm is not None
    if permission is None and (reason is not None or origin is not None) and context_perm is None:
        raise ValueError('Supply --ai-permission when setting an AI permission reason or origin.')

    cat = _catalog_for(lib, catalog)
    cat_works = _catalog_mapping(cat, 'works')
    cat_acquisitions = _catalog_mapping(cat, 'acquisitions')
    store = _read_store(lib.state)
    linked_works = [
        wid
        for wid in _collect_linked_works_for_acquisition(
            acquisition['id'],
            cat_works,
            cat_acquisitions,
            acquisition=acquisition,
        )
        if wid in cat_works
    ]
    current = _acquisition_permission_from_store(
        lib,
        store,
        cat,
        acquisition['id'],
        work_ids=linked_works,
        acquisition=acquisition,
    )
    licensed_default = is_licensed_library_context(acquisition)
    has_pdf = acquisition_has_pdf(acquisition)
    acq_entry = store['acquisitions'].get(acquisition['id'])
    is_existing_acquisition = bool(is_repeat_acquisition or isinstance(acq_entry, dict))
    # On a repeat intake without a new explicit permission flag, preserve any already-recorded
    # or currently restricted durable permission rather than replaying historical intake context.
    if permission is None and is_existing_acquisition and (current['recorded'] or current['is_local_only']):
        return {'effective': current, 'write': None, 'linked_works': linked_works}
    explicitly_loosened_for_acq = (
        (isinstance(acq_entry, dict) and acq_entry.get('permission') == EXTERNAL_ALLOWED)
        or (
            bool(linked_works)
            and all(
                isinstance(store['works'].get(wid), dict)
                and store['works'][wid].get('permission') == EXTERNAL_ALLOWED
                and _acquisition_covered_by_work(store['works'][wid], acquisition['id'])
                for wid in linked_works
            )
        )
    )

    if not explicit:
        if licensed_default:
            if current['recorded'] and (current['is_local_only'] or explicitly_loosened_for_acq):
                return {'effective': current, 'write': None, 'linked_works': linked_works}
            effective = _decorate(None, inferred_licensed=True)
            return {
                'effective': effective,
                'write': {
                    'permission': LOCAL_ONLY,
                    'reason': LICENSED_LIBRARY_DEFAULT_REASON,
                    'origin': 'institutional_license',
                    'confirm_less_restrictive': False,
                    'actor': 'intake_default',
                    'inferred_licensed_default': True,
                    'initial_pdf_choice': False,
                },
                'linked_works': linked_works,
            }
        if has_pdf and not current['recorded']:
            raise PermissionRequiredError(
                'New PDF intakes require an AI processing permission when not inferred from '
                'a licensed library acquisition. Pass --ai-permission local-only or '
                '--ai-permission external-allowed, or supply acquisition context identifying '
                'the source’s license.'
            )
        return {'effective': current, 'write': None, 'linked_works': linked_works}

    chosen_permission = normalize_permission(
        permission if permission is not None else context_perm['permission']
    )
    chosen_origin = normalize_origin(
        origin if origin is not None else (
            context_perm['origin'] if context_perm else (
                'institutional_license' if (chosen_permission == LOCAL_ONLY and licensed_default) else 'user_choice'
            )
        ),
        default='user_choice',
    )
    default_reason = (
        LICENSED_LIBRARY_DEFAULT_REASON
        if chosen_permission == LOCAL_ONLY and chosen_origin == 'institutional_license'
        else DEFAULT_LOCAL_ONLY_REASON if chosen_permission == LOCAL_ONLY else DEFAULT_EXTERNAL_ALLOWED_REASON
    )
    if reason is not None:
        chosen_reason = normalize_reason(reason, required=True)
    elif context_perm is not None and context_perm.get('reason'):
        chosen_reason = normalize_reason(context_perm['reason'], required=True)
    else:
        chosen_reason = default_reason
    # Never let a historical confirm_less_restrictive saved on an existing acquisition record
    # authorize loosening away from a current local-only restriction without a new confirmation.
    allow_context_confirm = not is_existing_acquisition
    effective_confirm = confirm_less_restrictive or bool(
        allow_context_confirm and context_perm and context_perm.get('confirm_less_restrictive')
    )
    # Check whether overriding an existing recorded local-only record or a licensed-library default.
    # Answering the initial intake question for an unrecorded, non-licensed, unlinked PDF is an initial choice.
    initial_pdf_choice = (
        has_pdf
        and not linked_works
        and not current['recorded']
        and not licensed_default
        and not current.get('inferred_licensed_default')
        and current.get('inferred_pdf_default') is True
    )
    has_existing_restriction = (
        (current['is_local_only'] and not initial_pdf_choice)
        or (licensed_default and not explicitly_loosened_for_acq)
    )
    baseline_permission = LOCAL_ONLY if has_existing_restriction else EXTERNAL_ALLOWED
    overriding_baseline = is_less_restrictive(baseline_permission, chosen_permission)
    if overriding_baseline and not effective_confirm:
        raise PermissionConfirmationRequiredError(
            'Changing a source from Local only to External AI allowed is less restrictive '
            'and requires explicit confirmation after checking the source’s license or terms.'
        )
    acquisition_already_covered = (
        isinstance(acq_entry, dict)
        and acq_entry.get('permission') == chosen_permission
        and (acq_entry.get('origin') or 'user_choice') == chosen_origin
        and (acq_entry.get('reason') or '') == chosen_reason
    ) or (
        bool(linked_works)
        and all(
            isinstance(store['works'].get(wid), dict)
            and _acquisition_covered_by_work(store['works'][wid], acquisition['id'])
            for wid in linked_works
        )
        and not (licensed_default and chosen_permission == EXTERNAL_ALLOWED and not explicitly_loosened_for_acq)
    )
    if (
        acquisition_already_covered
        and not overriding_baseline
        and current['recorded']
        and current['permission'] == chosen_permission
        and current['origin'] == chosen_origin
        and current['reason'] == chosen_reason
    ):
        return {'effective': current, 'write': None, 'linked_works': linked_works}
    preview = _decorate(
        {
            'permission': chosen_permission,
            'reason': chosen_reason,
            'origin': chosen_origin,
            'version': current['version'] + 1,
            'confirmed_less_restrictive': overriding_baseline,
        }
    )
    return {
        'effective': preview,
        'write': {
            'permission': chosen_permission,
            'reason': chosen_reason,
            'origin': chosen_origin,
            'confirm_less_restrictive': effective_confirm,
            'confirmed_override': overriding_baseline,
            'actor': 'intake',
            'initial_pdf_choice': initial_pdf_choice,
        },
        'linked_works': linked_works,
    }


def set_intake_initial_permission(
    lib,
    acquisition: dict,
    *,
    permission: str | None = None,
    reason: str | None = None,
    origin: str | None = None,
    confirm_less_restrictive: bool = False,
    locked: bool = False,
    is_repeat_acquisition: bool = False,
) -> dict:
    """Apply explicit or safe-default AI processing permission when creating an intake."""
    _assert_ordinary_state(lib.state)
    if locked:
        plan = plan_intake_initial_permission(
            lib,
            acquisition,
            permission=permission,
            reason=reason,
            origin=origin,
            confirm_less_restrictive=confirm_less_restrictive,
            is_repeat_acquisition=is_repeat_acquisition,
        )
        if plan['write'] is None:
            return plan['effective']
        spec = plan['write']
        return set_acquisition_permission(
            lib,
            acquisition['id'],
            spec['permission'],
            reason=spec['reason'],
            origin=spec['origin'],
            confirm_less_restrictive=spec['confirm_less_restrictive'],
            confirmed_override=bool(spec.get('confirmed_override', False)),
            inferred_licensed_default=bool(spec.get('inferred_licensed_default', False)),
            work_ids=plan['linked_works'],
            source_identity=acquisition.get('identity'),
            acquisition=acquisition,
            actor=spec['actor'],
            locked=True,
            _initial_pdf_choice=bool(spec.get('initial_pdf_choice')),
        )
    pre_plan = plan_intake_initial_permission(
        lib,
        acquisition,
        permission=permission,
        reason=reason,
        origin=origin,
        confirm_less_restrictive=confirm_less_restrictive,
        is_repeat_acquisition=is_repeat_acquisition,
    )
    locked_wids = (
        sorted({wid for wid in pre_plan['linked_works'] if _is_safe_id(wid)})
        if pre_plan['write'] and pre_plan['write']['permission'] == LOCAL_ONLY
        else []
    )
    while True:
        with permission_write_guard(lib.state, locked_wids):
            with writer(lib.state):
                plan = plan_intake_initial_permission(
                    lib,
                    acquisition,
                    permission=permission,
                    reason=reason,
                    origin=origin,
                    confirm_less_restrictive=confirm_less_restrictive,
                    is_repeat_acquisition=is_repeat_acquisition,
                )
                if plan['write'] is None:
                    return plan['effective']
                spec = plan['write']
                if spec['permission'] == LOCAL_ONLY:
                    needed = sorted({wid for wid in plan['linked_works'] if _is_safe_id(wid)})
                    missing = [wid for wid in needed if wid not in locked_wids]
                    if missing:
                        locked_wids = sorted(set(locked_wids) | set(missing))
                        continue
                return set_acquisition_permission(
                    lib,
                    acquisition['id'],
                    spec['permission'],
                    reason=spec['reason'],
                    origin=spec['origin'],
                    confirm_less_restrictive=spec['confirm_less_restrictive'],
                    confirmed_override=bool(spec.get('confirmed_override', False)),
                    inferred_licensed_default=bool(spec.get('inferred_licensed_default', False)),
                    work_ids=plan['linked_works'],
                    source_identity=acquisition.get('identity'),
                    acquisition=acquisition,
                    actor=spec['actor'],
                    locked=True,
                    _initial_pdf_choice=bool(spec.get('initial_pdf_choice')),
                )


def _binding_would_restrict(
    store: dict,
    acquisition_id: str,
    work_id: str,
    acquisition_record: dict | None,
) -> bool:
    acq_perm = store['acquisitions'].get(acquisition_id)
    work_perm = store['works'].get(work_id)
    if isinstance(work_perm, dict):
        if work_perm.get('permission') == LOCAL_ONLY:
            return False
        covered = set(work_perm.get('covered_acquisition_ids') or [])
        if isinstance(work_perm.get('acquisition_id'), str):
            covered.add(work_perm['acquisition_id'])
        if isinstance(acq_perm, dict) and acq_perm.get('permission') == LOCAL_ONLY:
            return acquisition_id not in covered or int(acq_perm.get('version', 0)) > int(work_perm.get('version', 0))
        if (
            acq_perm is None
            and acquisition_record is not None
            and (is_licensed_library_context(acquisition_record) or acquisition_has_pdf(acquisition_record))
            and acquisition_id not in covered
        ):
            return True
        return False
    if isinstance(acq_perm, dict):
        return acq_perm.get('permission') == LOCAL_ONLY
    return bool(
        acquisition_record is not None
        and (is_licensed_library_context(acquisition_record) or acquisition_has_pdf(acquisition_record))
    )


def restrictive_bind_work_ids(
    lib,
    bindings,
    *,
    existing_work_ids: set[str] | None = None,
    store: dict | None = None,
) -> list[str]:
    """Return sorted work IDs that would receive a new local-only restriction during binding."""
    active_store = store if store is not None else _read_store(lib.state)
    needed: set[str] = set()
    for acquisition_id, work_id, acquisition_record in bindings:
        if not isinstance(acquisition_id, str) or not acquisition_id or not _is_safe_id(work_id):
            continue
        if existing_work_ids is not None and work_id not in existing_work_ids:
            continue
        if _binding_would_restrict(active_store, acquisition_id, work_id, acquisition_record):
            needed.add(work_id)
    return sorted(needed)


def bind_acquisition_to_work(
    lib,
    acquisition_id: str,
    work_id: str,
    *,
    acquisition_record: dict | None = None,
    catalog: dict | None = None,
    acquisitions_by_work: dict[str, list[dict]] | None = None,
    store: dict | None = None,
    locked: bool = False,
    require_write_lock: bool = True,
) -> dict | None:
    """Attach a durable acquisition AI permission to its indexed work ID without weakening it."""
    if not isinstance(acquisition_id, str) or not acquisition_id or not isinstance(work_id, str) or not work_id:
        return None
    _assert_ordinary_state(lib.state)
    dispatch_ctx = (
        permission_write_guard(lib.state, [work_id])
        if (not locked and _is_safe_id(work_id))
        else nullcontext()
    )
    with dispatch_ctx:
        with nullcontext() if locked else writer(lib.state):
            active_store = store if (store is not None and locked) else _read_store(lib.state)
            if (
                locked
                and require_write_lock
                and _is_safe_id(work_id)
                and _binding_would_restrict(active_store, acquisition_id, work_id, acquisition_record)
            ):
                _assert_write_locks_held(lib.state, [work_id])
            if active_store.get('pending_history'):
                _flush_pending_history(lib.state, active_store, persist_clear=True)
            acq_perm = active_store['acquisitions'].get(acquisition_id)
            work_perm = active_store['works'].get(work_id)
            if acquisitions_by_work is not None:
                cat_acqs = acquisitions_by_work.get(work_id, [])
            else:
                try:
                    cat = _catalog_for(lib, catalog)
                    cat_acqs = _catalog_acquisitions_for_work(cat, work_id)
                except (OSError, ValueError):
                    cat_acqs = []
            work_rev = _work_revision(active_store, work_id, cat_acqs)
            if isinstance(acq_perm, dict):
                work_rev = max(work_rev, int(acq_perm.get('version', 0)))
            if isinstance(work_perm, dict):
                for covered_aid in _str_list(work_perm.get('covered_acquisition_ids')):
                    cov_rec = active_store['acquisitions'].get(covered_aid)
                    if isinstance(cov_rec, dict):
                        work_rev = max(work_rev, int(cov_rec.get('version', 0)))
            if isinstance(work_perm, dict):
                covered = set(work_perm.get('covered_acquisition_ids') or [])
                if isinstance(work_perm.get('acquisition_id'), str):
                    covered.add(work_perm['acquisition_id'])
                # Never weaken an existing local-only work record.
                if work_perm.get('permission') == LOCAL_ONLY:
                    return {**_decorate(work_perm), 'version': max(int(work_perm.get('version', 0)), work_rev)}
                # Never let a distinct restricted acquisition (or newer restriction) be silently dropped.
                if isinstance(acq_perm, dict) and acq_perm.get('permission') == LOCAL_ONLY:
                    if acquisition_id not in covered or int(acq_perm.get('version', 0)) > int(work_perm.get('version', 0)):
                        timestamp = now()
                        next_version = max(work_rev, int(work_perm.get('version', 0)), int(acq_perm.get('version', 0))) + 1
                        restricted_record = {
                            **copy.deepcopy(acq_perm),
                            'work_id': work_id,
                            'acquisition_id': acquisition_id,
                            'version': next_version,
                            'updated_at': timestamp,
                            'covered_acquisition_ids': sorted(covered | {acquisition_id}),
                        }
                        active_store['works'][work_id] = copy.deepcopy(restricted_record)
                        active_store['acquisitions'][acquisition_id] = copy.deepcopy(restricted_record)
                        _commit_store_and_history(
                            lib.state,
                            active_store,
                            {
                                'target_scope': 'work',
                                'target_id': work_id,
                                'work_ids': [work_id],
                                'acquisition_ids': [acquisition_id],
                                'previous_permission': work_perm.get('permission', EXTERNAL_ALLOWED),
                                'permission': LOCAL_ONLY,
                                'reason': restricted_record.get('reason', DEFAULT_LOCAL_ONLY_REASON),
                                'origin': restricted_record.get('origin', 'user_choice'),
                                'confirmed_less_restrictive': False,
                                'version': next_version,
                                'actor': 'acquisition_bind',
                                'created_at': timestamp,
                            },
                        )
                        return _decorate(active_store['works'][work_id])
                # Never let a distinct unrecorded licensed-library acquisition be silently overridden.
                if (
                    acq_perm is None
                    and acquisition_record is not None
                    and is_licensed_library_context(acquisition_record)
                    and acquisition_id not in covered
                ):
                    timestamp = now()
                    next_version = max(work_rev, int(work_perm.get('version', 0))) + 1
                    record = {
                        'permission': LOCAL_ONLY,
                        'reason': LICENSED_LIBRARY_DEFAULT_REASON,
                        'origin': 'institutional_license',
                        'version': next_version,
                        'confirmed_less_restrictive': False,
                        'inferred_licensed_default': True,
                        'created_at': timestamp,
                        'updated_at': timestamp,
                        'work_id': work_id,
                        'acquisition_id': acquisition_id,
                        'covered_acquisition_ids': sorted(covered | {acquisition_id}),
                    }
                    active_store['works'][work_id] = copy.deepcopy(record)
                    active_store['acquisitions'][acquisition_id] = copy.deepcopy(record)
                    _commit_store_and_history(
                        lib.state,
                        active_store,
                        {
                            'target_scope': 'work',
                            'target_id': work_id,
                            'work_ids': [work_id],
                            'acquisition_ids': [acquisition_id],
                            'previous_permission': work_perm.get('permission', EXTERNAL_ALLOWED),
                            'permission': LOCAL_ONLY,
                            'reason': LICENSED_LIBRARY_DEFAULT_REASON,
                            'origin': 'institutional_license',
                            'confirmed_less_restrictive': False,
                            'version': next_version,
                            'actor': 'intake_default',
                            'created_at': timestamp,
                        },
                    )
                    return _decorate(active_store['works'][work_id])
                return {**_decorate(work_perm), 'version': max(int(work_perm.get('version', 0)), work_rev)}
            if isinstance(acq_perm, dict):
                covered = sorted(set(acq_perm.get('covered_acquisition_ids') or []) | {acquisition_id})
                acq_version = int(acq_perm.get('version', 1))
                other_rev = max(
                    [0] + [
                        int(active_store['acquisitions'][a['id']].get('version', 0))
                        for a in cat_acqs
                        if isinstance(a.get('id'), str)
                        and a['id'] != acquisition_id
                        and isinstance(active_store['acquisitions'].get(a['id']), dict)
                    ]
                )
                bound_version = (
                    work_rev + 1
                    if acq_perm.get('permission') == LOCAL_ONLY and other_rev >= acq_version
                    else max(acq_version, work_rev)
                )
                try:
                    work_files_for_bind = _files_by_work(_catalog_for(lib, catalog)).get(work_id, [])
                except (OSError, ValueError):
                    work_files_for_bind = []
                acq_files_list = (
                    acquisition_record.get('files')
                    if isinstance(acquisition_record, dict) and isinstance(acquisition_record.get('files'), list)
                    else (
                        acquisition_record['record'].get('files')
                        if isinstance(acquisition_record, dict)
                        and isinstance(acquisition_record.get('record'), dict)
                        and isinstance(acquisition_record['record'].get('files'), list)
                        else None
                    )
                )
                pdf_coverage = (
                    _pdf_coverage_fields(
                        work_files_for_bind,
                        None,
                        allowed_acquisition_ids=set(covered),
                        acquisition_files=acq_files_list,
                    )
                    if acq_perm.get('permission') == EXTERNAL_ALLOWED
                    else {}
                )
                active_store['works'][work_id] = {
                    **copy.deepcopy(acq_perm),
                    'work_id': work_id,
                    'version': bound_version,
                    'covered_acquisition_ids': covered,
                    **pdf_coverage,
                }
                _commit_store_and_history(lib.state, active_store)
                return _decorate(active_store['works'][work_id])
            if acquisition_record is not None and is_licensed_library_context(acquisition_record):
                timestamp = now()
                next_version = work_rev + 1
                record = {
                    'permission': LOCAL_ONLY,
                    'reason': LICENSED_LIBRARY_DEFAULT_REASON,
                    'origin': 'institutional_license',
                    'version': next_version,
                    'confirmed_less_restrictive': False,
                    'inferred_licensed_default': True,
                    'created_at': timestamp,
                    'updated_at': timestamp,
                    'work_id': work_id,
                    'acquisition_id': acquisition_id,
                    'covered_acquisition_ids': [acquisition_id],
                }
                active_store['works'][work_id] = copy.deepcopy(record)
                active_store['acquisitions'][acquisition_id] = copy.deepcopy(record)
                _commit_store_and_history(
                    lib.state,
                    active_store,
                    {
                        'target_scope': 'work',
                        'target_id': work_id,
                        'work_ids': [work_id],
                        'acquisition_ids': [acquisition_id],
                        'previous_permission': LOCAL_ONLY,
                        'permission': LOCAL_ONLY,
                        'reason': LICENSED_LIBRARY_DEFAULT_REASON,
                        'origin': 'institutional_license',
                        'confirmed_less_restrictive': False,
                        'version': next_version,
                        'actor': 'intake_default',
                        'created_at': timestamp,
                    },
                )
                return _decorate(active_store['works'][work_id])
            return None


def carry_provenance_work_permission(
    lib,
    acquisition_id: str,
    work_id: str,
    *,
    acquisition_record: dict | None,
    catalog: dict,
    acquisitions_by_work: dict[str, list[dict]],
    store: dict,
    replaced_acquisition_ids: tuple[str, ...] | list[str] = (),
) -> dict | None:
    """Bind provenance acquisition_id while carrying unchanged PDF external_allowed coverage.

    Callers must already hold `permission_write_guard(lib.state, [work_id])` and `writer(lib.state)`.
    """
    result = bind_acquisition_to_work(
        lib,
        acquisition_id,
        work_id,
        acquisition_record=acquisition_record,
        catalog=catalog,
        acquisitions_by_work=acquisitions_by_work,
        store=store,
        locked=True,
        require_write_lock=True,
    )
    if acquisition_record is None or is_licensed_library_context(acquisition_record):
        return result
    active_store = _read_store(lib.state)
    work_perm = active_store['works'].get(work_id)
    acq_perm = active_store['acquisitions'].get(acquisition_id)
    work_files = _files_by_work(catalog).get(work_id, [])
    acq_files = (
        acquisition_record.get('files')
        if isinstance(acquisition_record.get('files'), list)
        else (
            acquisition_record['record'].get('files')
            if isinstance(acquisition_record.get('record'), dict)
            and isinstance(acquisition_record['record'].get('files'), list)
            else []
        )
    )
    prior_ext_acq = None
    for old_aid in replaced_acquisition_ids:
        cand = active_store['acquisitions'].get(old_aid)
        if isinstance(cand, dict) and cand.get('permission') == EXTERNAL_ALLOWED:
            prior_ext_acq = cand
            break
    if isinstance(work_perm, dict) and work_perm.get('permission') == LOCAL_ONLY:
        return {**_decorate(work_perm), 'version': _work_revision(active_store, work_id, acquisitions_by_work.get(work_id, []), work_files)}
    if isinstance(work_perm, dict) and work_perm.get('permission') == EXTERNAL_ALLOWED:
        # Only extend covered_acquisition_ids when every PDF in the work and new acquisition
        # already has matching verified coverage (same file ID or verified SHA-256).
        all_pdfs_covered = all(
            _pdf_file_covered_by_work(work_perm, rec)
            or (
                isinstance(rec.get('sha256'), str)
                and rec['sha256']
                and rec['sha256'] in set(_str_list(work_perm.get('covered_pdf_hashes')))
            )
            for rec in [*work_files, *acq_files]
            if isinstance(rec, dict) and _file_is_pdf(rec)
        )
        if all_pdfs_covered:
            covered = sorted(set(_str_list(work_perm.get('covered_acquisition_ids'))) | {acquisition_id})
            pdf_cov = _pdf_coverage_fields(
                work_files,
                work_perm,
                allowed_acquisition_ids=set(covered),
                acquisition_files=acq_files,
            )
            work_perm['covered_acquisition_ids'] = covered
            for key, val in pdf_cov.items():
                work_perm[key] = val
            if acq_perm is None and prior_ext_acq is not None:
                active_store['acquisitions'][acquisition_id] = {
                    **copy.deepcopy(prior_ext_acq),
                    'acquisition_id': acquisition_id,
                    'work_id': work_id,
                    'covered_acquisition_ids': covered,
                    'updated_at': now(),
                }
            _commit_store_and_history(lib.state, active_store)
            return _decorate(active_store['works'][work_id])
    elif work_perm is None and acq_perm is None and prior_ext_acq is not None:
        # Carry prior explicit acquisition approval when backfilling metadata on unchanged files.
        prior_hashes = set(_str_list(prior_ext_acq.get('covered_pdf_hashes')))
        all_pdfs_match = (
            not any(isinstance(rec, dict) and _file_is_pdf(rec) for rec in [*work_files, *acq_files])
            or all(
                isinstance(rec.get('sha256'), str) and rec['sha256'] in prior_hashes
                for rec in [*work_files, *acq_files]
                if isinstance(rec, dict) and _file_is_pdf(rec)
            )
        )
        if all_pdfs_match:
            covered = sorted(set(_str_list(prior_ext_acq.get('covered_acquisition_ids'))) | {acquisition_id})
            pdf_cov = _pdf_coverage_fields(
                work_files,
                prior_ext_acq,
                allowed_acquisition_ids=set(covered),
                acquisition_files=acq_files,
            )
            work_rev = _work_revision(active_store, work_id, acquisitions_by_work.get(work_id, []), work_files)
            carried = {
                **copy.deepcopy(prior_ext_acq),
                'acquisition_id': acquisition_id,
                'work_id': work_id,
                'version': max(int(prior_ext_acq.get('version', 1)), work_rev),
                'covered_acquisition_ids': covered,
                'updated_at': now(),
                **pdf_cov,
            }
            active_store['acquisitions'][acquisition_id] = copy.deepcopy(carried)
            active_store['works'][work_id] = copy.deepcopy(carried)
            _commit_store_and_history(lib.state, active_store)
            return _decorate(active_store['works'][work_id])
    return result


def permission_summary(lib, *, catalog: dict | None = None, store: dict | None = None) -> dict:
    """Cheap read-only summary of AI processing permissions across the library."""
    cat = _catalog_for(lib, catalog)
    perm_store = store if store is not None else _read_store(lib.state)
    works = _catalog_mapping(cat, 'works')
    by_work = _acquisitions_by_work(cat)
    files_by_work = _files_by_work(cat)
    unreadable_acqs = _has_unreconciled_unreadable_acquisitions(lib.state, cat)
    by_origin: dict[str, int] = {}
    local_only_ids: list[str] = []
    external_allowed_ids: list[str] = []
    for work_id in sorted(works):
        resolved = _work_permission_from_store(
            perm_store,
            cat,
            work_id,
            acquisitions_by_work=by_work,
            files_by_work=files_by_work,
            unreadable_acquisitions=unreadable_acqs,
        )
        origin = resolved['origin']
        by_origin[origin] = by_origin.get(origin, 0) + 1
        if resolved['is_local_only']:
            local_only_ids.append(work_id)
        else:
            external_allowed_ids.append(work_id)
    return {
        'total_books': len(works),
        'local_only_books': len(local_only_ids),
        'external_allowed_books': len(external_allowed_ids),
        'by_origin': by_origin,
        'local_only_work_ids': local_only_ids,
    }


def list_work_permissions(lib, *, catalog: dict | None = None, store: dict | None = None) -> list[dict]:
    cat = _catalog_for(lib, catalog)
    perm_store = store if store is not None else _read_store(lib.state)
    by_work = _acquisitions_by_work(cat)
    files_by_work = _files_by_work(cat)
    unreadable_acqs = _has_unreconciled_unreadable_acquisitions(lib.state, cat)
    items = []
    for work_id, work in sorted(
        _catalog_mapping(cat, 'works').items(),
        key=lambda pair: str((pair[1] if isinstance(pair[1], dict) else {}).get('title', '')).casefold(),
    ):
        items.append({
            'work_id': work_id,
            'title': work.get('title', work_id) if isinstance(work, dict) else work_id,
            **_work_permission_from_store(
                perm_store,
                cat,
                work_id,
                acquisitions_by_work=by_work,
                files_by_work=files_by_work,
                unreadable_acquisitions=unreadable_acqs,
            ),
        })
    return items


def review_coverage_summary(
    lib,
    works: dict | None = None,
    *,
    catalog: dict | None = None,
    local_only_ids: set[str] | list[str] | None = None,
) -> dict:
    """Honest AI metadata review coverage separating local-only skips from unreviewed eligible books."""
    cat = _catalog_for(lib, catalog)
    if works is not None:
        if not isinstance(works, dict):
            raise ValueError('Library catalog works must be a JSON object.')
        work_map = works
    else:
        work_map = _catalog_mapping(cat, 'works')
    if local_only_ids is None:
        restricted = local_only_work_ids(lib, catalog=cat) & set(work_map)
    else:
        restricted = set(local_only_ids) & set(work_map)
    eligible = set(work_map) - restricted

    ai_reviewed: set[str] = set()
    reviews_dir = Path(lib.state) / 'reviews'
    try:
        reviews_st = os.lstat(reviews_dir)
    except OSError:
        reviews_st = None
    if reviews_st is not None and not stat.S_ISLNK(reviews_st.st_mode) and stat.S_ISDIR(reviews_st.st_mode):
        for work_id in work_map:
            if not _is_safe_id(work_id):
                continue
            try:
                draft = _read_json_nofollow(reviews_dir / (work_id + '.json'), _MISSING, label='Review draft')
            except (OSError, ValueError):
                continue
            draft_status = draft.get('suggestion_status') if isinstance(draft, dict) else None
            if isinstance(draft_status, str) and draft_status in {'complete', 'partial'}:
                ai_reviewed.add(work_id)

    skipped_targets = 0
    intakes_dir = Path(lib.state) / 'intakes'
    try:
        intake_paths = _iter_json_dir(intakes_dir, label='Intake directory')
    except (OSError, ValueError):
        intake_paths = []
    for path in intake_paths:
        try:
            job = _read_json_nofollow(path, _MISSING, label='Intake record')
        except (OSError, ValueError):
            continue
        if not isinstance(job, dict):
            continue
        raw_targets = job.get('targets')
        if not isinstance(raw_targets, list):
            continue
        for target in raw_targets:
            if not isinstance(target, dict):
                continue
            target_status = target.get('status')
            target_work_id = target.get('work_id')
            target_attempts = target.get('attempts', 0)
            if target_status == 'skipped_local_only':
                skipped_targets += 1
            elif (
                target.get('scope') == 'work'
                and isinstance(target_work_id, str)
                and target_work_id in work_map
                and type(target_attempts) is int
                and target_attempts > 0
                and isinstance(target_status, str)
                and target_status in {'applied', 'no_change', 'needs_evidence', 'incomplete'}
            ):
                ai_reviewed.add(target_work_id)

    reviewed_eligible = ai_reviewed & eligible
    unreviewed_eligible = eligible - reviewed_eligible
    return {
        'total_books': len(work_map),
        'eligible_books': len(eligible),
        'ai_reviewed_books': len(reviewed_eligible),
        'eligible_unreviewed_books': len(unreviewed_eligible),
        'local_only_skipped_books': len(restricted),
        'local_only_skipped_targets': skipped_targets,
        'scope': (
            'External AI metadata review coverage only. Local-only sources are excluded from '
            'external AI review; manual editing and source verification remain available.'
        ),
    }
