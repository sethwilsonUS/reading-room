"""Inspect local storage and maintain only recognized, disposable derived state."""
from __future__ import annotations

from contextlib import nullcontext
import sqlite3
import stat

from .storage import writer


def _usage(path):
    """Count ordinary files without following links or opening book content."""
    result = {'files': 0, 'logical_bytes': 0, 'allocated_bytes': 0,
              'skipped_paths': []}
    seen = set()

    def visit(item):
        try:
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode):
                result['skipped_paths'].append(str(item))
            elif stat.S_ISDIR(info.st_mode):
                for child in item.iterdir():
                    visit(child)
            elif stat.S_ISREG(info.st_mode):
                identity = (info.st_dev, info.st_ino)
                if identity not in seen:
                    seen.add(identity)
                    result['files'] += 1
                    result['logical_bytes'] += info.st_size
                    result['allocated_bytes'] += info.st_blocks * 512
            else:
                result['skipped_paths'].append(str(item))
        except OSError:
            result['skipped_paths'].append(str(item))

    if path.exists() or path.is_symlink():
        visit(path)
    return result


def maintain_exact_generations(lib):
    """Best-effort post-sync exact generation and shard pruning; caller holds library writer."""
    from .exact_index import prune_exact_locked
    try:
        return prune_exact_locked(lib, apply=True)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        return {'applied': False, 'deferred': f'Exact generation maintenance could not safely complete ({type(exc).__name__}).'}


def _exact_plan(lib, *, apply=False):
    from .exact_index import plan_exact_retention, prune_exact_locked
    root = lib.state / 'generations'
    if not root.exists() and not root.is_symlink():
        return {'applied': False, 'state': 'not_initialized', 'reclaimable_bytes': 0}
    try:
        return prune_exact_locked(lib, apply=True) if apply else {**plan_exact_retention(lib), 'applied': False}
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        return {'applied': False, 'deferred': f'Exact generation maintenance could not safely complete ({type(exc).__name__}).'}


def maintain_structure_caches(lib):
    """Best-effort post-sync maintenance; caller already holds library writer."""
    from .structure_cache import maintain_structure_cache
    try:
        return maintain_structure_cache(lib, apply=True)
    except (OSError, ValueError, sqlite3.Error) as exc:
        # Index publication remains successful; explicit storage inspection
        # reports maintenance trouble without exposing any source contents.
        return {'applied': False, 'deferred': f'Structure cache maintenance failed ({type(exc).__name__}).'}


def _semantic_plan(lib, *, apply=False):
    from .semantic_library import estimate_update_disk
    from .semantic_retention import _plan, prune_locked
    root = lib.state / 'semantic'
    if not root.exists() and not root.is_symlink():
        return {'applied': False, 'state': 'not_initialized', 'reclaimable_bytes': 0}
    try:
        result = prune_locked(lib, apply=True) if apply else {**_plan(lib), 'applied': False}
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        return {'applied': False, 'deferred': f'Semantic maintenance could not safely complete ({type(exc).__name__}).'}
    try:
        disk_est = estimate_update_disk(lib)
        result['estimated_peak_disk_bytes'] = disk_est['estimated_peak_disk_bytes']
        result['disk_estimate'] = disk_est
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        result['disk_estimate_deferred'] = f'Semantic peak disk estimate unavailable ({type(exc).__name__}).'
    return result


def _check_state(lib):
    if lib.state.is_symlink() or lib.state.exists() and not lib.state.is_dir():
        raise ValueError('Storage maintenance requires an ordinary .library directory.')
    semantic = lib.state / 'semantic'
    if semantic.is_symlink() or semantic.exists() and not semantic.is_dir():
        raise ValueError('Storage maintenance requires an ordinary semantic directory.')
    local_candidates = semantic / 'local-candidates'
    if local_candidates.is_symlink() or local_candidates.exists() and not local_candidates.is_dir():
        raise ValueError('Storage maintenance requires an ordinary local-candidates directory.')


def _local_candidates_plan(lib, *, apply=False):
    from .local_embeddings import compact_local_candidates, local_candidates_storage_report
    try:
        maintenance = compact_local_candidates(lib, apply=apply)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        maintenance = {'applied': False, 'deferred': f'Local candidate maintenance could not safely complete ({type(exc).__name__}).'}
    try:
        report = local_candidates_storage_report(lib)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        report = {'initialized': False, 'total_bytes': 0, 'candidates': [],
                  'report_error': f'Local candidate storage inspection deferred ({type(exc).__name__}).'}
    return {**report, 'retention': maintenance}


def storage(lib, *, compact=False):
    """A report is read-only; compaction uses publication locks, never providers.

    Reports are a point-in-time estimate: another process may publish while
    they are being read. Compaction always plans again after taking the locks.
    """
    from .structure_cache import maintain_structure_cache
    _check_state(lib)
    if compact and lib.state.exists():
        semantic = lib.state / 'semantic'
        local_candidates_dir = semantic / 'local-candidates'
        # Match semantic publication's lock order, including the reader check
        # inside prune_locked. Do not create a semantic store for exact users.
        semantic_locked = semantic.exists()
        local_candidates_present = local_candidates_dir.exists()
        with writer(semantic) if semantic_locked else nullcontext():
            with writer(lib.state):
                _check_state(lib)
                exact_result = _exact_plan(lib, apply=True)
                structure = maintain_structure_caches(lib)
                # A first build may create semantic/ while we wait for the
                # library writer. Never prune that builder's journaled files
                # unless we actually acquired its writer before this one.
                semantic_result = _semantic_plan(lib, apply=semantic_locked)
                if not semantic_locked and semantic.exists():
                    semantic_result['deferred'] = 'Semantic storage was initialized concurrently; retry compaction.'
        # Compact local candidates outside writer(lib.state) to preserve the global
        # lock hierarchy (cand_root -> lib.state) and prevent lock inversion.
        local_candidates_result = _local_candidates_plan(lib, apply=local_candidates_present)
        if not local_candidates_present and local_candidates_dir.exists() and not local_candidates_dir.is_symlink():
            if 'deferred' not in local_candidates_result['retention']:
                local_candidates_result['retention']['deferred'] = 'Local candidate storage was initialized concurrently; retry compaction.'
    else:
        exact_result = _exact_plan(lib)
        try:
            structure = maintain_structure_cache(lib)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            structure = {'applied': False, 'deferred': f'Structure cache inspection could not safely complete ({type(exc).__name__}).'}
        semantic_result = _semantic_plan(lib)
        local_candidates_result = _local_candidates_plan(lib, apply=False)

    from .disk_guard import disk_space_report
    parts = ('generations', 'structure-analysis', 'extractions', 'ocr', 'semantic/generations',
             'semantic/shards', 'semantic/snapshots', 'semantic/cache', 'semantic/queries',
             'semantic/local-candidates', 'pilot', 'work-records')
    return {'root': str(lib.root), 'state': str(lib.state),
            'mode': 'compact' if compact else 'report',
            'usage': _usage(lib.state),
            'disk': disk_space_report(lib),
            'components': {name: _usage(lib.state / name) for name in parts},
            'exact': exact_result,
            'structure': structure, 'semantic': semantic_result,
            'local_candidates': local_candidates_result,
            'note': 'Usage is a point-in-time measurement. Paid caches, original books, and durable records are preserved. No indexing or paid requests are performed.'}
