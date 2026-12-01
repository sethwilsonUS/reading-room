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
import stat

from .storage import digest, read_json

DEFAULT_SAFETY_MARGIN_BYTES = 1_000_000_000  # 1 GB headroom kept free on disk
EMPTY_EXACT_SCHEMA_BYTES = 256 * 1024  # Empty SQLite schema + initial metadata floor
EXACT_PEAK_MULTIPLIER = 1.25  # New generation DB + transient journal/FTS5 rebuild overhead
EXACT_SOURCE_EXPANSION_FACTOR = 6  # Unindexed compressed EPUB/DOCX -> SQLite + FTS5 + caches
SEMANTIC_INDEX_PEAK_MULTIPLIER = 1.15  # New USearch index + save/metadata overhead
SEMANTIC_SNAPSHOT_PEAK_MULTIPLIER = 1.15  # Pending snapshot SQLite + journal overhead

# Ratios used only when no semantic generation exists yet, scaled from actual exact DB size.
_INITIAL_SEMANTIC_RATIOS = {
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
    ):
        super().__init__(message)
        self.build = build
        self.free_bytes = free_bytes
        self.safety_margin_bytes = safety_margin_bytes
        self.available_for_build_bytes = available_for_build_bytes
        self.estimated_peak_bytes = estimated_peak_bytes
        self.shortfall_bytes = shortfall_bytes
        self.details = details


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


def _current_exact_generation_bytes(lib) -> tuple[int, dict]:
    current = _safe_json_dict(lib.state / 'current.json')
    generations_dir = lib.state / 'generations'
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
        except OSError:
            pass
        if sizes:
            return max(sizes), current
    return 0, current


def _current_semantic_artifact_bytes(lib) -> tuple[int, int, int, dict]:
    sem_root = lib.state / 'semantic'
    if not _plain_dir(sem_root):
        return 0, 0, 0, {}
    current = _safe_json_dict(sem_root / 'current.json')
    index_bytes = 0
    snapshot_bytes = 0
    active_index = _safe_child(sem_root, current.get('index_file'))
    if active_index is not None:
        index_bytes = _plain_file_size(active_index)
    active_windows = _safe_child(sem_root, current.get('windows_file'))
    if active_windows is not None:
        snapshot_bytes = _plain_file_size(active_windows)
    if index_bytes == 0 and _plain_dir(sem_root / 'generations'):
        try:
            for folder in (sem_root / 'generations').iterdir():
                if _plain_dir(folder):
                    size = _plain_file_size(folder / 'index.usearch')
                    if size > index_bytes:
                        index_bytes = size
                        if not current.get('engine'):
                            gen_meta = _safe_json_dict(folder / 'generation.json')
                            if gen_meta.get('engine'):
                                current = {**current, 'engine': gen_meta['engine']}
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
    return index_bytes, snapshot_bytes, cache_bytes, current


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
    path = _safe_child(lib.state / 'generations', f'{exact_gen}.sqlite3')
    return _plain_file_size(path) if path is not None else 0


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


def _scan_sources(lib, catalog: dict) -> tuple[int, int, set[str], dict[str, int]]:
    """Return (total_source_bytes, pending_source_bytes, stale_fids, pending_by_fid) without opening books."""
    from .service import EXTRACT_VERSION

    if not _plain_dir(lib.root):
        return 0, 0, set(), {}
    try:
        inventory = lib._inventory()
    except (OSError, ValueError):
        return 0, 0, set(), {}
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
    extractions_dir = lib.state / 'extractions'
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
        if not (same_source and cache_ok and record.get('state') == 'ready' and record.get('extract_version') == EXTRACT_VERSION):
            pending += size
            if fid is not None:
                stale_fids.add(fid)
                pending_by_fid[fid] = size
    return total, pending, stale_fids, pending_by_fid


def _scan_source_bytes(lib, catalog: dict) -> tuple[int, int]:
    """Return (total_source_bytes, pending_source_bytes) without opening books."""
    total, pending, _, _ = _scan_sources(lib, catalog)
    return total, pending


