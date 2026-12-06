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

from collections import OrderedDict
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
import errno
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
import threading
import time
import tracemalloc
from typing import Any, Callable, Iterator, Protocol, Sequence, runtime_checkable
import uuid

import numpy as np

from . import semantic as provider
from .disk_guard import (
    DEFAULT_SAFETY_MARGIN_BYTES,
    InsufficientDiskSpace,
    format_bytes,
    free_space_bytes,
)
from .storage import atomic_json, now, open_sqlite, stable, uid, writer

REGISTRY_PATH = Path(__file__).resolve().parent / 'local_embedding_candidates.json'
LOCAL_GENERATION_FORMAT = 'sharded_v1'
LOCAL_SCHEMA_VERSION = 1
LOCAL_CACHE_VERSION = 1
RESTRICTED_LOCAL_SCOPE = 'local-only works'
OFFLINE_TOKENIZER_REVISION = 'offline_unicode_v1'

DEFAULT_ALLOW_PATTERNS: tuple[str, ...] = (
    '*.json',
    '*.safetensors',
    '*.txt',
    '*.model',
    'tokenizer*',
    'sentencepiece*',
    '1_Pooling/*',
    '2_Normalize/*',
)
DEFAULT_IGNORE_PATTERNS: tuple[str, ...] = (
    'onnx/*',
    '*.onnx',
    '*.onnx_data',
    'openvino/*',
    'coreml/*',
    '*.bin',
    '*.pt',
    '*.h5',
    '*.msgpack',
    '*.ot',
)
_OFFLINE_TOKEN_RE = re.compile(
    r'[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]'
    r'|[A-Za-z0-9\u00c0-\u024f\u0370-\u03ff\u0400-\u04ff\u0590-\u05ff\u1f00-\u1fff]{1,8}'
    r'|[^\s]'
)
_LOCAL_SEARCH_META: ContextVar[dict[str, Any] | None] = ContextVar('_LOCAL_SEARCH_META', default=None)
_SHARD_VERIFY_LOCK = threading.Lock()
_VERIFIED_SHARD_CACHE: OrderedDict[tuple[Any, ...], bool] = OrderedDict()
_MAX_VERIFIED_SHARD_CACHE = 4096

_CANDIDATE_ID_RE = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}', re.ASCII)
_MODEL_SEGMENT_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}', re.ASCII)
_REVISION_RE = re.compile(r'[0-9a-f]{40,64}', re.ASCII)
_GEN_ID_RE = re.compile(r'lsem_[0-9a-f]{20}', re.ASCII)
_SHARD_ID_RE = re.compile(r'locshard_[0-9a-f]{24}', re.ASCII)
_SHARD_FINAL_NAME_RE = re.compile(r'(locshard_[0-9a-f]{24})\.(usearch|windows\.sqlite3|json)', re.ASCII)
_SHA256_RE = re.compile(r'[0-9a-f]{64}', re.ASCII)
_UNSUPPORTED_DIR_FSYNC_ERRNOS = frozenset(
    err
    for name in ('EINVAL', 'EOPNOTSUPP', 'ENOTSUP')
    if (err := getattr(errno, name, None)) is not None
)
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
    allow_patterns: tuple[str, ...] = DEFAULT_ALLOW_PATTERNS
    ignore_patterns: tuple[str, ...] = DEFAULT_IGNORE_PATTERNS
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
            'allow_patterns': list(self.allow_patterns),
            'ignore_patterns': list(self.ignore_patterns),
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


def _safe_os_error_message(exc: BaseException) -> str:
    """Format an error without leaking OS filesystem paths from OSError.filename."""
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return str(exc) or type(exc).__name__


_MAX_JSON_DEPTH = 128


def _assert_no_surrogates(value: Any, *, context: str = 'value') -> None:
    """Reject unpaired UTF-16 surrogates or excessive nesting depth iteratively."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > _MAX_JSON_DEPTH:
            raise ValueError(f'JSON nesting depth exceeds supported limit in {context}.')
        if isinstance(current, str):
            try:
                current.encode('utf-8')
            except UnicodeEncodeError:
                raise ValueError(f'Invalid UTF-8 text (unpaired surrogate) in {context}.') from None
        elif isinstance(current, dict):
            next_depth = depth + 1
            for k, v in current.items():
                stack.append((k, next_depth))
                stack.append((v, next_depth))
        elif isinstance(current, (list, tuple)):
            next_depth = depth + 1
            for item in current:
                stack.append((item, next_depth))


def _reject_non_finite_json_constant(token: str) -> Any:
    raise ValueError(f'Non-finite JSON constant "{token}" is not allowed in local semantic metadata.')


def _validate_text(
    value: Any,
    label: str,
    *,
    allow_newlines: bool = False,
    require_nonempty: bool = False,
) -> str:
    """Validate strict UTF-8 text and reject ASCII control characters (including DEL)."""
    if not isinstance(value, str):
        raise ValueError(f'{label} must be a string.')
    _assert_no_surrogates(value, context=label)
    if allow_newlines:
        has_ctrl = any((ord(ch) < 32 and ch not in ('\n', '\r', '\t')) or ord(ch) == 127 for ch in value)
    else:
        has_ctrl = any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    if has_ctrl:
        raise ValueError(f'{label} cannot contain control characters.')
    if require_nonempty and not value.strip():
        raise ValueError(f'{label} must be a non-empty string.')
    return value


def _is_valid_candidate_id(candidate_id: Any) -> bool:
    return (
        isinstance(candidate_id, str)
        and bool(_CANDIDATE_ID_RE.fullmatch(candidate_id))
        and '..' not in candidate_id
        and not candidate_id.startswith('.')
    )


def _validate_candidate_id(candidate_id: Any) -> str:
    if not isinstance(candidate_id, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate_id):
        raise ValueError(
            'Local embedding candidate ID must use lowercase letters, digits, dots, hyphens, or underscores.'
        )
    if '..' in candidate_id or candidate_id.startswith('.'):
        raise ValueError('Local embedding candidate ID must not contain path traversal segments.')
    if not _CANDIDATE_ID_RE.fullmatch(candidate_id):
        raise ValueError(
            'Local embedding candidate ID must use lowercase letters, digits, dots, hyphens, or underscores.'
        )
    return candidate_id


def _validate_model_id(model_id: Any) -> str:
    _validate_text(model_id, 'Local embedding model_id', allow_newlines=False, require_nonempty=True)
    cleaned = model_id.strip()
    if len(cleaned) > 200 or '\\' in cleaned or cleaned.startswith('/') or cleaned.endswith('/') or '//' in cleaned:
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


def _validate_device(device: Any) -> str | None:
    if device is None:
        return None
    cleaned = _validate_text(device, 'Local embedding device', allow_newlines=False, require_nonempty=True).strip()
    if len(cleaned) > 64:
        raise ValueError('Local embedding device name is too long.')
    return cleaned


def _lstat_or_none(path: Path, *, context: str) -> os.stat_result | None:
    """Return os.lstat(path), None if missing, or raise ValueError on non-dir/permission/I/O errors."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except NotADirectoryError:
        raise ValueError(f'{context} must be an ordinary directory, not a file or symbolic link.') from None
    except OSError as exc:
        raise ValueError(f'{context} is unreadable ({path.name}): {exc.strerror or type(exc).__name__}') from None


def _require_ordinary_dir_or_missing(path: Path, message: str) -> bool:
    """Return True if `path` exists as an ordinary directory, False if missing; raise ValueError otherwise."""
    st = _lstat_or_none(path, context=message)
    if st is None:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(message)
    return True


def _require_ordinary_file_or_missing(path: Path, message: str) -> bool:
    """Return True if `path` exists as an ordinary regular file, False if missing; raise ValueError otherwise."""
    st = _lstat_or_none(path, context=message)
    if st is None:
        return False
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'{message} (symbolic link not allowed)')
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(message)
    return True


def _is_macos_system_root_alias(path: Path) -> bool:
    """Allow only macOS built-in /var, /tmp, /etc -> private/* root aliases."""
    if sys.platform != 'darwin':
        return False
    if path not in (Path('/var'), Path('/tmp'), Path('/etc')):
        return False
    try:
        return os.readlink(path) == f'private{path}'
    except OSError:
        return False


def _check_ordinary_cache_path(target: Path) -> Path:
    """Validate that `target` and EVERY existing ancestor up to root are ordinary directories.

    Returns the deepest existing ordinary directory (suitable for free-space probing).
    """
    expanded = target.expanduser()
    abs_target = expanded if expanded.is_absolute() else (Path.cwd() / expanded)
    anchor = Path(abs_target.anchor)
    if not anchor.parts:
        raise ValueError('Model cache directory must be an ordinary directory, not a file or symbolic link.')
    cur = anchor
    st_root = _lstat_or_none(cur, context='Model cache directory')
    if st_root is None or stat.S_ISLNK(st_root.st_mode) or not stat.S_ISDIR(st_root.st_mode):
        raise ValueError('Model cache directory must be an ordinary directory, not a file or symbolic link.')
    deepest_existing = cur
    missing_parent = False
    for part in abs_target.parts[1:]:
        if part in ('', '.'):
            continue
        if part == '..':
            if missing_parent:
                raise ValueError('Model cache directory must be an ordinary directory, not a file or symbolic link.')
            cur = cur.parent
            deepest_existing = cur
            continue
        cur = cur / part
        if missing_parent:
            continue
        st = _lstat_or_none(cur, context='Model cache directory')
        if st is None:
            missing_parent = True
            continue
        if stat.S_ISLNK(st.st_mode):
            if _is_macos_system_root_alias(cur):
                deepest_existing = cur
                continue
            raise ValueError('Model cache directory must be an ordinary directory, not a file or symbolic link.')
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError('Model cache directory must be an ordinary directory, not a file or symbolic link.')
        deepest_existing = cur
    return deepest_existing


def _validate_cache_dir(cache_dir: str | Path | None) -> Path | None:
    if cache_dir is None:
        return None
    if isinstance(cache_dir, Path):
        raw = str(cache_dir)
    elif isinstance(cache_dir, str):
        raw = cache_dir
    else:
        raise ValueError('Model cache directory must be a path or string.')
    _validate_text(raw, 'Model cache directory', allow_newlines=False, require_nonempty=True)
    target = Path(raw).expanduser()
    _check_ordinary_cache_path(target)
    return Path(os.path.abspath(str(target)))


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
    _validate_text(spec.license, 'Local embedding candidate licence', allow_newlines=False, require_nonempty=True)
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
    if type(spec.gated) is not bool:
        raise ValueError('Local embedding candidate gated flag must be true or false.')
    if not _is_strict_int(spec.weight_bytes) or spec.weight_bytes < 0:
        raise ValueError('Local embedding candidate weight_bytes must be a nonnegative integer.')
    if not _is_strict_int(spec.estimated_model_memory_bytes) or spec.estimated_model_memory_bytes < 0:
        raise ValueError('Local embedding candidate estimated_model_memory_bytes must be a nonnegative integer.')
    if not _is_strict_int(spec.parameters) or spec.parameters < 0:
        raise ValueError('Local embedding candidate parameters must be a nonnegative integer.')
    for dim in spec.mrl_dimensions:
        if not _is_strict_int(dim) or not 1 <= dim <= spec.dimensions:
            raise ValueError('Local embedding MRL dimensions must be integers in [1, dimensions].')
    if not isinstance(spec.allow_patterns, (tuple, list)) or not spec.allow_patterns:
        raise ValueError('Local embedding candidate allow_patterns must be a non-empty sequence of file patterns.')
    for pat in spec.allow_patterns:
        _validate_text(pat, 'candidate spec allow_pattern', allow_newlines=False, require_nonempty=True)
    if not isinstance(spec.ignore_patterns, (tuple, list)):
        raise ValueError('Local embedding candidate ignore_patterns must be a sequence of file patterns.')
    for pat in spec.ignore_patterns:
        _validate_text(pat, 'candidate spec ignore_pattern', allow_newlines=False, require_nonempty=True)
    if spec.optional_extra is not None:
        _validate_text(spec.optional_extra, 'candidate spec optional_extra', allow_newlines=False, require_nonempty=True)
    for field_name in (
        'architecture', 'model_type', 'pooling', 'weight_format', 'weight_dtype',
        'normalization', 'metric', 'backend', 'languages', 'model_card_url',
    ):
        _validate_text(getattr(spec, field_name), f'candidate spec {field_name}', allow_newlines=False)
    for field_name in ('query_prefix', 'passage_prefix', 'notes'):
        _validate_text(getattr(spec, field_name), f'candidate spec {field_name}', allow_newlines=True)
    return spec


def _spec_from_raw(raw: dict[str, Any]) -> LocalCandidateSpec:
    if not isinstance(raw, dict):
        raise ValueError('Candidate registry entry must be a JSON object.')
    mrl_raw = raw.get('mrl_dimensions') or [raw.get('dimensions')]
    if not isinstance(mrl_raw, list):
        raise ValueError('Candidate mrl_dimensions must be a list of integers.')
    raw_allow = raw.get('allow_patterns')
    if raw_allow is None:
        allow_patterns = DEFAULT_ALLOW_PATTERNS
    elif isinstance(raw_allow, list):
        allow_patterns = tuple(raw_allow)
    else:
        raise ValueError('Candidate allow_patterns must be a list of file patterns.')
    raw_ignore = raw.get('ignore_patterns')
    if raw_ignore is None:
        ignore_patterns = DEFAULT_IGNORE_PATTERNS
    elif isinstance(raw_ignore, list):
        ignore_patterns = tuple(raw_ignore)
    else:
        raise ValueError('Candidate ignore_patterns must be a list of file patterns.')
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
        allow_patterns=allow_patterns,
        ignore_patterns=ignore_patterns,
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
    try:
        raw = json.loads(
            REGISTRY_PATH.read_text(encoding='utf-8'),
            parse_constant=_reject_non_finite_json_constant,
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError('Built-in local embedding candidate registry is unreadable or malformed.') from exc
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


def clear_shard_verification_cache() -> None:
    """Clear the process-local verified shard integrity stamp cache (useful in tests)."""
    with _SHARD_VERIFY_LOCK:
        _VERIFIED_SHARD_CACHE.clear()


@contextlib.contextmanager
def capture_local_search_meta() -> Iterator[dict[str, Any]]:
    """Capture execution metadata from `search_local_candidate` inside the current context."""
    meta: dict[str, Any] = {
        'executed': False,
        'skipped': False,
        'skip_reason': None,
        'usable_works': 0,
        'stale_excluded_works': 0,
    }
    token = _LOCAL_SEARCH_META.set(meta)
    try:
        yield meta
    finally:
        _LOCAL_SEARCH_META.reset(token)


def _offline_token_offsets(text: str) -> list[tuple[int, int]]:
    """Pure-Python, strictly offline Unicode token offsets (zero network or external cache)."""
    if not text:
        return []
    return [(m.start(), m.end()) for m in _OFFLINE_TOKEN_RE.finditer(text)]


def _offline_count_tokens(text: str) -> int:
    """Pure-Python, strictly offline Unicode token counter."""
    return len(_offline_token_offsets(text))


def _default_hf_cache_dir() -> Path:
    """Resolve the default Hugging Face Hub cache directory matching huggingface_hub precedence."""
    env_hub = os.environ.get('HF_HUB_CACHE') or os.environ.get('HUGGINGFACE_HUB_CACHE')
    if env_hub:
        return Path(env_hub).expanduser()
    env_home = os.environ.get('HF_HOME')
    if env_home:
        return Path(env_home).expanduser() / 'hub'
    xdg_cache = os.environ.get('XDG_CACHE_HOME')
    if xdg_cache:
        return Path(xdg_cache).expanduser() / 'huggingface' / 'hub'
    return Path.home() / '.cache' / 'huggingface' / 'hub'


def _resolve_hf_cache_dir(cache_dir: str | Path | None = None) -> tuple[Path, Path]:
    """Validate and resolve the target HF Hub cache directory and its deepest existing directory."""
    validated_cache = _validate_cache_dir(cache_dir)
    if validated_cache is not None:
        probe = _check_ordinary_cache_path(validated_cache)
        return validated_cache, probe
    raw_default = _default_hf_cache_dir()
    probe = _check_ordinary_cache_path(raw_default)
    return Path(os.path.abspath(str(raw_default))), probe


def _snapshot_download_kwargs(
    spec: LocalCandidateSpec,
    *,
    local_files_only: bool,
    target_cache: Path,
) -> dict[str, Any]:
    """Consistent snapshot_download arguments across download, offline check, and model load."""
    return {
        'repo_id': spec.model_id,
        'revision': spec.revision,
        'local_files_only': local_files_only,
        'cache_dir': str(target_cache),
        'allow_patterns': list(spec.allow_patterns),
        'ignore_patterns': list(spec.ignore_patterns),
    }


def _resolve_cached_snapshot(spec: LocalCandidateSpec, *, cache_dir: str | Path | None = None) -> Path | None:
    """Check strictly offline whether the pinned revision snapshot already exists locally."""
    target_cache, _ = _resolve_hf_cache_dir(cache_dir)
    if not _package_available('huggingface_hub'):
        return None
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        return None
    kwargs = _snapshot_download_kwargs(spec, local_files_only=True, target_cache=target_cache)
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
    target_cache, probe = _resolve_hf_cache_dir(cache_dir)
    # Check free space on the actual Hub cache volume BEFORE contacting Hugging Face Hub.
    estimated_peak = int(math.ceil(spec.weight_bytes * _DOWNLOAD_PEAK_MULTIPLIER))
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
            reassurance='Nothing was downloaded.',
        )

    from huggingface_hub import snapshot_download

    kwargs = _snapshot_download_kwargs(spec, local_files_only=False, target_cache=target_cache)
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
        'allow_patterns': list(spec.allow_patterns),
        'ignore_patterns': list(spec.ignore_patterns),
        'cache_dir': str(target_cache),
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
    if getattr(encoder, 'candidate_id', None) != spec.id:
        raise ValueError(
            f'Local encoder candidate_id ({getattr(encoder, "candidate_id", None)}) does not match "{spec.id}".'
        )
    if getattr(encoder, 'model_id', None) != spec.model_id:
        raise ValueError(
            f'Local encoder model_id ({getattr(encoder, "model_id", None)}) does not match "{spec.model_id}".'
        )
    enc_dim = getattr(encoder, 'dimensions', None)
    if not _is_strict_int(enc_dim) or enc_dim != spec.dimensions:
        raise ValueError(
            f'Local encoder dimensions ({enc_dim}) do not match '
            f'candidate "{spec.id}" ({spec.dimensions}).'
        )
    enc_max_seq = getattr(encoder, 'max_seq_length', None)
    if not _is_strict_int(enc_max_seq) or enc_max_seq < 64:
        raise ValueError(f'Local encoder max_seq_length must be an integer >= 64 for candidate "{spec.id}".')
    if getattr(encoder, 'revision', None) != spec.revision:
        raise ValueError(
            f'Local encoder revision does not match candidate "{spec.id}" pinned revision ({spec.revision}).'
        )
    _validate_text(getattr(encoder, 'device', None), 'Local encoder device', allow_newlines=False, require_nonempty=True)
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
        validated_device = _validate_device(device)
        validated_cache = _validate_cache_dir(cache_dir)
        self.candidate_id = spec.id
        self.model_id = spec.model_id
        self.revision = spec.revision
        self.dimensions = spec.dimensions
        self.max_seq_length = spec.max_seq_length
        self._requested_device = validated_device
        self._cache_dir = str(validated_cache) if validated_cache is not None else None
        self.device = validated_device or 'auto'
        self._model = None

    def _load(self) -> Any:
        if self._model is not None:
            return self._model
        key = (self.model_id, self.revision, self._requested_device, self._cache_dir)
        with _REGISTRY_LOCK:
            cached = _ST_MODEL_CACHE.get(key)
            if cached is not None:
                self._model, self.device, self.max_seq_length = cached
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

        target_cache, _ = _resolve_hf_cache_dir(self._cache_dir)
        dl_kwargs = _snapshot_download_kwargs(self.spec, local_files_only=True, target_cache=target_cache)
        try:
            snapshot_dir = snapshot_download(**dl_kwargs)
        except Exception:
            raise LocalModelNotDownloadedError(
                f'Local embedding model "{self.model_id}" (pinned revision {self.revision[:12]}) '
                f'is not downloaded locally. Nothing was downloaded automatically. '
                f'Run `library local-embed download {self.candidate_id} --confirm-download` first.'
            ) from None

        mps_backend = getattr(getattr(torch, 'backends', None), 'mps', None)
        resolved_device = self._requested_device or ('mps' if (mps_backend is not None and mps_backend.is_available()) else 'cpu')
        if resolved_device == 'cpu':
            torch.set_num_threads(min(6, os.cpu_count() or 4))
        model = SentenceTransformer(
            str(snapshot_dir),
            device=resolved_device,
            trust_remote_code=False,
            local_files_only=True,
        )
        raw_max_seq = getattr(model, 'max_seq_length', self.spec.max_seq_length)
        runtime_max_seq = min(
            self.spec.max_seq_length,
            int(raw_max_seq) if (_is_strict_int(raw_max_seq) and raw_max_seq > 0) else self.spec.max_seq_length,
        )
        model.max_seq_length = runtime_max_seq
        with _REGISTRY_LOCK:
            _ST_MODEL_CACHE[key] = (model, resolved_device, runtime_max_seq)
        self._model = model
        self.device = resolved_device
        self.max_seq_length = runtime_max_seq
        return model

    def count_tokens(self, text: str) -> int:
        tokenizer = self._load().tokenizer
        return len(tokenizer(text, truncation=False)['input_ids'])

    def token_offsets(self, text: str) -> list[tuple[int, int]]:
        tokenizer = self._load().tokenizer
        try:
            encoded = tokenizer(text, add_special_tokens=False, return_offsets_mapping=True, truncation=False)
        except NotImplementedError:
            return _offline_token_offsets(text)
        offsets = encoded.get('offset_mapping')
        if offsets is None:
            return _offline_token_offsets(text)
        return [(int(a), int(b)) for a, b in offsets if int(b) > int(a)]

    def _check_limit(self, formatted: Sequence[str]) -> None:
        tokenizer = self._load().tokenizer
        effective_limit = self.max_seq_length
        for text in formatted:
            if len(tokenizer(text, truncation=False)['input_ids']) > effective_limit:
                raise ValueError(
                    f'Input exceeds "{self.candidate_id}" max sequence length ({effective_limit} tokens); '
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
    _require_ordinary_dir_or_missing(state, 'Local semantic storage requires an ordinary .library directory.')
    semantic = state / 'semantic'
    _require_ordinary_dir_or_missing(semantic, 'Local semantic storage requires an ordinary semantic directory.')
    base = semantic / 'local-candidates'
    _require_ordinary_dir_or_missing(base, 'Local semantic storage requires an ordinary local-candidates directory.')
    if candidate_id is None:
        return base
    cid = _validate_candidate_id(candidate_id)
    target = base / cid
    _require_ordinary_dir_or_missing(target, f'Local semantic storage for "{cid}" must be an ordinary directory.')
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
        st = _lstat_or_none(probe, context='Local semantic artifact path')
        if st is not None and stat.S_ISLNK(st.st_mode):
            raise ValueError('Local semantic artifact path must not be a symbolic link.')
    resolved = (root / rel).resolve()
    if root.resolve() not in resolved.parents:
        raise ValueError('Local semantic artifact path escapes its candidate directory.')
    return resolved


def _open_regular_nofollow(path: Path, flags: int, mode: int = 0o600) -> int:
    """Atomically open an ordinary regular file without following symlinks or blocking on FIFOs."""
    open_flags = flags | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, open_flags, mode)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
            raise ValueError(f'Local semantic path must be an ordinary regular file: {path.name}') from None
        if exc.errno in (errno.EACCES, errno.EPERM):
            raise ValueError(f'Local semantic path is unreadable ({path.name}): {exc.strerror or type(exc).__name__}') from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'Local semantic path must be an ordinary regular file: {path.name}')
    except Exception:
        os.close(fd)
        raise
    return fd


