"""Approved, incremental semantic search over the shared local library.

The frozen experiment remains untouched. Full-library vectors live in a separate
content-addressed SQLite cache; per-work semantic shards (USearch index + compact
window map) publish together via lightweight generation manifests so incremental
updates rewrite only changed books and share unchanged shards with the retained
rollback generation. Legacy monolithic generations remain readable and cleanly
upgradeable without repeat paid calls. Original books are never opened by this
module. All API requests go through the same persistent budget ledger as the pilot.
"""
from __future__ import annotations

from collections import OrderedDict
import contextlib
import contextvars
import errno
import hashlib
import heapq
import inspect
import json
import logging
import math
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

from . import openai_windowing
from . import semantic as provider
from .ai_permissions import (
    ExternalAIProhibitedError,
    is_external_semantic_engine,
    local_only_file_ids,
    local_only_work_ids,
)
from .budget import Budget
from .semantic_retention import (
    GENERATION,
    GENERATION_FORMAT,
    SHARD,
    SHARD_SCHEMA_VERSION,
    SNAPSHOT,
    SemanticJournalError,
    _fsync_dir,
    _generation_info,
    _is_owned_generation_child_name,
    _operation_path,
    _operations,
    _plain,
    _shard_files,
    begin_operation,
    finish_operation,
    is_sharded_generation,
    prune_locked,
    semantic_reader,
    validate_sharded_manifest,
)
from .storage import atomic_json, connect, now, open_sqlite, read_json, stable, uid, writer

SCHEMA_VERSION = 1
MAX_OPEN_WINDOW_SHARDS = 16
_CACHED_ONLY_QUERIES: contextvars.ContextVar[bool] = contextvars.ContextVar('semantic_cached_only_queries', default=False)
_ALLOW_PAID_QUERIES: contextvars.ContextVar[bool] = contextvars.ContextVar('semantic_allow_paid_queries', default=True)
_LAST_SEARCH_META: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar('semantic_last_search_meta', default=None)

SHARD_WINDOW_SCHEMA = '''
PRAGMA page_size=2048;
PRAGMA journal_mode=DELETE;
PRAGMA synchronous=FULL;
CREATE TABLE windows(
    ordinal INTEGER PRIMARY KEY,
    id TEXT UNIQUE,
    work_id TEXT,
    passage_id TEXT,
    section_id TEXT,
    text_hash TEXT,
    file_ids TEXT,
    char_start INTEGER,
    char_end INTEGER
);
CREATE INDEX window_hash ON windows(text_hash);
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
'''


class SemanticPaused(RuntimeError):
    """A caller stopped between requests; completed vectors remain reusable."""


class ExactGenerationChanged(RuntimeError):
    """The exact-text index changed while preparing a semantic build or estimate."""


class SemanticPermissionChanged(ValueError):
    """Source AI permission exclusions changed during semantic processing."""


class CachedQueryMissing(ValueError):
    """Cached-only semantic search found no stored vector and made no provider request."""


@contextlib.contextmanager
def cached_only_queries(enabled: bool = True):
    """Restrict semantic_library.search to already-cached query vectors in this context."""
    token = _CACHED_ONLY_QUERIES.set(bool(enabled))
    try:
        yield
    finally:
        _CACHED_ONLY_QUERIES.reset(token)


@contextlib.contextmanager
def paid_queries_allowed(allowed: bool = False):
    """Control whether semantic_library.search and shared paid OpenAI/budget paths may run in this context."""
    from .budget import paid_requests_allowed

    token = _ALLOW_PAID_QUERIES.set(bool(allowed))
    try:
        with paid_requests_allowed(bool(allowed)):
            yield
    finally:
        _ALLOW_PAID_QUERIES.reset(token)


@contextlib.contextmanager
def capture_search_meta():
    """Capture execution vs skip metadata from semantic_library.search within this context."""
    meta: dict[str, Any] = {}
    token = _LAST_SEARCH_META.set(meta)
    try:
        yield meta
    finally:
        _LAST_SEARCH_META.reset(token)


def _record_search_meta(**fields: Any) -> None:
    meta = _LAST_SEARCH_META.get()
    if meta is not None:
        meta.update(fields)


def _accepts_engine_kwarg(fn) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return True
    eng = params.get('engine')
    return eng is not None and eng.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def _continue_build(should_continue, *, engine=None):
    if should_continue is None:
        return
    keep_going = (
        should_continue(engine=engine)
        if (engine is not None and _accepts_engine_kwarg(should_continue))
        else should_continue()
    )
    if not keep_going:
        raise SemanticPaused('Semantic indexing paused before another request. Completed vectors are retained.')


def _valid_work_id_set(raw, *, allow_empty: bool = False) -> set[str] | None:
    if not isinstance(raw, list):
        return None
    if not raw and not allow_empty:
        return None
    if not all(isinstance(wid, str) and wid for wid in raw):
        return None
    return set(raw)


def _generation_work_ids(info, *, allow_empty: bool = False) -> set[str] | None:
    if not isinstance(info, dict):
        return None
    if is_sharded_generation(info):
        works = info.get('works')
        return _valid_work_id_set(list(works), allow_empty=allow_empty) if isinstance(works, dict) else None
    return _valid_work_id_set(info.get('work_ids'), allow_empty=allow_empty)


def _valid_file_bindings(raw) -> bool:
    return isinstance(raw, dict) and all(
        isinstance(fid, str)
        and bool(fid)
        and isinstance(binding, dict)
        and isinstance(binding.get('sha256'), str)
        and bool(binding.get('sha256'))
        for fid, binding in raw.items()
    )


def _generation_authorized_files(info) -> set[str] | None:
    if not isinstance(info, dict):
        return None
    raw_files = info.get('files')
    if not _valid_file_bindings(raw_files):
        return None
    result = set(raw_files)
    if 'authorized_files' in info:
        raw_auth = info['authorized_files']
        if not _valid_file_bindings(raw_auth):
            return None
        result.update(raw_auth)
    return result


def _settings(lib):
    from .public_config import read_settings, validate_semantic_config
    config = read_settings(lib.state)
    if 'semantic' not in config:
        return {}
    return validate_semantic_config(config['semantic'])


def _local_candidate_id(engine):
    from .local_embeddings import parse_local_candidate_engine
    return parse_local_candidate_engine(engine)


def _validate_engine(engine):
    if engine in ('local', 'openai'):
        return engine
    if isinstance(engine, str) and engine.startswith('local:'):
        cand_id = _local_candidate_id(engine)
        if cand_id:
            return f'local:{cand_id}'
    raise ValueError('Choose openai, local, or local:<candidate_id> semantic search.')


def _check_ordinary_dir_if_present(path: Path, label: str) -> None:
    """Raise ValueError if `path` exists as a symlink, non-directory, or is unreadable."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(f'{label} is unreadable.') from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f'{label} must be an ordinary directory.')


def _check_ordinary_file_if_present(path: Path, label: str) -> bool:
    """Return True if `path` exists as an ordinary regular file, False if absent, else raise ValueError."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ValueError(f'{label} is unreadable.') from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'{label} must not be a symbolic link.')
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f'{label} must be an ordinary regular file.')
    return True


def configure_engine(lib, engine, *, approval_evidence):
    """Record the user's explicit choice. This does not itself send source text."""
    engine = _validate_engine(engine)
    if not isinstance(approval_evidence, str) or not approval_evidence.strip():
        raise ValueError('Engine selection needs the user’s explicit authorization evidence.')
    if len(approval_evidence) > 4000:
        raise ValueError('Keep engine authorization evidence under 4000 characters.')
    if engine == 'openai':
        from .public_config import require_budget
        require_budget(lib.state)
    state_path = Path(lib.state)
    _check_ordinary_dir_if_present(state_path, 'Library state directory')
    _check_ordinary_file_if_present(state_path / 'writer.lock', 'Library writer lock')
    with writer(lib.state):
        from .local_embeddings import restricted_local_settings
        from .public_config import read_settings, validate_semantic_config
        config = read_settings(state_path)
        previous = validate_semantic_config(config.get('semantic', {}))
        # Validate downstream prerequisites BEFORE persisting config.json so failures leave it unchanged.
        restricted_local_settings(state_path)
        cat_path = state_path / 'catalog.json'
        has_catalog = _check_ordinary_file_if_present(cat_path, 'Library catalog')
        cat = lib._catalog() if has_catalog else {'works': {}, 'files': {}, 'acquisitions': {}}
        local_only_work_ids(lib, catalog=cat)
        selected = {**previous, 'engine': engine, 'enabled': True,
                    'full_build_approved': True, 'approval_evidence': approval_evidence.strip(),
                    'approved_at': now()}
        config['semantic'] = selected
        atomic_json(state_path / 'config.json', config)
        if has_catalog and refresh_acquisition_statuses(lib, cat):
            atomic_json(cat_path, cat)
        _fsync_dir(state_path)
    return status(lib)


def disable_engine(lib):
    """Stop future requests without erasing approvals, generations, or costs."""
    state_path = Path(lib.state)
    _check_ordinary_dir_if_present(state_path, 'Library state directory')
    _check_ordinary_file_if_present(state_path / 'writer.lock', 'Library writer lock')
    with writer(lib.state):
        from .local_embeddings import restricted_local_settings
        from .public_config import read_settings, validate_semantic_config
        config = read_settings(state_path)
        previous = validate_semantic_config(config.get('semantic', {}))
        restricted_local_settings(state_path)
        cat_path = state_path / 'catalog.json'
        has_catalog = _check_ordinary_file_if_present(cat_path, 'Library catalog')
        cat = lib._catalog() if has_catalog else None
        local_only_work_ids(lib, catalog=cat)
        config['semantic'] = {**previous, 'enabled': False, 'disabled_at': now()}
        atomic_json(state_path / 'config.json', config)
        _fsync_dir(state_path)
    return status(lib)


def _approved(lib, engine=None):
    from .public_config import is_semantic_approved
    settings = _settings(lib)
    if not is_semantic_approved(settings):
        raise ValueError('Full-library semantic indexing awaits an explicit engine choice and authorization.')
    selected = settings.get('engine')
    try:
        selected = _validate_engine(selected)
    except ValueError:
        raise ValueError('The requested engine does not match the approved library engine.') from None
    if engine is not None and engine != selected:
        raise ValueError('The requested engine does not match the approved library engine.')
    return selected, settings


def _root(lib) -> Path:
    return lib.state / 'semantic'


def _safe_path(root: Path, relative: Any) -> Path:
    if not isinstance(relative, str) or not relative:
        raise ValueError('Semantic generation path is missing.')
    rel_path = Path(relative)
    if rel_path.is_absolute():
        raise ValueError('Semantic generation path is outside its private state directory.')
    raw = root / rel_path
    # Reject symlinks anywhere along the relative path inside root.
    probe = root
    for part in rel_path.parts:
        if part in ('', '.', '..'):
            raise ValueError('Semantic generation path is outside its private state directory.')
        probe = probe / part
        if probe.is_symlink():
            raise ValueError('Semantic generation path must not be a symlink.')
    target = raw.resolve()
    if root.resolve() not in target.parents:
        raise ValueError('Semantic generation path is outside its private state directory.')
    return target


def _current(lib) -> dict[str, Any]:
    try:
        root = _root(lib)
        if root.is_symlink():
            return {}
        pointer = root / 'current.json'
        if pointer.is_symlink():
            return {}
        value = read_json(pointer, {})
        return value if isinstance(value, dict) else {}
    except (ValueError, OSError):
        return {}


def _expected_dimensions(info: dict[str, Any]) -> int | None:
    config = info.get('config', {}) if isinstance(info.get('config'), dict) else {}
    dims = config.get('dimensions') if isinstance(config.get('dimensions'), int) else info.get('dimensions')
    if type(dims) is int and dims > 0:
        return dims
    engine = info.get('engine')
    if engine == 'local':
        return provider.LOCAL_DIMENSIONS
    if engine == 'openai':
        return provider.OPENAI_DIMENSIONS
    return None


def _validate_semantic_root_path(lib, *, must_exist: bool = False) -> Path:
    """Validate library and semantic state directories before opening any lock file."""
    state = lib.state
    if state.is_symlink() or (state.exists() and not _plain(state, directory=True)):
        raise ValueError('Semantic state requires an ordinary directory.')
    if must_exist and not _plain(state, directory=True):
        raise ValueError('Semantic state directory is unavailable.')
    root = _root(lib)
    if root.is_symlink() or (root.exists() and not _plain(root, directory=True)):
        raise ValueError('Semantic state requires an ordinary directory.')
    if must_exist and not _plain(root, directory=True):
        raise ValueError('Semantic state directory is unavailable.')
    return root


class _ScanResistantDigestCache:
    """Bounded SHA-256 digest cache resistant to cyclic full-generation scan thrashing.

    Keys by canonical file path and verifies the full ``(dev, ino, size, mtime_ns,
    ctime_ns)`` stat identity on every lookup so modified files always rehash and
    overwrite stale path entries in place. Uses deterministic two-chance random
    eviction so repeated scans exceeding capacity retain most hits instead of
    suffering LRU thrashing, while new generations still turn over cleanly.
    """

    _SEED = 0x9E3779B97F4A7C15
    _MASK64 = (1 << 64) - 1

    def __init__(self) -> None:
        self._keys: list[str] = []
        self._refs: list[bool] = []
        self._entries: dict[str, tuple[int, tuple[int, int, int, int, int], str]] = {}
        self._rng = self._SEED

    def clear(self) -> None:
        self._keys.clear()
        self._refs.clear()
        self._entries.clear()
        self._rng = self._SEED

    def __len__(self) -> int:
        return len(self._entries)

    def _next_rand(self) -> int:
        s = self._rng
        s ^= (s >> 12) & self._MASK64
        s ^= (s << 25) & self._MASK64
        s ^= (s >> 27) & self._MASK64
        self._rng = s
        return ((s * 0x2545F4914F6CDD1D) & self._MASK64) >> 32

    def _evict_one(self) -> None:
        n = len(self._keys)
        if n == 0:
            return
        victim = self._next_rand() % n
        if self._refs[victim]:
            self._refs[victim] = False
            victim = self._next_rand() % n
            if self._refs[victim]:
                self._refs[victim] = False
        old_path = self._keys[victim]
        del self._entries[old_path]
        last_idx = n - 1
        if victim != last_idx:
            moved_path = self._keys[last_idx]
            moved_ref = self._refs[last_idx]
            _, moved_sig, moved_digest = self._entries[moved_path]
            self._keys[victim] = moved_path
            self._refs[victim] = moved_ref
            self._entries[moved_path] = (victim, moved_sig, moved_digest)
        self._keys.pop()
        self._refs.pop()

    def get(self, canonical: str, stat_sig: tuple[int, int, int, int, int]) -> str | None:
        item = self._entries.get(canonical)
        if item is None:
            return None
        idx, cached_sig, digest_hex = item
        if cached_sig != stat_sig:
            return None
        self._refs[idx] = True
        return digest_hex

    def put(
        self,
        canonical: str,
        stat_sig: tuple[int, int, int, int, int],
        digest_hex: str,
        max_size: int,
    ) -> None:
        if max_size <= 0:
            self.clear()
            return
        existing = self._entries.get(canonical)
        if existing is not None:
            idx = existing[0]
            self._entries[canonical] = (idx, stat_sig, digest_hex)
            self._refs[idx] = False
            while len(self._keys) > max_size:
                self._evict_one()
            return
        while len(self._keys) >= max_size:
            self._evict_one()
        idx = len(self._keys)
        self._keys.append(canonical)
        self._refs.append(False)
        self._entries[canonical] = (idx, stat_sig, digest_hex)


_SHA256_CACHE_MAX = 2048
_SHA256_RACY_WINDOW_NS = 2_000_000_000  # 2 s Git-style racy-clean guard
_SHA256_CACHE_LOCK = threading.Lock()
_SHA256_CACHE = _ScanResistantDigestCache()


def _open_ordinary_readonly(path: Path) -> tuple[int, os.stat_result]:
    """Open ``path`` once without following leaf symlinks or blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, getattr(errno, 'EMLINK', errno.ELOOP)}:
            raise ValueError('Expected an ordinary file for SHA-256 verification.') from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Expected an ordinary file for SHA-256 verification.')
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def _read_ordinary_header_and_size(path: Path, size: int = 16) -> tuple[bytes, int]:
    """Read up to ``size`` leading bytes and size of ordinary file ``path`` without blocking."""
    fd, st = _open_ordinary_readonly(path)
    try:
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b''.join(chunks), st.st_size
    finally:
        os.close(fd)


def _stream_sha256_fd(fd: int) -> str:
    """Return lowercase 64-hex SHA-256 streamed in 64 KiB chunks from an open fd."""
    hasher = hashlib.sha256()
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        hasher.update(chunk)
    return hasher.hexdigest()


def _file_sha256(path: Path) -> str:
    """Return lowercase 64-hex SHA-256 of ordinary file ``path`` streamed in 64 KiB chunks."""
    fd, _st = _open_ordinary_readonly(path)
    try:
        return _stream_sha256_fd(fd)
    finally:
        os.close(fd)


def _verified_file_sha256(path: Path) -> str:
    """Return SHA-256 of ordinary file ``path`` via a single-open racy-clean stat cache."""
    fd, st = _open_ordinary_readonly(path)
    try:
        # Canonicalize only parent directories; O_NOFOLLOW already guarantees the leaf is not a symlink.
        canonical = os.path.join(os.path.realpath(path.parent), path.name)
        stat_sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        now_ns = time.time_ns()
        # Only reuse or populate a cached digest once both ctime and mtime are outside the
        # 2 s racy-clean window (and never under negative clock skew) so same-tick swaps
        # neither hit nor poison the cache.
        if (
            (now_ns - st.st_ctime_ns) >= _SHA256_RACY_WINDOW_NS
            and (now_ns - st.st_mtime_ns) >= _SHA256_RACY_WINDOW_NS
        ):
            with _SHA256_CACHE_LOCK:
                cached = _SHA256_CACHE.get(canonical, stat_sig)
                if cached is not None:
                    return cached
        digest_hex = _stream_sha256_fd(fd)
        after_st = os.fstat(fd)
        after_now_ns = time.time_ns()
        after_sig = (
            after_st.st_dev,
            after_st.st_ino,
            after_st.st_size,
            after_st.st_mtime_ns,
            after_st.st_ctime_ns,
        )
        if (
            after_sig == stat_sig
            and (after_now_ns - after_st.st_ctime_ns) >= _SHA256_RACY_WINDOW_NS
            and (after_now_ns - after_st.st_mtime_ns) >= _SHA256_RACY_WINDOW_NS
        ):
            with _SHA256_CACHE_LOCK:
                _SHA256_CACHE.put(canonical, stat_sig, digest_hex, _SHA256_CACHE_MAX)
        return digest_hex
    finally:
        os.close(fd)


def _has_sqlite_sidecar(db_path: Path) -> bool:
    for suffix in ('-wal', '-journal'):
        sidecar = Path(f'{db_path}{suffix}')
        if sidecar.exists() or sidecar.is_symlink():
            return True
    return False


def _missing_cached_windows_by_work(
    sem_root: Path,
    sem_current: dict[str, Any],
    work_ids: set[str],
) -> dict[str, tuple[int, int]]:
    """Return ``{work_id: (missing_unique_hashes, total_unique_hashes)}`` read-only.

    Returns ``(1, 1)`` for any work whose window hashes or ``content.sqlite3``
    vector cache cannot be verified (e.g. restored library omitting vector cache
    or unreadable shard/cache DB), so callers conservatively budget cache growth
    while preserving zero credit for verified cached vectors.
    """
    if not work_ids:
        return {}
    if not _plain(sem_root, directory=True):
        return {wid: (1, 1) for wid in work_ids}
    expected_dims = _expected_dimensions(sem_current)
    if type(expected_dims) is not int or expected_dims <= 0:
        return {wid: (1, 1) for wid in work_ids}
    sem_cfg = sem_current.get('config')
    if not isinstance(sem_cfg, dict) or not sem_cfg:
        return {wid: (1, 1) for wid in work_ids}
    try:
        cache_dir = _safe_path(sem_root, f'cache/{provider.canonical_hash(sem_cfg)}')
    except (ValueError, TypeError):
        return {wid: (1, 1) for wid in work_ids}
    cache_db = cache_dir / 'content.sqlite3'
    if not _plain(cache_db) or _has_sqlite_sidecar(cache_db):
        return {wid: (1, 1) for wid in work_ids}
    try:
        if cache_db.lstat().st_size <= 0:
            return {wid: (1, 1) for wid in work_ids}
    except OSError:
        return {wid: (1, 1) for wid in work_ids}

    work_hashes: dict[str, set[str] | None] = {}
    if is_sharded_generation(sem_current):
        works_map = sem_current.get('works', {}) if isinstance(sem_current.get('works'), dict) else {}
        for wid in work_ids:
            entry = works_map.get(wid)
            if not isinstance(entry, dict):
                work_hashes[wid] = None
                continue
            expected_count = entry.get('windows')
            shard_id = entry.get('shard_id')
            expected_sha = entry.get('index_sha256')
            if (
                type(expected_count) is not int
                or expected_count <= 0
                or not isinstance(shard_id, str)
                or not SHARD.fullmatch(shard_id)
                or not isinstance(expected_sha, str)
                or not SNAPSHOT.fullmatch(expected_sha)
            ):
                work_hashes[wid] = None
                continue
            try:
                win_path = _safe_path(sem_root, entry.get('windows_file'))
            except ValueError:
                work_hashes[wid] = None
                continue
            if not _plain(win_path) or _has_sqlite_sidecar(win_path):
                work_hashes[wid] = None
                continue
            try:
                header, win_size = _read_ordinary_header_and_size(win_path, 16)
                if header != b'SQLite format 3\x00' or win_size <= 0:
                    work_hashes[wid] = None
                    continue
                if 'windows_bytes' in entry and (
                    type(entry['windows_bytes']) is not int or win_size != entry['windows_bytes']
                ):
                    work_hashes[wid] = None
                    continue
                with open_sqlite(win_path.as_uri() + '?mode=ro&immutable=1', uri=True) as wdb:
                    meta = dict(wdb.execute('SELECT key, value FROM metadata').fetchall())
                    if (
                        meta.get('shard_id') != shard_id
                        or meta.get('work_id') != wid
                        or meta.get('windows') != str(expected_count)
                        or meta.get('index_sha256') != expected_sha
                    ):
                        work_hashes[wid] = None
                        continue
                    row_count, distinct_ord, min_ord, max_ord, valid_ord_work = wdb.execute(
                        "SELECT count(*), count(DISTINCT ordinal), min(ordinal), max(ordinal), "
                        "sum(CASE WHEN typeof(ordinal)='integer' AND work_id=? THEN 1 ELSE 0 END) "
                        "FROM windows",
                        (wid,),
                    ).fetchone()
                    if (
                        row_count != expected_count
                        or distinct_ord != expected_count
                        or min_ord != 0
                        or max_ord != expected_count - 1
                        or valid_ord_work != expected_count
                    ):
                        work_hashes[wid] = None
                        continue
                    hashes: set[str] = set()
                    invalid_row = False
                    for row in wdb.execute('SELECT DISTINCT text_hash FROM windows'):
                        val = row[0]
                        if not isinstance(val, str) or not val:
                            invalid_row = True
                            break
                        hashes.add(val)
                expected_unique = entry.get('unique_text_hashes')
                if (
                    invalid_row
                    or not hashes
                    or (type(expected_unique) is int and expected_unique > 0 and len(hashes) != expected_unique)
                ):
                    work_hashes[wid] = None
                else:
                    work_hashes[wid] = hashes
            except (OSError, ValueError, sqlite3.Error):
                work_hashes[wid] = None
    else:
        expected_total = sem_current.get('windows')
        if type(expected_total) is not int or expected_total <= 0:
            return {wid: (1, 1) for wid in work_ids}
        try:
            win_path = _safe_path(sem_root, sem_current.get('windows_file'))
        except ValueError:
            return {wid: (1, 1) for wid in work_ids}
        if not _plain(win_path) or _has_sqlite_sidecar(win_path):
            return {wid: (1, 1) for wid in work_ids}
        try:
            header, win_size = _read_ordinary_header_and_size(win_path, 16)
            if header != b'SQLite format 3\x00' or win_size <= 0:
                return {wid: (1, 1) for wid in work_ids}
            with open_sqlite(win_path.as_uri() + '?mode=ro&immutable=1', uri=True) as wdb:
                row_count, distinct_ord, min_ord, max_ord, valid_ord = wdb.execute(
                    "SELECT count(*), count(DISTINCT ordinal), min(ordinal), max(ordinal), "
                    "sum(CASE WHEN typeof(ordinal)='integer' THEN 1 ELSE 0 END) FROM windows"
                ).fetchone()
                if (
                    row_count != expected_total
                    or distinct_ord != expected_total
                    or min_ord != 0
                    or max_ord != expected_total - 1
                    or valid_ord != expected_total
                ):
                    return {wid: (1, 1) for wid in work_ids}
                for wid in work_ids:
                    hashes = set()
                    invalid_row = False
                    for row in wdb.execute(
                        'SELECT DISTINCT text_hash FROM windows WHERE work_id=?', (wid,)
                    ):
                        val = row[0]
                        if not isinstance(val, str) or not val:
                            invalid_row = True
                            break
                        hashes.add(val)
                    work_hashes[wid] = None if (invalid_row or not hashes) else hashes
        except (OSError, ValueError, sqlite3.Error):
            return {wid: (1, 1) for wid in work_ids}

    all_hashes = {h for hs in work_hashes.values() if hs for h in hs}
    present_hashes: set[str] = set()
    try:
        with open_sqlite(cache_db.as_uri() + '?mode=ro&immutable=1', uri=True) as cdb:
            if all_hashes:
                ordered = sorted(all_hashes)
                for offset in range(0, len(ordered), 500):
                    chunk = ordered[offset : offset + 500]
                    placeholders = ','.join('?' for _ in chunk)
                    rows = cdb.execute(
                        f'SELECT text_hash FROM vectors WHERE text_hash IN ({placeholders}) '
                        "AND typeof(dimensions)='integer' AND dimensions=? "
                        "AND typeof(vector)='blob' AND length(vector)=?",
                        (*chunk, expected_dims, expected_dims * 4),
                    )
                    for row in rows:
                        if isinstance(row[0], str):
                            present_hashes.add(row[0])
            else:
                cdb.execute('SELECT 1 FROM vectors LIMIT 1').fetchone()
    except (OSError, sqlite3.Error):
        return {wid: (1, 1) for wid in work_ids}

    result: dict[str, tuple[int, int]] = {}
    for wid in work_ids:
        hs = work_hashes.get(wid)
        if not hs:
            result[wid] = (1, 1)
        else:
            missing = sum(1 for h in hs if h not in present_hashes)
            result[wid] = (missing, len(hs))
    return result


def _require_valid_operations(root: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Inspect ``semantic/operations`` and fail closed on symlinks or unreadable/malformed journals."""
    if not root.exists() and not root.is_symlink():
        return {}
    if not _plain(root, directory=True):
        raise SemanticJournalError('Semantic state requires an ordinary directory.')
    try:
        active_ops, skipped_ops = _operations(root)
    except SemanticJournalError:
        raise
    except (ValueError, OSError) as exc:
        raise SemanticJournalError(
            f'Semantic operation journals could not be verified ({type(exc).__name__}).'
        ) from None
    if skipped_ops:
        raise SemanticJournalError('Semantic operation journals contain unreadable or invalid entries.')
    return active_ops


