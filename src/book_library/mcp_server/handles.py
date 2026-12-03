"""Stateless HMAC-signed project handles and private search continuation snapshots.

All signing keys and ephemeral continuation snapshots stay strictly inside
``<library_root>/.library/mcp/``, outside Git and public packages.
"""
from __future__ import annotations

import base64
import contextlib
from dataclasses import dataclass
import datetime as dt
import errno
import fcntl
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time
from typing import Any, Iterator

from pydantic import ValidationError

from ..work_record import Actor
from ..work_record.models import is_strict_int, validate_identifier
from .schemas import (
    MAX_PAGE_CHARS,
    MAX_PAGE_SIZE,
    MAX_TOKEN_CHARS,
    MIN_PAGE_CHARS,
    MCPToolError,
    SearchFiltersInput,
    _assert_utf8_encodable,
    _reject_line_control_chars,
    _validate_query_text,
    search_hit_from_service,
)

MCP_STATE_DIRNAME = 'mcp'
SIGNING_KEY_FILENAME = 'signing.key'
SIGNING_LOCK_FILENAME = 'signing.lock'
CONTINUATIONS_DIRNAME = 'continuations'
CONTINUATIONS_LOCK_FILENAME = 'continuations.lock'

PROJECT_HANDLE_PREFIX = 'rrph1.'
CONTINUATION_HANDLE_PREFIX = 'rrct1.'

SIGNING_KEY_BYTES = 32
CONTINUATION_TTL_SECONDS = 24 * 60 * 60
MAX_CONTINUATION_SNAPSHOTS = 64

_BASE64URL_RE = re.compile(r'^[A-Za-z0-9_-]+$')
_SNAPSHOT_ID_RE = re.compile(r'^[a-f0-9]{32}$')


@dataclass(frozen=True)
class VerifiedProjectHandle:
    """Validated project scope and agent identity decoded from a server-issued handle."""

    library_id: str
    project_id: str
    actor: Actor
    issued_at: int
    issued_at_iso: str


@dataclass(frozen=True)
class SearchContinuation:
    """Validated continuation cursor decoded from a server-issued continuation handle."""

    library_id: str
    project_id: str
    actor_id: str
    snapshot_id: str
    direct_offset: int
    connections_offset: int
    page_index: int
    page_size: int
    max_chars: int


def _assert_ordinary_dir(path: Path, label: str) -> None:
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise ValueError(f'{label} must be an ordinary directory.')


def _assert_ordinary_file(path: Path, label: str) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f'{label} must be an ordinary file.')


def _fsync_dir(path: Path) -> None:
    """Flush directory entry changes (mkdir, rename, unlink) to stable storage."""
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    dir_fd = os.open(path, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f'Unsupported JSON constant: {token!r}')


def _open_regular_nofollow(path: Path, flags: int, label: str, *, mode: int = 0o600) -> int:
    """Open an ordinary file without following symlinks and verify `S_ISREG` on the fd."""
    _assert_ordinary_file(path, label)
    nonblock_flag = getattr(os, 'O_NONBLOCK', 0)
    open_flags = flags | getattr(os, 'O_NOFOLLOW', 0) | nonblock_flag
    try:
        fd = os.open(path, open_flags, mode)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
            raise ValueError(f'{label} must be an ordinary file.') from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'{label} must be an ordinary file.')
        if nonblock_flag and not (flags & nonblock_flag):
            current_flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            if current_flags & nonblock_flag:
                fcntl.fcntl(fd, fcntl.F_SETFL, current_flags & ~nonblock_flag)
    except Exception:
        os.close(fd)
        raise
    return fd


def _mkdir_durable(path: Path, *, mode: int | None = None, label: str) -> bool:
    """Create `path` (and missing ancestors), verify ordinary dir, and fsync created parents."""
    _assert_ordinary_dir(path, label)
    created_parents: list[Path] = []
    cursor = path
    while not cursor.exists() and cursor != cursor.parent:
        created_parents.append(cursor.parent)
        cursor = cursor.parent
    if mode is None:
        path.mkdir(parents=True, exist_ok=True)
    else:
        path.mkdir(mode=mode, parents=True, exist_ok=True)
    _assert_ordinary_dir(path, label)
    for parent in reversed(created_parents):
        _fsync_dir(parent)
    return bool(created_parents)


