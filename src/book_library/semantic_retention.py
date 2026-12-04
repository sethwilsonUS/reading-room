"""Bound disposable semantic state, preserving paid vectors and unknown files."""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any

from .storage import read_json, writer

GENERATION_FORMAT = 'sharded_v1'
SHARD_SCHEMA_VERSION = 2
GENERATION = re.compile(r'sem_[0-9a-f]{20}')
SNAPSHOT = re.compile(r'[0-9a-f]{64}')
SHARD = re.compile(r'semshard_[0-9a-f]{20}')
GENERATION_FILES = {'generation.json', 'index.usearch', 'windows.sqlite3'}
_SHARD_FILE_RE = re.compile(
    r'(semshard_[0-9a-f]{20})'
    r'(\.pending\.sqlite3-journal|\.pending\.sqlite3|\.sqlite3-journal|\.sqlite3|\.pending\.usearch|\.usearch)'
)
_STAGING_DIR_NAME = '.operations-staging'
_STAGING_JOURNAL_RE = re.compile(
    r'\.(?:generation-sem_[0-9a-f]{20}|snapshot-[0-9a-f]{64}|shard-semshard_[0-9a-f]{20})\.json\.[^/]+'
)


class SemanticJournalError(ValueError):
    """Raised when semantic operation journals or staging directories fail verification."""


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _plain(path: Path, *, directory: bool = False) -> bool:
    return not path.is_symlink() and (path.is_dir() if directory else path.is_file())


@contextlib.contextmanager
def semantic_reader(root: Path, *, create: bool = True):
    """Protect path opening as well as reads while old generations are pruned.

    Refuses symlinked state directories or lock files. When ``create=False``,
    never creates ``root`` or ``readers.lock`` on disk (preserving read-only
    inspection calls when semantic state is absent or lockless).
    """
    if root.is_symlink() or (root.exists() and not _plain(root, directory=True)):
        raise ValueError('Semantic readers require an ordinary state directory.')
    if not root.exists():
        if not create:
            yield
            return
        root.mkdir(parents=True, exist_ok=True)
    lock_path = root / 'readers.lock'
    if lock_path.is_symlink() or (lock_path.exists() and not _plain(lock_path)):
        raise ValueError('Semantic readers lock must be an ordinary file.')
    if not lock_path.exists() and not create:
        yield
        return
    mode = 'a+' if create else 'rb'
    with lock_path.open(mode) as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _record(path: Path) -> dict[str, Any]:
    if not _plain(path):
        raise ValueError('Invalid semantic retention metadata.')
    value = read_json(path, {})
    if not isinstance(value, dict):
        raise ValueError('Invalid semantic retention metadata.')
    return value


def _timestamp(value: Any) -> dt.datetime:
    if not isinstance(value, str):
        raise ValueError('Semantic generation timestamp must be an ISO-8601 string.')
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError('Semantic generation timestamp needs a timezone.')
    return parsed


def _operation_path(root: Path, kind: str, identity: str) -> Path:
    return root / 'operations' / f'{kind}-{identity}.json'


def _pattern_for_kind(kind: Any):
    if kind == 'generation':
        return GENERATION
    if kind == 'snapshot':
        return SNAPSHOT
    if kind == 'shard':
        return SHARD
    return None