def _estimate_sharded_manifest_bytes(
    work_count: int,
    sharded_fids,
    empty_fids=(),
    excluded_ids=(),
) -> int:
    """Estimate serialized byte size of one sharded generation manifest copy.

    Files belonging to sharded works are serialized in top-level ``authorized_files``
    and ``files`` as well as per-work ``authorized_work_files``, ``files``, and
    ``file_ids``; files in empty works appear only in top-level ``authorized_files``
    (and ``allowed_file_ids`` when intake-scoped).
    """
    sharded_bytes = sum(512 + 6 * len(str(fid)) for fid in sharded_fids)
    empty_bytes = sum(256 + 2 * len(str(fid)) for fid in empty_fids)
    excluded_bytes = sum(16 + len(str(eid)) for eid in excluded_ids)
    return 4096 + 896 * int(work_count) + sharded_bytes + empty_bytes + excluded_bytes


def _indicates_openai_initial_complete(record: Any) -> bool:
    return bool(
        isinstance(record, dict)
        and record.get('engine') == 'openai'
        and (
            record.get('initial_build_completed') is True
            or (
                record.get('budget_scope') == 'initial'
                and record.get('source_scope', 'whole_library') == 'whole_library'
            )
        )
    )


def _verify_shard_entry(
    root: Path,
    wid: str,
    entry: dict[str, Any],
    *,
    expected_dims: int | None = None,
    label: str = 'Rollback semantic shard',
) -> None:
    """Enforce one shared shard integrity contract for readiness, reuse, and rollback.

    Allows changed ``mtime_ns`` (e.g. backup restores) whenever file type, byte
    sizes, SQLite header & ``PRAGMA quick_check``, shard metadata, complete
    ``0..N-1`` ordinal window range, and USearch header all verify cleanly.
    """
    shard_id = entry.get('shard_id') if isinstance(entry, dict) else None
    try:
        idx_path = _safe_path(root, entry['index_file'])
        win_path = _safe_path(root, entry['windows_file'])
    except (ValueError, KeyError, TypeError):
        raise ValueError(f'{label} path is invalid: {shard_id}') from None
    if not _plain(idx_path) or not _plain(win_path):
        raise ValueError(f'{label} is missing or not an ordinary file: {shard_id}')
    try:
        idx_st = idx_path.lstat()
        win_st = win_path.lstat()
    except OSError:
        raise ValueError(f'{label} could not be stat-checked: {shard_id}') from None
    if idx_st.st_size <= 0 or win_st.st_size <= 0:
        raise ValueError(f'{label} is empty: {shard_id}')
    if 'index_bytes' in entry and idx_st.st_size != entry['index_bytes']:
        raise ValueError(f'{label} index size mismatch: {shard_id}')
    if 'windows_bytes' in entry and win_st.st_size != entry['windows_bytes']:
        raise ValueError(f'{label} windows size mismatch: {shard_id}')
    expected_count = entry.get('windows')
    if type(expected_count) is not int or expected_count <= 0:
        raise ValueError(f'{label} window count is invalid: {shard_id}')
    expected_sha = entry.get('index_sha256')
    if not isinstance(expected_sha, str) or not SNAPSHOT.fullmatch(expected_sha):
        raise ValueError(f'{label} index checksum metadata is invalid: {shard_id}')
    try:
        with win_path.open('rb') as stream:
            if stream.read(16) != b'SQLite format 3\x00':
                raise ValueError(f'{label} failed integrity check: {shard_id}')
        with open_sqlite(win_path.as_uri() + '?mode=ro&immutable=1', uri=True) as sdb:
            if sdb.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError(f'{label} failed integrity check: {shard_id}')
            meta = dict(sdb.execute('SELECT key, value FROM metadata').fetchall())
            if (
                meta.get('shard_id') != shard_id
                or meta.get('work_id') != wid
                or meta.get('windows') != str(expected_count)
                or meta.get('index_sha256') != expected_sha
            ):
                raise ValueError(f'{label} metadata mismatch: {shard_id}')
            row_count, min_ord, max_ord = sdb.execute(
                'SELECT count(*), min(ordinal), max(ordinal) FROM windows'
            ).fetchone()
            if row_count != expected_count or min_ord != 0 or max_ord != expected_count - 1:
                raise ValueError(f'{label} windows mapping incomplete: {shard_id}')
        if _verified_file_sha256(idx_path) != expected_sha:
            raise ValueError(f'{label} index checksum mismatch: {shard_id}')
        from usearch.index import Index

        idx_meta = Index.metadata(str(idx_path))
    except ValueError:
        raise
    except (OSError, RuntimeError, sqlite3.Error, KeyError, TypeError):
        raise ValueError(f'{label} failed integrity check: {shard_id}') from None
    if idx_meta.get('count_present') != expected_count:
        raise ValueError(f'{label} index count mismatch: {shard_id}')
    if expected_dims is not None and idx_meta.get('dimensions') != expected_dims:
        raise ValueError(f'{label} index dimensions mismatch: {shard_id}')


def _shard_entry_intact(
    root: Path,
    wid: str,
    entry: dict[str, Any],
    *,
    expected_dims: int | None = None,
) -> bool:
    """Validate a semantic shard using the shared integrity contract."""
    try:
        _verify_shard_entry(root, wid, entry, expected_dims=expected_dims, label='Semantic shard')
    except ValueError:
        return False
    return True


def _generation_manifest_committed(
    root: Path,
    info: Any,
    *,
    require_openai_initial_complete: bool = False,
) -> bool:
    """Return True iff ``info`` matches a committed generation manifest on disk.

    Independent of shard payload integrity so durable OpenAI initial-build
    completion survives later shard damage and never re-opens initial scope.
    When ``require_openai_initial_complete`` is True, the committed manifest
    itself (not only ``current.json``) must attest OpenAI initial completion.
    """
    if not isinstance(info, dict):
        return False
    if require_openai_initial_complete and not _indicates_openai_initial_complete(info):
        return False
    gen = info.get('generation')
    if not isinstance(gen, str) or not GENERATION.fullmatch(gen):
        return False
    if root.is_symlink() or not _plain(root, directory=True):
        return False
    try:
        manifest = _safe_path(root, f'generations/{gen}/generation.json')
        if _plain(manifest):
            on_disk = read_json(manifest, {})
            if not isinstance(on_disk, dict) or on_disk.get('generation') != gen:
                return False
            if require_openai_initial_complete and not _indicates_openai_initial_complete(on_disk):
                return False
            if is_sharded_generation(info):
                validate_sharded_manifest(info, expected_gen=gen)
                validate_sharded_manifest(on_disk, expected_gen=gen)
            return True
        if not is_sharded_generation(info):
            return all(_plain(_safe_path(root, info.get(key))) for key in ('index_file', 'windows_file'))
        return False
    except (ValueError, OSError, KeyError, TypeError):
        return False


def _generation_ready(root: Path, info: Any) -> bool:
    """Return True iff every artifact referenced by ``info`` (sharded or legacy) is intact."""
    if not isinstance(info, dict) or not info.get('generation'):
        return False
    if root.is_symlink() or not _plain(root, directory=True):
        return False
    try:
        if is_sharded_generation(info):
            validated = validate_sharded_manifest(info)
            manifest = _safe_path(root, f"generations/{validated['generation']}/generation.json")
            if not _plain(manifest):
                return False
            expected_dims = _expected_dimensions(validated)
            for wid, entry in validated['works'].items():
                if not _shard_entry_intact(root, wid, entry, expected_dims=expected_dims):
                    return False
            return True
        return all(_plain(_safe_path(root, info.get(key))) for key in ('index_file', 'windows_file'))
    except (ValueError, OSError):
        return False


def _can_reuse_semantic_shard(
    root: Path,
    wid: str,
    prev_entry: Any,
    active_ops: dict[tuple[str, str], dict[str, Any]],
    *,
    expected_dims: int | None = None,
) -> bool:
    if not isinstance(prev_entry, dict):
        return False
    shard_id = prev_entry.get('shard_id')
    if not isinstance(shard_id, str) or not SHARD.fullmatch(shard_id):
        return False
    if ('shard', shard_id) in active_ops:
        return False
    op_path = _operation_path(root, 'shard', shard_id)
    if op_path.exists() or op_path.is_symlink():
        return False
    if prev_entry.get('index_file') != f'shards/{shard_id}.usearch':
        return False
    if prev_entry.get('windows_file') != f'shards/{shard_id}.sqlite3':
        return False
    if type(prev_entry.get('windows')) is not int or prev_entry['windows'] <= 0:
        return False
    if type(prev_entry.get('index_bytes')) is not int or prev_entry['index_bytes'] <= 0:
        return False
    if type(prev_entry.get('windows_bytes')) is not int or prev_entry['windows_bytes'] <= 0:
        return False
    if not isinstance(prev_entry.get('files'), dict):
        return False
    return _shard_entry_intact(root, wid, prev_entry, expected_dims=expected_dims)


def _dir_logical_bytes(path: Path) -> int:
    total = 0
    seen: set[tuple[int, int]] = set()
    if not path.exists() or path.is_symlink():
        return 0
    for child in path.rglob('*'):
        try:
            st = child.lstat()
            if stat.S_ISREG(st.st_mode):
                ident = (st.st_dev, st.st_ino)
                if ident not in seen:
                    seen.add(ident)
                    total += st.st_size
        except OSError:
            continue
    return total


def _ensure_readers_lock(root: Path) -> None:
    if (root.exists() or root.is_symlink()) and not _plain(root, directory=True):
        raise ValueError('Semantic state requires an ordinary directory.')
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / 'readers.lock'
    if (lock_path.exists() or lock_path.is_symlink()) and not _plain(lock_path):
        raise ValueError('Semantic readers lock must be an ordinary file.')
    if not lock_path.exists():
        lock_path.touch()


def _safe_local_candidate_coverage(lib, candidate_id, *, work_ids=None, check_freshness: bool = False):
    from .local_embeddings import local_candidate_coverage
    try:
        return local_candidate_coverage(
            lib, candidate_id, work_ids=work_ids, check_freshness=check_freshness
        )
    except (ValueError, OSError) as exc:
        return {
            'candidate_id': candidate_id,
            'state': 'error',
            'error': str(exc),
            'pending': True,
            'source_scope': None,
            'allowed_file_ids': None,
            'authorized_files': None,
            'work_ids': [],
            'fresh_work_ids': [] if check_freshness else None,
            'stale_work_ids': [] if check_freshness else None,
            'coverage_books': 0,
            'windows': 0,
            'built_at': None,
            'generation': None,
            'indexed_generation': None,
        }


def _provider_generation_freshness(
    lib,
    active: dict[str, Any],
    catalog: dict[str, Any],
    candidate_works: set[str],
    *,
    exact_gen: str | None = None,
) -> tuple[set[str], set[str]]:
    """Classify indexed provider/legacy works into `(fresh_works, stale_works)` against live catalog and disk."""
    if not candidate_works:
        return set(), set()
    files_cat = catalog.get('files', {}) if isinstance(catalog, dict) else {}
    works_cat = catalog.get('works', {}) if isinstance(catalog, dict) else {}
    sharded = is_sharded_generation(active)
    works_meta = active.get('works', {}) if (sharded and isinstance(active.get('works'), dict)) else {}
    raw_auth = active.get('authorized_files')
    raw_files = active.get('files')
    has_auth_map = isinstance(raw_auth, dict)
    has_files_map = isinstance(raw_files, dict)
    gen_bindings: dict[str, Any] = {}
    if has_files_map:
        gen_bindings.update(raw_files)
    if has_auth_map:
        gen_bindings.update(raw_auth)
    has_any_bindings = bool(gen_bindings) or has_auth_map or has_files_map
    is_intake = active.get('source_scope') == 'intake'
    gen_changed = exact_gen is not None and active.get('exact_generation') != exact_gen

    exact_manifest_works: dict[str, Any] | None = None
    if gen_changed and sharded and hasattr(lib, '_active'):
        from . import exact_index

        cur_active = lib._active()
        if isinstance(cur_active, dict) and exact_index.is_sharded_active(cur_active):
            try:
                em = exact_index.load_active_manifest(lib, cur_active)
                if isinstance(em, dict) and isinstance(em.get('works'), dict):
                    exact_manifest_works = em['works']
            except (OSError, ValueError):
                exact_manifest_works = None

    ready_files_by_work: dict[str, dict[str, dict[str, Any]]] = {}
    for fid, frec in files_cat.items():
        if isinstance(frec, dict) and frec.get('available') and frec.get('state') == 'ready':
            fwid = frec.get('work_id')
            if isinstance(fwid, str) and fwid:
                ready_files_by_work.setdefault(fwid, {})[fid] = frec

    fresh: set[str] = set()
    stale: set[str] = set()
    for wid in candidate_works:
        if wid not in works_cat:
            stale.add(wid)
            continue
        cur_ready = ready_files_by_work.get(wid, {})
        if not cur_ready:
            stale.add(wid)
            continue

        w_entry = works_meta.get(wid) if sharded else None
        w_auth = w_entry.get('authorized_work_files') if isinstance(w_entry, dict) else None
        w_files = w_entry.get('files') if isinstance(w_entry, dict) else None
        work_has_strict_map = isinstance(w_auth, dict) or has_auth_map or is_intake
        work_bindings: dict[str, Any] = {}
        if isinstance(w_files, dict):
            work_bindings.update(w_files)
        if isinstance(w_auth, dict):
            work_bindings.update(w_auth)
        if not work_bindings and has_any_bindings:
            work_bindings = {
                fid: binding
                for fid, binding in gen_bindings.items()
                if isinstance(files_cat.get(fid), dict) and files_cat[fid].get('work_id') == wid
            }

        files_ok = True
        if work_bindings:
            for fid, binding in work_bindings.items():
                frec = files_cat.get(fid)
                expected_sha = binding.get('sha256') if isinstance(binding, dict) else None
                if (
                    not isinstance(frec, dict)
                    or not frec.get('available')
                    or frec.get('state') != 'ready'
                    or not isinstance(expected_sha, str)
                    or str(frec.get('sha256') or '') != expected_sha
                ):
                    files_ok = False
                    break
        if files_ok:
            for fid, frec in cur_ready.items():
                if work_has_strict_map:
                    binding = work_bindings.get(fid) or gen_bindings.get(fid)
                    expected_sha = binding.get('sha256') if isinstance(binding, dict) else None
                    if not isinstance(expected_sha, str) or str(frec.get('sha256') or '') != expected_sha:
                        files_ok = False
                        break
                elif has_any_bindings:
                    binding = work_bindings.get(fid) or gen_bindings.get(fid)
                    if binding is not None:
                        expected_sha = binding.get('sha256') if isinstance(binding, dict) else None
                        if not isinstance(expected_sha, str) or str(frec.get('sha256') or '') != expected_sha:
                            files_ok = False
                            break
                    elif gen_changed:
                        files_ok = False
                        break
                try:
                    st = Path(frec['path']).stat()
                except OSError:
                    files_ok = False
                    break
                if (st.st_size, st.st_mtime_ns) != (frec.get('size'), frec.get('mtime_ns')):
                    files_ok = False
                    break
        if not files_ok:
            stale.add(wid)
            continue

        if gen_changed:
            if not has_any_bindings and not sharded:
                stale.add(wid)
                continue
            if sharded and exact_manifest_works is not None and isinstance(w_entry, dict):
                cur_exact = exact_manifest_works.get(wid)
                if not isinstance(cur_exact, dict) or not cur_exact.get('available'):
                    stale.add(wid)
                    continue
                rec_esid = w_entry.get('exact_shard_id')
                if isinstance(rec_esid, str) and rec_esid and cur_exact.get('shard_id') != rec_esid:
                    stale.add(wid)
                    continue
                rec_wsig = w_entry.get('exact_work_signature')
                if isinstance(rec_wsig, str) and rec_wsig and cur_exact.get('work_signature') != rec_wsig:
                    stale.add(wid)
                    continue
        fresh.add(wid)
    return fresh, stale