def _ensure_private_file_mode(path: Path) -> None:
    """Set owner-only 0o600 permissions on an ordinary regular file without following symlinks."""
    fd = _open_regular_nofollow(path, os.O_RDONLY)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _fsync_file(path: Path) -> None:
    """Flush a regular file's bytes and metadata to disk without following symlinks."""
    fd = _open_regular_nofollow(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    """Flush directory entry changes (mkdir/rename/unlink) without following symlinks."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_DIRECTORY', 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f'Local semantic path must be an ordinary directory: {path.name}') from None
        raise
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
            raise
    finally:
        os.close(fd)


def _mkdir_ordinary_chain(path: Path) -> bool:
    """Create `path` and missing parents as ordinary dirs, fsyncing every newly created level."""
    missing: list[Path] = []
    cur = path
    while True:
        st = _lstat_or_none(cur, context='Local semantic directory')
        if st is not None:
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise ValueError(f'Local semantic directory must be an ordinary directory: {cur.name}')
            break
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            raise ValueError(f'Local semantic directory must be an ordinary directory: {cur.name}')
        cur = parent
    if not missing:
        return False
    for folder in reversed(missing):
        folder.mkdir(exist_ok=True)
        _fsync_dir(folder.parent)
        _fsync_dir(folder)
    return True


def _sha256_file(path: Path) -> str:
    """Stream lowercase 64-hex SHA-256 of an ordinary regular file without following symlinks."""
    fd = _open_regular_nofollow(path, os.O_RDONLY)
    with os.fdopen(fd, 'rb') as stream:
        h = hashlib.sha256()
        for chunk in iter(lambda: stream.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def _read_json_strict_dict(path: Path) -> dict[str, Any] | None:
    """Return parsed dict, None if missing, or raise ValueError if symlink/non-file/malformed/surrogate."""
    try:
        fd = _open_regular_nofollow(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f'Local semantic metadata is unreadable ({path.name}): {_safe_os_error_message(exc)}') from None
    try:
        with os.fdopen(fd, 'rb') as stream:
            raw_text = stream.read().decode('utf-8')
        parsed = json.loads(raw_text, parse_constant=_reject_non_finite_json_constant)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f'Local semantic metadata is unreadable ({path.name}).') from exc
    if not isinstance(parsed, dict):
        raise ValueError(f'Local semantic metadata must be a JSON object ({path.name}).')
    _assert_no_surrogates(parsed, context=f'metadata ({path.name})')
    return parsed


def parse_local_candidate_engine(engine: Any) -> str | None:
    """Return validated candidate ID when engine is `local:<candidate_id>`, else None."""
    if not isinstance(engine, str) or not engine.startswith('local:'):
        return None
    candidate_id = engine.split(':', 1)[1]
    return get_candidate(candidate_id).id


def restricted_local_settings(state: Path) -> dict[str, Any]:
    """Read and strictly validate per-library restricted-source local semantic settings."""
    state_path = Path(state)
    if not _require_ordinary_dir_or_missing(state_path, 'Library state directory must be an ordinary directory.'):
        return {'enabled': False, 'candidate_id': None, 'updated_at': None}
    config = _read_json_strict_dict(state_path / 'config.json')
    if config is None:
        return {'enabled': False, 'candidate_id': None, 'updated_at': None}
    if 'restricted_local_semantic' not in config:
        return {'enabled': False, 'candidate_id': None, 'updated_at': None}
    saved = config['restricted_local_semantic']
    if not isinstance(saved, dict):
        raise ValueError('Restricted local semantic settings must be a JSON object.')
    enabled = saved.get('enabled', False)
    if type(enabled) is not bool:
        raise ValueError('Restricted local semantic enabled setting must be true or false.')
    raw_cid = saved.get('candidate_id')
    if raw_cid is None:
        cid = None
    else:
        cid = get_candidate(raw_cid).id
    if enabled and cid is None:
        raise ValueError('Restricted local semantic settings require a valid candidate_id when enabled.')
    updated_at = saved.get('updated_at')
    if updated_at is not None:
        if not isinstance(updated_at, str):
            raise ValueError('Restricted local semantic updated_at must be a timestamp string or null.')
        _assert_no_surrogates(updated_at, context='restricted local semantic updated_at')
    return {
        'enabled': enabled,
        'candidate_id': cid,
        'updated_at': updated_at,
    }


def configure_restricted_local(
    lib,
    candidate_id: str | None = None,
    *,
    enabled: bool = True,
    locked: bool = False,
) -> dict[str, Any]:
    """Configure on-device local semantic search for local-only sources without touching paid consent."""
    if type(enabled) is not bool:
        raise ValueError('Restricted local semantic enabled flag must be true or false.')
    spec = get_candidate(candidate_id) if candidate_id is not None else None
    state_path = Path(lib.state)
    _ensure_ordinary_hierarchy(lib)
    _require_ordinary_file_or_missing(state_path / 'writer.lock', 'Library writer lock must be an ordinary regular file.')
    with (contextlib.nullcontext() if locked else writer(lib.state)):
        from .ai_permissions import local_only_work_ids
        from .public_config import is_semantic_approved, validate_semantic_config
        from .semantic_library import _validate_engine, refresh_acquisition_statuses
        config = _read_json_strict_dict(state_path / 'config.json') or {}
        if 'semantic' in config and not isinstance(config['semantic'], dict):
            raise ValueError('Library semantic configuration must be a JSON object.')
        sem_cfg = validate_semantic_config(config.get('semantic', {}))
        if is_semantic_approved(sem_cfg):
            _validate_engine(sem_cfg.get('engine'))
        current = restricted_local_settings(state_path)
        next_cid = spec.id if spec is not None else current['candidate_id']
        if enabled and not next_cid:
            raise ValueError(
                'Provide a local embedding candidate ID to enable on-device semantic search for local-only sources.'
            )
        cat_path = state_path / 'catalog.json'
        has_catalog = _require_ordinary_file_or_missing(cat_path, 'Library catalog must be an ordinary regular file.')
        cat = lib._catalog() if has_catalog else None
        # Validate AI permission store and catalog readability BEFORE mutating config.json.
        local_only_work_ids(lib, catalog=cat)
        config['restricted_local_semantic'] = {
            'enabled': enabled,
            'candidate_id': next_cid,
            'updated_at': now(),
        }
        atomic_json(state_path / 'config.json', config)
        if has_catalog and cat is not None:
            if refresh_acquisition_statuses(lib, cat):
                atomic_json(cat_path, cat)
        _fsync_dir(state_path)
    return restricted_local_status(lib)


def disable_restricted_local(lib) -> dict[str, Any]:
    """Disable on-device restricted-source semantic search while preserving shards and local cache."""
    return configure_restricted_local(lib, enabled=False)


@contextlib.contextmanager
def _candidate_reader(cand_root: Path, *, create: bool = False):
    """Shared reader lock preventing compaction from removing shards while queries run.

    When `create=False` (default for read-only inspection and search), NEVER creates
    `cand_root` or `readers.lock`, and opens `readers.lock` strictly read-only (`O_RDONLY`)
    so read-only volumes and interrupted first builds incur zero filesystem writes.
    Yields `True` when a readable state exists (with `LOCK_SH` held whenever `readers.lock`
    is present), or `False` when no published candidate state exists yet.
    """
    exists = _require_ordinary_dir_or_missing(
        cand_root, 'Local semantic candidate directory must be an ordinary directory.'
    )
    if not exists:
        if not create:
            yield False
            return
        _mkdir_ordinary_chain(cand_root)
    lock_path = cand_root / 'readers.lock'
    existed_lock = _require_ordinary_file_or_missing(
        lock_path, 'Local semantic path must be an ordinary regular file: readers.lock'
    )
    if not create:
        if not existed_lock:
            # Never create readers.lock during read-only inspection or search.
            # Publication always creates readers.lock before current.json; if current.json
            # is absent (e.g. interrupted first build), treat as unbuilt with zero writes.
            if _lstat_or_none(cand_root / 'current.json', context='Local semantic pointer') is None:
                yield False
                return
            yield True
            return
        try:
            fd = _open_regular_nofollow(lock_path, os.O_RDONLY)
        except FileNotFoundError:
            yield False
            return
        with os.fdopen(fd, 'rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            try:
                yield True
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
        return

    fd = _open_regular_nofollow(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    if not existed_lock:
        try:
            os.fchmod(fd, 0o600)
        except Exception:
            os.close(fd)
            raise
    with os.fdopen(fd, 'r+') as lock:
        if not existed_lock:
            _fsync_dir(cand_root)
        fcntl.flock(lock, fcntl.LOCK_SH)
        try:
            yield True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


@contextlib.contextmanager
def _candidate_writer(folder: Path):
    """Exclusive writer lock on an ordinary `writer.lock` without following symlinks."""
    exists = _require_ordinary_dir_or_missing(
        folder, f'Local semantic directory must be an ordinary directory: {folder.name}'
    )
    if not exists:
        _mkdir_ordinary_chain(folder)
    lock_path = folder / 'writer.lock'
    existed_lock = _require_ordinary_file_or_missing(
        lock_path, 'Local semantic path must be an ordinary regular file: writer.lock'
    )
    fd = _open_regular_nofollow(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    if not existed_lock:
        try:
            os.fchmod(fd, 0o600)
        except Exception:
            os.close(fd)
            raise
    with os.fdopen(fd, 'r+') as lock:
        if not existed_lock:
            _fsync_dir(folder)
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _ensure_readers_lock_file(cand_root: Path) -> None:
    """Create the ordinary `readers.lock` sentinel inside an existing candidate directory."""
    lock_path = cand_root / 'readers.lock'
    existed = _require_ordinary_file_or_missing(
        lock_path, 'Local semantic path must be an ordinary regular file: readers.lock'
    )
    fd = _open_regular_nofollow(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not existed:
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    if not existed:
        _fsync_dir(cand_root)


# ---------------------------------------------------------------------------
# ADR 0009 pre-build / pre-deletion ownership journals for local candidates
# ---------------------------------------------------------------------------

def _local_op_path(cand_root: Path, kind: str, identity: str) -> Path:
    return cand_root / 'operations' / f'{kind}-{identity}.json'


def _local_op_pattern(kind: Any):
    if kind == 'generation':
        return _GEN_ID_RE
    if kind == 'shard':
        return _SHARD_ID_RE
    return None


def _begin_local_op(
    cand_root: Path,
    kind: str,
    identity: str,
    *,
    action: str = 'build',
    scope: str | None = None,
) -> dict[str, Any]:
    """Persist an ownership journal BEFORE creating or deleting local candidate artifacts."""
    pattern = _local_op_pattern(kind)
    if pattern is None or not isinstance(identity, str) or not pattern.fullmatch(identity) or action not in {'build', 'delete'}:
        raise ValueError('Invalid local semantic operation identity.')
    if scope is not None and (kind != 'shard' or scope not in {'final', 'all'}):
        raise ValueError('Invalid local semantic operation scope.')
    op: dict[str, Any] = {'version': 1, 'kind': kind, 'identity': identity, 'action': action}
    if kind == 'shard':
        op['scope'] = scope if scope is not None else ('all' if action == 'build' else 'final')
    folder = cand_root / 'operations'
    folder_exists = _require_ordinary_dir_or_missing(
        folder, 'Local semantic operations require an ordinary directory.'
    )
    if not folder_exists:
        folder.mkdir(parents=True, exist_ok=True)
        _fsync_dir(cand_root)
    path = _local_op_path(cand_root, kind, identity)
    _require_ordinary_file_or_missing(path, 'Local semantic operation journal must be an ordinary file.')
    atomic_json(path, op)
    _fsync_dir(folder)
    return op


def _finish_local_op(cand_root: Path, kind: str, identity: str) -> None:
    path = _local_op_path(cand_root, kind, identity)
    if not _require_ordinary_dir_or_missing(
        path.parent, 'Local semantic operations require an ordinary directory.'
    ):
        return
    if _require_ordinary_file_or_missing(path, 'Local semantic operation journal must be an ordinary file.'):
        path.unlink(missing_ok=True)
        _fsync_dir(path.parent)


def _read_local_ops(cand_root: Path) -> tuple[dict[tuple[str, str], dict[str, Any]], list[str]]:
    folder = cand_root / 'operations'
    if not _require_ordinary_dir_or_missing(folder, 'Local semantic operations require an ordinary directory.'):
        return {}, []
    ops: dict[tuple[str, str], dict[str, Any]] = {}
    skipped: list[str] = []
    try:
        entries_cm = os.scandir(folder)
    except OSError as exc:
        raise ValueError(f'Local semantic operations directory is unreadable: {exc.strerror or type(exc).__name__}') from None
    with entries_cm as entries:
        for entry in entries:
            path = Path(entry.path)
            try:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    raise ValueError('Not an ordinary operation journal.')
                info = _read_json_strict_dict(path)
                if not info:
                    raise ValueError('Missing operation journal.')
                kind, identity = info.get('kind'), info.get('identity')
                pattern = _local_op_pattern(kind)
                action = info.get('action')
                if (
                    info.get('version') != 1
                    or pattern is None
                    or not isinstance(identity, str)
                    or not pattern.fullmatch(identity)
                    or action not in {'build', 'delete'}
                    or path != _local_op_path(cand_root, kind, identity)
                ):
                    raise ValueError('Invalid operation journal fields.')
                if kind == 'shard' and info.get('scope') not in {'final', 'all'}:
                    raise ValueError('Invalid shard operation journal scope.')
                ops[(kind, identity)] = info
            except (OSError, ValueError):
                skipped.append(str(path))
    return ops, skipped


def _shard_files_for_scope(shards_dir: Path, shard_id: str, *, scope: str = 'final') -> list[Path]:
    final_files = [
        shards_dir / f'{shard_id}.usearch',
        shards_dir / f'{shard_id}.windows.sqlite3',
        shards_dir / f'{shard_id}.windows.sqlite3-journal',
        shards_dir / f'{shard_id}.json',
    ]
    if scope == 'final':
        return final_files
    return [
        shards_dir / f'{shard_id}.pending.usearch',
        shards_dir / f'{shard_id}.pending.windows.sqlite3',
        shards_dir / f'{shard_id}.pending.windows.sqlite3-journal',
        *final_files,
    ]


def _normalize_work_ids(work_ids: Sequence[str] | set[str] | frozenset[str] | None) -> list[str] | None:
    """Strictly validate and normalize an optional collection of work IDs."""
    if work_ids is None:
        return None
    if isinstance(work_ids, (str, bytes, bytearray)) or not isinstance(work_ids, (list, tuple, set, frozenset)):
        raise ValueError('work_ids must be a list or sequence of work ID strings.')
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in work_ids:
        _validate_text(raw, 'work_id', allow_newlines=False, require_nonempty=True)
        wid = raw.strip()
        if wid not in seen:
            seen.add(wid)
            cleaned.append(wid)
    if not cleaned:
        raise ValueError('Provide at least one valid work ID when scoping local semantic indexing.')
    return sorted(cleaned)


def _normalize_allowed_file_ids(
    allowed_file_ids: Sequence[str] | set[str] | frozenset[str] | None,
) -> list[str] | None:
    """Strictly validate and normalize an optional collection of authorized source file IDs."""
    if allowed_file_ids is None:
        return None
    if isinstance(allowed_file_ids, (str, bytes, bytearray)) or not isinstance(
        allowed_file_ids, (list, tuple, set, frozenset)
    ):
        raise ValueError('allowed_file_ids must be a list or sequence of file ID strings.')
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in allowed_file_ids:
        _validate_text(raw, 'file_id', allow_newlines=False, require_nonempty=True)
        fid = raw.strip()
        if fid not in seen:
            seen.add(fid)
            cleaned.append(fid)
    return sorted(cleaned)


def _normalize_source_bindings(
    source_bindings: dict[str, dict[str, Any]] | None,
    allowed_file_ids: list[str] | None,
) -> dict[str, dict[str, str]] | None:
    """Strictly validate optional hash-bound file authorizations for scoped local indexing."""
    if source_bindings is None:
        return None
    if allowed_file_ids is None:
        raise ValueError('Hash-bound semantic sources require an explicit file scope.')
    if not isinstance(source_bindings, dict) or set(source_bindings) != set(allowed_file_ids):
        raise ValueError('Every authorized semantic source needs its original hash binding.')
    normalized: dict[str, dict[str, str]] = {}
    for fid in allowed_file_ids:
        binding = source_bindings.get(fid)
        if not isinstance(binding, dict):
            raise ValueError('Every authorized semantic source needs its original hash binding.')
        sha = binding.get('sha256')
        _validate_text(sha, 'source binding sha256', allow_newlines=False, require_nonempty=True)
        normalized[fid] = {'sha256': sha.strip()}
    return normalized


def _open_local_cache(cand_root: Path) -> sqlite3.Connection:
    folder = cand_root / 'cache'
    folder_exists = _require_ordinary_dir_or_missing(
        folder, 'Local semantic cache directory must be an ordinary directory.'
    )
    if not folder_exists:
        folder.mkdir(parents=True, exist_ok=True)
        _fsync_dir(cand_root)
        _fsync_dir(folder)
    db_path = folder / 'content.sqlite3'
    sidecars = (
        folder / 'content.sqlite3-wal',
        folder / 'content.sqlite3-shm',
        folder / 'content.sqlite3-journal',
    )
    created_db = not _require_ordinary_file_or_missing(
        db_path, f'Local semantic cache file must be an ordinary file: {db_path.name}'
    )
    for sidecar in sidecars:
        _require_ordinary_file_or_missing(
            sidecar, f'Local semantic cache file must be an ordinary file: {sidecar.name}'
        )
    db_fd = _open_regular_nofollow(db_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if created_db:
            os.fchmod(db_fd, 0o600)
    finally:
        os.close(db_fd)
    if created_db:
        _fsync_dir(folder)
    db = open_sqlite(db_path)
    try:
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
        for sidecar in sidecars:
            if sidecar.exists() and _plain(sidecar):
                _ensure_private_file_mode(sidecar)
    except Exception:
        db.close()
        raise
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
    tok_id = f'{spec.model_id}@{spec.revision}' if has_custom_tok else OFFLINE_TOKENIZER_REVISION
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
        try:
            return json.loads(saved[0], parse_constant=_reject_non_finite_json_constant)
        except (json.JSONDecodeError, RecursionError, TypeError) as exc:
            raise ValueError('Local semantic segmentation cache entry is malformed.') from exc

    if has_custom_tok:
        count_fn = encoder.count_tokens
        offsets_fn = encoder.token_offsets
    else:
        count_fn = _offline_count_tokens
        offsets_fn = _offline_token_offsets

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

def _compute_work_fingerprint(
    work_id: str,
    title: str,
    file_hashes: dict[str, str],
    passages_sha256: str,
) -> str:
    hasher = hashlib.sha256()
    hasher.update(json.dumps({'work_id': work_id, 'title': title}, sort_keys=True).encode('utf-8'))
    for fid in sorted(file_hashes):
        hasher.update(f'\0file:{fid}:{file_hashes[fid]}'.encode('utf-8'))
    hasher.update(b'\0passages_sha256:')
    hasher.update(passages_sha256.encode('ascii'))
    return hasher.hexdigest()


def _estimate_passage_windows(
    text: str,
    window_max_tokens: int,
    window_overlap_tokens: int = 0,
) -> int:
    """Conservative language-agnostic window bound covering ASCII, European, and CJK/multilingual text."""
    utf8_bytes = len(text.encode('utf-8'))
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_bytes = utf8_bytes - ascii_chars
    # ASCII averages ~3+ bytes/token; multibyte UTF-8 (e.g. CJK/BPE) can reach up to 1 token/byte.
    est_tokens = (ascii_chars / 3.0) + float(non_ascii_bytes)
    header_allowance = min(96, max(24, window_max_tokens // 4)) + 12
    stride = max(16, window_max_tokens - header_allowance - window_overlap_tokens)
    return max(1, int(math.ceil(est_tokens / stride)))


def _stream_work_passages(
    db,
    work_id: str,
    files_cat: dict[str, Any],
    *,
    allowed_file_ids: set[str] | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream eligible passages for one work directly from its shard without materializing the corpus."""
    if getattr(db, 'is_sharded', False):
        target_db = db.shard_for_work(work_id)
        cursor = target_db.execute(
            'SELECT id, section_id, heading, text, data '
            'FROM passages '
            'WHERE boilerplate = 0 AND length(trim(text)) > 0 '
            'ORDER BY ordinal'
        )
    else:
        cursor = db.execute(
            'SELECT id, section_id, heading, text, data '
            'FROM passages '
            'WHERE work_id = ? AND boilerplate = 0 AND length(trim(text)) > 0 '
            'ORDER BY ordinal',
            (work_id,),
        )
    for row in cursor:
        try:
            data = json.loads(row['data'], parse_constant=_reject_non_finite_json_constant)
        except (json.JSONDecodeError, RecursionError, TypeError) as exc:
            raise ValueError('Exact index passage metadata is malformed.') from exc
        fids = [str(fid) for fid in data.get('file_ids') or []]
        if not fids:
            continue
        if allowed_file_ids is not None and any(fid not in allowed_file_ids for fid in fids):
            continue
        if any(
            not files_cat.get(fid, {}).get('available')
            or files_cat.get(fid, {}).get('state') != 'ready'
            for fid in fids
        ):
            continue
        yield {
            'id': str(row['id']),
            'section_id': str(row['section_id']),
            'heading': str(row['heading'] or ''),
            'text': str(row['text']),
            'file_ids': fids,
        }


def _resolve_build_scope(
    lib,
    *,
    work_ids: Sequence[str] | None = None,
    local_only: bool = False,
    allowed_file_ids: Sequence[str] | None = None,
) -> tuple[str, list[str] | None, bool]:
    """Resolve and validate build scope (`whole library`, `selected works`, `local-only works`, or `approved intake`)."""
    if type(local_only) is not bool:
        raise ValueError('local_only must be true or false.')
    if allowed_file_ids is not None:
        if local_only:
            raise ValueError('Do not combine --local-only with an intake file scope; choose one scope.')
        if work_ids is not None:
            raise ValueError('Do not combine --work-id with an intake file scope; choose one scope.')
        _normalize_allowed_file_ids(allowed_file_ids)
        return 'approved intake', None, True
    if local_only and work_ids is not None:
        raise ValueError('Do not combine --local-only with --work-id; choose one scope.')
    if local_only:
        from .ai_permissions import local_only_work_ids
        return RESTRICTED_LOCAL_SCOPE, sorted(local_only_work_ids(lib)), True
    normalized = _normalize_work_ids(work_ids)
    return ('whole library' if normalized is None else 'selected works'), normalized, False


def _collect_work_inputs(
    lib,
    *,
    work_ids: Sequence[str] | None = None,
    allow_empty_work_ids: bool = False,
    allowed_file_ids: Sequence[str] | None = None,
    source_bindings: dict[str, dict[str, Any]] | None = None,
    include_text: bool = True,
    window_max_tokens: int | None = None,
    window_overlap_tokens: int = 0,
) -> tuple[str, dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Stream eligible per-work metadata/passages and source bindings directly from requested exact shards."""
    active = lib._active()
    exact_gen = active.get('generation')
    if not isinstance(exact_gen, str) or not exact_gen:
        raise ValueError('Build the exact-text index first (`library sync --exact`) before local semantic indexing.')
    catalog = lib._catalog()
    files_cat = catalog.get('files', {})
    works_cat = catalog.get('works', {})

    normalized_allowed = _normalize_allowed_file_ids(allowed_file_ids)
    normalized_bindings = _normalize_source_bindings(source_bindings, normalized_allowed)
    allowed_set: set[str] | None = None

    if normalized_allowed is not None:
        if work_ids is not None:
            raise ValueError('Do not combine work_ids with allowed_file_ids; choose one scope.')
        allowed_set = set(normalized_allowed)
        wanted_works: set[str] | None = set()
        for fid in normalized_allowed:
            frec = files_cat.get(fid)
            if not isinstance(frec, dict):
                raise ValueError('An authorized semantic source is no longer in the catalog.')
            if normalized_bindings is not None:
                if (
                    not frec.get('available')
                    or frec.get('state') != 'ready'
                    or str(frec.get('sha256') or '') != normalized_bindings[fid]['sha256']
                ):
                    raise ValueError(
                        'An authorized semantic source changed after selection; no expanded source bytes were indexed.'
                    )
            if frec.get('available') and frec.get('state') == 'ready':
                fwid = frec.get('work_id')
                if isinstance(fwid, str) and fwid:
                    wanted_works.add(fwid)
    elif allow_empty_work_ids and isinstance(work_ids, (list, tuple, set, frozenset)) and len(work_ids) == 0:
        normalized_work_ids: list[str] | None = []
        wanted_works = set()
    else:
        normalized_work_ids = _normalize_work_ids(work_ids)
        wanted_works = None
        if normalized_work_ids is not None:
            unknown = [wid for wid in normalized_work_ids if wid not in works_cat]
            if unknown:
                raise ValueError(f'Unknown work ID for local semantic indexing: {", ".join(sorted(unknown))}.')
            wanted_works = set(normalized_work_ids)

    works_passages: dict[str, dict[str, Any]] = {}
    used_files: dict[str, dict[str, Any]] = {}
    if wanted_works is not None and not wanted_works:
        return exact_gen, works_passages, used_files

    def _consume_rows(rows_iter, *, exact_shard_id: str | None = None) -> None:
        for row in rows_iter:
            wid = str(row['work_id'])
            if wanted_works is not None and wid not in wanted_works:
                continue
            try:
                data = json.loads(row['data'], parse_constant=_reject_non_finite_json_constant)
            except (json.JSONDecodeError, RecursionError, TypeError) as exc:
                raise ValueError('Exact index passage metadata is malformed.') from exc
            fids = [str(fid) for fid in data.get('file_ids') or []]
            if not fids:
                continue
            if allowed_set is not None and any(fid not in allowed_set for fid in fids):
                continue
            if any(
                not files_cat.get(fid, {}).get('available')
                or files_cat.get(fid, {}).get('state') != 'ready'
                for fid in fids
            ):
                continue
            bucket = works_passages.get(wid)
            if bucket is None:
                bucket = {
                    'work_id': wid,
                    'title': str(row['title'] or ''),
                    'file_hashes': {},
                    'text_bytes': 0,
                    'passage_count': 0,
                    '_passage_hasher': hashlib.sha256(),
                }
                if exact_shard_id is not None:
                    bucket['exact_shard_id'] = exact_shard_id
                if include_text:
                    bucket['passages'] = []
                if window_max_tokens is not None:
                    bucket['estimated_windows'] = 0
                works_passages[wid] = bucket
            pid = str(row['id'])
            sec_id = str(row['section_id'])
            heading = str(row['heading'] or '')
            text_str = str(row['text'])
            bucket['_passage_hasher'].update(
                f'\0p:{pid}:{sec_id}:{heading}\0{text_str}'.encode('utf-8')
            )
            bucket['text_bytes'] += len(text_str.encode('utf-8'))
            bucket['passage_count'] += 1
            if window_max_tokens is not None:
                bucket['estimated_windows'] += _estimate_passage_windows(
                    text_str, window_max_tokens, window_overlap_tokens
                )
            if include_text:
                bucket['passages'].append({
                    'id': pid,
                    'section_id': sec_id,
                    'heading': heading,
                    'text': text_str,
                    'file_ids': fids,
                })
            for fid in fids:
                sha = str(files_cat[fid].get('sha256') or '')
                bucket['file_hashes'][fid] = sha
                used_files[fid] = {'sha256': sha}

    with lib._db() as db:
        if getattr(db, 'is_sharded', False):
            target_order = (
                [w for w in db.work_order if w in wanted_works]
                if wanted_works is not None
                else list(db.work_order)
            )
            manifest_works = getattr(db, 'manifest', {}).get('works', {})
            for wid, shard_db in db.iter_work_shards(target_order):
                esid = manifest_works.get(wid, {}).get('shard_id')
                cursor = shard_db.execute(
                    'SELECT p.id, p.work_id, p.section_id, p.heading, p.text, p.data, w.title '
                    'FROM passages p JOIN works w ON w.id = p.work_id '
                    'WHERE p.boilerplate = 0 AND length(trim(p.text)) > 0 '
                    'ORDER BY p.ordinal'
                )
                _consume_rows(cursor, exact_shard_id=str(esid) if isinstance(esid, str) and esid else None)
        else:
            cursor = db.execute(
                'SELECT p.id, p.work_id, p.section_id, p.heading, p.text, p.data, w.title '
                'FROM passages p JOIN works w ON w.id = p.work_id '
                'WHERE p.boilerplate = 0 AND length(trim(p.text)) > 0 '
                'ORDER BY p.work_id, p.ordinal'
            )
            _consume_rows(cursor)

    for wid, bucket in works_passages.items():
        passages_sha256 = bucket.pop('_passage_hasher').hexdigest()
        bucket['fingerprint'] = _compute_work_fingerprint(
            wid, bucket['title'], bucket['file_hashes'], passages_sha256
        )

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


def _verify_shard_integrity(
    cand_root: Path,
    entry: Any,
    *,
    work_id: str,
    spec: LocalCandidateSpec,
    config_hash: str,
) -> tuple[bool, str | None]:
    """Verify a per-work shard's paths, sizes, SHA-256 checksum, USearch index, and SQLite rows."""
    if not isinstance(entry, dict):
        return False, f'Corrupt shard metadata for work "{work_id}" in local candidate "{spec.id}".'
    shard_id = entry.get('shard_id')
    if not isinstance(shard_id, str) or not _SHARD_ID_RE.fullmatch(shard_id):
        return False, f'Invalid shard ID for work "{work_id}" in local candidate "{spec.id}".'
    if entry.get('work_id') != work_id:
        return False, f'Shard work_id mismatch for work "{work_id}" in local candidate "{spec.id}".'
    if entry.get('candidate_id') != spec.id:
        return False, f'Shard candidate_id mismatch for work "{work_id}" in local candidate "{spec.id}".'
    if entry.get('config_hash') != config_hash:
        return False, f'Shard config_hash mismatch for work "{work_id}" in local candidate "{spec.id}".'
    if entry.get('dimensions') != spec.dimensions:
        return False, f'Shard dimensions mismatch for work "{work_id}" in local candidate "{spec.id}".'
    window_count = entry.get('window_count')
    index_bytes = entry.get('index_bytes')
    windows_bytes = entry.get('windows_bytes')
    if not (_is_strict_int(window_count) and window_count > 0):
        return False, f'Invalid window_count for work "{work_id}" in local candidate "{spec.id}".'
    if not (_is_strict_int(index_bytes) and index_bytes > 0 and _is_strict_int(windows_bytes) and windows_bytes > 0):
        return False, f'Invalid shard byte sizes for work "{work_id}" in local candidate "{spec.id}".'
    expected_sha256 = entry.get('index_sha256')
    if not isinstance(expected_sha256, str) or not _SHA256_RE.fullmatch(expected_sha256):
        return False, f'Missing or invalid index_sha256 for work "{work_id}" in local candidate "{spec.id}".'
    try:
        idx_path = _safe_rel_path(cand_root, entry.get('index_file'))
        win_path = _safe_rel_path(cand_root, entry.get('windows_file'))
        meta_path = _safe_rel_path(cand_root, entry.get('meta_file'))
    except ValueError as exc:
        return False, str(exc)
    if (
        entry.get('index_file') != f'shards/{shard_id}.usearch'
        or entry.get('windows_file') != f'shards/{shard_id}.windows.sqlite3'
        or entry.get('meta_file') != f'shards/{shard_id}.json'
    ):
        return False, f'Local semantic shard "{work_id}" paths disagree with shard_id "{shard_id}"; rebuild "{spec.id}".'
    try:
        _require_ordinary_file_or_missing(
            meta_path, f'Local semantic shard metadata must be an ordinary regular file: {meta_path.name}'
        )
        idx_st = _lstat_or_none(idx_path, context=f'Local semantic shard "{work_id}" index')
        win_st = _lstat_or_none(win_path, context=f'Local semantic shard "{work_id}" window database')
    except ValueError as exc:
        return False, str(exc)
    if (
        idx_st is None or win_st is None
        or stat.S_ISLNK(idx_st.st_mode) or not stat.S_ISREG(idx_st.st_mode)
        or stat.S_ISLNK(win_st.st_mode) or not stat.S_ISREG(win_st.st_mode)
    ):
        return False, f'Local semantic shard files for work "{work_id}" are missing; rebuild "{spec.id}".'
    if int(idx_st.st_size) != index_bytes or int(win_st.st_size) != windows_bytes:
        return False, f'Local semantic shard "{work_id}" size disagrees with manifest; rebuild "{spec.id}".'
    sidecar_stamps: list[tuple[str, tuple[int, int, int, int, int] | None]] = []
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = Path(str(win_path) + suffix)
        try:
            st_sc = _lstat_or_none(sidecar, context=f'Local semantic shard sidecar ({sidecar.name})')
        except ValueError as exc:
            return False, str(exc)
        if st_sc is not None:
            if stat.S_ISLNK(st_sc.st_mode) or not stat.S_ISREG(st_sc.st_mode):
                return False, f'Local semantic shard sidecar must be an ordinary file: {sidecar.name}'
            sidecar_stamps.append(
                (suffix, (st_sc.st_dev, st_sc.st_ino, st_sc.st_size, st_sc.st_mtime_ns, st_sc.st_ctime_ns))
            )
        else:
            sidecar_stamps.append((suffix, None))
    stamp_key = (
        str(cand_root),
        shard_id,
        work_id,
        spec.id,
        config_hash,
        spec.dimensions,
        window_count,
        expected_sha256,
        (idx_st.st_dev, idx_st.st_ino, idx_st.st_size, idx_st.st_mtime_ns, idx_st.st_ctime_ns),
        (win_st.st_dev, win_st.st_ino, win_st.st_size, win_st.st_mtime_ns, win_st.st_ctime_ns),
        tuple(sidecar_stamps),
    )
    with _SHARD_VERIFY_LOCK:
        if stamp_key in _VERIFIED_SHARD_CACHE:
            _VERIFIED_SHARD_CACHE.move_to_end(stamp_key)
            return True, None
    try:
        actual_sha256 = _sha256_file(idx_path)
    except (OSError, ValueError) as exc:
        return False, f'Local semantic shard "{work_id}" index is unreadable: {_safe_os_error_message(exc)}'
    if actual_sha256 != expected_sha256:
        return False, f'Local semantic shard "{work_id}" index checksum disagrees with manifest; rebuild "{spec.id}".'
    try:
        win_fd = _open_regular_nofollow(win_path, os.O_RDONLY)
        os.close(win_fd)
    except (OSError, ValueError) as exc:
        return False, f'Local semantic shard "{work_id}" window database is unreadable: {_safe_os_error_message(exc)}'

    from usearch.index import Index

    index = None
    try:
        index = Index.restore(str(idx_path), view=True)
        if index.ndim != spec.dimensions or len(index) != window_count:
            return False, f'Local semantic shard "{work_id}" vector index disagrees with manifest; rebuild "{spec.id}".'
        keys = np.asarray(index.keys, dtype=np.uint64)
        if not np.array_equal(np.sort(keys), np.arange(window_count, dtype=np.uint64)):
            return False, f'Local semantic shard "{work_id}" vector keys disagree with ordinal range 0..{window_count - 1}; rebuild "{spec.id}".'
    except (RuntimeError, OSError, ValueError):
        return False, f'Local semantic shard "{work_id}" vector index is corrupt; rebuild "{spec.id}".'
    finally:
        if index is not None:
            try:
                index.reset()
            except Exception:
                pass

    try:
        with open_sqlite(win_path.as_uri() + '?mode=ro', uri=True) as wdb:
            qc = wdb.execute('PRAGMA quick_check(1)').fetchall()
            if qc != [('ok',)]:
                return False, f'Local semantic shard "{work_id}" SQLite integrity check failed; rebuild "{spec.id}".'
            meta_rows = dict(wdb.execute('SELECT key, value FROM metadata').fetchall())
            if (
                meta_rows.get('shard_id') != shard_id
                or meta_rows.get('work_id') != work_id
                or meta_rows.get('candidate_id') != spec.id
                or meta_rows.get('config_hash') != config_hash
                or meta_rows.get('index_sha256') != expected_sha256
            ):
                return False, f'Local semantic shard "{work_id}" metadata disagrees with manifest; rebuild "{spec.id}".'
            agg = wdb.execute(
                'SELECT COUNT(*), MIN(ordinal), MAX(ordinal), COUNT(DISTINCT work_id), MIN(work_id), '
                "SUM(CASE WHEN passage_id = '' OR char_start < 0 OR char_end < char_start THEN 1 ELSE 0 END) "
                'FROM windows'
            ).fetchone()
            if agg is None or tuple(agg) != (window_count, 0, window_count - 1, 1, work_id, 0):
                return False, f'Local semantic shard "{work_id}" window rows disagree with manifest; rebuild "{spec.id}".'
    except (sqlite3.Error, RuntimeError, OSError, ValueError):
        return False, f'Local semantic shard "{work_id}" window database is corrupt; rebuild "{spec.id}".'
    with _SHARD_VERIFY_LOCK:
        _VERIFIED_SHARD_CACHE[stamp_key] = True
        _VERIFIED_SHARD_CACHE.move_to_end(stamp_key)
        while len(_VERIFIED_SHARD_CACHE) > _MAX_VERIFIED_SHARD_CACHE:
            _VERIFIED_SHARD_CACHE.popitem(last=False)
    return True, None


def _can_reuse_shard(
    cand_root: Path,
    prev_entry: Any,
    *,
    work_id: str,
    spec: LocalCandidateSpec,
    expected_fingerprint: str,
    expected_config_hash: str,
    active_ops: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> bool:
    if not isinstance(prev_entry, dict):
        return False
    shard_id = prev_entry.get('shard_id')
    if not isinstance(shard_id, str) or not _SHARD_ID_RE.fullmatch(shard_id):
        return False
    if active_ops and ('shard', shard_id) in active_ops:
        return False
    try:
        if _lstat_or_none(_local_op_path(cand_root, 'shard', shard_id), context='Local semantic operation journal') is not None:
            return False
    except ValueError:
        return False
    if prev_entry.get('work_fingerprint') != expected_fingerprint:
        return False
    ok, _ = _verify_shard_integrity(
        cand_root,
        prev_entry,
        work_id=work_id,
        spec=spec,
        config_hash=expected_config_hash,
    )
    return ok


def _is_noop_build(
    cand_root: Path,
    prev: dict[str, Any] | None,
    *,
    exact_gen: str,
    config_hash: str,
    scope_work_ids: list[str] | None,
    works_passages: dict[str, dict[str, Any]],
    spec: LocalCandidateSpec,
    force: bool,
    active_ops: dict[tuple[str, str], dict[str, Any]] | None = None,
    reusable_by_work: dict[str, bool] | None = None,
    scope_label: str | None = None,
    allowed_file_ids: list[str] | None = None,
    authorized_files: dict[str, dict[str, str]] | None = None,
) -> bool:
    if force or not isinstance(prev, dict):
        return False
    try:
        _validate_generation_manifest(cand_root, prev, spec=spec)
    except ValueError:
        return False
    if prev.get('exact_generation') != exact_gen or prev.get('config_hash') != config_hash:
        return False
    if prev.get('scoped_work_ids') != scope_work_ids:
        return False
    if scope_label is not None and prev.get('scope') != scope_label:
        return False
    if allowed_file_ids is not None:
        if (
            prev.get('source_scope') != 'intake'
            or prev.get('allowed_file_ids') != allowed_file_ids
            or prev.get('authorized_files') != authorized_files
        ):
            return False
    elif prev.get('source_scope') == 'intake' or prev.get('allowed_file_ids') is not None:
        return False
    prev_works = prev['works']
    if set(prev_works) != set(works_passages):
        return False
    if reusable_by_work is not None:
        return all(reusable_by_work.get(wid, False) for wid in works_passages)
    return all(
        _can_reuse_shard(
            cand_root,
            prev_works.get(wid),
            work_id=wid,
            spec=spec,
            expected_fingerprint=bucket['fingerprint'],
            expected_config_hash=config_hash,
            active_ops=active_ops,
        )
        for wid, bucket in works_passages.items()
    )


def _fresh_shard_id(shards_dir: Path, deterministic_id: str, *, force: bool) -> str:
    """Return an unused immutable shard ID; never collide with or overwrite an existing shard."""
    def _exists_any(sid: str) -> bool:
        return any(
            _lstat_or_none(p, context='Local semantic shard file') is not None
            for p in _shard_files_for_scope(shards_dir, sid, scope='all')
        )

    if not force and not _exists_any(deterministic_id):
        return deterministic_id
    for _ in range(32):
        candidate = f'locshard_{uuid.uuid4().hex[:24]}'
        if not _exists_any(candidate):
            return candidate
    raise RuntimeError('Unable to allocate a unique local semantic shard identifier.')


def _estimate_work_windows(
    bucket: dict[str, Any],
    window_max_tokens: int,
    window_overlap_tokens: int = 0,
) -> int:
    if 'estimated_windows' in bucket:
        return int(bucket['estimated_windows'])
    total = 0
    for p in bucket['passages']:
        total += _estimate_passage_windows(p['text'], window_max_tokens, window_overlap_tokens)
    return total


def _resolve_authorized_file_bindings(
    lib,
    allowed_file_ids: list[str] | None,
    source_bindings: dict[str, dict[str, Any]] | None,
) -> dict[str, dict[str, str]] | None:
    """Build verified `{file_id: {'sha256': ...}}` bindings for an intake file scope."""
    if allowed_file_ids is None:
        if source_bindings is not None:
            raise ValueError('Hash-bound semantic sources require an explicit file scope.')
        return None
    normalized_bindings = _normalize_source_bindings(source_bindings, allowed_file_ids)
    files_cat = lib._catalog().get('files', {})
    result: dict[str, dict[str, str]] = {}
    for fid in allowed_file_ids:
        frec = files_cat.get(fid)
        if not isinstance(frec, dict):
            raise ValueError('An authorized semantic source is no longer in the catalog.')
        if normalized_bindings is not None:
            if (
                not frec.get('available')
                or frec.get('state') != 'ready'
                or str(frec.get('sha256') or '') != normalized_bindings[fid]['sha256']
            ):
                raise ValueError(
                    'An authorized semantic source changed after selection; no expanded source bytes were indexed.'
                )
            result[fid] = {'sha256': normalized_bindings[fid]['sha256']}
        elif frec.get('available') and frec.get('state') == 'ready':
            sha = str(frec.get('sha256') or '')
            if not sha:
                raise ValueError('An authorized semantic source is missing its content digest.')
            result[fid] = {'sha256': sha}
    return result


def estimate_local_candidate_disk(
    lib,
    candidate_id: str,
    *,
    force: bool = False,
    work_ids: Sequence[str] | None = None,
    local_only: bool = False,
    allowed_file_ids: Sequence[str] | None = None,
    source_bindings: dict[str, dict[str, Any]] | None = None,
    margin_bytes: int | None = None,
    free_space=None,
    _collected: tuple[str, dict[str, dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Strictly read-only peak disk estimate for building one local candidate index.

    Never creates directories, lock files, caches, or paid reservations.
    """
    if type(force) is not bool:
        raise ValueError('force must be true or false.')
    spec = get_candidate(candidate_id)
    margin = _validate_margin(margin_bytes)
    scope_label, scope_work_ids, allow_empty = _resolve_build_scope(
        lib, work_ids=work_ids, local_only=local_only, allowed_file_ids=allowed_file_ids
    )
    normalized_allowed = _normalize_allowed_file_ids(allowed_file_ids)
    authorized_files = _resolve_authorized_file_bindings(lib, normalized_allowed, source_bindings)
    cand_root = _ensure_ordinary_hierarchy(lib, spec.id)
    if _collected is not None:
        exact_gen, works_passages, used_files = _collected
    else:
        exact_gen, works_passages, used_files = _collect_work_inputs(
            lib,
            work_ids=scope_work_ids,
            allow_empty_work_ids=allow_empty,
            allowed_file_ids=normalized_allowed,
            source_bindings=authorized_files,
            include_text=False,
            window_max_tokens=spec.window_max_tokens,
            window_overlap_tokens=spec.window_overlap_tokens,
        )
    config = candidate_config(spec)
    config_hash = provider.canonical_hash(config)

    cand_exists = _require_ordinary_dir_or_missing(
        cand_root, f'Local semantic storage for "{spec.id}" must be an ordinary directory.'
    )
    prev = _read_json_strict_dict(cand_root / 'current.json') if cand_exists else None
    if prev is not None and not isinstance(prev.get('works'), dict):
        raise ValueError(f'Corrupt local semantic manifest for "{spec.id}" (works must be a JSON object).')
    prev_works = prev['works'] if prev is not None else {}
    active_ops, skipped_ops = _read_local_ops(cand_root) if cand_exists else ({}, [])
    if skipped_ops:
        raise ValueError(
            f'Local semantic operations directory for "{spec.id}" contains invalid or unreadable journals; '
            'inspect before estimating or rebuilding.'
        )

    # Compute observed bytes per window from intact on-disk shards, verifying recorded
    # manifest byte sizes against actual disk sizes so tampered manifest sizes never shrink estimates.
    observed_idx_per_win = 0.0
    observed_win_per_win = 0.0
    if prev_works:
        tot_w = tot_idx = tot_win = 0
        for entry in prev_works.values():
            if not isinstance(entry, dict):
                continue
            wc = entry.get('window_count')
            if not (_is_strict_int(wc) and wc > 0):
                continue
            try:
                measured_idx = _plain_file_size(_safe_rel_path(cand_root, entry.get('index_file')))
            except ValueError:
                measured_idx = 0
            try:
                measured_win = _plain_file_size(_safe_rel_path(cand_root, entry.get('windows_file')))
            except ValueError:
                measured_win = 0
            rec_idx = entry.get('index_bytes')
            rec_win = entry.get('windows_bytes')
            rec_idx_ok = _is_strict_int(rec_idx) and rec_idx > 0
            rec_win_ok = _is_strict_int(rec_win) and rec_win > 0
            if measured_idx > 0 and measured_win > 0:
                eff_idx = measured_idx if (not rec_idx_ok or rec_idx == measured_idx) else max(rec_idx, measured_idx)
                eff_win = measured_win if (not rec_win_ok or rec_win == measured_win) else max(rec_win, measured_win)
                tot_w += wc
                tot_idx += eff_idx
                tot_win += eff_win
        if tot_w > 0:
            observed_idx_per_win = tot_idx / tot_w
            observed_win_per_win = tot_win / tot_w

    reusable_by_work: dict[str, bool] = {}
    if not force:
        for wid, bucket in sorted(works_passages.items()):
            reusable_by_work[wid] = _can_reuse_shard(
                cand_root,
                prev_works.get(wid),
                work_id=wid,
                spec=spec,
                expected_fingerprint=bucket['fingerprint'],
                expected_config_hash=config_hash,
                active_ops=active_ops,
            )

    is_noop = (
        ((local_only or normalized_allowed is not None) and prev is None and not works_passages and not force)
        or _is_noop_build(
            cand_root,
            prev,
            exact_gen=exact_gen,
            config_hash=config_hash,
            scope_work_ids=scope_work_ids,
            works_passages=works_passages,
            spec=spec,
            force=force,
            active_ops=active_ops,
            reusable_by_work=reusable_by_work,
            scope_label=scope_label,
            allowed_file_ids=normalized_allowed,
            authorized_files=authorized_files,
        )
    )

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
        prev_entry = prev_works.get(wid)
        if not force and reusable_by_work.get(wid, False):
            reused_works += 1
            estimated_total_windows += prev_entry['window_count']
            continue
        rebuilt_works += 1
        est_w = _estimate_work_windows(bucket, spec.window_max_tokens, spec.window_overlap_tokens)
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
        cache_growth_bytes += int(math.ceil(est_w * (base_vec_bytes + 180) * 1.20))

    if is_noop:
        estimated_peak = 0
    else:
        cache_init_bytes = 0 if cache_exists else 64 * 1024
        # Scale manifest overhead with ALL works (reused + rebuilt) and ALL file bindings across
        # generation.json, current.json, and atomic temp file writes (including index_sha256).
        manifest_overhead = (len(works_passages) * 1024 + len(used_files) * 200 + 8192) * 3
        estimated_peak = int(math.ceil(
            (shard_write_bytes + cache_growth_bytes + cache_init_bytes + manifest_overhead) * _SHARD_PEAK_MULTIPLIER
        ))
        min_floor = 128 * 1024 if (rebuilt_works > 0 or not cache_exists) else 64 * 1024
        estimated_peak = max(estimated_peak, min_floor)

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
        'scope': scope_label,
        'scoped_work_ids': scope_work_ids,
        'restricted_only': local_only,
        'noop': is_noop,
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
    local_only: bool = False,
    allowed_file_ids: Sequence[str] | None = None,
    source_bindings: dict[str, dict[str, Any]] | None = None,
    margin_bytes: int | None = None,
    free_space=None,
    post_lock: bool = False,
    _collected: tuple[str, dict[str, dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Verify projected local build peak fits inside free space minus safety margin."""
    est = estimate_local_candidate_disk(
        lib,
        candidate_id,
        force=force,
        work_ids=work_ids,
        local_only=local_only,
        allowed_file_ids=allowed_file_ids,
        source_bindings=source_bindings,
        margin_bytes=margin_bytes,
        free_space=free_space,
        _collected=_collected,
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
            reassurance=reassurance,
        )
    return est


# ---------------------------------------------------------------------------
# Per-work sharded local index build & incremental update
# ---------------------------------------------------------------------------

def _write_work_shard(
    cand_root: Path,
    shards_dir: Path,
    shard_id: str,
    work_id: str,
    work_fingerprint: str,
    spec: LocalCandidateSpec,
    config_hash: str,
    windows: list[dict[str, Any]],
    vectors: list[np.ndarray],
    *,
    work_title: str | None = None,
    file_hashes: dict[str, str] | None = None,
    exact_shard_id: str | None = None,
    finish_op: bool = True,
) -> dict[str, Any]:
    """Write one immutable per-work USearch + compact SQLite window shard atomically."""
    from usearch.index import Index

    if len(windows) != len(vectors) or not windows:
        raise ValueError('Cannot write an empty or mismatched local semantic work shard.')
    created_shards_dir = not _require_ordinary_dir_or_missing(
        shards_dir, 'Local semantic shards directory must be an ordinary directory.'
    )
    if created_shards_dir:
        shards_dir.mkdir(parents=True, exist_ok=True)
        _fsync_dir(cand_root)
    idx_final = shards_dir / f'{shard_id}.usearch'
    win_final = shards_dir / f'{shard_id}.windows.sqlite3'
    meta_final = shards_dir / f'{shard_id}.json'
    idx_pending = shards_dir / f'{shard_id}.pending.usearch'
    win_pending = shards_dir / f'{shard_id}.pending.windows.sqlite3'
    win_journal = Path(str(win_pending) + '-journal')

    final_exists = False
    for path in (idx_final, win_final, meta_final):
        if _require_ordinary_file_or_missing(
            path, f'Local semantic shard path must be an ordinary regular file: {path.name}'
        ):
            final_exists = True
    pending_paths = (idx_pending, win_pending, win_journal)
    pending_present: list[Path] = []
    for path in pending_paths:
        if _require_ordinary_file_or_missing(
            path, f'Local semantic shard path must be an ordinary regular file: {path.name}'
        ):
            pending_present.append(path)
    if final_exists:
        raise ValueError(f'Local semantic shard "{shard_id}" already exists; shards are immutable.')

    _begin_local_op(cand_root, 'shard', shard_id, action='build', scope='all')
    for path in pending_present:
        path.unlink(missing_ok=True)

    try:
        index = Index(
            ndim=spec.dimensions,
            metric='cos',
            dtype='f32',
            connectivity=16,
            expansion_add=128,
            expansion_search=128,
        )
        try:
            matrix = np.vstack(vectors).astype(np.float32, copy=False)
            index.add(np.arange(len(windows), dtype=np.uint64), matrix, threads=min(6, os.cpu_count() or 4))
            index.save(str(idx_pending))
        finally:
            try:
                index.reset()
            except Exception:
                pass
        _ensure_private_file_mode(idx_pending)
        _fsync_file(idx_pending)
        index_sha256 = _sha256_file(idx_pending)

        win_fd = _open_regular_nofollow(win_pending, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(win_fd, 0o600)
        finally:
            os.close(win_fd)
        with open_sqlite(win_pending) as db:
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
            db.execute('INSERT INTO metadata VALUES(?,?)', ('index_sha256', index_sha256))
            db.commit()
        _ensure_private_file_mode(win_pending)
        _fsync_file(win_pending)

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
            'index_sha256': index_sha256,
            'built_at': now(),
        }
        if work_title is not None:
            entry['work_title'] = work_title
        if file_hashes is not None:
            entry['file_hashes'] = dict(file_hashes)
        if exact_shard_id is not None:
            entry['exact_shard_id'] = exact_shard_id
        atomic_json(meta_final, entry)
        _fsync_dir(shards_dir)
        if finish_op:
            _finish_local_op(cand_root, 'shard', shard_id)
        return entry
    except Exception:
        try:
            if _require_ordinary_dir_or_missing(
                shards_dir, 'Local semantic shards directory must be an ordinary directory.'
            ):
                for path in pending_paths:
                    if _require_ordinary_file_or_missing(
                        path, f'Local semantic shard path must be an ordinary regular file: {path.name}'
                    ):
                        path.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
        raise


def _read_saved_model_cache_dir(cand_root: Path, *, strict: bool = True) -> Path | None:
    """Read and validate persisted `model_cache_dir` from `current.json` under LOCK_SH without writing."""
    try:
        if _lstat_or_none(cand_root / 'current.json', context='Local semantic pointer') is None:
            return None
        for _attempt in range(3):
            with _candidate_reader(cand_root, create=False) as locked:
                if not locked:
                    if _lstat_or_none(cand_root / 'current.json', context='Local semantic pointer') is not None:
                        continue
                    return None
                raw_cur = _read_json_strict_dict(cand_root / 'current.json')
                if not isinstance(raw_cur, dict):
                    return None
                raw_cache = raw_cur.get('model_cache_dir')
                if raw_cache is None:
                    return None
                if not isinstance(raw_cache, str) or not raw_cache.strip():
                    raise ValueError('Corrupt local semantic manifest (model_cache_dir must be a non-empty string).')
                return _validate_cache_dir(raw_cache)
    except (ValueError, OSError):
        if strict:
            raise
        return None
    return None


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
    local_only: bool = False,
    allowed_file_ids: Sequence[str] | None = None,
    source_bindings: dict[str, dict[str, Any]] | None = None,
    merge_existing_scope: bool = False,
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
    if type(merge_existing_scope) is not bool:
        raise ValueError('merge_existing_scope must be true or false.')
    if merge_existing_scope and allowed_file_ids is None and source_bindings is None:
        raise ValueError('merge_existing_scope requires an explicit intake file scope.')
    if not _is_strict_int(batch_size) or not 1 <= batch_size <= 512:
        raise ValueError('batch_size must be an integer between 1 and 512.')
    validated_device = _validate_device(device)
    validated_cache = _validate_cache_dir(cache_dir)
    spec = get_candidate(candidate_id)
    cand_root = _ensure_ordinary_hierarchy(lib, spec.id)

    def _merge_with_prev_manifest(
        prev_manifest: dict[str, Any] | None,
    ) -> tuple[list[str] | None, dict[str, dict[str, str]] | None]:
        from .semantic_library import _merge_intake_scope

        eng = f'local:{spec.id}'
        prior_current = (
            {
                'engine': eng,
                'files': prev_manifest.get('files', {}),
                'authorized_files': prev_manifest.get('authorized_files', prev_manifest.get('files', {})),
            }
            if prev_manifest is not None
            else {}
        )
        return _merge_intake_scope(lib, allowed_file_ids, prior_current, eng, source_bindings)

    if merge_existing_scope:
        if local_only:
            raise ValueError('Do not combine --local-only with an intake file scope; choose one scope.')
        if work_ids is not None:
            raise ValueError('Do not combine --work-id with an intake file scope; choose one scope.')
        pre_prev = read_local_candidate_manifest(lib, spec.id)
        normalized_allowed, authorized_files_pre = _merge_with_prev_manifest(pre_prev)
        scope_label, scope_work_ids, allow_empty = _resolve_build_scope(
            lib, work_ids=None, local_only=False, allowed_file_ids=normalized_allowed
        )
    else:
        scope_label, scope_work_ids, allow_empty = _resolve_build_scope(
            lib, work_ids=work_ids, local_only=local_only, allowed_file_ids=allowed_file_ids
        )
        normalized_allowed = _normalize_allowed_file_ids(allowed_file_ids)
        authorized_files_pre = _resolve_authorized_file_bindings(lib, normalized_allowed, source_bindings)

    effective_cache = validated_cache
    if effective_cache is None:
        effective_cache = _read_saved_model_cache_dir(cand_root, strict=True)

    spec, resolved_encoder = resolve_encoder(
        spec.id,
        encoder=encoder,
        device=validated_device,
        cache_dir=effective_cache,
    )
    # Step 1: Strictly read-only disk-space preflight BEFORE creating any directory or lockfile.
    preflight = check_local_candidate_space(
        lib,
        spec.id,
        force=force,
        work_ids=work_ids,
        local_only=local_only,
        allowed_file_ids=normalized_allowed,
        source_bindings=authorized_files_pre,
        margin_bytes=margin_bytes,
        free_space=free_space,
        post_lock=False,
    )
    if (
        (local_only or normalized_allowed is not None)
        and preflight['noop']
        and preflight['total_works'] == 0
        and _read_json_strict_dict(cand_root / 'current.json') is None
    ):
        source_scope_empty = 'intake' if normalized_allowed is not None else 'restricted_local'
        return {
            'schema_version': LOCAL_SCHEMA_VERSION,
            'format': LOCAL_GENERATION_FORMAT,
            'generation': None,
            'previous_generation': None,
            'exact_generation': preflight['exact_generation'],
            'candidate_id': spec.id,
            'candidate': spec.to_dict(),
            'config': candidate_config(spec),
            'config_hash': provider.canonical_hash(candidate_config(spec)),
            'scope': scope_label,
            'source_scope': source_scope_empty,
            'scoped_work_ids': scope_work_ids,
            **({'allowed_file_ids': list(normalized_allowed), 'authorized_files': dict(authorized_files_pre or {})} if normalized_allowed is not None else {}),
            'restricted_only': local_only,
            'work_ids': [],
            'coverage_books': 0,
            'total_books': len(lib._catalog().get('works', {})),
            'windows': 0,
            'shard_count': 0,
            'works': {},
            'files': {},
            'reused_works': 0,
            'rebuilt_works': 0,
            'removed_works': 0,
            'embedded_windows': 0,
            'cached_windows': 0,
            'written_bytes': 0,
            'shared_bytes': 0,
            'estimated_peak_disk_bytes': 0,
            'built_at': None,
            'local_only': True,
            'paid_requests_made': 0,
            'changed': False,
        }
    # Step 2: If this is the default SentenceTransformers encoder, verify local weights exist
    # BEFORE creating `.library/semantic/local-candidates/<id>/` so missing weights write zero bytes.
    if isinstance(resolved_encoder, SentenceTransformersLocalEncoder) and (
        preflight['rebuilt_works'] > 0 or (not local_only and normalized_allowed is None)
    ):
        if not dependencies_available(spec):
            raise LocalModelDependencyError(
                f'Local embedding candidate "{spec.id}" requires optional dependencies '
                '"sentence-transformers" and "huggingface-hub" (Python <3.15). '
                'Install with `pip install -e ".[local-embeddings]"`.'
            )
        if _resolve_cached_snapshot(spec, cache_dir=effective_cache) is None:
            raise LocalModelNotDownloadedError(
                f'Local embedding model "{spec.model_id}" (pinned revision {spec.revision[:12]}) '
                f'is not downloaded locally. Nothing was downloaded automatically. '
                f'Run `library local-embed download {spec.id} --confirm-download` first.'
            )

    config = candidate_config(spec)
    config_hash = provider.canonical_hash(config)

    started = time.perf_counter()
    windowing_seconds = 0.0
    embedding_seconds = 0.0
    shard_build_seconds = 0.0

    with _candidate_writer(cand_root):
        prev = _read_json_strict_dict(cand_root / 'current.json')
        if prev is not None:
            if merge_existing_scope:
                prev = _validate_generation_manifest(cand_root, prev, spec=spec)
            elif not isinstance(prev.get('works'), dict):
                raise ValueError(f'Corrupt local semantic manifest for "{spec.id}" (works must be a JSON object).')
        prev_works = prev['works'] if prev is not None else {}
        active_ops, skipped_ops = _read_local_ops(cand_root)
        if skipped_ops:
            raise ValueError(
                f'Local semantic operations directory for "{spec.id}" contains invalid or unreadable journals; '
                'inspect before rebuilding.'
            )

        if merge_existing_scope:
            normalized_allowed, authorized_files = _merge_with_prev_manifest(prev)
            scope_label, scope_work_ids, allow_empty = _resolve_build_scope(
                lib, work_ids=None, local_only=False, allowed_file_ids=normalized_allowed
            )
        else:
            scope_label, scope_work_ids, allow_empty = _resolve_build_scope(
                lib, work_ids=work_ids, local_only=local_only, allowed_file_ids=normalized_allowed
            )
            authorized_files = _resolve_authorized_file_bindings(lib, normalized_allowed, source_bindings)
        allowed_file_set = set(normalized_allowed) if normalized_allowed is not None else None
        exact_gen, works_passages, used_files = _collect_work_inputs(
            lib,
            work_ids=scope_work_ids,
            allow_empty_work_ids=allow_empty,
            allowed_file_ids=normalized_allowed,
            source_bindings=authorized_files,
            include_text=False,
            window_max_tokens=spec.window_max_tokens,
            window_overlap_tokens=spec.window_overlap_tokens,
        )
        # Re-check disk space inside the writer lock against TOCTOU races without rescanning exact shards.
        preflight = check_local_candidate_space(
            lib,
            spec.id,
            force=force,
            work_ids=work_ids,
            local_only=local_only,
            allowed_file_ids=normalized_allowed,
            source_bindings=authorized_files,
            margin_bytes=margin_bytes,
            free_space=free_space,
            post_lock=True,
            _collected=(exact_gen, works_passages, used_files),
        )
        validation_bindings = (
            {**used_files, **authorized_files} if authorized_files is not None else used_files
        )
        _validate_work_source_files(lib, validation_bindings)
        files_cat = lib._catalog().get('files', {})

        # Re-check saved model_cache_dir under the writer lock in case another build updated it concurrently.
        prev_cache_raw = prev.get('model_cache_dir') if isinstance(prev, dict) else None
        if validated_cache is None:
            if prev_cache_raw is not None:
                if not isinstance(prev_cache_raw, str) or not prev_cache_raw.strip():
                    raise ValueError(
                        f'Corrupt local semantic manifest for "{spec.id}" (model_cache_dir must be a non-empty string).'
                    )
                locked_cache = _validate_cache_dir(prev_cache_raw)
            else:
                locked_cache = None
            if locked_cache != effective_cache:
                effective_cache = locked_cache
                _, resolved_encoder = resolve_encoder(
                    spec.id,
                    encoder=encoder,
                    device=validated_device,
                    cache_dir=effective_cache,
                )
        if isinstance(resolved_encoder, SentenceTransformersLocalEncoder) and preflight['rebuilt_works'] > 0:
            if not dependencies_available(spec):
                raise LocalModelDependencyError(
                    f'Local embedding candidate "{spec.id}" requires optional dependencies '
                    '"sentence-transformers" and "huggingface-hub" (Python <3.15). '
                    'Install with `pip install -e ".[local-embeddings]"`.'
                )
            if _resolve_cached_snapshot(spec, cache_dir=effective_cache) is None:
                raise LocalModelNotDownloadedError(
                    f'Local embedding model "{spec.model_id}" (pinned revision {spec.revision[:12]}) '
                    f'is not downloaded locally. Nothing was downloaded automatically. '
                    f'Run `library local-embed download {spec.id} --confirm-download` first.'
                )

        # Fast no-op return if generation, config, scope, cache binding, and every shard already match,
        # or if a concurrent whole-library build already covers every authorized work cleanly.
        effective_cache_str = str(effective_cache) if effective_cache is not None else None
        cache_dir_unchanged = (prev_cache_raw == effective_cache_str)
        if (
            merge_existing_scope
            and not force
            and prev is not None
            and cache_dir_unchanged
            and prev.get('source_scope', 'whole_library') == 'whole_library'
            and prev.get('exact_generation') == exact_gen
            and prev.get('config_hash') == config_hash
            and prev.get('scoped_work_ids') is None
            and set(works_passages).issubset(set(prev_works))
            and all(
                _can_reuse_shard(
                    cand_root,
                    prev_works.get(wid),
                    work_id=wid,
                    spec=spec,
                    expected_fingerprint=bucket['fingerprint'],
                    expected_config_hash=config_hash,
                    active_ops=active_ops,
                )
                for wid, bucket in works_passages.items()
            )
        ):
            _ensure_readers_lock_file(cand_root)
            return {**prev, 'changed': False}
        if cache_dir_unchanged and _is_noop_build(
            cand_root,
            prev,
            exact_gen=exact_gen,
            config_hash=config_hash,
            scope_work_ids=scope_work_ids,
            works_passages=works_passages,
            spec=spec,
            force=force,
            active_ops=active_ops,
            scope_label=scope_label,
            allowed_file_ids=normalized_allowed,
            authorized_files=authorized_files,
        ):
            _ensure_readers_lock_file(cand_root)
            return {**prev, 'changed': False}

        cache = _open_local_cache(cand_root)
        shards_dir = cand_root / 'shards'
        try:
            _require_ordinary_dir_or_missing(shards_dir, 'Local semantic shards directory must be an ordinary directory.')
        except Exception:
            cache.close()
            raise

        new_works: dict[str, dict[str, Any]] = {}
        built_shard_ids: list[str] = []
        reused_works = 0
        rebuilt_works = 0
        embedded_windows = 0
        cached_windows = 0
        written_bytes = 0
        shared_bytes = 0
        effective_margin = _validate_margin(margin_bytes)
        base_vec_bytes = spec.dimensions * 4
        per_win_index_floor = (base_vec_bytes + 256) * 1.25

        try:
            with measure_memory() as mem, lib._db() as exact_db:
                for wid, bucket in sorted(works_passages.items()):
                    if should_continue is not None and not should_continue():
                        from .semantic_library import SemanticPaused
                        raise SemanticPaused('Local semantic indexing paused before finishing; cached local vectors are retained.')
                    prev_entry = prev_works.get(wid)
                    if not force and _can_reuse_shard(
                        cand_root,
                        prev_entry,
                        work_id=wid,
                        spec=spec,
                        expected_fingerprint=bucket['fingerprint'],
                        expected_config_hash=config_hash,
                        active_ops=active_ops,
                    ):
                        reused_works += 1
                        reused_entry = dict(prev_entry)
                        reused_entry['work_title'] = bucket['title']
                        reused_entry['file_hashes'] = dict(bucket['file_hashes'])
                        if 'exact_shard_id' in bucket:
                            reused_entry['exact_shard_id'] = bucket['exact_shard_id']
                        new_works[wid] = reused_entry
                        shared_bytes += int(prev_entry['index_bytes']) + int(prev_entry['windows_bytes'])
                        continue

                    deterministic_id = stable('locshard', wid, bucket['fingerprint'], config_hash)
                    shard_id = _fresh_shard_id(shards_dir, deterministic_id, force=force)

                    # Stream passages for this single work and verify fingerprint against the pinned snapshot.
                    t0 = time.perf_counter()
                    work_windows: list[dict[str, Any]] = []
                    stream_hasher = hashlib.sha256()
                    stream_files: dict[str, str] = {}
                    for p in _stream_work_passages(exact_db, wid, files_cat, allowed_file_ids=allowed_file_set):
                        stream_hasher.update(
                            f'\0p:{p["id"]}:{p["section_id"]}:{p["heading"]}\0{p["text"]}'.encode('utf-8')
                        )
                        for fid in p['file_ids']:
                            stream_files[fid] = str(files_cat[fid].get('sha256') or '')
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
                    if _compute_work_fingerprint(
                        wid, bucket['title'], stream_files, stream_hasher.hexdigest()
                    ) != bucket['fingerprint']:
                        raise ValueError(
                            'The exact index changed during local semantic indexing. '
                            'Cached local vectors and shards are safe; rerun build to publish.'
                        )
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

                    # Live free-space check against actual post-windowing counts before writing cache/shard bytes.
                    actual_w_count = len(work_windows)
                    work_est_idx = int(math.ceil(actual_w_count * per_win_index_floor)) + _MIN_SHARD_OVERHEAD_BYTES
                    work_est_win = int(math.ceil(actual_w_count * 320 + 24 * 1024))
                    work_est_cache = int(math.ceil(len(unique_pending) * (base_vec_bytes + 180) * 1.20))
                    work_needed = int(math.ceil((work_est_idx + work_est_win + work_est_cache + 16384) * _SHARD_PEAK_MULTIPLIER))
                    live_free = free_space_bytes(lib, target=cand_root, free_space=free_space)
                    live_avail = max(0, live_free - effective_margin)
                    if work_needed > live_avail:
                        shortfall = max(0, work_needed + effective_margin - live_free)
                        raise InsufficientDiskSpace(
                            f'Not enough free disk space to write local shard for work "{wid}" ({spec.id}). '
                            f'Actual windows require approximately {format_bytes(work_needed)} with '
                            f'{format_bytes(live_avail)} available after safety margin. '
                            f'Free at least {format_bytes(shortfall)} and try again.',
                            build=f'local_semantic:{spec.id}',
                            free_bytes=live_free,
                            safety_margin_bytes=effective_margin,
                            available_for_build_bytes=live_avail,
                            estimated_peak_bytes=work_needed,
                            shortfall_bytes=shortfall,
                            details={'work_id': wid, 'actual_windows': actual_w_count, 'estimated_peak_bytes': work_needed},
                            reassurance='Cached local vectors and previously published generations remain intact.',
                        )

                    for offset in range(0, len(unique_pending), batch_size):
                        if should_continue is not None and not should_continue():
                            from .semantic_library import SemanticPaused
                            raise SemanticPaused('Local semantic indexing paused; cached local vectors are retained.')
                        part = unique_pending[offset:offset + batch_size]
                        vecs = resolved_encoder.encode_passages([txt for _, txt in part], batch_size=batch_size)
                        _put_cached_vectors(cache, config_hash, [h for h, _ in part], vecs, spec.dimensions)
                        embedded_windows += len(part)
                    embedding_seconds += time.perf_counter() - t1

                    # Assemble ordered vector matrix and write immutable per-work shard atomically.
                    # Retain the shard build journal until current.json durably owns this shard (ADR 0009).
                    t2 = time.perf_counter()
                    ordered_vecs: list[np.ndarray] = []
                    for w in work_windows:
                        vec = _get_cached_vector(cache, config_hash, w['text_hash'], spec.dimensions)
                        if vec is None:
                            raise ValueError('Local semantic cache entry disappeared during shard build.')
                        ordered_vecs.append(vec)
                    shard_entry = _write_work_shard(
                        cand_root,
                        shards_dir,
                        shard_id,
                        wid,
                        bucket['fingerprint'],
                        spec,
                        config_hash,
                        work_windows,
                        ordered_vecs,
                        work_title=bucket['title'],
                        file_hashes=bucket['file_hashes'],
                        exact_shard_id=bucket.get('exact_shard_id'),
                        finish_op=False,
                    )
                    built_shard_ids.append(shard_id)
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
        gens_dir = cand_root / 'generations'
        gen_dir = gens_dir / generation
        manifest_path = gen_dir / 'generation.json'
        raw_prev_gen = prev.get('generation') if isinstance(prev, dict) else None
        prev_gen = raw_prev_gen if (isinstance(raw_prev_gen, str) and _GEN_ID_RE.fullmatch(raw_prev_gen)) else None

        source_scope_val = (
            'intake' if normalized_allowed is not None
            else ('restricted_local' if local_only else ('selected_works' if scope_work_ids is not None else 'whole_library'))
        )
        info: dict[str, Any] = {
            'schema_version': LOCAL_SCHEMA_VERSION,
            'format': LOCAL_GENERATION_FORMAT,
            'generation': generation,
            'previous_generation': prev_gen,
            'exact_generation': exact_gen,
            'candidate_id': spec.id,
            'candidate': spec.to_dict(),
            'config': config,
            'config_hash': config_hash,
            'scope': scope_label,
            'source_scope': source_scope_val,
            'scoped_work_ids': scope_work_ids,
            **({'allowed_file_ids': list(normalized_allowed), 'authorized_files': dict(authorized_files or {})} if normalized_allowed is not None else {}),
            'restricted_only': local_only,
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
            **({'model_cache_dir': effective_cache_str} if effective_cache_str is not None else {}),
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
            if local_only:
                from .ai_permissions import is_external_semantic_engine, local_only_work_ids
                from .public_config import is_semantic_approved, validate_semantic_config
                from .semantic_library import _validate_engine
                live_cfg = _read_json_strict_dict(lib.state / 'config.json') or {}
                if 'semantic' in live_cfg and not isinstance(live_cfg['semantic'], dict):
                    raise ValueError('Library semantic configuration must be a JSON object.')
                live_sem = validate_semantic_config(live_cfg.get('semantic', {}))
                if is_semantic_approved(live_sem):
                    live_primary = _validate_engine(live_sem.get('engine'))
                    if not is_external_semantic_engine(live_primary):
                        raise ValueError(
                            'Primary semantic engine changed to an on-device local default during restricted indexing. '
                            'Cached local vectors and shards are safe; rerun build to preserve the whole-library index.'
                        )
                if sorted(local_only_work_ids(lib)) != scope_work_ids:
                    raise ValueError(
                        'AI processing permissions changed during local semantic indexing. '
                        'Cached local vectors and shards are safe; rerun build to publish.'
                    )
            _validate_work_source_files(lib, validation_bindings)
            created_gens_dir = not _require_ordinary_dir_or_missing(
                gens_dir, 'Local semantic generations directory must be an ordinary directory.'
            )
            if not created_gens_dir:
                _require_ordinary_dir_or_missing(
                    gen_dir, 'Local semantic generation directory must be an ordinary directory.'
                )
            current_path = cand_root / 'current.json'
            if not created_gens_dir and _lstat_or_none(gen_dir, context='Local semantic generation directory') is not None:
                _require_ordinary_file_or_missing(
                    manifest_path, f'Local semantic manifest path must be an ordinary regular file: {manifest_path.name}'
                )
            _require_ordinary_file_or_missing(
                current_path, f'Local semantic manifest path must be an ordinary regular file: {current_path.name}'
            )
            _ensure_readers_lock_file(cand_root)
            _begin_local_op(cand_root, 'generation', generation, action='build')
            if created_gens_dir:
                gens_dir.mkdir(parents=True, exist_ok=True)
                _fsync_dir(cand_root)
            gen_dir.mkdir(parents=True, exist_ok=True)
            _fsync_dir(gens_dir)
            atomic_json(manifest_path, info)
            _fsync_dir(gen_dir)
            manifest_bytes = _plain_file_size(manifest_path) + sum(
                _plain_file_size(_safe_rel_path(cand_root, e['meta_file']))
                for e in new_works.values()
                if e.get('meta_file')
            )
            info['metrics']['manifest_bytes'] = manifest_bytes
            info['metrics']['index_size_bytes'] = shard_index_bytes + shard_windows_bytes + manifest_bytes
            info['metrics']['total_storage_bytes'] = _dir_logical_bytes(cand_root)
            atomic_json(manifest_path, info)
            _fsync_dir(gen_dir)
            atomic_json(current_path, info)
            _fsync_dir(cand_root)
            try:
                _finish_local_op(cand_root, 'generation', generation)
            except OSError:
                # Generation is already durably published; compaction Step 4 reclaims stale build journals.
                pass
            for sid in built_shard_ids:
                try:
                    _finish_local_op(cand_root, 'shard', sid)
                except OSError:
                    pass

        return {**info, 'changed': True}


def _resolve_local_only_plan(lib, candidate_id: str | None = None) -> dict[str, Any]:
    """Resolve candidate, primary-engine interaction, and restricted work scope for local-only operations."""
    from .ai_permissions import is_external_semantic_engine, local_only_work_ids
    from .public_config import is_semantic_approved, validate_semantic_config
    from .semantic_library import _validate_engine

    saved_restricted = restricted_local_settings(lib.state)
    resolved_id = candidate_id or saved_restricted.get('candidate_id')
    if not resolved_id:
        raise ValueError(
            'Provide a local embedding candidate ID or enable one with '
            '`library local-embed restricted <candidate_id>`.'
        )
    spec = get_candidate(resolved_id)
    restricted_ids = sorted(local_only_work_ids(lib))

    config = _read_json_strict_dict(lib.state / 'config.json') or {}
    if 'semantic' in config and not isinstance(config['semantic'], dict):
        raise ValueError('Library semantic configuration must be a JSON object.')
    sem_cfg = validate_semantic_config(config.get('semantic', {}))
    primary_approved = is_semantic_approved(sem_cfg)
    primary_engine = _validate_engine(sem_cfg.get('engine')) if primary_approved else None

    if primary_engine is not None and not is_external_semantic_engine(primary_engine):
        mode = 'primary_same_local' if primary_engine == f'local:{spec.id}' else 'primary_other_local'
    else:
        mode = 'restricted_only'

    return {
        'mode': mode,
        'spec': spec,
        'primary_engine': primary_engine,
        'restricted_ids': restricted_ids,
        'saved_restricted': saved_restricted,
    }


def _primary_local_restricted_coverage(lib, restricted_ids: list[str]) -> dict[str, Any]:
    """Inspect live fresh coverage of `restricted_ids` on the library's active local primary engine."""
    from .semantic_library import source_coverage, status as semantic_status

    primary_st = semantic_status(lib)
    primary_state = str(primary_st.get('state') or 'unknown')
    if restricted_ids:
        cov = source_coverage(lib, work_ids=restricted_ids)
        uncovered = sorted(
            str(item['work_id'])
            for item in cov.get('sources', [])
            if not item.get('covered')
        )
        all_covered = len(uncovered) == 0
        primary_build_needed = not all_covered
    else:
        uncovered = []
        all_covered = (primary_state == 'ready')
        primary_build_needed = not all_covered
    return {
        'primary_state': primary_state,
        'already_covered': all_covered,
        'primary_build_needed': primary_build_needed,
        'uncovered_local_only_work_ids': uncovered,
    }


def estimate_local_only_disk(
    lib,
    candidate_id: str | None = None,
    *,
    force: bool = False,
    margin_bytes: int | None = None,
    free_space=None,
) -> dict[str, Any]:
    """Read-only disk estimate matching `build_local_only_index` scope and primary-engine behavior."""
    if type(force) is not bool:
        raise ValueError('force must be true or false.')
    plan = _resolve_local_only_plan(lib, candidate_id)
    spec = plan['spec']
    restricted_ids = plan['restricted_ids']
    primary_engine = plan['primary_engine']

    if plan['mode'] == 'primary_same_local':
        est = estimate_local_candidate_disk(
            lib,
            spec.id,
            force=force,
            local_only=False,
            margin_bytes=margin_bytes,
            free_space=free_space,
        )
        return {
            **est,
            'primary_engine': primary_engine,
            'local_only_work_ids': restricted_ids,
            'preserves_primary_whole_library_scope': True,
        }

    if plan['mode'] == 'primary_other_local':
        margin = _validate_margin(margin_bytes)
        cand_root = _ensure_ordinary_hierarchy(lib, spec.id)
        exact_gen = lib._active().get('generation')
        if not isinstance(exact_gen, str) or not exact_gen:
            raise ValueError('Build the exact-text index first (`library sync --exact`) before local semantic indexing.')
        cov_info = _primary_local_restricted_coverage(lib, restricted_ids)
        free = free_space_bytes(lib, target=cand_root, free_space=free_space)
        available = max(0, free - margin)
        return {
            'build': f'local_semantic:{spec.id}',
            'candidate_id': spec.id,
            'model_id': spec.model_id,
            'revision': spec.revision,
            'dimensions': spec.dimensions,
            'exact_generation': exact_gen,
            'scope': 'whole library',
            'scoped_work_ids': None,
            'restricted_only': False,
            'noop': True,
            'skipped_duplicate_indexing': True,
            'primary_engine': primary_engine,
            'primary_state': cov_info['primary_state'],
            'already_covered_by_default_local_engine': cov_info['already_covered'],
            'primary_build_needed': cov_info['primary_build_needed'],
            'local_only_work_ids': restricted_ids,
            'uncovered_local_only_work_ids': cov_info['uncovered_local_only_work_ids'],
            'total_works': 0,
            'reused_works': 0,
            'rebuilt_works': 0,
            'estimated_windows': 0,
            'estimated_rebuilt_windows': 0,
            'estimated_shard_bytes': 0,
            'estimated_cache_growth_bytes': 0,
            'estimated_peak_bytes': 0,
            'free_bytes': free,
            'safety_margin_bytes': margin,
            'available_for_build_bytes': available,
            'shortfall_bytes': 0,
            'fits': True,
            'readable': {
                'free': format_bytes(free),
                'safety_margin': format_bytes(margin),
                'available_for_build': format_bytes(available),
                'estimated_peak': format_bytes(0),
                'shortfall': format_bytes(0),
            },
            'local_only': True,
            'paid_requests_made': 0,
        }

    est = estimate_local_candidate_disk(
        lib,
        spec.id,
        force=force,
        local_only=True,
        margin_bytes=margin_bytes,
        free_space=free_space,
    )
    return {**est, 'local_only_work_ids': restricted_ids}


def build_local_only_index(
    lib,
    candidate_id: str | None = None,
    *,
    activate: bool = True,
    encoder: LocalEmbeddingEncoder | None = None,
    device: str | None = None,
    cache_dir: str | Path | None = None,
    force: bool = False,
    batch_size: int = 32,
    margin_bytes: int | None = None,
    free_space=None,
    should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Build on-device local embeddings strictly for `local_only` works (zero external calls).

    When the library's primary semantic engine is already an on-device local engine,
    avoids duplicate indexing and never narrows a whole-library local default index.
    Never modifies paid OpenAI caches, `.library/semantic/current.json`, `.library/costs.jsonl`,
    `.library/pilot/`, or paid spending budgets.
    """
    if type(activate) is not bool:
        raise ValueError('activate must be true or false.')
    plan = _resolve_local_only_plan(lib, candidate_id)
    spec = plan['spec']
    restricted_ids = plan['restricted_ids']
    primary_engine = plan['primary_engine']
    saved_restricted = plan['saved_restricted']

    if plan['mode'] == 'primary_same_local':
        state_path = Path(lib.state)
        sem_json_path = state_path / 'semantic.json'
        cat_path = state_path / 'catalog.json'
        _require_ordinary_file_or_missing(sem_json_path, 'Semantic status metadata must be an ordinary regular file.')
        _require_ordinary_file_or_missing(cat_path, 'Library catalog must be an ordinary regular file.')
        # Preserve the whole-library primary local index rather than narrowing it.
        built = build_local_candidate_index(
            lib,
            spec.id,
            encoder=encoder,
            device=device,
            cache_dir=cache_dir,
            force=force,
            batch_size=batch_size,
            margin_bytes=margin_bytes,
            free_space=free_space,
            should_continue=should_continue,
        )
        has_sem_json = _require_ordinary_file_or_missing(
            sem_json_path, 'Semantic status metadata must be an ordinary regular file.'
        )
        _require_ordinary_file_or_missing(cat_path, 'Library catalog must be an ordinary regular file.')
        if built.get('changed') or (built.get('generation') is not None and not has_sem_json):
            _require_ordinary_file_or_missing(
                state_path / 'writer.lock', 'Library writer lock must be an ordinary regular file.'
            )
            with writer(lib.state):
                from .semantic_library import _approved, refresh_acquisition_statuses
                _approved(lib, primary_engine)
                _require_ordinary_file_or_missing(
                    sem_json_path, 'Semantic status metadata must be an ordinary regular file.'
                )
                has_cat = _require_ordinary_file_or_missing(
                    cat_path, 'Library catalog must be an ordinary regular file.'
                )
                cat = lib._catalog() if has_cat else {'works': {}, 'files': {}, 'acquisitions': {}}
                total_books = len(cat.get('works', {}))
                if built.get('generation') is not None:
                    atomic_json(sem_json_path, {
                        'state': 'ready',
                        'engine': primary_engine,
                        'candidate_id': spec.id,
                        'full_build_approved': True,
                        'scope': built.get('scope', 'whole library'),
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
        built_works = set(built.get('work_ids') or [])
        uncovered = [wid for wid in restricted_ids if wid not in built_works]
        return {
            **built,
            'already_covered_by_default_local_engine': len(uncovered) == 0,
            'primary_build_needed': False,
            'primary_engine': primary_engine,
            'local_only_work_ids': restricted_ids,
            'uncovered_local_only_work_ids': uncovered,
            'restricted_local_enabled': bool(saved_restricted['enabled']),
        }

    if plan['mode'] == 'primary_other_local':
        # Another local engine is the approved whole-library default; avoid duplicate indexing
        # on this secondary candidate while reporting actual fresh coverage on the primary engine.
        cov_info = _primary_local_restricted_coverage(lib, restricted_ids)
        return {
            'candidate_id': spec.id,
            'primary_engine': primary_engine,
            'primary_state': cov_info['primary_state'],
            'already_covered_by_default_local_engine': cov_info['already_covered'],
            'primary_build_needed': cov_info['primary_build_needed'],
            'skipped_duplicate_indexing': True,
            'scope': 'whole library',
            'local_only_work_ids': restricted_ids,
            'uncovered_local_only_work_ids': cov_info['uncovered_local_only_work_ids'],
            'local_only': True,
            'paid_requests_made': 0,
            'changed': False,
            'restricted_local_enabled': bool(saved_restricted['enabled']),
        }

    state_path = Path(lib.state)
    _require_ordinary_file_or_missing(state_path / 'catalog.json', 'Library catalog must be an ordinary regular file.')
    built = build_local_candidate_index(
        lib,
        spec.id,
        encoder=encoder,
        device=device,
        cache_dir=cache_dir,
        force=force,
        batch_size=batch_size,
        local_only=True,
        margin_bytes=margin_bytes,
        free_space=free_space,
        should_continue=should_continue,
    )
    if activate:
        configure_restricted_local(lib, spec.id, enabled=True)
    else:
        cat_path = state_path / 'catalog.json'
        has_cat = _require_ordinary_file_or_missing(cat_path, 'Library catalog must be an ordinary regular file.')
        if built.get('changed') and has_cat:
            _require_ordinary_file_or_missing(
                state_path / 'writer.lock', 'Library writer lock must be an ordinary regular file.'
            )
            with writer(lib.state):
                from .semantic_library import refresh_acquisition_statuses
                if _require_ordinary_file_or_missing(cat_path, 'Library catalog must be an ordinary regular file.'):
                    cat = lib._catalog()
                    if refresh_acquisition_statuses(lib, cat):
                        atomic_json(cat_path, cat)
                        _fsync_dir(state_path)
    return {
        **built,
        'local_only_work_ids': list(built.get('scoped_work_ids') or []),
        'restricted_local_enabled': True if activate else bool(saved_restricted['enabled']),
    }


def restricted_local_status(lib, *, cache_dir: str | Path | None = None) -> dict[str, Any]:
    """Read-only status of on-device semantic search for local-only sources."""
    from .semantic_library import source_coverage
    validated_cache = _validate_cache_dir(cache_dir)
    cfg = restricted_local_settings(lib.state)
    coverage = source_coverage(lib)
    cid = cfg['candidate_id']
    candidate_info = (
        local_candidate_status(lib, cid, cache_dir=validated_cache, include_disk_estimate=False)
        if cid is not None
        else None
    )
    return {
        **cfg,
        'restricted_local': coverage['restricted_local'],
        'candidate': candidate_info,
        'provider_covered_books': coverage['provider_covered_books'],
        'local_covered_books': coverage['local_covered_books'],
        'local_only_books': coverage['local_only_books'],
        'local_only_covered_books': coverage['local_only_covered_books'],
        'local_only_uncovered_books': coverage['local_only_uncovered_books'],
        'by_engine': coverage['by_engine'],
        'sources': coverage['sources'],
    }


def _single_work_live_fingerprint(
    lib,
    work_id: str,
    catalog: dict[str, Any],
    *,
    allowed_file_ids: set[str] | None = None,
) -> str | None:
    """Compute the live exact-index fingerprint for ONE work without scanning other works."""
    files_cat = catalog.get('files', {})
    works_cat = catalog.get('works', {})
    w_rec = works_cat.get(work_id)
    if not isinstance(w_rec, dict):
        return None
    hasher = hashlib.sha256()
    file_hashes: dict[str, str] = {}
    found_any = False
    with lib._db() as db:
        if getattr(db, 'is_sharded', False):
            if work_id not in getattr(db, 'manifest', {}).get('works', {}):
                return None
            target_db = db.shard_for_work(work_id)
            title_row = target_db.execute('SELECT title FROM works WHERE id = ?', (work_id,)).fetchone()
            title = str(title_row['title'] or '') if title_row is not None else str(w_rec.get('title') or '')
            cursor = target_db.execute(
                'SELECT id, section_id, heading, text, data '
                'FROM passages '
                'WHERE boilerplate = 0 AND length(trim(text)) > 0 '
                'ORDER BY ordinal'
            )
        else:
            title_row = db.execute('SELECT title FROM works WHERE id = ?', (work_id,)).fetchone()
            if title_row is None:
                return None
            title = str(title_row['title'] or '')
            cursor = db.execute(
                'SELECT id, section_id, heading, text, data '
                'FROM passages '
                'WHERE work_id = ? AND boilerplate = 0 AND length(trim(text)) > 0 '
                'ORDER BY ordinal',
                (work_id,),
            )
        for row in cursor:
            try:
                data = json.loads(row['data'], parse_constant=_reject_non_finite_json_constant)
            except (json.JSONDecodeError, RecursionError, TypeError):
                return None
            fids = [str(fid) for fid in data.get('file_ids') or []]
            if not fids:
                continue
            if allowed_file_ids is not None and any(fid not in allowed_file_ids for fid in fids):
                continue
            if any(
                not files_cat.get(fid, {}).get('available')
                or files_cat.get(fid, {}).get('state') != 'ready'
                for fid in fids
            ):
                continue
            found_any = True
            hasher.update(
                f'\0p:{row["id"]}:{row["section_id"]}:{row["heading"] or ""}\0{row["text"]}'.encode('utf-8')
            )
            for fid in fids:
                file_hashes[fid] = str(files_cat[fid].get('sha256') or '')
    if not found_any:
        return None
    return _compute_work_fingerprint(work_id, title, file_hashes, hasher.hexdigest())


def _filter_fresh_search_works(
    lib,
    info: dict[str, Any],
    target_wids: list[str],
    *,
    require_all_work_files: bool = True,
) -> list[str]:
    """Return the subset of `target_wids` whose source files and exact index state are still fresh."""
    if not target_wids or not hasattr(lib, '_catalog') or not hasattr(lib, '_active'):
        return list(target_wids)
    catalog = lib._catalog()
    works_cat = catalog.get('works', {}) if isinstance(catalog, dict) else {}
    files_cat = catalog.get('files', {}) if isinstance(catalog, dict) else {}
    active = lib._active()
    cur_exact_gen = active.get('generation') if isinstance(active, dict) else None
    gen_changed = (cur_exact_gen != info.get('exact_generation'))
    works_map = info['works']
    manifest_files = info.get('files') if isinstance(info.get('files'), dict) else {}
    intake_allowed: set[str] | None = (
        set(info['allowed_file_ids'])
        if info.get('source_scope') == 'intake' and isinstance(info.get('allowed_file_ids'), list)
        else None
    )

    exact_manifest_works: dict[str, Any] | None = None
    if gen_changed and isinstance(active, dict):
        from . import exact_index

        if exact_index.is_sharded_active(active):
            try:
                em = exact_index.load_active_manifest(lib, active)
                if isinstance(em, dict) and isinstance(em.get('works'), dict):
                    exact_manifest_works = em['works']
            except (OSError, ValueError):
                exact_manifest_works = None

    # Pre-group ready/available catalog files by work_id to detect newly added split files.
    ready_files_by_work: dict[str, set[str]] = {}
    for fid, frec in files_cat.items():
        if isinstance(frec, dict) and frec.get('available') and frec.get('state') == 'ready':
            fwid = frec.get('work_id')
            if isinstance(fwid, str) and fwid:
                ready_files_by_work.setdefault(fwid, set()).add(fid)

    fresh: list[str] = []
    for wid in target_wids:
        entry = works_map[wid]
        w_rec = works_cat.get(wid)
        if not isinstance(w_rec, dict):
            continue
        if isinstance(entry.get('work_title'), str) and str(w_rec.get('title') or '') != entry['work_title']:
            continue
        entry_files = entry.get('file_hashes')
        if not isinstance(entry_files, dict):
            # Legacy manifest fallback: derive this work's bound files from info['files'].
            entry_files = {
                fid: str(fbind.get('sha256') or '')
                for fid, fbind in manifest_files.items()
                if isinstance(fbind, dict) and files_cat.get(fid, {}).get('work_id') == wid
            }
        files_ok = True
        for fid, expected_sha in entry_files.items():
            f_rec = files_cat.get(fid)
            if (
                not isinstance(f_rec, dict)
                or not f_rec.get('available')
                or f_rec.get('state') != 'ready'
                or str(f_rec.get('sha256') or '') != str(expected_sha)
            ):
                files_ok = False
                break
            try:
                st = Path(f_rec['path']).stat()
            except OSError:
                files_ok = False
                break
            if (st.st_size, st.st_mtime_ns) != (f_rec.get('size'), f_rec.get('mtime_ns')):
                files_ok = False
                break
        if not files_ok:
            continue
        expected_work_files = ready_files_by_work.get(wid, set())
        if not require_all_work_files and intake_allowed is not None:
            expected_work_files = expected_work_files & intake_allowed
        if entry_files and not expected_work_files.issubset(set(entry_files)):
            continue
        if not gen_changed:
            fresh.append(wid)
            continue
        # pending_update: O(1) exact shard check when sharded, else single-work live fingerprint.
        if exact_manifest_works is not None:
            cur_exact = exact_manifest_works.get(wid)
            if not isinstance(cur_exact, dict) or not cur_exact.get('available'):
                continue
            recorded_esid = entry.get('exact_shard_id')
            if (
                isinstance(recorded_esid, str)
                and recorded_esid
                and cur_exact.get('shard_id') == recorded_esid
                and (
                    not isinstance(entry.get('work_title'), str)
                    or str(cur_exact.get('title') or '') == entry['work_title']
                )
            ):
                fresh.append(wid)
                continue
        live_fp = _single_work_live_fingerprint(
            lib,
            wid,
            catalog,
            allowed_file_ids=intake_allowed if (not require_all_work_files and intake_allowed is not None) else None,
        )
        if live_fp is not None and live_fp == entry.get('work_fingerprint'):
            fresh.append(wid)
    return fresh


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
    cached_only: bool = False,
) -> list[dict[str, Any]]:
    """Query a published per-work sharded local candidate index strictly on-device."""
    if not isinstance(query, str) or not query.strip() or len(query) > _MAX_QUERY_LENGTH:
        raise ValueError(f'Enter a semantic query of 1–{_MAX_QUERY_LENGTH} characters.')
    _validate_text(query, 'search query', allow_newlines=True, require_nonempty=True)
    if not _is_strict_int(limit) or limit < 1:
        raise ValueError('Semantic search limit must be a positive integer.')
    if type(cached_only) is not bool:
        raise ValueError('cached_only must be true or false.')
    validated_device = _validate_device(device)
    validated_cache = _validate_cache_dir(cache_dir)
    spec = get_candidate(candidate_id)
    normalized_filter = _normalize_work_ids(work_ids)
    cand_root = _ensure_ordinary_hierarchy(lib, spec.id)

    for _attempt in range(3):
        with _candidate_reader(cand_root, create=False) as locked:
            if not locked:
                if _lstat_or_none(cand_root, context=f'Local semantic storage for "{spec.id}"') is not None:
                    cand_root = _ensure_ordinary_hierarchy(lib, spec.id)
                    continue
                raise ValueError(
                    f'Local embedding candidate "{spec.id}" has not been built for this library yet. '
                    f'Run `library local-embed build {spec.id}` first.'
                )
            info = _read_json_strict_dict(cand_root / 'current.json')
            if info is None:
                raise ValueError(
                    f'Local embedding candidate "{spec.id}" has not been built for this library yet. '
                    f'Run `library local-embed build {spec.id}` first.'
                )
            info = _validate_generation_manifest(cand_root, info, spec=spec)
            config = info['config']
            total_windows = info['windows']
            works_map = info['works']
            if total_windows == 0:
                meta_out = _LOCAL_SEARCH_META.get()
                if meta_out is not None:
                    meta_out.update({
                        'executed': False,
                        'skipped': True,
                        'skip_reason': 'no_indexed_windows',
                        'usable_works': 0,
                        'stale_excluded_works': 0,
                    })
                return []

            config_hash = provider.canonical_hash(config)
            filter_works = set(normalized_filter) if normalized_filter is not None else None
            target_wids = [wid for wid in sorted(works_map) if filter_works is None or wid in filter_works]
            if not target_wids:
                meta_out = _LOCAL_SEARCH_META.get()
                if meta_out is not None:
                    meta_out.update({
                        'executed': False,
                        'skipped': True,
                        'skip_reason': 'no_matching_indexed_works',
                        'usable_works': 0,
                        'stale_excluded_works': 0,
                    })
                return []

            # Preflight shard integrity (stamp-cached SHA-256, USearch view, SQLite metadata & rows)
            # BEFORE encoding or caching the query vector.
            for wid in target_wids:
                ok, reason = _verify_shard_integrity(
                    cand_root,
                    works_map[wid],
                    work_id=wid,
                    spec=spec,
                    config_hash=config_hash,
                )
                if not ok:
                    raise ValueError(reason or f'Local semantic shard "{wid}" failed integrity verification; rebuild "{spec.id}".')

            # Exclude unavailable, changed, or retitled works when querying a pending_update index.
            fresh_target_wids = _filter_fresh_search_works(
                lib, info, target_wids, require_all_work_files=False
            )
            stale_excluded = len(target_wids) - len(fresh_target_wids)
            meta_out = _LOCAL_SEARCH_META.get()
            if not fresh_target_wids:
                if meta_out is not None:
                    meta_out.update({
                        'executed': False,
                        'skipped': True,
                        'skip_reason': 'all_indexed_works_stale_or_unavailable',
                        'usable_works': 0,
                        'stale_excluded_works': stale_excluded,
                    })
                return []

            effective_cache = validated_cache
            if effective_cache is None and isinstance(info.get('model_cache_dir'), str) and info['model_cache_dir'].strip():
                effective_cache = _validate_cache_dir(info['model_cache_dir'])

            q_root = cand_root / 'queries'
            _require_ordinary_dir_or_missing(q_root, 'Local semantic query cache directory must be an ordinary directory.')
            q_cache_dir = q_root / config_hash
            _require_ordinary_dir_or_missing(q_cache_dir, 'Local semantic query cache directory must be an ordinary directory.')
            q_stem = provider.canonical_hash({'query': query, 'kind': 'query', 'config': config})
            q_path = q_cache_dir / f'{q_stem}.npy'

            _require_ordinary_file_or_missing(q_path, 'Local semantic query cache file must be an ordinary regular file.')
            q_vec: np.ndarray | None = None
            try:
                q_fd = _open_regular_nofollow(q_path, os.O_RDONLY)
            except FileNotFoundError:
                q_fd = None
            if q_fd is not None:
                try:
                    with os.fdopen(q_fd, 'rb') as q_stream:
                        q_vec = provider._validate_vectors(
                            np.load(q_stream, allow_pickle=False), 1, spec.dimensions
                        )[0]
                except (OSError, ValueError, EOFError) as exc:
                    raise ValueError(f'Local semantic query cache is invalid ({q_path.name}); remove it and retry.') from exc
            else:
                from .semantic_library import _CACHED_ONLY_QUERIES, CachedQueryMissing
                if cached_only or _CACHED_ONLY_QUERIES.get():
                    raise CachedQueryMissing(
                        f'No cached local query vector exists for "{spec.id}"; omit cached_only to encode locally.'
                    )
                _, resolved_encoder = resolve_encoder(
                    spec.id,
                    encoder=encoder,
                    device=validated_device,
                    cache_dir=effective_cache,
                )
                if callable(getattr(resolved_encoder, 'count_tokens', None)):
                    token_count = resolved_encoder.count_tokens(spec.query_prefix + query)
                    limit_tokens = min(spec.max_seq_length, int(getattr(resolved_encoder, 'max_seq_length', spec.max_seq_length)))
                    if token_count > limit_tokens:
                        raise ValueError(
                            f'Query exceeds "{spec.id}" max sequence length ({limit_tokens} tokens).'
                        )
                matrix = resolved_encoder.encode_queries([query])
                matrix = provider._validate_vectors(matrix, 1, spec.dimensions)
                if not _require_ordinary_dir_or_missing(
                    q_root, 'Local semantic query cache directory must be an ordinary directory.'
                ):
                    q_root.mkdir(parents=True, exist_ok=True)
                    _fsync_dir(cand_root)
                with _candidate_writer(q_cache_dir):
                    _require_ordinary_file_or_missing(
                        q_path, 'Local semantic query cache file must be an ordinary regular file.'
                    )
                    provider._save_vectors(q_path, matrix)
                    _fsync_dir(q_cache_dir)
                q_vec = matrix[0]

            from usearch.index import Index

            limit = max(1, min(int(limit), 200))
            per_shard_k = max(25, limit * 2)
            candidates: list[tuple[float, str, str, str, int, int]] = []

            for wid in fresh_target_wids:
                entry = works_map[wid]
                w_count = entry['window_count']
                idx_path = _safe_rel_path(cand_root, entry['index_file'])
                win_path = _safe_rel_path(cand_root, entry['windows_file'])
                index = None
                try:
                    index = Index.restore(str(idx_path), view=True)
                    if index.ndim != spec.dimensions or len(index) != w_count:
                        raise ValueError(f'Local semantic shard "{wid}" does not match its manifest; rebuild "{spec.id}".')
                    matches = index.search(q_vec, min(w_count, per_shard_k))
                    ordinals = [int(m.key) for m in matches]
                    dist_by_ord = {int(m.key): float(m.distance) for m in matches}
                except ValueError:
                    raise
                except (RuntimeError, OSError) as exc:
                    raise ValueError(f'Local semantic shard "{wid}" vector search failed; rebuild "{spec.id}".') from exc
                finally:
                    if index is not None:
                        try:
                            index.reset()
                        except Exception:
                            pass
                if not ordinals:
                    continue
                placeholders = ','.join('?' * len(ordinals))
                try:
                    win_fd = _open_regular_nofollow(win_path, os.O_RDONLY)
                    os.close(win_fd)
                    with open_sqlite(win_path.as_uri() + '?mode=ro', uri=True) as wdb:
                        rows = wdb.execute(
                            f'SELECT ordinal, passage_id, work_id, id, char_start, char_end '
                            f'FROM windows WHERE ordinal IN ({placeholders})',
                            ordinals,
                        ).fetchall()
                except (sqlite3.Error, RuntimeError, OSError) as exc:
                    raise ValueError(f'Local semantic shard "{wid}" window database failed; rebuild "{spec.id}".') from exc
                if len(rows) != len(ordinals):
                    raise ValueError(f'Local semantic shard "{wid}" is missing matched window rows; rebuild "{spec.id}".')
                for row in rows:
                    ord_key = int(row[0])
                    row_wid = str(row[2])
                    if row_wid != wid or ord_key not in dist_by_ord:
                        raise ValueError(f'Local semantic shard "{wid}" returned mismatched window data; rebuild "{spec.id}".')
                    candidates.append((
                        dist_by_ord[ord_key],
                        row_wid,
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
            if meta_out is not None:
                meta_out.update({
                    'executed': True,
                    'skipped': False,
                    'skip_reason': None,
                    'usable_works': len(fresh_target_wids),
                    'stale_excluded_works': stale_excluded,
                })
            return results

    raise ValueError(
        f'Local embedding candidate "{spec.id}" has not been built for this library yet. '
        f'Run `library local-embed build {spec.id}` first.'
    )


# ---------------------------------------------------------------------------
# Read-only coverage, status, storage report, and ADR 0009 safe retention
# ---------------------------------------------------------------------------

def _validate_generation_manifest(
    cand_root: Path,
    meta: Any,
    *,
    expected_gen_id: str | None = None,
    spec: LocalCandidateSpec | None = None,
) -> dict[str, Any]:
    """Validate a sharded local generation manifest strictly; raise ValueError on any corruption."""
    if not isinstance(meta, dict):
        raise ValueError('Local semantic generation manifest must be a JSON object.')
    _assert_no_surrogates(meta, context='local semantic generation manifest')
    if meta.get('format') != LOCAL_GENERATION_FORMAT:
        raise ValueError('Local semantic generation manifest has an unsupported format.')
    gen_id = meta.get('generation')
    if not isinstance(gen_id, str) or not _GEN_ID_RE.fullmatch(gen_id):
        raise ValueError('Local semantic generation manifest has an invalid generation ID.')
    if expected_gen_id is not None and gen_id != expected_gen_id:
        raise ValueError('Local semantic generation manifest ID does not match its directory.')
    prev_gen = meta.get('previous_generation')
    if prev_gen is not None and (not isinstance(prev_gen, str) or not _GEN_ID_RE.fullmatch(prev_gen)):
        raise ValueError('Local semantic generation manifest has an invalid previous_generation.')
    built_at = meta.get('built_at')
    if not isinstance(built_at, str) or not built_at.strip():
        raise ValueError('Local semantic generation manifest is missing built_at.')
    _validate_text(built_at, 'local semantic generation built_at', allow_newlines=False, require_nonempty=True)
    cfg = meta.get('config')
    if not isinstance(cfg, dict):
        raise ValueError('Local semantic generation manifest config must be a JSON object.')
    cfg_cid = cfg.get('candidate_id')
    if not _is_valid_candidate_id(cfg_cid) or meta.get('candidate_id') != cfg_cid:
        raise ValueError('Local semantic generation manifest has a missing or mismatched candidate_id.')
    if _is_valid_candidate_id(cand_root.name) and cfg_cid != cand_root.name:
        raise ValueError('Local semantic generation manifest candidate_id disagrees with its directory.')
    cfg_dims = cfg.get('dimensions')
    if not (_is_strict_int(cfg_dims) and 1 <= cfg_dims <= 8192):
        raise ValueError('Local semantic generation manifest has invalid config dimensions.')
    config_hash = meta.get('config_hash')
    if not isinstance(config_hash, str) or not _SHA256_RE.fullmatch(config_hash):
        raise ValueError('Local semantic generation manifest has a missing or invalid config_hash.')
    if config_hash != provider.canonical_hash(cfg):
        raise ValueError('Local semantic generation manifest config_hash disagrees with its config.')
    if spec is not None:
        expected_cfg = candidate_config(spec)
        if cfg != expected_cfg or config_hash != provider.canonical_hash(expected_cfg):
            raise ValueError('Local semantic generation manifest does not match pinned candidate configuration.')
    works = meta.get('works')
    if not isinstance(works, dict):
        raise ValueError('Local semantic generation manifest works must be a JSON object.')
    for key in ('coverage_books', 'windows', 'shard_count'):
        val = meta.get(key)
        if not (_is_strict_int(val) and val >= 0):
            raise ValueError(f'Local semantic generation manifest has invalid {key}.')
    metrics = meta.get('metrics')
    if not isinstance(metrics, dict):
        raise ValueError('Local semantic generation manifest metrics must be a JSON object.')
    if meta.get('model_cache_dir') is not None:
        _validate_text(meta['model_cache_dir'], 'local semantic generation model_cache_dir', allow_newlines=False, require_nonempty=True)
    scoped = meta.get('scoped_work_ids')
    if scoped is not None:
        if not isinstance(scoped, list):
            raise ValueError('Local semantic generation manifest scoped_work_ids must be a list of strings or null.')
        for w in scoped:
            _validate_text(w, 'local semantic generation scoped_work_id', allow_newlines=False, require_nonempty=True)
    source_scope = meta.get('source_scope')
    if source_scope is not None:
        if source_scope not in ('whole_library', 'selected_works', 'restricted_local', 'intake'):
            raise ValueError('Local semantic generation manifest has an unsupported source_scope.')
    allowed_fids = meta.get('allowed_file_ids')
    if allowed_fids is not None:
        if not isinstance(allowed_fids, list):
            raise ValueError('Local semantic generation manifest allowed_file_ids must be a list of strings or null.')
        for fid in allowed_fids:
            _validate_text(fid, 'local semantic generation allowed_file_id', allow_newlines=False, require_nonempty=True)
    auth_files = meta.get('authorized_files')
    if auth_files is not None:
        if not isinstance(auth_files, dict):
            raise ValueError('Local semantic generation manifest authorized_files must be a JSON object or null.')
        for fid, binding in auth_files.items():
            _validate_text(fid, 'local semantic generation authorized_file_id', allow_newlines=False, require_nonempty=True)
            if not isinstance(binding, dict):
                raise ValueError('Local semantic generation manifest authorized_files entry must be a JSON object.')
            _validate_text(binding.get('sha256'), 'local semantic generation authorized_file sha256', allow_newlines=False, require_nonempty=True)
    if source_scope == 'intake' and (allowed_fids is None or auth_files is None):
        raise ValueError('Local semantic intake manifest requires allowed_file_ids and authorized_files.')
    counted_windows = 0
    for wid, entry in works.items():
        if not isinstance(wid, str) or not isinstance(entry, dict):
            raise ValueError('Local semantic generation manifest contains a corrupt work shard entry.')
        _validate_text(wid, 'local semantic generation work_id', allow_newlines=False, require_nonempty=True)
        sid = entry.get('shard_id')
        if not isinstance(sid, str) or not _SHARD_ID_RE.fullmatch(sid):
            raise ValueError(f'Local semantic work "{wid}" has an invalid shard ID.')
        if entry.get('work_id') != wid:
            raise ValueError(f'Local semantic work "{wid}" has a mismatched shard work_id.')
        if entry.get('candidate_id') != cfg_cid:
            raise ValueError(f'Local semantic work "{wid}" has a mismatched shard candidate_id.')
        if entry.get('config_hash') != config_hash:
            raise ValueError(f'Local semantic work "{wid}" has a mismatched shard config_hash.')
        if not (_is_strict_int(entry.get('dimensions')) and entry.get('dimensions') == cfg_dims):
            raise ValueError(f'Local semantic work "{wid}" has mismatched shard dimensions.')
        wc = entry.get('window_count')
        ib = entry.get('index_bytes')
        wb = entry.get('windows_bytes')
        if not (_is_strict_int(wc) and wc > 0 and _is_strict_int(ib) and ib > 0 and _is_strict_int(wb) and wb > 0):
            raise ValueError(f'Local semantic work "{wid}" has invalid shard size/count metadata.')
        idx_sha = entry.get('index_sha256')
        if not isinstance(idx_sha, str) or not _SHA256_RE.fullmatch(idx_sha):
            raise ValueError(f'Local semantic work "{wid}" has a missing or invalid index_sha256.')
        counted_windows += wc
        _safe_rel_path(cand_root, entry.get('index_file'))
        _safe_rel_path(cand_root, entry.get('windows_file'))
        _safe_rel_path(cand_root, entry.get('meta_file'))
        if (
            entry.get('index_file') != f'shards/{sid}.usearch'
            or entry.get('windows_file') != f'shards/{sid}.windows.sqlite3'
            or entry.get('meta_file') != f'shards/{sid}.json'
        ):
            raise ValueError(f'Local semantic work "{wid}" shard paths disagree with shard_id "{sid}".')
    if len(works) != meta['coverage_books'] or len(works) != meta['shard_count'] or counted_windows != meta['windows']:
        raise ValueError('Local semantic generation manifest counts disagree with work shard entries.')
    return meta


def read_local_candidate_manifest(lib, candidate_id: str) -> dict[str, Any] | None:
    """Strictly read-only load and validation of a local candidate's `current.json` under `LOCK_SH`."""
    spec = get_candidate(candidate_id)
    cand_root = _ensure_ordinary_hierarchy(lib, spec.id)
    for _attempt in range(3):
        with _candidate_reader(cand_root, create=False) as locked:
            if not locked:
                if _lstat_or_none(cand_root, context=f'Local semantic storage for "{spec.id}"') is not None:
                    cand_root = _ensure_ordinary_hierarchy(lib, spec.id)
                    continue
                return None
            raw = _read_json_strict_dict(cand_root / 'current.json')
            if raw is None:
                return None
            return _validate_generation_manifest(cand_root, raw, spec=spec)
    return None


def local_candidate_coverage(
    lib,
    candidate_id: str,
    *,
    work_ids: Sequence[str] | set[str] | frozenset[str] | None = None,
    check_freshness: bool = False,
) -> dict[str, Any]:
    """Strictly read-only coverage and shard-integrity check for one local embedding candidate.

    Reads `current.json`, exact generation, catalog work count, and candidate shards
    under `LOCK_SH` when built (strictly zero-write when unbuilt). When `work_ids` is
    provided, verifies shard integrity only for that requested subset. When
    `check_freshness=False` (default), never opens the exact SQLite DB or scans directories.
    """
    if type(check_freshness) is not bool:
        raise ValueError('check_freshness must be true or false.')
    scoped_check: set[str] | None = None
    if work_ids is not None:
        if isinstance(work_ids, (list, tuple, set, frozenset)) and len(work_ids) == 0:
            scoped_check = set()
        else:
            scoped_check = set(_normalize_work_ids(work_ids) or [])
    spec = get_candidate(candidate_id)
    cand_root = _ensure_ordinary_hierarchy(lib, spec.id)
    active_gen = lib._active().get('generation') if hasattr(lib, '_active') else None
    catalog = lib._catalog() if hasattr(lib, '_catalog') else {'works': {}}
    total_books = len(catalog.get('works', {})) if isinstance(catalog, dict) and isinstance(catalog.get('works'), dict) else 0

    info: dict[str, Any] | None = None
    corrupt_error: str | None = None
    ready = False
    fresh_work_ids: list[str] | None = [] if check_freshness else None
    stale_work_ids: list[str] | None = [] if check_freshness else None

    for _attempt in range(3):
        try:
            with _candidate_reader(cand_root, create=False) as locked:
                if not locked:
                    if _lstat_or_none(cand_root, context=f'Local semantic storage for "{spec.id}"') is not None:
                        cand_root = _ensure_ordinary_hierarchy(lib, spec.id)
                        continue
                    break
                raw = _read_json_strict_dict(cand_root / 'current.json')
                if raw is not None:
                    info = _validate_generation_manifest(cand_root, raw, spec=spec)
                    cfg_hash = provider.canonical_hash(info['config'])
                    ready = True
                    checked_wids = [
                        wid for wid in sorted(info['works'])
                        if scoped_check is None or wid in scoped_check
                    ]
                    for wid in checked_wids:
                        ok, reason = _verify_shard_integrity(
                            cand_root,
                            info['works'][wid],
                            work_id=wid,
                            spec=spec,
                            config_hash=cfg_hash,
                        )
                        if not ok:
                            ready = False
                            corrupt_error = reason or f'Local semantic shard "{wid}" failed integrity verification.'
                            break
                    if ready and check_freshness:
                        fresh_work_ids = _filter_fresh_search_works(
                            lib, info, checked_wids, require_all_work_files=True
                        )
                        fresh_set = set(fresh_work_ids)
                        stale_work_ids = [wid for wid in checked_wids if wid not in fresh_set]
        except (ValueError, OSError) as exc:
            ready = False
            corrupt_error = _safe_os_error_message(exc)
            if check_freshness:
                fresh_work_ids = []
                stale_work_ids = []
        break

    has_stale_works = bool(check_freshness and stale_work_ids)
    pending = (
        (not ready)
        or has_stale_works
        or (active_gen is not None and (info or {}).get('exact_generation') != active_gen)
    )
    state_label = (
        'error' if corrupt_error
        else ('ready' if (ready and not pending) else ('pending_update' if ready else 'not_built'))
    )
    scoped_work_ids = list(info['scoped_work_ids']) if (ready and info and info.get('scoped_work_ids') is not None) else None
    scope = str(info.get('scope') or ('selected works' if scoped_work_ids is not None else 'whole library')) if (ready and info) else None
    source_scope = (
        str(info.get('source_scope') or ('selected_works' if scoped_work_ids is not None else 'whole_library'))
        if (ready and info)
        else None
    )
    allowed_fids = list(info['allowed_file_ids']) if (ready and info and isinstance(info.get('allowed_file_ids'), list)) else None
    auth_files = dict(info['authorized_files']) if (ready and info and isinstance(info.get('authorized_files'), dict)) else None
    raw_metrics = info.get('metrics') if (ready and info and isinstance(info.get('metrics'), dict)) else None
    work_ids_out = sorted(info['works']) if (ready and info) else []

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
        'scope': scope,
        'source_scope': source_scope,
        'scoped_work_ids': scoped_work_ids,
        'allowed_file_ids': allowed_fids,
        'authorized_files': auth_files,
        'work_ids': work_ids_out,
        'fresh_work_ids': fresh_work_ids,
        'stale_work_ids': stale_work_ids,
        'generation': info.get('generation') if (ready and info) else None,
        'exact_generation': active_gen,
        'indexed_generation': info.get('exact_generation') if (ready and info) else None,
        'pending': pending,
        'coverage_books': info['coverage_books'] if (ready and info) else 0,
        'total_books': total_books,
        'windows': info['windows'] if (ready and info) else 0,
        'shard_count': info['shard_count'] if (ready and info) else 0,
        'built_at': info.get('built_at') if (ready and info) else None,
        'metrics': dict(raw_metrics) if raw_metrics is not None else None,
    }


def local_candidate_status(
    lib,
    candidate_id: str,
    *,
    cache_dir: str | Path | None = None,
    include_disk_estimate: bool = False,
    include_storage_scan: bool = True,
    check_download: bool = True,
    free_space=None,
    margin_bytes: int | None = None,
) -> dict[str, Any]:
    """Strictly read-only status of one local embedding candidate on this library.

    Does NOT open the exact SQLite DB or hash source text unless `include_disk_estimate=True`.
    """
    spec = get_candidate(candidate_id)
    cov = local_candidate_coverage(lib, spec.id)
    cand_root = _ensure_ordinary_hierarchy(lib, spec.id)

    if include_storage_scan and _plain(cand_root, directory=True):
        storage_bytes = _dir_logical_bytes(cand_root)
        cache_bytes = _dir_logical_bytes(cand_root / 'cache') if _plain(cand_root / 'cache', directory=True) else 0
        shards_bytes = _dir_logical_bytes(cand_root / 'shards') if _plain(cand_root / 'shards', directory=True) else 0
    else:
        storage_bytes = 0
        cache_bytes = 0
        shards_bytes = 0

    disk_est = None
    if include_disk_estimate and cov['exact_generation'] and cov['state'] != 'error':
        try:
            disk_est = estimate_local_candidate_disk(
                lib, spec.id, margin_bytes=margin_bytes, free_space=free_space
            )
        except ValueError:
            disk_est = None

    metrics = dict(cov['metrics']) if isinstance(cov.get('metrics'), dict) else None
    if metrics is not None and include_storage_scan:
        metrics['total_storage_bytes'] = storage_bytes
        metrics['cache_size_bytes'] = cache_bytes

    effective_status_cache = cache_dir
    if effective_status_cache is None and check_download:
        effective_status_cache = _read_saved_model_cache_dir(cand_root, strict=False)
    downloaded = (_resolve_cached_snapshot(spec, cache_dir=effective_status_cache) is not None) if check_download else None
    return {
        **cov,
        'dependency_available': dependencies_available(spec),
        'downloaded': downloaded,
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
            entry['index_status'] = local_candidate_status(
                lib, spec.id, cache_dir=cache_dir, include_disk_estimate=False
            )
        rows.append(entry)
    return rows


def local_candidates_storage_report(
    lib,
    *,
    free_space=None,
    margin_bytes: int | None = None,
) -> dict[str, Any]:
    """Strictly read-only storage breakdown for `.library/semantic/local-candidates/`.

    Never opens the exact SQLite DB or hashes book content (ADR 0009 compliant).
    Per-candidate directory/symlink errors are isolated so healthy candidates still report.
    """
    base = _ensure_ordinary_hierarchy(lib)
    with _REGISTRY_LOCK:
        specs = list(_REGISTERED_CANDIDATES.values())
    items: list[dict[str, Any]] = []
    base_exists = _require_ordinary_dir_or_missing(
        base, 'Local semantic candidates directory must be an ordinary directory.'
    )
    total_bytes = _dir_logical_bytes(base) if base_exists else 0
    for spec in specs:
        try:
            st = local_candidate_status(
                lib,
                spec.id,
                include_disk_estimate=False,
                include_storage_scan=True,
                check_download=False,
                free_space=free_space,
                margin_bytes=margin_bytes,
            )
            items.append({
                'candidate_id': spec.id,
                'model_id': spec.model_id,
                'revision': spec.revision,
                'dimensions': spec.dimensions,
                'state': st['state'],
                'error': st['error'],
                'scope': st['scope'],
                'scoped_work_ids': st['scoped_work_ids'],
                'coverage_books': st['coverage_books'],
                'windows': st['windows'],
                'shard_count': st['shard_count'],
                'storage_bytes': st['storage_bytes'],
                'shards_bytes': st['shards_bytes'],
                'cache_bytes': st['cache_bytes'],
            })
        except (OSError, ValueError) as exc:
            items.append({
                'candidate_id': spec.id,
                'model_id': spec.model_id,
                'revision': spec.revision,
                'dimensions': spec.dimensions,
                'state': 'error',
                'error': _safe_os_error_message(exc),
                'scope': None,
                'scoped_work_ids': None,
                'coverage_books': 0,
                'windows': 0,
                'shard_count': 0,
                'storage_bytes': 0,
                'shards_bytes': 0,
                'cache_bytes': 0,
            })
    return {
        'initialized': base_exists,
        'total_bytes': total_bytes,
        'candidates': items,
    }


def _is_gen_artifact_name(name: str) -> bool:
    return name == 'generation.json' or name.startswith('.generation.json')


def _reclaimable_bytes_for_files(paths: Sequence[Path]) -> int:
    """Compute bytes truly freed when unlinking `paths`, accounting for hardlinks (`st_nlink`)."""
    inodes: dict[tuple[int, int], tuple[int, int, int]] = {}
    seen_paths: set[Path] = set()
    for p in paths:
        if p in seen_paths:
            continue
        seen_paths.add(p)
        try:
            st = p.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        key = (st.st_dev, st.st_ino)
        prev = inodes.get(key)
        if prev is None:
            inodes[key] = (int(st.st_size), int(st.st_nlink), 1)
        else:
            inodes[key] = (prev[0], prev[1], prev[2] + 1)
    return sum(size for size, nlink, count in inodes.values() if count >= nlink)


def _plan_candidate_retention(cand_root: Path) -> dict[str, Any]:
    """Read-only ADR 0009 retention plan for one local candidate directory (keep current + previous)."""
    gens_dir = cand_root / 'generations'
    shards_dir = cand_root / 'shards'
    gens_exists = _require_ordinary_dir_or_missing(
        gens_dir, 'Local semantic retention requires ordinary state directories.'
    )
    shards_exists = _require_ordinary_dir_or_missing(
        shards_dir, 'Local semantic retention requires ordinary state directories.'
    )
    pointer_raw = _read_json_strict_dict(cand_root / 'current.json')
    if pointer_raw is None:
        current: dict[str, Any] | None = None
        active: str | None = None
    else:
        current = _validate_generation_manifest(cand_root, pointer_raw)
        active = current['generation']

    operations, skipped = _read_local_ops(cand_root)
    uncertain = bool(skipped)
    records: dict[str, dict[str, Any]] = {}
    journaled_cleanup_gens: set[str] = set()
    prev_pointer = current.get('previous_generation') if current is not None else None

    if gens_exists:
        with os.scandir(gens_dir) as entries:
            for entry in entries:
                p = Path(entry.path)
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False) or not _GEN_ID_RE.fullmatch(entry.name):
                    skipped.append(str(p))
                    uncertain = True
                    continue
                op = operations.get(('generation', entry.name))
                try:
                    children = list(p.iterdir())
                    if op and entry.name != active and entry.name != prev_pointer:
                        if all(_plain(c) and _is_gen_artifact_name(c.name) for c in children):
                            if _plain(p / 'generation.json'):
                                try:
                                    meta = _read_json_strict_dict(p / 'generation.json')
                                    records[entry.name] = _validate_generation_manifest(
                                        cand_root, meta, expected_gen_id=entry.name
                                    )
                                except (OSError, ValueError):
                                    pass
                            journaled_cleanup_gens.add(entry.name)
                            continue
                    if [c.name for c in children] != ['generation.json'] or not _plain(p / 'generation.json'):
                        raise ValueError('Unexpected or incomplete files in generation directory.')
                    meta = _read_json_strict_dict(p / 'generation.json')
                    records[entry.name] = _validate_generation_manifest(cand_root, meta, expected_gen_id=entry.name)
                except (OSError, ValueError):
                    skipped.append(str(p))
                    uncertain = True

    if active is not None:
        if active not in records:
            raise ValueError('Current local semantic generation manifest is missing or corrupt; nothing pruned.')
        if (
            current['works'] != records[active]['works']
            or current.get('config_hash') != records[active].get('config_hash')
        ):
            raise ValueError('Current local semantic pointer disagrees with its generation manifest; nothing pruned.')

    keep: set[str] = set()
    if active is not None:
        keep.add(active)
        if isinstance(prev_pointer, str) and prev_pointer in records and prev_pointer not in journaled_cleanup_gens:
            keep.add(prev_pointer)
        else:
            older = sorted(
                (k for k in records if k != active and k not in journaled_cleanup_gens),
                key=lambda k: str(records[k].get('built_at') or ''),
                reverse=True,
            )
            if older:
                keep.add(older[0])
    else:
        keep.update(k for k in records if k not in journaled_cleanup_gens)

    # Include orphaned non-retained generation journals ONLY when lstat confirms ENOENT (never Path.exists on Py3.14+).
    for (kind, identity) in operations:
        if kind == 'generation' and identity not in keep and identity not in records and identity not in journaled_cleanup_gens:
            gdir = gens_dir / identity
            try:
                if _lstat_or_none(gdir, context='Local semantic generation directory') is None:
                    journaled_cleanup_gens.add(identity)
                else:
                    skipped.append(str(gdir))
                    uncertain = True
            except ValueError:
                skipped.append(str(gdir))
                uncertain = True

    retained_shards: set[str] = set()
    for gen_id in keep:
        for entry in records[gen_id]['works'].values():
            retained_shards.add(entry['shard_id'])

    # When uncertain (corrupt sibling generation or invalid journal), keep ALL valid older
    # generations, ALL shards, and ALL operation journals so nothing potentially live is deleted.
    if uncertain:
        remove_gens: list[str] = []
    else:
        remove_gens = sorted({*(k for k in records if k not in keep), *(k for k in journaled_cleanup_gens if k not in keep)})

    # Shards eligible for removal MUST be explicitly owned: either referenced by a valid
    # obsolete generation being retired (final files only), or explicitly recorded in an
    # operations journal (respecting its scope='final' vs 'all'). Unjournaled stray
    # locshard_* files are NEVER deleted — they are preserved in skipped_paths.
    shard_cleanup_scopes: dict[str, str] = {}
    if not uncertain:
        for gen_id in remove_gens:
            if gen_id in records:
                for entry in records[gen_id]['works'].values():
                    sid = entry['shard_id']
                    if sid not in retained_shards:
                        shard_cleanup_scopes.setdefault(sid, 'final')
        for (kind, identity), op in operations.items():
            if kind == 'shard' and identity not in retained_shards:
                scope = op.get('scope', 'final')
                if shard_cleanup_scopes.get(identity) != 'all':
                    shard_cleanup_scopes[identity] = scope

    completed_op_paths: list[Path] = []
    if not uncertain:
        for (kind, identity), op in operations.items():
            if kind == 'generation' and identity in keep and op.get('action') == 'build':
                completed_op_paths.append(_local_op_path(cand_root, kind, identity))
            elif kind == 'shard' and identity in retained_shards and op.get('action') == 'build':
                completed_op_paths.append(_local_op_path(cand_root, kind, identity))

    remove_shard_files: list[Path] = []
    scheduled_file_set: set[Path] = set()
    if not uncertain and shards_exists:
        for sid, scope in sorted(shard_cleanup_scopes.items()):
            for sp in _shard_files_for_scope(shards_dir, sid, scope=scope):
                try:
                    st_sp = _lstat_or_none(sp, context='Local semantic shard file')
                except ValueError:
                    skipped.append(str(sp))
                    uncertain = True
                    continue
                if st_sp is None:
                    continue
                if stat.S_ISLNK(st_sp.st_mode) or not stat.S_ISREG(st_sp.st_mode):
                    skipped.append(str(sp))
                    uncertain = True
                    continue
                remove_shard_files.append(sp)
                scheduled_file_set.add(sp)
        # Report every unowned / unjournaled / unknown file in shards_dir inside skipped_paths.
        with os.scandir(shards_dir) as entries:
            for entry in entries:
                p = Path(entry.path)
                if p in scheduled_file_set:
                    continue
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    skipped.append(str(p))
                    continue
                m = _SHARD_FINAL_NAME_RE.fullmatch(entry.name)
                if m and m.group(1) in retained_shards:
                    continue
                skipped.append(str(p))
        if uncertain:
            remove_gens = []
            shard_cleanup_scopes = {}
            completed_op_paths = []
            remove_shard_files = []

    gen_paths: list[Path] = []
    for gid in remove_gens:
        gdir = gens_dir / gid
        try:
            st_g = _lstat_or_none(gdir, context='Local semantic generation directory')
        except ValueError:
            skipped.append(str(gdir))
            uncertain = True
            remove_gens = []
            shard_cleanup_scopes = {}
            completed_op_paths = []
            remove_shard_files = []
            gen_paths = []
            break
        if st_g is not None:
            gen_paths.append(gdir)
    scheduled_files: list[Path] = list(remove_shard_files)
    for gdir in gen_paths:
        if _plain(gdir, directory=True):
            with os.scandir(gdir) as entries:
                for entry in entries:
                    if not entry.is_symlink() and entry.is_file(follow_symlinks=False):
                        scheduled_files.append(Path(entry.path))
    reclaimable = _reclaimable_bytes_for_files(scheduled_files)
    return {
        'current_generation': active,
        'retained_generations': sorted(keep),
        'removed_generation_ids': remove_gens,
        'shard_cleanup': dict(sorted(shard_cleanup_scopes.items())),
        'generation_paths': [str(p) for p in sorted(gen_paths)],
        'shard_paths': [str(p) for p in sorted(remove_shard_files)],
        'completed_operation_paths': [str(p) for p in sorted(completed_op_paths)],
        'skipped_paths': sorted(set(skipped)),
        'uncertain': uncertain,
        'reclaimable_bytes': reclaimable,
    }


def compact_local_candidates(lib, *, apply: bool = False) -> dict[str, Any]:
    """Inspect or safely compact obsolete local candidate generations and unreferenced shards."""
    base = _ensure_ordinary_hierarchy(lib)
    if not _require_ordinary_dir_or_missing(
        base, 'Local semantic candidates directory must be an ordinary directory.'
    ):
        return {'applied': False, 'state': 'not_initialized', 'reclaimable_bytes': 0, 'candidates': {}}
    results: dict[str, Any] = {}
    total_reclaimable = 0
    with os.scandir(base) as entries:
        child_names = sorted(e.name for e in entries)
    for name in child_names:
        cand_root = base / name
        if cand_root.is_symlink() or not _plain(cand_root, directory=True) or not _is_valid_candidate_id(name):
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
        try:
            with _candidate_writer(cand_root):
                lock_path = cand_root / 'readers.lock'
                try:
                    existed_rlock = _require_ordinary_file_or_missing(
                        lock_path, 'Readers lock must be an ordinary file.'
                    )
                    lock_fd = _open_regular_nofollow(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
                except ValueError:
                    results[name] = {'applied': False, 'deferred': 'Readers lock must be an ordinary file.'}
                    continue
                if not existed_rlock:
                    try:
                        os.fchmod(lock_fd, 0o600)
                    except Exception:
                        os.close(lock_fd)
                        raise
                with os.fdopen(lock_fd, 'r+') as lock:
                    if not existed_rlock:
                        _fsync_dir(cand_root)
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        results[name] = {'applied': False, 'deferred': 'Local semantic readers are active.'}
                        continue
                    try:
                        plan = _plan_candidate_retention(cand_root)
                        if plan['uncertain']:
                            results[name] = {
                                **plan,
                                'applied': False,
                                'deferred': 'Retention plan is uncertain; nothing deleted.',
                                'removed_paths': [],
                            }
                            continue
                        shards_dir = cand_root / 'shards'
                        gens_dir = cand_root / 'generations'
                        removed: list[str] = []
                        # Step 1 (ADR 0009): Record pre-deletion shard ownership journals BEFORE
                        # removing obsolete generation manifests so a crash never leaves unowned shards.
                        for sid, scope in sorted(plan['shard_cleanup'].items()):
                            _begin_local_op(cand_root, 'shard', sid, action='delete', scope=scope)
                        # Step 2: Journal and delete obsolete generation manifests (two-pass child verification).
                        for gid in plan['removed_generation_ids']:
                            _begin_local_op(cand_root, 'generation', gid, action='delete')
                            gens_present = _require_ordinary_dir_or_missing(
                                gens_dir, 'Local semantic generations directory must be an ordinary directory.'
                            )
                            if gens_present:
                                gdir = gens_dir / gid
                                if _require_ordinary_dir_or_missing(
                                    gdir, 'Local semantic generation entry must be an ordinary directory.'
                                ):
                                    children = list(gdir.iterdir())
                                    if not all(_plain(child) and _is_gen_artifact_name(child.name) for child in children):
                                        raise ValueError(
                                            'Local semantic generation directory contains unrecognized entries; nothing deleted.'
                                        )
                                    for child in children:
                                        child.unlink()
                                        removed.append(str(child))
                                    _fsync_dir(gdir)
                                    gdir.rmdir()
                                    removed.append(str(gdir))
                                _fsync_dir(gens_dir)
                            _finish_local_op(cand_root, 'generation', gid)
                        # Step 3: Verify parent dir + all files per shard before unlinking, fsync, then clear journal.
                        for sid, scope in sorted(plan['shard_cleanup'].items()):
                            shards_present = _require_ordinary_dir_or_missing(
                                shards_dir, 'Local semantic shards directory must be an ordinary directory.'
                            )
                            if shards_present:
                                shard_targets: list[Path] = []
                                for sp in _shard_files_for_scope(shards_dir, sid, scope=scope):
                                    if _require_ordinary_file_or_missing(
                                        sp, f'Local semantic shard file must be an ordinary file: {sp.name}'
                                    ):
                                        shard_targets.append(sp)
                                for sp in shard_targets:
                                    sp.unlink()
                                    removed.append(str(sp))
                                _fsync_dir(shards_dir)
                            _finish_local_op(cand_root, 'shard', sid)
                        # Step 4: Discard completed stale build journals for retained items (empty when uncertain).
                        ops_dir = cand_root / 'operations'
                        if plan['completed_operation_paths'] and _require_ordinary_dir_or_missing(
                            ops_dir, 'Local semantic operations require an ordinary directory.'
                        ):
                            ops_changed = False
                            for op_str in plan['completed_operation_paths']:
                                op_p = Path(op_str)
                                if _require_ordinary_file_or_missing(
                                    op_p, f'Local semantic operation journal must be an ordinary file: {op_p.name}'
                                ):
                                    op_p.unlink(missing_ok=True)
                                    ops_changed = True
                            if ops_changed:
                                _fsync_dir(ops_dir)
                        results[name] = {**plan, 'applied': True, 'removed_paths': removed}
                        total_reclaimable += int(plan['reclaimable_bytes'])
                    finally:
                        fcntl.flock(lock, fcntl.LOCK_UN)
        except (OSError, ValueError) as exc:
            results[name] = {'applied': False, 'deferred': f'Compaction deferred ({type(exc).__name__}).'}
    any_applied = bool(apply and any(r.get('applied') for r in results.values()))
    return {'applied': any_applied, 'reclaimable_bytes': total_reclaimable, 'candidates': results}