def _fsync_dir(path: Path) -> None:
    """Flush directory entry changes (mkdir, rename, unlink) to stable storage."""
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    dir_fd = os.open(path, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _validate_staging_dir(root: Path) -> Path:
    """Verify ``.operations-staging`` is an ordinary directory containing only ordinary files."""
    staging = root / _STAGING_DIR_NAME
    if staging.exists() or staging.is_symlink():
        if not _plain(staging, directory=True):
            raise SemanticJournalError('Semantic operation staging requires an ordinary directory.')
        for child in sorted(staging.iterdir()):
            try:
                st = child.lstat()
            except FileNotFoundError:
                # Ignore staging files concurrently renamed out into operations/.
                continue
            if not stat.S_ISREG(st.st_mode):
                raise SemanticJournalError('Semantic operation staging must contain only ordinary files.')
    return staging


def begin_operation(
    root: Path,
    kind: str,
    identity: str,
    *,
    snapshot_id: str | None = None,
    action: str = 'build',
    scope: str | None = None,
) -> dict[str, Any]:
    """Record ownership before creating files; the semantic writer is held.

    The journal lives outside the generated directory and is removed last, so
    even an interrupted rmdir or a half-written shard/snapshot is recoverable.
    """
    pattern = _pattern_for_kind(kind)
    if pattern is None or not isinstance(identity, str) or not pattern.fullmatch(identity) or action not in {'build', 'delete'}:
        raise ValueError('Invalid semantic operation identity.')
    if kind == 'generation' and (not isinstance(snapshot_id, str) or not SNAPSHOT.fullmatch(snapshot_id)):
        raise ValueError('Invalid semantic operation snapshot.')
    if scope is not None and (kind != 'shard' or scope not in {'final', 'all'}):
        raise ValueError('Invalid semantic operation scope.')
    operation: dict[str, Any] = {'version': 1, 'kind': kind, 'identity': identity, 'action': action}
    if kind == 'generation':
        operation['snapshot_id'] = snapshot_id
    elif kind == 'shard':
        operation['scope'] = scope if scope is not None else ('all' if action == 'build' else 'final')
    if (root.exists() or root.is_symlink()) and not _plain(root, directory=True):
        raise SemanticJournalError('Semantic operations require an ordinary state directory.')
    folder = root / 'operations'
    if (folder.exists() or folder.is_symlink()) and not _plain(folder, directory=True):
        raise SemanticJournalError('Semantic operations require an ordinary directory.')
    staging = _validate_staging_dir(root)
    root.mkdir(parents=True, exist_ok=True)
    created_subdirs = not folder.exists() or not staging.exists()
    folder.mkdir(parents=True, exist_ok=True)
    staging.mkdir(parents=True, exist_ok=True)
    if created_subdirs:
        _fsync_dir(root)
    path = _operation_path(root, kind, identity)
    if path.is_symlink():
        raise SemanticJournalError('Semantic operation journal must not be a symlink.')
    # Stage journal writes in a dedicated sibling directory on the same filesystem so
    # an abandoned pre-rename temp file never lands inside operations/ or blocks retries.
    fd, tmp_name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=staging)
    renamed = False
    try:
        try:
            stream = os.fdopen(fd, 'w', encoding='utf-8')
        except BaseException:
            os.close(fd)
            raise
        with stream:
            json.dump(operation, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
        renamed = True
        _fsync_dir(folder)
        _fsync_dir(staging)
    finally:
        if not renamed:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
    return operation


def finish_operation(root: Path, kind: str, identity: str) -> None:
    path = _operation_path(root, kind, identity)
    if path.is_symlink():
        raise SemanticJournalError('Semantic operation journal must not be a symlink.')
    try:
        path.unlink()
    except FileNotFoundError:
        return
    if _plain(path.parent, directory=True):
        _fsync_dir(path.parent)


def _operations(root: Path) -> tuple[dict[tuple[str, str], dict[str, Any]], list[str]]:
    _validate_staging_dir(root)
    folder = root / 'operations'
    if not folder.exists() and not folder.is_symlink():
        return {}, []
    if not _plain(folder, directory=True):
        raise SemanticJournalError('Semantic operations require an ordinary directory.')
    operations: dict[tuple[str, str], dict[str, Any]] = {}
    skipped: list[str] = []
    for path in sorted(folder.iterdir()):
        try:
            try:
                st = path.lstat()
            except FileNotFoundError:
                # Ignore journals removed concurrently (e.g. finish_operation) after listing.
                continue
            if not stat.S_ISREG(st.st_mode):
                raise ValueError('Not an ordinary operation journal.')
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
            fd = os.open(path, flags)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError('Not an ordinary operation journal.')
                with os.fdopen(fd, 'r', encoding='utf-8') as stream:
                    fd = -1
                    info = json.load(stream)
            finally:
                if fd >= 0:
                    os.close(fd)
            if not isinstance(info, dict):
                raise ValueError('Invalid semantic operation journal.')
            kind, identity = info['kind'], info['identity']
            pattern = _pattern_for_kind(kind)
            scope = info.get('scope')
            if (info.get('version') != 1 or pattern is None or not isinstance(identity, str)
                    or not pattern.fullmatch(identity) or info.get('action') not in {'build', 'delete'}
                    or path != _operation_path(root, kind, identity)
                    or (scope is not None and (kind != 'shard' or scope not in {'final', 'all'}))
                    or kind == 'generation' and (not isinstance(info.get('snapshot_id'), str)
                                                or not SNAPSHOT.fullmatch(info['snapshot_id']))):
                raise ValueError('Invalid semantic operation journal.')
            operations[kind, identity] = info
        except FileNotFoundError:
            # Vanished concurrently between lstat() and read.
            continue
        except (ValueError, KeyError, TypeError, OSError):
            skipped.append(str(path))
    return operations, skipped


def _shard_final_files(root: Path, shard_id: str) -> list[Path]:
    folder = root / 'shards'
    return [folder / f'{shard_id}.sqlite3', folder / f'{shard_id}.usearch']


def _shard_files(root: Path, shard_id: str) -> list[Path]:
    # Only these application-owned shard files can be cleaned after a failed build.
    folder = root / 'shards'
    return [
        folder / f'{shard_id}{suffix}'
        for suffix in (
            '.pending.sqlite3-journal',
            '.pending.sqlite3',
            '.sqlite3-journal',
            '.sqlite3',
            '.pending.usearch',
            '.usearch',
        )
    ]


def _shard_scope_for_op(op: dict[str, Any]) -> str:
    if op.get('scope') == 'all' or (op.get('scope') is None and op.get('action') == 'build'):
        return 'all'
    return 'final'


def _shard_targets_for_op(root: Path, shard_id: str, op: dict[str, Any]) -> list[Path]:
    return _shard_files(root, shard_id) if _shard_scope_for_op(op) == 'all' else _shard_final_files(root, shard_id)


def _snapshot_files(root: Path, sid: str) -> list[Path]:
    # Only these application-owned files can be cleaned after a failed build.
    folder = root / 'snapshots'
    return [folder / f'{sid}{suffix}' for suffix in
            ('.pending.sqlite3-journal', '.pending.sqlite3', '.sqlite3', '.json')]


def is_sharded_generation(info: Any) -> bool:
    return isinstance(info, dict) and info.get('format') == GENERATION_FORMAT


def validate_sharded_manifest(info: Any, expected_gen: str | None = None) -> dict[str, Any]:
    """Validate every required field and invariant on a sharded semantic generation manifest."""
    if not isinstance(info, dict):
        raise ValueError('Semantic generation manifest must be a JSON object.')
    if info.get('format') != GENERATION_FORMAT or info.get('schema_version') != SHARD_SCHEMA_VERSION:
        raise ValueError('Unsupported sharded semantic generation manifest version or format.')
    gen = info.get('generation')
    if not isinstance(gen, str) or not GENERATION.fullmatch(gen):
        raise ValueError('Invalid generation identity in semantic generation manifest.')
    if expected_gen is not None and gen != expected_gen:
        raise ValueError('Semantic generation directory does not match its manifest identity.')
    sid = info.get('snapshot_id')
    if not isinstance(sid, str) or not SNAPSHOT.fullmatch(sid):
        raise ValueError('Invalid snapshot identity in semantic generation manifest.')
    prev = info.get('previous_generation')
    if prev is not None and (not isinstance(prev, str) or not GENERATION.fullmatch(prev)):
        raise ValueError('Invalid previous generation identity in semantic generation manifest.')
    _timestamp(info.get('built_at'))
    total_windows = info.get('windows')
    if not _is_strict_int(total_windows) or total_windows < 0:
        raise ValueError('Invalid window total in semantic generation manifest.')
    works = info.get('works')
    if not isinstance(works, dict):
        raise ValueError('Missing works mapping in semantic generation manifest.')
    seen_shards: set[str] = set()
    window_sum = 0
    for work_id, entry in works.items():
        if not isinstance(work_id, str) or not work_id or not isinstance(entry, dict):
            raise ValueError('Invalid work entry in semantic generation manifest.')
        shard_id = entry.get('shard_id')
        if not isinstance(shard_id, str) or not SHARD.fullmatch(shard_id):
            raise ValueError('Invalid shard identity in semantic generation manifest.')
        if shard_id in seen_shards:
            raise ValueError(f'Duplicate shard identity {shard_id!r} in semantic generation manifest.')
        seen_shards.add(shard_id)
        if entry.get('index_file') != f'shards/{shard_id}.usearch':
            raise ValueError('Invalid shard index file binding in semantic generation manifest.')
        if entry.get('windows_file') != f'shards/{shard_id}.sqlite3':
            raise ValueError('Invalid shard windows file binding in semantic generation manifest.')
        work_sig = entry.get('work_signature')
        if not isinstance(work_sig, str) or not SNAPSHOT.fullmatch(work_sig):
            raise ValueError('Invalid work signature in semantic generation manifest.')
        idx_sha = entry.get('index_sha256')
        if not isinstance(idx_sha, str) or not SNAPSHOT.fullmatch(idx_sha):
            raise ValueError('Invalid shard index_sha256 in semantic generation manifest.')
        w_count = entry.get('windows')
        if not _is_strict_int(w_count) or w_count <= 0:
            raise ValueError('Invalid work window count in semantic generation manifest.')
        window_sum += w_count
        if 'unique_text_hashes' in entry and (
            not _is_strict_int(entry['unique_text_hashes']) or entry['unique_text_hashes'] <= 0
        ):
            raise ValueError('Invalid unique_text_hashes count in semantic generation manifest.')
        for size_key in ('index_bytes', 'windows_bytes', 'index_mtime_ns', 'windows_mtime_ns'):
            if size_key in entry and (not _is_strict_int(entry[size_key]) or entry[size_key] < 0):
                raise ValueError(f'Invalid integer field {size_key!r} in semantic generation manifest.')
        if 'files' in entry:
            files_map = entry['files']
            if not isinstance(files_map, dict) or any(
                not isinstance(fid, str) or not isinstance(binding, dict) or not isinstance(binding.get('sha256'), str)
                for fid, binding in files_map.items()
            ):
                raise ValueError('Invalid files mapping in semantic generation manifest.')
    if window_sum != total_windows:
        raise ValueError('Semantic generation window total does not match sum of work shards.')
    work_order = info.get('work_order')
    if work_order is not None:
        if (
            not isinstance(work_order, list)
            or not all(isinstance(wid, str) for wid in work_order)
            or len(work_order) != len(works)
            or set(work_order) != set(works)
        ):
            raise ValueError('Invalid work_order in semantic generation manifest.')
    return info


def _generation_info(root: Path, folder: Path) -> tuple[dict[str, Any], dt.datetime]:
    manifest_path = folder / 'generation.json'
    info = _record(manifest_path)
    if is_sharded_generation(info):
        validated = validate_sharded_manifest(info, expected_gen=folder.name)
        entries = {p.name for p in folder.iterdir() if not (p.name == '.DS_Store' and _plain(p))}
        if entries != {'generation.json'} or not _plain(manifest_path):
            raise ValueError('Incomplete sharded semantic generation.')
        for entry in validated['works'].values():
            if not _plain(root / entry['index_file']) or not _plain(root / entry['windows_file']):
                raise ValueError('Referenced semantic shard is missing or not an ordinary file.')
        return validated, _timestamp(validated['built_at'])

    sid = info.get('snapshot_id')
    if (info.get('generation') != folder.name or not isinstance(sid, str) or not SNAPSHOT.fullmatch(sid)
            or info.get('index_file') != f'generations/{folder.name}/index.usearch'):
        raise ValueError('Invalid generated file binding.')
    local_map = f'generations/{folder.name}/windows.sqlite3'
    shared_map = f'snapshots/{sid}.sqlite3'
    if info.get('windows_file') == local_map:
        expected = GENERATION_FILES
    elif info.get('windows_file') == shared_map and _plain(root / shared_map):
        expected = {'generation.json', 'index.usearch'}
    else:
        raise ValueError('Invalid generated window map binding.')
    if {p.name for p in folder.iterdir()} != expected or any(not _plain(folder / name) for name in expected):
        raise ValueError('Incomplete semantic generation.')
    return info, _timestamp(info['built_at'])


def _is_owned_generation_child_name(name: str) -> bool:
    return name in GENERATION_FILES or name == '.DS_Store' or name.startswith('.generation.json')


def _owned_generation_dir(folder: Path) -> bool:
    if not _plain(folder, directory=True):
        return False
    for child in folder.iterdir():
        if not _plain(child):
            return False
        if not _is_owned_generation_child_name(child.name):
            return False
    return True


def _plan(lib) -> dict[str, Any]:
    """Read-only, advisory plan. Applying it always rereads under writer locks."""
    root = lib.state / 'semantic'
    if not _plain(root, directory=True):
        raise ValueError('Semantic retention requires ordinary state directories.')
    for folder in (root / 'generations', root / 'snapshots', root / 'shards'):
        if (folder.exists() or folder.is_symlink()) and not _plain(folder, directory=True):
            raise ValueError('Semantic retention requires ordinary state directories.')
    readers_lock = root / 'readers.lock'
    if (readers_lock.exists() or readers_lock.is_symlink()) and not _plain(readers_lock):
        raise ValueError('Semantic readers lock must be an ordinary file.')
    pointer = root / 'current.json'
    if pointer.exists() or pointer.is_symlink():
        if not _plain(pointer):
            raise ValueError('Semantic retention requires an ordinary current pointer.')
        current = _record(pointer)
        active = current.get('generation', '')
        if not isinstance(active, str) or not GENERATION.fullmatch(active):
            raise ValueError('Invalid current semantic generation identity.')
        previous = current.get('previous_generation')
        if previous is not None and (not isinstance(previous, str) or not GENERATION.fullmatch(previous)):
            raise ValueError('Invalid previous semantic generation identity.')
    else:
        current, active = {}, None
    operations, skipped = _operations(root)
    records: dict[str, tuple[dict[str, Any], dt.datetime]] = {}
    cleanup: dict[tuple[str, str], dict[str, Any]] = {}
    uncertain_generation = bool(skipped)
    protected = {active, current.get('previous_generation')}
    gen_dir = root / 'generations'
    if gen_dir.exists():
        for folder in sorted(gen_dir.iterdir()):
            op = operations.get(('generation', folder.name))
            owned = bool(op and _owned_generation_dir(folder))
            if owned and folder.name not in protected:
                cleanup['generation', folder.name] = op
                continue
            try:
                if not GENERATION.fullmatch(folder.name) or not _plain(folder, directory=True):
                    raise ValueError('Unrecognized semantic generation.')
                records[folder.name] = _generation_info(root, folder)
            except (ValueError, KeyError, TypeError, OSError):
                skipped.append(str(folder))
                uncertain_generation |= folder.is_dir() or folder.is_symlink()
    if active:
        if active not in records:
            raise ValueError('Current semantic generation is incomplete or inconsistent; nothing pruned.')
        active_info = records[active][0]
        if is_sharded_generation(active_info):
            if (
                not is_sharded_generation(current)
                or any(current.get(k) != active_info.get(k) for k in ('snapshot_id', 'built_at', 'windows', 'works'))
            ):
                raise ValueError('Current semantic generation is incomplete or inconsistent; nothing pruned.')
        elif any(current.get(k) != active_info.get(k) for k in ('snapshot_id', 'index_file', 'windows_file', 'built_at')):
            raise ValueError('Current semantic generation is incomplete or inconsistent; nothing pruned.')
    active_time = records[active][1] if active else None
    older = sorted((key for key, (_, stamp) in records.items()
                    if active and key != active and stamp <= active_time),
                   key=lambda key: (records[key][1], key), reverse=True)
    previous = current.get('previous_generation')
    if previous not in older:
        previous = older[0] if older else None
    keep = {active} if active else set(records)
    if previous:
        keep.add(previous)
    # Legacy complete uncommitted generations have no ownership journal.
    keep.update(key for key, (_, stamp) in records.items() if active and stamp > active_time)
    # While generation state is uncertain, shard cleanup is frozen: keep older sharded
    # generations too so their manifests are not deleted before their unique shards can
    # be journaled and retired together once the uncertainty clears.
    if uncertain_generation:
        keep.update(key for key in older if is_sharded_generation(records[key][0]))
    for key in older:
        if key not in keep:
            cleanup['generation', key] = {'kind': 'generation', 'identity': key, 'snapshot_id': records[key][0]['snapshot_id']}

    # Count references from ALL retained generations to legacy snapshots and per-work shards,
    # and collect shards explicitly owned by validated obsolete generations being retired.
    snapshot_ref_counts: dict[str, int] = {}
    shard_ref_counts: dict[str, int] = {}
    for key in keep:
        info = records[key][0]
        if is_sharded_generation(info):
            for sid in {entry['shard_id'] for entry in info['works'].values()}:
                shard_ref_counts[sid] = shard_ref_counts.get(sid, 0) + 1
        else:
            snap_id = info['snapshot_id']
            snapshot_ref_counts[snap_id] = snapshot_ref_counts.get(snap_id, 0) + 1
    snapshots = set(snapshot_ref_counts)
    retained_shards = set(shard_ref_counts)
    obsolete_shards: set[str] = set()
    for key in older:
        if key not in keep:
            info = records[key][0]
            if is_sharded_generation(info):
                obsolete_shards.update(entry['shard_id'] for entry in info['works'].values())
    obsolete_shards -= retained_shards

    discard_journals: list[Path] = []
    for key, op in operations.items():
        if op['kind'] != 'generation':
            continue
        folder = root / 'generations' / op['identity']
        if op['identity'] in keep and op['action'] == 'build':
            discard_journals.append(_operation_path(root, *key))
        elif not folder.exists() and not folder.is_symlink() and op['identity'] not in protected:
            cleanup[key] = op

    exact = lib._active().get('generation')
    if not uncertain_generation:
        snap_dir = root / 'snapshots'
        if snap_dir.exists():
            for metadata in sorted(snap_dir.glob('*.json')):
                sid = metadata.stem
                database = metadata.with_suffix('.sqlite3')
                if not SNAPSHOT.fullmatch(sid) or not _plain(metadata) or not _plain(database):
                    continue
                if any((p.exists() or p.is_symlink()) and not _plain(p) for p in _snapshot_files(root, sid)):
                    skipped.append(str(metadata))
                    continue
                try:
                    info = _record(metadata)
                    if (info.get('snapshot_id') != sid or sid in snapshots or info.get('exact_generation') == exact
                            or active_time is None or _timestamp(info['created_at']) > active_time):
                        continue
                except (ValueError, KeyError, TypeError, OSError):
                    continue
                cleanup['snapshot', sid] = {'kind': 'snapshot', 'identity': sid}
        for key, op in operations.items():
            if op['kind'] != 'snapshot':
                continue
            sid = op['identity']
            paths = _snapshot_files(root, sid)
            if any((p.exists() or p.is_symlink()) and not _plain(p) for p in paths):
                skipped.append(str(_operation_path(root, *key)))
                continue
            complete = False
            info = {}
            try:
                info = _record(root / 'snapshots' / f'{sid}.json')
                complete = (info.get('snapshot_id') == sid and _plain(root / 'snapshots' / f'{sid}.sqlite3'))
            except (ValueError, OSError):
                pass
            if sid in snapshots or complete and info.get('exact_generation') == exact:
                if complete and op['action'] == 'build':
                    discard_journals.append(_operation_path(root, *key))
                continue
            cleanup[key] = op

    shards_dir = root / 'shards'
    if shards_dir.exists():
        for path in sorted(shards_dir.iterdir()):
            if path.name == '.DS_Store' and _plain(path):
                continue
            match = _SHARD_FILE_RE.fullmatch(path.name)
            if not match or not _plain(path):
                skipped.append(str(path))
                continue
            if uncertain_generation:
                continue
            sid, suffix = match.group(1), match.group(2)
            if sid in retained_shards:
                continue
            op = operations.get(('shard', sid))
            if op is not None:
                targets = _shard_targets_for_op(root, sid, op)
                if path not in targets:
                    skipped.append(str(path))
                    continue
                if any((p.exists() or p.is_symlink()) and not _plain(p) for p in targets):
                    skipped.append(str(path))
                    continue
                cleanup['shard', sid] = op
            elif sid in obsolete_shards and suffix in ('.sqlite3', '.usearch'):
                targets = _shard_final_files(root, sid)
                if any((p.exists() or p.is_symlink()) and not _plain(p) for p in targets):
                    skipped.append(str(path))
                    continue
                cleanup['shard', sid] = {'kind': 'shard', 'identity': sid, 'scope': 'final'}
            else:
                # ADR 0009: never infer ownership of an unjournaled shard or temp file
                # without a validated obsolete generation manifest reference.
                skipped.append(str(path))

    if not uncertain_generation:
        for key, op in operations.items():
            if op['kind'] != 'shard':
                continue
            sid = op['identity']
            targets = _shard_targets_for_op(root, sid, op)
            if any((p.exists() or p.is_symlink()) and not _plain(p) for p in targets):
                skipped.append(str(_operation_path(root, *key)))
                continue
            if sid in retained_shards:
                complete = (
                    _plain(shards_dir / f'{sid}.sqlite3')
                    and _plain(shards_dir / f'{sid}.usearch')
                    and not (shards_dir / f'{sid}.pending.sqlite3').exists()
                    and not (shards_dir / f'{sid}.pending.usearch').exists()
                )
                if complete and op['action'] == 'build':
                    discard_journals.append(_operation_path(root, *key))
                continue
            cleanup[key] = op

    # Deduplicate shared vs unique bytes across retained generations by (st_dev, st_ino).
    shared_shard_ids = sorted(sid for sid, count in shard_ref_counts.items() if count >= 2)
    unique_shard_ids = sorted(sid for sid, count in shard_ref_counts.items() if count == 1)
    shared_bytes = 0
    shared_allocated = 0
    unique_bytes = 0
    unique_allocated = 0
    seen_inodes: set[tuple[int, int]] = set()

    def _count_once(path: Path) -> tuple[int, int]:
        st = path.lstat()
        ident = (st.st_dev, st.st_ino)
        if ident in seen_inodes:
            return 0, 0
        seen_inodes.add(ident)
        return st.st_size, st.st_blocks * 512

    for sid in shared_shard_ids:
        for suffix in ('.usearch', '.sqlite3'):
            sp = shards_dir / f'{sid}{suffix}'
            if _plain(sp):
                lb, ab = _count_once(sp)
                shared_bytes += lb
                shared_allocated += ab
    for sid in unique_shard_ids:
        for suffix in ('.usearch', '.sqlite3'):
            sp = shards_dir / f'{sid}{suffix}'
            if _plain(sp):
                lb, ab = _count_once(sp)
                unique_bytes += lb
                unique_allocated += ab
    for snap_id, count in sorted(snapshot_ref_counts.items()):
        for suffix in ('.sqlite3', '.json'):
            sp = root / 'snapshots' / f'{snap_id}{suffix}'
            if _plain(sp):
                lb, ab = _count_once(sp)
                if count >= 2:
                    shared_bytes += lb
                    shared_allocated += ab
                else:
                    unique_bytes += lb
                    unique_allocated += ab
    for key in sorted(keep):
        folder = root / 'generations' / key
        if _plain(folder, directory=True):
            for child in sorted(folder.iterdir()):
                if _plain(child):
                    lb, ab = _count_once(child)
                    unique_bytes += lb
                    unique_allocated += ab

    generation_paths: list[Path] = []
    snapshot_paths: list[Path] = []
    shard_paths: list[Path] = []
    staging_paths: list[Path] = []
    for (kind, identity), op in sorted(cleanup.items()):
        if kind == 'generation':
            folder = root / 'generations' / identity
            if folder.exists():
                generation_paths.append(folder)
        elif kind == 'snapshot':
            snapshot_paths.extend(p for p in _snapshot_files(root, identity) if p.exists() and _plain(p))
        else:
            shard_paths.extend(p for p in _shard_targets_for_op(root, identity, op) if p.exists() and _plain(p))
    staging_dir = root / _STAGING_DIR_NAME
    if staging_dir.exists() and _plain(staging_dir, directory=True):
        for child in sorted(staging_dir.iterdir()):
            try:
                st = child.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode) and _STAGING_JOURNAL_RE.fullmatch(child.name):
                staging_paths.append(child)
            else:
                skipped.append(str(child))
    paths = generation_paths + snapshot_paths + shard_paths + staging_paths
    reclaim_links: dict[tuple[int, int], tuple[int, int, int]] = {}
    seen_reclaim_paths: set[Path] = set()
    for path in paths:
        children = list(path.iterdir()) if path.is_dir() else [path]
        for child in children:
            if child in seen_reclaim_paths:
                continue
            try:
                st = child.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            seen_reclaim_paths.add(child)
            ident = (st.st_dev, st.st_ino)
            if ident in seen_inodes:
                continue
            prev_count, nlink, alloc = reclaim_links.get(ident, (0, st.st_nlink, st.st_blocks * 512))
            reclaim_links[ident] = (prev_count + 1, nlink, alloc)
    size = sum(alloc for removed_count, nlink, alloc in reclaim_links.values() if removed_count >= nlink)

    return {
        'current_generation': active,
        'retained_generations': sorted(keep),
        'retained_snapshot_ids': sorted(snapshots),
        'retained_shard_ids': sorted(retained_shards),
        'shared_shard_ids': shared_shard_ids,
        'unique_shard_ids': unique_shard_ids,
        'shared_bytes': shared_bytes,
        'shared_allocated_bytes': shared_allocated,
        'unique_bytes': unique_bytes,
        'unique_allocated_bytes': unique_allocated,
        'skipped_paths': sorted(set(skipped)),
        'generation_paths': [str(p) for p in sorted(generation_paths)],
        'snapshot_paths': [str(p) for p in sorted(snapshot_paths)],
        'shard_paths': [str(p) for p in sorted(shard_paths)],
        'staging_paths': [str(p) for p in sorted(staging_paths)],
        'operation_paths': [str(_operation_path(root, *key)) for key in sorted(cleanup)],
        'completed_operation_paths': [str(p) for p in sorted(discard_journals)],
        'operations': [cleanup[key] for key in sorted(cleanup)],
        'reclaimable_bytes': size,
    }