def refresh_acquisition_statuses(lib, cat, *, published=None):
    """Refresh acquisition bookkeeping while the caller holds the library writer.

    Only acquisition records change: source signatures and source/curation
    identities must remain independent of this resumable processing state.
    A published generation can cover all readable text even when an export has
    empty or boilerplate-only files; keep that limitation explicit.
    """
    from .local_embeddings import restricted_local_settings
    from .public_config import is_semantic_approved
    settings = _settings(lib)
    approved = is_semantic_approved(settings)
    engine_valid = True
    if approved:
        try:
            engine = _validate_engine(settings.get('engine'))
        except ValueError:
            engine = settings.get('engine')
            engine_valid = False
    else:
        engine = settings.get('engine')
    primary_cand_id = _local_candidate_id(engine) if (approved and engine_valid) else None
    active = _current(lib) if published is None else published
    current = lib._active()
    current_gen = current.get('generation')
    if primary_cand_id is not None:
        pcov = _safe_local_candidate_coverage(lib, primary_cand_id, check_freshness=True)
        pcov_intact = pcov.get('state') in ('ready', 'pending_update')
        ready = bool(approved and engine_valid and pcov_intact)
        primary_cand_works = set(pcov.get('fresh_work_ids') or []) if ready else set()
        primary_cand_gen = pcov.get('generation') if ready else None
        primary_cand_exact_gen = pcov.get('indexed_generation') if ready else None
        covered = {}
    else:
        primary_cand_works = set()
        primary_cand_gen = None
        primary_cand_exact_gen = None
        ready = bool(approved and engine_valid and active.get('generation') and
                     active.get('engine') == engine)
        if ready:
            ready = _generation_ready(_root(lib), active)
        covered = active.get('files', {}) if ready else {}
        if ready:
            indexed_opt_acq = _generation_work_ids(active, allow_empty=not bool(active.get('windows')))
            indexed_acq = set(indexed_opt_acq) if indexed_opt_acq is not None else set()
            _, stale_provider_works_acq = _provider_generation_freshness(
                lib, active, cat, indexed_acq, exact_gen=current_gen
            )
        else:
            stale_provider_works_acq = set()
    grouped = {}
    for file in cat.get('files', {}).values():
        grouped.setdefault(file.get('acquisition_id'), []).append(file)
    empty = set()
    if ready and primary_cand_id is None:
        candidates = {file['id'] for files in grouped.values() for file in files
                      if file.get('available') and file.get('state') == 'ready' and file['id'] not in covered}
        if candidates:
            # Read the exact index, never the original archives. An absent vector
            # is excused only when that file has no searchable passage content.
            with lib._db() as db:
                if getattr(db, 'is_sharded', False):
                    candidate_works = {
                        cat['files'][fid]['work_id']
                        for fid in candidates
                        if fid in cat.get('files', {}) and cat['files'][fid].get('work_id') in db.manifest['works']
                    }
                    readable = set()
                    for _wid, shard_db in db.iter_work_shards(sorted(candidate_works)):
                        for row in shard_db.execute("""
                            SELECT DISTINCT source.value FROM passages p,
                            json_each(p.data, '$.file_ids') AS source
                            WHERE p.boilerplate=0 AND length(trim(p.text))>0
                        """):
                            readable.add(row[0])
                else:
                    readable = {row[0] for row in db.execute("""
                        SELECT DISTINCT source.value FROM passages p,
                        json_each(p.data, '$.file_ids') AS source
                        WHERE p.boilerplate=0 AND length(trim(p.text))>0
                    """)}
            empty = candidates - readable
            if active.get('allowed_file_ids') is not None:
                empty &= set(active['allowed_file_ids'])
    changed = False
    external_engine = (
        is_external_semantic_engine(engine)
        if (approved and engine_valid)
        else is_external_semantic_engine(settings.get('engine'))
    )
    permission_store_unreadable = False
    try:
        restricted_works = local_only_work_ids(lib, catalog=cat)
    except (OSError, ValueError):
        # Fail closed during local exact-sync status refresh when permission state is unreadable.
        restricted_works = set(cat.get('works', {}))
        permission_store_unreadable = True
    try:
        rcfg = restricted_local_settings(lib.state)
    except (OSError, ValueError):
        rcfg = {'enabled': False, 'candidate_id': None, 'updated_at': None}
    restricted_local_active = bool(
        not permission_store_unreadable
        and rcfg['enabled']
        and rcfg['candidate_id']
        and engine_valid
        and (not approved or external_engine)
    )
    rcov = (
        _safe_local_candidate_coverage(
            lib, rcfg['candidate_id'], work_ids=sorted(restricted_works), check_freshness=True
        )
        if restricted_local_active
        else None
    )
    r_ready_works = (
        set(rcov.get('fresh_work_ids') or []) & restricted_works
        if (rcov and rcov.get('state') in ('ready', 'pending_update'))
        else set()
    )
    for acquisition in cat.get('acquisitions', {}).values():
        before = dict(acquisition)
        files = grouped.get(acquisition['id'], [])
        text_ready = bool(files) and all(file.get('available') and file.get('state') == 'ready' for file in files)
        acquisition['stage'] = 'text_ready' if text_ready else 'downloaded'
        work_id = acquisition.get('work_id')
        is_restricted = work_id in restricted_works
        is_skipped_local_only = bool(external_engine and is_restricted and not restricted_local_active)
        acquisition['semantic_status'] = (
            'skipped_local_only' if is_skipped_local_only
            else ('pending' if (is_restricted and restricted_local_active) or approved else 'pending_engine_review')
        )
        for key in ('semantic_engine', 'semantic_generation', 'semantic_exact_generation',
                    'semantic_empty_file_ids', 'semantic_limitations'):
            acquisition.pop(key, None)
        if is_restricted and restricted_local_active:
            local_eng = f'local:{rcfg["candidate_id"]}'
            acquisition['semantic_engine'] = local_eng
            if text_ready and work_id in r_ready_works and rcov is not None:
                files_current = True
                for file in files:
                    try:
                        file_stat = Path(file['path']).stat()
                        if (file_stat.st_size, file_stat.st_mtime_ns) != (file.get('size'), file.get('mtime_ns')):
                            files_current = False
                            break
                    except OSError:
                        files_current = False
                        break
                if files_current:
                    acquisition.update(
                        semantic_status='ready',
                        semantic_generation=rcov.get('generation'),
                        semantic_exact_generation=rcov.get('indexed_generation'),
                    )
        elif approved and not is_skipped_local_only:
            acquisition['semantic_engine'] = engine
            if primary_cand_id is not None and ready and text_ready and work_id in primary_cand_works:
                files_current = True
                for file in files:
                    try:
                        file_stat = Path(file['path']).stat()
                        if (file_stat.st_size, file_stat.st_mtime_ns) != (file.get('size'), file.get('mtime_ns')):
                            files_current = False
                            break
                    except OSError:
                        files_current = False
                        break
                if files_current:
                    acquisition.update(
                        semantic_status='ready',
                        semantic_generation=primary_cand_gen,
                        semantic_exact_generation=primary_cand_exact_gen,
                    )
            elif primary_cand_id is None and ready and text_ready and work_id not in stale_provider_works_acq:
                current_files = True
                for file in files:
                    binding = covered.get(file['id'])
                    if binding is not None:
                        if binding.get('sha256') != file.get('sha256'):
                            current_files = False
                            break
                    elif file['id'] not in empty:
                        current_files = False
                        break
                    try:
                        file_stat = Path(file['path']).stat()
                        if (file_stat.st_size, file_stat.st_mtime_ns) != (file.get('size'), file.get('mtime_ns')):
                            current_files = False
                            break
                    except OSError:
                        current_files = False
                        break
                if current_files:
                    acquisition.update(semantic_status='ready', semantic_generation=active['generation'],
                                       semantic_exact_generation=active['exact_generation'])
                    empty_files = sorted(file['id'] for file in files if file['id'] in empty)
                    if empty_files:
                        acquisition['semantic_empty_file_ids'] = empty_files
                        acquisition['semantic_limitations'] = ['Some exported files contain no indexable text; readiness covers the available extracted text.']
        if is_skipped_local_only:
            acquisition['semantic_limitations'] = [
                'Skipped from external semantic indexing because the AI processing permission store could not be verified.'
                if permission_store_unreadable
                else 'Skipped from external semantic indexing because this source is marked local-only (AI processing permission).'
            ]
        changed = changed or acquisition != before
    return changed


def _build_settings(lib, engine, current):
    """Refresh after taking the semantic writer, repairing a published-build flag.

    Publishing current.json and recording the convenience flag are separate
    atomic writes. The published generation is the durable evidence if a crash
    occurred between them; later additions must use the monthly ceiling.
    """
    _, settings = _approved(lib, engine)
    if (engine != 'openai' or settings.get('openai_initial_complete')
            or not _indicates_openai_initial_complete(current)):
        return settings
    published = _generation_manifest_committed(_root(lib), current, require_openai_initial_complete=True)
    if published:
        with writer(lib.state):
            _approved(lib, engine)
            config = read_json(lib.state / 'config.json', {})
            config['semantic']['openai_initial_complete'] = True
            atomic_json(lib.state / 'config.json', config)
            settings = config['semantic']
    return settings


def source_coverage(
    lib,
    *,
    catalog=None,
    work_ids=None,
    local_candidate_override=None,
    restricted_works=None,
    permission_store_unavailable: bool = False,
):
    """O(1) read-only per-source semantic coverage across provider and on-device local engines.

    Explicitly reports for every source which engine currently covers it:
    `openai`, `local:<candidate_id>`, `local`, `exact_only`, `pending`, or `restricted_uncovered`.
    """
    from .local_embeddings import get_candidate, restricted_local_settings
    cat = catalog if catalog is not None else lib._catalog()
    works_map = cat.get('works', {}) if isinstance(cat, dict) and isinstance(cat.get('works'), dict) else {}
    if restricted_works is None:
        restricted_set = local_only_work_ids(lib, catalog=cat)
    else:
        restricted_set = set(restricted_works)
    exact_gen = lib._active().get('generation') if hasattr(lib, '_active') else None

    selected_ids = (
        [wid for wid in works_map if wid in set(work_ids)]
        if work_ids is not None
        else list(works_map)
    )
    ordered_ids = sorted(
        selected_ids,
        key=lambda wid: (str((works_map.get(wid) or {}).get('title', wid)).casefold(), wid),
    )

    scoped_wids = ordered_ids if work_ids is not None else None

    if local_candidate_override is not None:
        spec = get_candidate(local_candidate_override)
        cand_engine = f'local:{spec.id}'
        cov = _safe_local_candidate_coverage(
            lib, spec.id, work_ids=scoped_wids, check_freshness=True
        )
        fresh_works = set(cov.get('fresh_work_ids') or [])
        stale_works = set(cov.get('stale_work_ids') or [])
        is_intact = cov.get('state') in ('ready', 'pending_update')
        sources = []
        for wid in ordered_ids:
            work = works_map.get(wid) or {}
            ai_perm = 'local_only' if wid in restricted_set else 'external_allowed'
            if is_intact and wid in fresh_works:
                eng, state_lbl, stale = cand_engine, 'ready', False
            elif is_intact and wid in stale_works:
                eng, state_lbl, stale = 'pending', 'pending', True
            elif is_intact:
                eng, state_lbl, stale = 'pending', 'pending', False
            else:
                eng, state_lbl, stale = 'exact_only', 'exact_only', False
            sources.append({
                'work_id': wid,
                'title': str(work.get('title') or wid),
                'ai_permission': ai_perm,
                'engine': eng,
                'state': state_lbl,
                'target_engine': cand_engine,
                'stale': stale,
                'covered': state_lbl == 'ready',
            })
        by_engine: dict[str, int] = {}
        for item in sources:
            by_engine[item['engine']] = by_engine.get(item['engine'], 0) + 1
        local_covered = sum(1 for item in sources if item['covered'])
        local_only_in_scope = [item for item in sources if item['ai_permission'] == 'local_only']
        return {
            'total_books': len(sources),
            'provider_covered_books': 0,
            'local_covered_books': local_covered,
            'total_semantic_covered_books': local_covered,
            'local_only_books': len(local_only_in_scope),
            'local_only_covered_books': sum(1 for item in local_only_in_scope if item['covered']),
            'local_only_uncovered_books': sum(1 for item in local_only_in_scope if not item['covered']),
            'by_engine': dict(sorted(by_engine.items())),
            'restricted_local': {
                'enabled': False,
                'active': False,
                'candidate_id': spec.id,
                'engine': cand_engine,
                'state': cov.get('state'),
                'error': cov.get('error'),
                'coverage_books': sum(1 for item in local_only_in_scope if item['covered']),
                'local_only_books': len(local_only_in_scope),
                'pending_local_only_books': sum(1 for item in local_only_in_scope if not item['covered']),
                'windows': cov.get('windows', 0),
                'built_at': cov.get('built_at'),
            },
            'sources': sources,
        }

    from .public_config import is_semantic_approved
    settings = _settings(lib)
    primary_approved = is_semantic_approved(settings)
    primary_engine = _validate_engine(settings.get('engine')) if primary_approved else None
    primary_cand_id = _local_candidate_id(primary_engine) if primary_approved else None
    primary_is_external = is_external_semantic_engine(primary_engine) if primary_approved else True

    primary_ready_works: set[str] = set()
    primary_stale_works: set[str] = set()
    if primary_approved and primary_cand_id is not None:
        pcov = _safe_local_candidate_coverage(
            lib, primary_cand_id, work_ids=scoped_wids, check_freshness=True
        )
        if pcov.get('state') in ('ready', 'pending_update'):
            primary_ready_works = set(pcov.get('fresh_work_ids') or [])
            primary_stale_works = set(pcov.get('stale_work_ids') or [])
    elif primary_approved and primary_engine in ('openai', 'local'):
        root = _root(lib)
        try:
            with semantic_reader(root, create=False):
                active = _current(lib)
                matching = active.get('engine') == primary_engine
                available = matching and _generation_ready(root, active)
        except (ValueError, OSError):
            active, available = {}, False
        if available:
            indexed_opt = _generation_work_ids(active, allow_empty=not bool(active.get('windows')))
            indexed = set(indexed_opt) if indexed_opt is not None else set()
            if primary_is_external:
                indexed -= restricted_set
            primary_ready_works, primary_stale_works = _provider_generation_freshness(
                lib, active, cat, indexed, exact_gen=exact_gen
            )

    rcfg = restricted_local_settings(lib.state)
    rcid = rcfg['candidate_id']
    renabled = bool(rcfg['enabled'])
    superseded = bool(primary_approved and not primary_is_external)
    r_active = bool(renabled and rcid and not superseded and not permission_store_unavailable)
    restricted_ready_works: set[str] = set()
    restricted_stale_works: set[str] = set()
    rcov = None
    if r_active:
        r_query_wids = (
            [wid for wid in ordered_ids if wid in restricted_set]
            if work_ids is not None
            else None
        )
        rcov = _safe_local_candidate_coverage(
            lib, rcid, work_ids=r_query_wids, check_freshness=True
        )
        if rcov.get('state') in ('ready', 'pending_update'):
            restricted_ready_works = set(rcov.get('fresh_work_ids') or []) & restricted_set
            restricted_stale_works = set(rcov.get('stale_work_ids') or []) & restricted_set

    sources = []
    for wid in ordered_ids:
        work = works_map.get(wid) or {}
        is_restricted = wid in restricted_set
        ai_perm = 'local_only' if is_restricted else 'external_allowed'
        if is_restricted:
            if primary_approved and not primary_is_external:
                target_engine = primary_engine
                if wid in primary_ready_works:
                    cov_engine, cov_state, stale = primary_engine, 'ready', (wid in primary_stale_works)
                else:
                    cov_engine, cov_state, stale = 'pending', 'pending', (wid in primary_stale_works)
            elif r_active:
                target_engine = f'local:{rcid}'
                if wid in restricted_ready_works:
                    cov_engine, cov_state, stale = target_engine, 'ready', (wid in restricted_stale_works)
                else:
                    cov_engine, cov_state, stale = 'pending', 'pending', (wid in restricted_stale_works)
            elif primary_approved and primary_is_external:
                target_engine = None
                cov_engine, cov_state, stale = 'restricted_uncovered', 'restricted_uncovered', False
            else:
                target_engine = None
                cov_engine, cov_state, stale = 'exact_only', 'exact_only', False
        else:
            if primary_approved:
                target_engine = primary_engine
                if wid in primary_ready_works:
                    cov_engine, cov_state, stale = primary_engine, 'ready', (wid in primary_stale_works)
                else:
                    cov_engine, cov_state, stale = 'pending', 'pending', (wid in primary_stale_works)
            else:
                target_engine = None
                cov_engine, cov_state, stale = 'exact_only', 'exact_only', False
        sources.append({
            'work_id': wid,
            'title': str(work.get('title') or wid),
            'ai_permission': ai_perm,
            'engine': cov_engine,
            'state': cov_state,
            'target_engine': target_engine,
            'stale': stale,
            'covered': cov_state == 'ready',
        })

    by_engine = {}
    for item in sources:
        by_engine[item['engine']] = by_engine.get(item['engine'], 0) + 1

    provider_covered = sum(
        1 for item in sources if item['covered'] and is_external_semantic_engine(item['engine'])
    )
    local_covered = sum(
        1 for item in sources if item['covered'] and not is_external_semantic_engine(item['engine'])
    )
    local_only_in_scope = [item for item in sources if item['ai_permission'] == 'local_only']
    local_only_covered = sum(1 for item in local_only_in_scope if item['covered'])
    local_only_uncovered = len(local_only_in_scope) - local_only_covered
    scoped_restricted_works = {item['work_id'] for item in local_only_in_scope}
    scoped_restricted_ready = restricted_ready_works & scoped_restricted_works

    all_restricted_pending = len(scoped_restricted_works - scoped_restricted_ready) if r_active else 0
    if not r_active:
        r_state = 'superseded_by_local_default' if (renabled and superseded) else 'disabled'
    elif rcov is not None and rcov.get('state') == 'error':
        r_state = 'error'
    elif not scoped_restricted_works:
        r_state = 'ready'
    elif rcov is not None and rcov.get('state') == 'ready' and all_restricted_pending == 0:
        r_state = 'ready'
    elif rcov is not None and rcov.get('state') in ('ready', 'pending_update'):
        r_state = 'pending_update'
    else:
        r_state = 'not_built'

    restricted_summary = {
        'enabled': renabled,
        'active': r_active,
        'candidate_id': rcid,
        'engine': f'local:{rcid}' if rcid else None,
        'state': r_state,
        'error': rcov.get('error') if rcov is not None else None,
        'coverage_books': len(scoped_restricted_ready) if r_active else 0,
        'local_only_books': len(scoped_restricted_works),
        'pending_local_only_books': all_restricted_pending,
        'windows': rcov.get('windows', 0) if (r_active and rcov is not None) else 0,
        'built_at': rcov.get('built_at') if (r_active and rcov is not None) else None,
    }
    return {
        'total_books': len(sources),
        'provider_covered_books': provider_covered,
        'local_covered_books': local_covered,
        'total_semantic_covered_books': provider_covered + local_covered,
        'local_only_books': len(local_only_in_scope),
        'local_only_covered_books': local_only_covered,
        'local_only_uncovered_books': local_only_uncovered,
        'by_engine': dict(sorted(by_engine.items())),
        'restricted_local': restricted_summary,
        'sources': sources,
    }


def status(lib):
    """A cheap coverage check; no source reads, tokenizer loads, or API calls."""
    settings = _settings(lib)
    catalog = lib._catalog()
    total_works = set(catalog.get('works', {}))
    permission_store_unavailable = False
    try:
        restricted_works = local_only_work_ids(lib, catalog=catalog)
    except (OSError, ValueError):
        # Fail closed on unreadable permission state so local exact search and status remain usable.
        restricted_works = set(total_works)
        permission_store_unavailable = True
    restricted_files = (
        {
            fid
            for fid, rec in catalog.get('files', {}).items()
            if isinstance(rec, dict) and isinstance(rec.get('work_id'), str) and rec['work_id'] in restricted_works
        }
        if restricted_works
        else set()
    )
    per_source = source_coverage(
        lib,
        catalog=catalog,
        restricted_works=restricted_works,
        permission_store_unavailable=permission_store_unavailable,
    )
    per_source_fields = {
        'provider_covered_books': per_source['provider_covered_books'],
        'local_covered_books': per_source['local_covered_books'],
        'total_semantic_covered_books': per_source['total_semantic_covered_books'],
        'local_only_covered_books': per_source['local_only_covered_books'],
        'local_only_uncovered_books': per_source['local_only_uncovered_books'],
        'by_engine': per_source['by_engine'],
        'restricted_local': per_source['restricted_local'],
        'sources': per_source['sources'],
    }
    from .public_config import is_semantic_approved
    root = _root(lib)
    if not is_semantic_approved(settings):
        retained = read_json(lib.state / 'semantic.json', {'coverage_books': 0, 'engine': None})
        engine = settings.get('engine')
        effective_engine = engine or retained.get('engine')
        external = is_external_semantic_engine(effective_engine)
        skipped_works = restricted_works if external else set()
        eligible_works = total_works - skipped_works
        skipped_files = sum(
            1 for fid, rec in catalog.get('files', {}).items()
            if rec.get('available') and rec.get('state') == 'ready' and fid in (restricted_files if external else set())
        )
        try:
            with semantic_reader(root, create=False):
                active = _current(lib)
        except (ValueError, OSError):
            active = {}
        if active and active.get('engine') == retained.get('engine'):
            active_works = _generation_work_ids(active, allow_empty=not bool(active.get('windows')))
            if active_works is not None:
                retained_coverage = len(active_works & eligible_works)
            else:
                retained_coverage = min(len(eligible_works), max(0, int(retained.get('coverage_books') or 0)))
        else:
            retained_coverage = min(len(eligible_works), max(0, int(retained.get('coverage_books') or 0)))
        eligible_unindexed = max(0, len(eligible_works) - retained_coverage)
        return {**retained, 'state': 'disabled' if settings.get('disabled_at') else 'awaiting_engine_selection',
                'enabled': False, 'engine': engine, 'pending': False,
                'coverage_books': retained_coverage,
                'total_books': len(total_works),
                'eligible_books': len(eligible_works),
                'eligible_unindexed_books': eligible_unindexed,
                'local_only_books': len(restricted_works),
                'local_only_skipped_books': len(skipped_works),
                'local_only_skipped_files': skipped_files,
                **({'permission_store_unavailable': True} if permission_store_unavailable else {}),
                **per_source_fields}
    current_generation = lib._active().get('generation')
    engine = _validate_engine(settings.get('engine'))
    primary_cand_id = _local_candidate_id(engine)
    if primary_cand_id is not None:
        pcov = _safe_local_candidate_coverage(lib, primary_cand_id, check_freshness=True)
        covered_set = (
            (set(pcov.get('fresh_work_ids') or []) & total_works)
            if pcov.get('state') in ('ready', 'pending_update')
            else set()
        )
        stale_set = set(pcov.get('stale_work_ids') or [])
        eligible_files = {
            fid: rec for fid, rec in catalog.get('files', {}).items()
            if rec.get('available') and rec.get('state') == 'ready'
        }
        pcov_bindings = pcov.get('authorized_files') or {}
        excluded_local_files = (
            sorted(
                fid for fid, rec in eligible_files.items()
                if pcov_bindings.get(fid, {}).get('sha256') != rec.get('sha256')
            )
            if pcov.get('source_scope') == 'intake'
            else []
        )
        is_ready = (
            pcov.get('state') == 'ready'
            and len(covered_set) == len(total_works)
            and not stale_set
            and not excluded_local_files
        )
        pending = not is_ready
        state_val = 'error' if pcov.get('state') == 'error' else ('ready' if is_ready else 'pending_update')
        return {
            'state': state_val,
            'engine': engine,
            'candidate_id': primary_cand_id,
            **({'permission_store_unavailable': True} if permission_store_unavailable else {}),
            'scope': pcov.get('scope') or 'whole library',
            'source_scope': pcov.get('source_scope') or ('whole_library' if pcov.get('scoped_work_ids') is None else 'selected_works'),
            'excluded_source_files': len(excluded_local_files),
            'full_build_approved': True,
            'coverage_books': len(covered_set),
            'total_books': len(total_works),
            'eligible_books': len(total_works),
            'eligible_unindexed_books': len(total_works - covered_set),
            'local_only_books': len(restricted_works),
            'local_only_skipped_books': 0,
            'local_only_skipped_files': 0,
            'windows': pcov.get('windows', 0),
            'exact_generation': current_generation,
            'indexed_generation': pcov.get('indexed_generation'),
            'built_at': pcov.get('built_at'),
            'pending': pending,
            **({'error': pcov['error']} if pcov.get('error') else {}),
            **per_source_fields,
        }
    external = is_external_semantic_engine(engine)
    skipped_works = restricted_works if external else set()
    skipped_file_set = restricted_files if external else set()
    eligible_works = total_works - skipped_works
    try:
        with semantic_reader(root, create=False):
            active = _current(lib)
            matching = active.get('engine') == engine
            available = matching and _generation_ready(root, active)
    except (ValueError, OSError):
        active, matching, available = {}, False, False
    eligible = {fid: record for fid, record in catalog.get('files', {}).items()
                if record.get('available') and record.get('state') == 'ready' and fid not in skipped_file_set}
    bindings = active.get('authorized_files', active.get('files', {}))
    excluded = sorted(fid for fid, record in eligible.items()
                      if bindings.get(fid, {}).get('sha256') != record.get('sha256')) if active.get('source_scope') == 'intake' else []
    indexed_works_opt = (
        _generation_work_ids(active, allow_empty=not bool(active.get('windows')))
        if available
        else set()
    )
    unknown_indexed = available and indexed_works_opt is None
    indexed_works = indexed_works_opt or set()
    excluded_work_ids = {
        catalog['files'][fid].get('work_id')
        for fid in excluded
        if fid in catalog.get('files', {}) and catalog['files'][fid].get('work_id')
    }
    fresh_provider_works, stale_provider_works = (
        _provider_generation_freshness(
            lib, active, catalog, indexed_works & eligible_works, exact_gen=current_generation
        )
        if available
        else (set(), set())
    )
    indexed_eligible = fresh_provider_works - excluded_work_ids
    stale_restricted = bool(indexed_works & skipped_works) or (unknown_indexed and bool(skipped_works))
    valid_excluded = _valid_work_id_set(active.get('excluded_local_only_work_ids', []), allow_empty=True)
    excluded_changed = (
        available
        and external
        and active.get('source_scope', 'whole_library') == 'whole_library'
        and (valid_excluded is None or sorted(skipped_works) != sorted(valid_excluded))
    )
    pending = (
        not available
        or unknown_indexed
        or active.get('exact_generation') != current_generation
        or bool(excluded)
        or bool(stale_provider_works)
        or stale_restricted
        or excluded_changed
    )
    progress = read_json(root / 'progress.json', {})
    skipped_files_count = sum(
        1 for fid, rec in catalog.get('files', {}).items()
        if rec.get('available') and rec.get('state') == 'ready' and fid in skipped_file_set
    )
    result = {'state': 'pending_update' if pending else 'ready', 'engine': engine,
              **({'permission_store_unavailable': True} if permission_store_unavailable else {}),
              'scope': active.get('scope', 'whole library') if available else 'whole library',
              'source_scope': active.get('source_scope', 'whole_library') if available else None,
              'excluded_source_files': len(excluded), 'full_build_approved': True,
              'coverage_books': len(indexed_eligible) if available else 0,
              'total_books': len(total_works),
              'eligible_books': len(eligible_works),
              'eligible_unindexed_books': len(eligible_works - indexed_eligible) if available else len(eligible_works),
              'local_only_books': len(restricted_works),
              'local_only_skipped_books': len(skipped_works),
              'local_only_skipped_files': skipped_files_count,
              'windows': active.get('windows', 0) if available else 0,
              'exact_generation': current_generation,
              'indexed_generation': active.get('exact_generation') if matching else None,
              'built_at': active.get('built_at') if matching else None,
              'pending': pending,
              **per_source_fields}
    if available and is_sharded_generation(active):
        result['format'] = GENERATION_FORMAT
    if progress and progress.get('engine') == engine and progress.get('state') != 'complete':
        result['last_attempt'] = {k: progress[k] for k in ('state', 'updated_at', 'completed_windows', 'total_windows', 'error') if k in progress}
    return result