def _estimate_artifacts(
    lib,
    *,
    engine: str | None = None,
    scope: str = 'whole_library',
    allowed_file_ids=None,
) -> dict:
    config = _safe_json_dict(lib.state / 'config.json')
    semantic_cfg = config.get('semantic', {}) if isinstance(config.get('semantic'), dict) else {}
    semantic_enabled = bool(semantic_cfg.get('enabled') and semantic_cfg.get('full_build_approved'))
    catalog = _safe_json_dict(lib.state / 'catalog.json')

    current_exact_bytes, _exact_current = _current_exact_generation_bytes(lib)
    current_index_bytes, current_snapshot_bytes, current_cache_bytes, sem_current = _current_semantic_artifact_bytes(lib)
    total_source_bytes, pending_source_bytes, stale_fids, pending_by_fid = _scan_sources(lib, catalog)

    resolved_engine = engine or semantic_cfg.get('engine') or sem_current.get('engine') or 'openai'
    if resolved_engine not in _INITIAL_SEMANTIC_RATIOS:
        resolved_engine = 'openai'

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
        basis_method = 'current_artifacts' if current_index_bytes > 0 else 'exact_generation_and_sources'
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

    ratios = _INITIAL_SEMANTIC_RATIOS[resolved_engine]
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

    if allowed_file_ids is not None:
        target_fids = {fid for fid in allowed_file_ids if isinstance(fid, str) and fid in ready_files}
        if engine_matches and published_bindings is not None:
            for fid, binding in published_bindings.items():
                rec = ready_files.get(fid)
                if rec is not None and isinstance(binding, dict) and rec.get('sha256') == binding.get('sha256'):
                    target_fids.add(fid)
        effective_pending_bytes = sum(pending_by_fid.get(fid, 0) for fid in target_fids)
    else:
        target_fids = set(ready_files.keys())
        effective_pending_bytes = pending_source_bytes

    target_works = {ready_files[fid].get('work_id') for fid in target_fids if ready_files[fid].get('work_id')}
    incremental_exact_base = effective_pending_bytes * EXACT_SOURCE_EXPANSION_FACTOR
    extractions_dir = lib.state / 'extractions'
    ready_w, pub_w = _consistent_file_weights(ready_files, catalog_files, published_bindings, extractions_dir)
    total_ready_weight = sum(ready_w.values())
    published_exact_bytes = _published_exact_generation_bytes(lib, sem_current) if engine_matches else 0

    if current_index_bytes > 0 and engine_matches:
        base_snapshot = current_snapshot_bytes if current_snapshot_bytes > 0 else math.ceil(current_index_bytes * 0.3)
        published_cache = _published_semantic_cache_bytes(lib.state / 'semantic', sem_current) or current_index_bytes

        if published_bindings is not None:
            covered_fids = {
                fid
                for fid in target_fids
                if fid not in stale_fids
                and isinstance(published_bindings.get(fid), dict)
                and ready_files[fid].get('sha256') == published_bindings[fid].get('sha256')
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

            projected_index_bytes = reused_index + uncovered_index + pending_index
            projected_snapshot_bytes = reused_snapshot + uncovered_snapshot + pending_snapshot
            expansion_cache = uncovered_cache + pending_cache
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

        semantic_snapshot_peak_bytes = math.ceil(projected_snapshot_bytes * SEMANTIC_SNAPSHOT_PEAK_MULTIPLIER)
        semantic_peak_bytes = (
            math.ceil(projected_index_bytes * SEMANTIC_INDEX_PEAK_MULTIPLIER)
            + semantic_snapshot_peak_bytes
            + expansion_cache
        )
        if projected_index_bytes == 0 and projected_snapshot_bytes == 0 and expansion_cache == 0:
            semantic_peak_bytes = max(semantic_peak_bytes, EMPTY_EXACT_SCHEMA_BYTES)
    else:
        if allowed_file_ids is not None:
            target_weight = sum(ready_w[fid] for fid in target_fids if fid in ready_w)
            if current_exact_bytes > 0 and total_ready_weight > 0 and target_weight > 0:
                exact_base = math.ceil(current_exact_bytes * (target_weight / total_ready_weight)) + incremental_exact_base
            else:
                exact_base = incremental_exact_base
        else:
            exact_base = projected_exact_gen_bytes
        usable_cache_bytes = current_cache_bytes if engine_matches else 0
        usable_snapshot_bytes = current_snapshot_bytes if engine_matches else 0
        projected_index_bytes = max(math.ceil(exact_base * ratios['index']), math.ceil(usable_cache_bytes * 0.75))
        projected_snapshot_bytes = max(math.ceil(exact_base * ratios['snapshot']), usable_snapshot_bytes)
        projected_cache_growth = max(0, math.ceil(exact_base * ratios['cache']) - usable_cache_bytes)
        semantic_snapshot_peak_bytes = math.ceil(projected_snapshot_bytes * SEMANTIC_SNAPSHOT_PEAK_MULTIPLIER)
        semantic_peak_bytes = (
            math.ceil(projected_index_bytes * SEMANTIC_INDEX_PEAK_MULTIPLIER)
            + semantic_snapshot_peak_bytes
            + projected_cache_growth
        )
        if exact_base <= EMPTY_EXACT_SCHEMA_BYTES and usable_snapshot_bytes == 0 and usable_cache_bytes == 0:
            semantic_peak_bytes = max(semantic_peak_bytes, EMPTY_EXACT_SCHEMA_BYTES)

    return {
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
    margin_bytes: int | None = None,
    free_space=None,
) -> dict:
    """Read-only report of current free space, safety margin, and build peaks."""
    margin = _validate_margin(margin_bytes)
    estimates = _estimate_artifacts(lib, engine=engine, scope=scope, allowed_file_ids=allowed_file_ids)
    probe_error = None
    try:
        free = free_space_bytes(lib, free_space=free_space)
    except OSError:
        free = None
        probe_error = 'Free disk space could not be read.'
    available = max(0, free - margin) if free is not None else None
    exact_peak = estimates['exact_peak_bytes']
    semantic_peak = estimates['semantic_peak_bytes']
    combined_peak = estimates['combined_peak_bytes']
    report = {
        'free_bytes': free,
        'safety_margin_bytes': margin,
        'available_for_build_bytes': available,
        'estimates': {
            **estimates,
            'exact_fits': None if available is None else exact_peak <= available,
            'semantic_fits': None if available is None else semantic_peak <= available,
            'combined_fits': None if available is None else combined_peak <= available,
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
    from .service import EXTRACT_VERSION, INDEX_VERSION, catalog_signature
    from .structure import ANALYZER_VERSION

    current = _safe_json_dict(lib.state / 'current.json')
    if not current or not current.get('generation'):
        return True
    database = current.get('database')
    active_db = _safe_child(lib.state / 'generations', database) if isinstance(database, str) and '/' not in database else None
    if active_db is None or _plain_file_size(active_db) == 0:
        return True
    if current.get('index_version') != INDEX_VERSION or current.get('structure_version') != ANALYZER_VERSION:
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
        if not (same_source and cache_present and record.get('state') == 'ready' and record.get('extract_version') == EXTRACT_VERSION):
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
    from .semantic_library import _approved, _current, _merge_intake_scope, _root, _safe_path

    engine, _ = _approved(lib)
    current = _current(lib)
    merged_ids, merged_bindings = _merge_intake_scope(lib, allowed_file_ids, current, engine, source_bindings)
    exact_gen = lib._active().get('generation')
    if (
        current.get('engine') == engine
        and exact_gen
        and current.get('exact_generation') == exact_gen
        and current.get('allowed_file_ids') == merged_ids
        and (merged_ids is None or current.get('authorized_files') == merged_bindings)
    ):
        root = _root(lib)
        try:
            if all(_safe_path(root, current.get(key)).is_file() for key in ('index_file', 'windows_file')):
                return False
        except (ValueError, OSError):
            return True
    return True


def _build_label(build: str) -> str:
    return {
        'exact': 'exact index build',
        'semantic': 'semantic index build',
        'semantic_snapshot': 'semantic snapshot preparation',
        'combined': 'exact and semantic index build',
    }.get(build, f'{build} build')


def check_build_space(
    lib,
    build: str,
    *,
    engine: str | None = None,
    scope: str = 'whole_library',
    allowed_file_ids=None,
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
    free = free_space_bytes(lib, target=target, free_space=free_space)
    estimates = _estimate_artifacts(lib, engine=engine, scope=scope, allowed_file_ids=allowed_file_ids)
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
    sem_enabled = bool(
        semantic
        and sem_cfg.get('enabled')
        and sem_cfg.get('full_build_approved')
        and sem_engine in ('local', 'openai')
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
