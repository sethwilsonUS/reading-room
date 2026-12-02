"""Modern on-device local embedding candidates, per-work sharded indexes, and measurement plumbing.

All local candidate indexes live in `.library/semantic/local-candidates/<candidate_id>/`,
strictly isolated from the paid OpenAI embedding cache (`.library/semantic/cache/`),
active full-library semantic pointer (`.library/semantic/current.json`), and frozen
pilot (`.library/pilot/`).

Design guarantees:
- Pinned revisions only: every candidate records a 40-hex commit SHA, licence,
  dimensions, max sequence length, and `trust_remote_code=False`.
- Zero silent downloads: indexing and querying strictly pass `local_files_only=True`.
  Downloading model weights requires an explicit `download_candidate_model(..., confirm_download=True)`
  call (CLI `--confirm-download`).
- Zero off-device text transfer: all local encoders enforce `local_only=True` and
  never send passages or queries over the network.
- Disk guard before writes: builds estimate peak disk usage from actual library
  content and reusable per-work shards and refuse before creating directories or
  writing bytes if free space minus the safety margin is insufficient.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import resource
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import tracemalloc
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

import numpy as np

from . import openai_windowing
from . import semantic as provider
from .storage import atomic_json, now, open_sqlite, read_json, stable, uid, writer

# Reuse Ticket 03's shared disk_guard contract whenever present (after rebase onto main),
# with an API-identical fallback when running on branches stacked before Ticket 03 merges.
try:  # pragma: no cover - exercised when disk_guard is present on main
    from .disk_guard import (
        DEFAULT_SAFETY_MARGIN_BYTES,
        InsufficientDiskSpace,
        format_bytes,
        free_space_bytes,
    )
except ImportError:
    DEFAULT_SAFETY_MARGIN_BYTES = 1_000_000_000  # 1 GB headroom kept free on disk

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
            details: dict[str, Any],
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
        candidate = Path(path)
        while candidate.is_symlink() or not candidate.exists():
            parent = candidate.parent
            if parent == candidate:
                break
            candidate = parent
        return candidate

    def free_space_bytes(lib, target: Path | None = None, *, free_space=None) -> int:
        provider_fn = free_space if free_space is not None else getattr(lib, '_free_space', None)
        probe = _probe_path(target if target is not None else lib.state)
        raw = provider_fn(probe) if provider_fn is not None else int(shutil.disk_usage(probe).free)
        if type(raw) is not int or raw < 0:
            raise ValueError('Free-space provider must return a nonnegative integer byte count.')
        return raw


REGISTRY_PATH = Path(__file__).resolve().parent / 'local_embedding_candidates.json'
LOCAL_GENERATION_FORMAT = 'sharded_v1'
LOCAL_SCHEMA_VERSION = 1
LOCAL_CACHE_VERSION = 1

_CANDIDATE_ID_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
_MODEL_SEGMENT_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$')
_REVISION_RE = re.compile(r'^[0-9a-f]{40,64}$')
_GEN_ID_RE = re.compile(r'^lsem_[0-9a-f]{20}$')
_SHARD_ID_RE = re.compile(r'^locshard_[0-9a-f]{24}$')
_MAX_QUERY_LENGTH = 1500
_MIN_SHARD_OVERHEAD_BYTES = 64 * 1024
_SHARD_PEAK_MULTIPLIER = 1.20
_DOWNLOAD_PEAK_MULTIPLIER = 1.25

_SHARD_WINDOW_SCHEMA = '''
PRAGMA page_size=2048;
PRAGMA journal_mode=DELETE;
PRAGMA synchronous=FULL;
CREATE TABLE windows(
    ordinal INTEGER PRIMARY KEY,
    id TEXT UNIQUE NOT NULL,
    work_id TEXT NOT NULL,
    passage_id TEXT NOT NULL,
    section_id TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    char_start INTEGER NOT NULL,
    char_end INTEGER NOT NULL
);
CREATE INDEX window_hash ON windows(text_hash);
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
'''


class LocalModelNotDownloadedError(ValueError):
    """Raised when a pinned local model snapshot is not cached locally and cannot download silently."""


class LocalModelDependencyError(ValueError):
    """Raised when optional local-embedding ML packages are not installed."""


@dataclass(frozen=True)
class LocalCandidateSpec:
    """Validated provenance and runtime parameters for one open local embedding model."""

    id: str
    model_id: str
    revision: str
    license: str
    dimensions: int
    mrl_dimensions: tuple[int, ...]
    max_seq_length: int
    window_max_tokens: int
    window_overlap_tokens: int
    architecture: str
    model_type: str
    pooling: str
    parameters: int
    weight_format: str
    weight_dtype: str
    weight_bytes: int
    estimated_model_memory_bytes: int
    query_prefix: str = ''
    passage_prefix: str = ''
    normalization: str = 'unit-l2'
    metric: str = 'cos'
    trust_remote_code: bool = False
    gated: bool = False
    backend: str = 'sentence-transformers'
    optional_extra: str | None = 'local-embeddings'
    languages: str = ''
    model_card_url: str = ''
    notes: str = ''
    local_only: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'model_id': self.model_id,
            'revision': self.revision,
            'license': self.license,
            'dimensions': self.dimensions,
            'mrl_dimensions': list(self.mrl_dimensions),
            'max_seq_length': self.max_seq_length,
            'window_max_tokens': self.window_max_tokens,
            'window_overlap_tokens': self.window_overlap_tokens,
            'architecture': self.architecture,
            'model_type': self.model_type,
            'pooling': self.pooling,
            'parameters': self.parameters,
            'weight_format': self.weight_format,
            'weight_dtype': self.weight_dtype,
            'weight_bytes': self.weight_bytes,
            'estimated_model_memory_bytes': self.estimated_model_memory_bytes,
            'query_prefix': self.query_prefix,
            'passage_prefix': self.passage_prefix,
            'normalization': self.normalization,
            'metric': self.metric,
            'trust_remote_code': self.trust_remote_code,
            'gated': self.gated,
            'backend': self.backend,
            'optional_extra': self.optional_extra,
            'languages': self.languages,
            'model_card_url': self.model_card_url,
            'notes': self.notes,
            'local_only': True,
        }


@runtime_checkable
class LocalEmbeddingEncoder(Protocol):
    """Protocol implemented by strictly on-device local embedding encoders."""

    candidate_id: str
    model_id: str
    revision: str
    dimensions: int
    max_seq_length: int
    local_only: bool
    device: str

    def encode_passages(self, texts: Sequence[str], *, batch_size: int = 32) -> np.ndarray:
        """Encode passage windows into finite unit-L2 float32 vectors (N, dimensions)."""

    def encode_queries(self, queries: Sequence[str]) -> np.ndarray:
        """Encode search queries into finite unit-L2 float32 vectors (N, dimensions)."""


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _validate_candidate_id(candidate_id: Any) -> str:
    if not isinstance(candidate_id, str) or not _CANDIDATE_ID_RE.fullmatch(candidate_id):
        raise ValueError(
            'Local embedding candidate ID must use lowercase letters, digits, dots, hyphens, or underscores.'
        )
    if '..' in candidate_id or candidate_id.startswith('.'):
        raise ValueError('Local embedding candidate ID must not contain path traversal segments.')
    return candidate_id


def _validate_model_id(model_id: Any) -> str:
    if not isinstance(model_id, str):
        raise ValueError('Local embedding model_id must be a string.')
    cleaned = model_id.strip()
    if not cleaned or len(cleaned) > 200 or '\\' in cleaned or cleaned.startswith('/') or cleaned.endswith('/') or '//' in cleaned:
        raise ValueError('Local embedding model_id must be a "model" or "org/model" identifier, not a path.')
    segments = cleaned.split('/')
    if not 1 <= len(segments) <= 2:
        raise ValueError('Local embedding model_id must use "model" or "org/model" format.')
    for seg in segments:
        if seg in ('.', '..') or seg.startswith('.') or '..' in seg or not _MODEL_SEGMENT_RE.fullmatch(seg):
            raise ValueError('Local embedding model_id contains invalid characters.')
    return cleaned


def _validate_revision(revision: Any) -> str:
    if not isinstance(revision, str) or not _REVISION_RE.fullmatch(revision):
        raise ValueError('Local embedding candidate revision must be a pinned 40–64 hex commit hash.')
    return revision


def _validate_margin(margin_bytes: int | None) -> int:
    if margin_bytes is None:
        return DEFAULT_SAFETY_MARGIN_BYTES
    if not _is_strict_int(margin_bytes) or margin_bytes < 0:
        raise ValueError('Disk safety margin must be a nonnegative integer byte count.')
    return margin_bytes


def _validate_spec(spec: LocalCandidateSpec) -> LocalCandidateSpec:
    _validate_candidate_id(spec.id)
    _validate_model_id(spec.model_id)
    _validate_revision(spec.revision)
    if not isinstance(spec.license, str) or not spec.license.strip():
        raise ValueError('Local embedding candidate requires a non-empty licence.')
    if not _is_strict_int(spec.dimensions) or not 1 <= spec.dimensions <= 8192:
        raise ValueError('Local embedding candidate dimensions must be an integer between 1 and 8192.')
    if not _is_strict_int(spec.max_seq_length) or spec.max_seq_length < 64:
        raise ValueError('Local embedding candidate max_seq_length must be at least 64.')
    if not _is_strict_int(spec.window_max_tokens) or not 64 <= spec.window_max_tokens <= spec.max_seq_length:
        raise ValueError('Local embedding candidate window_max_tokens must be in [64, max_seq_length].')
    if not _is_strict_int(spec.window_overlap_tokens) or not 0 <= spec.window_overlap_tokens < spec.window_max_tokens:
        raise ValueError('Local embedding candidate window_overlap_tokens must be in [0, window_max_tokens).')
    if spec.trust_remote_code is not False:
        raise ValueError('Local embedding candidates must enforce trust_remote_code=False.')
    if spec.local_only is not True:
        raise ValueError('Local embedding candidates must be strictly local_only=True.')
    if not _is_strict_int(spec.weight_bytes) or spec.weight_bytes < 0:
        raise ValueError('Local embedding candidate weight_bytes must be a nonnegative integer.')
    if not _is_strict_int(spec.estimated_model_memory_bytes) or spec.estimated_model_memory_bytes < 0:
        raise ValueError('Local embedding candidate estimated_model_memory_bytes must be a nonnegative integer.')
    if not _is_strict_int(spec.parameters) or spec.parameters < 0:
        raise ValueError('Local embedding candidate parameters must be a nonnegative integer.')
    for dim in spec.mrl_dimensions:
        if not _is_strict_int(dim) or not 1 <= dim <= spec.dimensions:
            raise ValueError('Local embedding MRL dimensions must be integers in [1, dimensions].')
    if not isinstance(spec.query_prefix, str) or not isinstance(spec.passage_prefix, str):
        raise ValueError('Local embedding query_prefix and passage_prefix must be strings.')
    return spec


def _spec_from_raw(raw: dict[str, Any]) -> LocalCandidateSpec:
    if not isinstance(raw, dict):
        raise ValueError('Candidate registry entry must be a JSON object.')
    mrl_raw = raw.get('mrl_dimensions') or [raw.get('dimensions')]
    if not isinstance(mrl_raw, list):
        raise ValueError('Candidate mrl_dimensions must be a list of integers.')
    spec = LocalCandidateSpec(
        id=raw.get('id', ''),
        model_id=raw.get('model_id', ''),
        revision=raw.get('revision', ''),
        license=raw.get('license', ''),
        dimensions=raw.get('dimensions', 0),
        mrl_dimensions=tuple(mrl_raw),
        max_seq_length=raw.get('max_seq_length', 0),
        window_max_tokens=raw.get('window_max_tokens', 0),
        window_overlap_tokens=raw.get('window_overlap_tokens', 0),
        architecture=str(raw.get('architecture') or ''),
        model_type=str(raw.get('model_type') or ''),
        pooling=str(raw.get('pooling') or ''),
        parameters=raw.get('parameters', 0),
        weight_format=str(raw.get('weight_format') or ''),
        weight_dtype=str(raw.get('weight_dtype') or ''),
        weight_bytes=raw.get('weight_bytes', 0),
        estimated_model_memory_bytes=raw.get('estimated_model_memory_bytes', 0),
        query_prefix=raw.get('query_prefix', ''),
        passage_prefix=raw.get('passage_prefix', ''),
        normalization=str(raw.get('normalization') or 'unit-l2'),
        metric=str(raw.get('metric') or 'cos'),
        trust_remote_code=raw.get('trust_remote_code', False),
        gated=bool(raw.get('gated', False)),
        backend=str(raw.get('backend') or 'sentence-transformers'),
        optional_extra=raw.get('optional_extra', 'local-embeddings'),
        languages=str(raw.get('languages') or ''),
        model_card_url=str(raw.get('model_card_url') or ''),
        notes=str(raw.get('notes') or ''),
        local_only=True,
    )
    return _validate_spec(spec)


def _load_builtin_registry() -> tuple[dict[str, Any], dict[str, LocalCandidateSpec]]:
    raw = json.loads(REGISTRY_PATH.read_text(encoding='utf-8'))
    if not isinstance(raw, dict) or not isinstance(raw.get('candidates'), list) or not raw['candidates']:
        raise ValueError('Built-in local embedding candidate registry is malformed.')
    specs: dict[str, LocalCandidateSpec] = {}
    for entry in raw['candidates']:
        spec = _spec_from_raw(entry)
        if spec.id in specs:
            raise ValueError(f'Duplicate local embedding candidate "{spec.id}" in registry.')
        specs[spec.id] = spec
    meta = {
        'schema_version': int(raw.get('schema_version', 1)),
        'verified_at': str(raw.get('verified_at') or ''),
        'target_hardware': str(raw.get('target_hardware') or ''),
    }
    return meta, specs


_REGISTRY_LOCK = threading.Lock()
_REGISTRY_META, _BUILTIN_CANDIDATES = _load_builtin_registry()
_REGISTERED_CANDIDATES: dict[str, LocalCandidateSpec] = dict(_BUILTIN_CANDIDATES)
_ENCODER_OVERRIDES: dict[str, LocalEmbeddingEncoder | Callable[[LocalCandidateSpec], LocalEmbeddingEncoder]] = {}
_ST_MODEL_CACHE: dict[tuple[str, str, str | None, str | None], Any] = {}


def candidate_registry() -> dict[str, Any]:
    """Return the full machine-readable candidate registry with metadata."""
    with _REGISTRY_LOCK:
        items = [spec.to_dict() for spec in _REGISTERED_CANDIDATES.values()]
    return {
        **_REGISTRY_META,
        'candidates': items,
    }


def get_candidate(candidate_id: str) -> LocalCandidateSpec:
    """Resolve one registered local embedding candidate by ID."""
    validated = _validate_candidate_id(candidate_id)
    with _REGISTRY_LOCK:
        spec = _REGISTERED_CANDIDATES.get(validated)
    if spec is None:
        with _REGISTRY_LOCK:
            available = ', '.join(sorted(_REGISTERED_CANDIDATES))
        raise ValueError(f'Unknown local embedding candidate "{validated}". Available: {available}.')
    return spec


def register_candidate(spec: LocalCandidateSpec, *, replace: bool = False) -> None:
    """Register a custom local embedding candidate (primarily for tests or future models)."""
    if not isinstance(spec, LocalCandidateSpec):
        raise ValueError('Expected a LocalCandidateSpec instance.')
    validated = _validate_spec(spec)
    with _REGISTRY_LOCK:
        if validated.id in _REGISTERED_CANDIDATES and not replace:
            raise ValueError(f'Local embedding candidate "{validated.id}" is already registered.')
        _REGISTERED_CANDIDATES[validated.id] = validated


def unregister_candidate(candidate_id: str) -> None:
    """Remove a non-builtin registered local embedding candidate."""
    if candidate_id in _BUILTIN_CANDIDATES:
        raise ValueError(f'Built-in local embedding candidate "{candidate_id}" cannot be unregistered.')
    with _REGISTRY_LOCK:
        _REGISTERED_CANDIDATES.pop(candidate_id, None)
        _ENCODER_OVERRIDES.pop(candidate_id, None)


def register_encoder(
    candidate_id: str,
    encoder: LocalEmbeddingEncoder | Callable[[LocalCandidateSpec], LocalEmbeddingEncoder],
    *,
    replace: bool = False,
) -> None:
    """Register a strictly local encoder instance or factory for one candidate ID."""
    spec = get_candidate(candidate_id)
    if not callable(encoder):
        _validate_encoder_for_spec(encoder, spec)
    with _REGISTRY_LOCK:
        if spec.id in _ENCODER_OVERRIDES and not replace:
            raise ValueError(f'Local encoder override for "{spec.id}" is already registered.')
        _ENCODER_OVERRIDES[spec.id] = encoder


def unregister_encoder(candidate_id: str) -> None:
    """Remove a runtime encoder override for a candidate ID."""
    with _REGISTRY_LOCK:
        _ENCODER_OVERRIDES.pop(candidate_id, None)


@contextlib.contextmanager
def use_local_encoder(
    candidate_id: str,
    encoder: LocalEmbeddingEncoder | Callable[[LocalCandidateSpec], LocalEmbeddingEncoder],
):
    """Temporarily bind a local encoder for one candidate ID, restoring prior state on exit."""
    spec = get_candidate(candidate_id)
    if not callable(encoder):
        _validate_encoder_for_spec(encoder, spec)
    with _REGISTRY_LOCK:
        had_prev = spec.id in _ENCODER_OVERRIDES
        prev = _ENCODER_OVERRIDES.get(spec.id)
        _ENCODER_OVERRIDES[spec.id] = encoder
    try:
        yield
    finally:
        with _REGISTRY_LOCK:
            if had_prev and prev is not None:
                _ENCODER_OVERRIDES[spec.id] = prev
            else:
                _ENCODER_OVERRIDES.pop(spec.id, None)


def clear_encoder_cache() -> None:
    """Clear cached neural model instances (primarily for tests)."""
    with _REGISTRY_LOCK:
        _ST_MODEL_CACHE.clear()


def candidate_config(spec: LocalCandidateSpec) -> dict[str, Any]:
    """Canonical content-addressable configuration dict for one local candidate."""
    return {
        'cache_version': LOCAL_CACHE_VERSION,
        'engine': 'local_candidate',
        'candidate_id': spec.id,
        'model': spec.model_id,
        'model_revision': spec.revision,
        'license': spec.license,
        'dimensions': spec.dimensions,
        'normalization': spec.normalization,
        'metric': spec.metric,
        'passage_prefix': spec.passage_prefix,
        'query_prefix': spec.query_prefix,
        'window_max_tokens': spec.window_max_tokens,
        'window_overlap_tokens': spec.window_overlap_tokens,
        'max_seq_length': spec.max_seq_length,
        'trust_remote_code': False,
    }


def _package_available(package_name: str | None) -> bool:
    if not package_name:
        return True
    try:
        return importlib.util.find_spec(package_name) is not None
    except (ImportError, ValueError):
        return False


def dependencies_available(spec: LocalCandidateSpec) -> bool:
    """Check without importing heavy packages whether optional ML dependencies exist."""
    if spec.backend == 'sentence-transformers':
        return _package_available('sentence_transformers') and _package_available('huggingface_hub')
    return True


def _resolve_cached_snapshot(spec: LocalCandidateSpec, *, cache_dir: str | Path | None = None) -> Path | None:
    """Check strictly offline whether the pinned revision snapshot already exists locally."""
    if not _package_available('huggingface_hub'):
        return None
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        return None
    kwargs: dict[str, Any] = {
        'repo_id': spec.model_id,
        'revision': spec.revision,
        'local_files_only': True,
    }
    if cache_dir is not None:
        kwargs['cache_dir'] = str(cache_dir)
    try:
        resolved = snapshot_download(**kwargs)
    except Exception:
        return None
    path = Path(resolved)
    return path if path.is_dir() else None


def is_candidate_downloaded(candidate_id: str, *, cache_dir: str | Path | None = None) -> bool:
    """Strictly offline check whether the pinned snapshot for candidate_id is already cached."""
    spec = get_candidate(candidate_id)
    return _resolve_cached_snapshot(spec, cache_dir=cache_dir) is not None


def _default_hf_cache_dir() -> Path:
    env_hub = os.environ.get('HF_HUB_CACHE')
    if env_hub:
        return Path(env_hub).expanduser()
    env_home = os.environ.get('HF_HOME')
    if env_home:
        return Path(env_home).expanduser() / 'hub'
    return Path.home() / '.cache' / 'huggingface' / 'hub'


def download_candidate_model(
    candidate_id: str,
    *,
    confirm_download: bool = False,
    cache_dir: str | Path | None = None,
    free_space=None,
    margin_bytes: int | None = None,
) -> dict[str, Any]:
    """Explicit user-confirmed download of one pinned local embedding model snapshot.

    Never reads `.library`, never reads books, never touches paid budgets, and
    refuses unless `confirm_download is True`. Pins strictly to `spec.revision`.
    """
    spec = get_candidate(candidate_id)
    if confirm_download is not True:
        raise ValueError(
            f'Downloading "{spec.model_id}" (revision {spec.revision[:12]}) requires explicit user confirmation '
            f'(pass confirm_download=True or `--confirm-download`). Nothing was downloaded.'
        )
    if not _package_available('huggingface_hub'):
        raise LocalModelDependencyError(
            f'Downloading local embedding candidate "{spec.id}" requires optional package "huggingface-hub" '
            '(Python <3.15). Install with `pip install -e ".[local-embeddings]"`.'
        )
    margin = _validate_margin(margin_bytes)
    target_cache = Path(cache_dir).expanduser() if cache_dir is not None else _default_hf_cache_dir()
    if target_cache.is_symlink() or (target_cache.exists() and not _plain(target_cache, directory=True)):
        raise ValueError('Model cache directory must be an ordinary directory, not a file or symbolic link.')
    # Check free space before contacting Hugging Face Hub.
    estimated_peak = int(math.ceil(spec.weight_bytes * _DOWNLOAD_PEAK_MULTIPLIER))
    probe = target_cache
    while probe.is_symlink() or not probe.exists():
        if probe.parent == probe:
            break
        probe = probe.parent
    raw_free = free_space(probe) if free_space is not None else int(shutil.disk_usage(probe).free)
    if type(raw_free) is not int or raw_free < 0:
        raise ValueError('Free-space provider must return a nonnegative integer byte count.')
    available = max(0, raw_free - margin)
    if estimated_peak > available:
        shortfall = max(0, estimated_peak + margin - raw_free)
        details = {
            'build': f'local_model_download:{spec.id}',
            'candidate_id': spec.id,
            'model_id': spec.model_id,
            'revision': spec.revision,
            'free_bytes': raw_free,
            'safety_margin_bytes': margin,
            'available_for_build_bytes': available,
            'estimated_peak_bytes': estimated_peak,
            'shortfall_bytes': shortfall,
            'fits': False,
        }
        raise InsufficientDiskSpace(
            f'Not enough free disk space to download local model "{spec.model_id}" ({spec.id}). '
            f'Estimated space needed: {format_bytes(estimated_peak)}. '
            f'Current free space: {format_bytes(raw_free)}, leaving {format_bytes(available)} '
            f'available after the {format_bytes(margin)} safety margin. '
            f'Free at least {format_bytes(shortfall)} and try again. Nothing was downloaded.',
            build=f'local_model_download:{spec.id}',
            free_bytes=raw_free,
            safety_margin_bytes=margin,
            available_for_build_bytes=available,
            estimated_peak_bytes=estimated_peak,
            shortfall_bytes=shortfall,
            details=details,
        )

    from huggingface_hub import snapshot_download

    kwargs: dict[str, Any] = {
        'repo_id': spec.model_id,
        'revision': spec.revision,
        'local_files_only': False,
    }
    if cache_dir is not None:
        kwargs['cache_dir'] = str(target_cache)
    started = time.perf_counter()
    snapshot_path = Path(snapshot_download(**kwargs))
    elapsed = round(time.perf_counter() - started, 3)
    return {
        'candidate_id': spec.id,
        'model_id': spec.model_id,
        'revision': spec.revision,
        'license': spec.license,
        'dimensions': spec.dimensions,
        'max_seq_length': spec.max_seq_length,
        'weight_bytes': spec.weight_bytes,
        'snapshot_path': str(snapshot_path),
        'downloaded': True,
        'seconds': elapsed,
        'local_only_inference': True,
        'paid_requests_made': 0,
    }


# ---------------------------------------------------------------------------
# Strictly local encoder adapter (pinned revision, local_files_only=True)
# ---------------------------------------------------------------------------

def _validate_encoder_for_spec(encoder: Any, spec: LocalCandidateSpec) -> LocalEmbeddingEncoder:
    if not isinstance(encoder, LocalEmbeddingEncoder):
        raise ValueError('Local embedding encoder must implement the LocalEmbeddingEncoder protocol.')
    if getattr(encoder, 'local_only', False) is not True:
        raise ValueError('Local embedding encoders must run strictly on-device (`local_only=True`).')
    if getattr(encoder, 'dimensions', None) != spec.dimensions:
        raise ValueError(
            f'Local encoder dimensions ({getattr(encoder, "dimensions", None)}) do not match '
            f'candidate "{spec.id}" ({spec.dimensions}).'
        )
    if getattr(encoder, 'revision', None) != spec.revision:
        raise ValueError(
            f'Local encoder revision does not match candidate "{spec.id}" pinned revision ({spec.revision}).'
        )
    return encoder


class SentenceTransformersLocalEncoder:
    """Strictly offline SentenceTransformer encoder locked to a pinned local snapshot."""

    local_only: bool = True

    def __init__(
        self,
        spec: LocalCandidateSpec,
        *,
        device: str | None = None,
        cache_dir: str | Path | None = None,
    ) -> None:
        self.spec = _validate_spec(spec)
        self.candidate_id = spec.id
        self.model_id = spec.model_id
        self.revision = spec.revision
        self.dimensions = spec.dimensions
        self.max_seq_length = spec.max_seq_length
        self._requested_device = device
        self._cache_dir = str(Path(cache_dir).expanduser()) if cache_dir is not None else None
        self.device = device or 'auto'
        self._model = None

    def _load(self) -> Any:
        if self._model is not None:
            return self._model
        key = (self.model_id, self.revision, self._requested_device, self._cache_dir)
        with _REGISTRY_LOCK:
            cached = _ST_MODEL_CACHE.get(key)
            if cached is not None:
                self._model, self.device = cached
                return self._model
        try:
            import torch
            from huggingface_hub import snapshot_download
            from sentence_transformers import SentenceTransformer
        except ImportError:
            raise LocalModelDependencyError(
                f'Local embedding candidate "{self.candidate_id}" requires optional dependencies '
                '"sentence-transformers" and "huggingface-hub" (Python <3.15). '
                'Install with `pip install -e ".[local-embeddings]"`.'
            ) from None

        dl_kwargs: dict[str, Any] = {
            'repo_id': self.model_id,
            'revision': self.revision,
            'local_files_only': True,
        }
        if self._cache_dir is not None:
            dl_kwargs['cache_dir'] = self._cache_dir
        try:
            snapshot_dir = snapshot_download(**dl_kwargs)
        except Exception:
            raise LocalModelNotDownloadedError(
                f'Local embedding model "{self.model_id}" (pinned revision {self.revision[:12]}) '
                f'is not downloaded locally. Nothing was downloaded automatically. '
                f'Run `library local-embed download {self.candidate_id} --confirm-download` first.'
            ) from None

        resolved_device = self._requested_device or ('mps' if torch.backends.mps.is_available() else 'cpu')
        if resolved_device == 'cpu':
            torch.set_num_threads(min(6, os.cpu_count() or 4))
        model = SentenceTransformer(
            str(snapshot_dir),
            device=resolved_device,
            trust_remote_code=False,
            local_files_only=True,
        )
        model.max_seq_length = min(
            self.spec.max_seq_length,
            int(getattr(model, 'max_seq_length', self.spec.max_seq_length) or self.spec.max_seq_length),
        )
        with _REGISTRY_LOCK:
            _ST_MODEL_CACHE[key] = (model, resolved_device)
        self._model = model
        self.device = resolved_device
        return model

    def count_tokens(self, text: str) -> int:
        tokenizer = self._load().tokenizer
        return len(tokenizer(text, truncation=False)['input_ids'])

    def token_offsets(self, text: str) -> list[tuple[int, int]]:
        tokenizer = self._load().tokenizer
        try:
            encoded = tokenizer(text, add_special_tokens=False, return_offsets_mapping=True, truncation=False)
        except NotImplementedError:
            return openai_windowing.source_offsets(openai_windowing.encoding(), text)
        offsets = encoded.get('offset_mapping')
        if offsets is None:
            return openai_windowing.source_offsets(openai_windowing.encoding(), text)
        return [(int(a), int(b)) for a, b in offsets if int(b) > int(a)]

    def _check_limit(self, formatted: Sequence[str]) -> None:
        tokenizer = self._load().tokenizer
        for text in formatted:
            if len(tokenizer(text, truncation=False)['input_ids']) > self.spec.max_seq_length:
                raise ValueError(
                    f'Input exceeds "{self.candidate_id}" max sequence length ({self.spec.max_seq_length} tokens); '
                    'never silently truncate.'
                )

    def encode_passages(self, texts: Sequence[str], *, batch_size: int = 32) -> np.ndarray:
        items = provider._texts(list(texts))
        formatted = [self.spec.passage_prefix + t for t in items]
        self._check_limit(formatted)
        model = self._load()
        matrix = model.encode(
            formatted,
            batch_size=max(1, int(batch_size)),
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        return provider._validate_vectors(matrix, len(items), self.dimensions)

    def encode_queries(self, queries: Sequence[str]) -> np.ndarray:
        items = provider._texts(list(queries))
        formatted = [self.spec.query_prefix + q for q in items]
        self._check_limit(formatted)
        model = self._load()
        matrix = model.encode(
            formatted,
            batch_size=min(32, len(items)),
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        return provider._validate_vectors(matrix, len(items), self.dimensions)


def resolve_encoder(
    candidate_id: str,
    *,
    encoder: LocalEmbeddingEncoder | None = None,
    device: str | None = None,
    cache_dir: str | Path | None = None,
) -> tuple[LocalCandidateSpec, LocalEmbeddingEncoder]:
    """Resolve and validate a strictly local encoder for one candidate ID."""
    spec = get_candidate(candidate_id)
    if encoder is not None:
        return spec, _validate_encoder_for_spec(encoder, spec)
    with _REGISTRY_LOCK:
        override = _ENCODER_OVERRIDES.get(spec.id)
    if override is not None:
        resolved = override(spec) if callable(override) else override
        return spec, _validate_encoder_for_spec(resolved, spec)
    return spec, SentenceTransformersLocalEncoder(spec, device=device, cache_dir=cache_dir)


# ---------------------------------------------------------------------------
# Memory measurement & filesystem helpers
# ---------------------------------------------------------------------------

def _peak_rss_bytes() -> int:
    """Process high-water mark RSS in bytes (macOS returns bytes, Linux returns KiB)."""
    raw = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return raw if sys.platform == 'darwin' else raw * 1024


def _mps_driver_allocated_bytes() -> int | None:
    """Read Apple Silicon MPS driver memory ONLY if PyTorch is already imported."""
    torch_mod = sys.modules.get('torch')
    if torch_mod is None:
        return None
    try:
        backends = getattr(torch_mod, 'backends', None)
        mps_backend = getattr(backends, 'mps', None)
        if mps_backend is None or not mps_backend.is_available():
            return None
        mps = getattr(torch_mod, 'mps', None)
        if mps is None:
            return None
        if hasattr(mps, 'driver_allocated_memory'):
            return int(mps.driver_allocated_memory())
        if hasattr(mps, 'current_allocated_memory'):
            return int(mps.current_allocated_memory())
    except Exception:
        return None
    return None


@contextlib.contextmanager
def measure_memory():
    """Context manager measuring OS peak RSS delta, Python heap peak, and optional MPS bytes."""
    rss_before = _peak_rss_bytes()
    already_tracing = tracemalloc.is_tracing()
    heap_before = 0
    if not already_tracing:
        tracemalloc.start()
    else:
        heap_before = tracemalloc.get_traced_memory()[0]
    result: dict[str, Any] = {}
    try:
        yield result
    finally:
        if not already_tracing:
            current_heap, peak_heap = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            result['tracemalloc_current_bytes'] = int(current_heap)
            result['tracemalloc_peak_bytes'] = int(peak_heap)
        else:
            current_heap, peak_heap = tracemalloc.get_traced_memory()
            result['tracemalloc_current_bytes'] = int(current_heap)
            result['tracemalloc_peak_bytes'] = int(max(0, peak_heap - heap_before))
        rss_after = _peak_rss_bytes()
        result['peak_rss_before_bytes'] = rss_before
        result['peak_rss_bytes'] = rss_after
        result['peak_rss_delta_bytes'] = max(0, rss_after - rss_before)
        result['mps_driver_allocated_bytes'] = _mps_driver_allocated_bytes()


def _plain(path: Path, *, directory: bool = False) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)


def _plain_file_size(path: Path) -> int:
    try:
        info = path.lstat()
        return int(info.st_size) if stat.S_ISREG(info.st_mode) else 0
    except OSError:
        return 0


def _dir_logical_bytes(path: Path) -> int:
    if not _plain(path, directory=True):
        return 0
    total = 0
    seen: set[tuple[int, int]] = set()

    def visit(folder: Path) -> None:
        nonlocal total
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(info.st_mode):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    visit(Path(entry.path))
                elif stat.S_ISREG(info.st_mode):
                    key = (info.st_dev, info.st_ino)
                    if key not in seen:
                        seen.add(key)
                        total += int(info.st_size)

    try:
        visit(path)
    except OSError:
        return total
    return total


def _ensure_ordinary_hierarchy(lib, candidate_id: str | None = None) -> Path:
    """Validate that state directories along the local-candidates path are not symlinks."""
    state = Path(lib.state)
    if state.is_symlink() or (state.exists() and not _plain(state, directory=True)):
        raise ValueError('Local semantic storage requires an ordinary .library directory.')
    semantic = state / 'semantic'
    if semantic.is_symlink() or (semantic.exists() and not _plain(semantic, directory=True)):
        raise ValueError('Local semantic storage requires an ordinary semantic directory.')
    base = semantic / 'local-candidates'
    if base.is_symlink() or (base.exists() and not _plain(base, directory=True)):
        raise ValueError('Local semantic storage requires an ordinary local-candidates directory.')
    if candidate_id is None:
        return base
    cid = _validate_candidate_id(candidate_id)
    target = base / cid
    if target.is_symlink() or (target.exists() and not _plain(target, directory=True)):
        raise ValueError(f'Local semantic storage for "{cid}" must be an ordinary directory.')
    return target


def _safe_rel_path(root: Path, relative: Any) -> Path:
    if not isinstance(relative, str) or not relative:
        raise ValueError('Local semantic artifact path is missing.')
    rel = Path(relative)
    if rel.is_absolute():
        raise ValueError('Local semantic artifact path must be relative.')
    probe = root
    for part in rel.parts:
        if part in ('', '.', '..'):
            raise ValueError('Local semantic artifact path contains invalid traversal segments.')
        probe = probe / part
        if probe.is_symlink():
            raise ValueError('Local semantic artifact path must not be a symbolic link.')
    resolved = (root / rel).resolve()
    if root.resolve() not in resolved.parents:
        raise ValueError('Local semantic artifact path escapes its candidate directory.')
    return resolved


def _read_json_strict_dict(path: Path) -> dict[str, Any] | None:
    """Return parsed dict, None if file does not exist, or raise ValueError if symlink/malformed/null."""
    if path.is_symlink():
        raise ValueError(f'Local semantic metadata must not be a symbolic link: {path.name}')
    if not path.exists():
        return None
    if not _plain(path):
        raise ValueError(f'Local semantic metadata must be an ordinary file: {path.name}')
    try:
        parsed = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f'Local semantic metadata is unreadable ({path.name}).') from exc
    if not isinstance(parsed, dict):
        raise ValueError(f'Local semantic metadata must be a JSON object ({path.name}).')
    return parsed


@contextlib.contextmanager
def _candidate_reader(cand_root: Path, *, create: bool = False):
    """Shared reader lock preventing compaction from removing shards while queries run."""
    if cand_root.is_symlink() or (cand_root.exists() and not _plain(cand_root, directory=True)):
        raise ValueError('Local semantic candidate directory must be an ordinary directory.')
    if not cand_root.exists():
        if not create:
            yield
            return
        cand_root.mkdir(parents=True, exist_ok=True)
    lock_path = cand_root / 'readers.lock'
    if lock_path.is_symlink() or (lock_path.exists() and not _plain(lock_path)):
        raise ValueError('Local semantic readers lock must be an ordinary file.')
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


def _open_local_cache(cand_root: Path) -> sqlite3.Connection:
    folder = cand_root / 'cache'
    if folder.is_symlink() or (folder.exists() and not _plain(folder, directory=True)):
        raise ValueError('Local semantic cache directory must be an ordinary directory.')
    folder.mkdir(parents=True, exist_ok=True)
    db_path = folder / 'content.sqlite3'
    if db_path.is_symlink():
        raise ValueError('Local semantic cache database must not be a symbolic link.')
    db = open_sqlite(db_path)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=FULL')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS vectors(
            config_hash TEXT NOT NULL,
            text_hash TEXT NOT NULL,
            dimensions INTEGER NOT NULL,
            vector BLOB NOT NULL,
            PRIMARY KEY (config_hash, text_hash)
        );
        CREATE TABLE IF NOT EXISTS segmentation(
            signature TEXT PRIMARY KEY,
            segments TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS metadata(
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
    ''')
    return db


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _put_cached_vectors(
    cache: sqlite3.Connection,
    config_hash: str,
    hashes: Sequence[str],
    vectors: np.ndarray,
    dimensions: int,
) -> None:
    matrix = provider._validate_vectors(vectors, len(hashes), dimensions)
    for key, vector in zip(hashes, matrix):
        cache.execute(
            'INSERT OR IGNORE INTO vectors VALUES(?,?,?,?)',
            (config_hash, key, dimensions, vector.tobytes()),
        )
    cache.commit()


def _get_cached_vector(
    cache: sqlite3.Connection,
    config_hash: str,
    text_hash: str,
    dimensions: int,
) -> np.ndarray | None:
    row = cache.execute(
        'SELECT dimensions, vector FROM vectors WHERE config_hash=? AND text_hash=?',
        (config_hash, text_hash),
    ).fetchone()
    if not row:
        return None
    if row[0] != dimensions:
        raise ValueError('Cached local semantic vector dimensions changed; repair cache before rebuilding.')
    vector = np.frombuffer(row[1], dtype=np.float32)
    return provider._validate_vectors(vector.reshape(1, -1), 1, dimensions)[0]


def _window_passage(
    cache: sqlite3.Connection,
    spec: LocalCandidateSpec,
    encoder: LocalEmbeddingEncoder,
    title: str,
    heading: str,
    text: str,
) -> list[dict[str, Any]]:
    """Split one passage into non-truncating windows with exact Unicode source offsets."""
    has_custom_tok = callable(getattr(encoder, 'count_tokens', None)) and callable(getattr(encoder, 'token_offsets', None))
    tok_id = f'{spec.model_id}@{spec.revision}' if has_custom_tok else openai_windowing.REVISION
    signature = provider.canonical_hash({
        'title': title,
        'heading': heading,
        'text': text,
        'window_max_tokens': spec.window_max_tokens,
        'window_overlap_tokens': spec.window_overlap_tokens,
        'passage_prefix': spec.passage_prefix,
        'tokenizer': tok_id,
    })
    saved = cache.execute('SELECT segments FROM segmentation WHERE signature=?', (signature,)).fetchone()
    if saved:
        return json.loads(saved[0])

    if has_custom_tok:
        count_fn = encoder.count_tokens
        offsets_fn = encoder.token_offsets
    else:
        tik = openai_windowing.encoding()
        count_fn = lambda s: len(openai_windowing.encode(tik, s))
        offsets_fn = lambda s: openai_windowing.source_offsets(tik, s)

    header = f'{title} · {heading}' if heading else title
    max_header_tokens = min(96, max(24, spec.window_max_tokens // 4))
    if count_fn(spec.passage_prefix + header) > max_header_tokens:
        # Trim only the synthetic title/heading label; never slice passage offsets.
        header = header[:240]
        while header and count_fn(spec.passage_prefix + header) > max_header_tokens:
            header = header[:-16]

    header_tokens = count_fn(spec.passage_prefix + header + '\n')
    room = max(16, spec.window_max_tokens - header_tokens - 12)
    offsets = offsets_fn(text)
    if not offsets:
        return []

    result: list[dict[str, Any]] = []
    start = 0
    while start < len(offsets):
        end = min(start + room, len(offsets))
        a, b = offsets[start][0], offsets[end - 1][1]
        value = f'{header}\n{text[a:b]}'
        token_count = count_fn(spec.passage_prefix + value)
        while token_count > spec.window_max_tokens:
            end -= 1
            if end <= start:
                raise ValueError(
                    f'A passage segment exceeds "{spec.id}" window limit ({spec.window_max_tokens} tokens); '
                    'never silently truncate.'
                )
            b = offsets[end - 1][1]
            value = f'{header}\n{text[a:b]}'
            token_count = count_fn(spec.passage_prefix + value)
        if token_count > spec.max_seq_length:
            raise ValueError(
                f'A passage segment exceeds "{spec.id}" max sequence length ({spec.max_seq_length} tokens).'
            )
        result.append({
            'text': value,
            'char_start': int(a),
            'char_end': int(b),
            'token_count': int(token_count),
        })
        if end == len(offsets):
            break
        start = max(start + 1, end - spec.window_overlap_tokens)

    cache.execute('INSERT OR REPLACE INTO segmentation VALUES(?,?)', (signature, json.dumps(result, ensure_ascii=False)))
    return result


# ---------------------------------------------------------------------------
# Per-work fingerprint, shard inspection, and read-only disk estimation
# ---------------------------------------------------------------------------

def _collect_work_inputs(
    lib,
    *,
    work_ids: Sequence[str] | None = None,
) -> tuple[str, dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Read eligible per-work passages and source bindings strictly read-only from the exact index."""
    active = lib._active()
    exact_gen = active.get('generation')
    if not isinstance(exact_gen, str) or not exact_gen:
        raise ValueError('Build the exact-text index first (`library sync --exact`) before local semantic indexing.')
    catalog = lib._catalog()
    files_cat = catalog.get('files', {})
    works_cat = catalog.get('works', {})

    wanted_works: set[str] | None = None
    if work_ids is not None:
        cleaned = [str(wid).strip() for wid in work_ids if isinstance(wid, str) and wid.strip()]
        if not cleaned:
            raise ValueError('Provide at least one valid work ID when scoping local semantic indexing.')
        unknown = [wid for wid in cleaned if wid not in works_cat]
        if unknown:
            raise ValueError(f'Unknown work ID for local semantic indexing: {", ".join(sorted(unknown))}.')
        wanted_works = set(cleaned)

    works_passages: dict[str, dict[str, Any]] = {}
    used_files: dict[str, dict[str, Any]] = {}

    with lib._db() as db:
        rows = db.execute(
            'SELECT p.id, p.work_id, p.section_id, p.heading, p.text, p.data, w.title '
            'FROM passages p JOIN works w ON w.id = p.work_id '
            'WHERE p.boilerplate = 0 AND length(trim(p.text)) > 0 '
            'ORDER BY p.work_id, p.ordinal'
        ).fetchall()
        for row in rows:
            wid = str(row['work_id'])
            if wanted_works is not None and wid not in wanted_works:
                continue
            data = json.loads(row['data'])
            fids = [str(fid) for fid in data.get('file_ids') or []]
            if not fids:
                continue
            if any(
                not files_cat.get(fid, {}).get('available')
                or files_cat.get(fid, {}).get('state') != 'ready'
                for fid in fids
            ):
                continue
            bucket = works_passages.setdefault(
                wid,
                {
                    'work_id': wid,
                    'title': str(row['title'] or ''),
                    'passages': [],
                    'file_hashes': {},
                    'text_bytes': 0,
                },
            )
            text_str = str(row['text'])
            bucket['passages'].append({
                'id': str(row['id']),
                'section_id': str(row['section_id']),
                'heading': str(row['heading'] or ''),
                'text': text_str,
                'file_ids': fids,
            })
            bucket['text_bytes'] += len(text_str.encode('utf-8'))
            for fid in fids:
                sha = str(files_cat[fid].get('sha256') or '')
                bucket['file_hashes'][fid] = sha
                used_files[fid] = {'sha256': sha}

    for wid, bucket in works_passages.items():
        hasher = hashlib.sha256()
        hasher.update(json.dumps({'work_id': wid, 'title': bucket['title']}, sort_keys=True).encode('utf-8'))
        for fid in sorted(bucket['file_hashes']):
            hasher.update(f'\0file:{fid}:{bucket["file_hashes"][fid]}'.encode('utf-8'))
        for p in bucket['passages']:
            hasher.update(
                f'\0p:{p["id"]}:{p["section_id"]}:{p["heading"]}\0{p["text"]}'.encode('utf-8')
            )
        bucket['fingerprint'] = hasher.hexdigest()

    return exact_gen, works_passages, used_files