def _remove_owned_generation_dir(folder: Path) -> bool:
    if not folder.exists():
        return False
    if not _owned_generation_dir(folder):
        raise ValueError(f'Refusing to remove non-ordinary or unrecognized semantic generation: {folder}')
    for child in sorted(folder.iterdir()):
        child.unlink(missing_ok=True)
    folder.rmdir()
    return True


def prune_locked(lib, *, apply: bool = False) -> dict[str, Any]:
    """Caller holds semantic writer then library writer; active readers defer GC."""
    root = lib.state / 'semantic'
    if not _plain(root, directory=True):
        raise ValueError('Semantic retention requires an ordinary state directory.')
    lock_path = root / 'readers.lock'
    if (lock_path.exists() or lock_path.is_symlink()) and not _plain(lock_path):
        raise ValueError('Semantic readers lock must be an ordinary file.')
    with lock_path.open('a+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'applied': False, 'deferred': 'Semantic readers are active.'}
        try:
            plan = _plan(lib)
            removed: list[str] = []
            if apply:
                # Record shard deletion ownership BEFORE removing obsolete generation
                # manifests so an interrupted prune never orphans unjournaled shards.
                gen_ops = [op for op in plan['operations'] if op['kind'] == 'generation']
                other_ops = [op for op in plan['operations'] if op['kind'] != 'generation']
                retained_snapshots = set(plan['retained_snapshot_ids'])
                retained_shards = set(plan['retained_shard_ids'])
                for operation in other_ops:
                    kind, identity = operation['kind'], operation['identity']
                    if kind == 'shard' and identity not in retained_shards:
                        begin_operation(root, 'shard', identity, action='delete', scope=_shard_scope_for_op(operation))
                for operation in gen_ops:
                    identity = operation['identity']
                    begin_operation(root, 'generation', identity, snapshot_id=operation.get('snapshot_id'), action='delete')
                    folder = root / 'generations' / identity
                    # Journal persists outside the folder until rmdir and directory sync succeed.
                    removed_gen = False
                    if folder.exists():
                        if _remove_owned_generation_dir(folder):
                            removed.append(str(folder))
                            removed_gen = True
                    gen_dir = root / 'generations'
                    if removed_gen or gen_dir.exists() or gen_dir.is_symlink():
                        if not _plain(gen_dir, directory=True):
                            raise ValueError('Semantic generations require an ordinary directory.')
                        _fsync_dir(gen_dir)
                    finish_operation(root, 'generation', identity)
                for operation in other_ops:
                    kind, identity = operation['kind'], operation['identity']
                    if kind == 'snapshot' and identity in retained_snapshots:
                        continue
                    if kind == 'shard' and identity in retained_shards:
                        continue
                    if kind == 'snapshot':
                        begin_operation(root, kind, identity, action='delete')
                        targets = _snapshot_files(root, identity)
                        target_dir = root / 'snapshots'
                    else:
                        shard_scope = _shard_scope_for_op(operation)
                        begin_operation(root, kind, identity, action='delete', scope=shard_scope)
                        targets = _shard_targets_for_op(root, identity, {'action': 'delete', 'scope': shard_scope})
                        target_dir = root / 'shards'
                    sync_dirs: set[Path] = set()
                    for path in targets:
                        if path.exists() and _plain(path):
                            path.unlink()
                            removed.append(str(path))
                            sync_dirs.add(path.parent)
                    if target_dir.exists() or target_dir.is_symlink():
                        if not _plain(target_dir, directory=True):
                            raise ValueError('Semantic retention requires ordinary state directories.')
                        sync_dirs.add(target_dir)
                    for directory in sorted(sync_dirs):
                        _fsync_dir(directory)
                    finish_operation(root, kind, identity)
                unlinked_completed = False
                for path in plan['completed_operation_paths']:
                    p = Path(path)
                    if not p.is_symlink():
                        try:
                            p.unlink()
                            unlinked_completed = True
                        except FileNotFoundError:
                            pass
                if unlinked_completed and _plain(root / 'operations', directory=True):
                    _fsync_dir(root / 'operations')
                unlinked_staging = False
                for path in plan.get('staging_paths', ()):
                    p = Path(path)
                    if p.exists() and _plain(p):
                        p.unlink()
                        removed.append(str(p))
                        unlinked_staging = True
                if unlinked_staging and _plain(root / _STAGING_DIR_NAME, directory=True):
                    _fsync_dir(root / _STAGING_DIR_NAME)
            return {**plan, 'applied': apply, 'removed_paths': removed}
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def prune_semantic_state(lib, *, apply: bool = False) -> dict[str, Any]:
    """Dry run by default; take publication locks and reread all live pointers."""
    with writer(lib.state / 'semantic'):
        with writer(lib.state):
            return prune_locked(lib, apply=apply)
