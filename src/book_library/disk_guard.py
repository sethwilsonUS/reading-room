"""Estimate build peak disk usage and refuse builds that would not fit on disk.

All inspection helpers are strictly read-only: they never create directories,
write lock files, open book archives, follow symlinks, or reserve paid funds.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
import shutil
import sqlite3
import stat
import sys

from .storage import digest, open_sqlite, read_json

DEFAULT_SAFETY_MARGIN_BYTES = 1_000_000_000  # 1 GB headroom kept free on disk
EMPTY_EXACT_SCHEMA_BYTES = 256 * 1024  # Empty SQLite schema + initial metadata floor
EMPTY_SEMANTIC_SNAPSHOT_BYTES = 64 * 1024  # Empty snapshot SQLite schema + index + journal floor
EXACT_PEAK_MULTIPLIER = 1.25  # New generation DB + transient journal/FTS5 rebuild overhead
EXACT_SOURCE_EXPANSION_FACTOR = 6  # Unindexed compressed EPUB/DOCX -> SQLite + FTS5 + caches
SEMANTIC_INDEX_PEAK_MULTIPLIER = 1.15  # New USearch index + save/metadata overhead
SEMANTIC_SNAPSHOT_PEAK_MULTIPLIER = 1.15  # Pending snapshot SQLite + journal overhead

# Ratios used only when no semantic generation exists yet, scaled from actual exact DB size.
# Calibrated to compact normalized/sharded exact generations (~2x smaller per book than legacy).
_INITIAL_SEMANTIC_RATIOS = {
    'openai': {'index': 1.30, 'snapshot': 0.50, 'cache': 1.70},
    'local': {'index': 0.30, 'snapshot': 0.50, 'cache': 0.40},
}
# Legacy pre-normalization monolithic exact DBs are ~2x larger per book than compact shards.
_LEGACY_INITIAL_SEMANTIC_RATIOS = {
    'openai': {'index': 0.65, 'snapshot': 0.25, 'cache': 0.85},
    'local': {'index': 0.15, 'snapshot': 0.25, 'cache': 0.20},
}


class InsufficientDiskSpace(RuntimeError):
    """Refusal raised before any build writes to disk or reserves paid funds."""

    def __init__(
        self,
        message: str,
        *,
        build: str,
        free_bytes: int,
        safety_margin_bytes: int,
        available_for_build_bytes: int,
        estimated_peak_bytes: int,
        shortfall_bytes: int,
        details: dict,
        reassurance: str | None = None,
    ):
        super().__init__(message)
        self.build = build
        self.free_bytes = free_bytes
        self.safety_margin_bytes = safety_margin_bytes
        self.available_for_build_bytes = available_for_build_bytes
        self.estimated_peak_bytes = estimated_peak_bytes
        self.shortfall_bytes = shortfall_bytes
        self.details = details
        self.reassurance = reassurance


def format_bytes(num_bytes: int | None) -> str:
    """Format byte counts clearly for visual reading at zoom and screen readers."""
    if num_bytes is None:
        return 'Unavailable'
    value = int(num_bytes)
    if value < 0:
        return f'-{format_bytes(-value)}'
    if value < 1_000:
        return '1 byte' if value == 1 else f'{value} bytes'
    for threshold, unit in (
        (1_000_000_000_000, 'TB'),
        (1_000_000_000, 'GB'),
        (1_000_000, 'MB'),
        (1_000, 'KB'),
    ):
        if value >= threshold:
            scaled = value / threshold
            decimals = 2 if scaled < 10 else 1
            text = f'{scaled:.{decimals}f}'.rstrip('0').rstrip('.')
            return f'{text} {unit}'
    return f'{value} bytes'


def _probe_path(path: Path) -> Path:
    """Walk up to the nearest existing ordinary ancestor without creating dirs."""
    candidate = Path(path)
    while candidate.is_symlink() or not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return candidate


def default_free_space(path: Path) -> int:
    """Return free bytes available to this user on the filesystem holding path."""
    return int(shutil.disk_usage(_probe_path(path)).free)


def free_space_bytes(lib, target: Path | None = None, *, free_space=None) -> int:
    """Resolve free disk bytes via an injected provider or the OS filesystem."""
    provider = free_space if free_space is not None else getattr(lib, '_free_space', None)
    probe = _probe_path(target if target is not None else lib.state)
    raw = provider(probe) if provider is not None else default_free_space(probe)
    if type(raw) is not int or raw < 0:
        raise ValueError('Free-space provider must return a nonnegative integer byte count.')
    return raw


def _plain_file_size(path: Path) -> int:
    try:
        info = path.lstat()
        return info.st_size if stat.S_ISREG(info.st_mode) else 0
    except OSError:
        return 0


def _plain_dir(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode)
    except OSError:
        return False


def _dir_logical_bytes(path: Path) -> int:
    """Sum logical bytes of ordinary files under path without following links."""
    if not _plain_dir(path):
        return 0
    total = 0
    seen: set[tuple[int, int]] = set()

    def visit(item: Path) -> None:
        nonlocal total
        try:
            info = item.lstat()
        except OSError:
            return
        if stat.S_ISLNK(info.st_mode):
            return
        if stat.S_ISDIR(info.st_mode):
            try:
                children = list(item.iterdir())
            except OSError:
                return
            for child in children:
                visit(child)
        elif stat.S_ISREG(info.st_mode):
            identity = (info.st_dev, info.st_ino)
            if identity not in seen:
                seen.add(identity)
                total += info.st_size

    visit(path)
    return total


def _safe_json_dict(path: Path) -> dict:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return {}
        value = read_json(path, {})
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _is_plain_file(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode)
    except OSError:
        return False


def _safe_child(root: Path, relative: str | None) -> Path | None:
    if not isinstance(relative, str) or not relative:
        return None
    rel = Path(relative)
    if rel.is_absolute() or any(part in ('', '.', '..') for part in rel.parts):
        return None
    try:
        if not _plain_dir(root):
            return None
        current = root
        for part in rel.parts:
            current = current / part
            if current.is_symlink():
                return None
        resolved_root = root.resolve()
        resolved = current.resolve()
        if resolved_root not in resolved.parents:
            return None
        return current
    except OSError:
        return None


def _sharded_generation_manifest_and_bytes(generations_dir: Path, gen_id: str) -> tuple[dict, int] | None:
    from . import exact_index

    if not isinstance(gen_id, str) or not exact_index.GENERATION_RE.fullmatch(gen_id):
        return None
    folder = _safe_child(generations_dir, gen_id)
    if folder is None or not _plain_dir(folder):
        return None
    manifest_path = _safe_child(folder, 'generation.json')
    if manifest_path is None or not _is_plain_file(manifest_path):
        return None
    manifest_bytes = _plain_file_size(manifest_path)
    if manifest_bytes <= 0:
        return None
    raw = _safe_json_dict(manifest_path)
    try:
        manifest = exact_index.validate_manifest(raw, expected_gen=gen_id)
    except (ValueError, TypeError, KeyError):
        return None
    total = manifest_bytes
    seen_shards: set[str] = set()
    for work_entry in manifest['works'].values():
        shard_file = work_entry['shard_file']
        if shard_file in seen_shards:
            continue
        seen_shards.add(shard_file)
        shard_path = _safe_child(generations_dir, shard_file)
        if shard_path is None or not _is_plain_file(shard_path):
            return None
        shard_size = _plain_file_size(shard_path)
        if shard_size <= 0:
            return None
        if 'shard_bytes' in work_entry and shard_size != work_entry['shard_bytes']:
            return None
        total += shard_size
    return manifest, total


def _current_exact_generation_bytes(lib) -> tuple[int, dict]:
    from . import exact_index

    current = _safe_json_dict(lib.state / 'current.json')
    generations_dir = lib.state / 'generations'
    if exact_index.is_sharded_active(current):
        gen_id = current.get('generation')
        if current.get('manifest') == f'{gen_id}/generation.json':
            sharded = _sharded_generation_manifest_and_bytes(generations_dir, gen_id)
            if sharded is not None and sharded[1] > 0:
                return sharded[1], current
    database = current.get('database')
    if isinstance(database, str) and database and '/' not in database and '\\' not in database and database not in ('.', '..'):
        active_path = _safe_child(generations_dir, database)
        if active_path is not None:
            size = _plain_file_size(active_path)
            if size > 0:
                return size, current
    if _plain_dir(generations_dir):
        sizes = []
        try:
            for item in generations_dir.iterdir():
                if item.suffix == '.sqlite3':
                    size = _plain_file_size(item)
                    if size > 0:
                        sizes.append(size)
                elif _plain_dir(item) and exact_index.GENERATION_RE.fullmatch(item.name):
                    sharded = _sharded_generation_manifest_and_bytes(generations_dir, item.name)
                    if sharded is not None and sharded[1] > 0:
                        sizes.append(sharded[1])
        except OSError:
            pass
        if sizes:
            return max(sizes), current
    return 0, current


def _sharded_semantic_sizes(
    sem_root: Path,
    meta: dict,
    *,
    expected_gen: str | None = None,
) -> tuple[int, int] | None:
    """Validate a sharded semantic generation manifest and return ``(index_bytes, windows_bytes)``."""
    from .semantic_library import is_sharded_generation, validate_sharded_manifest

    if not is_sharded_generation(meta):
        return None
    try:
        validated = validate_sharded_manifest(meta, expected_gen=expected_gen)
    except (ValueError, TypeError, KeyError):
        return None
    gen_id = validated.get('generation')
    if not isinstance(gen_id, str) or not gen_id:
        return None
    manifest_path = _safe_child(sem_root, f'generations/{gen_id}/generation.json')
    if manifest_path is None or _plain_file_size(manifest_path) <= 0:
        return None
    index_bytes = 0
    windows_bytes = 0
    seen_idx: set[str] = set()
    seen_win: set[str] = set()
    for entry in validated['works'].values():
        idx_rel = entry['index_file']
        win_rel = entry['windows_file']
        idx_path = _safe_child(sem_root, idx_rel)
        win_path = _safe_child(sem_root, win_rel)
        if idx_path is None or win_path is None:
            return None
        idx_size = _plain_file_size(idx_path)
        win_size = _plain_file_size(win_path)
        if idx_size <= 0 or win_size <= 0:
            return None
        if 'index_bytes' in entry and idx_size != entry['index_bytes']:
            return None
        if 'windows_bytes' in entry and win_size != entry['windows_bytes']:
            return None
        if idx_rel not in seen_idx:
            seen_idx.add(idx_rel)
            index_bytes += idx_size
        if win_rel not in seen_win:
            seen_win.add(win_rel)
            windows_bytes += win_size
    return index_bytes, windows_bytes


def _current_semantic_artifact_bytes(lib) -> tuple[int, int, int, dict, bool]:
    sem_root = lib.state / 'semantic'
    if not _plain_dir(sem_root):
        return 0, 0, 0, {}, False
    current = _safe_json_dict(sem_root / 'current.json')
    index_bytes = 0
    snapshot_bytes = 0
    sharded_sizes = _sharded_semantic_sizes(sem_root, current)
    if sharded_sizes is not None:
        index_bytes, snapshot_bytes = sharded_sizes
    else:
        active_index = _safe_child(sem_root, current.get('index_file'))
        if active_index is not None:
            index_bytes = _plain_file_size(active_index)
        active_windows = _safe_child(sem_root, current.get('windows_file'))
        if active_windows is not None:
            snapshot_bytes = _plain_file_size(active_windows)
    has_published = bool(current.get('generation') and index_bytes > 0)
    if index_bytes == 0 and _plain_dir(sem_root / 'generations'):
        try:
            best_engine = None
            best_key = (0, '')
            for folder in sorted((sem_root / 'generations').iterdir(), key=lambda p: p.name):
                if _plain_dir(folder):
                    gen_meta = _safe_json_dict(folder / 'generation.json')
                    sharded_gen = _sharded_semantic_sizes(sem_root, gen_meta, expected_gen=folder.name)
                    if sharded_gen is not None:
                        sh_idx, sh_win = sharded_gen
                        snapshot_bytes = max(snapshot_bytes, sh_win)
                        if sh_idx > index_bytes:
                            index_bytes = sh_idx
                        if sh_idx > 0 and (sh_idx, folder.name) > best_key and gen_meta.get('engine'):
                            best_key = (sh_idx, folder.name)
                            best_engine = gen_meta['engine']
                        continue
                    size = _plain_file_size(folder / 'index.usearch')
                    if size > index_bytes:
                        index_bytes = size
                    if size > 0 and (size, folder.name) > best_key and gen_meta.get('engine'):
                        best_key = (size, folder.name)
                        best_engine = gen_meta['engine']
            if not current.get('engine') and best_engine:
                current = {**current, 'engine': best_engine}
        except OSError:
            pass
    if snapshot_bytes == 0 and _plain_dir(sem_root / 'snapshots'):
        try:
            for item in (sem_root / 'snapshots').iterdir():
                if item.suffix == '.sqlite3' and not item.name.endswith('.pending.sqlite3'):
                    snapshot_bytes = max(snapshot_bytes, _plain_file_size(item))
        except OSError:
            pass
    cache_bytes = _dir_logical_bytes(sem_root / 'cache')
    return index_bytes, snapshot_bytes, cache_bytes, current, has_published


def _canonical_hash(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _published_semantic_cache_bytes(sem_root: Path, sem_current: dict) -> int:
    config = sem_current.get('config')
    if isinstance(config, dict) and config:
        try:
            cache_dir = _safe_child(sem_root / 'cache', _canonical_hash(config))
        except (TypeError, ValueError):
            cache_dir = None
        if cache_dir is not None:
            size = _dir_logical_bytes(cache_dir)
            if size > 0:
                return size
    return 0


def _published_exact_generation_bytes(lib, sem_current: dict) -> int:
    exact_gen = sem_current.get('exact_generation')
    if not isinstance(exact_gen, str) or not exact_gen or '/' in exact_gen or '\\' in exact_gen or exact_gen in ('.', '..'):
        return 0
    generations_dir = lib.state / 'generations'
    sharded = _sharded_generation_manifest_and_bytes(generations_dir, exact_gen)
    if sharded is not None and sharded[1] > 0:
        return sharded[1]
    path = _safe_child(generations_dir, f'{exact_gen}.sqlite3')
    return _plain_file_size(path) if path is not None else 0


def _exact_generation_ref(lib, exact_gen: str | None, pointer: dict | None = None):
    """Return ``('sharded', gen_root, manifest)`` or ``('legacy', db_path)`` or ``None``."""
    from . import exact_index

    generations_dir = lib.state / 'generations'
    if pointer is not None:
        if exact_index.is_sharded_active(pointer):
            gen_id = pointer.get('generation')
            if isinstance(gen_id, str) and pointer.get('manifest') == f'{gen_id}/generation.json':
                sharded = _sharded_generation_manifest_and_bytes(generations_dir, gen_id)
                if sharded is not None:
                    return ('sharded', generations_dir, sharded[0])
            return None
        database = pointer.get('database')
        if isinstance(database, str) and database and '/' not in database and '\\' not in database and database not in ('.', '..'):
            path = _safe_child(generations_dir, database)
            if path is not None and _plain_file_size(path) > 0:
                return ('legacy', path)
        return None

    if not isinstance(exact_gen, str) or not exact_gen or '/' in exact_gen or '\\' in exact_gen or exact_gen in ('.', '..'):
        return None
    sharded = _sharded_generation_manifest_and_bytes(generations_dir, exact_gen)
    if sharded is not None:
        return ('sharded', generations_dir, sharded[0])
    path = _safe_child(generations_dir, f'{exact_gen}.sqlite3')
    if path is not None and _plain_file_size(path) > 0:
        return ('legacy', path)
    return None


def _work_embedding_summary(exact_ref, work_ids: set[str]) -> dict[str, tuple[str | None, str]] | None:
    if not work_ids:
        return {}
    try:
        kind = exact_ref[0]
        if kind == 'sharded':
            _, gen_root, manifest = exact_ref
            result: dict[str, tuple[str | None, str]] = {}
            for wid in work_ids:
                entry = manifest['works'].get(wid)
                if entry is None:
                    result[wid] = (None, hashlib.sha256().hexdigest())
                    continue
                shard_path = _safe_child(gen_root, entry['shard_file'])
                if shard_path is None or _plain_file_size(shard_path) <= 0:
                    return None
                with open_sqlite(shard_path.as_uri() + '?mode=ro', uri=True) as db:
                    row = db.execute('SELECT title FROM works WHERE id=?', (wid,)).fetchone()
                    title = row[0] if row is not None else None
                    hasher = hashlib.sha256()
                    for heading, text in db.execute(
                        'SELECT heading, text '
                        'FROM passages WHERE work_id=? AND boilerplate=0 AND length(trim(text))>0 ORDER BY ordinal',
                        (wid,),
                    ):
                        hasher.update((heading or '').encode('utf-8'))
                        hasher.update(b'\x00')
                        hasher.update((text or '').encode('utf-8'))
                        hasher.update(b'\x00')
                    result[wid] = (title, hasher.hexdigest())
            return result
        db_path = exact_ref[1]
        with open_sqlite(db_path.as_uri() + '?mode=ro', uri=True) as db:
            titles = {
                row[0]: row[1]
                for row in db.execute('SELECT id, title FROM works')
                if row[0] in work_ids
            }
            hashers = {wid: hashlib.sha256() for wid in work_ids}
            for wid, heading, text in db.execute(
                'SELECT work_id, heading, text '
                'FROM passages WHERE boilerplate=0 AND length(trim(text))>0 ORDER BY work_id, ordinal'
            ):
                hasher = hashers.get(wid)
                if hasher is not None:
                    hasher.update((heading or '').encode('utf-8'))
                    hasher.update(b'\x00')
                    hasher.update((text or '').encode('utf-8'))
                    hasher.update(b'\x00')
            return {wid: (titles.get(wid), hashers[wid].hexdigest()) for wid in work_ids}
    except (OSError, sqlite3.Error):
        return None


def _snapshot_header_mismatches(
    active_ref,
    pub_windows_db: Path,
    work_ids: set[str],
    *,
    allowed_file_ids=None,
    ready_files: dict[str, dict] | None = None,
) -> set[str]:
    if not work_ids:
        return set()
    allowed = set(allowed_file_ids) if isinstance(allowed_file_ids, list) else None
    try:
        titles: dict[str, str] = {}
        active_passages: dict[str, dict[str, str]] = {wid: {} for wid in work_ids}

        def _collect_passages(adb, target_wid: str | None = None) -> None:
            if target_wid is None:
                for row in adb.execute('SELECT id, title FROM works'):
                    if row[0] in work_ids:
                        titles[row[0]] = row[1]
                rows = adb.execute(
                    'SELECT id, work_id, heading, data FROM passages WHERE boilerplate=0 AND length(trim(text))>0'
                )
            else:
                row = adb.execute('SELECT title FROM works WHERE id=?', (target_wid,)).fetchone()
                if row is not None:
                    titles[target_wid] = row[0]
                rows = adb.execute(
                    'SELECT id, work_id, heading, data FROM passages WHERE work_id=? AND boilerplate=0 AND length(trim(text))>0',
                    (target_wid,),
                )
            for pid, wid, heading, raw_data in rows:
                if wid not in active_passages:
                    continue
                try:
                    parsed = json.loads(raw_data) if isinstance(raw_data, str) else {}
                except ValueError:
                    parsed = {}
                file_ids = parsed.get('file_ids') if isinstance(parsed, dict) else None
                if isinstance(file_ids, list):
                    if allowed is not None and not set(file_ids).issubset(allowed):
                        continue
                    if ready_files is not None and any(fid not in ready_files for fid in file_ids):
                        continue
                active_passages[wid][pid] = heading or ''

        if active_ref[0] == 'sharded':
            _, gen_root, manifest = active_ref
            for wid in work_ids:
                entry = manifest['works'].get(wid)
                if entry is None:
                    continue
                shard_path = _safe_child(gen_root, entry['shard_file'])
                if shard_path is None or _plain_file_size(shard_path) <= 0:
                    return set(work_ids)
                with open_sqlite(shard_path.as_uri() + '?mode=ro', uri=True) as adb:
                    _collect_passages(adb, wid)
        else:
            with open_sqlite(active_ref[1].as_uri() + '?mode=ro', uri=True) as adb:
                _collect_passages(adb)
        seen_passages: dict[str, set[str]] = {wid: set() for wid in work_ids}
        changed: set[str] = set()
        with open_sqlite(pub_windows_db.as_uri() + '?mode=ro', uri=True) as wdb:
            for wid, pid, header, raw_fids in wdb.execute(
                'SELECT work_id, passage_id, '
                'substr(text, 1, CASE WHEN instr(text, char(10)) > 0 THEN instr(text, char(10)) - 1 ELSE length(text) END), '
                'file_ids '
                'FROM windows'
            ):
                if wid not in active_passages:
                    continue
                if allowed is not None and isinstance(raw_fids, str):
                    try:
                        win_fids = json.loads(raw_fids)
                    except ValueError:
                        win_fids = None
                    if isinstance(win_fids, list) and not set(win_fids).issubset(allowed):
                        continue
                seen_passages[wid].add(pid)
                if pid not in active_passages[wid]:
                    changed.add(wid)
                    continue
                expected = f"{titles.get(wid, '')} · {active_passages[wid][pid]}"
                if header != expected and not (len(expected) > 96 and len(header) >= 40 and expected.startswith(header)):
                    changed.add(wid)
        for wid in work_ids:
            if seen_passages[wid] != set(active_passages[wid].keys()):
                changed.add(wid)
        return changed
    except (OSError, sqlite3.Error):
        return set(work_ids)


def _embedding_inputs_changed_works(
    lib,
    catalog: dict,
    exact_current: dict,
    sem_current: dict,
    candidate_works: set[str],
    ready_files: dict[str, dict],
) -> tuple[set[str], bool]:
    """Identify candidate works whose title/heading/passage embedding inputs changed.

    Returns (changed_work_ids, curation_pending). Strictly read-only.
    """
    curation_path = lib.state / 'curation.jsonl'
    curation_hash = digest(curation_path) if _is_plain_file(curation_path) else ''
    curation_pending = bool(exact_current and exact_current.get('curation_hash') != curation_hash)
    if not candidate_works:
        return set(), curation_pending

    changed: set[str] = set()
    active_ref = _exact_generation_ref(lib, exact_current.get('generation'), exact_current)

    if curation_pending and _is_plain_file(curation_path):
        try:
            works_eff, edits = lib._effective(catalog)
        except (OSError, ValueError, TypeError, KeyError):
            works_eff, edits = None, None
        if works_eff is None or active_ref is None:
            changed.update(candidate_works)
        else:
            try:
                db_titles: dict[str, str] = {}
                db_sections: dict[str, tuple[str, str]] = {}
                if active_ref[0] == 'sharded':
                    _, gen_root, manifest = active_ref
                    for wid in candidate_works:
                        entry = manifest['works'].get(wid)
                        if entry is None:
                            continue
                        shard_path = _safe_child(gen_root, entry['shard_file'])
                        if shard_path is None or _plain_file_size(shard_path) <= 0:
                            raise OSError('Missing active shard')
                        with open_sqlite(shard_path.as_uri() + '?mode=ro', uri=True) as db:
                            row = db.execute('SELECT title FROM works WHERE id=?', (wid,)).fetchone()
                            if row is not None:
                                db_titles[wid] = row[0]
                            for srow in db.execute('SELECT id, work_id, title FROM sections WHERE work_id=?', (wid,)):
                                db_sections[srow[0]] = (srow[1], srow[2])
                else:
                    with open_sqlite(active_ref[1].as_uri() + '?mode=ro', uri=True) as db:
                        db_titles = {
                            row[0]: row[1]
                            for row in db.execute('SELECT id, title FROM works')
                            if row[0] in candidate_works
                        }
                        db_sections = {
                            row[0]: (row[1], row[2])
                            for row in db.execute('SELECT id, work_id, title FROM sections')
                        }
                for wid in candidate_works:
                    if wid in works_eff and wid in db_titles and works_eff[wid].get('title') != db_titles[wid]:
                        changed.add(wid)
                for (target_id, field), event in edits.items():
                    if field == 'title' and target_id in db_sections:
                        sec_wid, sec_title = db_sections[target_id]
                        if sec_wid in candidate_works and event.get('value') != sec_title:
                            changed.add(sec_wid)
            except (OSError, sqlite3.Error):
                changed.update(candidate_works)

    sem_exact_gen = sem_current.get('exact_generation')
    active_gen = exact_current.get('generation')
    if not isinstance(sem_exact_gen, str) or not sem_exact_gen or sem_exact_gen == active_gen:
        return changed, curation_pending

    remaining = candidate_works - changed
    if not remaining:
        return changed, curation_pending
    if active_ref is None:
        changed.update(remaining)
        return changed, curation_pending

    pub_ref = _exact_generation_ref(lib, sem_exact_gen)

    if pub_ref is not None:
        to_compare = remaining
        if pub_ref[0] == 'sharded' and active_ref[0] == 'sharded':
            pub_works = pub_ref[2]['works']
            act_works = active_ref[2]['works']
            to_compare = {
                wid
                for wid in remaining
                if pub_works.get(wid, {}).get('shard_id') != act_works.get(wid, {}).get('shard_id')
            }
        if not to_compare:
            return changed, curation_pending
        pub_summary = _work_embedding_summary(pub_ref, to_compare)
        active_summary = _work_embedding_summary(active_ref, to_compare)
        if pub_summary is not None and active_summary is not None:
            for wid in to_compare:
                if pub_summary.get(wid) != active_summary.get(wid):
                    changed.add(wid)
            return changed, curation_pending

    pub_windows_db = _safe_child(lib.state / 'semantic', sem_current.get('windows_file'))
    if pub_windows_db is not None and _plain_file_size(pub_windows_db) > 0:
        changed.update(
            _snapshot_header_mismatches(
                active_ref,
                pub_windows_db,
                remaining,
                allowed_file_ids=sem_current.get('allowed_file_ids'),
                ready_files=ready_files,
            )
        )
    else:
        from .semantic_library import is_sharded_generation

        sem_cfg = sem_current.get('config')
        if is_sharded_generation(sem_current) and isinstance(sem_cfg, dict) and sem_cfg:
            sem_works = sem_current.get('works', {})
            to_check = remaining
            if active_ref[0] == 'sharded':
                act_works = active_ref[2]['works']
                to_check = {
                    wid
                    for wid in remaining
                    if not (
                        isinstance(sem_works.get(wid), dict)
                        and sem_works[wid].get('exact_shard_id') == act_works.get(wid, {}).get('shard_id')
                        and sem_works[wid].get('exact_work_signature') == act_works.get(wid, {}).get('work_signature')
                    )
                }
            if to_check:
                sigs = _readonly_work_semantic_signatures(
                    active_ref,
                    sem_cfg,
                    to_check,
                    allowed_file_ids=sem_current.get('allowed_file_ids'),
                    ready_files=ready_files,
                )
                if sigs is None:
                    changed.update(to_check)
                else:
                    for wid in to_check:
                        entry = sem_works.get(wid)
                        prev_sig = entry.get('work_signature') if isinstance(entry, dict) else None
                        if (sigs.get(wid) or '') != (prev_sig or ''):
                            changed.add(wid)
        else:
            changed.update(remaining)
    return changed, curation_pending


def _readonly_work_semantic_signatures(
    active_ref,
    config: dict,
    work_ids: set[str],
    *,
    allowed_file_ids=None,
    ready_files: dict[str, dict] | None = None,
) -> dict[str, str] | None:
    """Compute per-work semantic input signatures read-only from ``active_ref``."""
    from . import openai_windowing
    from .semantic_library import _compute_work_semantic_signature

    if not work_ids:
        return {}
    try:
        config_hash = _canonical_hash(config)
    except (TypeError, ValueError):
        return None
    windowing_ver = 2 if config.get('window_tokenizer') == openai_windowing.TOKENIZER else 1
    allowed = set(allowed_file_ids) if isinstance(allowed_file_ids, list) else None
    result: dict[str, str] = {}

    def _extract_work(db, wid: str) -> str:
        eligible: list[tuple[str, str, int, str, str, str, list[str]]] = []
        for pid, sec_id, ordinal, title, heading, text, raw_data in db.execute(
            'SELECT p.id, p.section_id, p.ordinal, w.title, p.heading, p.text, p.data '
            'FROM passages p JOIN works w ON w.id=p.work_id '
            'WHERE p.work_id=? AND p.boilerplate=0 ORDER BY p.ordinal',
            (wid,),
        ):
            data = json.loads(raw_data)
            file_ids = data['file_ids']
            if not isinstance(file_ids, list):
                continue
            if allowed is not None and not set(file_ids).issubset(allowed):
                continue
            if ready_files is not None and any(fid not in ready_files for fid in file_ids):
                continue
            eligible.append((pid, sec_id, int(ordinal), title, heading, text, file_ids))
        if not eligible:
            return ''
        return _compute_work_semantic_signature(config_hash, windowing_ver, wid, eligible)

    try:
        if active_ref[0] == 'sharded':
            _, gen_root, manifest = active_ref
            for wid in work_ids:
                entry = manifest['works'].get(wid)
                if entry is None:
                    result[wid] = ''
                    continue
                shard_path = _safe_child(gen_root, entry['shard_file'])
                if shard_path is None or _plain_file_size(shard_path) <= 0:
                    return None
                with open_sqlite(shard_path.as_uri() + '?mode=ro', uri=True) as adb:
                    result[wid] = _extract_work(adb, wid)
        else:
            with open_sqlite(active_ref[1].as_uri() + '?mode=ro', uri=True) as adb:
                for wid in work_ids:
                    result[wid] = _extract_work(adb, wid)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return None
    return result


def _expected_build_config_readonly(sem_root: Path, resolved_engine: str, sem_current: dict) -> dict | None:
    """Resolve the exact config build_index would open without writing files or loading models."""
    if resolved_engine == 'openai':
        from . import openai_windowing

        selected = None
        if sem_current.get('engine') == 'openai':
            cfg = sem_current.get('config')
            selected = cfg if isinstance(cfg, dict) and cfg else None
            if selected is None:
                return None
        if selected is None:
            marker = sem_root / 'windowing-openai.json'
            if _is_plain_file(marker):
                selected = _safe_json_dict(marker) or None
        if selected is None and _plain_dir(sem_root / 'snapshots'):
            legacy: dict[str, dict] = {}
            try:
                for path in (sem_root / 'snapshots').iterdir():
                    if path.suffix != '.json' or not _is_plain_file(path):
                        continue
                    candidate = _safe_json_dict(path).get('config', {})
                    if (
                        isinstance(candidate, dict)
                        and candidate.get('engine') == 'openai'
                        and candidate.get('window_tokenizer') == 'intfloat/multilingual-e5-small'
                    ):
                        legacy[_canonical_hash(candidate)] = candidate
            except (OSError, TypeError, ValueError):
                return None
            if len(legacy) > 1:
                return None
            selected = next(iter(legacy.values()), None)
        if selected is None:
            selected = openai_windowing.config()
        if (
            not isinstance(selected, dict)
            or selected.get('engine') != 'openai'
            or selected.get('model') != 'text-embedding-3-large'
            or selected.get('dimensions') != 3072
            or selected.get('window_tokenizer') not in ('intfloat/multilingual-e5-small', openai_windowing.TOKENIZER)
        ):
            return None
        return selected

    if resolved_engine == 'local':
        # Never load local model weights during read-only estimation; only match when
        # the local model revision is already resolved in-process.
        provider_mod = sys.modules.get('book_library.semantic')
        revision = getattr(provider_mod, '_LOCAL_REVISION', None) if provider_mod is not None else None
        if not isinstance(revision, str) or not revision:
            return None
        return {
            'cache_version': getattr(provider_mod, 'CACHE_VERSION', 2),
            'engine': 'local',
            'model': getattr(provider_mod, 'LOCAL_MODEL', 'intfloat/multilingual-e5-small'),
            'model_revision': revision,
            'dimensions': getattr(provider_mod, 'LOCAL_DIMENSIONS', 384),
            'normalization': 'unit-l2',
            'metric': 'cos',
            'passage_prefix': 'passage: ',
            'query_prefix': 'query: ',
        }
    return None


def _matching_cached_semantic_reuse(
    lib,
    resolved_engine: str,
    exact_current: dict,
    sem_current: dict,
    target_fids: set[str],
    ready_files: dict[str, dict],
    effective_pending_bytes: int,
    curation_pending: bool,
) -> tuple[int, int, int, int, int]:
    """Return (matching_snapshot_bytes, matched_windows, total_unique_windows, total_rows, matched_vector_bytes).

    Only credits vectors whose exact text_hash keys match a verified snapshot for
    the active exact generation, exact build configuration, and target file hashes.
    Never creates SQLite -wal/-shm files or deletes retained caches.
    """
    if effective_pending_bytes > 0 or curation_pending or not target_fids:
        return 0, 0, 0, 0, 0
    active_gen = exact_current.get('generation')
    if not isinstance(active_gen, str) or not active_gen:
        return 0, 0, 0, 0, 0
    sem_root = lib.state / 'semantic'
    snapshots_dir = sem_root / 'snapshots'
    shards_dir = sem_root / 'shards'
    has_snapshots_dir = _plain_dir(snapshots_dir)
    has_shards_dir = _plain_dir(shards_dir)
    if not has_snapshots_dir and not has_shards_dir:
        return 0, 0, 0, 0, 0

    expected_cfg = _expected_build_config_readonly(sem_root, resolved_engine, sem_current)
    if expected_cfg is None:
        return 0, 0, 0, 0, 0

    matched_meta = None
    matched_snap_db = None
    if has_snapshots_dir:
        try:
            entries = sorted(snapshots_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []

        for item in entries:
            if item.suffix != '.json' or not _is_plain_file(item):
                continue
            meta = _safe_json_dict(item)
            cfg = meta.get('config')
            if not isinstance(cfg, dict) or cfg != expected_cfg:
                continue
            if meta.get('exact_generation') != active_gen:
                continue
            auth = meta.get('authorized_files')
            if not isinstance(auth, dict):
                auth = meta.get('files')
            if not isinstance(auth, dict) or set(auth.keys()) != target_fids:
                continue
            if any(
                not isinstance(auth.get(fid), dict) or auth[fid].get('sha256') != ready_files[fid].get('sha256')
                for fid in target_fids
            ):
                continue
            snap_id = meta.get('snapshot_id')
            if not isinstance(snap_id, str) or not snap_id or '/' in snap_id or '\\' in snap_id or snap_id in ('.', '..'):
                continue
            snap_db = _safe_child(snapshots_dir, f'{snap_id}.sqlite3')
            if snap_db is not None and _plain_file_size(snap_db) > 0:
                matched_meta = meta
                matched_snap_db = snap_db
                break

    from .semantic_library import _has_sqlite_sidecar, _read_ordinary_header_and_size
    from .semantic_retention import SHARD

    snap_bytes = 0
    total_rows = 0
    target_hashes: set[str] = set()
    if matched_meta is not None and matched_snap_db is not None:
        if _has_sqlite_sidecar(matched_snap_db):
            return 0, 0, 0, 0, 0
        expected_snap_windows = matched_meta.get('windows')
        if type(expected_snap_windows) is not int or expected_snap_windows < 0:
            return 0, 0, 0, 0, 0
        try:
            header, snap_bytes = _read_ordinary_header_and_size(matched_snap_db, 16)
            if header != b'SQLite format 3\x00' or snap_bytes <= 0:
                return 0, 0, 0, 0, 0
            if expected_snap_windows == 0:
                return snap_bytes, 0, 0, 0, 0
            with open_sqlite(matched_snap_db.as_uri() + '?mode=ro&immutable=1', uri=True) as sdb:
                row_count, distinct_ord, min_ord, max_ord, valid_ord = sdb.execute(
                    "SELECT count(*), count(DISTINCT ordinal), min(ordinal), max(ordinal), "
                    "sum(CASE WHEN typeof(ordinal)='integer' THEN 1 ELSE 0 END) FROM windows"
                ).fetchone()
                if (
                    row_count != expected_snap_windows
                    or distinct_ord != expected_snap_windows
                    or min_ord != 0
                    or max_ord != expected_snap_windows - 1
                    or valid_ord != expected_snap_windows
                ):
                    return 0, 0, 0, 0, 0
                total_rows = int(row_count)
                for row in sdb.execute('SELECT DISTINCT text_hash FROM windows'):
                    val = row[0]
                    if not isinstance(val, str) or not val:
                        return 0, 0, 0, 0, 0
                    target_hashes.add(val)
        except (OSError, ValueError, sqlite3.Error):
            return 0, 0, 0, 0, 0
    elif has_shards_dir:
        active_ref = _exact_generation_ref(lib, active_gen, exact_current)
        if active_ref is None:
            return 0, 0, 0, 0, 0
        target_work_ids = {
            ready_files[fid].get('work_id')
            for fid in target_fids
            if isinstance(ready_files[fid].get('work_id'), str) and ready_files[fid].get('work_id')
        }
        expected_sigs = _readonly_work_semantic_signatures(
            active_ref,
            expected_cfg,
            target_work_ids,
            allowed_file_ids=sorted(target_fids),
            ready_files=ready_files,
        )
        if not expected_sigs:
            return 0, 0, 0, 0, 0
        required_sigs = {wid: sig for wid, sig in expected_sigs.items() if sig}
        if not required_sigs:
            return 0, 0, 0, 0, 0
        try:
            expected_cfg_hash = _canonical_hash(expected_cfg)
            shard_entries = sorted(shards_dir.iterdir(), key=lambda p: p.name)
        except (OSError, TypeError, ValueError):
            return 0, 0, 0, 0, 0
        matched_shards: dict[str, tuple[int, int, set[str]]] = {}
        for item in shard_entries:
            if (
                item.suffix != '.sqlite3'
                or item.name.endswith('.pending.sqlite3')
                or not SHARD.fullmatch(item.stem)
                or not _is_plain_file(item)
                or _has_sqlite_sidecar(item)
            ):
                continue
            try:
                header, sz = _read_ordinary_header_and_size(item, 16)
                if header != b'SQLite format 3\x00' or sz <= 0:
                    continue
                with open_sqlite(item.as_uri() + '?mode=ro&immutable=1', uri=True) as sdb:
                    meta_rows = dict(sdb.execute('SELECT key, value FROM metadata').fetchall())
                    wid = meta_rows.get('work_id')
                    wsig = meta_rows.get('work_signature')
                    cfgh = meta_rows.get('config_hash')
                    raw_win_count = meta_rows.get('windows')
                    if (
                        meta_rows.get('shard_id') == item.stem
                        and cfgh == expected_cfg_hash
                        and isinstance(wid, str)
                        and wid in required_sigs
                        and wid not in matched_shards
                        and wsig == required_sigs[wid]
                        and isinstance(raw_win_count, str)
                        and raw_win_count.isdigit()
                    ):
                        expected_count = int(raw_win_count)
                        if expected_count <= 0:
                            continue
                        row_count, distinct_ord, min_ord, max_ord, valid_ord_work = sdb.execute(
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
                            continue
                        w_hashes: set[str] = set()
                        invalid_hash = False
                        for row in sdb.execute('SELECT DISTINCT text_hash FROM windows'):
                            val = row[0]
                            if not isinstance(val, str) or not val:
                                invalid_hash = True
                                break
                            w_hashes.add(val)
                        if invalid_hash or not w_hashes:
                            continue
                        matched_shards[wid] = (sz, int(row_count), w_hashes)
            except (OSError, sqlite3.Error, ValueError, TypeError):
                continue
            if len(matched_shards) == len(required_sigs):
                break
        if len(matched_shards) != len(required_sigs):
            return 0, 0, 0, 0, 0
        for sz, w_rows, w_hashes in matched_shards.values():
            snap_bytes += sz
            total_rows += w_rows
            target_hashes.update(w_hashes)
    else:
        return 0, 0, 0, 0, 0

    total_windows = len(target_hashes)
    if total_windows == 0:
        return snap_bytes, 0, 0, total_rows, 0

    try:
        cache_dir = _safe_child(sem_root / 'cache', _canonical_hash(expected_cfg))
    except (TypeError, ValueError):
        cache_dir = None
    if cache_dir is None:
        return snap_bytes, 0, total_windows, total_rows, 0
    cache_db = _safe_child(cache_dir, 'content.sqlite3')
    if cache_db is None or _plain_file_size(cache_db) == 0 or _has_sqlite_sidecar(cache_db):
        return snap_bytes, 0, total_windows, total_rows, 0

    expected_dims = expected_cfg.get('dimensions')
    if type(expected_dims) is not int or expected_dims <= 0:
        return snap_bytes, 0, total_windows, total_rows, 0

    matched_windows = 0
    matched_vector_bytes = 0
    try:
        header, cache_sz = _read_ordinary_header_and_size(cache_db, 16)
        if header != b'SQLite format 3\x00' or cache_sz <= 0:
            return snap_bytes, 0, total_windows, total_rows, 0
        with open_sqlite(cache_db.as_uri() + '?mode=ro&immutable=1', uri=True) as cdb:
            for key, vec_len in cdb.execute(
                "SELECT text_hash, length(vector) FROM vectors "
                "WHERE typeof(dimensions)='integer' AND dimensions=? "
                "AND typeof(vector)='blob' AND length(vector)=?",
                (expected_dims, expected_dims * 4),
            ):
                if key in target_hashes:
                    matched_windows += 1
                    matched_vector_bytes += int(vec_len or 0)
    except (OSError, ValueError, sqlite3.Error):
        return snap_bytes, 0, total_windows, total_rows, 0

    return snap_bytes, matched_windows, total_windows, total_rows, matched_vector_bytes


def _pilot_import_bytes(lib, resolved_engine: str, sem_current: dict) -> int:
    """Estimate cache bytes that _import_pilot would write for a valid bound unimported pilot."""
    pilot_root = lib.state / 'pilot'
    if not _plain_dir(pilot_root):
        return 0
    pilot_dir = _safe_child(pilot_root, resolved_engine)
    if pilot_dir is None or not _plain_dir(pilot_dir):
        return 0
    info = _safe_json_dict(pilot_dir / 'engine.json')
    if not info or info.get('engine') != resolved_engine:
        return 0
    fp = info.get('cache_fingerprint')
    if not isinstance(fp, str) or not fp or '/' in fp or '\\' in fp or fp in ('.', '..'):
        return 0
    sem_root = lib.state / 'semantic'
    expected_cfg = _expected_build_config_readonly(sem_root, resolved_engine, sem_current)
    if expected_cfg is not None:
        if any(info.get(k) != v for k, v in expected_cfg.items()):
            return 0
        try:
            cache_dir = _safe_child(sem_root / 'cache', _canonical_hash(expected_cfg))
        except (TypeError, ValueError):
            cache_dir = None
        if cache_dir is not None:
            cache_db = _safe_child(cache_dir, 'content.sqlite3')
            wal_path = cache_dir / 'content.sqlite3-wal'
            if cache_db is not None and _plain_file_size(cache_db) > 0 and not wal_path.exists() and not wal_path.is_symlink():
                try:
                    with open_sqlite(cache_db.as_uri() + '?mode=ro&immutable=1', uri=True) as cdb:
                        if cdb.execute('SELECT 1 FROM metadata WHERE key=?', (f'pilot:{fp}',)).fetchone():
                            return 0
                except (OSError, sqlite3.Error):
                    pass

    # Mirror _validate_manifest and _import_pilot binding checks strictly read-only.
    manifest_path = pilot_root / 'manifest.json'
    queries_path = pilot_root / 'queries.json'
    windows_path = pilot_root / 'windows.json'
    if not (_is_plain_file(manifest_path) and _is_plain_file(queries_path) and _is_plain_file(windows_path)):
        return 0
    manifest = _safe_json_dict(manifest_path)
    if manifest.get('frozen') is not True or not manifest.get('tokenizer_revision'):
        return 0
    try:
        if info.get('manifest_hash') != _canonical_hash(manifest):
            return 0
        if info.get('windows_sha256') != manifest.get('windows_sha256'):
            return 0
        queries = read_json(queries_path, None)
        if (
            manifest.get('query_count') != 24
            or not isinstance(queries, list)
            or len(queries) != 24
            or _canonical_hash(queries) != manifest.get('queries_sha256')
        ):
            return 0
        work_ids = manifest.get('work_ids')
        if not isinstance(work_ids, list) or len(work_ids) != 12 or len(set(work_ids)) != 12:
            return 0
        windows = read_json(windows_path, None)
        if (
            not isinstance(windows, list)
            or not windows
            or _canonical_hash(windows) != manifest.get('windows_sha256')
        ):
            return 0
        if {w.get('work_id') for w in windows if isinstance(w, dict)} != set(work_ids):
            return 0
        if len({w.get('id') for w in windows if isinstance(w, dict)}) != len(windows):
            return 0
    except (OSError, TypeError, ValueError):
        return 0

    builds_dir = _safe_child(pilot_dir / 'builds', fp)
    if builds_dir is None or not _plain_dir(builds_dir):
        return 0
    batch_size = 64 if resolved_engine == 'openai' else 128
    raw_bytes = 0
    try:
        for offset in range(0, len(windows), batch_size):
            part = windows[offset : offset + batch_size]
            key = _canonical_hash({'binding': fp, 'offset': offset, 'windows': part})
            batch_path = _safe_child(builds_dir, f'batch-{key}.npy')
            if batch_path is not None:
                raw_bytes += _plain_file_size(batch_path)
    except (OSError, TypeError, ValueError):
        return 0
    return math.ceil(raw_bytes * 1.15) if raw_bytes > 0 else 0


def _extraction_cache_bytes(extractions_dir: Path, record: dict | None, sha256: str | None = None) -> int:
    from .service import EXTRACT_VERSION

    if sha256 is None and isinstance(record, dict):
        cache_name = record.get('cache')
        if isinstance(cache_name, str) and cache_name:
            path = _safe_child(extractions_dir, cache_name)
            if path is not None:
                size = _plain_file_size(path)
                if size > 0:
                    return size
        sha256 = record.get('sha256')
    if isinstance(sha256, str) and sha256 and '/' not in sha256 and '\\' not in sha256 and sha256 not in ('.', '..'):
        path = _safe_child(extractions_dir, f'{sha256}-v{EXTRACT_VERSION}.json.gz')
        if path is not None:
            return _plain_file_size(path)
    return 0


def _source_size_for_sha(record: dict | None, sha256: str | None = None) -> int:
    if not isinstance(record, dict):
        return 0
    if sha256 is None or record.get('sha256') == sha256:
        raw = record.get('size')
        if type(raw) is int and raw > 0:
            return raw
    versions = record.get('versions')
    if isinstance(sha256, str) and isinstance(versions, list):
        for entry in reversed(versions):
            if isinstance(entry, dict) and entry.get('sha256') == sha256:
                raw = entry.get('size')
                if type(raw) is int and raw > 0:
                    return raw
    return 0


def _consistent_file_weights(
    ready_files: dict[str, dict],
    catalog_files: dict[str, dict],
    published_bindings: dict[str, dict] | None,
    extractions_dir: Path,
) -> tuple[dict[str, int], dict[str, int]]:
    pub_items = (
        {
            fid: binding.get('sha256') if isinstance(binding, dict) else None
            for fid, binding in published_bindings.items()
        }
        if isinstance(published_bindings, dict)
        else {}
    )
    if ready_files:
        ready_cache = {fid: _extraction_cache_bytes(extractions_dir, rec) for fid, rec in ready_files.items()}
        pub_cache = {
            fid: _extraction_cache_bytes(extractions_dir, catalog_files.get(fid), sha256=sha)
            for fid, sha in pub_items.items()
        }
        if all(v > 0 for v in ready_cache.values()) and all(v > 0 for v in pub_cache.values()):
            return ready_cache, pub_cache

        ready_src = {fid: _source_size_for_sha(rec) for fid, rec in ready_files.items()}
        pub_src = {
            fid: _source_size_for_sha(catalog_files.get(fid), sha256=sha)
            for fid, sha in pub_items.items()
        }
        if all(v > 0 for v in ready_src.values()) and all(v > 0 for v in pub_src.values()):
            return ready_src, pub_src

        if all(v > 0 for v in ready_cache.values()):
            known = [v for v in pub_cache.values() if v > 0] or list(ready_cache.values())
            mean = max(1, sum(known) // len(known))
            return ready_cache, {fid: (val if val > 0 else mean) for fid, val in pub_cache.items()}
        if all(v > 0 for v in ready_src.values()):
            known = [v for v in pub_src.values() if v > 0] or list(ready_src.values())
            mean = max(1, sum(known) // len(known))
            return ready_src, {fid: (val if val > 0 else mean) for fid, val in pub_src.items()}

    return {fid: 1 for fid in ready_files}, {fid: 1 for fid in pub_items}


def _pdf_needs_ocr_retry(lib, source: str, record: dict | None, ocr_available_cache: list[bool | None]) -> bool:
    """Return True when sync() would re-extract ``source`` to run or retry on-device OCR."""
    if not record or Path(source).suffix.lower() != '.pdf':
        return False
    pdf_info = record.get('pdf_text_layer')
    if not isinstance(pdf_info, dict) or not pdf_info.get('needs_ocr'):
        return False
    if ocr_available_cache[0] is None:
        checker = getattr(lib, '_ocr_available', None)
        ocr_available_cache[0] = bool(checker()) if callable(checker) else False
    from .service import _pdf_ocr_retryable
    return _pdf_ocr_retryable(source, pdf_info, ocr_available_cache[0])


def _scan_sources(lib, catalog: dict) -> tuple[int, int, set[str], dict[str, int], int]:
    """Return (total_source_bytes, pending_source_bytes, stale_fids, pending_by_fid, pending_unready_count) without opening books."""
    from .service import EXTRACT_VERSION

    if not _plain_dir(lib.root):
        return 0, 0, set(), {}, 0
    try:
        inventory = lib._inventory()
    except (OSError, ValueError):
        return 0, 0, set(), {}, 0
    files = catalog.get('files', {}) if isinstance(catalog, dict) else {}
    bypath = {
        f.get('path'): (fid, f)
        for fid, f in files.items()
        if isinstance(f, dict) and f.get('path')
    }
    total = 0
    pending = 0
    stale_fids: set[str] = set()
    pending_by_fid: dict[str, int] = {}
    pending_unready_count = 0
    extractions_dir = lib.state / 'extractions'
    ocr_available_cache: list[bool | None] = [None]
    for source, info in inventory.items():
        size = int(info.get('size', 0))
        total += size
        match = bypath.get(source)
        fid = match[0] if match is not None else None
        record = match[1] if match is not None else None
        same_source = bool(
            record
            and record.get('size') == info.get('size')
            and record.get('mtime_ns') == info.get('mtime_ns')
            and record.get('sha256')
        )
        cache_path = _safe_child(extractions_dir, record.get('cache') if record else None)
        cache_ok = bool(cache_path is not None and _plain_file_size(cache_path) > 0)
        ocr_retryable = _pdf_needs_ocr_retry(lib, source, record, ocr_available_cache)
        settled_needs_ocr = bool(
            same_source
            and cache_ok
            and not ocr_retryable
            and record.get('available')
            and record.get('state') == 'needs_ocr'
            and record.get('extract_version') == EXTRACT_VERSION
        )
        if fid is None or not (record and record.get('available') and (record.get('state') == 'ready' or settled_needs_ocr)):
            pending_unready_count += 1
        if not (same_source and cache_ok and not ocr_retryable and record.get('state') in ('ready', 'needs_ocr') and record.get('extract_version') == EXTRACT_VERSION):
            pending += size
            if fid is not None:
                stale_fids.add(fid)
                pending_by_fid[fid] = size
    return total, pending, stale_fids, pending_by_fid, pending_unready_count


def _scan_source_bytes(lib, catalog: dict) -> tuple[int, int]:
    """Return (total_source_bytes, pending_source_bytes) without opening books."""
    total, pending, _, _, _ = _scan_sources(lib, catalog)
    return total, pending


def _local_candidate_id_safe(engine: object) -> str | None:
    """Return validated local candidate ID for `local:<id>`, or None for non-candidate/invalid engines."""
    if not isinstance(engine, str) or not engine.startswith('local:'):
        return None
    from .local_embeddings import parse_local_candidate_engine

    try:
        return parse_local_candidate_engine(engine)
    except ValueError:
        return None


def _estimate_artifacts_with_context(
    lib,
    *,
    engine: str | None = None,
    scope: str = 'whole_library',
    allowed_file_ids=None,
    force: bool = False,
) -> tuple[dict, dict]:
    config = _safe_json_dict(lib.state / 'config.json')
    semantic_cfg = config.get('semantic', {}) if isinstance(config.get('semantic'), dict) else {}
    semantic_enabled = semantic_cfg.get('enabled') is True and semantic_cfg.get('full_build_approved') is True
    catalog = _safe_json_dict(lib.state / 'catalog.json')

    current_exact_bytes, _exact_current = _current_exact_generation_bytes(lib)
    current_index_bytes, current_snapshot_bytes, current_cache_bytes, sem_current, has_published_semantic = _current_semantic_artifact_bytes(lib)
    total_source_bytes, pending_source_bytes, stale_fids, pending_by_fid, pending_unready_count = _scan_sources(lib, catalog)

    raw_resolved_engine = engine or semantic_cfg.get('engine') or sem_current.get('engine') or 'openai'
    local_cand_id = _local_candidate_id_safe(raw_resolved_engine)
    if local_cand_id is not None:
        resolved_engine = f'local:{local_cand_id}'
    else:
        resolved_engine = raw_resolved_engine if raw_resolved_engine in _INITIAL_SEMANTIC_RATIOS else 'openai'

    metadata_bytes = (
        _plain_file_size(lib.state / 'catalog.json')
        + _plain_file_size(lib.state / 'section-identities.json')
    )

    if current_exact_bytes > 0:
        projected_exact_gen_bytes = current_exact_bytes + pending_source_bytes * EXACT_SOURCE_EXPANSION_FACTOR
        exact_peak_bytes = (
            math.ceil(projected_exact_gen_bytes * EXACT_PEAK_MULTIPLIER)
            + metadata_bytes
            + pending_source_bytes
        )
        basis_method = 'current_artifacts' if has_published_semantic else 'exact_generation_and_sources'
    elif total_source_bytes > 0:
        projected_exact_gen_bytes = total_source_bytes * EXACT_SOURCE_EXPANSION_FACTOR
        exact_peak_bytes = (
            math.ceil(projected_exact_gen_bytes * EXACT_PEAK_MULTIPLIER)
            + total_source_bytes
            + EMPTY_EXACT_SCHEMA_BYTES
        )
        basis_method = 'source_files'
    else:
        projected_exact_gen_bytes = EMPTY_EXACT_SCHEMA_BYTES
        exact_peak_bytes = EMPTY_EXACT_SCHEMA_BYTES
        basis_method = 'empty_library_schema'

    if local_cand_id is not None:
        from . import local_embeddings as le

        spec = le.get_candidate(local_cand_id)
        dim_scale = spec.dimensions / 384.0
        local_ratio = (_INITIAL_SEMANTIC_RATIOS['local']['index'] + _INITIAL_SEMANTIC_RATIOS['local']['cache']) * dim_scale
        cand_shards_bytes = 0
        cand_cache_bytes = 0
        cand_has_current = False
        local_journal_error: str | None = None
        try:
            cand_root = le._ensure_ordinary_hierarchy(lib, spec.id)
            if le._plain(cand_root, directory=True):
                cand_shards_bytes = le._dir_logical_bytes(cand_root / 'shards')
                cand_cache_bytes = le._dir_logical_bytes(cand_root / 'cache')
                cand_has_current = le._plain(cand_root / 'current.json')
                _, skipped_ops = le._read_local_ops(cand_root)
                if skipped_ops:
                    local_journal_error = (
                        f'Local semantic operations directory for "{spec.id}" contains invalid or unreadable journals.'
                    )
        except (ValueError, OSError) as exc:
            local_journal_error = str(exc)

        effective_allowed = None
        if allowed_file_ids is not None:
            catalog_files_map = catalog.get('files', {}) if isinstance(catalog.get('files'), dict) else {}
            try:
                from .semantic_library import _merge_intake_scope

                prev_manifest = le.read_local_candidate_manifest(lib, spec.id)
                prior_current = (
                    {
                        'engine': resolved_engine,
                        'files': prev_manifest.get('files', {}),
                        'authorized_files': prev_manifest.get('authorized_files', prev_manifest.get('files', {})),
                    }
                    if prev_manifest is not None
                    else {}
                )
                effective_allowed, _ = _merge_intake_scope(lib, allowed_file_ids, prior_current, resolved_engine)
            except (ValueError, OSError):
                effective_allowed = sorted(
                    fid for fid in allowed_file_ids if isinstance(fid, str) and fid in catalog_files_map
                )

        if _exact_current.get('generation') and local_journal_error is None:
            try:
                local_est = le.estimate_local_candidate_disk(
                    lib,
                    spec.id,
                    force=force,
                    allowed_file_ids=effective_allowed,
                )
                base_local_peak = int(local_est['estimated_peak_bytes'])
                local_basis_method = 'local_candidate_artifacts' if cand_has_current else 'local_candidate_estimate'
            except (ValueError, OSError) as exc:
                local_journal_error = str(exc)
                base_local_peak = max(
                    128 * 1024,
                    math.ceil(projected_exact_gen_bytes * local_ratio * SEMANTIC_INDEX_PEAK_MULTIPLIER),
                )
                local_basis_method = basis_method
            if pending_source_bytes > 0:
                pending_exact_base = pending_source_bytes * EXACT_SOURCE_EXPANSION_FACTOR
                pending_local_peak = math.ceil(pending_exact_base * local_ratio * SEMANTIC_INDEX_PEAK_MULTIPLIER)
                local_semantic_peak = base_local_peak + pending_local_peak
            else:
                local_semantic_peak = base_local_peak
        else:
            local_semantic_peak = max(
                128 * 1024,
                math.ceil(projected_exact_gen_bytes * local_ratio * SEMANTIC_INDEX_PEAK_MULTIPLIER),
            )
            local_basis_method = basis_method

        estimates = {
            'exact_peak_bytes': int(exact_peak_bytes),
            'semantic_peak_bytes': int(local_semantic_peak),
            'semantic_snapshot_peak_bytes': 0,
            'combined_peak_bytes': int(exact_peak_bytes + local_semantic_peak),
            'semantic_engine': resolved_engine,
            'semantic_enabled': semantic_enabled,
            'basis': {
                'current_exact_generation_bytes': int(current_exact_bytes),
                'current_semantic_index_bytes': int(cand_shards_bytes),
                'current_semantic_snapshot_bytes': 0,
                'current_semantic_cache_bytes': int(cand_cache_bytes),
                'pending_source_bytes': int(pending_source_bytes),
                'total_source_bytes': int(total_source_bytes),
                'metadata_bytes': int(metadata_bytes),
                'method': local_basis_method,
            },
        }
        return estimates, {
            'exact_generation': _exact_current.get('generation'),
            'semantic_journal_error': local_journal_error,
        }

    from . import block_records, exact_index

    is_legacy_unnormalized = bool(
        current_exact_bytes > 0
        and _exact_current
        and not exact_index.is_sharded_active(_exact_current)
        and _exact_current.get('block_format') != block_records.BLOCK_FORMAT
    )
    ratio_table = _LEGACY_INITIAL_SEMANTIC_RATIOS if is_legacy_unnormalized else _INITIAL_SEMANTIC_RATIOS
    ratios = ratio_table[resolved_engine]
    catalog_files = catalog.get('files', {}) if isinstance(catalog.get('files'), dict) else {}
    ready_files = {
        fid: rec
        for fid, rec in catalog_files.items()
        if isinstance(rec, dict) and rec.get('available') and rec.get('state') == 'ready'
    }
    covered_raw = sem_current.get('coverage_books')
    covered_books = covered_raw if type(covered_raw) is int and covered_raw > 0 else 0
    published_engine = sem_current.get('engine')
    engine_matches = published_engine in (None, resolved_engine)

    raw_bindings = sem_current.get('authorized_files')
    if not isinstance(raw_bindings, dict):
        raw_bindings = sem_current.get('files')
    published_bindings = raw_bindings if isinstance(raw_bindings, dict) else None

    from .ai_permissions import is_external_semantic_engine, local_only_file_ids, local_only_work_ids
    if is_external_semantic_engine(resolved_engine):
        try:
            restricted_works = local_only_work_ids(lib, catalog=catalog)
            restricted_fids = local_only_file_ids(lib, catalog=catalog, restricted_works=restricted_works)
        except (OSError, ValueError):
            restricted_works = set()
            restricted_fids = set()
    else:
        restricted_works = set()
        restricted_fids = set()

    if allowed_file_ids is not None:
        target_fids = {
            fid for fid in allowed_file_ids
            if isinstance(fid, str) and fid in ready_files and fid not in restricted_fids
        }
        if engine_matches and published_bindings is not None:
            for fid, binding in published_bindings.items():
                rec = ready_files.get(fid)
                if (
                    rec is not None
                    and fid not in restricted_fids
                    and isinstance(binding, dict)
                    and rec.get('sha256') == binding.get('sha256')
                ):
                    target_fids.add(fid)
        effective_pending_bytes = sum(pending_by_fid.get(fid, 0) for fid in target_fids)
    else:
        target_fids = {fid for fid in ready_files.keys() if fid not in restricted_fids}
        restricted_pending = sum(pending_by_fid.get(fid, 0) for fid in restricted_fids)
        effective_pending_bytes = max(0, pending_source_bytes - restricted_pending)

    target_works = {ready_files[fid].get('work_id') for fid in target_fids if ready_files[fid].get('work_id')}
    incremental_exact_base = effective_pending_bytes * EXACT_SOURCE_EXPANSION_FACTOR
    extractions_dir = lib.state / 'extractions'
    ready_w, pub_w = _consistent_file_weights(ready_files, catalog_files, published_bindings, extractions_dir)
    total_ready_weight = sum(ready_w.values())
    published_exact_bytes = _published_exact_generation_bytes(lib, sem_current) if engine_matches else 0

    hash_covered_ready_works = (
        {
            ready_files[fid].get('work_id')
            for fid in ready_files
            if fid not in stale_fids
            and isinstance(published_bindings.get(fid), dict)
            and ready_files[fid].get('sha256') == published_bindings[fid].get('sha256')
            and ready_files[fid].get('work_id')
        }
        if has_published_semantic and engine_matches and published_bindings is not None
        else set()
    )
    changed_embedding_works, curation_pending = _embedding_inputs_changed_works(
        lib, catalog, _exact_current, sem_current, hash_covered_ready_works, ready_files
    )

    from .semantic_library import _estimate_sharded_manifest_bytes, is_sharded_generation
    from .semantic_retention import _operations

    is_sharded_sem = is_sharded_generation(sem_current)
    incremental_sharded = bool(is_sharded_sem and not force)
    sem_root = lib.state / 'semantic'
    active_ops: dict | None = {}
    semantic_journal_error: str | None = None
    if sem_root.exists() or sem_root.is_symlink():
        if not _plain_dir(sem_root):
            active_ops = None
            semantic_journal_error = 'Semantic state directory could not be verified.'
        else:
            try:
                active_ops, skipped_ops = _operations(sem_root)
            except (ValueError, OSError) as exc:
                active_ops = None
                semantic_journal_error = f'Semantic operation journals could not be verified ({type(exc).__name__}).'
            else:
                if skipped_ops:
                    active_ops = None
                    semantic_journal_error = 'Semantic operation journals contain unreadable or invalid entries.'

    # Semantic builds always publish format='sharded_v1' (both generation.json and
    # current.json), including initial builds, engine switches, and legacy replacements.
    active_exact_ref = _exact_generation_ref(lib, _exact_current.get('generation'), _exact_current)
    exact_works = (
        active_exact_ref[2]['works']
        if active_exact_ref is not None and active_exact_ref[0] == 'sharded'
        else None
    )
    sharded_manifest_fids = []
    empty_manifest_fids = []
    for fid in target_fids:
        wid = ready_files[fid].get('work_id')
        if (
            exact_works is not None
            and isinstance(wid, str)
            and wid in exact_works
            and int(exact_works[wid].get('nonboilerplate_passages', 0)) == 0
        ):
            empty_manifest_fids.append(fid)
        else:
            sharded_manifest_fids.append(fid)
    extra_unready = pending_unready_count if allowed_file_ids is None else 0
    if extra_unready > 0:
        sharded_manifest_fids.extend(['file_' + '0' * 24] * extra_unready)
    single_manifest_bytes = _estimate_sharded_manifest_bytes(
        len(target_works) + extra_unready,
        sharded_manifest_fids,
        empty_manifest_fids,
        excluded_ids=(*sorted(restricted_works), *sorted(restricted_fids)),
    )
    manifest_bytes = single_manifest_bytes * 2
    empty_fid_set = set(empty_manifest_fids)

    if has_published_semantic and engine_matches:
        base_snapshot = current_snapshot_bytes if current_snapshot_bytes > 0 else math.ceil(current_index_bytes * 0.3)
        published_cache = _published_semantic_cache_bytes(lib.state / 'semantic', sem_current) or current_index_bytes

        if published_bindings is not None:
            covered_fids = {
                fid
                for fid in target_fids
                if fid not in stale_fids
                and isinstance(published_bindings.get(fid), dict)
                and ready_files[fid].get('sha256') == published_bindings[fid].get('sha256')
                and ready_files[fid].get('work_id') not in changed_embedding_works
            }
            uncovered_fids = {fid for fid in target_fids if fid not in covered_fids and fid not in stale_fids}

            total_pub_weight = sum(pub_w[fid] for fid in published_bindings if fid in pub_w)
            covered_pub_weight = sum(pub_w[fid] for fid in covered_fids if fid in pub_w)
            reused_fraction = (covered_pub_weight / total_pub_weight) if total_pub_weight > 0 else 0.0
            reused_index = math.ceil(current_index_bytes * reused_fraction)
            reused_snapshot = math.ceil(base_snapshot * reused_fraction)

            if uncovered_fids:
                uncovered_weight = sum(ready_w[fid] for fid in uncovered_fids)
                if current_exact_bytes > 0 and total_ready_weight > 0:
                    uncovered_exact_bytes = math.ceil(current_exact_bytes * (uncovered_weight / total_ready_weight))
                else:
                    uncovered_exact_bytes = (
                        sum(_source_size_for_sha(ready_files[fid]) for fid in uncovered_fids)
                        * EXACT_SOURCE_EXPANSION_FACTOR
                    )
                all_uncovered_ready = {
                    fid
                    for fid in ready_files
                    if fid not in stale_fids
                    and not (
                        isinstance(published_bindings.get(fid), dict)
                        and ready_files[fid].get('sha256') == published_bindings[fid].get('sha256')
                        and ready_files[fid].get('work_id') not in changed_embedding_works
                    )
                }
                if (
                    published_exact_bytes > 0
                    and current_exact_bytes > published_exact_bytes
                    and all_uncovered_ready.issubset(uncovered_fids)
                ):
                    uncovered_exact_bytes = max(uncovered_exact_bytes, current_exact_bytes - published_exact_bytes)

                uncovered_index = math.ceil(uncovered_exact_bytes * ratios['index'])
                uncovered_snapshot = math.ceil(uncovered_exact_bytes * ratios['snapshot'])
                uncovered_cache = math.ceil(uncovered_exact_bytes * ratios['cache'])
                if total_pub_weight > 0:
                    pub_ratio = uncovered_weight / total_pub_weight
                    uncovered_index = max(uncovered_index, math.ceil(current_index_bytes * pub_ratio))
                    uncovered_snapshot = max(uncovered_snapshot, math.ceil(base_snapshot * pub_ratio))
                    uncovered_cache = max(uncovered_cache, math.ceil(published_cache * pub_ratio))
            else:
                uncovered_index = uncovered_snapshot = uncovered_cache = 0

            pending_index = math.ceil(incremental_exact_base * ratios['index'])
            pending_snapshot = math.ceil(incremental_exact_base * ratios['snapshot'])
            pending_cache = math.ceil(incremental_exact_base * ratios['cache'])
            if effective_pending_bytes > 0:
                pub_source_bytes = sum(
                    _source_size_for_sha(
                        catalog_files.get(fid),
                        sha256=binding.get('sha256') if isinstance(binding, dict) else None,
                    )
                    for fid, binding in published_bindings.items()
                )
                if pub_source_bytes > 0:
                    pending_ratio = effective_pending_bytes / pub_source_bytes
                    pending_index = max(pending_index, math.ceil(current_index_bytes * pending_ratio))
                    pending_snapshot = max(pending_snapshot, math.ceil(base_snapshot * pending_ratio))
                    pending_cache = max(pending_cache, math.ceil(published_cache * pending_ratio))

            if incremental_sharded:
                # Determine shard reuse per work: a work reuses its existing shard in place
                # only when its entire authorized file set, embedding inputs, and on-disk shard
                # artifacts pass the same integrity/eligibility checks that build_index enforces.
                from .semantic_library import _can_reuse_semantic_shard, _expected_dimensions

                expected_dims = _expected_dimensions(sem_current)
                sem_works = sem_current.get('works', {}) if isinstance(sem_current.get('works'), dict) else {}
                stale_works = {
                    catalog_files[fid].get('work_id')
                    for fid in stale_fids
                    if isinstance(catalog_files.get(fid), dict) and catalog_files[fid].get('work_id')
                }
                target_fids_by_work: dict[str, set[str]] = {}
                for fid in target_fids:
                    wid = ready_files[fid].get('work_id')
                    if isinstance(wid, str) and wid:
                        target_fids_by_work.setdefault(wid, set()).add(fid)
                reusable_works: set[str] = set()
                if active_ops is not None:
                    for wid, w_fids in target_fids_by_work.items():
                        if wid in changed_embedding_works or wid in stale_works:
                            continue
                        w_entry = sem_works.get(wid)
                        if not isinstance(w_entry, dict):
                            continue
                        pub_w_auth = w_entry.get('authorized_work_files')
                        if not isinstance(pub_w_auth, dict):
                            pub_w_auth = {
                                fid: published_bindings[fid]
                                for fid in published_bindings
                                if isinstance(catalog_files.get(fid), dict) and catalog_files[fid].get('work_id') == wid
                            }
                        target_w_auth = {fid: {'sha256': ready_files[fid].get('sha256')} for fid in w_fids}
                        if target_w_auth == pub_w_auth and _can_reuse_semantic_shard(
                            sem_root, wid, w_entry, active_ops, expected_dims=expected_dims
                        ):
                            reusable_works.add(wid)

                rebuilt_covered_fids = {
                    fid
                    for fid in covered_fids
                    if fid not in empty_fid_set and ready_files[fid].get('work_id') not in reusable_works
                }
                if rebuilt_covered_fids:
                    rebuilt_covered_works = {
                        ready_files[fid].get('work_id')
                        for fid in rebuilt_covered_fids
                        if ready_files[fid].get('work_id')
                    }
                    rebuilt_cov_weight = sum(pub_w[fid] for fid in rebuilt_covered_fids if fid in pub_w)
                    rebuilt_cov_frac = (rebuilt_cov_weight / total_pub_weight) if total_pub_weight > 0 else 0.0
                    rebuilt_covered_index = math.ceil(current_index_bytes * rebuilt_cov_frac)
                    rebuilt_covered_snapshot = math.ceil(base_snapshot * rebuilt_cov_frac)
                    # Floor by known or measured on-disk shard sizes (with generic rebuild floor
                    # when manifest sizes are omitted and on-disk files are missing/truncated).
                    exact_shard_idx = 0
                    exact_shard_win = 0
                    rebuilt_dims = expected_dims or (3072 if resolved_engine == 'openai' else 384)
                    rebuilt_bytes_per_win_idx = int(rebuilt_dims * 4 * 1.35) + 128
                    rebuilt_bytes_per_win_map = 512
                    for wid in rebuilt_covered_works:
                        w_entry = sem_works.get(wid)
                        if not isinstance(w_entry, dict):
                            continue
                        w_windows = (
                            w_entry.get('windows')
                            if type(w_entry.get('windows')) is int and w_entry.get('windows') > 0
                            else 1
                        )
                        raw_idx = w_entry.get('index_bytes')
                        idx_p = _safe_child(sem_root, w_entry.get('index_file'))
                        measured_idx = _plain_file_size(idx_p) if idx_p is not None else 0
                        rec_idx = raw_idx if (type(raw_idx) is int and raw_idx > 0) else None
                        generic_idx = w_windows * rebuilt_bytes_per_win_idx + 4096
                        if (
                            rec_idx is not None
                            and measured_idx > 0
                            and rec_idx == measured_idx
                            and rec_idx >= w_windows * rebuilt_dims * 4
                        ):
                            exact_shard_idx += rec_idx
                        else:
                            exact_shard_idx += max(rec_idx or 0, measured_idx, generic_idx)
                        raw_win = w_entry.get('windows_bytes')
                        win_p = _safe_child(sem_root, w_entry.get('windows_file'))
                        measured_win = _plain_file_size(win_p) if win_p is not None else 0
                        rec_win = raw_win if (type(raw_win) is int and raw_win > 0) else None
                        generic_win = max(8192, w_windows * rebuilt_bytes_per_win_map + 4096)
                        if (
                            rec_win is not None
                            and measured_win > 0
                            and rec_win == measured_win
                            and rec_win >= 4096
                        ):
                            exact_shard_win += rec_win
                        else:
                            exact_shard_win += max(rec_win or 0, measured_win, generic_win)
                    rebuilt_covered_index = max(rebuilt_covered_index, exact_shard_idx)
                    rebuilt_covered_snapshot = max(rebuilt_covered_snapshot, exact_shard_win)
                else:
                    rebuilt_covered_index = rebuilt_covered_snapshot = 0

                projected_index_bytes = rebuilt_covered_index + uncovered_index + pending_index
                projected_snapshot_bytes = rebuilt_covered_snapshot + uncovered_snapshot + pending_snapshot
                covered_rebuild_fids = rebuilt_covered_fids
            else:
                projected_index_bytes = reused_index + uncovered_index + pending_index
                projected_snapshot_bytes = reused_snapshot + uncovered_snapshot + pending_snapshot
                covered_rebuild_fids = {fid for fid in covered_fids if fid not in empty_fid_set}

            # Budget vector-cache writes for covered works that will be rebuilt whenever
            # their vectors are missing from content.sqlite3 (preserving 0 credit when present).
            covered_missing_cache = 0
            if covered_rebuild_fids:
                from .semantic_library import _expected_dimensions, _missing_cached_windows_by_work

                covered_rebuild_works = {
                    ready_files[fid].get('work_id')
                    for fid in covered_rebuild_fids
                    if isinstance(ready_files[fid].get('work_id'), str) and ready_files[fid].get('work_id')
                }
                missing_by_work = _missing_cached_windows_by_work(sem_root, sem_current, covered_rebuild_works)
                missing_ready_weight = 0.0
                missing_pub_weight = 0.0
                missing_source_bytes = 0.0
                missing_verified_windows = 0
                for fid in covered_rebuild_fids:
                    wid = ready_files[fid].get('work_id')
                    missing_cnt, total_cnt = missing_by_work.get(wid, (1, 1)) if isinstance(wid, str) else (1, 1)
                    if missing_cnt <= 0:
                        continue
                    frac = (missing_cnt / total_cnt) if total_cnt > 0 else 1.0
                    missing_ready_weight += ready_w.get(fid, 0) * frac
                    missing_pub_weight += pub_w.get(fid, 0) * frac
                    missing_source_bytes += _source_size_for_sha(ready_files[fid]) * frac
                sem_works_map = sem_current.get('works') if is_sharded_sem and isinstance(sem_current.get('works'), dict) else {}
                for wid in covered_rebuild_works:
                    missing_cnt, total_cnt = missing_by_work.get(wid, (1, 1))
                    if missing_cnt > 0 and total_cnt > 1:
                        missing_verified_windows += missing_cnt
                    elif missing_cnt > 0 and total_cnt == 1:
                        # Single-window or unverifiable work: floor using manifest window count when known.
                        w_entry = sem_works_map.get(wid)
                        w_count = w_entry.get('windows') if isinstance(w_entry, dict) and type(w_entry.get('windows')) is int else 1
                        missing_verified_windows += max(1, w_count)
                if missing_ready_weight > 0 or missing_pub_weight > 0 or missing_verified_windows > 0:
                    if current_exact_bytes > 0 and total_ready_weight > 0:
                        missing_exact_bytes = math.ceil(current_exact_bytes * (missing_ready_weight / total_ready_weight))
                    else:
                        missing_exact_bytes = math.ceil(missing_source_bytes * EXACT_SOURCE_EXPANSION_FACTOR)
                    covered_missing_cache = math.ceil(missing_exact_bytes * ratios['cache'])
                    if total_pub_weight > 0 and missing_pub_weight > 0:
                        covered_missing_cache = max(
                            covered_missing_cache,
                            math.ceil(published_cache * (missing_pub_weight / total_pub_weight)),
                        )
                    dims = _expected_dimensions(sem_current) or (3072 if resolved_engine == 'openai' else 384)
                    covered_missing_cache = max(
                        covered_missing_cache,
                        missing_verified_windows * (int(dims * 4 * 1.6) + 1024),
                    )
            expansion_cache = uncovered_cache + pending_cache + covered_missing_cache
            seg_cache_growth = uncovered_snapshot + pending_snapshot
        else:
            scale = 1.0
            if covered_books > 0 and len(target_works) > covered_books:
                scale = len(target_works) / covered_books
            if published_exact_bytes > 0 and current_exact_bytes > published_exact_bytes:
                scale = max(scale, current_exact_bytes / published_exact_bytes)
            incremental_index = math.ceil(incremental_exact_base * ratios['index'])
            incremental_snapshot = math.ceil(incremental_exact_base * ratios['snapshot'])
            projected_index_bytes = math.ceil(current_index_bytes * scale) + incremental_index
            projected_snapshot_bytes = math.ceil(base_snapshot * scale) + incremental_snapshot
            expansion_cache = (
                math.ceil(published_cache * max(0.0, scale - 1.0))
                + math.ceil(incremental_exact_base * ratios['cache'])
            )
            from .semantic_library import _expected_dimensions, _missing_cached_windows_by_work

            empty_work_ids = {
                ready_files[fid].get('work_id')
                for fid in empty_fid_set
                if isinstance(ready_files[fid].get('work_id'), str)
            }
            raw_sem_work_ids = sem_current.get('work_ids')
            fallback_works = {
                wid
                for wid in (
                    *target_works,
                    *(raw_sem_work_ids if isinstance(raw_sem_work_ids, list) else ()),
                )
                if isinstance(wid, str) and wid and wid not in empty_work_ids and wid not in restricted_works
            }
            if fallback_works:
                missing_by_work = _missing_cached_windows_by_work(sem_root, sem_current, fallback_works)
                sem_works_map = (
                    sem_current.get('works', {})
                    if is_sharded_sem and isinstance(sem_current.get('works'), dict)
                    else {}
                )
                per_work_missing_windows = 0
                per_work_total_windows = 0
                verified_missing_windows = 0
                verified_total_windows = 0
                missing_fracs: list[float] = []
                has_unmanifested_unverified = False
                for wid in fallback_works:
                    missing_cnt, total_cnt = missing_by_work.get(wid, (1, 1))
                    if missing_cnt > 0:
                        missing_fracs.append((missing_cnt / total_cnt) if total_cnt > 0 else 1.0)
                    if missing_cnt > 0 and total_cnt > 1:
                        per_work_missing_windows += missing_cnt
                        per_work_total_windows += total_cnt
                        verified_missing_windows += missing_cnt
                        verified_total_windows += total_cnt
                    elif missing_cnt > 0:
                        w_entry = sem_works_map.get(wid)
                        w_count = (
                            w_entry.get('windows')
                            if isinstance(w_entry, dict)
                            and type(w_entry.get('windows')) is int
                            and w_entry.get('windows') > 0
                            else None
                        )
                        if w_count is not None:
                            per_work_missing_windows += w_count
                            per_work_total_windows += w_count
                        else:
                            has_unmanifested_unverified = True
                            per_work_missing_windows += 1
                            per_work_total_windows += 1
                    else:
                        verified_cnt = max(1, total_cnt)
                        per_work_total_windows += verified_cnt
                        verified_total_windows += verified_cnt
                if missing_fracs:
                    avg_missing_frac = sum(missing_fracs) / len(fallback_works)
                    dims = _expected_dimensions(sem_current) or (3072 if resolved_engine == 'openai' else 384)
                    known_win_total = sem_current.get('windows')
                    est_missing_windows = per_work_missing_windows
                    if has_unmanifested_unverified and type(known_win_total) is int and known_win_total > 0:
                        unaccounted = max(0, known_win_total - verified_total_windows)
                        est_missing_windows = max(
                            est_missing_windows,
                            math.ceil(known_win_total * avg_missing_frac),
                            verified_missing_windows + unaccounted,
                        )
                    denom_windows = max(
                        per_work_total_windows,
                        known_win_total if (has_unmanifested_unverified and type(known_win_total) is int and known_win_total > 0) else 0,
                        1,
                    )
                    effective_missing_frac = min(
                        1.0,
                        max(avg_missing_frac, est_missing_windows / denom_windows)
                        if has_unmanifested_unverified
                        else (est_missing_windows / denom_windows),
                    )
                    expansion_cache += max(
                        math.ceil(published_cache * effective_missing_frac),
                        math.ceil(current_exact_bytes * ratios['cache'] * effective_missing_frac),
                        est_missing_windows * (int(dims * 4 * 1.6) + 1024),
                    )
            elif _published_semantic_cache_bytes(sem_root, sem_current) == 0:
                expansion_cache += max(published_cache, math.ceil(current_exact_bytes * ratios['cache']))
            seg_cache_growth = math.ceil(base_snapshot * max(0.0, scale - 1.0)) + incremental_snapshot

        pilot_import = _pilot_import_bytes(lib, resolved_engine, sem_current)
        snapshot_db_peak = math.ceil(projected_snapshot_bytes * SEMANTIC_SNAPSHOT_PEAK_MULTIPLIER)
        if incremental_sharded:
            snap_floor = snapshot_db_peak if snapshot_db_peak > 0 else EMPTY_SEMANTIC_SNAPSHOT_BYTES
            semantic_snapshot_peak_bytes = snap_floor + seg_cache_growth + pilot_import
            if projected_index_bytes == 0 and projected_snapshot_bytes == 0 and expansion_cache == 0 and pilot_import == 0:
                semantic_peak_bytes = (
                    max(manifest_bytes, EMPTY_SEMANTIC_SNAPSHOT_BYTES)
                    if not target_works
                    else manifest_bytes
                )
            else:
                semantic_peak_bytes = (
                    math.ceil(projected_index_bytes * SEMANTIC_INDEX_PEAK_MULTIPLIER)
                    + snapshot_db_peak
                    + manifest_bytes
                    + max(expansion_cache, seg_cache_growth)
                    + pilot_import
                )
        else:
            if snapshot_db_peak == 0:
                snapshot_db_peak = EMPTY_SEMANTIC_SNAPSHOT_BYTES
            semantic_snapshot_peak_bytes = snapshot_db_peak + seg_cache_growth + pilot_import
            semantic_peak_bytes = (
                math.ceil(projected_index_bytes * SEMANTIC_INDEX_PEAK_MULTIPLIER)
                + snapshot_db_peak
                + manifest_bytes
                + max(expansion_cache, seg_cache_growth)
                + pilot_import
            )
            if projected_index_bytes == 0 and projected_snapshot_bytes == 0 and expansion_cache == 0 and pilot_import == 0:
                semantic_peak_bytes = max(semantic_peak_bytes, EMPTY_EXACT_SCHEMA_BYTES)
    else:
        if allowed_file_ids is not None or restricted_fids:
            target_weight = sum(ready_w[fid] for fid in target_fids if fid in ready_w)
            if current_exact_bytes > 0 and total_ready_weight > 0 and target_weight > 0:
                exact_base = math.ceil(current_exact_bytes * (target_weight / total_ready_weight)) + incremental_exact_base
            else:
                exact_base = incremental_exact_base
        else:
            exact_base = projected_exact_gen_bytes
        matching_snap_bytes, matched_win, total_win, total_rows, matched_vec_bytes = (
            _matching_cached_semantic_reuse(
                lib,
                resolved_engine,
                _exact_current,
                sem_current,
                target_fids,
                ready_files,
                effective_pending_bytes,
                curation_pending,
            )
            if engine_matches
            else (0, 0, 0, 0, 0)
        )
        base_cache_need = math.ceil(exact_base * ratios['cache'])
        projected_snapshot_bytes = max(math.ceil(exact_base * ratios['snapshot']), matching_snap_bytes)
        if total_win > 0 and matched_win > 0:
            uncached_ratio = max(0.0, (total_win - matched_win) / total_win)
            avg_vec_bytes = matched_vec_bytes / matched_win
            remaining_by_vectors = math.ceil((total_win - matched_win) * avg_vec_bytes * 1.15)
            projected_cache_growth = max(math.ceil(base_cache_need * uncached_ratio), remaining_by_vectors)
            seg_cache_growth = math.ceil(projected_snapshot_bytes * uncached_ratio)
            index_entries = max(total_rows, total_win)
            projected_index_bytes = max(
                math.ceil(exact_base * ratios['index']),
                math.ceil(index_entries * avg_vec_bytes * 1.05),
            )
        else:
            projected_cache_growth = base_cache_need
            seg_cache_growth = projected_snapshot_bytes
            projected_index_bytes = math.ceil(exact_base * ratios['index'])
        pilot_import = _pilot_import_bytes(lib, resolved_engine, sem_current)
        snapshot_db_peak = math.ceil(projected_snapshot_bytes * SEMANTIC_SNAPSHOT_PEAK_MULTIPLIER)
        if snapshot_db_peak == 0:
            snapshot_db_peak = EMPTY_SEMANTIC_SNAPSHOT_BYTES
        semantic_snapshot_peak_bytes = snapshot_db_peak + seg_cache_growth + pilot_import
        semantic_peak_bytes = (
            math.ceil(projected_index_bytes * SEMANTIC_INDEX_PEAK_MULTIPLIER)
            + snapshot_db_peak
            + manifest_bytes
            + max(projected_cache_growth, seg_cache_growth)
            + pilot_import
        )
        if exact_base <= EMPTY_EXACT_SCHEMA_BYTES and matching_snap_bytes == 0 and matched_win == 0 and pilot_import == 0:
            semantic_peak_bytes = max(semantic_peak_bytes, EMPTY_EXACT_SCHEMA_BYTES)

    estimates = {
        'exact_peak_bytes': int(exact_peak_bytes),
        'semantic_peak_bytes': int(semantic_peak_bytes),
        'semantic_snapshot_peak_bytes': int(semantic_snapshot_peak_bytes),
        'combined_peak_bytes': int(exact_peak_bytes + semantic_peak_bytes),
        'semantic_engine': resolved_engine,
        'semantic_enabled': semantic_enabled,
        'basis': {
            'current_exact_generation_bytes': int(current_exact_bytes),
            'current_semantic_index_bytes': int(current_index_bytes),
            'current_semantic_snapshot_bytes': int(current_snapshot_bytes),
            'current_semantic_cache_bytes': int(current_cache_bytes),
            'pending_source_bytes': int(pending_source_bytes),
            'total_source_bytes': int(total_source_bytes),
            'metadata_bytes': int(metadata_bytes),
            'method': basis_method,
        },
    }
    return estimates, {
        'exact_generation': _exact_current.get('generation'),
        'semantic_journal_error': semantic_journal_error,
    }


def _estimate_artifacts(
    lib,
    *,
    engine: str | None = None,
    scope: str = 'whole_library',
    allowed_file_ids=None,
    force: bool = False,
) -> dict:
    estimates, _ = _estimate_artifacts_with_context(
        lib, engine=engine, scope=scope, allowed_file_ids=allowed_file_ids, force=force
    )
    return estimates


def _validate_margin(margin_bytes: int | None) -> int:
    if margin_bytes is None:
        return DEFAULT_SAFETY_MARGIN_BYTES
    if type(margin_bytes) is not int or margin_bytes < 0:
        raise ValueError('Safety margin must be a nonnegative integer byte count.')
    return margin_bytes


def disk_space_report(
    lib,
    *,
    engine: str | None = None,
    scope: str = 'whole_library',
    allowed_file_ids=None,
    force: bool = False,
    margin_bytes: int | None = None,
    free_space=None,
) -> dict:
    """Read-only report of current free space, safety margin, and build peaks."""
    margin = _validate_margin(margin_bytes)
    estimates, context = _estimate_artifacts_with_context(
        lib, engine=engine, scope=scope, allowed_file_ids=allowed_file_ids, force=force
    )
    semantic_error = context.get('semantic_journal_error')
    probe_error = None
    try:
        free = free_space_bytes(lib, free_space=free_space)
    except OSError:
        free = None
        probe_error = 'Free disk space could not be read.'
    available = max(0, free - margin) if free is not None else None
    exact_peak = estimates['exact_peak_bytes']
    if semantic_error:
        estimates = {
            **estimates,
            'semantic_peak_bytes': None,
            'semantic_snapshot_peak_bytes': None,
            'combined_peak_bytes': None,
            'semantic_error': semantic_error,
        }
        semantic_peak = None
        combined_peak = None
    else:
        semantic_peak = estimates['semantic_peak_bytes']
        combined_peak = estimates['combined_peak_bytes']
    report = {
        'free_bytes': free,
        'safety_margin_bytes': margin,
        'available_for_build_bytes': available,
        'estimates': {
            **estimates,
            'exact_fits': None if available is None else exact_peak <= available,
            'semantic_fits': None if (available is None or semantic_peak is None) else semantic_peak <= available,
            'combined_fits': None if (available is None or combined_peak is None) else combined_peak <= available,
        },
        'readable': {
            'free': format_bytes(free),
            'safety_margin': format_bytes(margin),
            'available_for_build': format_bytes(available),
            'exact_peak': format_bytes(exact_peak),
            'semantic_peak': format_bytes(semantic_peak),
            'combined_peak': format_bytes(combined_peak),
        },
    }
    if probe_error:
        report['error'] = probe_error
    return report


def exact_build_needed(lib, *, rebuild: bool = False) -> bool:
    """Read-only check for whether _sync_exact would write extractions or a new generation."""
    if rebuild:
        return True
    from . import exact_index
    from .scripture_refs import SCRIPTURE_INDEX_VERSION
    from .service import EXTRACT_VERSION, INDEX_VERSION, catalog_signature
    from .structure import ANALYZER_VERSION

    current = _safe_json_dict(lib.state / 'current.json')
    if not current or not current.get('generation'):
        return True
    if not exact_index.is_sharded_active(current):
        return True
    if not exact_index.active_shards_intact(lib, current):
        return True
    if (
        current.get('index_version') != INDEX_VERSION
        or current.get('structure_version') != ANALYZER_VERSION
        or current.get('scripture_index_version') != SCRIPTURE_INDEX_VERSION
    ):
        return True
    curation_path = lib.state / 'curation.jsonl'
    curation_hash = digest(curation_path) if _is_plain_file(curation_path) else ''
    if current.get('curation_hash') != curation_hash:
        return True
    cat = copy.deepcopy(lib._catalog())
    if lib._bootstrap(cat):
        return True
    if current.get('source_signature') != catalog_signature(cat):
        return True
    inventory = lib._inventory()
    bypath = {f['path']: f for f in cat['files'].values()}
    ocr_available_cache: list[bool | None] = [None]
    for source, info in inventory.items():
        record = bypath.get(source)
        same_source = bool(
            record
            and record.get('size') == info['size']
            and record.get('mtime_ns') == info['mtime_ns']
            and record.get('sha256')
        )
        cache_path = _safe_child(lib.state / 'extractions', record.get('cache') if record else None)
        cache_present = bool(cache_path is not None and _plain_file_size(cache_path) > 0)
        ocr_retryable = _pdf_needs_ocr_retry(lib, source, record, ocr_available_cache)
        if not (same_source and cache_present and not ocr_retryable and record.get('state') in ('ready', 'needs_ocr') and record.get('extract_version') == EXTRACT_VERSION):
            return True
        if not record.get('available'):
            return True
    for record in cat['files'].values():
        if record['path'] not in inventory and record.get('available'):
            return True
    return False


def semantic_build_needed(lib, *, force: bool = False, allowed_file_ids=None, source_bindings=None) -> bool:
    """Read-only check for whether build_index would write a new semantic index."""
    if force:
        return True
    from .ai_permissions import is_external_semantic_engine, local_only_file_ids, local_only_work_ids
    from .semantic_library import (
        _approved,
        _current,
        _generation_authorized_files,
        _generation_ready,
        _generation_work_ids,
        _merge_intake_scope,
        _root,
        _valid_work_id_set,
    )

    engine, _ = _approved(lib)
    local_cand_id = _local_candidate_id_safe(engine)
    if local_cand_id is not None:
        if not lib._active().get('generation'):
            return True
        from .local_embeddings import (
            estimate_local_candidate_disk,
            local_candidate_coverage,
            read_local_candidate_manifest,
        )

        merged_ids = None
        merged_bindings = None
        if allowed_file_ids is not None or source_bindings is not None:
            prev_manifest = read_local_candidate_manifest(lib, local_cand_id)
            prior_current = (
                {
                    'engine': engine,
                    'files': prev_manifest.get('files', {}),
                    'authorized_files': prev_manifest.get('authorized_files', prev_manifest.get('files', {})),
                }
                if prev_manifest is not None
                else {}
            )
            merged_ids, merged_bindings = _merge_intake_scope(
                lib, allowed_file_ids, prior_current, engine, source_bindings
            )
        try:
            est = estimate_local_candidate_disk(
                lib,
                local_cand_id,
                force=False,
                allowed_file_ids=merged_ids,
                source_bindings=merged_bindings,
            )
            if not est.get('noop'):
                return True
            if merged_ids is None:
                cov = local_candidate_coverage(lib, local_cand_id, check_freshness=True)
                return cov.get('state') != 'ready'
            return False
        except (ValueError, OSError):
            return True
    current = _current(lib)
    merged_ids, merged_bindings = _merge_intake_scope(lib, allowed_file_ids, current, engine, source_bindings)
    try:
        if is_external_semantic_engine(engine):
            cat = lib._catalog()
            restricted_works = local_only_work_ids(lib, catalog=cat)
            restricted_files = local_only_file_ids(lib, catalog=cat, restricted_works=restricted_works)
            current_excluded = sorted(restricted_works)
        else:
            restricted_works = set()
            restricted_files = set()
            current_excluded = []
    except (OSError, ValueError):
        return True
    current_indexed_works = _generation_work_ids(current, allow_empty=not bool(current.get('windows')))
    current_excluded_valid = _valid_work_id_set(current.get('excluded_local_only_work_ids', []), allow_empty=True)
    current_excluded_files_valid = _valid_work_id_set(current.get('excluded_local_only_file_ids', []), allow_empty=True)
    current_auth_files = _generation_authorized_files(current)
    exact_gen = lib._active().get('generation')
    if (
        current.get('engine') == engine
        and exact_gen
        and current_indexed_works is not None
        and current_excluded_valid is not None
        and current_excluded_files_valid is not None
        and current_auth_files is not None
        and current.get('exact_generation') == exact_gen
        and current.get('allowed_file_ids') == merged_ids
        and sorted(current_excluded_valid) == current_excluded
        and sorted(current_excluded_files_valid) == sorted(restricted_files)
        and not (current_indexed_works & restricted_works)
        and not (current_auth_files & restricted_files)
        and (merged_ids is None or current.get('authorized_files') == merged_bindings)
    ):
        root = _root(lib)
        if _generation_ready(root, current):
            return False
    return True


def _build_label(build: str) -> str:
    return {
        'exact': 'exact index build',
        'semantic': 'semantic index build',
        'semantic_snapshot': 'semantic snapshot preparation',
        'combined': 'exact and semantic index build',
    }.get(build, f'{build} build')


def reword_refusal(
    exc: InsufficientDiskSpace,
    *,
    reassurance: str | None = None,
    prefix: str | None = None,
    **extra_details,
) -> InsufficientDiskSpace:
    """Return an InsufficientDiskSpace preserving all numbers with stage-accurate wording."""
    lead = prefix or f'Not enough free disk space to start the {_build_label(exc.build)}.'
    closing = exc.reassurance if reassurance is None else reassurance
    tail = f' {closing}' if closing else ''
    message = (
        f'{lead} '
        f'Estimated peak space needed: {format_bytes(exc.estimated_peak_bytes)}. '
        f'Current free space: {format_bytes(exc.free_bytes)}, leaving '
        f'{format_bytes(exc.available_for_build_bytes)} available after the '
        f'{format_bytes(exc.safety_margin_bytes)} safety margin. '
        f'Free at least {format_bytes(exc.shortfall_bytes)} '
        '(or run library storage compact) and try again.'
        f'{tail}'
    )
    return InsufficientDiskSpace(
        message,
        build=exc.build,
        free_bytes=exc.free_bytes,
        safety_margin_bytes=exc.safety_margin_bytes,
        available_for_build_bytes=exc.available_for_build_bytes,
        estimated_peak_bytes=exc.estimated_peak_bytes,
        shortfall_bytes=exc.shortfall_bytes,
        details={**exc.details, **extra_details},
        reassurance=closing,
    )


def check_build_space(
    lib,
    build: str,
    *,
    engine: str | None = None,
    scope: str = 'whole_library',
    allowed_file_ids=None,
    force: bool = False,
    margin_bytes: int | None = None,
    free_space=None,
) -> dict:
    """Verify projected peak fits inside free space minus the safety margin.

    Raises InsufficientDiskSpace before any build writes or paid reservations.
    """
    if build not in {'exact', 'semantic', 'semantic_snapshot', 'combined'}:
        raise ValueError(f'Unknown build kind for disk guard: {build}')
    margin = _validate_margin(margin_bytes)
    target = (lib.state / 'semantic') if build in {'semantic', 'semantic_snapshot'} else lib.state
    estimates, context = _estimate_artifacts_with_context(
        lib, engine=engine, scope=scope, allowed_file_ids=allowed_file_ids, force=force
    )
    if build in {'semantic', 'semantic_snapshot', 'combined'} and context.get('semantic_journal_error'):
        from .semantic_retention import SemanticJournalError

        raise SemanticJournalError(context['semantic_journal_error'])
    free = free_space_bytes(lib, target=target, free_space=free_space)
    peak_key = {
        'exact': 'exact_peak_bytes',
        'semantic': 'semantic_peak_bytes',
        'semantic_snapshot': 'semantic_snapshot_peak_bytes',
        'combined': 'combined_peak_bytes',
    }[build]
    peak = estimates[peak_key]
    available = max(0, free - margin)
    fits = peak <= available
    shortfall = max(0, peak + margin - free)
    details = {
        'build': build,
        'exact_generation': context.get('exact_generation'),
        'free_bytes': free,
        'safety_margin_bytes': margin,
        'available_for_build_bytes': available,
        'estimated_peak_bytes': peak,
        'shortfall_bytes': shortfall,
        'fits': fits,
        'estimates': estimates,
        'readable': {
            'free': format_bytes(free),
            'safety_margin': format_bytes(margin),
            'available_for_build': format_bytes(available),
            'estimated_peak': format_bytes(peak),
            'shortfall': format_bytes(shortfall),
        },
    }
    if not fits:
        extra_hint = ''
        if build == 'combined' and estimates['exact_peak_bytes'] <= available:
            extra_hint = ' Or run library sync --exact to update text search only.'
        reassurance = (
            'Nothing was written, and no paid requests were started.'
            if build in {'semantic', 'semantic_snapshot', 'combined'}
            else 'Nothing was written; your existing index and source books were not changed.'
        )
        message = (
            f'Not enough free disk space to start the {_build_label(build)}. '
            f'Estimated peak space needed: {format_bytes(peak)}. '
            f'Current free space: {format_bytes(free)}, leaving {format_bytes(available)} '
            f'available after the {format_bytes(margin)} safety margin. '
            f'Free at least {format_bytes(shortfall)} (or run library storage compact) and try again.'
            f'{extra_hint} {reassurance}'
        )
        raise InsufficientDiskSpace(
            message,
            build=build,
            free_bytes=free,
            safety_margin_bytes=margin,
            available_for_build_bytes=available,
            estimated_peak_bytes=peak,
            shortfall_bytes=shortfall,
            details=details,
            reassurance=reassurance,
        )
    return details


def check_sync_space(
    lib,
    *,
    rebuild: bool = False,
    semantic: bool = True,
    margin_bytes: int | None = None,
    free_space=None,
) -> dict | None:
    """Guard a Library.sync() call before either exact or semantic writes begin."""
    need_exact = exact_build_needed(lib, rebuild=rebuild)
    config = _safe_json_dict(lib.state / 'config.json')
    sem_cfg = config.get('semantic', {}) if isinstance(config.get('semantic'), dict) else {}
    sem_engine = sem_cfg.get('engine')
    sem_engine_supported = sem_engine in ('local', 'openai') or _local_candidate_id_safe(sem_engine) is not None
    sem_enabled = bool(
        semantic
        and sem_cfg.get('enabled') is True
        and sem_cfg.get('full_build_approved') is True
        and sem_engine_supported
    )
    need_semantic = False
    if sem_enabled:
        if need_exact:
            need_semantic = True
        else:
            try:
                need_semantic = semantic_build_needed(lib)
            except ValueError:
                need_semantic = False
    if need_exact and need_semantic:
        return check_build_space(
            lib,
            'combined',
            engine=sem_cfg.get('engine'),
            margin_bytes=margin_bytes,
            free_space=free_space,
        )
    if need_exact:
        return check_build_space(lib, 'exact', margin_bytes=margin_bytes, free_space=free_space)
    if need_semantic:
        return check_build_space(
            lib,
            'semantic',
            engine=sem_cfg.get('engine'),
            margin_bytes=margin_bytes,
            free_space=free_space,
        )
    return None