def _validate_work_source_files(lib, file_bindings: dict[str, dict[str, Any]]) -> None:
    latest = lib._catalog().get('files', {})
    for fid, expected in file_bindings.items():
        record = latest.get(fid)
        if (
            not record
            or not record.get('available')
            or record.get('state') != 'ready'
            or record.get('sha256') != expected.get('sha256')
        ):
            raise ValueError('A library source changed or became unavailable; synchronize exact search and retry.')
        try:
            st = Path(record['path']).stat()
        except OSError:
            raise ValueError('A library source is unavailable; synchronize exact search and retry.') from None
        if (st.st_size, st.st_mtime_ns) != (record.get('size'), record.get('mtime_ns')):
            raise ValueError('A library source changed after extraction; synchronize exact search and retry.')


def _can_reuse_shard(
    cand_root: Path,
    prev_entry: Any,
    *,
    expected_shard_id: str,
    expected_fingerprint: str,
    expected_config_hash: str,
    expected_dimensions: int,
) -> bool:
    if not isinstance(prev_entry, dict):
        return False
    if prev_entry.get('shard_id') != expected_shard_id:
        return False
    if prev_entry.get('work_fingerprint') != expected_fingerprint:
        return False
    if prev_entry.get('config_hash') != expected_config_hash:
        return False
    if prev_entry.get('dimensions') != expected_dimensions:
        return False
    window_count = prev_entry.get('window_count')
    index_bytes = prev_entry.get('index_bytes')
    windows_bytes = prev_entry.get('windows_bytes')
    if not (_is_strict_int(window_count) and window_count > 0):
        return False
    if not (_is_strict_int(index_bytes) and index_bytes > 0 and _is_strict_int(windows_bytes) and windows_bytes > 0):
        return False
    try:
        idx_path = _safe_rel_path(cand_root, prev_entry.get('index_file'))
        win_path = _safe_rel_path(cand_root, prev_entry.get('windows_file'))
    except ValueError:
        return False
    if not (_plain(idx_path) and _plain(win_path)):
        return False
    if _plain_file_size(idx_path) != index_bytes or _plain_file_size(win_path) != windows_bytes:
        return False
    return True