def _cache(root, config):
    folder = root / 'cache' / provider.canonical_hash(config)
    folder.mkdir(parents=True, exist_ok=True)
    db = open_sqlite(folder / 'content.sqlite3')
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=FULL')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS vectors(text_hash TEXT PRIMARY KEY, dimensions INTEGER NOT NULL, vector BLOB NOT NULL, origin TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS segmentation(signature TEXT PRIMARY KEY, segments TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    ''')
    return db


def _hash_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _segments(cache, tokenizer, title, heading, text):
    signature = provider.canonical_hash({'title': title, 'heading': heading, 'text': text, 'windowing': 1})
    saved = cache.execute('SELECT segments FROM segmentation WHERE signature=?', (signature,)).fetchone()
    if saved:
        return json.loads(saved[0])
    # This is the same windowing contract as the frozen pilot. Identity is added
    # later, so renamed files and unchanged text can reuse segmentation/vectors.
    header = title + ' · ' + heading
    if len(tokenizer('passage: ' + header)['input_ids']) > 96:
        header = tokenizer.decode(tokenizer(header, add_special_tokens=False)['input_ids'][:90])
    offsets = tokenizer(text, add_special_tokens=False, return_offsets_mapping=True)['offset_mapping']
    room = 512 - len(tokenizer('passage: ' + header + '\n')['input_ids']) - 12
    start = 0
    result = []
    while start < len(offsets):
        end = min(start + room, len(offsets))
        a, b = offsets[start][0], offsets[end - 1][1]
        value = header + '\n' + text[a:b]
        while len(tokenizer('passage: ' + value)['input_ids']) > 512:
            end -= 1
            if end <= start:
                raise ValueError('A source segment cannot fit the shared tokenizer limit.')
            b = offsets[end - 1][1]
            value = header + '\n' + text[a:b]
        result.append({'text': value, 'char_start': a, 'char_end': b,
                       'token_count': len(tokenizer('passage: ' + value)['input_ids'])})
        if end == len(offsets):
            break
        start = max(start + 1, end - 40)
    cache.execute('INSERT OR REPLACE INTO segmentation VALUES(?,?)', (signature, json.dumps(result, ensure_ascii=False)))
    return result


def _load_window_tokenizer(config):
    native_openai = config.get('window_tokenizer') == openai_windowing.TOKENIZER
    if native_openai:
        if config.get('window_tokenizer_revision') != openai_windowing.REVISION:
            raise ValueError('This OpenAI windowing version is unsupported; existing indexes and caches are retained.')
        return openai_windowing.encoding()
    if config.get('engine') == 'openai':
        return openai_windowing.legacy_tokenizer(config)
    return provider.local_model().tokenizer


def _validate_files(lib, snapshot, file_ids=None):
    latest = lib._catalog()
    ids = snapshot['files'] if file_ids is None else file_ids
    for fid in ids:
        expected = snapshot['files'][fid]
        record = latest.get('files', {}).get(fid)
        if not record or not record.get('available') or record.get('state') != 'ready' or record.get('sha256') != expected['sha256']:
            raise ValueError('A semantic source changed or disappeared; synchronize exact search and resume.')
        try:
            current = Path(record['path']).stat()
        except OSError:
            raise ValueError('A semantic source is unavailable; synchronize exact search and resume.') from None
        if (current.st_size, current.st_mtime_ns) != (record.get('size'), record.get('mtime_ns')):
            raise ValueError('A semantic source changed after extraction; synchronize exact search and resume.')


def _compute_work_semantic_signature(
    config_hash: str,
    windowing_ver: int,
    work_id: str,
    eligible_passages: list[tuple[str, str, int, str, str, str, list[str]]],
) -> str:
    hasher = hashlib.sha256()
    hasher.update(
        json.dumps(
            {'config_hash': config_hash, 'windowing': windowing_ver, 'work_id': work_id},
            ensure_ascii=False,
            sort_keys=True,
            separators=(',', ':'),
        ).encode('utf-8')
    )
    for pid, sec_id, ordinal, title, heading, text, file_ids in eligible_passages:
        hasher.update(b'\0')
        hasher.update(
            json.dumps(
                [pid, sec_id, ordinal, title, heading, text, file_ids],
                ensure_ascii=False,
                separators=(',', ':'),
            ).encode('utf-8')
        )
    return hasher.hexdigest()


def _snapshot_identity(lib, config, *, allowed_file_ids=None, source_bindings=None, expected_generation=None):
    active = lib._active()
    generation = active.get('generation')
    if not generation:
        raise ValueError('Build the exact-text index before semantic indexing.')
    if expected_generation is not None and generation != expected_generation:
        raise ExactGenerationChanged('The exact index changed before semantic indexing started; retry to check disk space against the current exact index.')
    from . import exact_index
    if exact_index.is_sharded_active(active):
        try:
            manifest = exact_index.load_active_manifest(lib, active)
            gen_root = exact_index.generations_root(lib)
            for work_entry in manifest['works'].values():
                sp = gen_root / work_entry['shard_file']
                if sp.is_symlink() or not sp.is_file():
                    raise ValueError('Build the exact-text index before semantic indexing.')
        except (ValueError, KeyError, TypeError, OSError):
            raise ValueError('Build the exact-text index before semantic indexing.') from None
    else:
        database = active.get('database')
        if not isinstance(database, str) or not database or '/' in database or '\\' in database or database in ('.', '..'):
            raise ValueError('Build the exact-text index before semantic indexing.')
        db_path = lib.state / 'generations' / database
        if db_path.is_symlink() or not db_path.is_file():
            raise ValueError('Build the exact-text index before semantic indexing.')
    cat = lib._catalog()
    external = is_external_semantic_engine(config.get('engine'))
    restricted_works = local_only_work_ids(lib, catalog=cat) if external else set()
    restricted_files = local_only_file_ids(lib, catalog=cat, restricted_works=restricted_works) if external else set()
    windowing_ver = 2 if config.get('window_tokenizer') == openai_windowing.TOKENIZER else 1
    identity: dict[str, Any] = {'exact_generation': generation, 'config': config, 'windowing': windowing_ver}
    if restricted_works:
        identity['excluded_local_only_work_ids'] = sorted(restricted_works)
    if allowed_file_ids is not None:
        allowed_file_ids = sorted(set(allowed_file_ids))
        if external and (set(allowed_file_ids) & restricted_files):
            raise ExternalAIProhibitedError(
                'Cannot include local-only source files in an external semantic snapshot.'
            )
        source_bindings = (
            source_bindings
            if source_bindings is not None
            else {fid: {'sha256': cat['files'].get(fid, {}).get('sha256')} for fid in allowed_file_ids}
        )
        if set(source_bindings) != set(allowed_file_ids):
            raise ValueError('Every authorized semantic source needs its original hash binding.')
        for fid, binding in source_bindings.items():
            record = cat['files'].get(fid, {})
            if (record.get('sha256') != binding.get('sha256') or not record.get('available')
                    or record.get('state') != 'ready'):
                raise ValueError('An authorized semantic source changed after selection; no expanded source bytes were submitted.')
        identity['allowed_file_ids'] = allowed_file_ids
        identity['source_bindings'] = source_bindings
    if expected_generation is not None and lib._active().get('generation') != expected_generation:
        raise ExactGenerationChanged('The exact index changed before semantic indexing started; retry to check disk space against the current exact index.')
    snapshot_id = provider.canonical_hash(identity)
    return generation, cat, windowing_ver, allowed_file_ids, source_bindings, snapshot_id, restricted_works, restricted_files


def _segment_passage(
    cache,
    config: dict[str, Any],
    tokenizer_box: list[Any],
    title: str,
    heading: str,
    text: str,
) -> list[dict[str, Any]]:
    """Return cached or freshly computed window segments for one passage without reloading tokenizers on cache hit."""
    native_openai = config.get('window_tokenizer') == openai_windowing.TOKENIZER
    if native_openai:
        if config.get('window_tokenizer_revision') != openai_windowing.REVISION:
            raise ValueError('This OpenAI windowing version is unsupported; existing indexes and caches are retained.')
        signature = provider.canonical_hash(
            {'title': title, 'heading': heading, 'text': text, 'windowing': openai_windowing.REVISION}
        )
        saved = cache.execute('SELECT segments FROM segmentation WHERE signature=?', (signature,)).fetchone()
        if saved:
            return json.loads(saved[0])
        if tokenizer_box[0] is None:
            tokenizer_box[0] = _load_window_tokenizer(config)
        return openai_windowing.segments(cache, tokenizer_box[0], title, heading, text)
    signature = provider.canonical_hash({'title': title, 'heading': heading, 'text': text, 'windowing': 1})
    saved = cache.execute('SELECT segments FROM segmentation WHERE signature=?', (signature,)).fetchone()
    if saved:
        return json.loads(saved[0])
    if tokenizer_box[0] is None:
        tokenizer_box[0] = _load_window_tokenizer(config)
    return _segments(cache, tokenizer_box[0], title, heading, text)


def _assert_source_exact_generation(
    source,
    expected_generation: str | None,
    *,
    during_processing: bool = False,
) -> None:
    if expected_generation is None:
        return
    is_sharded_exact = bool(getattr(source, 'is_sharded', False))
    if is_sharded_exact:
        actual = source.generation
    else:
        gen_row = source.execute("SELECT value FROM metadata WHERE key='generation'").fetchone()
        actual = gen_row[0] if gen_row else None
    if actual != expected_generation:
        if during_processing:
            raise ValueError(
                'The exact index changed during semantic processing. Cached vectors are safe; resume to publish a current index.'
            )
        raise ExactGenerationChanged(
            'The exact index changed before semantic indexing started; retry to check disk space against the current exact index.'
        )


def _load_eligible_work_passages(
    source,
    is_sharded_exact: bool,
    cat: dict[str, Any],
    wid: str,
    allowed: set[str] | None,
) -> tuple[list[tuple[str, str, int, str, str, str, list[str]]], set[str]]:
    if is_sharded_exact:
        shard_db = source.shard_for_work(wid)
        rows = shard_db.execute(
            'SELECT p.*, w.title FROM passages p JOIN works w ON w.id=p.work_id '
            'WHERE p.boilerplate=0 ORDER BY p.ordinal'
        )
    else:
        rows = source.execute(
            'SELECT p.*, w.title FROM passages p JOIN works w ON w.id=p.work_id '
            'WHERE p.work_id=? AND p.boilerplate=0 ORDER BY p.ordinal',
            (wid,),
        )
    eligible_passages: list[tuple[str, str, int, str, str, str, list[str]]] = []
    work_file_ids: set[str] = set()
    for p in rows:
        data = json.loads(p['data'])
        file_ids = data['file_ids']
        if allowed is not None and not set(file_ids).issubset(allowed):
            continue
        if any(
            not cat['files'].get(fid, {}).get('available')
            or cat['files'][fid].get('state') != 'ready'
            for fid in file_ids
        ):
            continue
        eligible_passages.append((
            p['id'],
            p['section_id'],
            int(p['ordinal']),
            p['title'],
            p['heading'],
            p['text'],
            file_ids,
        ))
        work_file_ids.update(file_ids)
    return eligible_passages, work_file_ids


def _iter_work_windows(
    wid: str,
    eligible_passages: list[tuple[str, str, int, str, str, str, list[str]]],
    cache,
    config: dict[str, Any],
    tokenizer_box: list[Any],
    *,
    include_text: bool = True,
):
    """Yield window tuples one at a time for a single work without retaining corpus text."""
    local_ord = 0
    for pid, sec_id, _ord_val, title, heading, text, fids in eligible_passages:
        parts = _segment_passage(cache, config, tokenizer_box, title, heading, text)
        for part in parts:
            th = _hash_text(part['text'])
            yield (
                local_ord,
                stable('window', pid, part['char_start'], part['char_end']),
                wid,
                pid,
                sec_id,
                th,
                part['text'] if include_text else '',
                fids,
                part['char_start'],
                part['char_end'],
            )
            local_ord += 1


class _ResolvedAllowedFiles(set):
    """Precomputed allowed file-ID set with snapshot restricted files already excluded."""


def _effective_allowed_files(
    cat: dict[str, Any],
    allowed: set[str] | None,
    restricted_files: set[str],
) -> set[str] | None:
    if not restricted_files:
        return allowed
    if allowed is not None:
        return _ResolvedAllowedFiles(allowed - restricted_files)
    return _ResolvedAllowedFiles(set(cat.get('files', ())) - restricted_files)


def _load_verified_rebuilt_work_passages(
    lib,
    snapshot: dict[str, Any],
    plan: dict[str, Any],
    config: dict[str, Any],
    allowed: set[str] | None,
    *,
    source=None,
    cat: dict[str, Any] | None = None,
) -> list[tuple[str, str, int, str, str, str, list[str]]]:
    """Load one rebuilt work's passages from the pinned exact generation and verify its signature."""
    wid = plan['work_id']
    config_hash = provider.canonical_hash(config)
    windowing_ver = 2 if config.get('window_tokenizer') == openai_windowing.TOKENIZER else 1
    active_cat = lib._catalog() if cat is None else cat
    if isinstance(allowed, _ResolvedAllowedFiles) or not snapshot.get('excluded_local_only_file_ids'):
        resolved_allowed = allowed
    else:
        resolved_allowed = _effective_allowed_files(
            active_cat,
            allowed,
            set(snapshot.get('excluded_local_only_file_ids', ())),
        )
    if source is None:
        with lib._db() as opened_source:
            _assert_source_exact_generation(opened_source, snapshot['exact_generation'], during_processing=True)
            is_sharded_exact = bool(getattr(opened_source, 'is_sharded', False))
            eligible_passages, _ = _load_eligible_work_passages(
                opened_source, is_sharded_exact, active_cat, wid, resolved_allowed
            )
    else:
        _assert_source_exact_generation(source, snapshot['exact_generation'], during_processing=True)
        is_sharded_exact = bool(getattr(source, 'is_sharded', False))
        eligible_passages, _ = _load_eligible_work_passages(
            source, is_sharded_exact, active_cat, wid, resolved_allowed
        )
    work_sig = _compute_work_semantic_signature(config_hash, windowing_ver, wid, eligible_passages)
    if work_sig != plan['work_signature']:
        raise ValueError(
            'The exact index changed during semantic processing. Cached vectors are safe; resume to publish a current index.'
        )
    return eligible_passages


def _plan_sharded_snapshot(
    lib,
    config,
    cache,
    *,
    allowed_file_ids=None,
    source_bindings=None,
    previous=None,
    force=False,
    expected_generation=None,
    on_rebuilt_window=None,
):
    """Plan per-work shard reuse vs incremental segmentation without retaining window text."""
    (
        generation,
        cat,
        windowing_ver,
        allowed_file_ids,
        source_bindings,
        snapshot_id,
        restricted_works,
        restricted_files,
    ) = _snapshot_identity(
        lib,
        config,
        allowed_file_ids=allowed_file_ids,
        source_bindings=source_bindings,
        expected_generation=expected_generation,
    )
    root = _root(lib)
    config_hash = provider.canonical_hash(config)
    allowed = set(allowed_file_ids) if allowed_file_ids is not None else None
    authorized_files = {
        fid: {'sha256': record['sha256']}
        for fid, record in cat['files'].items()
        if record.get('available') and record.get('state') == 'ready'
        and fid not in restricted_files
        and (allowed is None or fid in allowed)
    }
    work_auth_files: dict[str, dict[str, dict[str, str]]] = {}
    for fid, binding in authorized_files.items():
        wid = cat['files'][fid].get('work_id')
        if wid:
            work_auth_files.setdefault(wid, {})[fid] = binding

    active_ops = _require_valid_operations(root)
    prev_reusable_works: dict[str, dict[str, Any]] = {}
    if (
        not force
        and is_sharded_generation(previous)
        and isinstance(previous.get('config'), dict)
        and provider.canonical_hash(previous['config']) == config_hash
    ):
        try:
            validate_sharded_manifest(previous)
            prev_reusable_works = previous.get('works', {})
        except (ValueError, OSError):
            prev_reusable_works = {}

    tokenizer_box: list[Any] = [None]
    work_plans: list[dict[str, Any]] = []
    effective_allowed = _effective_allowed_files(cat, allowed, restricted_files)
    with lib._db() as source:
        is_sharded_exact = bool(getattr(source, 'is_sharded', False))
        _assert_source_exact_generation(source, expected_generation, during_processing=False)
        exact_manifest = source.manifest if is_sharded_exact else None
        work_ids_ordered = (
            sorted(source.work_order)
            if is_sharded_exact
            else sorted(row[0] for row in source.execute('SELECT id FROM works'))
        )
        for wid in work_ids_ordered:
            if wid in restricted_works:
                continue
            w_auth = work_auth_files.get(wid, {})
            exact_entry = exact_manifest['works'].get(wid) if exact_manifest else None
            if exact_entry is not None and exact_entry.get('nonboilerplate_passages', 0) == 0:
                continue
            if allowed is not None and not w_auth:
                continue

            prev_entry = prev_reusable_works.get(wid)
            expected_dims = int(config['dimensions']) if isinstance(config.get('dimensions'), int) else None
            # Fast path A: exact shard identity and authorized work files are unchanged.
            if (
                prev_entry is not None
                and exact_entry is not None
                and prev_entry.get('exact_shard_id') == exact_entry.get('shard_id')
                and prev_entry.get('exact_work_signature') == exact_entry.get('work_signature')
                and prev_entry.get('authorized_work_files') == w_auth
                and _can_reuse_semantic_shard(root, wid, prev_entry, active_ops, expected_dims=expected_dims)
            ):
                work_plans.append({'work_id': wid, 'action': 'reuse', 'entry': dict(prev_entry)})
                continue

            eligible_passages, work_file_ids = _load_eligible_work_passages(
                source, is_sharded_exact, cat, wid, effective_allowed
            )
            if not eligible_passages:
                continue

            work_sig = _compute_work_semantic_signature(config_hash, windowing_ver, wid, eligible_passages)
            # Fast path B: exact shard changed (e.g. non-semantic notes curation or verified file rename),
            # but every semantic input (title, headings, passages, file_ids) is identical.
            if (
                prev_entry is not None
                and prev_entry.get('work_signature') == work_sig
                and _can_reuse_semantic_shard(root, wid, prev_entry, active_ops, expected_dims=expected_dims)
            ):
                reused_entry = {
                    **prev_entry,
                    'exact_shard_id': exact_entry.get('shard_id') if exact_entry else None,
                    'exact_work_signature': exact_entry.get('work_signature') if exact_entry else None,
                    'authorized_work_files': w_auth,
                    'file_ids': sorted(work_file_ids),
                    'files': {fid: {'sha256': cat['files'][fid]['sha256']} for fid in sorted(work_file_ids)},
                }
                work_plans.append({'work_id': wid, 'action': 'reuse', 'entry': reused_entry})
                continue

            win_count = 0
            covered_files: set[str] = set()
            unique_hashes: set[str] = set()
            for row in _iter_work_windows(
                wid,
                eligible_passages,
                cache,
                config,
                tokenizer_box,
                include_text=(on_rebuilt_window is not None),
            ):
                win_count += 1
                unique_hashes.add(row[5])
                covered_files.update(row[7])
                if on_rebuilt_window is not None:
                    on_rebuilt_window(row)
            if win_count == 0:
                continue
            work_plans.append({
                'work_id': wid,
                'action': 'rebuild',
                'work_signature': work_sig,
                'exact_shard_id': exact_entry.get('shard_id') if exact_entry else None,
                'exact_work_signature': exact_entry.get('work_signature') if exact_entry else None,
                'authorized_work_files': w_auth,
                'windows_count': win_count,
                'unique_text_hashes': len(unique_hashes),
                'file_ids': sorted(covered_files),
                'files': {fid: {'sha256': cat['files'][fid]['sha256']} for fid in sorted(covered_files)},
            })
    cache.commit()

    all_files: dict[str, dict[str, str]] = {}
    work_ids_result: list[str] = []
    total_windows = 0
    for plan in work_plans:
        work_ids_result.append(plan['work_id'])
        if plan['action'] == 'reuse':
            total_windows += plan['entry']['windows']
            all_files.update(plan['entry']['files'])
        else:
            total_windows += plan['windows_count']
            all_files.update(plan['files'])

    metadata = {
        'schema_version': SHARD_SCHEMA_VERSION,
        'format': GENERATION_FORMAT,
        'snapshot_id': snapshot_id,
        'exact_generation': generation,
        'config': config,
        'windows': total_windows,
        'work_ids': sorted(work_ids_result),
        'files': {fid: all_files[fid] for fid in sorted(all_files)},
        'allowed_file_ids': allowed_file_ids,
        'authorized_files': authorized_files,
        'excluded_local_only_work_ids': sorted(restricted_works),
        'excluded_local_only_file_ids': sorted(restricted_files),
        'source_scope': 'whole_library' if allowed_file_ids is None else 'intake',
        'created_at': now(),
    }
    _validate_files(lib, metadata)
    return metadata, work_plans