def _mcp_dir(lib) -> Path:
    _assert_ordinary_dir(lib.state, 'Library state directory')
    folder = lib.state / MCP_STATE_DIRNAME
    _assert_ordinary_dir(folder, 'MCP state directory')
    return folder


def _ensure_mcp_dir(lib) -> Path:
    _mkdir_durable(lib.state, label='Library state directory')
    folder = lib.state / MCP_STATE_DIRNAME
    _mkdir_durable(folder, mode=0o700, label='MCP state directory')
    return folder


def library_identity(lib) -> str:
    """Stable identifier binding handles to one local library directory."""
    resolved = str(Path(lib.root).expanduser().resolve())
    return hashlib.sha256(resolved.encode('utf-8')).hexdigest()[:24]


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _b64url_decode(text: str) -> bytes:
    if not text or not _BASE64URL_RE.fullmatch(text):
        raise ValueError('Invalid base64url segment.')
    padding = '=' * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
        allow_nan=False,
    ).encode('utf-8')


def _load_or_create_signing_key(lib) -> bytes:
    folder = _ensure_mcp_dir(lib)
    lock_path = folder / SIGNING_LOCK_FILENAME
    lock_existed = lock_path.exists()
    lock_fd = _open_regular_nofollow(lock_path, os.O_RDWR | os.O_CREAT, 'MCP signing lock', mode=0o600)
    with os.fdopen(lock_fd, 'r+b') as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if not lock_existed:
                _fsync_dir(folder)
            key_path = folder / SIGNING_KEY_FILENAME
            try:
                key_fd = _open_regular_nofollow(key_path, os.O_RDONLY, 'MCP signing key')
            except FileNotFoundError:
                key_fd = None
            if key_fd is not None:
                with os.fdopen(key_fd, 'rb') as key_stream:
                    raw = key_stream.read()
                if len(raw) == SIGNING_KEY_BYTES:
                    return raw
                raise ValueError('Private MCP signing key is corrupted; remove .library/mcp/signing.key to regenerate handles.')
            secret = secrets.token_bytes(SIGNING_KEY_BYTES)
            fd, temp_name = tempfile.mkstemp(prefix='.signing.key.', dir=folder)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(secret)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp_name, key_path)
                _fsync_dir(folder)
                _fsync_dir(lib.state)
            finally:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
            return secret
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_existing_signing_key(lib) -> bytes | None:
    folder = _mcp_dir(lib)
    key_path = folder / SIGNING_KEY_FILENAME
    try:
        key_fd = _open_regular_nofollow(key_path, os.O_RDONLY, 'MCP signing key')
    except FileNotFoundError:
        return None
    with os.fdopen(key_fd, 'rb') as key_stream:
        raw = key_stream.read()
    if len(raw) != SIGNING_KEY_BYTES:
        raise ValueError('Private MCP signing key is corrupted; remove .library/mcp/signing.key to regenerate handles.')
    return raw


def _sign_token(key: bytes, prefix: str, payload: dict[str, Any]) -> str:
    encoded_payload = _b64url_encode(_canonical_json_bytes(payload))
    signing_input = (prefix + encoded_payload).encode('ascii')
    signature = _b64url_encode(hmac.new(key, signing_input, hashlib.sha256).digest())
    return f'{prefix}{encoded_payload}.{signature}'