def _estimate_work_windows(bucket: dict[str, Any], window_max_tokens: int) -> int:
    # Conservative ~3.2 chars/token average; guarantees at least 1 window per passage.
    chars_per_window = max(256, int(window_max_tokens * 3.2))
    total = 0
    for p in bucket['passages']:
        chars = len(p['text'])
        total += max(1, int(math.ceil(chars / chars_per_window)))
    return total


def estimate_local_candidate_disk(
    lib,
    candidate_id: str,
    *,
    force: bool = False,
    work_ids: Sequence[str] | None = None,
    margin_bytes: int | None = None,
    free_space=None,
) -> dict[str, Any]:
    """Strictly read-only peak disk estimate for building one local candidate index.

    Never creates directories, lock files, caches, or paid reservations.
    """
    spec = get_candidate(candidate_id)
    margin = _validate_margin(margin_bytes)
    cand_root = _ensure_ordinary_hierarchy(lib, spec.id)
    exact_gen, works_passages, _ = _collect_work_inputs(lib, work_ids=work_ids)
    config = candidate_config(spec)
    config_hash = provider.canonical_hash(config)

    prev = _read_json_strict_dict(cand_root / 'current.json') if cand_root.exists() else None
    prev_works = prev.get('works', {}) if (isinstance(prev, dict) and isinstance(prev.get('works'), dict)) else {}

    # Compute observed bytes per window from any existing valid shards for conservative scaling.
    observed_idx_per_win = 0.0
    observed_win_per_win = 0.0
    if prev_works:
        tot_w = sum(int(e.get('window_count', 0)) for e in prev_works.values() if isinstance(e, dict))
        tot_idx = sum(int(e.get('index_bytes', 0)) for e in prev_works.values() if isinstance(e, dict))
        tot_win = sum(int(e.get('windows_bytes', 0)) for e in prev_works.values() if isinstance(e, dict))
        if tot_w > 0:
            observed_idx_per_win = tot_idx / tot_w
            observed_win_per_win = tot_win / tot_w

    reused_works = 0
    rebuilt_works = 0
    estimated_rebuilt_windows = 0
    estimated_total_windows = 0
    shard_write_bytes = 0
    cache_growth_bytes = 0
    cache_exists = _plain(cand_root / 'cache' / 'content.sqlite3')

    base_vec_bytes = spec.dimensions * 4
    per_win_index_bytes = max(observed_idx_per_win, (base_vec_bytes + 256) * 1.25)

    for wid, bucket in sorted(works_passages.items()):
        shard_id = stable('locshard', wid, bucket['fingerprint'], config_hash)
        prev_entry = prev_works.get(wid)
        if not force and _can_reuse_shard(
            cand_root,
            prev_entry,
            expected_shard_id=shard_id,
            expected_fingerprint=bucket['fingerprint'],
            expected_config_hash=config_hash,
            expected_dimensions=spec.dimensions,
        ):
            reused_works += 1
            estimated_total_windows += int(prev_entry['window_count'])
            continue
        rebuilt_works += 1
        est_w = _estimate_work_windows(bucket, spec.window_max_tokens)
        estimated_rebuilt_windows += est_w
        estimated_total_windows += est_w
        est_idx = int(math.ceil(est_w * per_win_index_bytes)) + _MIN_SHARD_OVERHEAD_BYTES
        est_win_db = max(
            int(math.ceil(est_w * observed_win_per_win)) if observed_win_per_win > 0 else 0,
            int(math.ceil(est_w * 320 + 24 * 1024)),
        )
        shard_write_bytes += est_idx + est_win_db + 4096
        # Reserve conservative cache growth for every rebuilt work so force=True
        # with newly added uncached books never underestimates peak disk usage.
        cache_growth_bytes += int(math.ceil(est_w * (base_vec_bytes + 180) * 1.20)) + (
            0 if cache_exists else 64 * 1024
        )

    manifest_overhead = 32 * 1024 if rebuilt_works > 0 else 0
    estimated_peak = int(math.ceil((shard_write_bytes + cache_growth_bytes + manifest_overhead) * _SHARD_PEAK_MULTIPLIER))
    if rebuilt_works > 0:
        estimated_peak = max(estimated_peak, 128 * 1024)

    free = free_space_bytes(lib, target=cand_root, free_space=free_space)
    available = max(0, free - margin)
    fits = estimated_peak <= available
    shortfall = max(0, estimated_peak + margin - free)

    return {
        'build': f'local_semantic:{spec.id}',
        'candidate_id': spec.id,
        'model_id': spec.model_id,
        'revision': spec.revision,
        'dimensions': spec.dimensions,
        'exact_generation': exact_gen,
        'total_works': len(works_passages),
        'reused_works': reused_works,
        'rebuilt_works': rebuilt_works,
        'estimated_windows': estimated_total_windows,
        'estimated_rebuilt_windows': estimated_rebuilt_windows,
        'estimated_shard_bytes': shard_write_bytes,
        'estimated_cache_growth_bytes': cache_growth_bytes,
        'estimated_peak_bytes': estimated_peak,
        'free_bytes': free,
        'safety_margin_bytes': margin,
        'available_for_build_bytes': available,
        'shortfall_bytes': shortfall,
        'fits': fits,
        'readable': {
            'free': format_bytes(free),
            'safety_margin': format_bytes(margin),
            'available_for_build': format_bytes(available),
            'estimated_peak': format_bytes(estimated_peak),
            'shortfall': format_bytes(shortfall),
        },
        'local_only': True,
        'paid_requests_made': 0,
    }