def _snapshot(
    lib,
    config,
    cache,
    *,
    allowed_file_ids=None,
    source_bindings=None,
    previous=None,
    sharded=False,
    force=False,
    expected_generation=None,
    on_rebuilt_window=None,
):
    if sharded:
        return _plan_sharded_snapshot(
            lib,
            config,
            cache,
            allowed_file_ids=allowed_file_ids,
            source_bindings=source_bindings,
            previous=previous,
            force=force,
            expected_generation=expected_generation,
            on_rebuilt_window=on_rebuilt_window,
        )
    (
        generation,
        cat,
        _windowing_ver,
        allowed_file_ids,
        source_bindings,
        snapshot_id,
        restricted_works,
        restricted_files,
    ) = _snapshot_identity(
        lib,
        config,
        allowed_file_ids=allowed_file_ids,
        source_bindings=source_bindings,
        expected_generation=expected_generation,
    )
    folder = _root(lib) / 'snapshots'
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (snapshot_id + '.sqlite3')
    meta_path = folder / (snapshot_id + '.json')
    existing = read_json(meta_path)
    if existing and target.exists():
        with open_sqlite(target.as_uri() + '?mode=ro', uri=True) as check:
            if check.execute('PRAGMA quick_check').fetchone()[0] == 'ok':
                _validate_files(lib, existing)
                return existing, target
    temporary = folder / (snapshot_id + '.pending.sqlite3')
    begin_operation(_root(lib), 'snapshot', snapshot_id)
    temporary.unlink(missing_ok=True)
    db = sqlite3.connect(temporary)
    try:
        db.executescript('''
            CREATE TABLE windows(ordinal INTEGER PRIMARY KEY, id TEXT UNIQUE, work_id TEXT, passage_id TEXT, section_id TEXT, text_hash TEXT, text TEXT, file_ids TEXT, char_start INTEGER, char_end INTEGER);
            CREATE INDEX window_hash ON windows(text_hash);
        ''')
        native_openai = config.get('window_tokenizer') == openai_windowing.TOKENIZER
        tokenizer = _load_window_tokenizer(config)
        allowed = set(allowed_file_ids) if allowed_file_ids is not None else None
        authorized_files = {fid: {'sha256': record['sha256']} for fid, record in cat['files'].items()
                            if record.get('available') and record.get('state') == 'ready'
                            and fid not in restricted_files
                            and (allowed is None or fid in allowed)}
        works = set()
        files = set()
        counter = 0
        with lib._db() as source:
            if getattr(source, 'is_sharded', False):
                if expected_generation is not None and source.generation != expected_generation:
                    raise ExactGenerationChanged('The exact index changed before semantic indexing started; retry to check disk space against the current exact index.')
                def _iter_passages():
                    for _wid, shard_db in source.iter_work_shards(sorted(w for w in source.work_order if w not in restricted_works)):
                        yield from shard_db.execute(
                            'SELECT p.*, w.title FROM passages p JOIN works w ON w.id=p.work_id '
                            'WHERE p.boilerplate=0 ORDER BY p.ordinal'
                        )
                passage_iter = _iter_passages()
            else:
                if expected_generation is not None:
                    gen_row = source.execute("SELECT value FROM metadata WHERE key='generation'").fetchone()
                    if not gen_row or gen_row[0] != expected_generation:
                        raise ExactGenerationChanged('The exact index changed before semantic indexing started; retry to check disk space against the current exact index.')
                passage_iter = source.execute('SELECT p.*, w.title FROM passages p JOIN works w ON w.id=p.work_id WHERE p.boilerplate=0 ORDER BY p.work_id,p.ordinal')
            for p in passage_iter:
                if p['work_id'] in restricted_works:
                    continue
                data = json.loads(p['data'])
                file_ids = data['file_ids']
                if restricted_files and (set(file_ids) & restricted_files):
                    continue
                if allowed is not None and not set(file_ids).issubset(allowed):
                    continue
                if any(not cat['files'].get(fid, {}).get('available') or cat['files'][fid].get('state') != 'ready' for fid in file_ids):
                    continue
                segmenter = openai_windowing.segments if native_openai else _segments
                segments = segmenter(cache, tokenizer, p['title'], p['heading'], p['text'])
                for part in segments:
                    db.execute('INSERT INTO windows VALUES(?,?,?,?,?,?,?,?,?,?)',
                               (counter, stable('window', p['id'], part['char_start'], part['char_end']), p['work_id'], p['id'], p['section_id'], _hash_text(part['text']), part['text'], json.dumps(file_ids), part['char_start'], part['char_end']))
                    counter += 1
                if segments:
                    works.add(p['work_id'])
                    files.update(file_ids)
        db.commit()
        cache.commit()
    finally:
        db.close()
    metadata = {'schema_version': SCHEMA_VERSION, 'snapshot_id': snapshot_id,
                'exact_generation': generation, 'config': config, 'windows': counter,
                'work_ids': sorted(works), 'files': {fid: {'sha256': cat['files'][fid]['sha256']} for fid in sorted(files)},
                'allowed_file_ids': allowed_file_ids, 'authorized_files': authorized_files,
                'excluded_local_only_work_ids': sorted(restricted_works),
                'excluded_local_only_file_ids': sorted(restricted_files),
                'source_scope': 'whole_library' if allowed_file_ids is None else 'intake',
                'created_at': now()}
    _validate_files(lib, metadata)
    os.replace(temporary, target)
    atomic_json(meta_path, metadata)
    if _plain(folder, directory=True):
        _fsync_dir(folder)
    finish_operation(_root(lib), 'snapshot', snapshot_id)
    return metadata, target


def _put_vectors(cache, hashes, vectors, dimensions, origin):
    matrix = provider._validate_vectors(vectors, len(hashes), dimensions)
    for key, vector in zip(hashes, matrix):
        cache.execute('INSERT OR IGNORE INTO vectors VALUES(?,?,?,?)', (key, dimensions, vector.tobytes(), origin))
    cache.commit()


def _get_vector(cache, key, dimensions):
    row = cache.execute('SELECT dimensions,vector FROM vectors WHERE text_hash=?', (key,)).fetchone()
    if not row:
        return None
    if row[0] != dimensions:
        raise ValueError('Cached semantic vector dimensions changed; paid processing stopped.')
    vector = np.frombuffer(row[1], dtype=np.float32)
    return provider._validate_vectors(vector.reshape(1, -1), 1, dimensions)[0]


def _import_pilot(lib, cache, config):
    """Import only fully bound, identical pilot text/config without changing it."""
    engine = config['engine']
    pilot = lib.state / 'pilot'
    info = read_json(pilot / engine / 'engine.json')
    if not info or any(info.get(key) != value for key, value in config.items()):
        return 0
    try:
        manifest, windows = provider._validate_manifest(lib)
    except ValueError:
        return 0
    if info.get('manifest_hash') != provider.canonical_hash(manifest) or info.get('windows_sha256') != manifest.get('windows_sha256'):
        return 0
    marker = 'pilot:' + str(info['cache_fingerprint'])
    if cache.execute('SELECT 1 FROM metadata WHERE key=?', (marker,)).fetchone():
        return 0
    batch_size = 64 if engine == 'openai' else 128
    folder = pilot / engine / 'builds' / info['cache_fingerprint']
    imported = 0
    for offset in range(0, len(windows), batch_size):
        part = windows[offset:offset + batch_size]
        key = provider.canonical_hash({'binding': info['cache_fingerprint'], 'offset': offset, 'windows': part})
        path = folder / ('batch-' + key + '.npy')
        if not path.exists():
            continue
        vectors = provider._load_vectors(path, len(part), config['dimensions'])
        _put_vectors(cache, [_hash_text(w['text']) for w in part], vectors, config['dimensions'], 'frozen pilot')
        imported += len(part)
    cache.execute('INSERT OR REPLACE INTO metadata VALUES(?,?)', (marker, str(imported)))
    cache.commit()
    return imported


def _progress(lib, engine, state, **details):
    record = {'engine': engine, 'state': state, 'updated_at': now(), **details}
    atomic_json(_root(lib) / 'progress.json', record)
    return record


def _persist_openai_windowing_marker(lib, config):
    if lib is None or not isinstance(config, dict) or config.get('engine') != 'openai':
        return
    marker = _root(lib) / 'windowing-openai.json'
    if not marker.exists():
        atomic_json(marker, config)


def _build_config(engine, lib=None):
    if engine != 'openai':
        return provider.embedding_config(engine)
    # Never change an existing paid cache's segmentation implicitly. Published
    # indexes can be queried without loading any tokenizer at all.
    selected = None
    marker = _root(lib) / 'windowing-openai.json' if lib is not None else None
    if lib is not None:
        current = _current(lib)
        if current.get('engine') == 'openai':
            selected = current.get('config')
            if not isinstance(selected, dict) or not selected:
                raise ValueError('The published OpenAI generation lost its window configuration. Restore its metadata before rebuilding; no automatic reembedding was started.')
        if selected is None:
            selected = read_json(marker)
        if selected is None:
            legacy = {}
            for path in (_root(lib) / 'snapshots').glob('*.json'):
                candidate = read_json(path, {}).get('config', {})
                if candidate.get('engine') == 'openai' and candidate.get('window_tokenizer') == provider.LOCAL_MODEL:
                    legacy[provider.canonical_hash(candidate)] = candidate
            if len(legacy) > 1:
                raise ValueError('Multiple legacy OpenAI window configurations were retained. Restore the intended published generation before rebuilding; no automatic reembedding was started.')
            selected = next(iter(legacy.values()), None)
    if selected is None and lib is not None:
        for path in (_root(lib) / 'cache').glob('*/content.sqlite3'):
            try:
                with open_sqlite(path.as_uri() + '?mode=ro', uri=True) as cache:
                    retained = cache.execute('SELECT 1 FROM vectors WHERE dimensions=? LIMIT 1', (provider.OPENAI_DIMENSIONS,)).fetchone()
            except sqlite3.Error:
                raise ValueError('A retained semantic cache is unreadable. Restore its configuration and metadata before rebuilding; no automatic reembedding was started.') from None
            if retained:
                raise ValueError('Paid OpenAI vectors remain but their window configuration is missing. Restore a published generation, snapshot, or windowing-openai.json before rebuilding; no automatic reembedding was started.')
    if selected is None:
        selected = openai_windowing.config()
    if (not isinstance(selected, dict) or selected.get('engine') != 'openai'
            or selected.get('model') != provider.OPENAI_MODEL or selected.get('dimensions') != provider.OPENAI_DIMENSIONS
            or selected.get('window_tokenizer') not in (provider.LOCAL_MODEL, openai_windowing.TOKENIZER)):
        raise ValueError('The saved OpenAI window configuration is invalid; existing caches are retained.')
    return selected


def intake_source_bindings(lib, files):
    """Carry the job's original source hashes all the way to the provider stage."""
    approved = {item['path']: item['sha256'] for item in files}
    result = {}
    for fid, record in lib._catalog()['files'].items():
        if record.get('path') not in approved:
            continue
        expected = approved[record['path']]
        if record.get('sha256') != expected:
            raise ValueError('An intake source changed after its authorization; resume against the intended source version.')
        if record.get('available') and record.get('state') == 'ready':
            result[fid] = {'sha256': expected}
    return result


def intake_file_ids(lib, files):
    return sorted(intake_source_bindings(lib, files))


def _merge_intake_scope(lib, file_ids, current, engine, source_bindings=None):
    if file_ids is None:
        if source_bindings is not None:
            raise ValueError('Hash-bound semantic sources require an explicit file scope.')
        return None, None
    if not isinstance(file_ids, (list, tuple, set, frozenset)) or any(not isinstance(fid, str) for fid in file_ids):
        raise ValueError('An intake semantic scope must contain explicit source file identifiers.')
    full_catalog = lib._catalog()
    catalog = full_catalog['files']
    if any(fid not in catalog for fid in file_ids):
        raise ValueError('An authorized semantic source is no longer in the catalog.')
    external = is_external_semantic_engine(engine)
    restricted_files = local_only_file_ids(lib, catalog=full_catalog) if external else set()
    if external and (set(file_ids) & restricted_files):
        raise ExternalAIProhibitedError(
            'Cannot send local-only source files to an external semantic provider.'
        )
    expected = source_bindings if source_bindings is not None else {fid: {'sha256': catalog[fid].get('sha256')} for fid in file_ids}
    if not isinstance(expected, dict) or set(expected) != set(file_ids):
        raise ValueError('Every authorized semantic source needs its original hash binding.')
    bindings = {}
    for fid, binding in expected.items():
        record = catalog[fid]
        if (not isinstance(binding, dict) or record.get('sha256') != binding.get('sha256')
                or not record.get('available') or record.get('state') != 'ready'):
            raise ValueError('An authorized semantic source changed after selection; no expanded source bytes were submitted.')
        bindings[fid] = {'sha256': binding['sha256']}
    # Reuse already-published permission only for the same provider and exact
    # same source bytes. Retain these bindings through snapshot construction.
    prior_sources = []
    if current.get('engine') == engine:
        for key in ('files', 'authorized_files'):
            raw_map = current.get(key)
            if isinstance(raw_map, dict):
                prior_sources.append(raw_map)
    for source_map in prior_sources:
        for fid, binding in source_map.items():
            if not isinstance(fid, str) or not fid or not isinstance(binding, dict) or fid in restricted_files:
                continue
            sha = binding.get('sha256')
            if not isinstance(sha, str) or not sha:
                continue
            record = catalog.get(fid, {})
            if (record.get('sha256') == sha and record.get('available')
                    and record.get('state') == 'ready'):
                bindings[fid] = {'sha256': sha}
    return sorted(bindings), bindings


def _shard_recorded_and_measured_size(
    root: Path,
    entry: dict[str, Any],
    size_key: str,
    file_key: str,
) -> tuple[int | None, int | None]:
    """Return ``(recorded_bytes, measured_bytes)`` for a shard artifact without following symlinks."""
    raw = entry.get(size_key)
    recorded = raw if (type(raw) is int and raw > 0) else None
    measured: int | None = None
    try:
        path = _safe_path(root, entry.get(file_key))
        if _plain(path):
            sz = path.lstat().st_size
            if sz > 0:
                measured = sz
    except (ValueError, OSError):
        pass
    return recorded, measured


def _existing_shard_bytes(root: Path, entry: dict[str, Any]) -> int:
    """Return retained shard byte total, measuring intact files when optional manifest sizes are omitted."""
    idx_rec, idx_meas = _shard_recorded_and_measured_size(root, entry, 'index_bytes', 'index_file')
    win_rec, win_meas = _shard_recorded_and_measured_size(root, entry, 'windows_bytes', 'windows_file')
    return (idx_meas if idx_meas is not None else (idx_rec or 0)) + (
        win_meas if win_meas is not None else (win_rec or 0)
    )


def _budgeted_shard_artifact_size(
    recorded: int | None,
    measured: int | None,
    generic_floor: int,
    *,
    min_plausible: int = 1,
) -> int:
    """Use recorded manifest size only when it matches the file and meets minimum valid size."""
    if (
        recorded is not None
        and measured is not None
        and recorded == measured
        and recorded >= min_plausible
    ):
        return recorded
    return max(recorded or 0, measured or 0, generic_floor)


