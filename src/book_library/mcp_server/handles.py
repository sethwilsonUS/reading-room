"""Stateless HMAC-signed project handles and private search continuation snapshots.

All signing keys and ephemeral continuation snapshots stay strictly inside
``<library_root>/.library/mcp/``, outside Git and public packages.
"""
from __future__ import annotations

import base64
import contextlib
from dataclasses import dataclass
import datetime as dt
import fcntl
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
from typing import Any, Iterator

from ..work_record import Actor
from ..work_record.models import is_strict_int, validate_identifier
from .schemas import (
    MAX_PAGE_CHARS,
    MAX_PAGE_SIZE,
    MAX_TOKEN_CHARS,
    MIN_PAGE_CHARS,
    MCPToolError,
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


def _mcp_dir(lib) -> Path:
    _assert_ordinary_dir(lib.state, 'Library state directory')
    folder = lib.state / MCP_STATE_DIRNAME
    _assert_ordinary_dir(folder, 'MCP state directory')
    return folder


def _ensure_mcp_dir(lib) -> Path:
    _assert_ordinary_dir(lib.state, 'Library state directory')
    lib.state.mkdir(parents=True, exist_ok=True)
    folder = lib.state / MCP_STATE_DIRNAME
    _assert_ordinary_dir(folder, 'MCP state directory')
    folder.mkdir(mode=0o700, exist_ok=True)
    _assert_ordinary_dir(folder, 'MCP state directory')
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
    _assert_ordinary_file(lock_path, 'MCP signing lock')
    with lock_path.open('a+b') as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            key_path = folder / SIGNING_KEY_FILENAME
            _assert_ordinary_file(key_path, 'MCP signing key')
            if key_path.exists():
                raw = key_path.read_bytes()
                if len(raw) == SIGNING_KEY_BYTES:
                    return raw
                raise ValueError('Private MCP signing key is corrupted; remove .library/mcp/signing.key to regenerate handles.')
            secret = secrets.token_bytes(SIGNING_KEY_BYTES)
            fd, temp_name = tempfile.mkstemp(prefix='.signing.key.', dir=folder)
            try:
                os.chmod(temp_name, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(secret)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp_name, key_path)
            finally:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
            return secret
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_existing_signing_key(lib) -> bytes | None:
    folder = _mcp_dir(lib)
    key_path = folder / SIGNING_KEY_FILENAME
    if not key_path.exists() and not key_path.is_symlink():
        return None
    _assert_ordinary_file(key_path, 'MCP signing key')
    raw = key_path.read_bytes()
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
        decoded = json.loads(_b64url_decode(encoded_payload).decode('utf-8'))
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
    if payload['v'] != 1 or payload['k'] != 'project':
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
def _continuations_lock(lib, *, exclusive: bool) -> Iterator[Path]:
    folder = _ensure_mcp_dir(lib) if exclusive else _mcp_dir(lib)
    cont_dir = folder / CONTINUATIONS_DIRNAME
    if exclusive:
        _assert_ordinary_dir(cont_dir, 'MCP continuations directory')
        cont_dir.mkdir(mode=0o700, exist_ok=True)
        _assert_ordinary_dir(cont_dir, 'MCP continuations directory')
        lock_path = folder / CONTINUATIONS_LOCK_FILENAME
        _assert_ordinary_file(lock_path, 'MCP continuations lock')
        with lock_path.open('a+b') as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield cont_dir
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        return

    _assert_ordinary_dir(cont_dir, 'MCP continuations directory')
    lock_path = folder / CONTINUATIONS_LOCK_FILENAME
    if lock_path.is_symlink():
        raise ValueError('MCP continuations lock must be an ordinary file.')
    if not lock_path.exists():
        yield cont_dir
        return
    if not lock_path.is_file():
        raise ValueError('MCP continuations lock must be an ordinary file.')
    with lock_path.open('rb') as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
        try:
            yield cont_dir
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _prune_snapshots_unlocked(cont_dir: Path, *, now_ts: float) -> None:
    live: list[tuple[float, Path]] = []
    for child in cont_dir.iterdir():
        if child.name.startswith('.') or child.is_symlink() or not child.is_file() or child.suffix != '.json':
            continue
        try:
            stat_info = child.stat()
            raw = json.loads(child.read_text(encoding='utf-8'))
            raw_exp = raw.get('expires_at') if isinstance(raw, dict) else None
            if (
                not isinstance(raw_exp, (int, float))
                or isinstance(raw_exp, bool)
                or not math.isfinite(float(raw_exp))
            ):
                expires_at = 0.0
            else:
                expires_at = float(raw_exp)
        except (OSError, ValueError, TypeError):
            with contextlib.suppress(OSError):
                child.unlink()
            continue
        if expires_at <= now_ts:
            with contextlib.suppress(OSError):
                child.unlink()
        else:
            live.append((stat_info.st_mtime, child))
    if len(live) > MAX_CONTINUATION_SNAPSHOTS:
        live.sort(key=lambda item: (item[0], item[1].name))
        for _, victim in live[: len(live) - MAX_CONTINUATION_SNAPSHOTS]:
            with contextlib.suppress(OSError):
                victim.unlink()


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
    with _continuations_lock(lib, exclusive=True) as cont_dir:
        target = cont_dir / f'{snapshot_id}.json'
        fd, temp_name = tempfile.mkstemp(prefix='.snap.', dir=cont_dir)
        try:
            os.chmod(temp_name, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, target)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        _prune_snapshots_unlocked(cont_dir, now_ts=current)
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
    if payload['v'] != 1 or payload['k'] != 'search':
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
    with _continuations_lock(lib, exclusive=False) as cont_dir:
        if not cont_dir.exists():
            raise MCPToolError(
                'continuation_expired',
                'That search continuation has expired or is no longer available. Run search again.',
            )
        resolved_dir = cont_dir.resolve()
        target = (resolved_dir / f'{continuation.snapshot_id}.json').resolve()
        if target.parent != resolved_dir:
            raise MCPToolError('invalid_continuation', 'Invalid continuation snapshot path.')
        _assert_ordinary_file(target, 'MCP continuation snapshot')
        if not target.exists():
            raise MCPToolError(
                'continuation_expired',
                'That search continuation has expired or is no longer available. Run search again.',
            )
        try:
            raw = json.loads(target.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise MCPToolError(
                'continuation_expired',
                'That search continuation could not be read. Run search again.',
            ) from None
    if not isinstance(raw, dict) or raw.get('schema_version') != 1:
        raise MCPToolError('continuation_expired', 'That search continuation is invalid. Run search again.')
    if (
        raw.get('snapshot_id') != continuation.snapshot_id
        or raw.get('library_id') != continuation.library_id
        or raw.get('project_id') != continuation.project_id
        or raw.get('actor_id') != continuation.actor_id
    ):
        raise MCPToolError('continuation_scope_mismatch', 'That continuation snapshot does not match the project handle.')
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
    search_payload = raw.get('search_payload')
    if not isinstance(search_payload, dict):
        raise MCPToolError('continuation_expired', 'That search continuation is corrupted. Run search again.')
    direct = search_payload.get('direct')
    connections = search_payload.get('connections')
    if (
        not isinstance(search_payload.get('query'), str)
        or not isinstance(direct, list)
        or not isinstance(connections, list)
        or not all(isinstance(item, dict) for item in direct)
        or not all(isinstance(item, dict) for item in connections)
        or not isinstance(search_payload.get('warnings', []), list)
        or not isinstance(search_payload.get('coverage', {}), dict)
        or not isinstance(search_payload.get('filters', {}), dict)
        or not isinstance(search_payload.get('exact', True), bool)
        or not is_strict_int(search_payload.get('limit', 12))
        or not is_strict_int(search_payload.get('connections_limit', 5))
    ):
        raise MCPToolError('continuation_expired', 'That search continuation is corrupted. Run search again.')
    if continuation.direct_offset > len(direct) or continuation.connections_offset > len(connections):
        raise MCPToolError('invalid_continuation', 'Continuation offsets exceed the saved search result.')
    if continuation.connections_offset > 0 and continuation.direct_offset < len(direct):
        raise MCPToolError('invalid_continuation', 'Continuation offsets are inconsistent with direct results.')
    if continuation.direct_offset == len(direct) and continuation.connections_offset == len(connections):
        raise MCPToolError('invalid_continuation', 'Continuation points past the end of the saved search result.')
    return raw