def check_local_candidate_space(
    lib,
    candidate_id: str,
    *,
    force: bool = False,
    work_ids: Sequence[str] | None = None,
    margin_bytes: int | None = None,
    free_space=None,
    post_lock: bool = False,
) -> dict[str, Any]:
    """Verify projected local build peak fits inside free space minus safety margin."""
    est = estimate_local_candidate_disk(
        lib,
        candidate_id,
        force=force,
        work_ids=work_ids,
        margin_bytes=margin_bytes,
        free_space=free_space,
    )
    if not est['fits']:
        reassurance = (
            'No local shard, cache update, model download, or paid request was started.'
            if post_lock
            else 'Nothing was written, no model download was started, and no paid requests were made.'
        )
        msg = (
            f'Not enough free disk space to build the local embedding index for "{est["candidate_id"]}". '
            f'Estimated peak space needed: {est["readable"]["estimated_peak"]}. '
            f'Current free space: {est["readable"]["free"]}, leaving {est["readable"]["available_for_build"]} '
            f'available after the {est["readable"]["safety_margin"]} safety margin. '
            f'Free at least {est["readable"]["shortfall"]} (or run library storage compact) and try again. '
            f'{reassurance}'
        )
        raise InsufficientDiskSpace(
            msg,
            build=est['build'],
            free_bytes=est['free_bytes'],
            safety_margin_bytes=est['safety_margin_bytes'],
            available_for_build_bytes=est['available_for_build_bytes'],
            estimated_peak_bytes=est['estimated_peak_bytes'],
            shortfall_bytes=est['shortfall_bytes'],
            details=est,
        )
    return est