def estimate_update_disk(
    lib,
    *,
    engine: str | None = None,
    force: bool = False,
    allowed_file_ids=None,
    source_bindings=None,
) -> dict[str, Any]:
    """Read-only estimate of incremental semantic build disk use for status, storage, and disk guards.

    Derives per-work shard sizes from actual retained semantic artifacts when present
    and never mutates library state or calls external providers.
    """
    settings = _settings(lib)
    selected_engine = engine or settings.get('engine') or 'openai'
    if selected_engine not in ('local', 'openai'):
        raise ValueError('Choose local or openai semantic search.')
    dims = provider.LOCAL_DIMENSIONS if selected_engine == 'local' else provider.OPENAI_DIMENSIONS
    bytes_per_window_index = int(dims * 4 * 1.35) + 128
    bytes_per_window_map = 512
    bytes_per_window_cache = int(dims * 4 * 1.6) + 1024
    root = _root(lib)

    exact_active = lib._active()
    if not exact_active:
        return {
            'engine': selected_engine,
            'incremental': False,
            'reusable_works': 0,
            'rebuild_works': 0,
            'removed_works': 0,
            'shared_bytes': 0,
            'estimated_written_bytes': 0,
            'estimated_cache_growth_bytes': 0,
            'estimated_peak_disk_bytes': 0,
        }

    with semantic_reader(root, create=False):
        current = _current(lib)
        current_engine_matches = current.get('engine') == selected_engine
        current_ready = current_engine_matches and _generation_ready(root, current)
        # Validate the committed sharded manifest independently of per-shard payload
        # health so a single damaged shard still reuses intact siblings and checks
        # content.sqlite3 for its cached vectors (matching _plan_sharded_snapshot).
        sharded_current = (
            current_engine_matches
            and is_sharded_generation(current)
            and _generation_manifest_committed(root, current)
        )
        prev_works: dict[str, dict[str, Any]] = current.get('works', {}) if sharded_current else {}
        active_ops = _require_valid_operations(root)

    if allowed_file_ids is not None or source_bindings is not None:
        allowed_file_ids, source_bindings = _merge_intake_scope(
            lib, allowed_file_ids, current, selected_engine, source_bindings
        )

    cat = lib._catalog()
    external = is_external_semantic_engine(selected_engine)
    restricted_works = local_only_work_ids(lib, catalog=cat) if external else set()
    restricted_files = local_only_file_ids(lib, catalog=cat, restricted_works=restricted_works) if external else set()
    current_excluded = sorted(restricted_works)
    current_excluded_files = sorted(restricted_files)
    current_indexed_works = _generation_work_ids(current, allow_empty=not bool(current.get('windows')))
    current_excluded_valid = _valid_work_id_set(current.get('excluded_local_only_work_ids', []), allow_empty=True)
    current_excluded_files_valid = _valid_work_id_set(current.get('excluded_local_only_file_ids', []), allow_empty=True)
    current_auth_files = _generation_authorized_files(current)

    # When not forced and all published artifacts are intact for the matching exact
    # generation and scope, build_index(force=False) returns unchanged without opening
    # content.sqlite3 or rewriting shards.
    if (
        not force
        and current_ready
        and current_indexed_works is not None
        and current_excluded_valid is not None
        and current_excluded_files_valid is not None
        and current_auth_files is not None
        and current.get('exact_generation') == exact_active.get('generation')
        and current.get('allowed_file_ids') == allowed_file_ids
        and sorted(current_excluded_valid) == current_excluded
        and sorted(current_excluded_files_valid) == current_excluded_files
        and not (current_indexed_works & restricted_works)
        and not (current_auth_files & restricted_files)
        and (allowed_file_ids is None or current.get('authorized_files') == source_bindings)
    ):
        shared_existing = (
            sum(_existing_shard_bytes(root, e) for e in prev_works.values())
            if sharded_current
            else 0
        )
        return {
            'engine': selected_engine,
            'incremental': sharded_current,
            'reusable_works': len(prev_works) if sharded_current else int(current.get('coverage_books', 0)),
            'rebuild_works': 0,
            'removed_works': 0,
            'shared_bytes': shared_existing,
            'estimated_written_bytes': 0,
            'estimated_cache_growth_bytes': 0,
            'estimated_peak_disk_bytes': 0,
        }

    allowed = set(allowed_file_ids) if allowed_file_ids is not None else None
    authorized_files = {
        fid: {'sha256': record['sha256']}
        for fid, record in cat.get('files', {}).items()
        if record.get('available') and record.get('state') == 'ready'
        and fid not in restricted_files
        and (allowed is None or fid in allowed)
    }
    work_auth_files: dict[str, dict[str, dict[str, str]]] = {}
    for fid, binding in authorized_files.items():
        wid = cat['files'][fid].get('work_id')
        if wid:
            work_auth_files.setdefault(wid, {})[fid] = binding

    from . import exact_index
    exact_works_meta: dict[str, dict[str, Any]] = {}
    if exact_index.is_sharded_active(exact_active):
        try:
            exact_manifest = exact_index.load_active_manifest(lib, exact_active)
            exact_works_meta = exact_manifest.get('works', {})
        except (ValueError, OSError):
            exact_works_meta = {}
    else:
        with lib._db() as db:
            for row in db.execute(
                'SELECT w.id, count(CASE WHEN p.boilerplate=0 THEN 1 END) FROM works w '
                'LEFT JOIN passages p ON p.work_id=w.id GROUP BY w.id'
            ):
                exact_works_meta[row[0]] = {'nonboilerplate_passages': int(row[1])}

    # Derive empirical bytes/passage ratio from existing measured semantic artifacts.
    measured_bytes = 0
    measured_passages = 0
    if sharded_current:
        for wid, entry in prev_works.items():
            idx_rec, idx_meas = _shard_recorded_and_measured_size(root, entry, 'index_bytes', 'index_file')
            win_rec, win_meas = _shard_recorded_and_measured_size(root, entry, 'windows_bytes', 'windows_file')
            if (
                idx_meas is not None
                and win_meas is not None
                and (idx_rec is None or idx_rec == idx_meas)
                and (win_rec is None or win_rec == win_meas)
            ):
                measured_bytes += idx_meas + win_meas
                measured_passages += max(1, int(exact_works_meta.get(wid, {}).get('nonboilerplate_passages', entry.get('windows', 1))))
    elif current_ready and not sharded_current:
        try:
            idx_size = _safe_path(root, current.get('index_file')).lstat().st_size
            win_size = _safe_path(root, current.get('windows_file')).lstat().st_size
            measured_bytes = idx_size + max(4096, win_size // 4)
            measured_passages = max(1, int(current.get('windows', 1)))
        except (ValueError, OSError):
            measured_bytes = 0
            measured_passages = 0
    empirical_bytes_per_passage = (measured_bytes / measured_passages) if (measured_bytes > 0 and measured_passages > 0) else 0.0

    reusable_works = 0
    rebuild_works = 0
    shared_bytes = 0
    est_new_shards_bytes = 0
    est_cache_growth_bytes = 0
    max_single_shard_db_bytes = 0
    target_work_ids: set[str] = set()
    rebuild_items: list[tuple[str, int, bool]] = []

    legacy_bindings = current.get('authorized_files')
    if not isinstance(legacy_bindings, dict):
        legacy_bindings = current.get('files')

    for wid, wmeta in sorted(exact_works_meta.items()):
        if wid in restricted_works:
            continue
        nonbp = int(wmeta.get('nonboilerplate_passages', 0))
        if nonbp <= 0:
            continue
        w_auth = work_auth_files.get(wid, {})
        if not w_auth:
            continue
        target_work_ids.add(wid)
        known_prev = prev_works.get(wid) if sharded_current else None
        prev_entry = known_prev if not force else None
        if (
            prev_entry is not None
            and 'shard_id' in wmeta
            and prev_entry.get('exact_shard_id') == wmeta.get('shard_id')
            and prev_entry.get('exact_work_signature') == wmeta.get('work_signature')
            and prev_entry.get('authorized_work_files') == w_auth
            and _can_reuse_semantic_shard(root, wid, prev_entry, active_ops, expected_dims=_expected_dimensions(current))
        ):
            reusable_works += 1
            shared_bytes += _existing_shard_bytes(root, prev_entry)
            continue

        rebuild_works += 1
        shard_file_bytes = int(wmeta.get('shard_bytes', 0))
        fts_tokens = int(wmeta.get('fts_total_tokens', 0))
        token_windows = (fts_tokens + 249) // 250 if fts_tokens > 0 else 0
        shard_windows = shard_file_bytes // 4096 if shard_file_bytes > 0 else 0
        candidate_cached = False
        if known_prev is not None:
            prev_win = max(1, int(known_prev.get('windows', 1)))
            same_exact = (
                'shard_id' in wmeta
                and known_prev.get('exact_shard_id') == wmeta.get('shard_id')
                and known_prev.get('exact_work_signature') == wmeta.get('work_signature')
                and known_prev.get('authorized_work_files') == w_auth
            )
            if same_exact:
                candidate_cached = True
                est_windows = prev_win
                idx_rec, idx_meas = _shard_recorded_and_measured_size(
                    root, known_prev, 'index_bytes', 'index_file'
                )
                win_rec, win_meas = _shard_recorded_and_measured_size(
                    root, known_prev, 'windows_bytes', 'windows_file'
                )
                generic_idx = est_windows * bytes_per_window_index + 4096
                generic_win = max(8192, est_windows * bytes_per_window_map + 4096)
                est_idx_bytes = _budgeted_shard_artifact_size(
                    idx_rec, idx_meas, generic_idx, min_plausible=est_windows * dims * 4
                )
                est_db_bytes = _budgeted_shard_artifact_size(
                    win_rec, win_meas, generic_win, min_plausible=4096
                )
                est_shard_bytes = est_idx_bytes + est_db_bytes
            else:
                est_windows = max(nonbp, prev_win, token_windows, shard_windows)
                scale = est_windows / prev_win
                idx_rec, idx_meas = _shard_recorded_and_measured_size(root, known_prev, 'index_bytes', 'index_file')
                win_rec, win_meas = _shard_recorded_and_measured_size(root, known_prev, 'windows_bytes', 'windows_file')
                prev_idx = max(idx_rec or 0, idx_meas or 0)
                prev_win_bytes = max(win_rec or 0, win_meas or 0)
                prev_total = prev_idx + prev_win_bytes
                floor_bytes = est_windows * (bytes_per_window_index + bytes_per_window_map) + 8192
                est_shard_bytes = max(int(prev_total * scale), floor_bytes)
                est_db_bytes = max(
                    int((prev_win_bytes or 8192) * scale),
                    est_windows * bytes_per_window_map + 4096,
                )
        else:
            est_windows = max(nonbp, token_windows, shard_windows)
            floor_bytes = est_windows * (bytes_per_window_index + bytes_per_window_map) + 8192
            if empirical_bytes_per_passage > 0:
                est_shard_bytes = max(floor_bytes, int(nonbp * empirical_bytes_per_passage))
            else:
                est_shard_bytes = floor_bytes
            est_db_bytes = max(8192, est_windows * bytes_per_window_map + 4096)
            if (
                current_ready
                and not sharded_current
                and current.get('exact_generation') == exact_active.get('generation')
                and current_indexed_works is not None
                and wid in current_indexed_works
                and isinstance(legacy_bindings, dict)
                and all(
                    isinstance(binding.get('sha256'), str)
                    and bool(binding.get('sha256'))
                    and isinstance(legacy_bindings.get(fid), dict)
                    and legacy_bindings[fid].get('sha256') == binding.get('sha256')
                    for fid, binding in w_auth.items()
                )
            ):
                candidate_cached = True

        est_new_shards_bytes += est_shard_bytes
        max_single_shard_db_bytes = max(max_single_shard_db_bytes, est_db_bytes)
        rebuild_items.append((wid, est_windows, candidate_cached))

    # Verify vector presence in content.sqlite3 before crediting zero cache growth
    # for rebuilt works whose inputs match the previous generation (e.g. force=True).
    candidate_cached_works = {wid for wid, _ew, cand in rebuild_items if cand}
    missing_by_work = (
        _missing_cached_windows_by_work(root, current, candidate_cached_works)
        if candidate_cached_works
        else {}
    )
    for wid, est_windows, candidate_cached in rebuild_items:
        if not candidate_cached:
            est_cache_growth_bytes += est_windows * bytes_per_window_cache
            continue
        missing_cnt, total_cnt = missing_by_work.get(wid, (1, 1))
        if missing_cnt > 0:
            missing_windows = (
                est_windows
                if total_cnt <= 0 or missing_cnt >= total_cnt
                else max(missing_cnt, math.ceil(est_windows * (missing_cnt / total_cnt)))
            )
            est_cache_growth_bytes += missing_windows * bytes_per_window_cache

    removed_works = len(set(prev_works) - target_work_ids) if sharded_current else 0
    total_target_works = reusable_works + rebuild_works
    # Count every authorized file binding that build_index serializes into the manifest,
    # sizing sharded-work files for both top-level and per-work bindings while empty-work
    # files get the single top-level binding allowance.
    sharded_fids = [fid for wid in target_work_ids for fid in work_auth_files.get(wid, ())]
    sharded_fid_set = set(sharded_fids)
    empty_fids = [fid for fid in authorized_files if fid not in sharded_fid_set]
    est_manifest_bytes = _estimate_sharded_manifest_bytes(
        total_target_works,
        sharded_fids,
        empty_fids,
        excluded_ids=(*restricted_works, *restricted_files),
    )
    estimated_written_bytes = est_new_shards_bytes + est_manifest_bytes
    shard_build_peak = est_new_shards_bytes + est_cache_growth_bytes + max_single_shard_db_bytes * 2
    publish_peak = est_new_shards_bytes + est_cache_growth_bytes + est_manifest_bytes * 2
    estimated_peak_disk_bytes = max(shard_build_peak, publish_peak)

    return {
        'engine': selected_engine,
        'incremental': bool(sharded_current and not force),
        'reusable_works': reusable_works,
        'rebuild_works': rebuild_works,
        'removed_works': removed_works,
        'shared_bytes': shared_bytes,
        'estimated_written_bytes': estimated_written_bytes,
        'estimated_cache_growth_bytes': est_cache_growth_bytes,
        'estimated_peak_disk_bytes': estimated_peak_disk_bytes,
    }


def estimate_index(lib, *, engine=None):
    """Count current uncached input tokens without sending source text anywhere."""
    settings = _settings(lib)
    engine = _validate_engine(engine or settings.get('engine') or 'openai')
    if not lib._active():
        raise ValueError('Create the local text index first with library sync --exact; estimation never grants paid permission.')
    local_cand = _local_candidate_id(engine)
    if local_cand is not None:
        from .local_embeddings import estimate_local_candidate_disk
        est = estimate_local_candidate_disk(lib, local_cand)
        return {
            **est,
            'engine': engine,
            'coverage_books': est['total_works'],
            'total_books': len(lib._catalog().get('works', {})),
            'eligible_books': len(lib._catalog().get('works', {})),
            'local_only_skipped_books': 0,
            'estimated_api_dollars': 0,
            'authorization_changed': False,
            'local_cache_writes': False,
        }
    import tiktoken
    from .disk_guard import InsufficientDiskSpace, check_build_space, reword_refusal
    check_build_space(lib, 'semantic_snapshot', engine=engine)
    root = _validate_semantic_root_path(lib)
    lock_created = not (root / 'writer.lock').exists()
    with (provider.local_offline_only(True) if engine == 'local' else contextlib.nullcontext()):
        with writer(root):
            try:
                space_check = check_build_space(lib, 'semantic_snapshot', engine=engine)
            except InsufficientDiskSpace as exc:
                if lock_created:
                    raise reword_refusal(
                        exc,
                        reassurance='No snapshot, cache preparation, or paid requests were started.',
                        lock_created=True,
                    ) from None
                raise
            checked_generation = space_check.get('exact_generation')
            if not checked_generation or lib._active().get('generation') != checked_generation:
                raise ExactGenerationChanged('The exact index changed before semantic snapshot preparation started; retry to check disk space against the current exact index.')
            config = _build_config(engine, lib)
            if lib._active().get('generation') != checked_generation:
                raise ExactGenerationChanged('The exact index changed before semantic snapshot preparation started; retry to check disk space against the current exact index.')
            current = _current(lib)
            disk_estimate = estimate_update_disk(lib, engine=engine)
            _persist_openai_windowing_marker(lib, config)
            cache = _cache(_root(lib), config)
            try:
                imported = _import_pilot(lib, cache, config)
                encoding = tiktoken.get_encoding('cl100k_base')
                count = tokens = 0
                seen_hashes: set[str] = set()

                def _count_uncached_window(row) -> None:
                    nonlocal count, tokens
                    key, text = row[5], row[6]
                    if key in seen_hashes:
                        return
                    seen_hashes.add(key)
                    if cache.execute('SELECT 1 FROM vectors WHERE text_hash=?', (key,)).fetchone():
                        return
                    count += 1
                    tokens += len(encoding.encode(text, disallowed_special=()))

                snapshot, _work_plans = _snapshot(
                    lib,
                    config,
                    cache,
                    previous=current,
                    sharded=True,
                    expected_generation=checked_generation,
                    on_rebuilt_window=_count_uncached_window,
                )
                if lib._active().get('generation') != checked_generation:
                    raise ExactGenerationChanged('The exact index changed while preparing the semantic estimate; retry against the current exact index.')
                current = _current(lib)
                completed = settings.get('openai_initial_complete') or current.get('initial_build_completed') or (current.get('budget_scope') == 'initial' and current.get('source_scope', 'whole_library') == 'whole_library')
                scope = 'monthly' if completed else 'initial'
                total_books = len(lib._catalog().get('works', {}))
                skipped_books = len(snapshot.get('excluded_local_only_work_ids', []))
                return {'engine': engine, 'scope': scope, 'windows': snapshot['windows'], 'coverage_books': len(snapshot['work_ids']),
                        'total_books': total_books,
                        'eligible_books': max(0, total_books - skipped_books),
                        'local_only_skipped_books': skipped_books,
                        'uncached_unique_windows': count, 'uncached_tokens': tokens,
                        'estimated_api_dollars': round(tokens * .13 / 1_000_000, 6) if engine == 'openai' else 0,
                        'estimated_peak_disk_bytes': disk_estimate['estimated_peak_disk_bytes'],
                        'pilot_vectors_imported': imported, 'budget': Budget(lib.state).report(),
                        'authorization_changed': False, 'local_cache_writes': True}
            finally:
                cache.close()


def _retain_generations(lib):
    try:
        return prune_locked(lib, apply=True)
    except (OSError, ValueError) as exc:
        # Cleanup failure must not invalidate a published index.
        return {'applied': False, 'error': type(exc).__name__}


def _lstat_path_kind(path: Path) -> str:
    """Classify ``path`` via ``os.lstat`` without conflating I/O or permission errors with absence."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return 'missing'
    except OSError:
        return 'error'
    if stat.S_ISLNK(st.st_mode):
        return 'symlink'
    if stat.S_ISDIR(st.st_mode):
        return 'dir'
    if stat.S_ISREG(st.st_mode):
        return 'file'
    return 'other'


def _require_ordinary_dir(path: Path, message: str) -> None:
    """Reject symlinked, non-directory, or unreadable paths while allowing genuine absence."""
    kind = _lstat_path_kind(path)
    if kind not in ('missing', 'dir'):
        raise ValueError(message)


def _cleanup_uncommitted_build(root: Path, generation: str | None, created_shards: list[str]) -> None:
    """Clean up only uncommitted artifacts from this failed/interrupted build."""
    if _lstat_path_kind(root) != 'dir':
        return
    if generation is not None:
        gen_dir = root / 'generations'
        gen_dir_kind = _lstat_path_kind(gen_dir)
        if gen_dir_kind == 'missing':
            try:
                finish_operation(root, 'generation', generation)
            except (OSError, ValueError):
                pass
        elif gen_dir_kind == 'dir':
            folder = gen_dir / generation
            folder_kind = _lstat_path_kind(folder)
            if folder_kind == 'dir':
                try:
                    children = list(folder.iterdir())
                except OSError:
                    children = None
                if children is not None and all(
                    _lstat_path_kind(child) == 'file' and _is_owned_generation_child_name(child.name)
                    for child in children
                ):
                    for child in children:
                        try:
                            child.unlink()
                        except OSError:
                            pass
                    try:
                        folder.rmdir()
                    except OSError:
                        pass
                folder_kind = _lstat_path_kind(folder)
            if folder_kind == 'missing' and _lstat_path_kind(gen_dir) == 'dir':
                try:
                    _fsync_dir(gen_dir)
                    synced = True
                except OSError:
                    synced = False
                if synced:
                    try:
                        finish_operation(root, 'generation', generation)
                    except (OSError, ValueError):
                        pass
    if created_shards:
        shards_dir = root / 'shards'
        shards_dir_kind = _lstat_path_kind(shards_dir)
        if shards_dir_kind == 'missing':
            for shard_id in created_shards:
                try:
                    finish_operation(root, 'shard', shard_id)
                except (OSError, ValueError):
                    pass
        elif shards_dir_kind == 'dir':
            cleaned_shards: list[str] = []
            for shard_id in created_shards:
                removed_all = True
                for path in _shard_files(root, shard_id):
                    kind = _lstat_path_kind(path)
                    if kind == 'missing':
                        continue
                    if kind == 'file':
                        try:
                            path.unlink()
                        except FileNotFoundError:
                            continue
                        except OSError:
                            removed_all = False
                            continue
                        if _lstat_path_kind(path) != 'missing':
                            removed_all = False
                    else:
                        removed_all = False
                if removed_all:
                    cleaned_shards.append(shard_id)
            if cleaned_shards and _lstat_path_kind(shards_dir) == 'dir':
                try:
                    _fsync_dir(shards_dir)
                    synced = True
                except OSError:
                    synced = False
                if synced:
                    for shard_id in cleaned_shards:
                        try:
                            finish_operation(root, 'shard', shard_id)
                        except (OSError, ValueError):
                            pass


def _build_semantic_shard(
    root: Path,
    shard_id: str,
    plan: dict[str, Any],
    windows: list[tuple[Any, ...]],
    cache,
    config: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """Build one immutable per-work semantic shard (.sqlite3 + .usearch).

    Returns ``(manifest_work_entry, transient_overhead_bytes)``.
    """
    if _lstat_path_kind(root) != 'dir':
        raise ValueError('Semantic state requires an ordinary directory.')
    shards_dir = root / 'shards'
    _require_ordinary_dir(shards_dir, 'Semantic shards require an ordinary directory.')
    shards_dir.mkdir(exist_ok=True)
    _require_ordinary_dir(shards_dir, 'Semantic shards require an ordinary directory.')
    begin_operation(root, 'shard', shard_id, action='build')
    pending_db = shards_dir / f'{shard_id}.pending.sqlite3'
    final_db = shards_dir / f'{shard_id}.sqlite3'
    pending_idx = shards_dir / f'{shard_id}.pending.usearch'
    final_idx = shards_dir / f'{shard_id}.usearch'
    for stale in (pending_db, Path(str(pending_db) + '-journal'), pending_idx):
        stale.unlink(missing_ok=True)

    dims = int(config['dimensions'])
    config_hash = provider.canonical_hash(config)
    wid = plan['work_id']

    from usearch.index import Index
    index = Index(ndim=dims, metric='cos', dtype='f32', connectivity=16, expansion_add=128, expansion_search=128)
    try:
        keys: list[int] = []
        vector_batch: list[np.ndarray] = []
        for row in windows:
            ordinal, text_hash = row[0], row[5]
            vector = _get_vector(cache, text_hash, dims)
            if vector is None:
                raise ValueError('A completed embedding cache entry is missing; resume indexing.')
            keys.append(ordinal)
            vector_batch.append(vector)
            if len(keys) >= 256:
                index.add(np.asarray(keys, dtype=np.uint64), np.vstack(vector_batch), threads=6)
                keys = []
                vector_batch = []
        if keys:
            index.add(np.asarray(keys, dtype=np.uint64), np.vstack(vector_batch), threads=6)
        index.save(str(pending_idx))
    finally:
        index.reset()
    idx_fd = os.open(pending_idx, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))
    try:
        os.fsync(idx_fd)
    finally:
        os.close(idx_fd)
    os.replace(pending_idx, final_idx)
    idx_st = final_idx.lstat()
    index_sha256 = _file_sha256(final_idx)

    db = open_sqlite(pending_db)
    try:
        db.executescript(SHARD_WINDOW_SCHEMA)
        db.executemany(
            'INSERT INTO windows VALUES(?,?,?,?,?,?,?,?,?)',
            [
                (row[0], row[1], row[2], row[3], row[4], row[5], json.dumps(row[7]), row[8], row[9])
                for row in windows
            ],
        )
        db.executemany(
            'INSERT INTO metadata VALUES(?,?)',
            [
                ('shard_id', shard_id),
                ('work_id', wid),
                ('work_signature', plan['work_signature']),
                ('config_hash', config_hash),
                ('windows', str(len(windows))),
                ('dimensions', str(dims)),
                ('index_sha256', index_sha256),
            ],
        )
        db.commit()
        db.execute('PRAGMA optimize')
    finally:
        db.close()
    os.replace(pending_db, final_db)
    win_st = final_db.lstat()

    entry = {
        'shard_id': shard_id,
        'index_file': f'shards/{shard_id}.usearch',
        'windows_file': f'shards/{shard_id}.sqlite3',
        'index_sha256': index_sha256,
        'work_signature': plan['work_signature'],
        'exact_shard_id': plan.get('exact_shard_id'),
        'exact_work_signature': plan.get('exact_work_signature'),
        'authorized_work_files': plan.get('authorized_work_files', {}),
        'windows': len(windows),
        'unique_text_hashes': plan['unique_text_hashes'],
        'file_ids': plan['file_ids'],
        'files': plan['files'],
        'index_bytes': idx_st.st_size,
        'windows_bytes': win_st.st_size,
        'index_mtime_ns': idx_st.st_mtime_ns,
        'windows_mtime_ns': win_st.st_mtime_ns,
    }
    # Fresh write-once shard maps omit VACUUM; transient overhead is bounded by SQLite's rollback journal (<= db size + 4 KiB header).
    return entry, win_st.st_size + 4096


def build_index(lib, *, progress=None, force=False, batch_size=None, should_continue=None, budget_scope=None, allowed_file_ids=None, source_bindings=None):
    """Resume approved full-library indexing incrementally, reusing cached vectors and unchanged shards."""
    if budget_scope not in (None, 'monthly', 'initial'):
        raise ValueError('Choose a supported semantic budget scope.')
    if allowed_file_ids is not None and budget_scope == 'initial':
        raise ValueError('The initial allowance is reserved for an explicit full-library build.')
    started = time.perf_counter()
    engine, settings = _approved(lib)
    if not lib._active().get('generation'):
        raise ValueError('Build the exact-text index before semantic indexing.')
    local_cand = _local_candidate_id(engine)
    if local_cand is not None:
        from .local_embeddings import build_local_candidate_index
        state_path = Path(lib.state)
        sem_json_path = state_path / 'semantic.json'
        cat_path = state_path / 'catalog.json'
        _check_ordinary_dir_if_present(state_path, 'Library state directory')
        _check_ordinary_file_if_present(state_path / 'writer.lock', 'Library writer lock')
        _check_ordinary_file_if_present(sem_json_path, 'Semantic status metadata')
        _check_ordinary_file_if_present(cat_path, 'Library catalog')
        local_batch = min(512, max(1, int(batch_size or 32)))
        built = build_local_candidate_index(
            lib,
            local_cand,
            force=force,
            batch_size=local_batch,
            allowed_file_ids=allowed_file_ids,
            source_bindings=source_bindings,
            merge_existing_scope=(allowed_file_ids is not None or source_bindings is not None),
            should_continue=should_continue,
        )
        state_path = Path(lib.state)
        sem_json_path = state_path / 'semantic.json'
        cat_path = state_path / 'catalog.json'
        _check_ordinary_file_if_present(state_path / 'writer.lock', 'Library writer lock')
        with writer(lib.state):
            _approved(lib, engine)
            _check_ordinary_file_if_present(sem_json_path, 'Semantic status metadata')
            has_cat = _check_ordinary_file_if_present(cat_path, 'Library catalog')
            cat = lib._catalog() if has_cat else {'works': {}, 'files': {}, 'acquisitions': {}}
            total_books = len(cat.get('works', {}))
            if built.get('generation') is not None:
                sem_state = (
                    'pending_update'
                    if (built.get('source_scope') == 'intake' and built['coverage_books'] < total_books)
                    else 'ready'
                )
                atomic_json(sem_json_path, {
                    'state': sem_state,
                    'engine': engine,
                    'candidate_id': local_cand,
                    'full_build_approved': True,
                    'scope': built.get('scope', 'whole library'),
                    'source_scope': built.get('source_scope', 'whole_library'),
                    'coverage_books': built['coverage_books'],
                    'total_books': total_books,
                    'eligible_books': total_books,
                    'local_only_skipped_books': 0,
                    'windows': built['windows'],
                    'generation': built.get('generation'),
                })
            if has_cat and refresh_acquisition_statuses(lib, cat):
                atomic_json(cat_path, cat)
            _fsync_dir(state_path)
        return {
            **built,
            'engine': engine,
            'eligible_books': built['total_books'],
            'local_only_skipped_books': 0,
            'seconds': time.perf_counter() - started,
        }
    batch_size = min(256, max(1, int(batch_size or (256 if engine == 'openai' else 128))))
    root = _validate_semantic_root_path(lib)
    from .disk_guard import InsufficientDiskSpace, check_build_space, reword_refusal, semantic_build_needed
    scope_kind = 'intake' if allowed_file_ids is not None else 'whole_library'
    if semantic_build_needed(lib, force=force, allowed_file_ids=allowed_file_ids, source_bindings=source_bindings):
        check_build_space(lib, 'semantic', engine=engine, scope=scope_kind, allowed_file_ids=allowed_file_ids, force=force)
    orig_allowed_file_ids = allowed_file_ids
    orig_source_bindings = source_bindings
    had_prior_prep = False
    lock_created = not (root / 'writer.lock').exists()
    with writer(root):
        _require_ordinary_dir(root, 'Semantic state requires an ordinary directory.')
        _require_ordinary_dir(root / 'generations', 'Semantic generations require an ordinary directory.')
        _require_ordinary_dir(root / 'shards', 'Semantic shards require an ordinary directory.')
        pointer = root / 'current.json'
        if _lstat_path_kind(pointer) not in ('missing', 'file'):
            raise ValueError('Semantic current pointer must be an ordinary file.')
        _require_valid_operations(root)
        for attempt in range(2):
            current = _current(lib)
            allowed_file_ids, source_bindings = _merge_intake_scope(
                lib, orig_allowed_file_ids, current, engine, orig_source_bindings
            )
            if is_external_semantic_engine(engine):
                initial_cat = lib._catalog()
                current_restricted_works = local_only_work_ids(lib, catalog=initial_cat)
                current_restricted_files = local_only_file_ids(
                    lib, catalog=initial_cat, restricted_works=current_restricted_works
                )
                current_excluded = sorted(current_restricted_works)
            else:
                current_restricted_works = set()
                current_restricted_files = set()
                current_excluded = []
            current_indexed_works = _generation_work_ids(current, allow_empty=not bool(current.get('windows')))
            current_excluded_valid = _valid_work_id_set(current.get('excluded_local_only_work_ids', []), allow_empty=True)
            current_excluded_files_valid = _valid_work_id_set(current.get('excluded_local_only_file_ids', []), allow_empty=True)
            current_auth_files = _generation_authorized_files(current)
            if (not force and current.get('engine') == engine
                    and current_indexed_works is not None
                    and current_excluded_valid is not None
                    and current_excluded_files_valid is not None
                    and current_auth_files is not None
                    and current.get('exact_generation') == lib._active().get('generation')
                    and current.get('allowed_file_ids') == allowed_file_ids
                    and sorted(current_excluded_valid) == current_excluded
                    and sorted(current_excluded_files_valid) == sorted(current_restricted_files)
                    and not (current_indexed_works & current_restricted_works)
                    and not (current_auth_files & current_restricted_files)
                    and (allowed_file_ids is None or current.get('authorized_files') == source_bindings)):
                if _generation_ready(root, current):
                    unchanged_result = None
                    with writer(lib.state):
                        cat = lib._catalog()
                        live_restricted_works = (
                            local_only_work_ids(lib, catalog=cat)
                            if is_external_semantic_engine(engine)
                            else set()
                        )
                        live_restricted_files = (
                            local_only_file_ids(lib, catalog=cat, restricted_works=live_restricted_works)
                            if is_external_semantic_engine(engine)
                            else set()
                        )
                        if (
                            current.get('exact_generation') == lib._active().get('generation')
                            and sorted(current_excluded_valid) == sorted(live_restricted_works)
                            and sorted(current_excluded_files_valid) == sorted(live_restricted_files)
                            and not (current_indexed_works & live_restricted_works)
                            and not (current_auth_files & live_restricted_files)
                        ):
                            _validate_files(lib, current)
                            if refresh_acquisition_statuses(lib, cat, published=current):
                                atomic_json(lib.state / 'catalog.json', cat)
                            existing_shared = (
                                sum(_existing_shard_bytes(root, e) for e in current.get('works', {}).values())
                                if is_sharded_generation(current)
                                else 0
                            )
                            reused_count = (
                                len(current.get('works', {}))
                                if is_sharded_generation(current)
                                else int(current.get('coverage_books', 0))
                            )
                            unchanged_result = {
                                **current,
                                'changed': False,
                                'reused_works': reused_count,
                                'rebuilt_works': 0,
                                'removed_works': 0,
                                'written_bytes': 0,
                                'shared_bytes': existing_shared,
                                'peak_disk_bytes': 0,
                                'estimated_peak_disk_bytes': 0,
                                'retention': _retain_generations(lib),
                            }
                    if unchanged_result is not None:
                        _build_settings(lib, engine, current)
                        return unchanged_result
            try:
                space_check = check_build_space(
                    lib,
                    'semantic',
                    engine=engine,
                    scope=scope_kind,
                    allowed_file_ids=allowed_file_ids,
                    force=force,
                )
            except InsufficientDiskSpace as exc:
                if had_prior_prep:
                    raise reword_refusal(
                        exc,
                        prefix='Not enough free disk space to start the semantic index build after the exact index changed.',
                        reassurance='Preparation files from an interrupted attempt remain, but no semantic snapshot, index, or paid requests were started.',
                        preparation_artifacts_retained=True,
                    ) from None
                if lock_created:
                    raise reword_refusal(
                        exc,
                        reassurance='No semantic snapshot, index, cache preparation, or paid requests were started.',
                        lock_created=True,
                    ) from None
                raise
            checked_generation = space_check.get('exact_generation')
            if not checked_generation or lib._active().get('generation') != checked_generation:
                if attempt == 0:
                    continue
                raise ExactGenerationChanged('The exact index changed before semantic indexing started; retry to check disk space against the current exact index.')
            config = _build_config(engine, lib)
            if lib._active().get('generation') != checked_generation:
                if attempt == 0:
                    continue
                raise ExactGenerationChanged('The exact index changed before semantic indexing started; retry to check disk space against the current exact index.')
            disk_estimate = estimate_update_disk(
                lib,
                engine=engine,
                force=force,
                allowed_file_ids=allowed_file_ids,
                source_bindings=source_bindings,
            )
            settings = _build_settings(lib, engine, current)
            _persist_openai_windowing_marker(lib, config)
            cache_dir = root / 'cache' / provider.canonical_hash(config)
            cache_bytes_before = _dir_logical_bytes(cache_dir)
            cache = _cache(root, config)
            before = Budget(lib.state).report()
            scope = budget_scope or ('monthly' if settings.get('openai_initial_complete') else 'initial')
            completed = embedded = cached = batches = 0
            generation: str | None = None
            created_shards: list[str] = []
            published = False
            try:
                _progress(lib, engine, 'preparing')
                had_prior_prep = True
                snapshot, work_plans = _snapshot(
                    lib,
                    config,
                    cache,
                    allowed_file_ids=allowed_file_ids,
                    source_bindings=source_bindings,
                    previous=current,
                    sharded=True,
                    force=force,
                    expected_generation=checked_generation,
                )
            except ExactGenerationChanged as exc:
                try:
                    _progress(lib, engine, 'pending', completed_windows=0, error=str(exc)[:800])
                except OSError:
                    pass
                finally:
                    cache.close()
                if attempt == 0:
                    continue
                raise
            except Exception as exc:
                safe = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
                try:
                    _progress(lib, engine, 'pending', completed_windows=0, error=safe[:800])
                    with writer(lib.state):
                        _retain_generations(lib)
                except OSError:
                    pass
                finally:
                    cache.close()
                raise
            break
        try:
            imported = _import_pilot(lib, cache, config)

            reused_plans = [p for p in work_plans if p['action'] == 'reuse']
            rebuilt_plans = [p for p in work_plans if p['action'] == 'rebuild']
            reused_unique_cached = sum(
                int(p['entry'].get('unique_text_hashes', p['entry']['windows']))
                for p in reused_plans
            )
            cached = reused_unique_cached

            # Phase 2: stream rebuilt/new works one at a time and embed ONLY uncached unique windows.
            allowed_set = set(allowed_file_ids) if allowed_file_ids is not None else None
            tokenizer_box: list[Any] = [None]
            seen_rebuilt_hashes: set[str] = set()
            pending = []
            if rebuilt_plans:
                with lib._db() as phase2_source:
                    _assert_source_exact_generation(
                        phase2_source, snapshot['exact_generation'], during_processing=True
                    )
                    phase2_cat = lib._catalog()
                    phase2_effective_allowed = _effective_allowed_files(
                        phase2_cat,
                        allowed_set,
                        set(snapshot.get('excluded_local_only_file_ids', ())),
                    )
                    for plan in rebuilt_plans:
                        if (lib._active() or {}).get('generation') != snapshot['exact_generation']:
                            raise ValueError(
                                'The exact index changed during semantic processing. Cached vectors are safe; resume to publish a current index.'
                            )
                        eligible_passages = _load_verified_rebuilt_work_passages(
                            lib,
                            snapshot,
                            plan,
                            config,
                            phase2_effective_allowed,
                            source=phase2_source,
                            cat=phase2_cat,
                        )
                        for row in _iter_work_windows(
                            plan['work_id'],
                            eligible_passages,
                            cache,
                            config,
                            tokenizer_box,
                            include_text=True,
                        ):
                            key, text, fids = row[5], row[6], row[7]
                            if key in seen_rebuilt_hashes:
                                continue
                            seen_rebuilt_hashes.add(key)
                            if _get_vector(cache, key, config['dimensions']) is not None:
                                cached += 1
                                continue
                            pending.append((key, text, fids))
                            if len(pending) >= batch_size:
                                _embed_batch(lib, engine, snapshot, cache, config, pending, scope, should_continue=should_continue)
                                embedded += len(pending)
                                batches += 1
                                pending = []
                                completed = min(snapshot['windows'], embedded + cached)
                                update = _progress(
                                    lib,
                                    engine,
                                    'embedding',
                                    completed_windows=completed,
                                    total_windows=snapshot['windows'],
                                    embedded_windows=embedded,
                                    cached_windows=cached,
                                    budget_scope=scope,
                                )
                                if progress:
                                    progress(update)
            if pending:
                _embed_batch(lib, engine, snapshot, cache, config, pending, scope, should_continue=should_continue)
                embedded += len(pending)
                batches += 1
                completed = min(snapshot['windows'], embedded + cached)

            _progress(lib, engine, 'building_index', completed_windows=min(snapshot['windows'], embedded + cached), total_windows=snapshot['windows'])

            # Phase 3: stage generation folder and build ONLY new/changed per-work shards.
            if _lstat_path_kind(root) != 'dir':
                raise ValueError('Semantic state requires an ordinary directory.')
            gen_dir = root / 'generations'
            _require_ordinary_dir(gen_dir, 'Semantic generations require an ordinary directory.')
            _require_ordinary_dir(root / 'shards', 'Semantic shards require an ordinary directory.')
            generation = uid('sem')
            folder = gen_dir / generation
            begin_operation(root, 'generation', generation, snapshot_id=snapshot['snapshot_id'])
            gen_dir.mkdir(exist_ok=True)
            _require_ordinary_dir(gen_dir, 'Semantic generations require an ordinary directory.')
            folder.mkdir()

            works_entries: dict[str, dict[str, Any]] = {}
            work_order: list[str] = []
            written_shards_bytes = 0
            shared_bytes = 0
            max_transient_bytes = 0
            reused_windows = 0
            rebuilt_windows = 0

            with contextlib.ExitStack() as phase3_stack:
                phase3_source = None
                phase3_cat = None
                phase3_effective_allowed = allowed_set
                if rebuilt_plans:
                    phase3_source = phase3_stack.enter_context(lib._db())
                    _assert_source_exact_generation(
                        phase3_source, snapshot['exact_generation'], during_processing=True
                    )
                    phase3_cat = lib._catalog()
                    phase3_effective_allowed = _effective_allowed_files(
                        phase3_cat,
                        allowed_set,
                        set(snapshot.get('excluded_local_only_file_ids', ())),
                    )
                for plan in work_plans:
                    wid = plan['work_id']
                    work_order.append(wid)
                    if plan['action'] == 'reuse':
                        entry = plan['entry']
                        works_entries[wid] = entry
                        shared_bytes += _existing_shard_bytes(root, entry)
                        reused_windows += int(entry['windows'])
                    else:
                        if (lib._active() or {}).get('generation') != snapshot['exact_generation']:
                            raise ValueError(
                                'The exact index changed during semantic processing. Cached vectors are safe; resume to publish a current index.'
                            )
                        eligible_passages = _load_verified_rebuilt_work_passages(
                            lib,
                            snapshot,
                            plan,
                            config,
                            phase3_effective_allowed,
                            source=phase3_source,
                            cat=phase3_cat,
                        )
                        shard_windows = list(
                            _iter_work_windows(
                                wid,
                                eligible_passages,
                                cache,
                                config,
                                tokenizer_box,
                                include_text=False,
                            )
                        )
                        if len(shard_windows) != plan['windows_count']:
                            raise ValueError(
                                'The exact index changed during semantic processing. Cached vectors are safe; resume to publish a current index.'
                            )
                        shard_id = uid('semshard')
                        created_shards.append(shard_id)
                        entry, transient = _build_semantic_shard(root, shard_id, plan, shard_windows, cache, config)
                        works_entries[wid] = entry
                        written_shards_bytes += int(entry['index_bytes']) + int(entry['windows_bytes'])
                        max_transient_bytes = max(max_transient_bytes, transient)
                        rebuilt_windows += int(entry['windows'])

            prev_work_ids = _generation_work_ids(current, allow_empty=True) or set()
            removed_works = len(prev_work_ids - set(works_entries))
            cache_growth_bytes = max(0, _dir_logical_bytes(cache_dir) - cache_bytes_before)

            after = Budget(lib.state).report()
            total_books = len(lib._catalog()['works'])
            skipped_books = len(snapshot.get('excluded_local_only_work_ids', []))
            eligible_books = max(0, total_books - skipped_books)
            info = {
                **snapshot,
                **config,
                'format': GENERATION_FORMAT,
                'schema_version': SHARD_SCHEMA_VERSION,
                'generation': generation,
                'manifest_file': f'generations/{generation}/generation.json',
                'engine': engine,
                'scope': 'whole library' if allowed_file_ids is None else 'authorized intake sources',
                'coverage_books': len(works_entries),
                'total_books': total_books,
                'eligible_books': eligible_books,
                'local_only_skipped_books': skipped_books,
                'work_order': work_order,
                'works': works_entries,
                'built_at': now(),
                'seconds': time.perf_counter() - started,
                'budget_scope': scope,
                'initial_build_completed': bool(settings.get('openai_initial_complete') or (scope == 'initial' and allowed_file_ids is None)),
                'embedded_windows': embedded,
                'cached_windows': cached,
                'reused_works': len(reused_plans),
                'rebuilt_works': len(rebuilt_plans),
                'removed_works': removed_works,
                'reused_windows': reused_windows,
                'rebuilt_windows': rebuilt_windows,
                'pilot_vectors_imported': imported,
                'embedded_batches': batches,
                'previous_generation': current.get('generation'),
                'shared_bytes': shared_bytes,
                'written_bytes': written_shards_bytes,
                'peak_disk_bytes': written_shards_bytes + cache_growth_bytes + max_transient_bytes,
                'estimated_peak_disk_bytes': disk_estimate['estimated_peak_disk_bytes'],
                'api_usage': {
                    'requests': after['requests'] - before['requests'],
                    'actual_tokens': after['actual_tokens'] - before['actual_tokens'],
                    'dollars_spent_or_reserved': after['spent_or_reserved'][scope] - before['spent_or_reserved'][scope],
                },
            }

            with writer(lib.state):
                _approved(lib, engine)
                if lib._active().get('generation') != snapshot['exact_generation']:
                    raise ValueError('The exact index changed during semantic processing. Cached vectors are safe; resume to publish a current index.')
                if is_external_semantic_engine(engine):
                    live_cat = lib._catalog()
                    live_restricted_works = local_only_work_ids(lib, catalog=live_cat)
                    snapshot_excluded = set(snapshot.get('excluded_local_only_work_ids', ()))
                    live_restricted_files = local_only_file_ids(
                        lib, catalog=live_cat, restricted_works=live_restricted_works
                    )
                    snapshot_excluded_files = set(snapshot.get('excluded_local_only_file_ids', ()))
                    snapshot_authorized_files = (
                        set(snapshot.get('authorized_files', ()))
                        | set(snapshot.get('files', ()))
                    )
                    if (
                        (set(works_entries) & live_restricted_works)
                        or (snapshot_authorized_files & live_restricted_files)
                        or (live_restricted_works - snapshot_excluded)
                        or (live_restricted_files - snapshot_excluded_files)
                    ):
                        raise ExternalAIProhibitedError(
                            'Cannot publish external semantic generation because a source was marked local-only during the build.'
                        )
                    if (
                        live_restricted_works != snapshot_excluded
                        or live_restricted_files != snapshot_excluded_files
                    ):
                        raise SemanticPermissionChanged(
                            'Source AI permissions changed during semantic processing. Cached vectors are safe; resume to publish a current index.'
                        )
                _validate_files(lib, snapshot)
                _ensure_readers_lock(root)
                manifest_path = folder / 'generation.json'
                for _ in range(3):
                    manifest_bytes = len((json.dumps(info, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
                    new_written = written_shards_bytes + manifest_bytes
                    shard_build_peak = written_shards_bytes + cache_growth_bytes + max_transient_bytes
                    # Publication writes generation.json and stages/replaces current.json alongside it.
                    publish_peak = written_shards_bytes + cache_growth_bytes + manifest_bytes * 2
                    new_peak = max(shard_build_peak, publish_peak)
                    if info['written_bytes'] == new_written and info['peak_disk_bytes'] == new_peak:
                        break
                    info['written_bytes'] = new_written
                    info['peak_disk_bytes'] = new_peak
                if created_shards and _plain(root / 'shards', directory=True):
                    _fsync_dir(root / 'shards')
                atomic_json(manifest_path, info)
                if _plain(folder, directory=True):
                    _fsync_dir(folder)
                if _plain(root / 'generations', directory=True):
                    _fsync_dir(root / 'generations')
                atomic_json(root / 'current.json', info)
                published = True
                if _plain(root, directory=True):
                    _fsync_dir(root)
                finish_operation(root, 'generation', generation)
                for shard_id in created_shards:
                    finish_operation(root, 'shard', shard_id)
                cfg = read_json(lib.state / 'config.json', {})
                if engine == 'openai' and info['initial_build_completed']:
                    cfg['semantic']['openai_initial_complete'] = True
                    atomic_json(lib.state / 'config.json', cfg)
                atomic_json(lib.state / 'semantic.json', {'state': 'ready', 'engine': engine, 'full_build_approved': True, 'scope': info['scope'], 'coverage_books': info['coverage_books'], 'total_books': info['total_books'], 'eligible_books': info['eligible_books'], 'local_only_skipped_books': info['local_only_skipped_books'], 'windows': info['windows'], 'generation': generation})
                cat = lib._catalog()
                if refresh_acquisition_statuses(lib, cat, published=info):
                    atomic_json(lib.state / 'catalog.json', cat)
                retention = _retain_generations(lib)
            _progress(lib, engine, 'complete', completed_windows=snapshot['windows'], total_windows=snapshot['windows'])
            return {**info, 'changed': True, 'retention': retention}
        except Exception as exc:
            # Only clean up unpublished artifacts; once current.json is published
            # the new active generation and its shards must remain intact.
            if not published:
                _cleanup_uncommitted_build(root, generation, created_shards)
            # Controlled messages from the provider never contain credentials or
            # submitted text. Unexpected errors expose only their class.
            safe = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
            try:
                _progress(lib, engine, 'pending', completed_windows=embedded + cached, error=safe[:800])
            except OSError:
                pass
            with writer(lib.state):
                _retain_generations(lib)
            raise
        finally:
            cache.close()


def _assert_batch_external_allowed(lib, rows):
    restricted_files = local_only_file_ids(lib)
    for _, _, ids in rows:
        if not ids:
            raise ExternalAIProhibitedError(
                'Stopped external semantic embedding because a window batch is missing source file bindings.'
            )
        if restricted_files and any(fid in restricted_files for fid in ids):
            raise ExternalAIProhibitedError(
                'Stopped external semantic embedding because a source in this batch is marked local-only.'
            )


def _embed_batch(lib, engine, snapshot, cache, config, batch, scope, *, should_continue=None):
    _approved(lib, engine)
    _validate_files(lib, snapshot, {fid for _, _, ids in batch for fid in ids})
    if lib._active().get('generation') != snapshot['exact_generation']:
        raise ValueError('The exact index changed during semantic processing; synchronize and resume.')
    texts = [row[1] for row in batch]
    if engine == 'local':
        _continue_build(should_continue, engine=engine)
        vectors = provider.embed_local(texts)
        _put_vectors(cache, [row[0] for row in batch], vectors, config['dimensions'], 'full library')
        return
    # Defense-in-depth: recheck live source AI permissions immediately before
    # every external provider call in case a source became local-only mid-build.
    _assert_batch_external_allowed(lib, batch)
    # Larger requests amortize network overhead. A conservative token boundary
    # still protects unusual multilingual windows from aggregate API limits.
    import tiktoken
    encoding = tiktoken.get_encoding('cl100k_base')
    part = []; token_count = 0
    for row in batch:
        tokens = len(encoding.encode(row[1], disallowed_special=()))
        if part and token_count + tokens > 250_000:
            _continue_build(should_continue, engine=engine)
            _approved(lib, engine)
            _assert_batch_external_allowed(lib, part)
            part_files = sorted({fid for _, _, ids in part for fid in ids})
            vectors = provider.dispatch_embed_openai(
                provider.embed_openai,
                lib.state,
                [r[1] for r in part],
                scope=scope,
                source_file_ids=part_files,
            )
            _put_vectors(cache, [r[0] for r in part], vectors, config['dimensions'], 'full library')
            part = []; token_count = 0
        part.append(row); token_count += tokens
    if part:
        _continue_build(should_continue, engine=engine)
        _approved(lib, engine)
        _assert_batch_external_allowed(lib, part)
        part_files = sorted({fid for _, _, ids in part for fid in ids})
        vectors = provider.dispatch_embed_openai(
            provider.embed_openai,
            lib.state,
            [r[1] for r in part],
            scope=scope,
            source_file_ids=part_files,
        )
        _put_vectors(cache, [r[0] for r in part], vectors, config['dimensions'], 'full library')


_NON_ORDINARY_CACHE_ERRNOS = frozenset(
    err
    for name in ('ELOOP', 'EISDIR', 'ENOTDIR', 'ENXIO')
    if (err := getattr(errno, name, None)) is not None
)


def _ordinary_cached_vector(
    base: Path,
    dir_parts: tuple[str, ...],
    filename: str,
    *,
    label: str = 'Semantic query cache',
) -> Path | None:
    """Return an ordinary cached vector path or None ONLY on confirmed FileNotFoundError.

    Symlinks, FIFOs, directories, and permission/I/O errors raise ValueError so callers
    never confuse an unreadable paid cache with a cache miss and double-charge.
    """
    cur = base
    try:
        st = os.lstat(cur)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in _NON_ORDINARY_CACHE_ERRNOS:
            raise ValueError(f'{label} directory must be an ordinary directory.') from None
        raise ValueError(f'{label} directory is not accessible.') from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f'{label} directory must be an ordinary directory.')
    for part in dir_parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in _NON_ORDINARY_CACHE_ERRNOS:
                raise ValueError(f'{label} directory must be an ordinary directory.') from None
            raise ValueError(f'{label} directory is not accessible.') from None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ValueError(f'{label} directory must be an ordinary directory.')
    target = cur / filename
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in _NON_ORDINARY_CACHE_ERRNOS:
            raise ValueError(f'{label} file must be an ordinary file.') from None
        raise ValueError(f'{label} file is not accessible.') from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f'{label} file must be an ordinary file.')
    return target


def _assert_ordinary_cache_dir(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno in _NON_ORDINARY_CACHE_ERRNOS:
            raise ValueError(f'{label} must be an ordinary directory.') from None
        raise ValueError(f'{label} is not accessible.') from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f'{label} must be an ordinary directory.')


def _assert_ordinary_cache_file(path: Path, label: str) -> bool:
    """Return True if path exists as an ordinary regular file, False if missing; raise on symlink/FIFO/dir/inaccessible."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno in _NON_ORDINARY_CACHE_ERRNOS:
            raise ValueError(f'{label} must be an ordinary file.') from None
        raise ValueError(f'{label} is not accessible.') from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f'{label} must be an ordinary file.')
    return True