def _verify_signed_token(
    key: bytes | None,
    token: Any,
    *,
    prefix: str,
    error_code: str,
    error_message: str,
) -> dict[str, Any]:
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_CHARS:
        raise MCPToolError(error_code, error_message)
    if key is None or not token.startswith(prefix):
        raise MCPToolError(error_code, error_message)
    body = token[len(prefix):]
    parts = body.split('.')
    if len(parts) != 2:
        raise MCPToolError(error_code, error_message)
    encoded_payload, encoded_sig = parts
    if not _BASE64URL_RE.fullmatch(encoded_payload) or not _BASE64URL_RE.fullmatch(encoded_sig):
        raise MCPToolError(error_code, error_message)
    expected_sig = _b64url_encode(
        hmac.new(key, (prefix + encoded_payload).encode('ascii'), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(encoded_sig, expected_sig):
        raise MCPToolError(error_code, error_message)
    try:
        decoded = json.loads(
            _b64url_decode(encoded_payload).decode('utf-8'),
            parse_constant=_reject_json_constant,
        )
    except (ValueError, UnicodeDecodeError):
        raise MCPToolError(error_code, error_message) from None
    if not isinstance(decoded, dict):
        raise MCPToolError(error_code, error_message)
    return decoded


def issue_project_handle(
    lib,
    *,
    project_id: str,
    actor: Actor,
    now_ts: int | None = None,
) -> tuple[str, str]:
    """Issue a stateless, HMAC-signed project handle bound to library, project, and agent."""
    if actor.kind != 'agent':
        raise ValueError('MCP project handles must carry an agent actor.')
    cleaned_project_id = validate_identifier(project_id, 'project')
    issued_ts = int(time.time()) if now_ts is None else int(now_ts)
    issued_iso = dt.datetime.fromtimestamp(issued_ts, tz=dt.timezone.utc).isoformat()
    key = _load_or_create_signing_key(lib)
    payload = {
        'v': 1,
        'k': 'project',
        'lib': library_identity(lib),
        'pid': cleaned_project_id,
        'aid': actor.id,
        'aname': actor.name,
        'iat': issued_ts,
    }
    return _sign_token(key, PROJECT_HANDLE_PREFIX, payload), issued_iso


def verify_project_handle(lib, token: Any) -> VerifiedProjectHandle:
    """Verify signature, library binding, and payload fields of a project handle."""
    err_msg = 'Invalid or unrecognized project_handle. Call list_projects and open_project to obtain a valid handle.'
    key = _read_existing_signing_key(lib)
    payload = _verify_signed_token(
        key,
        token,
        prefix=PROJECT_HANDLE_PREFIX,
        error_code='invalid_project_handle',
        error_message=err_msg,
    )
    if set(payload.keys()) != {'v', 'k', 'lib', 'pid', 'aid', 'aname', 'iat'}:
        raise MCPToolError('invalid_project_handle', err_msg)
    if not is_strict_int(payload['v']) or payload['v'] != 1 or payload['k'] != 'project':
        raise MCPToolError('invalid_project_handle', err_msg)
    expected_lib = library_identity(lib)
    if not isinstance(payload['lib'], str) or not hmac.compare_digest(payload['lib'], expected_lib):
        raise MCPToolError(
            'invalid_project_handle',
            'That project_handle belongs to a different Reading Room library. Call open_project on this server.',
        )
    if not is_strict_int(payload['iat']) or payload['iat'] < 0:
        raise MCPToolError('invalid_project_handle', err_msg)
    try:
        cleaned_pid = validate_identifier(payload['pid'], 'project')
        actor = Actor(kind='agent', id=payload['aid'], name=payload['aname'])
        issued_iso = dt.datetime.fromtimestamp(payload['iat'], tz=dt.timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        raise MCPToolError('invalid_project_handle', err_msg) from None
    return VerifiedProjectHandle(
        library_id=expected_lib,
        project_id=cleaned_pid,
        actor=actor,
        issued_at=payload['iat'],
        issued_at_iso=issued_iso,
    )


@contextlib.contextmanager
def _continuations_write_lock(lib) -> Iterator[Path]:
    folder = _ensure_mcp_dir(lib)
    lock_path = folder / CONTINUATIONS_LOCK_FILENAME
    lock_existed = lock_path.exists()
    lock_fd = _open_regular_nofollow(lock_path, os.O_RDWR | os.O_CREAT, 'MCP continuations lock', mode=0o600)
    with os.fdopen(lock_fd, 'r+b') as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if not lock_existed:
                _fsync_dir(folder)
            cont_dir = folder / CONTINUATIONS_DIRNAME
            _mkdir_durable(cont_dir, mode=0o700, label='MCP continuations directory')
            yield cont_dir
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _prune_snapshots_unlocked(
    cont_dir: Path,
    *,
    now_ts: float,
    keep_name: str | None = None,
) -> bool:
    evictable: list[tuple[float, int, Path]] = []
    keep_present = False
    unlinked = False
    with os.scandir(cont_dir) as entries:
        for entry in entries:
            name = entry.name
            if name.startswith('.') or not name.endswith('.json') or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            if keep_name is not None and name == keep_name:
                keep_present = True
                continue
            child = Path(entry.path)
            try:
                snap_fd = _open_regular_nofollow(child, os.O_RDONLY, 'MCP continuation snapshot')
                with os.fdopen(snap_fd, 'rb') as stream:
                    stat_info = os.fstat(stream.fileno())
                    raw_bytes = stream.read()
            except (FileNotFoundError, OSError, ValueError):
                # Never unlink live files on transient OS errors (EMFILE/EACCES/EIO) or raced non-regular entries.
                continue
            try:
                raw_text = raw_bytes.decode('utf-8')
                raw = json.loads(raw_text, parse_constant=_reject_json_constant)
            except (UnicodeDecodeError, ValueError):
                try:
                    child.unlink()
                    unlinked = True
                except OSError:
                    pass
                continue
            raw_exp = raw.get('expires_at') if isinstance(raw, dict) else None
            is_expired = (
                not isinstance(raw_exp, (int, float))
                or isinstance(raw_exp, bool)
                or not math.isfinite(float(raw_exp))
                or float(raw_exp) <= now_ts
            )
            raw_created = raw.get('created_at') if isinstance(raw, dict) else None
            if (
                isinstance(raw_created, (int, float))
                and not isinstance(raw_created, bool)
                and math.isfinite(float(raw_created))
            ):
                created_at = float(raw_created)
            else:
                created_at = 0.0
            if is_expired:
                try:
                    child.unlink()
                    unlinked = True
                except OSError:
                    pass
            else:
                evictable.append((created_at, stat_info.st_mtime_ns, child))
    max_others = max(0, MAX_CONTINUATION_SNAPSHOTS - (1 if keep_present else 0))
    if len(evictable) > max_others:
        evictable.sort(key=lambda item: (item[0], item[1], item[2].name))
        for _, _, victim in evictable[: len(evictable) - max_others]:
            try:
                victim.unlink()
                unlinked = True
            except OSError:
                pass
    return unlinked


def save_search_snapshot(
    lib,
    *,
    project_id: str,
    actor_id: str,
    index_generation: str | None,
    search_payload: dict[str, Any],
    now_ts: float | None = None,
) -> str:
    """Persist a private, bounded search result snapshot for stateless pagination."""
    current = time.time() if now_ts is None else float(now_ts)
    snapshot_id = secrets.token_hex(16)
    record = {
        'schema_version': 1,
        'snapshot_id': snapshot_id,
        'library_id': library_identity(lib),
        'project_id': project_id,
        'actor_id': actor_id,
        'index_generation': index_generation,
        'created_at': current,
        'expires_at': current + CONTINUATION_TTL_SECONDS,
        'search_payload': search_payload,
    }
    raw_bytes = _canonical_json_bytes(record)
    with _continuations_write_lock(lib) as cont_dir:
        target = cont_dir / f'{snapshot_id}.json'
        fd, temp_name = tempfile.mkstemp(prefix='.snap.', dir=cont_dir)
        try:
            with os.fdopen(fd, 'wb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(raw_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, target)
            _fsync_dir(cont_dir)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        if _prune_snapshots_unlocked(cont_dir, now_ts=current, keep_name=target.name):
            _fsync_dir(cont_dir)
    return snapshot_id


def issue_search_continuation(
    lib,
    *,
    project_id: str,
    actor_id: str,
    snapshot_id: str,
    direct_offset: int,
    connections_offset: int,
    page_index: int,
    page_size: int,
    max_chars: int,
) -> str:
    """Issue a signed opaque continuation handle referencing a saved search snapshot."""
    if not _SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        raise ValueError('Invalid search continuation snapshot identifier.')
    key = _load_or_create_signing_key(lib)
    payload = {
        'v': 1,
        'k': 'search',
        'lib': library_identity(lib),
        'pid': project_id,
        'aid': actor_id,
        'sid': snapshot_id,
        'doff': direct_offset,
        'coff': connections_offset,
        'page': page_index,
        'psize': page_size,
        'mchars': max_chars,
    }
    return _sign_token(key, CONTINUATION_HANDLE_PREFIX, payload)


def verify_search_continuation(
    lib,
    token: Any,
    *,
    expected_project_id: str,
    expected_actor_id: str,
) -> SearchContinuation:
    """Verify continuation signature, fields, and project/actor scope binding."""
    err_msg = 'Invalid or unrecognized continuation handle. Run search again.'
    key = _read_existing_signing_key(lib)
    payload = _verify_signed_token(
        key,
        token,
        prefix=CONTINUATION_HANDLE_PREFIX,
        error_code='invalid_continuation',
        error_message=err_msg,
    )
    expected_keys = {'v', 'k', 'lib', 'pid', 'aid', 'sid', 'doff', 'coff', 'page', 'psize', 'mchars'}
    if set(payload.keys()) != expected_keys:
        raise MCPToolError('invalid_continuation', err_msg)
    if not is_strict_int(payload['v']) or payload['v'] != 1 or payload['k'] != 'search':
        raise MCPToolError('invalid_continuation', err_msg)
    expected_lib = library_identity(lib)
    if not isinstance(payload['lib'], str) or not hmac.compare_digest(payload['lib'], expected_lib):
        raise MCPToolError('invalid_continuation', 'That continuation handle belongs to a different Reading Room library.')
    sid = payload['sid']
    if not isinstance(sid, str) or not _SNAPSHOT_ID_RE.fullmatch(sid):
        raise MCPToolError('invalid_continuation', err_msg)
    for field_name in ('doff', 'coff', 'page', 'psize', 'mchars'):
        if not is_strict_int(payload[field_name]):
            raise MCPToolError('invalid_continuation', err_msg)
    doff = payload['doff']
    coff = payload['coff']
    page = payload['page']
    psize = payload['psize']
    mchars = payload['mchars']
    if (
        doff < 0
        or coff < 0
        or (doff + coff) < 1
        or page < 1
        or not (1 <= psize <= MAX_PAGE_SIZE)
        or not (MIN_PAGE_CHARS <= mchars <= MAX_PAGE_CHARS)
    ):
        raise MCPToolError('invalid_continuation', err_msg)
    pid = payload['pid']
    aid = payload['aid']
    if not isinstance(pid, str) or not isinstance(aid, str):
        raise MCPToolError('invalid_continuation', err_msg)
    if not hmac.compare_digest(pid, expected_project_id) or not hmac.compare_digest(aid, expected_actor_id):
        raise MCPToolError(
            'continuation_scope_mismatch',
            'That continuation handle does not belong to the supplied project_handle.',
        )
    return SearchContinuation(
        library_id=expected_lib,
        project_id=pid,
        actor_id=aid,
        snapshot_id=sid,
        direct_offset=doff,
        connections_offset=coff,
        page_index=page,
        page_size=psize,
        max_chars=mchars,
    )


def _has_illegal_multiline_control_chars(text: str) -> bool:
    return any((ord(ch) < 32 and ch not in ('\n', '\t')) or ord(ch) == 127 for ch in text)


def _validate_snapshot_search_payload(search_payload: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    corrupt_msg = 'That search continuation is corrupted. Run search again.'
    if not isinstance(search_payload, dict):
        raise MCPToolError('continuation_expired', corrupt_msg)
    query = search_payload.get('query')
    if not isinstance(query, str):
        raise MCPToolError('continuation_expired', corrupt_msg)
    try:
        _validate_query_text(query)
    except ValueError:
        raise MCPToolError('continuation_expired', corrupt_msg) from None

    focus = search_payload.get('focus')
    if focus is not None:
        if not isinstance(focus, str) or len(focus) > 160:
            raise MCPToolError('continuation_expired', corrupt_msg)
        try:
            _reject_line_control_chars(focus, 'Focus')
        except ValueError:
            raise MCPToolError('continuation_expired', corrupt_msg) from None

    mode = search_payload.get('mode')
    if mode is not None and mode not in ('focused', 'balanced', 'exploratory'):
        raise MCPToolError('continuation_expired', corrupt_msg)

    holdings_gap = search_payload.get('holdings_gap')
    if holdings_gap is not None:
        if not isinstance(holdings_gap, str) or _has_illegal_multiline_control_chars(holdings_gap):
            raise MCPToolError('continuation_expired', corrupt_msg)
        try:
            _assert_utf8_encodable(holdings_gap, 'Holdings gap')
        except ValueError:
            raise MCPToolError('continuation_expired', corrupt_msg) from None

    warnings_val = search_payload.get('warnings', [])
    if not isinstance(warnings_val, list) or not all(isinstance(item, str) for item in warnings_val):
        raise MCPToolError('continuation_expired', corrupt_msg)
    try:
        for item in warnings_val:
            _assert_utf8_encodable(item, 'Warning')
    except ValueError:
        raise MCPToolError('continuation_expired', corrupt_msg) from None

    coverage = search_payload.get('coverage', {})
    if not isinstance(coverage, dict):
        raise MCPToolError('continuation_expired', corrupt_msg)

    filters = search_payload.get('filters', {})
    if not isinstance(filters, dict) or not all(isinstance(v, str) for v in filters.values()):
        raise MCPToolError('continuation_expired', corrupt_msg)
    try:
        SearchFiltersInput.model_validate(filters)
    except ValidationError:
        raise MCPToolError('continuation_expired', corrupt_msg) from None

    exact = search_payload.get('exact', True)
    limit = search_payload.get('limit', 12)
    connections_limit = search_payload.get('connections_limit', 5)
    if (
        not isinstance(exact, bool)
        or not is_strict_int(limit)
        or not (1 <= limit <= 30)
        or not is_strict_int(connections_limit)
        or not (0 <= connections_limit <= 10)
    ):
        raise MCPToolError('continuation_expired', corrupt_msg)

    direct = search_payload.get('direct')
    connections = search_payload.get('connections')
    if (
        not isinstance(direct, list)
        or not isinstance(connections, list)
        or not all(isinstance(item, dict) for item in direct)
        or not all(isinstance(item, dict) for item in connections)
    ):
        raise MCPToolError('continuation_expired', corrupt_msg)

    try:
        for item in direct:
            search_hit_from_service(item, match_kind='direct')
        for item in connections:
            search_hit_from_service(item, match_kind='possible_connection')
    except (KeyError, TypeError, ValueError, ValidationError):
        raise MCPToolError('continuation_expired', corrupt_msg) from None

    return direct, connections


def _read_snapshot_raw_unlocked(cont_dir: Path, snapshot_id: str) -> Any:
    _assert_ordinary_dir(cont_dir, 'MCP continuations directory')
    if not cont_dir.exists():
        raise MCPToolError(
            'continuation_expired',
            'That search continuation has expired or is no longer available. Run search again.',
        )
    raw_target = cont_dir / f'{snapshot_id}.json'
    _assert_ordinary_file(raw_target, 'MCP continuation snapshot')
    resolved_dir = cont_dir.resolve()
    target = raw_target.resolve()
    if target.parent != resolved_dir:
        raise MCPToolError('invalid_continuation', 'Invalid continuation snapshot path.')
    try:
        snap_fd = _open_regular_nofollow(raw_target, os.O_RDONLY, 'MCP continuation snapshot')
    except FileNotFoundError:
        raise MCPToolError(
            'continuation_expired',
            'That search continuation has expired or is no longer available. Run search again.',
        ) from None
    try:
        with os.fdopen(snap_fd, 'rb') as stream:
            raw_text = stream.read().decode('utf-8')
        raw = json.loads(raw_text, parse_constant=_reject_json_constant)
        # Verify the entire decoded JSON tree is strictly finite and UTF-8 encodable
        # (rejects unpaired UTF-16 surrogates anywhere inside nested dicts/lists).
        json.dumps(raw, ensure_ascii=False, allow_nan=False).encode('utf-8')
    except (UnicodeDecodeError, UnicodeEncodeError, ValueError):
        raise MCPToolError(
            'continuation_expired',
            'That search continuation could not be read. Run search again.',
        ) from None
    return raw


def _read_snapshot_synchronized(lib, snapshot_id: str) -> Any:
    """Read a continuation snapshot safely against concurrent first-write lock creation."""
    folder = _mcp_dir(lib)
    cont_dir = folder / CONTINUATIONS_DIRNAME
    lock_path = folder / CONTINUATIONS_LOCK_FILENAME
    for _ in range(5):
        if lock_path.is_symlink():
            raise ValueError('MCP continuations lock must be an ordinary file.')
        if lock_path.exists():
            try:
                lock_fd = _open_regular_nofollow(lock_path, os.O_RDONLY, 'MCP continuations lock')
            except FileNotFoundError:
                continue
            with os.fdopen(lock_fd, 'rb') as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
                try:
                    return _read_snapshot_raw_unlocked(cont_dir, snapshot_id)
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        try:
            raw = _read_snapshot_raw_unlocked(cont_dir, snapshot_id)
        except MCPToolError as exc:
            if exc.code == 'continuation_expired' and (lock_path.exists() or lock_path.is_symlink()):
                # A writer initialized the lock while we saw a missing/in-flight file; retry under LOCK_SH.
                continue
            raise
        if lock_path.is_symlink():
            raise ValueError('MCP continuations lock must be an ordinary file.')
        if lock_path.exists():
            # A writer initialized the lock during our unlocked read; discard and retry under LOCK_SH.
            continue
        return raw
    if lock_path.is_symlink():
        raise ValueError('MCP continuations lock must be an ordinary file.')
    if lock_path.exists():
        lock_fd = _open_regular_nofollow(lock_path, os.O_RDONLY, 'MCP continuations lock')
        with os.fdopen(lock_fd, 'rb') as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
            try:
                return _read_snapshot_raw_unlocked(cont_dir, snapshot_id)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    return _read_snapshot_raw_unlocked(cont_dir, snapshot_id)


def load_search_snapshot(
    lib,
    continuation: SearchContinuation,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Load and validate the saved search snapshot referenced by `continuation`."""
    current = time.time() if now_ts is None else float(now_ts)
    if not _SNAPSHOT_ID_RE.fullmatch(continuation.snapshot_id):
        raise MCPToolError('invalid_continuation', 'Invalid continuation snapshot reference.')
    raw = _read_snapshot_synchronized(lib, continuation.snapshot_id)
    if not isinstance(raw, dict) or not is_strict_int(raw.get('schema_version')) or raw['schema_version'] != 1:
        raise MCPToolError('continuation_expired', 'That search continuation is invalid. Run search again.')
    if (
        raw.get('snapshot_id') != continuation.snapshot_id
        or raw.get('library_id') != continuation.library_id
        or raw.get('project_id') != continuation.project_id
        or raw.get('actor_id') != continuation.actor_id
    ):
        raise MCPToolError('continuation_scope_mismatch', 'That continuation snapshot does not match the project handle.')
    index_gen = raw.get('index_generation')
    if index_gen is not None:
        if not isinstance(index_gen, str):
            raise MCPToolError('continuation_expired', 'That search continuation is corrupted. Run search again.')
        try:
            _assert_utf8_encodable(index_gen, 'Index generation')
        except ValueError:
            raise MCPToolError('continuation_expired', 'That search continuation is corrupted. Run search again.') from None
    expires_at = raw.get('expires_at')
    if (
        not isinstance(expires_at, (int, float))
        or isinstance(expires_at, bool)
        or not math.isfinite(float(expires_at))
        or float(expires_at) <= current
    ):
        raise MCPToolError(
            'continuation_expired',
            'That search continuation has expired. Run search again.',
        )
    direct, connections = _validate_snapshot_search_payload(raw.get('search_payload'))
    if continuation.direct_offset > len(direct) or continuation.connections_offset > len(connections):
        raise MCPToolError('invalid_continuation', 'Continuation offsets exceed the saved search result.')
    if continuation.connections_offset > 0 and continuation.direct_offset < len(direct):
        raise MCPToolError('invalid_continuation', 'Continuation offsets are inconsistent with direct results.')
    if continuation.direct_offset == len(direct) and continuation.connections_offset == len(connections):
        raise MCPToolError('invalid_continuation', 'Continuation points past the end of the saved search result.')
    return raw