# ---------------------------------------------------------------------------
# Per-work sharded local index build & incremental update
# ---------------------------------------------------------------------------

def _write_work_shard(
    shards_dir: Path,
    shard_id: str,
    work_id: str,
    work_fingerprint: str,
    spec: LocalCandidateSpec,
    config_hash: str,
    windows: list[dict[str, Any]],
    vectors: list[np.ndarray],
) -> dict[str, Any]:
    """Write one immutable per-work USearch + compact SQLite window shard atomically."""
    from usearch.index import Index

    if len(windows) != len(vectors) or not windows:
        raise ValueError('Cannot write an empty or mismatched local semantic work shard.')
    shards_dir.mkdir(parents=True, exist_ok=True)
    idx_final = shards_dir / f'{shard_id}.usearch'
    win_final = shards_dir / f'{shard_id}.windows.sqlite3'
    meta_final = shards_dir / f'{shard_id}.json'
    idx_pending = shards_dir / f'{shard_id}.pending.usearch'
    win_pending = shards_dir / f'{shard_id}.pending.windows.sqlite3'

    for path in (idx_final, win_final, meta_final, idx_pending, win_pending):
        if path.is_symlink():
            raise ValueError(f'Local semantic shard path must not be a symbolic link: {path.name}')

    idx_pending.unlink(missing_ok=True)
    win_pending.unlink(missing_ok=True)
    Path(str(win_pending) + '-journal').unlink(missing_ok=True)

    try:
        index = Index(
            ndim=spec.dimensions,
            metric='cos',
            dtype='f32',
            connectivity=16,
            expansion_add=128,
            expansion_search=128,
        )
        matrix = np.vstack(vectors).astype(np.float32, copy=False)
        index.add(np.arange(len(windows), dtype=np.uint64), matrix, threads=min(6, os.cpu_count() or 4))
        index.save(str(idx_pending))

        db = sqlite3.connect(win_pending)
        try:
            db.executescript(_SHARD_WINDOW_SCHEMA)
            db.executemany(
                'INSERT INTO windows VALUES(?,?,?,?,?,?,?,?)',
                [
                    (
                        ordinal,
                        w['id'],
                        work_id,
                        w['passage_id'],
                        w['section_id'],
                        w['text_hash'],
                        w['char_start'],
                        w['char_end'],
                    )
                    for ordinal, w in enumerate(windows)
                ],
            )
            db.execute('INSERT INTO metadata VALUES(?,?)', ('shard_id', shard_id))
            db.execute('INSERT INTO metadata VALUES(?,?)', ('work_id', work_id))
            db.execute('INSERT INTO metadata VALUES(?,?)', ('candidate_id', spec.id))
            db.execute('INSERT INTO metadata VALUES(?,?)', ('config_hash', config_hash))
            db.commit()
        finally:
            db.close()

        os.replace(idx_pending, idx_final)
        os.replace(win_pending, win_final)
        index_bytes = _plain_file_size(idx_final)
        windows_bytes = _plain_file_size(win_final)
        entry = {
            'schema_version': LOCAL_SCHEMA_VERSION,
            'shard_id': shard_id,
            'work_id': work_id,
            'work_fingerprint': work_fingerprint,
            'candidate_id': spec.id,
            'config_hash': config_hash,
            'dimensions': spec.dimensions,
            'window_count': len(windows),
            'index_file': f'shards/{shard_id}.usearch',
            'windows_file': f'shards/{shard_id}.windows.sqlite3',
            'meta_file': f'shards/{shard_id}.json',
            'index_bytes': index_bytes,
            'windows_bytes': windows_bytes,
            'built_at': now(),
        }
        atomic_json(meta_final, entry)
        return entry
    except Exception:
        idx_pending.unlink(missing_ok=True)
        win_pending.unlink(missing_ok=True)
        Path(str(win_pending) + '-journal').unlink(missing_ok=True)
        raise