def _record_cached_query(cache_dir, key_stem, query, engine, config_hash):
    """Record private query metadata beside a cached query vector (best-effort on filesystem errors)."""
    try:
        meta_path = cache_dir / (key_stem + '.json')
        _assert_ordinary_cache_dir(cache_dir.parent, 'Semantic query cache directory')
        _assert_ordinary_cache_dir(cache_dir, 'Semantic query cache directory')
        if _assert_ordinary_cache_file(meta_path, 'Semantic query cache metadata'):
            return
        atomic_json(meta_path, {
            'schema_version': 1,
            'query': query,
            'query_hash': key_stem,
            'engine': engine,
            'config_hash': config_hash,
            'cached_at': now(),
        })
    except (OSError, ValueError, UnicodeEncodeError) as exc:
        logging.getLogger(__name__).warning('Query cache metadata sidecar write skipped (%s).', type(exc).__name__)


def _query_vector(
    lib,
    root: Path,
    engine: str,
    config: dict[str, Any],
    expected_dimensions: int,
    query: str,
    *,
    cached_only: bool = False,
    allow_paid: bool = True,
) -> np.ndarray:
    config_hash = provider.canonical_hash(config)
    queries_root = root / 'queries'
    cache = queries_root / config_hash
    key_stem = provider.canonical_hash({'query': query, 'kind': 'query', 'config': config})
    key = key_stem + '.npy'
    from .budget import paid_requests_are_allowed

    allow_paid_now = bool(allow_paid and _ALLOW_PAID_QUERIES.get() and paid_requests_are_allowed())
    use_cached_only = bool(cached_only or _CACHED_ONLY_QUERIES.get() or (engine == 'openai' and not allow_paid_now))
    if use_cached_only:
        cached_path = _ordinary_cached_vector(root, ('queries', config_hash), key, label='Semantic query cache')
        if cached_path is not None:
            matrix = provider._load_vectors(cached_path, 1, expected_dimensions)
        else:
            pilot_cached = _ordinary_cached_vector(lib.state, ('pilot', engine, 'queries', config_hash), key, label='Pilot query cache')
            if pilot_cached is not None:
                matrix = provider._load_vectors(pilot_cached, 1, expected_dimensions)
            else:
                raise CachedQueryMissing(
                    'No cached semantic query embedding is available for this query; '
                    'cached-only mode makes no provider requests.'
                )
    else:
        _assert_ordinary_cache_dir(root, 'Semantic cache directory')
        _assert_ordinary_cache_dir(queries_root, 'Semantic query cache directory')
        _assert_ordinary_cache_dir(cache, 'Semantic query cache directory')
        _assert_ordinary_cache_file(cache / 'writer.lock', 'Semantic query cache lock file')
        with writer(cache):
            path = cache / key
            if _assert_ordinary_cache_file(path, 'Semantic query cache file'):
                matrix = provider._load_vectors(path, 1, expected_dimensions)
            else:
                pilot_cached = _ordinary_cached_vector(lib.state, ('pilot', engine, 'queries', config_hash), key, label='Pilot query cache')
                if pilot_cached is not None:
                    matrix = provider._load_vectors(pilot_cached, 1, expected_dimensions)
                else:
                    _approved(lib, engine)
                    if engine == 'openai' and not allow_paid_now:
                        raise CachedQueryMissing(
                            'No cached semantic query embedding is available for this query; '
                            'cached-only mode makes no provider requests.'
                        )
                    matrix = provider.embed_local([query], kind='query') if engine == 'local' else provider.embed_openai(lib.state, [query], scope='monthly')
                provider._save_vectors(path, provider._validate_vectors(matrix, 1, expected_dimensions))
            _record_cached_query(cache, key_stem, query, engine, config_hash)
    return matrix[0]


