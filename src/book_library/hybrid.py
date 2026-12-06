"""Feature-flagged hybrid exact + semantic rank fusion with optional local reranking.

Hybrid fusion and local reranking remain off by default until a later decision
selects the library's default retrieval configuration. Enabling this feature
flag never grants paid semantic processing permission or modifies spending
limits.

Rank fusion uses pure Reciprocal Rank Fusion (RRF) over exact and semantic
ordinal ranks without raw score calibration assumptions. Match honesty is
strictly preserved: only passages that satisfied exact lexical/phrase direct
criteria carry `match_kind == 'direct'`; semantic-only and partial/vocabulary
candidates always carry `match_kind == 'connection'`, even when reranked to #1.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import errno
import json
import math
import numbers
import os
from pathlib import Path
import stat
import tempfile
import time
from typing import AbstractSet, Any, Mapping, Sequence

from . import rerank as rr
from .storage import now, writer

DEFAULT_RRF_K = 60
MIN_RRF_K = 1
MAX_RRF_K = 1000
DEFAULT_RERANK_TOP_N = 25
MIN_RERANK_TOP_N = 1
MAX_RERANK_TOP_N = 100
DEFAULT_EXACT_WEIGHT = 1.0
DEFAULT_PARTIAL_EXACT_WEIGHT = 0.35
DEFAULT_SEMANTIC_WEIGHT = 1.0
DEFAULT_VOCAB_WEIGHT = 0.25
_MAX_CONFIG_BYTES = 4 * 1024 * 1024

_UNSUPPORTED_DIR_FSYNC_ERRNOS = frozenset(
    err
    for name in ('EINVAL', 'EBADF', 'EROFS', 'EOPNOTSUPP', 'ENOTSUP')
    if (err := getattr(errno, name, None)) is not None
)


@dataclass(frozen=True)
class FusedCandidate:
    """One ranked candidate after RRF fusion and optional local reranking."""

    passage_id: str
    match_kind: str
    rrf_score: float
    exact_rank: int | None
    semantic_rank: int | None
    vocab_rank: int | None
    fused_rank: int
    sources: tuple[str, ...]
    rerank_rank: int | None = None
    rerank_score: float | None = None
    reranker: str | None = None
    semantic_engine: str | None = None
    semantic_ranks: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class FusionResult:
    """Output of hybrid rank fusion and optional on-device reranking."""

    candidates: list[FusedCandidate]
    rrf_k: int
    exact_count: int
    semantic_count: int
    vocab_count: int
    fusion_ms: float
    rerank_enabled: bool
    rerank_ms: float | None
    rerank_backend: str | None
    rerank_model: str | None
    reranked_count: int
    rerank_top_n: int
    semantic_engines: tuple[str, ...] = ()
    semantic_counts_by_engine: tuple[tuple[str, int], ...] = ()


def _is_real_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_nonneg(value: Any) -> bool:
    return isinstance(value, numbers.Real) and not isinstance(value, bool) and math.isfinite(float(value)) and float(value) >= 0.0


def validate_rrf_k(value: Any) -> int:
    if not _is_real_int(value) or not MIN_RRF_K <= int(value) <= MAX_RRF_K:
        raise ValueError(f'RRF constant k must be an integer between {MIN_RRF_K} and {MAX_RRF_K}.')
    return int(value)


def validate_rerank_top_n(value: Any) -> int:
    if not _is_real_int(value) or not MIN_RERANK_TOP_N <= int(value) <= MAX_RERANK_TOP_N:
        raise ValueError(f'Rerank candidate limit must be an integer between {MIN_RERANK_TOP_N} and {MAX_RERANK_TOP_N}.')
    return int(value)


def _fsync_dir(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
                raise
    finally:
        os.close(fd)


def _lstat_optional(path: Path, label: str) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ENOTDIR, errno.ELOOP):
            raise ValueError(f'{label} must be an ordinary path without symlinks.') from None
        raise ValueError(f'{label} could not be inspected.') from None


def _check_ordinary_dir_node(path: Path, label: str) -> os.stat_result | None:
    st = _lstat_optional(path, label)
    if st is None:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f'{label} must be an ordinary directory.')
    return st


def _validate_ordinary_dir_path(
    path: Path,
    label: str,
    *,
    root_path: Path | None = None,
) -> tuple[Path, list[Path]]:
    """Validate path and existing ancestors without following symlinks into missing trees."""
    target = Path(path)
    if root_path is not None:
        root_target = Path(root_path)
        root_probe = root_target
        while True:
            st_root = _check_ordinary_dir_node(root_probe, 'Library root directory')
            if st_root is not None:
                break
            parent = root_probe.parent
            if parent == root_probe:
                break
            root_probe = parent

    missing: list[Path] = []
    probe = target
    existing: Path | None = None
    while True:
        st = _check_ordinary_dir_node(probe, label)
        if st is not None:
            existing = probe
            break
        missing.append(probe)
        parent = probe.parent
        if parent == probe:
            break
        probe = parent

    if existing is not None:
        if root_path is not None:
            root_target = Path(root_path)
            try:
                rel = existing.relative_to(root_target)
            except ValueError:
                rel = None
            if rel is not None:
                cur = root_target
                _check_ordinary_dir_node(cur, 'Library root directory')
                for part in rel.parts:
                    cur = cur / part
                    _check_ordinary_dir_node(cur, label)
        elif existing.parent != existing and len(existing.parent.parts) > 2:
            _check_ordinary_dir_node(existing.parent, label)

    missing.reverse()
    return target, missing


def _mkdir_ordinary_chain(path: Path, label: str, *, root_path: Path | None = None) -> Path:
    target, missing = _validate_ordinary_dir_path(path, label, root_path=root_path)
    for part in missing:
        try:
            part.mkdir(parents=False, exist_ok=False)
        except FileExistsError:
            st = _check_ordinary_dir_node(part, label)
            if st is None:
                raise ValueError(f'{label} could not be created.') from None
            continue
        except OSError:
            raise ValueError(f'{label} could not be created.') from None
        _fsync_dir(part.parent)
        _fsync_dir(part)
    _check_ordinary_dir_node(target, label)
    return target


def _check_ordinary_dir(path: Path, label: str) -> Path:
    _validate_ordinary_dir_path(Path(path), label)
    return Path(path)


def _check_ordinary_file(path: Path, label: str) -> Path:
    st = _lstat_optional(path, label)
    if st is None:
        return path
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f'{label} must be an ordinary file.')
    return path


def _reject_non_finite_json_constant(token: str) -> Any:
    raise ValueError(f'Library configuration contains non-finite JSON constant "{token}".')


def _atomic_json_strict(path: Path, data: Any, *, max_bytes: int | None = None) -> None:
    payload = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8', errors='strict')
    limit = _MAX_CONFIG_BYTES if max_bytes is None else max_bytes
    if len(payload) > limit:
        raise ValueError('Library configuration exceeds maximum supported size.')
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        try:
            stream = os.fdopen(fd, 'wb')
        except Exception:
            os.close(fd)
            raise
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def _read_config_strict(state: Path, *, root_path: Path | None = None) -> dict[str, Any]:
    state_dir, missing = _validate_ordinary_dir_path(Path(state), 'Library state directory', root_path=root_path)
    if missing:
        return {}
    path = state_dir / 'config.json'
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO, errno.EISDIR, errno.ENOTDIR):
            raise ValueError('Library configuration must be an ordinary file.') from None
        raise ValueError('Library configuration could not be read.') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Library configuration must be an ordinary file.')
        if st.st_size > _MAX_CONFIG_BYTES:
            raise ValueError('Library configuration exceeds maximum supported size.')
        stream = os.fdopen(fd, 'rb')
    except Exception:
        os.close(fd)
        raise
    chunks: list[bytes] = []
    total = 0
    try:
        with stream:
            while True:
                chunk = stream.read(65_536)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_CONFIG_BYTES:
                    raise ValueError('Library configuration exceeds maximum supported size.')
                chunks.append(chunk)
    except OSError:
        raise ValueError('Library configuration could not be read.') from None
    try:
        raw_text = b''.join(chunks).decode('utf-8', errors='strict')
    except UnicodeDecodeError:
        raise ValueError('Library configuration must contain valid UTF-8 text.') from None
    try:
        parsed = json.loads(raw_text, parse_constant=_reject_non_finite_json_constant)
    except RecursionError:
        raise ValueError('Library configuration exceeds maximum JSON nesting depth.') from None
    if not isinstance(parsed, dict):
        raise ValueError('Library configuration must be a JSON object.')
    from .ai_policy import validate_json_depth
    validate_json_depth(parsed, 'Library configuration')
    return parsed


def _parse_hybrid_settings(config: dict[str, Any]) -> dict[str, Any]:
    if 'hybrid_search' not in config:
        return {
            'enabled': False,
            'rerank': False,
            'reranker': rr.DEFAULT_RERANKER,
            'reranker_model': None,
            'rrf_k': DEFAULT_RRF_K,
            'rerank_top_n': DEFAULT_RERANK_TOP_N,
            'updated_at': None,
        }
    saved = config['hybrid_search']
    if not isinstance(saved, dict):
        raise ValueError('Hybrid search settings must be a JSON object.')
    enabled = saved.get('enabled', False)
    rerank_flag = saved.get('rerank', False)
    if type(enabled) is not bool:
        raise ValueError('Hybrid search enabled setting must be true or false.')
    if type(rerank_flag) is not bool:
        raise ValueError('Local rerank enabled setting must be true or false.')
    if not enabled and rerank_flag:
        raise ValueError('Local reranking cannot be enabled while hybrid search is disabled.')
    reranker_name = rr._validate_reranker_name(saved.get('reranker', rr.DEFAULT_RERANKER))
    model = saved.get('reranker_model')
    if model is not None:
        model = rr._validate_model_name(model)
    updated_at = saved.get('updated_at')
    if updated_at is not None:
        if not isinstance(updated_at, str):
            raise ValueError('Hybrid search updated_at timestamp must be a string or null.')
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in updated_at):
            raise ValueError('Hybrid search updated_at timestamp cannot contain control characters.')
        try:
            updated_at.encode('utf-8', errors='strict')
        except UnicodeEncodeError:
            raise ValueError('Hybrid search updated_at timestamp contains invalid UTF-8 characters.') from None
    return {
        'enabled': enabled,
        'rerank': rerank_flag,
        'reranker': reranker_name,
        'reranker_model': model,
        'rrf_k': validate_rrf_k(saved.get('rrf_k', DEFAULT_RRF_K)),
        'rerank_top_n': validate_rerank_top_n(saved.get('rerank_top_n', DEFAULT_RERANK_TOP_N)),
        'updated_at': updated_at,
    }


def hybrid_settings(state: Path, *, root_path: Path | None = None) -> dict[str, Any]:
    """Read per-library hybrid fusion and local reranker settings (off by default)."""
    return _parse_hybrid_settings(_read_config_strict(Path(state), root_path=root_path))


def hybrid_status(lib) -> dict[str, Any]:
    """Read-only summary of hybrid fusion feature flag and available local rerankers."""
    root_path = Path(lib.root) if getattr(lib, 'root', None) is not None else None
    settings = _parse_hybrid_settings(_read_config_strict(Path(lib.state), root_path=root_path))
    return {
        **settings,
        'default_enabled': False,
        'available_rerankers': rr.list_rerankers(),
    }


def _build_updated_hybrid_settings(
    current: dict[str, Any],
    *,
    enabled: bool | None,
    rerank: bool | None,
    reranker: str | None,
    reranker_model: str | None,
    validated_model: str | None,
    clear_reranker_model: bool,
    validated_k: int | None,
    validated_top_n: int | None,
) -> dict[str, Any]:
    next_reranker = current['reranker'] if reranker is None else reranker
    if clear_reranker_model:
        next_model = None
    elif reranker_model is not None:
        next_model = validated_model
    elif reranker is not None and reranker != current['reranker']:
        next_model = None
    else:
        next_model = current['reranker_model']
    next_enabled = current['enabled'] if enabled is None else enabled
    next_rerank = (
        False if (enabled is False and rerank is None)
        else (current['rerank'] if rerank is None else rerank)
    )
    if not next_enabled and next_rerank:
        raise ValueError('Enable hybrid search before enabling local reranking.')
    return {
        'enabled': next_enabled,
        'rerank': next_rerank,
        'reranker': next_reranker,
        'reranker_model': next_model,
        'rrf_k': current['rrf_k'] if validated_k is None else validated_k,
        'rerank_top_n': current['rerank_top_n'] if validated_top_n is None else validated_top_n,
        'updated_at': now(),
    }


def configure_hybrid(
    lib,
    *,
    enabled: bool | None = None,
    rerank: bool | None = None,
    reranker: str | None = None,
    reranker_model: str | None = None,
    clear_reranker_model: bool = False,
    rrf_k: int | None = None,
    rerank_top_n: int | None = None,
) -> dict[str, Any]:
    """Update the local hybrid fusion & reranking feature flag without touching paid consent."""
    if enabled is not None and type(enabled) is not bool:
        raise ValueError('Hybrid search enabled flag must be true or false.')
    if rerank is not None and type(rerank) is not bool:
        raise ValueError('Local rerank flag must be true or false.')
    if enabled is False and rerank is True:
        raise ValueError('Enable hybrid search before enabling local reranking.')
    if reranker is not None:
        known = {item['name'] for item in rr.list_rerankers()}
        if not isinstance(reranker, str) or reranker not in known:
            raise ValueError(f'Unknown local reranker "{reranker}". Available: {", ".join(sorted(known))}.')
    validated_model: str | None = None
    if reranker_model is not None:
        if clear_reranker_model:
            raise ValueError('Do not combine reranker_model with clear_reranker_model.')
        validated_model = rr._validate_model_name(reranker_model) if reranker_model != '' else None
    validated_k = validate_rrf_k(rrf_k) if rrf_k is not None else None
    validated_top_n = validate_rerank_top_n(rerank_top_n) if rerank_top_n is not None else None

    root_path = Path(lib.root) if getattr(lib, 'root', None) is not None else None
    state_dir, missing = _validate_ordinary_dir_path(Path(lib.state), 'Library state directory', root_path=root_path)
    # Preflight validation before creating .library/ or writer.lock so rejected calls leave zero side effects.
    preflight_config = _read_config_strict(state_dir, root_path=root_path)
    preflight_current = _parse_hybrid_settings(preflight_config)
    _build_updated_hybrid_settings(
        preflight_current,
        enabled=enabled,
        rerank=rerank,
        reranker=reranker,
        reranker_model=reranker_model,
        validated_model=validated_model,
        clear_reranker_model=clear_reranker_model,
        validated_k=validated_k,
        validated_top_n=validated_top_n,
    )
    if not missing:
        _check_ordinary_file(state_dir / 'config.json', 'Library configuration')
        _check_ordinary_file(state_dir / 'writer.lock', 'Library writer lock')

    state_dir = _mkdir_ordinary_chain(state_dir, 'Library state directory', root_path=root_path)
    _check_ordinary_file(state_dir / 'writer.lock', 'Library writer lock')

    with writer(state_dir):
        config = _read_config_strict(state_dir, root_path=root_path)
        current = _parse_hybrid_settings(config)
        updated = _build_updated_hybrid_settings(
            current,
            enabled=enabled,
            rerank=rerank,
            reranker=reranker,
            reranker_model=reranker_model,
            validated_model=validated_model,
            clear_reranker_model=clear_reranker_model,
            validated_k=validated_k,
            validated_top_n=validated_top_n,
        )
        config['hybrid_search'] = updated
        config_path = _check_ordinary_file(state_dir / 'config.json', 'Library configuration')
        _atomic_json_strict(config_path, config)
        _fsync_dir(state_dir)
    return hybrid_status(lib)


def _rank_map(ids: Sequence[str]) -> dict[str, int]:
    ranks: dict[str, int] = {}
    pos = 1
    for pid in ids:
        if pid not in ranks:
            ranks[pid] = pos
            pos += 1
    return ranks


def merge_semantic_rankings(
    semantic_lists: Mapping[str, Sequence[str]],
    *,
    rrf_k: int = DEFAULT_RRF_K,
) -> list[dict[str, Any]]:
    """Merge ranked passage lists from multiple semantic engines purely by ordinal rank (RRF).

    Never compares or calibrates raw cosine distances across embedding models or dimensions.
    Each engine's hits receive independent 1-based ordinal ranks (1, 2, 3, ...), and tie-breaking
    is symmetric and deterministic by best engine rank and passage ID.
    """
    k = validate_rrf_k(rrf_k)
    per_engine: dict[str, dict[str, int]] = {}
    all_ids: list[str] = []
    seen_ids: set[str] = set()
    for engine_name, ids in semantic_lists.items():
        if not isinstance(engine_name, str) or not engine_name.strip():
            raise ValueError('Semantic engine names must be non-empty strings.')
        ranks = _rank_map(ids)
        per_engine[engine_name] = ranks
        for pid in ranks:
            if pid not in seen_ids:
                seen_ids.add(pid)
                all_ids.append(pid)

    rows: list[tuple[tuple[float, int, str], dict[str, Any]]] = []
    for pid in all_ids:
        eng_hits = [(eng, ranks[pid]) for eng, ranks in per_engine.items() if pid in ranks]
        score = sum(1.0 / (k + r) for _, r in eng_hits)
        best_engine, best_rank = min(eng_hits, key=lambda pair: (pair[1], pair[0]))
        rows.append((
            (-round(score, 12), best_rank, pid),
            {
                'passage_id': pid,
                'rrf_score': round(score, 6),
                'semantic_engine': best_engine,
                'semantic_rank': best_rank,
                'engine_ranks': dict(sorted(eng_hits)),
            },
        ))
    rows.sort(key=lambda item: item[0])
    return [info for _, info in rows]


def reciprocal_rank_fusion(
    exact_ids: Sequence[str],
    semantic_ids: Sequence[str] = (),
    *,
    direct_ids: AbstractSet[str],
    vocab_ids: Sequence[str] = (),
    semantic_lists: Mapping[str, Sequence[str]] | None = None,
    rrf_k: int = DEFAULT_RRF_K,
    exact_weight: float = DEFAULT_EXACT_WEIGHT,
    partial_exact_weight: float = DEFAULT_PARTIAL_EXACT_WEIGHT,
    semantic_weight: float = DEFAULT_SEMANTIC_WEIGHT,
    vocab_weight: float = DEFAULT_VOCAB_WEIGHT,
) -> tuple[list[FusedCandidate], float]:
    """Merge exact and semantic candidate lists purely by rank using Reciprocal Rank Fusion.

    Raw engine scores (FTS5 BM25 floats, cosine distances) are never calibrated
    or compared across engines. When `semantic_lists` maps multiple semantic
    engines (e.g. `openai` and `local:<candidate_id>`) to their ranked passage
    IDs, each engine contributes `semantic_weight / (k + rank)` using its own
    1-based ordinal rank without comparing raw vector distances across models.
    Direct exact matches receive full `exact_weight` while partial OR-matched
    exact hits receive `partial_exact_weight` so a single stray word overlap
    does not overpower strong semantic consensus. Every candidate keeps an honest
    `match_kind`: `'direct'` only when it is present in both `exact_ids` and
    `direct_ids`, and `'connection'` for semantic-only, partial-exact, or
    vocabulary leads.
    """
    k = validate_rrf_k(rrf_k)
    if semantic_lists is not None and len(semantic_ids) > 0:
        raise ValueError('Provide either semantic_ids or semantic_lists, not both.')
    if not (
        _is_finite_nonneg(exact_weight)
        and _is_finite_nonneg(partial_exact_weight)
        and _is_finite_nonneg(semantic_weight)
        and _is_finite_nonneg(vocab_weight)
    ):
        raise ValueError('Fusion weights must be finite nonnegative numbers.')
    w_exact = float(exact_weight)
    w_partial = float(partial_exact_weight)
    w_semantic = float(semantic_weight)
    w_vocab = float(vocab_weight)

    started = time.perf_counter()
    exact_ranks = _rank_map(exact_ids)
    vocab_ranks = _rank_map(vocab_ids)

    per_engine_ranks: dict[str, dict[str, int]] = {}
    semantic_ordered_ids: list[str] = []
    if semantic_lists is not None:
        for engine_name, ids in semantic_lists.items():
            if not isinstance(engine_name, str) or not engine_name.strip():
                raise ValueError('Semantic engine names must be non-empty strings.')
            ranks = _rank_map(ids)
            per_engine_ranks[engine_name] = ranks
            semantic_ordered_ids.extend(ranks)
    else:
        single_ranks = _rank_map(semantic_ids)
        semantic_ordered_ids.extend(single_ranks)

    all_ids: list[str] = list(dict.fromkeys([*exact_ranks, *semantic_ordered_ids, *vocab_ranks]))
    rows: list[tuple[tuple[float, int, int, int, str], dict[str, Any]]] = []
    inf_rank = len(all_ids) + 1

    for pid in all_ids:
        e_rank = exact_ranks.get(pid)
        v_rank = vocab_ranks.get(pid)
        sem_engine: str | None = None
        sem_ranks_tuple: tuple[tuple[str, int], ...] = ()
        if semantic_lists is not None:
            eng_hits = [(eng, ranks[pid]) for eng, ranks in per_engine_ranks.items() if pid in ranks]
            if eng_hits:
                sem_engine, s_rank = min(eng_hits, key=lambda pair: (pair[1], pair[0]))
                sem_ranks_tuple = tuple(sorted(eng_hits))
            else:
                s_rank = None
        else:
            s_rank = single_ranks.get(pid)

        # Match honesty: a semantic-only or vocabulary-only hit can NEVER become 'direct'.
        is_direct = (e_rank is not None) and (pid in direct_ids)
        match_kind = 'direct' if is_direct else 'connection'

        score = 0.0
        if e_rank is not None:
            score += (w_exact if is_direct else w_partial) / (k + e_rank)
        if semantic_lists is not None:
            for _, r in sem_ranks_tuple:
                score += w_semantic / (k + r)
        elif s_rank is not None:
            score += w_semantic / (k + s_rank)
        if v_rank is not None and e_rank is None:
            score += w_vocab / (k + v_rank)

        sources: list[str] = []
        if is_direct:
            sources.append('exact')
        elif e_rank is not None:
            sources.append('exact_partial')
        if s_rank is not None:
            sources.append('semantic')
        if v_rank is not None and not is_direct:
            sources.append('vocabulary')

        primary_ranks = [r for r in (e_rank, s_rank) if r is not None]
        best_primary = min(primary_ranks) if primary_ranks else (v_rank if v_rank is not None else inf_rank)
        sort_key = (
            -round(score, 12),
            best_primary,
            e_rank if e_rank is not None else inf_rank,
            s_rank if s_rank is not None else inf_rank,
            pid,
        )
        rows.append((
            sort_key,
            {
                'passage_id': pid,
                'match_kind': match_kind,
                'rrf_score': round(score, 6),
                'exact_rank': e_rank,
                'semantic_rank': s_rank,
                'vocab_rank': v_rank,
                'sources': tuple(sources),
                'semantic_engine': sem_engine,
                'semantic_ranks': sem_ranks_tuple,
            },
        ))

    rows.sort(key=lambda item: item[0])
    fused = [
        FusedCandidate(
            passage_id=info['passage_id'],
            match_kind=info['match_kind'],
            rrf_score=info['rrf_score'],
            exact_rank=info['exact_rank'],
            semantic_rank=info['semantic_rank'],
            vocab_rank=info['vocab_rank'],
            fused_rank=rank,
            sources=info['sources'],
            semantic_engine=info['semantic_engine'],
            semantic_ranks=info['semantic_ranks'],
        )
        for rank, (_, info) in enumerate(rows, start=1)
    ]
    elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
    return fused, round(elapsed_ms, 3)


def fuse_and_rerank(
    query: str,
    exact_ids: Sequence[str],
    semantic_ids: Sequence[str] = (),
    *,
    direct_ids: AbstractSet[str],
    candidate_lookup: Mapping[str, Mapping[str, Any]],
    vocab_ids: Sequence[str] = (),
    semantic_lists: Mapping[str, Sequence[str]] | None = None,
    rrf_k: int = DEFAULT_RRF_K,
    rerank: bool = False,
    reranker: str | rr.LocalReranker | None = None,
    reranker_model: str | None = None,
    rerank_top_n: int = DEFAULT_RERANK_TOP_N,
    exact_weight: float = DEFAULT_EXACT_WEIGHT,
    partial_exact_weight: float = DEFAULT_PARTIAL_EXACT_WEIGHT,
    semantic_weight: float = DEFAULT_SEMANTIC_WEIGHT,
    vocab_weight: float = DEFAULT_VOCAB_WEIGHT,
) -> FusionResult:
    """Run rank-based RRF fusion and optionally rerank the top fused candidates locally."""
    top_n = validate_rerank_top_n(rerank_top_n)
    exact_unique = _rank_map(exact_ids)
    vocab_unique = _rank_map(vocab_ids)
    if semantic_lists is not None:
        per_engine_maps = {eng: _rank_map(ids) for eng, ids in semantic_lists.items()}
        per_engine_counts = tuple((eng, len(ranks)) for eng, ranks in per_engine_maps.items())
        semantic_unique_count = len({pid for ranks in per_engine_maps.values() for pid in ranks})
        semantic_engines = tuple(semantic_lists.keys())
    else:
        per_engine_counts = ()
        semantic_unique_count = len(_rank_map(semantic_ids))
        semantic_engines = ()

    fused, fusion_ms = reciprocal_rank_fusion(
        exact_ids,
        semantic_ids,
        direct_ids=direct_ids,
        vocab_ids=vocab_ids,
        semantic_lists=semantic_lists,
        rrf_k=rrf_k,
        exact_weight=exact_weight,
        partial_exact_weight=partial_exact_weight,
        semantic_weight=semantic_weight,
        vocab_weight=vocab_weight,
    )

    if not rerank:
        return FusionResult(
            candidates=fused,
            rrf_k=validate_rrf_k(rrf_k),
            exact_count=len(exact_unique),
            semantic_count=semantic_unique_count,
            vocab_count=len(vocab_unique),
            fusion_ms=fusion_ms,
            rerank_enabled=False,
            rerank_ms=None,
            rerank_backend=None,
            rerank_model=None,
            reranked_count=0,
            rerank_top_n=top_n,
            semantic_engines=semantic_engines,
            semantic_counts_by_engine=per_engine_counts,
        )

    # Validate/resolve reranker even when candidate pool is empty so bad names fail fast.
    backend = rr.get_reranker(reranker, model=reranker_model)
    head = fused[:top_n]
    tail = fused[top_n:]
    if not head:
        return FusionResult(
            candidates=[],
            rrf_k=validate_rrf_k(rrf_k),
            exact_count=len(exact_unique),
            semantic_count=semantic_unique_count,
            vocab_count=len(vocab_unique),
            fusion_ms=fusion_ms,
            rerank_enabled=True,
            rerank_ms=0.0,
            rerank_backend=str(backend.name),
            rerank_model=str(backend.model),
            reranked_count=0,
            rerank_top_n=top_n,
            semantic_engines=semantic_engines,
            semantic_counts_by_engine=per_engine_counts,
        )

    head_by_id = {cand.passage_id: cand for cand in head}
    rerank_inputs: list[rr.RerankCandidate] = []
    for cand in head:
        payload = candidate_lookup.get(cand.passage_id, {})
        rerank_inputs.append(
            rr.RerankCandidate(
                passage_id=cand.passage_id,
                text=str(payload.get('rerank_text') or payload.get('text') or ''),
                heading=str(payload.get('heading') or ''),
                title=str(payload.get('title') or ''),
                attribution=str(payload.get('attribution') or ''),
                match_kind=cand.match_kind,
                exact_rank=cand.exact_rank,
                semantic_rank=cand.semantic_rank,
                fused_rank=cand.fused_rank,
            )
        )

    rerank_res = rr.rerank_candidates(query, rerank_inputs, reranker=backend)
    reranked_head = [
        replace(
            head_by_id[hit.passage_id],
            rerank_rank=hit.rank,
            rerank_score=hit.score,
            reranker=rerank_res.backend,
        )
        for hit in rerank_res.hits
    ]

    return FusionResult(
        candidates=[*reranked_head, *tail],
        rrf_k=validate_rrf_k(rrf_k),
        exact_count=len(exact_unique),
        semantic_count=semantic_unique_count,
        vocab_count=len(vocab_unique),
        fusion_ms=fusion_ms,
        rerank_enabled=True,
        rerank_ms=rerank_res.latency_ms,
        rerank_backend=rerank_res.backend,
        rerank_model=rerank_res.model,
        reranked_count=rerank_res.candidates_scored,
        rerank_top_n=top_n,
        semantic_engines=semantic_engines,
        semantic_counts_by_engine=per_engine_counts,
    )


def provenance_dict(candidate: FusedCandidate, *, rrf_k: int) -> dict[str, Any]:
    """Serialize rank-fusion and local-reranker provenance for one search hit."""
    out: dict[str, Any] = {
        'method': 'rrf',
        'rrf_k': rrf_k,
        'rrf_score': candidate.rrf_score,
        'exact_rank': candidate.exact_rank,
        'semantic_rank': candidate.semantic_rank,
        'vocab_rank': candidate.vocab_rank,
        'fused_rank': candidate.fused_rank,
        'sources': list(candidate.sources),
        'rerank_rank': candidate.rerank_rank,
        'rerank_score': candidate.rerank_score,
        'reranker': candidate.reranker,
    }
    if candidate.semantic_engine is not None:
        out['semantic_engine'] = candidate.semantic_engine
    if len(candidate.semantic_ranks) > 1:
        out['semantic_ranks'] = dict(candidate.semantic_ranks)
    return out