def build_local_candidate_index(
    lib,
    candidate_id: str,
    *,
    encoder: LocalEmbeddingEncoder | None = None,
    device: str | None = None,
    cache_dir: str | Path | None = None,
    force: bool = False,
    batch_size: int = 32,
    work_ids: Sequence[str] | None = None,
    margin_bytes: int | None = None,
    free_space=None,
    should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Build or incrementally update a per-work sharded local candidate semantic index.

    Strictly local: zero network calls, zero silent model downloads, zero mutations
    to `.library/semantic/cache/`, `.library/semantic/current.json`, `.library/pilot/`,
    or `.library/costs.jsonl`.
    """
    if type(force) is not bool:
        raise ValueError('force must be true or false.')
    if not _is_strict_int(batch_size) or not 1 <= batch_size <= 512:
        raise ValueError('batch_size must be an integer between 1 and 512.')

    spec, resolved_encoder = resolve_encoder(candidate_id, encoder=encoder, device=device, cache_dir=cache_dir)
    # Step 1: Strictly read-only disk-space preflight BEFORE creating any directory or lockfile.
    preflight = check_local_candidate_space(
        lib,
        spec.id,
        force=force,
        work_ids=work_ids,
        margin_bytes=margin_bytes,
        free_space=free_space,
        post_lock=False,
    )
    # Step 2: If this is the default SentenceTransformers encoder, verify local weights exist
    # BEFORE creating `.library/semantic/local-candidates/<id>/` so missing weights write zero bytes.
    if isinstance(resolved_encoder, SentenceTransformersLocalEncoder):
        if not dependencies_available(spec):
            raise LocalModelDependencyError(
                f'Local embedding candidate "{spec.id}" requires optional dependencies '
                '"sentence-transformers" and "huggingface-hub" (Python <3.15). '
                'Install with `pip install -e ".[local-embeddings]"`.'
            )
        if _resolve_cached_snapshot(spec, cache_dir=cache_dir) is None:
            raise LocalModelNotDownloadedError(
                f'Local embedding model "{spec.model_id}" (pinned revision {spec.revision[:12]}) '
                f'is not downloaded locally. Nothing was downloaded automatically. '
                f'Run `library local-embed download {spec.id} --confirm-download` first.'
            )

    cand_root = _ensure_ordinary_hierarchy(lib, spec.id)
    config = candidate_config(spec)
    config_hash = provider.canonical_hash(config)
    scope_work_ids = sorted(set(work_ids)) if work_ids is not None else None

    started = time.perf_counter()
    windowing_seconds = 0.0
    embedding_seconds = 0.0
    shard_build_seconds = 0.0

    with writer(cand_root):
        # Re-check disk space inside the writer lock against TOCTOU races.
        check_local_candidate_space(
            lib,
            spec.id,
            force=force,
            work_ids=work_ids,
            margin_bytes=margin_bytes,
            free_space=free_space,
            post_lock=True,
        )
        exact_gen, works_passages, used_files = _collect_work_inputs(lib, work_ids=work_ids)
        _validate_work_source_files(lib, used_files)

        prev = _read_json_strict_dict(cand_root / 'current.json')
        prev_works = prev.get('works', {}) if (isinstance(prev, dict) and isinstance(prev.get('works'), dict)) else {}

        # Fast no-op return if generation, config, scope, and every shard already match.
        if (
            not force
            and isinstance(prev, dict)
            and prev.get('format') == LOCAL_GENERATION_FORMAT
            and prev.get('exact_generation') == exact_gen
            and prev.get('config_hash') == config_hash
            and prev.get('scoped_work_ids') == scope_work_ids
            and set(prev_works) == set(works_passages)
            and all(
                _can_reuse_shard(
                    cand_root,
                    prev_works.get(wid),
                    expected_shard_id=stable('locshard', wid, bucket['fingerprint'], config_hash),
                    expected_fingerprint=bucket['fingerprint'],
                    expected_config_hash=config_hash,
                    expected_dimensions=spec.dimensions,
                )
                for wid, bucket in works_passages.items()
            )
        ):
            return {**prev, 'changed': False}

        cache = _open_local_cache(cand_root)
        shards_dir = cand_root / 'shards'
        if shards_dir.is_symlink() or (shards_dir.exists() and not _plain(shards_dir, directory=True)):
            cache.close()
            raise ValueError('Local semantic shards directory must be an ordinary directory.')

        new_works: dict[str, dict[str, Any]] = {}
        reused_works = 0
        rebuilt_works = 0
        embedded_windows = 0
        cached_windows = 0
        written_bytes = 0
        shared_bytes = 0

        try:
            with measure_memory() as mem:
                for wid, bucket in sorted(works_passages.items()):
                    if should_continue is not None and not should_continue():
                        raise RuntimeError('Local semantic indexing paused before finishing; cached local vectors are retained.')
                    shard_id = stable('locshard', wid, bucket['fingerprint'], config_hash)
                    prev_entry = prev_works.get(wid)
                    if not force and _can_reuse_shard(
                        cand_root,
                        prev_entry,
                        expected_shard_id=shard_id,
                        expected_fingerprint=bucket['fingerprint'],
                        expected_config_hash=config_hash,
                        expected_dimensions=spec.dimensions,
                    ):
                        reused_works += 1
                        new_works[wid] = dict(prev_entry)
                        shared_bytes += int(prev_entry['index_bytes']) + int(prev_entry['windows_bytes'])
                        continue

                    # Build passage windows for this work.
                    t0 = time.perf_counter()
                    work_windows: list[dict[str, Any]] = []
                    for p in bucket['passages']:
                        segs = _window_passage(cache, spec, resolved_encoder, bucket['title'], p['heading'], p['text'])
                        for seg in segs:
                            work_windows.append({
                                'id': stable('lwin', p['id'], seg['char_start'], seg['char_end']),
                                'passage_id': p['id'],
                                'section_id': p['section_id'],
                                'text_hash': _hash_text(seg['text']),
                                'text': seg['text'],
                                'char_start': seg['char_start'],
                                'char_end': seg['char_end'],
                            })
                    cache.commit()
                    windowing_seconds += time.perf_counter() - t0
                    if not work_windows:
                        continue

                    # Embed only uncached unique window texts locally.
                    t1 = time.perf_counter()
                    unique_pending: list[tuple[str, str]] = []
                    seen_missing: set[str] = set()
                    for w in work_windows:
                        th = w['text_hash']
                        if th in seen_missing:
                            continue
                        if _get_cached_vector(cache, config_hash, th, spec.dimensions) is not None:
                            cached_windows += 1
                            continue
                        seen_missing.add(th)
                        unique_pending.append((th, w['text']))

                    for offset in range(0, len(unique_pending), batch_size):
                        if should_continue is not None and not should_continue():
                            raise RuntimeError('Local semantic indexing paused; cached local vectors are retained.')
                        part = unique_pending[offset:offset + batch_size]
                        vecs = resolved_encoder.encode_passages([txt for _, txt in part], batch_size=batch_size)
                        _put_cached_vectors(cache, config_hash, [h for h, _ in part], vecs, spec.dimensions)
                        embedded_windows += len(part)
                    embedding_seconds += time.perf_counter() - t1

                    # Assemble ordered vector matrix and write immutable per-work shard atomically.
                    t2 = time.perf_counter()
                    ordered_vecs: list[np.ndarray] = []
                    for w in work_windows:
                        vec = _get_cached_vector(cache, config_hash, w['text_hash'], spec.dimensions)
                        if vec is None:
                            raise ValueError('Local semantic cache entry disappeared during shard build.')
                        ordered_vecs.append(vec)
                    shard_entry = _write_work_shard(
                        shards_dir,
                        shard_id,
                        wid,
                        bucket['fingerprint'],
                        spec,
                        config_hash,
                        work_windows,
                        ordered_vecs,
                    )
                    shard_build_seconds += time.perf_counter() - t2
                    new_works[wid] = shard_entry
                    rebuilt_works += 1
                    written_bytes += int(shard_entry['index_bytes']) + int(shard_entry['windows_bytes'])
        finally:
            cache.close()

        removed_works = len(set(prev_works) - set(new_works))
        total_windows = sum(int(e['window_count']) for e in new_works.values())
        shard_index_bytes = sum(int(e['index_bytes']) for e in new_works.values())
        shard_windows_bytes = sum(int(e['windows_bytes']) for e in new_works.values())
        cache_size_bytes = _dir_logical_bytes(cand_root / 'cache')
        total_seconds = time.perf_counter() - started

        generation = uid('lsem')
        gen_dir = cand_root / 'generations' / generation
        manifest_path = gen_dir / 'generation.json'

        info: dict[str, Any] = {
            'schema_version': LOCAL_SCHEMA_VERSION,
            'format': LOCAL_GENERATION_FORMAT,
            'generation': generation,
            'previous_generation': prev.get('generation') if isinstance(prev, dict) else None,
            'exact_generation': exact_gen,
            'candidate_id': spec.id,
            'candidate': spec.to_dict(),
            'config': config,
            'config_hash': config_hash,
            'scope': 'whole library' if scope_work_ids is None else 'selected works',
            'scoped_work_ids': scope_work_ids,
            'work_ids': sorted(new_works),
            'coverage_books': len(new_works),
            'total_books': len(lib._catalog().get('works', {})),
            'windows': total_windows,
            'shard_count': len(new_works),
            'works': new_works,
            'files': used_files,
            'reused_works': reused_works,
            'rebuilt_works': rebuilt_works,
            'removed_works': removed_works,
            'embedded_windows': embedded_windows,
            'cached_windows': cached_windows,
            'written_bytes': written_bytes,
            'shared_bytes': shared_bytes,
            'estimated_peak_disk_bytes': preflight['estimated_peak_bytes'],
            'built_at': now(),
            'local_only': True,
            'paid_requests_made': 0,
            'metrics': {
                'indexing_seconds': round(total_seconds, 4),
                'windowing_seconds': round(windowing_seconds, 4),
                'embedding_seconds': round(embedding_seconds, 4),
                'shard_build_seconds': round(shard_build_seconds, 4),
                'shard_index_bytes': shard_index_bytes,
                'shard_windows_bytes': shard_windows_bytes,
                'manifest_bytes': 0,
                'index_size_bytes': shard_index_bytes + shard_windows_bytes,
                'cache_size_bytes': cache_size_bytes,
                'total_storage_bytes': 0,
                'peak_rss_bytes': mem['peak_rss_bytes'],
                'peak_rss_delta_bytes': mem['peak_rss_delta_bytes'],
                'tracemalloc_peak_bytes': mem['tracemalloc_peak_bytes'],
                'mps_driver_allocated_bytes': mem['mps_driver_allocated_bytes'],
                'estimated_model_memory_bytes': spec.estimated_model_memory_bytes,
                'device': str(getattr(resolved_encoder, 'device', 'cpu')),
            },
        }

        with writer(lib.state):
            if lib._active().get('generation') != exact_gen:
                raise ValueError(
                    'The exact index changed during local semantic indexing. '
                    'Cached local vectors and shards are safe; rerun build to publish.'
                )
            _validate_work_source_files(lib, used_files)
            gen_dir.mkdir(parents=True, exist_ok=True)
            atomic_json(manifest_path, info)
            manifest_bytes = _plain_file_size(manifest_path) + sum(
                _plain_file_size(cand_root / e['meta_file']) for e in new_works.values() if e.get('meta_file')
            )
            info['metrics']['manifest_bytes'] = manifest_bytes
            info['metrics']['index_size_bytes'] = shard_index_bytes + shard_windows_bytes + manifest_bytes
            info['metrics']['total_storage_bytes'] = _dir_logical_bytes(cand_root)
            atomic_json(manifest_path, info)
            atomic_json(cand_root / 'current.json', info)

        return {**info, 'changed': True}


# ---------------------------------------------------------------------------
# Strictly on-device sharded search
# ---------------------------------------------------------------------------

def search_local_candidate(
    lib,
    query: str,
    *,
    candidate_id: str,
    limit: int = 60,
    encoder: LocalEmbeddingEncoder | None = None,
    device: str | None = None,
    cache_dir: str | Path | None = None,
    work_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Query a published per-work sharded local candidate index strictly on-device."""
    if not isinstance(query, str) or not query.strip() or len(query) > _MAX_QUERY_LENGTH:
        raise ValueError(f'Enter a semantic query of 1–{_MAX_QUERY_LENGTH} characters.')
    spec = get_candidate(candidate_id)
    cand_root = _ensure_ordinary_hierarchy(lib, spec.id)

    with _candidate_reader(cand_root, create=False):
        info = _read_json_strict_dict(cand_root / 'current.json') if cand_root.exists() else None
        if not info or info.get('format') != LOCAL_GENERATION_FORMAT:
            raise ValueError(
                f'Local embedding candidate "{spec.id}" has not been built for this library yet. '
                f'Run `library local-embed build {spec.id}` first.'
            )
        config = info.get('config')
        if (
            not isinstance(config, dict)
            or config.get('candidate_id') != spec.id
            or config.get('model') != spec.model_id
            or config.get('model_revision') != spec.revision
            or config.get('dimensions') != spec.dimensions
        ):
            raise ValueError(
                f'Published local index for "{spec.id}" does not match the pinned candidate configuration; rebuild it.'
            )
        if not info.get('windows'):
            return []
        works_map = info.get('works')
        if not isinstance(works_map, dict) or not works_map:
            return []

        config_hash = provider.canonical_hash(config)
        q_root = cand_root / 'queries'
        if q_root.is_symlink() or (q_root.exists() and not _plain(q_root, directory=True)):
            raise ValueError('Local semantic query cache directory must be an ordinary directory.')
        q_cache_dir = q_root / config_hash
        if q_cache_dir.is_symlink() or (q_cache_dir.exists() and not _plain(q_cache_dir, directory=True)):
            raise ValueError('Local semantic query cache directory must be an ordinary directory.')
        q_stem = provider.canonical_hash({'query': query, 'kind': 'query', 'config': config})
        q_path = q_cache_dir / f'{q_stem}.npy'

        if q_path.is_symlink():
            raise ValueError('Local semantic query cache file must not be a symbolic link.')
        if _plain(q_path):
            q_vec = provider._load_vectors(q_path, 1, spec.dimensions)[0]
        else:
            _, resolved_encoder = resolve_encoder(spec.id, encoder=encoder, device=device, cache_dir=cache_dir)
            if callable(getattr(resolved_encoder, 'count_tokens', None)):
                if resolved_encoder.count_tokens(spec.query_prefix + query) > spec.max_seq_length:
                    raise ValueError(
                        f'Query exceeds "{spec.id}" max sequence length ({spec.max_seq_length} tokens).'
                    )
            matrix = resolved_encoder.encode_queries([query])
            matrix = provider._validate_vectors(matrix, 1, spec.dimensions)
            if q_cache_dir.is_symlink():
                raise ValueError('Local semantic query cache directory must not be a symbolic link.')
            with writer(q_cache_dir):
                provider._save_vectors(q_path, matrix)
            q_vec = matrix[0]

        from usearch.index import Index

        limit = max(1, min(int(limit), 200))
        per_shard_k = max(25, limit * 2)
        filter_works = set(work_ids) if work_ids is not None else None
        candidates: list[tuple[float, str, str, str, int, int]] = []

        for wid in sorted(works_map):
            if filter_works is not None and wid not in filter_works:
                continue
            entry = works_map[wid]
            if not isinstance(entry, dict):
                raise ValueError(f'Corrupt shard metadata for work "{wid}" in local candidate "{spec.id}".')
            w_count = entry.get('window_count')
            if not _is_strict_int(w_count) or w_count <= 0:
                continue
            idx_path = _safe_rel_path(cand_root, entry.get('index_file'))
            win_path = _safe_rel_path(cand_root, entry.get('windows_file'))
            if not _plain(idx_path) or not _plain(win_path):
                raise ValueError(f'Local semantic shard files for work "{wid}" are missing; rebuild "{spec.id}".')
            index = Index.restore(str(idx_path), view=True)
            if index.ndim != spec.dimensions or len(index) != w_count:
                raise ValueError(f'Local semantic shard "{wid}" does not match its manifest; rebuild "{spec.id}".')
            matches = index.search(q_vec, min(w_count, per_shard_k))
            ordinals = [int(m.key) for m in matches]
            if not ordinals:
                continue
            dist_by_ord = {int(m.key): float(m.distance) for m in matches}
            placeholders = ','.join('?' * len(ordinals))
            with open_sqlite(win_path.as_uri() + '?mode=ro', uri=True) as wdb:
                rows = wdb.execute(
                    f'SELECT ordinal, passage_id, work_id, id, char_start, char_end '
                    f'FROM windows WHERE ordinal IN ({placeholders})',
                    ordinals,
                ).fetchall()
            for row in rows:
                ord_key = int(row[0])
                candidates.append((
                    dist_by_ord[ord_key],
                    str(row[2]),
                    str(row[1]),
                    str(row[3]),
                    int(row[4]),
                    int(row[5]),
                ))

        # Deterministic tie-breaking independent of shard rebuild order.
        candidates.sort(key=lambda item: (round(item[0], 12), item[1], item[2], item[3]))
        seen: set[str] = set()
        results: list[dict[str, Any]] = []
        scope_label = str(info.get('scope') or 'whole library')
        for dist, wid, pid, win_id, char_start, char_end in candidates:
            if pid in seen:
                continue
            seen.add(pid)
            try:
                lib.read(pid, context=0, offset=char_start, max_chars=500)
            except ValueError:
                continue
            results.append({
                'passage_id': pid,
                'work_id': wid,
                'window_id': win_id,
                'char_start': char_start,
                'char_end': char_end,
                'distance': float(dist),
                'scope': scope_label,
                'candidate_id': spec.id,
                'local_only': True,
            })
            if len(results) >= limit:
                break
        return results


# ---------------------------------------------------------------------------
# Read-only status, storage report, and ADR 0009 safe retention
# ---------------------------------------------------------------------------

def local_candidate_status(
    lib,
    candidate_id: str,
    *,
    cache_dir: str | Path | None = None,
    free_space=None,
    margin_bytes: int | None = None,
) -> dict[str, Any]:
    """Strictly read-only status of one local embedding candidate on this library."""
    spec = get_candidate(candidate_id)
    cand_root = _ensure_ordinary_hierarchy(lib, spec.id)
    active_gen = lib._active().get('generation') if hasattr(lib, '_active') else None
    catalog = lib._catalog() if hasattr(lib, '_catalog') else {'works': {}}
    total_books = len(catalog.get('works', {}))

    info: dict[str, Any] | None = None
    corrupt_error: str | None = None
    if cand_root.exists():
        try:
            info = _read_json_strict_dict(cand_root / 'current.json')
        except ValueError as exc:
            corrupt_error = str(exc)

    ready = False
    if isinstance(info, dict) and info.get('format') == LOCAL_GENERATION_FORMAT:
        cfg = info.get('config') or {}
        if (
            cfg.get('candidate_id') == spec.id
            and cfg.get('model_revision') == spec.revision
            and cfg.get('dimensions') == spec.dimensions
            and isinstance(info.get('works'), dict)
        ):
            try:
                ready = all(
                    isinstance(e, dict)
                    and _plain(_safe_rel_path(cand_root, e.get('index_file')))
                    and _plain(_safe_rel_path(cand_root, e.get('windows_file')))
                    for e in info['works'].values()
                )
            except ValueError:
                ready = False

    pending = (not ready) or (active_gen is not None and (info or {}).get('exact_generation') != active_gen)
    storage_bytes = _dir_logical_bytes(cand_root) if cand_root.exists() else 0
    cache_bytes = _dir_logical_bytes(cand_root / 'cache') if (cand_root / 'cache').exists() else 0
    shards_bytes = _dir_logical_bytes(cand_root / 'shards') if (cand_root / 'shards').exists() else 0

    disk_est = None
    if active_gen:
        try:
            disk_est = estimate_local_candidate_disk(
                lib, spec.id, margin_bytes=margin_bytes, free_space=free_space
            )
        except ValueError:
            disk_est = None

    metrics = dict(info.get('metrics', {})) if (ready and isinstance(info, dict)) else None
    if metrics is not None:
        metrics['total_storage_bytes'] = storage_bytes
        metrics['cache_size_bytes'] = cache_bytes

    state_label = 'error' if corrupt_error else ('ready' if (ready and not pending) else ('pending_update' if ready else 'not_built'))
    return {
        'candidate_id': spec.id,
        'model_id': spec.model_id,
        'revision': spec.revision,
        'license': spec.license,
        'dimensions': spec.dimensions,
        'max_seq_length': spec.max_seq_length,
        'state': state_label,
        'error': corrupt_error,
        'local_only': True,
        'dependency_available': dependencies_available(spec),
        'downloaded': _resolve_cached_snapshot(spec, cache_dir=cache_dir) is not None,
        'generation': info.get('generation') if (ready and info) else None,
        'exact_generation': active_gen,
        'indexed_generation': info.get('exact_generation') if (ready and info) else None,
        'pending': pending,
        'coverage_books': int(info.get('coverage_books', 0)) if (ready and info) else 0,
        'total_books': total_books,
        'windows': int(info.get('windows', 0)) if (ready and info) else 0,
        'shard_count': int(info.get('shard_count', 0)) if (ready and info) else 0,
        'built_at': info.get('built_at') if (ready and info) else None,
        'storage_bytes': storage_bytes,
        'shards_bytes': shards_bytes,
        'cache_bytes': cache_bytes,
        'metrics': metrics,
        'disk_estimate': disk_est,
    }


def list_candidates(
    lib=None,
    *,
    cache_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """List registered local embedding candidates with provenance and optional library status."""
    with _REGISTRY_LOCK:
        specs = list(_REGISTERED_CANDIDATES.values())
    rows: list[dict[str, Any]] = []
    for spec in specs:
        entry = {
            **spec.to_dict(),
            'dependency_available': dependencies_available(spec),
            'downloaded': _resolve_cached_snapshot(spec, cache_dir=cache_dir) is not None,
        }
        if lib is not None:
            entry['index_status'] = local_candidate_status(lib, spec.id, cache_dir=cache_dir)
        rows.append(entry)
    return rows


def local_candidates_storage_report(
    lib,
    *,
    free_space=None,
    margin_bytes: int | None = None,
) -> dict[str, Any]:
    """Strictly read-only storage breakdown for `.library/semantic/local-candidates/`."""
    base = _ensure_ordinary_hierarchy(lib)
    with _REGISTRY_LOCK:
        specs = list(_REGISTERED_CANDIDATES.values())
    items: list[dict[str, Any]] = []
    total_bytes = _dir_logical_bytes(base) if base.exists() else 0
    for spec in specs:
        st = local_candidate_status(lib, spec.id, free_space=free_space, margin_bytes=margin_bytes)
        items.append({
            'candidate_id': spec.id,
            'model_id': spec.model_id,
            'revision': spec.revision,
            'dimensions': spec.dimensions,
            'state': st['state'],
            'coverage_books': st['coverage_books'],
            'windows': st['windows'],
            'shard_count': st['shard_count'],
            'storage_bytes': st['storage_bytes'],
            'shards_bytes': st['shards_bytes'],
            'cache_bytes': st['cache_bytes'],
            'estimated_peak_disk_bytes': st['disk_estimate']['estimated_peak_bytes'] if st['disk_estimate'] else None,
            'fits_on_disk': st['disk_estimate']['fits'] if st['disk_estimate'] else None,
        })
    return {
        'initialized': base.exists(),
        'total_bytes': total_bytes,
        'candidates': items,
    }


def _plan_candidate_retention(cand_root: Path) -> dict[str, Any]:
    """Read-only ADR 0009 retention plan for one local candidate directory (keep current + previous)."""
    gens_dir = cand_root / 'generations'
    shards_dir = cand_root / 'shards'
    for folder in (gens_dir, shards_dir):
        if (folder.exists() or folder.is_symlink()) and not _plain(folder, directory=True):
            raise ValueError('Local semantic retention requires ordinary state directories.')
    current = _read_json_strict_dict(cand_root / 'current.json') or {}
    active = current.get('generation')
    if active is not None and (not isinstance(active, str) or not _GEN_ID_RE.fullmatch(active)):
        raise ValueError('Invalid current local semantic generation identity.')

    records: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []
    uncertain = False
    if gens_dir.exists():
        with os.scandir(gens_dir) as entries:
            for entry in entries:
                p = Path(entry.path)
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False) or not _GEN_ID_RE.fullmatch(entry.name):
                    skipped.append(str(p))
                    uncertain = True
                    continue
                try:
                    children = list(p.iterdir())
                    if [c.name for c in children] != ['generation.json'] or not _plain(p / 'generation.json'):
                        raise ValueError('Unexpected or incomplete files in generation directory.')
                    meta = _read_json_strict_dict(p / 'generation.json')
                    if not meta or meta.get('generation') != entry.name:
                        raise ValueError('Incomplete generation manifest.')
                    records[entry.name] = meta
                except (OSError, ValueError):
                    skipped.append(str(p))
                    uncertain = True

    if active and active not in records:
        raise ValueError('Current local semantic generation manifest is missing; nothing pruned.')

    keep: set[str] = set()
    if active:
        keep.add(active)
        prev = current.get('previous_generation')
        if isinstance(prev, str) and prev in records:
            keep.add(prev)
        else:
            older = sorted(
                (k for k in records if k != active),
                key=lambda k: str(records[k].get('built_at') or ''),
                reverse=True,
            )
            if older:
                keep.add(older[0])
    else:
        keep.update(records)

    remove_gens = sorted(k for k in records if k not in keep)
    retained_shards: set[str] = set()
    for gen_id in keep:
        works = records[gen_id].get('works')
        if isinstance(works, dict):
            for entry in works.values():
                if isinstance(entry, dict) and isinstance(entry.get('shard_id'), str):
                    retained_shards.add(entry['shard_id'])

    remove_shard_files: list[Path] = []
    if not uncertain and shards_dir.exists():
        with os.scandir(shards_dir) as entries:
            for entry in entries:
                p = Path(entry.path)
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    skipped.append(str(p))
                    continue
                name = entry.name
                m = re.match(r'^(locshard_[0-9a-f]{24})(?:\.pending)?\.(usearch|windows\.sqlite3(?:-journal)?|json)$', name)
                if not m:
                    skipped.append(str(p))
                    continue
                sid = m.group(1)
                if '.pending.' in name or sid not in retained_shards:
                    remove_shard_files.append(p)

    gen_paths = [gens_dir / gid for gid in remove_gens if (gens_dir / gid).exists()]
    reclaimable = sum(_plain_file_size(p) for p in remove_shard_files) + sum(
        _dir_logical_bytes(p) for p in gen_paths
    )
    return {
        'current_generation': active,
        'retained_generations': sorted(keep),
        'removed_generation_ids': remove_gens,
        'generation_paths': [str(p) for p in sorted(gen_paths)],
        'shard_paths': [str(p) for p in sorted(remove_shard_files)],
        'skipped_paths': sorted(set(skipped)),
        'reclaimable_bytes': reclaimable,
    }


def compact_local_candidates(lib, *, apply: bool = False) -> dict[str, Any]:
    """Inspect or safely compact obsolete local candidate generations and unreferenced shards."""
    base = _ensure_ordinary_hierarchy(lib)
    if not base.exists():
        return {'applied': False, 'state': 'not_initialized', 'reclaimable_bytes': 0, 'candidates': {}}
    results: dict[str, Any] = {}
    total_reclaimable = 0
    with os.scandir(base) as entries:
        child_names = sorted(e.name for e in entries)
    for name in child_names:
        cand_root = base / name
        if cand_root.is_symlink() or not _plain(cand_root, directory=True) or not _CANDIDATE_ID_RE.fullmatch(name):
            results[name] = {'applied': False, 'skipped': True}
            continue
        if not apply:
            try:
                plan = _plan_candidate_retention(cand_root)
                results[name] = {**plan, 'applied': False}
                total_reclaimable += int(plan['reclaimable_bytes'])
            except (OSError, ValueError) as exc:
                results[name] = {'applied': False, 'deferred': f'Inspection deferred ({type(exc).__name__}).'}
            continue
        with writer(cand_root):
            lock_path = cand_root / 'readers.lock'
            if lock_path.is_symlink():
                results[name] = {'applied': False, 'deferred': 'Readers lock is a symlink.'}
                continue
            with lock_path.open('a+') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    results[name] = {'applied': False, 'deferred': 'Local semantic readers are active.'}
                    continue
                try:
                    plan = _plan_candidate_retention(cand_root)
                    removed: list[str] = []
                    for gpath_str in plan['generation_paths']:
                        gdir = Path(gpath_str)
                        if _plain(gdir, directory=True):
                            (gdir / 'generation.json').unlink(missing_ok=True)
                            try:
                                gdir.rmdir()
                                removed.append(gpath_str)
                            except OSError:
                                pass
                    for spath_str in plan['shard_paths']:
                        sp = Path(spath_str)
                        if _plain(sp):
                            sp.unlink()
                            removed.append(spath_str)
                    results[name] = {**plan, 'applied': True, 'removed_paths': removed}
                    total_reclaimable += int(plan['reclaimable_bytes'])
                except (OSError, ValueError) as exc:
                    results[name] = {'applied': False, 'deferred': f'Compaction deferred ({type(exc).__name__}).'}
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
    return {'applied': apply, 'reclaimable_bytes': total_reclaimable, 'candidates': results}