def search(lib, query, *, limit=60, cached_only=False, allow_paid=True, work_ids=None):
    """Query the approved full index; callers retain exact-search fallback."""
    engine, _ = _approved(lib)
    local_cand = _local_candidate_id(engine)
    if local_cand is not None:
        from .local_embeddings import capture_local_search_meta, search_local_candidate
        use_cached_only = bool(cached_only or _CACHED_ONLY_QUERIES.get())
        with capture_local_search_meta() as local_meta:
            hits = search_local_candidate(
                lib,
                query,
                candidate_id=local_cand,
                limit=limit,
                work_ids=work_ids,
                cached_only=use_cached_only,
            )
        if local_meta:
            _record_search_meta(
                skipped=bool(local_meta.get('skipped', False)),
                executed=bool(local_meta.get('executed', True)),
                skip_reason=local_meta.get('skip_reason'),
            )
        else:
            _record_search_meta(skipped=False, executed=True, skip_reason=None)
        for hit in hits:
            hit['semantic_engine'] = engine
        return hits
    root = _root(lib)
    with semantic_reader(root, create=root.exists()):
        return _search(lib, query, limit=limit, cached_only=cached_only, allow_paid=allow_paid, work_ids=work_ids)


def _search_sharded(
    lib,
    root: Path,
    info: dict[str, Any],
    engine: str,
    config: dict[str, Any],
    expected_dimensions: int,
    query: str,
    limit: int,
    *,
    restricted_works: set[str] | None = None,
    work_ids: set[str] | None = None,
    cached_only: bool = False,
    allow_paid: bool = True,
):
    try:
        validated = validate_sharded_manifest(info)
    except ValueError:
        raise ValueError('The semantic index is unavailable; rebuild it. Exact search remains available.') from None
    works = validated['works']
    work_order = validated.get('work_order') or sorted(works)
    restricted = restricted_works or set()
    unrestricted_order = [wid for wid in work_order if wid not in restricted]
    eligible_work_order = (
        [wid for wid in unrestricted_order if wid in work_ids]
        if work_ids is not None
        else unrestricted_order
    )
    if not eligible_work_order or not validated['windows']:
        if works and restricted and not unrestricted_order:
            skip_reason = 'all_indexed_works_restricted'
        elif work_ids is not None and unrestricted_order and not eligible_work_order:
            skip_reason = 'no_matching_indexed_works'
        else:
            skip_reason = 'no_indexed_windows'
        _record_search_meta(skipped=True, executed=False, skip_reason=skip_reason)
        return []

    from usearch.index import Index

    # Validate EVERY eligible shard file, checksum, SQLite windows map, and USearch header BEFORE spending any query embedding call.
    shard_specs: list[tuple[str, Path, Path, int]] = []
    for wid in eligible_work_order:
        entry = works[wid]
        try:
            idx_path = _safe_path(root, entry['index_file'])
            win_path = _safe_path(root, entry['windows_file'])
        except ValueError:
            raise ValueError('The semantic index is unavailable; rebuild it. Exact search remains available.') from None
        if not _plain(idx_path) or not _plain(win_path):
            raise ValueError('The semantic index is unavailable; rebuild it. Exact search remains available.')
        try:
            _verify_shard_entry(
                root,
                wid,
                entry,
                expected_dims=expected_dimensions,
                label='Semantic shard',
            )
        except ValueError:
            raise ValueError('The semantic index does not match its published generation; rebuild it.') from None
        shard_specs.append((wid, idx_path, win_path, int(entry['windows'])))

    q_vec = _query_vector(
        lib,
        root,
        engine,
        config,
        expected_dimensions,
        query,
        cached_only=cached_only,
        allow_paid=allow_paid,
    )
    limit = max(1, min(int(limit), 200))
    per_shard_k = max(100, limit * 5)

    # Search each eligible work shard (releasing mmap immediately) and merge globally by ascending cosine distance.
    per_shard_hits: list[list[tuple[float, str, int]]] = []
    win_paths: dict[str, Path] = {}
    for wid, idx_path, win_path, w_count in shard_specs:
        win_paths[wid] = win_path
        view = Index.restore(str(idx_path), view=True)
        try:
            if view.ndim != expected_dimensions or len(view) != w_count:
                raise ValueError('The semantic index does not match its published generation; rebuild it.')
            matches = view.search(q_vec, min(w_count, per_shard_k))
            shard_list = [
                (float(distance), wid, int(key))
                for key, distance in zip(matches.keys, matches.distances)
            ]
            # Sort explicitly within shard for deterministic tie-breaking.
            shard_list.sort()
            if shard_list:
                per_shard_hits.append(shard_list)
        finally:
            view.reset()

    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    open_dbs: OrderedDict[str, sqlite3.Connection] = OrderedDict()
    scope_label = validated.get('scope', 'whole library')
    try:
        for distance, wid, ordinal in heapq.merge(*per_shard_hits):
            if wid in restricted or (work_ids is not None and wid not in work_ids):
                continue
            wdb = open_dbs.get(wid)
            if wdb is None:
                while len(open_dbs) >= MAX_OPEN_WINDOW_SHARDS:
                    _, evicted = open_dbs.popitem(last=False)
                    evicted.close()
                wdb = open_sqlite(win_paths[wid].as_uri() + '?mode=ro', uri=True)
                open_dbs[wid] = wdb
            else:
                open_dbs.move_to_end(wid)
            row = wdb.execute(
                'SELECT passage_id,work_id,id,char_start,char_end FROM windows WHERE ordinal=?',
                (ordinal,),
            ).fetchone()
            if not row or row[0] in seen or row[1] in restricted or (work_ids is not None and row[1] not in work_ids):
                continue
            seen.add(row[0])
            try:
                lib.read(row[0], context=0, offset=row[3], max_chars=500)
            except ValueError:
                continue
            result.append({
                'passage_id': row[0],
                'work_id': row[1],
                'window_id': row[2],
                'char_start': row[3],
                'char_end': row[4],
                'distance': float(distance),
                'scope': scope_label,
                'semantic_engine': engine,
            })
            if len(result) >= limit:
                break
    finally:
        for conn in open_dbs.values():
            conn.close()
    _record_search_meta(skipped=False, executed=True, skip_reason=None)
    return result


def _search(lib, query, *, limit=60, cached_only=False, allow_paid=True, work_ids=None):
    engine, _ = _approved(lib)
    if not isinstance(query, str) or not query.strip() or len(query) > 1500:
        raise ValueError('Enter a semantic query of 1–1500 characters.')
    try:
        query.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError('Enter a valid UTF-8 semantic query.') from None
    filter_works: set[str] | None = None
    if work_ids is not None:
        if not isinstance(work_ids, (list, tuple, set, frozenset)) or any(
            not isinstance(wid, str) or not wid.strip() for wid in work_ids
        ):
            raise ValueError('Semantic search work_ids filter must contain non-empty work ID strings.')
        for wid in work_ids:
            try:
                wid.encode('utf-8')
            except UnicodeEncodeError:
                raise ValueError('Semantic search work_ids filter must contain valid UTF-8 strings.') from None
        filter_works = set(work_ids)
    # Fail closed on corrupt/unreadable AI permissions BEFORE any external provider call.
    restricted_works = local_only_work_ids(lib) if is_external_semantic_engine(engine) else set()
    root = _root(lib)
    info = _current(lib)
    if info.get('engine') != engine:
        raise ValueError('The approved full-library semantic index is not ready. Exact search remains available.')
    config = info.get('config', {})
    expected_model = provider.LOCAL_MODEL if engine == 'local' else provider.OPENAI_MODEL
    expected_dimensions = provider.LOCAL_DIMENSIONS if engine == 'local' else provider.OPENAI_DIMENSIONS
    if config.get('engine') != engine or config.get('model') != expected_model or config.get('dimensions') != expected_dimensions:
        raise ValueError('Semantic embedding configuration is invalid; rebuild before querying.')
    if engine == 'local' and not (cached_only or _CACHED_ONLY_QUERIES.get()) and config.get('model_revision') != provider.local_revision():
        raise ValueError('The local model revision changed; rebuild semantic indexing.')
    if not info.get('windows'):
        _record_search_meta(skipped=True, executed=False, skip_reason='no_indexed_windows')
        return []
    if is_sharded_generation(info):
        return _search_sharded(
            lib,
            root,
            info,
            engine,
            config,
            expected_dimensions,
            query,
            limit,
            restricted_works=restricted_works,
            work_ids=filter_works,
            cached_only=cached_only,
            allow_paid=allow_paid,
        )
    indexed_work_ids = _valid_work_id_set(info.get('work_ids'), allow_empty=False)
    if indexed_work_ids is not None:
        unrestricted_works = indexed_work_ids - restricted_works
        if restricted_works and not unrestricted_works:
            _record_search_meta(skipped=True, executed=False, skip_reason='all_indexed_works_restricted')
            return []
        if filter_works is not None and not (unrestricted_works & filter_works):
            _record_search_meta(skipped=True, executed=False, skip_reason='no_matching_indexed_works')
            return []
        indexed_restricted_works = restricted_works & indexed_work_ids
    else:
        total_works = set(lib._catalog().get('works', {}))
        if restricted_works and total_works and not (total_works - restricted_works):
            _record_search_meta(skipped=True, executed=False, skip_reason='all_indexed_works_restricted')
            return []
        if filter_works is not None and not filter_works:
            _record_search_meta(skipped=True, executed=False, skip_reason='no_matching_indexed_works')
            return []
        indexed_restricted_works = restricted_works

    index_path = _safe_path(root, info.get('index_file'))
    windows_path = _safe_path(root, info.get('windows_file'))
    if not _plain(index_path) or not _plain(windows_path):
        raise ValueError('The semantic index is unavailable; rebuild it. Exact search remains available.')
    from usearch.index import Index
    index = Index.restore(str(index_path), view=True)
    try:
        if index.ndim != expected_dimensions or len(index) != info['windows']:
            raise ValueError('The semantic index does not match its published generation; rebuild it.')
        q_vec = _query_vector(
            lib,
            root,
            engine,
            config,
            expected_dimensions,
            query,
            cached_only=cached_only,
            allow_paid=allow_paid,
        )
        limit = max(1, min(int(limit), 200))
        total_windows = info['windows']
        candidate_k = min(total_windows, max(100, limit * 5))
        best_by_passage: dict[str, dict] = {}
        seen_ordinals: set[int] = set()
        exact_fallback = False
        needs_expansion = bool(indexed_restricted_works or filter_works is not None)
        with open_sqlite(windows_path.as_uri() + '?mode=ro', uri=True) as windows:
            while True:
                matches = index.search(q_vec, candidate_k, exact=True) if exact_fallback else index.search(q_vec, candidate_k)
                for match in matches:
                    ordinal = int(match.key)
                    if ordinal in seen_ordinals:
                        continue
                    seen_ordinals.add(ordinal)
                    row = windows.execute('SELECT passage_id,work_id,id,char_start,char_end FROM windows WHERE ordinal=?', (ordinal,)).fetchone()
                    if not row or row[1] in restricted_works or (filter_works is not None and row[1] not in filter_works):
                        continue
                    passage_id = row[0]
                    distance = float(match.distance)
                    existing = best_by_passage.get(passage_id)
                    if existing is not None and existing['distance'] <= distance:
                        continue
                    try:
                        lib.read(passage_id, context=0, offset=row[3], max_chars=500)
                    except ValueError:
                        continue
                    best_by_passage[passage_id] = {
                        'passage_id': passage_id, 'work_id': row[1], 'window_id': row[2],
                        'char_start': row[3], 'char_end': row[4],
                        'distance': distance, 'scope': info.get('scope', 'whole library'),
                        'semantic_engine': engine,
                    }
                    if not needs_expansion and len(best_by_passage) >= limit:
                        break
                if len(best_by_passage) >= limit or not needs_expansion:
                    break
                if candidate_k >= total_windows:
                    if exact_fallback:
                        break
                    exact_fallback = True
                    best_by_passage.clear()
                    seen_ordinals.clear()
                    continue
                candidate_k = min(total_windows, candidate_k * 2)
        result = sorted(best_by_passage.values(), key=lambda item: item['distance'])[:limit]
    finally:
        index.reset()
    _record_search_meta(skipped=False, executed=True, skip_reason=None)
    return result


# ---------------------------------------------------------------------------
# Semantic generation rollback (sharded & legacy monolithic)
# ---------------------------------------------------------------------------

def _has_operation_journal(
    root: Path,
    operations: dict[tuple[str, str], dict[str, Any]],
    kind: str,
    identity: str,
) -> bool:
    if (kind, identity) in operations:
        return True
    path = _operation_path(root, kind, identity)
    return path.exists() or path.is_symlink()


def _active_target_operation(
    root: Path,
    info: dict[str, Any],
    operations: dict[tuple[str, str], dict[str, Any]],
) -> tuple[str, str] | None:
    gen = info.get('generation')
    if isinstance(gen, str) and _has_operation_journal(root, operations, 'generation', gen):
        return ('generation', gen)
    if is_sharded_generation(info):
        for entry in info.get('works', {}).values():
            sid = entry.get('shard_id')
            if isinstance(sid, str) and _has_operation_journal(root, operations, 'shard', sid):
                return ('shard', sid)
    else:
        snap_id = info.get('snapshot_id')
        if (
            isinstance(snap_id, str)
            and info.get('windows_file') == f'snapshots/{snap_id}.sqlite3'
            and _has_operation_journal(root, operations, 'snapshot', snap_id)
        ):
            return ('snapshot', snap_id)
    return None


def _verify_rollback_target(
    root: Path,
    info: dict[str, Any],
    operations: dict[tuple[str, str], dict[str, Any]],
    *,
    expected_engine: str | None = None,
) -> None:
    if expected_engine is not None and info.get('engine') != expected_engine:
        raise ValueError(
            f"Rollback semantic generation {info.get('generation')} uses engine {info.get('engine')!r}, "
            f"which does not match approved engine {expected_engine!r}."
        )
    blocked = _active_target_operation(root, info, operations)
    if blocked is not None:
        kind, ident = blocked
        raise ValueError(f'Rollback target {info.get("generation")} references {kind} {ident} with an incomplete operation journal.')

    config = info.get('config', {}) if isinstance(info.get('config'), dict) else {}
    expected_dims = config.get('dimensions')
    if expected_dims is None:
        engine = info.get('engine')
        if engine == 'local':
            expected_dims = provider.LOCAL_DIMENSIONS
        elif engine == 'openai':
            expected_dims = provider.OPENAI_DIMENSIONS

    from usearch.index import Index

    if is_sharded_generation(info):
        validated = validate_sharded_manifest(info)
        for wid, entry in validated['works'].items():
            _verify_shard_entry(
                root,
                wid,
                entry,
                expected_dims=expected_dims,
                label='Rollback semantic shard',
            )
        return

    idx_path = _safe_path(root, info.get('index_file'))
    win_path = _safe_path(root, info.get('windows_file'))
    if not _plain(idx_path) or not _plain(win_path):
        raise ValueError(f"Rollback semantic generation files are missing: {info.get('generation')}")
    win_count = info.get('windows')
    if type(win_count) is int and win_count > 0:
        try:
            idx_meta = Index.metadata(str(idx_path))
        except (RuntimeError, OSError):
            raise ValueError(f"Rollback semantic index failed integrity check: {info.get('generation')}") from None
        if idx_meta.get('count_present') != win_count:
            raise ValueError(f"Rollback semantic index count mismatch: {info.get('generation')}")
        if expected_dims is not None and idx_meta.get('dimensions') != expected_dims:
            raise ValueError(f"Rollback semantic index dimensions mismatch: {info.get('generation')}")
        try:
            with open_sqlite(win_path.as_uri() + '?mode=ro&immutable=1', uri=True) as wdb:
                if wdb.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise ValueError(f"Rollback semantic windows map failed integrity check: {info.get('generation')}")
                row_count, min_ord, max_ord = wdb.execute(
                    'SELECT count(*), min(ordinal), max(ordinal) FROM windows'
                ).fetchone()
                if row_count != win_count or min_ord != 0 or max_ord != win_count - 1:
                    raise ValueError(f"Rollback semantic windows mapping incomplete: {info.get('generation')}")
        except (sqlite3.Error, OSError):
            raise ValueError(f"Rollback semantic windows map failed integrity check: {info.get('generation')}") from None


def rollback_semantic_generation(lib, target_generation: str | None = None) -> dict[str, Any]:
    """Atomically switch ``semantic/current.json`` back to a retained semantic generation."""
    root = _validate_semantic_root_path(lib, must_exist=True)
    with writer(root):
        with writer(lib.state):
            if not _plain(root, directory=True):
                raise ValueError('Semantic state directory is unavailable.')
            approved_engine, _ = _approved(lib)
            gen_dir = root / 'generations'
            if not _plain(gen_dir, directory=True):
                raise ValueError('Semantic generations directory is unavailable.')
            pointer = root / 'current.json'
            if (pointer.exists() or pointer.is_symlink()) and not _plain(pointer):
                raise ValueError('Semantic current pointer must be an ordinary file.')
            active = read_json(pointer, {}) if pointer.exists() else {}
            if not isinstance(active, dict):
                active = {}
            active_id = active.get('generation')
            operations, _ = _operations(root)

            target = target_generation
            if target is None:
                prev = active.get('previous_generation')
                prev_usable = False
                if isinstance(prev, str) and GENERATION.fullmatch(prev) and prev != active_id:
                    prev_folder = gen_dir / prev
                    if _plain(prev_folder, directory=True):
                        try:
                            prev_info, _ = _generation_info(root, prev_folder)
                            _verify_rollback_target(root, prev_info, operations, expected_engine=approved_engine)
                            prev_usable = True
                        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, RuntimeError):
                            prev_usable = False
                if prev_usable:
                    target = prev
                else:
                    candidates = []
                    for item in sorted(gen_dir.iterdir()):
                        if not GENERATION.fullmatch(item.name) or not _plain(item, directory=True):
                            continue
                        if item.name == active_id:
                            continue
                        try:
                            info, stamp = _generation_info(root, item)
                            _verify_rollback_target(root, info, operations, expected_engine=approved_engine)
                            candidates.append((stamp, info['generation']))
                        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, RuntimeError):
                            continue
                    if not candidates:
                        raise ValueError('No retained rollback semantic generation is available.')
                    candidates.sort(reverse=True)
                    target = candidates[0][1]

            if not isinstance(target, str) or not GENERATION.fullmatch(target):
                raise ValueError('Invalid rollback semantic generation identity.')
            folder = gen_dir / target
            if not _plain(folder, directory=True):
                raise ValueError(f'Rollback semantic generation is missing: {target}')
            info, _ = _generation_info(root, folder)
            _verify_rollback_target(root, info, operations, expected_engine=approved_engine)
            _ensure_readers_lock(root)
            cat = lib._catalog()
            semantic_summary = None
            if info.get('engine') in ('local', 'openai'):
                total_works = set(cat.get('works', {}))
                skipped_works = (
                    local_only_work_ids(lib, catalog=cat)
                    if is_external_semantic_engine(info['engine'])
                    else set()
                )
                eligible_works = total_works - skipped_works
                indexed_works = _generation_work_ids(info, allow_empty=True) or set()
                semantic_summary = {
                    'state': 'ready',
                    'engine': info['engine'],
                    'full_build_approved': True,
                    'scope': info.get('scope', 'whole library'),
                    'coverage_books': len(indexed_works & eligible_works),
                    'total_books': len(total_works),
                    'eligible_books': len(eligible_works),
                    'local_only_skipped_books': len(skipped_works),
                    'windows': info.get('windows', 0),
                    'generation': info['generation'],
                }
            # Preserve durable OpenAI initial-build completion from an outgoing whole-library
            # build if a prior crash prevented saving openai_initial_complete into config.json.
            outgoing_completed_initial = _generation_manifest_committed(
                root, active, require_openai_initial_complete=True
            )
            if outgoing_completed_initial:
                cfg = read_json(lib.state / 'config.json', {})
                if isinstance(cfg, dict) and isinstance(cfg.get('semantic'), dict) and not cfg['semantic'].get('openai_initial_complete'):
                    cfg['semantic']['openai_initial_complete'] = True
                    atomic_json(lib.state / 'config.json', cfg)
            atomic_json(pointer, info)
            if semantic_summary is not None:
                atomic_json(lib.state / 'semantic.json', semantic_summary)
            if refresh_acquisition_statuses(lib, cat, published=info):
                atomic_json(lib.state / 'catalog.json', cat)
            return info
