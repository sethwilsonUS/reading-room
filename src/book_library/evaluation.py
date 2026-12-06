"""Private golden query set, candidate extraction, pilot baseline reference, and retrieval evaluation harness.

All golden-set queries, relevance judgments, and evaluation reports live inside
the library's private `.library/evaluation/` directory and never enter Git or
public fixtures. The frozen pilot under `.library/pilot/` is read-only.
Evaluation defaults to cached-only semantic queries so no paid API calls happen
unexpectedly.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import errno
import fcntl
import gc
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
from typing import Any, Callable

import numpy as np

from . import semantic as provider
from . import semantic_library
from .budget import paid_requests_are_allowed, track_requests
from .storage import now, stable, uid

SCHEMA_VERSION = 1
REPORT_SCHEMA_VERSION = 1
BASELINE_SCHEMA_VERSION = 1
PILOT_MAX_K = 10

QUERY_TYPES: tuple[str, ...] = (
    'direct',
    'connection',
    'scripture',
    'entity',
    'conceptual',
    'no_support',
)
QUERY_TYPE_LABELS: dict[str, str] = {
    'direct': 'Direct passage or phrase',
    'connection': 'Cross-book connection',
    'scripture': 'Scripture reference or commentary',
    'entity': 'Person, work, or named entity',
    'conceptual': 'Conceptual or thematic question',
    'no_support': 'No supporting holding (unanswerable)',
}
QUERY_STATUSES: tuple[str, ...] = ('pending', 'approved', 'skipped')
DEFAULT_KS: tuple[int, ...] = (1, 3, 5, 10)
DEFAULT_BOOTSTRAP_RESAMPLES = 2000
DEFAULT_CONFIDENCE_LEVEL = 0.95
DEFAULT_SEED = 20261201
MAX_QUERY_LENGTH = 1500
MAX_NOTES_LENGTH = 4000
MAX_SOURCE_FILE_BYTES = 10_000_000
MAX_CANDIDATES_PER_QUERY = 25

_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}')
_REPORT_ID_RE = re.compile(r'eval_[0-9a-f]{20}')
_QUERY_HASH_RE = re.compile(r'^[0-9a-f]{64}$')
_MISSING = object()
_RAISE = object()
MAX_STATE_FILE_BYTES = 50_000_000

_SCRIPTURE_BOOKS = (
    r'genesis|gen|exodus|exod|ex|leviticus|lev|numbers|num|deuteronomy|deut|dt|'
    r'joshua|josh|judges|judg|ruth|[12]\s*samuel|[12]\s*sam|[12]\s*kings|[12]\s*kgs|'
    r'[12]\s*chronicles|[12]\s*chr|ezra|nehemiah|neh|esther|esth|job|psalms?|ps|psa|'
    r'proverbs|prov|ecclesiastes|eccl|song\s+of\s+songs|song\s+of\s+solomon|isaiah|isa|'
    r'jeremiah|jer|lamentations|lam|ezekiel|ezek|daniel|dan|hosea|hos|joel|amos|'
    r'obadiah|obad|jonah|micah|mic|nahum|habakkuk|hab|zephaniah|zeph|haggai|hag|'
    r'zechariah|zech|malachi|mal|matthew|matt|mt|mark|mk|luke|lk|john|jn|acts|'
    r'romans|rom|[12]\s*corinthians|[12]\s*cor|galatians|gal|ephesians|eph|'
    r'philippians|phil|colossians|col|[12]\s*thessalonians|[12]\s*thess|'
    r'[12]\s*timothy|[12]\s*tim|titus|philemon|phlm|hebrews|heb|james|jas|'
    r'[12]\s*peter|[12]\s*pet|[123]\s*john|[123]\s*jn|jude|revelation|rev'
)
_SCRIPTURE_RE = re.compile(rf'\b(?:{_SCRIPTURE_BOOKS})\.?\s+\d+(?::\d+(?:\s*[–-]\s*\d+(?::\d+)?)?)?\b', re.I)
_CONCEPTUAL_RE = re.compile(
    r'\b(?:how\s+(?:does|do|did|can|should)|why\s+(?:does|do|did)|what\s+(?:is|are)\s+the\s+(?:role|meaning|relationship|significance|theology)|'
    r'relationship\s+between|connection\s+between|compare|contrast|theology\s+of|concept\s+of|'
    r'meaning\s+of|themes?\s+of|perspectives?\s+on|metaphors?\s+for)\b',
    re.I,
)
_ENTITY_WORDS_RE = re.compile(r'^[A-Z][a-z]+(?:\s+(?:of|the|de|van|von|al|st\.?|[A-Z][a-z]+)){1,4}$')


class EvaluationConflictError(ValueError):
    """Raised when a golden-set edit targets a stale version."""


class EvaluationNotFoundError(LookupError):
    """Raised when a golden-set query or evaluation report cannot be found."""


@dataclass(frozen=True)
class RetrievalHit:
    """Single ranked retrieval hit returned by an evaluation engine."""

    passage_id: str
    work_id: str | None = None
    section_id: str | None = None
    score: float | None = None
    match_kind: str = 'direct'


@dataclass(frozen=True)
class RetrievalResponse:
    """Structured engine output for one evaluation query."""

    hits: list[RetrievalHit]
    direct_count: int | None = None
    latency_ms: float | None = None
    warnings: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    fusion_ms: float | None = None
    rerank_ms: float | None = None


@dataclass(frozen=True)
class EngineSpec:
    """Registered retrieval engine adapter for evaluation comparisons."""

    name: str
    description: str
    runner: Callable[[Any, str, int, dict[str, Any]], RetrievalResponse]
    local_only: bool = True
    max_k: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _reject_non_finite_json_constant(token: str) -> Any:
    raise ValueError(f'Non-finite JSON constant "{token}" is not allowed.')


MAX_JSON_DEPTH = 128


def _validate_parsed_json_utf8(root: Any) -> Any:
    """Reject lone UTF-16 surrogates or excessive nesting depth anywhere in parsed JSON."""
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            raise ValueError('JSON nesting depth exceeds supported limit.')
        if isinstance(node, float):
            if not math.isfinite(node):
                raise ValueError('Non-finite JSON number is not allowed.')
        elif isinstance(node, str):
            _ensure_utf8_text(node, 'JSON string')
        elif isinstance(node, list):
            next_depth = depth + 1
            for item in node:
                stack.append((item, next_depth))
        elif isinstance(node, dict):
            next_depth = depth + 1
            for k, v in node.items():
                if isinstance(k, str):
                    _ensure_utf8_text(k, 'JSON key')
                stack.append((v, next_depth))
    return root


def _loads_strict_json(raw_text: str) -> Any:
    try:
        parsed = json.loads(raw_text, parse_constant=_reject_non_finite_json_constant)
    except RecursionError:
        raise ValueError('JSON nesting depth exceeds supported limit.') from None
    return _validate_parsed_json_utf8(parsed)


def _ensure_utf8_text(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f'{label} must be a string.')
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError(f'{label} must contain valid UTF-8 text.') from None
    return value


def _ensure_finite_json_value(value: Any, label: str = 'value', *, _depth: int = 0) -> Any:
    if _depth > MAX_JSON_DEPTH:
        raise ValueError(f'{label} nesting depth exceeds supported limit.')
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f'{label} must contain only finite numbers.')
        return value
    if isinstance(value, str):
        return _ensure_utf8_text(value, label)
    if isinstance(value, (list, tuple)):
        return [_ensure_finite_json_value(item, label, _depth=_depth + 1) for item in value]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key = _ensure_utf8_text(k, f'{label} key')
            cleaned[key] = _ensure_finite_json_value(v, f'{label}.{key}', _depth=_depth + 1)
        return cleaned
    raise ValueError(f'{label} must be JSON-serializable.')


def _canonical_hash(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _validate_no_control_chars(value: str, label: str, *, allow_multiline: bool = False) -> str:
    normalized = value.replace('\r\n', '\n').replace('\r', '\n') if allow_multiline else value
    allowed = {'\n', '\t'} if allow_multiline else {'\n', '\r', '\t'}
    if any((ord(ch) < 32 and ch not in allowed) or ord(ch) == 127 for ch in normalized):
        raise ValueError(f'{label} cannot contain control characters.')
    return normalized


def _normalize_query(text: str, *, preserve_spacing: bool = False) -> str:
    _ensure_utf8_text(text, 'Query text')
    _validate_no_control_chars(text, 'Query text', allow_multiline=False)
    cleaned = text if preserve_spacing else ' '.join(text.split())
    if not cleaned.strip() or len(cleaned) > MAX_QUERY_LENGTH:
        raise ValueError(f'Enter a query between 1 and {MAX_QUERY_LENGTH} characters.')
    return cleaned


def _normalize_notes(value: Any, label: str = 'Notes') -> str:
    if not isinstance(value, str):
        raise ValueError(f'{label} must be a string.')
    _ensure_utf8_text(value, label)
    normalized = _validate_no_control_chars(value, label, allow_multiline=True)
    if len(normalized) > MAX_NOTES_LENGTH:
        raise ValueError(f'{label} must be at most {MAX_NOTES_LENGTH:,} characters.')
    return normalized


def _query_key(text: str) -> str:
    return ' '.join(text.split()).casefold()


def _is_valid_identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value)) and '..' not in value


def _validate_identifier(value: str, label: str = 'identifier') -> str:
    if not _is_valid_identifier(value):
        raise ValueError(f'Invalid {label}.')
    return value


def _optional_engine_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if _is_valid_identifier(cleaned) else None


def _is_real_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _validate_seed(seed: Any) -> int:
    if not _is_real_int(seed) or seed < 0:
        raise ValueError('Random seed must be a nonnegative integer.')
    return int(seed)


_UNSUPPORTED_DIR_FSYNC_ERRNOS = frozenset(
    err
    for name in ('EINVAL', 'EOPNOTSUPP', 'ENOTSUP')
    if (err := getattr(errno, name, None)) is not None
)


def _safe_exc_message(exc: BaseException) -> str:
    """Format an exception message without exposing OS filesystem paths from OSError.filename."""
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return str(exc) or type(exc).__name__


def _split_jsonl_lines(raw_text: str) -> list[str]:
    """Split JSONL text strictly on physical LF/CRLF boundaries without splitting on U+2028/U+2029/U+0085."""
    return [line.rstrip('\r') for line in raw_text.split('\n')]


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


_NON_ORDINARY_FILE_ERRNOS = frozenset(
    err
    for name in ('ELOOP', 'EISDIR', 'ENOTDIR', 'ENXIO')
    if (err := getattr(errno, name, None)) is not None
)


def _lstat_optional(path: Path, label: str, *, kind: str = 'directory') -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in _NON_ORDINARY_FILE_ERRNOS:
            raise ValueError(f'{label} must be an ordinary {kind}.') from None
        raise ValueError(f'{label} is not accessible.') from None


def _check_ordinary_dir(path: Path, label: str) -> Path:
    st = _lstat_optional(path, label, kind='directory')
    if st is None:
        return path
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f'{label} must be an ordinary directory.')
    return path


def _mkdir_ordinary(path: Path, label: str) -> Path:
    st = _lstat_optional(path, label, kind='directory')
    if st is None:
        try:
            path.mkdir(parents=False, exist_ok=True)
        except OSError as exc:
            if exc.errno in _NON_ORDINARY_FILE_ERRNOS:
                raise ValueError(f'{label} must be an ordinary directory.') from None
            raise ValueError(f'{label} is not accessible.') from None
        _check_ordinary_dir(path, label)
        _fsync_dir(path.parent)
        _fsync_dir(path)
    elif stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f'{label} must be an ordinary directory.')
    return path


def _mkdir_ordinary_chain(path: Path, label: str, *, root_guard: Path | None = None) -> Path:
    """Create missing ordinary directories one level at a time without traversing symlinks."""
    if root_guard is not None:
        root_st = _lstat_optional(root_guard, 'Library root', kind='directory')
        if root_st is not None and (stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode)):
            raise ValueError('Library root must be an ordinary directory.')
    missing: list[Path] = []
    cursor = path
    while True:
        st = _lstat_optional(cursor, label, kind='directory')
        if st is not None:
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise ValueError(f'{label} must be an ordinary directory.')
            break
        missing.append(cursor)
        if cursor == cursor.parent:
            raise ValueError(f'{label} is not accessible.')
        cursor = cursor.parent
    if root_guard is not None:
        try:
            rel = cursor.relative_to(root_guard)
        except ValueError:
            rel = None
        if rel is not None:
            check = root_guard
            for part in rel.parts:
                check = check / part
                _check_ordinary_dir(check, label)
    for target in reversed(missing):
        _mkdir_ordinary(target, label)
    return path


def _read_ordinary_bytes(
    path: Path,
    *,
    label: str,
    max_bytes: int = MAX_SOURCE_FILE_BYTES,
    missing: Any = _RAISE,
) -> bytes | Any:
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if missing is not _RAISE:
            return missing
        raise
    except OSError as exc:
        if exc.errno in _NON_ORDINARY_FILE_ERRNOS:
            raise ValueError(f'{label} must be an ordinary file, not a symbolic link or directory.') from None
        raise ValueError(f'{label} is not accessible.') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f'{label} must be an ordinary file.')
        if st.st_size > max_bytes:
            raise ValueError(f'{label} exceeds {max_bytes:,} bytes.')
        chunks: list[bytes] = []
        total = 0
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                raise ValueError(f'{label} could not be read.') from None
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f'{label} exceeds {max_bytes:,} bytes.')
            chunks.append(chunk)
        return b''.join(chunks)
    finally:
        os.close(fd)


def _read_ordinary_json(
    path: Path,
    *,
    label: str,
    max_bytes: int = MAX_STATE_FILE_BYTES,
    missing: Any = _RAISE,
) -> Any:
    raw_bytes = _read_ordinary_bytes(path, label=label, max_bytes=max_bytes, missing=missing)
    if missing is not _RAISE and raw_bytes is missing:
        return missing
    try:
        text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError(f'{label} is not valid UTF-8.') from None
    try:
        return _loads_strict_json(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f'{label} is malformed JSON: {exc}') from None


def _atomic_json_strict(
    path: Path,
    data: Any,
    *,
    label: str = 'Evaluation file',
    max_bytes: int = MAX_STATE_FILE_BYTES,
) -> None:
    target = Path(path)
    _check_ordinary_dir(target.parent, f'{label} directory')
    _ensure_ordinary_file(target, label)
    try:
        payload = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError) as exc:
        raise ValueError(f'{label} contains non-serializable, non-finite, or invalid UTF-8 data: {exc}') from None
    if len(payload) > max_bytes:
        raise ValueError(f'{label} exceeds {max_bytes:,} bytes.')
    fd, name = tempfile.mkstemp(prefix='.' + target.name, dir=target.parent)
    replaced = False
    try:
        try:
            stream = os.fdopen(fd, 'wb')
        except BaseException:
            os.close(fd)
            raise
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, target)
        replaced = True
        _fsync_dir(target.parent)
    finally:
        if not replaced:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass


@contextlib.contextmanager
def _eval_writer(lib):
    root_guard = Path(lib.root) if getattr(lib, 'root', None) is not None else None
    state = _mkdir_ordinary_chain(Path(lib.state), 'Private library state', root_guard=root_guard)
    root = _mkdir_ordinary(state / 'evaluation', 'Private evaluation storage')
    lock_path = root / 'writer.lock'
    lock_st = _lstat_optional(lock_path, 'Private evaluation lock file', kind='file')
    if lock_st is not None and (stat.S_ISLNK(lock_st.st_mode) or not stat.S_ISREG(lock_st.st_mode)):
        raise ValueError('Private evaluation lock file must be an ordinary file, not a symbolic link.')
    existed = lock_st is not None
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno in _NON_ORDINARY_FILE_ERRNOS:
            raise ValueError('Private evaluation lock file must be an ordinary file, not a symbolic link.') from None
        raise ValueError('Private evaluation lock file is not accessible.') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Private evaluation lock file must be an ordinary file.')
        if not existed:
            _fsync_dir(root)
        lock_file = os.fdopen(fd, 'r+b')
    except BaseException:
        os.close(fd)
        raise
    with lock_file as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield root
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _dedupe_ids(values: list[str] | tuple[str, ...] | None, label: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise ValueError(f'{label} must be a list of strings.')
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        if not isinstance(item, str):
            raise ValueError(f'Invalid {label}.')
        cleaned = _validate_identifier(item.strip(), label)
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def classify_query_type(query: str) -> str:
    """Tentatively classify an unlabelled query; always editable during review."""
    cleaned = _normalize_query(query)
    if _SCRIPTURE_RE.search(cleaned):
        return 'scripture'
    if (cleaned.startswith('"') and cleaned.endswith('"')) or (cleaned.startswith('“') and cleaned.endswith('”')):
        return 'direct'
    if _CONCEPTUAL_RE.search(cleaned):
        return 'conceptual'
    if _ENTITY_WORDS_RE.match(cleaned) and len(cleaned.split()) <= 5:
        return 'entity'
    return 'direct'


def _eval_root(lib) -> Path:
    state = _check_ordinary_dir(Path(lib.state), 'Private library state')
    return _check_ordinary_dir(state / 'evaluation', 'Private evaluation storage')


def _ensure_ordinary_file(path: Path, label: str) -> Path:
    st = _lstat_optional(path, label, kind='file')
    if st is None:
        return path
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f'{label} must be an ordinary file.')
    return path


def _golden_set_path(lib) -> Path:
    return _ensure_ordinary_file(_eval_root(lib) / 'golden-set.json', 'Golden query set')


def _baseline_path(lib) -> Path:
    return _ensure_ordinary_file(_eval_root(lib) / 'baseline-pilot.json', 'Pilot baseline reference')


def _reports_dir(lib) -> Path:
    return _check_ordinary_dir(_eval_root(lib) / 'reports', 'Evaluation reports directory')


def _latest_report_path(lib) -> Path:
    return _ensure_ordinary_file(_eval_root(lib) / 'latest-report.json', 'Latest evaluation report')


def _empty_golden_set() -> dict[str, Any]:
    return {
        'schema_version': SCHEMA_VERSION,
        'name': 'library-golden-set',
        'description': 'Private retrieval evaluation questions and relevance judgments.',
        'created_at': None,
        'updated_at': None,
        'version': 0,
        'query_types': list(QUERY_TYPES),
        'queries': [],
    }


def _optional_utf8_text(value: Any, label: str, *, default: str = '', max_len: int | None = None) -> str:
    if value is None:
        result = default
    elif isinstance(value, str):
        result = _ensure_utf8_text(value, label)
    else:
        raise ValueError(f'{label} must be a string.')
    return result[:max_len] if max_len is not None else result


def _optional_timestamp(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f'{label} must be a string or null.')
    return _ensure_utf8_text(value, label)


def _normalize_candidate(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError('Invalid candidate passage record.')
    raw_pid = raw.get('passage_id')
    if not isinstance(raw_pid, str):
        raise ValueError('Invalid candidate passage ID.')
    passage_id = _validate_identifier(raw_pid, 'candidate passage ID')
    raw_engines = raw.get('candidate_engines')
    if raw_engines is None:
        engines: list[str] = []
    elif isinstance(raw_engines, list):
        engines = []
        for entry in raw_engines:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError('candidate_engines must contain non-empty strings.')
            engines.append(_ensure_utf8_text(entry, 'candidate engine'))
    else:
        raise ValueError('candidate_engines must be a list of strings.')
    raw_rank = raw.get('candidate_rank')
    if raw_rank is None:
        candidate_rank = None
    elif _is_real_int(raw_rank) and raw_rank > 0:
        candidate_rank = int(raw_rank)
    else:
        raise ValueError('candidate_rank must be a positive integer or null.')
    raw_offset = raw.get('read_offset', 0)
    if raw_offset is None:
        read_offset = 0
    elif _is_real_int(raw_offset) and raw_offset >= 0:
        read_offset = int(raw_offset)
    else:
        raise ValueError('candidate read_offset must be a nonnegative integer.')
    return {
        'passage_id': passage_id,
        'work_id': _optional_utf8_text(raw.get('work_id'), 'candidate work_id'),
        'section_id': _optional_utf8_text(raw.get('section_id'), 'candidate section_id'),
        'title': _optional_utf8_text(raw.get('title'), 'candidate title', max_len=500),
        'attribution': _optional_utf8_text(raw.get('attribution'), 'candidate attribution', max_len=500),
        'heading': _optional_utf8_text(raw.get('heading'), 'candidate heading', max_len=500),
        'location': _optional_utf8_text(raw.get('location'), 'candidate location', max_len=500),
        'excerpt': _optional_utf8_text(raw.get('excerpt'), 'candidate excerpt', max_len=900),
        'read_offset': read_offset,
        'candidate_engines': list(dict.fromkeys(engines)),
        'candidate_rank': candidate_rank,
    }


def _normalize_query_record(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError('Invalid golden-set query record.')
    raw_id = raw.get('id')
    if not isinstance(raw_id, str):
        raise ValueError('Invalid query ID.')
    qid = _validate_identifier(raw_id, 'query ID')
    raw_query = raw.get('query')
    if not isinstance(raw_query, str):
        raise ValueError('Query text must be a string.')
    query = _normalize_query(raw_query, preserve_spacing=True)
    if 'query_type' in raw:
        raw_qtype = raw['query_type']
        if not isinstance(raw_qtype, str) or raw_qtype not in QUERY_TYPES:
            raise ValueError(f'Query type must be one of: {", ".join(QUERY_TYPES)}.')
        qtype = raw_qtype
    else:
        qtype = 'direct'
    if 'status' in raw:
        raw_status = raw['status']
        if not isinstance(raw_status, str) or raw_status not in QUERY_STATUSES:
            raise ValueError(f'Query status must be one of: {", ".join(QUERY_STATUSES)}.')
        status = raw_status
    else:
        status = 'pending'
    relevant = _dedupe_ids(raw.get('relevant_passage_ids') if raw.get('relevant_passage_ids') is not None else [], 'relevant passage ID')
    not_relevant = [
        pid for pid in _dedupe_ids(raw.get('not_relevant_passage_ids') if raw.get('not_relevant_passage_ids') is not None else [], 'not-relevant passage ID')
        if pid not in relevant
    ]
    raw_candidates = raw.get('candidates')
    if raw_candidates is None:
        raw_candidates = []
    elif not isinstance(raw_candidates, list):
        raise ValueError('Golden-set query candidates must be a list.')
    candidates = []
    seen_candidates: set[str] = set()
    for item in raw_candidates:
        normalized = _normalize_candidate(item)
        if normalized['passage_id'] not in seen_candidates:
            seen_candidates.add(normalized['passage_id'])
            candidates.append(normalized)
    relevant_sections = _dedupe_ids(raw.get('relevant_section_ids') if raw.get('relevant_section_ids') is not None else [], 'relevant section ID')
    if 'explicit_relevant_section_ids' in raw and raw.get('explicit_relevant_section_ids') is not None:
        explicit_sections = _dedupe_ids(raw.get('explicit_relevant_section_ids'), 'explicit relevant section ID')
    else:
        relevant_set = set(relevant)
        derived_from_candidates = {
            c['section_id']
            for c in candidates
            if c['passage_id'] in relevant_set and c.get('section_id')
        }
        explicit_sections = [
            sid for sid in relevant_sections
            if sid not in derived_from_candidates
        ]
    relevant_sections = list(dict.fromkeys([*explicit_sections, *relevant_sections]))
    relevant_works = _dedupe_ids(raw.get('relevant_work_ids') if raw.get('relevant_work_ids') is not None else [], 'relevant work ID')
    raw_cached_engines = raw.get('cached_embedding_engines')
    if raw_cached_engines is None:
        raw_cached_engines = []
    elif not isinstance(raw_cached_engines, list):
        raise ValueError('cached_embedding_engines must be a list.')
    cached_engines: list[str] = []
    for entry in raw_cached_engines:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError('cached_embedding_engines must contain non-empty strings.')
        cached_engines.append(_ensure_utf8_text(entry, 'cached embedding engine'))
    raw_has_cached = raw.get('has_cached_embedding')
    if raw_has_cached is None:
        has_cached = bool(cached_engines)
    elif isinstance(raw_has_cached, bool):
        has_cached = raw_has_cached
    else:
        raise ValueError('has_cached_embedding must be a boolean.')
    raw_notes = raw.get('notes')
    notes = '' if raw_notes is None else _normalize_notes(raw_notes, 'Notes')
    source = _optional_utf8_text(raw.get('source'), 'source', default='manual') or 'manual'
    source_detail = _optional_utf8_text(raw.get('source_detail'), 'source_detail', max_len=500)
    return {
        'id': qid,
        'query': query,
        'query_type': qtype,
        'status': status,
        'source': source,
        'source_detail': source_detail,
        'has_cached_embedding': has_cached,
        'cached_embedding_engines': list(dict.fromkeys(cached_engines)),
        'relevant_passage_ids': relevant,
        'explicit_relevant_section_ids': explicit_sections,
        'relevant_section_ids': relevant_sections,
        'relevant_work_ids': relevant_works,
        'not_relevant_passage_ids': not_relevant,
        'candidates': candidates,
        'notes': notes,
        'created_at': _optional_timestamp(raw.get('created_at'), 'created_at'),
        'updated_at': _optional_timestamp(raw.get('updated_at'), 'updated_at'),
        'reviewed_at': _optional_timestamp(raw.get('reviewed_at'), 'reviewed_at'),
    }


def _load_golden_set_with_exists(lib) -> tuple[dict[str, Any], bool]:
    """Read the private golden set in a single atomic open, returning (data, existed)."""
    path = _golden_set_path(lib)
    raw = _read_ordinary_json(path, label='Golden query set', max_bytes=MAX_STATE_FILE_BYTES, missing=_MISSING)
    if raw is _MISSING:
        return _empty_golden_set(), False
    if not isinstance(raw, dict) or not isinstance(raw.get('queries'), list):
        raise ValueError('The private golden query set file is malformed.')
    queries = [_normalize_query_record(item) for item in raw['queries']]
    seen_ids: set[str] = set()
    for q in queries:
        if q['id'] in seen_ids:
            raise ValueError(f'The private golden query set contains duplicate query ID "{q["id"]}".')
        seen_ids.add(q['id'])
    version = raw.get('version', 1)
    if not _is_real_int(version) or version < 0:
        raise ValueError('The private golden query set has an invalid version.')
    schema_version = raw.get('schema_version', SCHEMA_VERSION)
    if not _is_real_int(schema_version) or schema_version < 1:
        raise ValueError('The private golden query set has an invalid schema_version.')
    return {
        'schema_version': int(schema_version),
        'name': _optional_utf8_text(raw.get('name'), 'Golden query set name', default='library-golden-set') or 'library-golden-set',
        'description': _optional_utf8_text(
            raw.get('description'),
            'Golden query set description',
            default='Private retrieval evaluation questions and relevance judgments.',
        ) or 'Private retrieval evaluation questions and relevance judgments.',
        'created_at': _optional_timestamp(raw.get('created_at'), 'created_at'),
        'updated_at': _optional_timestamp(raw.get('updated_at'), 'updated_at'),
        'version': version,
        'query_types': list(QUERY_TYPES),
        'queries': queries,
    }, True


def load_golden_set(lib) -> dict[str, Any]:
    """Read the private golden set without creating files or mutating library state."""
    golden, _ = _load_golden_set_with_exists(lib)
    return golden


def _save_golden_set_locked(lib, data: dict[str, Any]) -> dict[str, Any]:
    stamp = now()
    data['schema_version'] = SCHEMA_VERSION
    data['query_types'] = list(QUERY_TYPES)
    if not data.get('created_at'):
        data['created_at'] = stamp
    data['updated_at'] = stamp
    data['version'] = int(data.get('version', 0)) + 1
    _atomic_json_strict(_golden_set_path(lib), data, label='Golden query set')
    return data


def _is_ordinary_regular_file(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _is_ordinary_directory(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)


def _known_semantic_configs(lib) -> list[dict[str, Any]]:
    """Collect known semantic query-cache configs strictly read-only."""
    configs: dict[str, dict[str, Any]] = {}
    state = Path(lib.state)
    if not _is_ordinary_directory(state):
        return []
    root = state / 'semantic'
    if _is_ordinary_directory(root):
        candidates: list[Path] = [
            root / 'current.json',
            root / 'windowing-openai.json',
        ]
        snapshots = root / 'snapshots'
        if _is_ordinary_directory(snapshots):
            try:
                with os.scandir(snapshots) as entries:
                    snap_paths = sorted(
                        (snapshots / entry.name for entry in entries if entry.name.endswith('.json') and entry.is_file(follow_symlinks=False)),
                        key=lambda p: p.name,
                    )
                candidates.extend(snap_paths)
            except OSError:
                pass
        generations = root / 'generations'
        if _is_ordinary_directory(generations):
            try:
                with os.scandir(generations) as entries:
                    gen_dirs = sorted(
                        (generations / entry.name for entry in entries if entry.is_dir(follow_symlinks=False)),
                        key=lambda p: p.name,
                    )
                for gen_dir in gen_dirs:
                    candidates.append(gen_dir / 'generation.json')
            except OSError:
                pass
        for path in candidates:
            try:
                payload = _read_ordinary_json(path, label=path.name, max_bytes=MAX_SOURCE_FILE_BYTES, missing=_MISSING)
            except (OSError, ValueError):
                continue
            if payload is _MISSING or not isinstance(payload, dict):
                continue
            cfg = payload.get('config') if isinstance(payload.get('config'), dict) else payload
            if isinstance(cfg, dict) and cfg.get('engine') in ('local', 'openai') and cfg.get('model') and cfg.get('dimensions'):
                try:
                    configs[_canonical_hash(cfg)] = cfg
                except (TypeError, ValueError):
                    continue
    pilot = state / 'pilot'
    if _is_ordinary_directory(pilot):
        for engine in ('local', 'openai'):
            engine_dir = pilot / engine
            if not _is_ordinary_directory(engine_dir):
                continue
            info_path = engine_dir / 'engine.json'
            try:
                info = _read_ordinary_json(info_path, label=info_path.name, max_bytes=MAX_SOURCE_FILE_BYTES, missing=_MISSING)
            except (OSError, ValueError):
                continue
            if info is _MISSING or not isinstance(info, dict):
                continue
            keys = (
                'cache_version', 'engine', 'model', 'model_revision', 'dimensions',
                'normalization', 'metric', 'passage_prefix', 'query_prefix',
                'window_tokenizer', 'window_tokenizer_revision', 'window_max_tokens',
            )
            if all(k in info for k in keys):
                cfg = {k: info[k] for k in keys}
                try:
                    configs[_canonical_hash(cfg)] = cfg
                except (TypeError, ValueError):
                    continue
    return list(configs.values())


def find_cached_embedding_engines(lib, query: str, *, configs: list[dict[str, Any]] | None = None) -> list[str]:
    """Check read-only whether a query already has a cached semantic query vector on disk."""
    state = Path(lib.state)
    if not _is_ordinary_directory(state):
        return []
    known = configs if configs is not None else _known_semantic_configs(lib)
    engines: set[str] = set()
    sem_queries = state / 'semantic' / 'queries'
    sem_queries_ok = _is_ordinary_directory(state / 'semantic') and _is_ordinary_directory(sem_queries)
    pilot_dir = state / 'pilot'
    pilot_ok = _is_ordinary_directory(pilot_dir)
    for cfg in known:
        engine = cfg.get('engine')
        if not isinstance(engine, str) or engine not in ('local', 'openai'):
            continue
        try:
            config_hash = _canonical_hash(cfg)
            stem = _canonical_hash({'query': query, 'kind': 'query', 'config': cfg})
        except (TypeError, ValueError, UnicodeEncodeError):
            continue
        filename = stem + '.npy'
        found_full = (
            sem_queries_ok
            and _is_ordinary_directory(sem_queries / config_hash)
            and _is_ordinary_regular_file(sem_queries / config_hash / filename)
        )
        found_pilot = (
            pilot_ok
            and _is_ordinary_directory(pilot_dir / engine)
            and _is_ordinary_directory(pilot_dir / engine / 'queries')
            and _is_ordinary_directory(pilot_dir / engine / 'queries' / config_hash)
            and _is_ordinary_regular_file(pilot_dir / engine / 'queries' / config_hash / filename)
        )
        if found_full or found_pilot:
            engines.add(engine)
    return sorted(engines)


def _iter_cached_query_records(lib) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Read private cached query metadata from `.library/semantic/queries/` without modifying it."""
    records: list[dict[str, Any]] = []
    stats = {
        'config_dirs': 0,
        'cached_vector_files': 0,
        'indexed_query_records': 0,
        'unindexed_cached_vectors': 0,
    }
    state = Path(lib.state)
    if not _is_ordinary_directory(state) or not _is_ordinary_directory(state / 'semantic'):
        return records, stats
    queries_root = state / 'semantic' / 'queries'
    if not _is_ordinary_directory(queries_root):
        return records, stats

    def scan_dir(folder: Path, config_hash: str) -> None:
        indexed_stems: set[str] = set()
        npy_stems: set[str] = set()
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            child = folder / entry.name
            if child.suffix == '.npy':
                npy_stems.add(child.stem)
                stats['cached_vector_files'] += 1
            elif child.suffix == '.json':
                try:
                    item = _read_ordinary_json(child, label=child.name, max_bytes=MAX_SOURCE_FILE_BYTES, missing=_MISSING)
                except (OSError, ValueError):
                    continue
                if item is _MISSING:
                    continue
                if isinstance(item, dict) and isinstance(item.get('query'), str) and item['query'].strip():
                    raw_hash = item.get('query_hash')
                    candidate_stem = (
                        raw_hash
                        if (isinstance(raw_hash, str) and _QUERY_HASH_RE.fullmatch(raw_hash))
                        else (child.stem if _QUERY_HASH_RE.fullmatch(child.stem) else '')
                    )
                    has_vector = bool(candidate_stem and _is_ordinary_regular_file(folder / f'{candidate_stem}.npy'))
                    if candidate_stem:
                        indexed_stems.add(candidate_stem)
                    records.append({
                        'query': item['query'],
                        'query_type': item.get('query_type'),
                        'source': 'semantic_query_cache',
                        'source_detail': f'semantic/queries/{config_hash}',
                        'engine': _optional_engine_name(item.get('engine')),
                        'cached_at': item.get('cached_at'),
                        'has_vector': has_vector,
                    })
                elif isinstance(item, list):
                    for entry_item in item:
                        if isinstance(entry_item, str) and entry_item.strip():
                            records.append({'query': entry_item, 'source': 'semantic_query_cache', 'source_detail': str(child.name)})
                        elif isinstance(entry_item, dict) and isinstance(entry_item.get('query'), str) and entry_item['query'].strip():
                            records.append({
                                'query': entry_item['query'],
                                'query_type': entry_item.get('query_type'),
                                'source': 'semantic_query_cache',
                                'source_detail': str(child.name),
                            })
            elif child.suffix == '.jsonl':
                try:
                    raw_bytes = _read_ordinary_bytes(child, label=child.name, max_bytes=MAX_SOURCE_FILE_BYTES, missing=_MISSING)
                    if raw_bytes is _MISSING:
                        continue
                    lines = _split_jsonl_lines(raw_bytes.decode('utf-8'))
                except (OSError, UnicodeDecodeError, ValueError):
                    continue
                for line in lines:
                    stripped = line.strip(' \t')
                    if not stripped:
                        continue
                    try:
                        entry_obj = _loads_strict_json(stripped)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if isinstance(entry_obj, dict) and isinstance(entry_obj.get('query'), str) and entry_obj['query'].strip():
                        qhash = entry_obj.get('query_hash')
                        if isinstance(qhash, str) and _QUERY_HASH_RE.fullmatch(qhash):
                            indexed_stems.add(qhash)
                        records.append({
                            'query': entry_obj['query'],
                            'query_type': entry_obj.get('query_type'),
                            'source': 'semantic_query_cache',
                            'source_detail': f'semantic/queries/{config_hash}/{child.name}',
                            'engine': _optional_engine_name(entry_obj.get('engine')),
                        })
        stats['unindexed_cached_vectors'] += len(npy_stems - indexed_stems)

    # Scan top-level files and per-config subdirectories.
    scan_dir(queries_root, 'root')
    try:
        with os.scandir(queries_root) as it:
            subdirs = sorted((e for e in it if e.is_dir(follow_symlinks=False)), key=lambda e: e.name)
    except OSError:
        subdirs = []
    for subdir in subdirs:
        stats['config_dirs'] += 1
        scan_dir(queries_root / subdir.name, subdir.name)
    stats['indexed_query_records'] = len(records)
    return records, stats


def _read_pilot_queries_readonly(lib) -> list[dict[str, Any]]:
    """Read `.library/pilot/queries.json` strictly read-only without modifying pilot state."""
    state = Path(lib.state)
    pilot_dir = state / 'pilot'
    if not _is_ordinary_directory(state) or not _is_ordinary_directory(pilot_dir):
        return []
    path = pilot_dir / 'queries.json'
    try:
        raw = _read_ordinary_json(path, label='Pilot queries', max_bytes=MAX_SOURCE_FILE_BYTES, missing=_MISSING)
    except (OSError, ValueError):
        return []
    if raw is _MISSING or not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get('query'), str) or not item['query'].strip():
            continue
        try:
            _ensure_utf8_text(item['query'], 'Pilot query')
        except ValueError:
            continue
        raw_kind = item.get('kind')
        explicit_qtype = raw_kind if isinstance(raw_kind, str) and raw_kind in QUERY_TYPES else None
        exp_p = item.get('expected_passage_ids')
        exp_s = item.get('expected_section_ids')
        work_id = item.get('work_id')
        item_id = item.get('id')
        source_id = item_id if isinstance(item_id, str) and item_id.strip() else 'unknown'
        result.append({
            'query': item['query'],
            'query_type': explicit_qtype,
            'source': 'pilot',
            'source_detail': f'pilot:{source_id}',
            'relevant_passage_ids': [p for p in exp_p if isinstance(p, str)] if isinstance(exp_p, list) else [],
            'relevant_section_ids': [s for s in exp_s if isinstance(s, str)] if isinstance(exp_s, list) else [],
            'relevant_work_ids': [work_id] if isinstance(work_id, str) and work_id.strip() else [],
            'notes': 'Imported from frozen pilot queries for review; frozen pilot files remain untouched.',
        })
    return result


def _read_external_query_source(path: Path) -> list[dict[str, Any]]:
    """Load candidate queries from an explicit local JSON, JSONL, or plain-text file."""
    raw_path = Path(path).expanduser()
    try:
        raw_bytes = _read_ordinary_bytes(raw_path, label=f'Candidate query source {raw_path.name}', max_bytes=MAX_SOURCE_FILE_BYTES)
    except FileNotFoundError:
        raise ValueError(f'Candidate query source must be an ordinary file: {raw_path.name}') from None
    try:
        raw_text = raw_bytes.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError(f'Candidate query source {raw_path.name} must be valid UTF-8.') from None
    suffix = raw_path.suffix.lower()
    records: list[dict[str, Any]] = []

    def add_entry(entry: Any) -> None:
        if isinstance(entry, str) and entry.strip():
            records.append({'query': entry, 'source': 'imported_file', 'source_detail': raw_path.name})
        elif isinstance(entry, dict):
            text = entry.get('query') or entry.get('q') or entry.get('text')
            if isinstance(text, str) and text.strip():
                qtype = entry.get('query_type') or entry.get('kind')
                rel_p = entry.get('relevant_passage_ids') or entry.get('expected_passage_ids') or []
                rel_s = entry.get('relevant_section_ids') or entry.get('expected_section_ids') or []
                notes_val = entry.get('notes')
                records.append({
                    'query': text,
                    'query_type': qtype if isinstance(qtype, str) and qtype in QUERY_TYPES else None,
                    'source': 'imported_file',
                    'source_detail': raw_path.name,
                    'relevant_passage_ids': [p for p in rel_p if isinstance(p, str)] if isinstance(rel_p, list) else [],
                    'relevant_section_ids': [s for s in rel_s if isinstance(s, str)] if isinstance(rel_s, list) else [],
                    'notes': notes_val if isinstance(notes_val, str) else '',
                })

    if suffix == '.jsonl':
        for line in _split_jsonl_lines(raw_text):
            stripped = line.strip(' \t')
            if not stripped:
                continue
            try:
                add_entry(_loads_strict_json(stripped))
            except (json.JSONDecodeError, ValueError):
                raise ValueError(f'Invalid JSONL line in candidate source {raw_path.name}.') from None
    elif suffix == '.json':
        try:
            payload = _loads_strict_json(raw_text)
        except (json.JSONDecodeError, ValueError):
            raise ValueError(f'Invalid JSON in candidate source {raw_path.name}.') from None
        if isinstance(payload, dict) and isinstance(payload.get('queries'), list):
            items = payload['queries']
        elif isinstance(payload, list):
            items = payload
        else:
            raise ValueError('JSON candidate source must be a list of queries or an object with a "queries" list.')
        for item in items:
            add_entry(item)
    else:
        for line in raw_text.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
            stripped = line.strip()
            if not stripped or stripped.startswith('#'):
                continue
            add_entry(stripped)
    return records


def inspect_query_cache(lib) -> dict[str, Any]:
    """Read-only summary of cached queries and pilot files available inside `.library`."""
    _, stats = _iter_cached_query_records(lib)
    state = Path(lib.state)
    pilot_dir = state / 'pilot'
    pilot_ok = _is_ordinary_directory(state) and _is_ordinary_directory(pilot_dir)
    pilot_queries_path = pilot_dir / 'queries.json'
    pilot_eval_path = pilot_dir / 'evaluation.json'
    pilot_queries_count = 0
    if pilot_ok and _is_ordinary_regular_file(pilot_queries_path):
        try:
            raw = _read_ordinary_json(pilot_queries_path, label='Pilot queries', max_bytes=MAX_SOURCE_FILE_BYTES, missing=_MISSING)
            if isinstance(raw, list):
                pilot_queries_count = len(raw)
        except (OSError, ValueError):
            pilot_queries_count = 0
    return {
        **stats,
        'pilot_queries_available': pilot_queries_count > 0,
        'pilot_queries_count': pilot_queries_count,
        'pilot_baseline_available': pilot_ok and _is_ordinary_regular_file(pilot_eval_path),
    }


def _pilot_baseline_available(lib) -> bool:
    """Cheap O(1) read-only check whether `.library/pilot/evaluation.json` exists as an ordinary file."""
    state = Path(lib.state)
    pilot_dir = state / 'pilot'
    return (
        _is_ordinary_directory(state)
        and _is_ordinary_directory(pilot_dir)
        and _is_ordinary_regular_file(pilot_dir / 'evaluation.json')
    )


def _passage_metadata(
    lib,
    passage_ids: list[str],
    *,
    work_hints: dict[str, str] | None = None,
    window_hints: dict[str, tuple[int, int]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Resolve current index details for passage IDs without opening original books.

    Batches queries per known work shard first (O(1) shard routing on sharded exact
    indexes) and falls back to batched corpus queries for any unhinted IDs.
    """
    unique_ids = list(dict.fromkeys(pid for pid in passage_ids if isinstance(pid, str) and pid))
    if not unique_ids or not lib._active():
        return {}
    result: dict[str, dict[str, Any]] = {}
    win_hints = window_hints or {}

    def record_row(row) -> None:
        data = _loads_strict_json(row['data'])
        if not isinstance(data, dict):
            raise ValueError('Passage metadata must be a JSON object.')
        text = row['text']
        pid = row['id']
        offset = 0
        win = win_hints.get(pid)
        if win is not None and text:
            char_start = max(0, int(win[0]))
            offset = min(max(0, char_start - 180), max(0, len(text) - 1))
        snippet = text[offset:offset + 700]
        excerpt = ('…' if offset > 0 else '') + snippet + ('…' if offset + 700 < len(text) else '')
        result[pid] = {
            'passage_id': pid,
            'work_id': row['work_id'],
            'section_id': row['section_id'],
            'title': row['title'],
            'attribution': row['attribution'],
            'heading': row['heading'],
            'location': str(data.get('location', ''))[:500],
            'excerpt': excerpt,
            'read_offset': offset,
        }

    by_work: dict[str, list[str]] = {}
    hints = work_hints or {}
    for pid in unique_ids:
        wid = hints.get(pid)
        if isinstance(wid, str) and wid:
            by_work.setdefault(wid, []).append(pid)

    with lib._db() as db:
        for wid, pids in by_work.items():
            for offset in range(0, len(pids), 500):
                batch = pids[offset:offset + 500]
                placeholders = ','.join('?' * len(batch))
                rows = db.execute(
                    'SELECT p.id, p.work_id, p.section_id, p.text, p.heading, p.attribution, p.data, w.title '
                    f'FROM passages p JOIN works w ON w.id = p.work_id WHERE p.work_id = ? AND p.id IN ({placeholders})',
                    [wid, *batch],
                ).fetchall()
                for row in rows:
                    record_row(row)

        remaining = [pid for pid in unique_ids if pid not in result]
        for offset in range(0, len(remaining), 500):
            batch = remaining[offset:offset + 500]
            placeholders = ','.join('?' * len(batch))
            rows = db.execute(
                'SELECT p.id, p.work_id, p.section_id, p.text, p.heading, p.attribution, p.data, w.title '
                f'FROM passages p JOIN works w ON w.id = p.work_id WHERE p.id IN ({placeholders})',
                batch,
            ).fetchall()
            for row in rows:
                record_row(row)
    return result


def pool_local_candidates(
    lib,
    query: str,
    *,
    limit: int = 5,
    include_semantic_cached: bool = True,
) -> list[dict[str, Any]]:
    """Pool candidate passages locally for human review. Never makes paid API calls."""
    limit = max(1, min(int(limit), MAX_CANDIDATES_PER_QUERY))
    if not lib._active():
        return []
    pooled: dict[str, dict[str, Any]] = {}
    exact_res = lib.search(query, engine='exact', limit=min(limit, 30), connections=min(limit, 10), hybrid=False, rerank=False)
    exact_hits = [*exact_res.get('direct', []), *exact_res.get('connections', [])]
    for rank, hit in enumerate(exact_hits[:limit], start=1):
        pid = hit['id']
        if pid in pooled:
            continue
        raw_read_offset = hit.get('read_offset', 0)
        read_offset = int(raw_read_offset) if (_is_real_int(raw_read_offset) and raw_read_offset >= 0) else 0
        pooled[pid] = {
            'passage_id': pid,
            'work_id': hit.get('work_id', ''),
            'section_id': hit.get('section_id', ''),
            'title': hit.get('title', ''),
            'attribution': hit.get('attribution', ''),
            'heading': hit.get('heading', ''),
            'location': hit.get('location', ''),
            'excerpt': hit.get('text', '')[:700],
            'read_offset': read_offset,
            'candidate_engines': ['exact'],
            'candidate_rank': rank,
        }
    if include_semantic_cached:
        try:
            sem_hits = semantic_library.search(lib, query, limit=limit, cached_only=True)
        except (ValueError, RuntimeError, OSError, ImportError):
            sem_hits = []
        missing_ids = [item['passage_id'] for item in sem_hits if item['passage_id'] not in pooled]
        hint_map = {
            item['passage_id']: item['work_id']
            for item in sem_hits
            if item['passage_id'] not in pooled and isinstance(item.get('work_id'), str) and item['work_id']
        }
        window_hints: dict[str, tuple[int, int]] = {}
        for item in sem_hits:
            pid = item['passage_id']
            if pid in pooled or pid in window_hints:
                continue
            cstart = item.get('char_start')
            cend = item.get('char_end', cstart)
            if _is_real_int(cstart) and cstart >= 0:
                end_int = int(cend) if (_is_real_int(cend) and cend >= cstart) else int(cstart)
                window_hints[pid] = (int(cstart), end_int)
        meta_map = _passage_metadata(lib, missing_ids, work_hints=hint_map, window_hints=window_hints)
        for rank, item in enumerate(sem_hits[:limit], start=1):
            pid = item['passage_id']
            if pid in pooled:
                if 'semantic_cached' not in pooled[pid]['candidate_engines']:
                    pooled[pid]['candidate_engines'].append('semantic_cached')
                continue
            meta = meta_map.get(pid)
            if not meta:
                continue
            pooled[pid] = {
                **meta,
                'candidate_engines': ['semantic_cached'],
                'candidate_rank': rank,
            }
    return [_normalize_candidate(item) for item in list(pooled.values())[:limit * 2]]


def _select_candidates(
    candidates: list[dict[str, Any]],
    *,
    limit: int,
    seed: int,
    balanced: bool,
) -> list[dict[str, Any]]:
    seed = _validate_seed(seed)
    if len(candidates) <= limit:
        return candidates
    rng = np.random.default_rng(seed)

    def pick_from_pool(pool: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
        if len(pool) <= count:
            return list(pool)
        if not balanced:
            order = rng.permutation(len(pool))[:count]
            return [pool[int(i)] for i in sorted(order)]
        buckets: dict[str, list[dict[str, Any]]] = {}
        for item in pool:
            buckets.setdefault(item['query_type'], []).append(item)
        shuffled: dict[str, list[dict[str, Any]]] = {}
        for qtype in sorted(buckets):
            items = buckets[qtype]
            perm = rng.permutation(len(items))
            shuffled[qtype] = [items[int(i)] for i in perm]
        chosen: list[dict[str, Any]] = []
        keys = sorted(shuffled)
        while len(chosen) < count and keys:
            next_keys = []
            for qtype in keys:
                if shuffled[qtype] and len(chosen) < count:
                    chosen.append(shuffled[qtype].pop(0))
                if shuffled[qtype]:
                    next_keys.append(qtype)
            keys = next_keys
        return chosen

    cached = [c for c in candidates if c['has_cached_embedding']]
    uncached = [c for c in candidates if not c['has_cached_embedding']]
    if len(cached) >= limit:
        return pick_from_pool(cached, limit)
    return cached + pick_from_pool(uncached, limit - len(cached))


def extract_candidates(
    lib,
    *,
    sources: list[Path | str] | None = None,
    include_pilot: bool = False,
    limit: int = 100,
    seed: int = DEFAULT_SEED,
    balanced: bool = True,
    populate_candidates: bool = True,
    candidates_per_query: int = 5,
    cached_only_candidates: bool = False,
    include_semantic_cached_candidates: bool = True,
    merge: bool = True,
) -> dict[str, Any]:
    """Extract candidate evaluation queries from private caches/sources into `.library/evaluation/golden-set.json`.

    Existing reviewed queries and judgments are preserved when `merge=True`.
    Never modifies `.library/pilot/` and never makes paid API requests.
    """
    seed = _validate_seed(seed)
    limit = max(1, min(int(limit), 2000))
    raw_items, cache_stats = _iter_cached_query_records(lib)
    if include_pilot:
        raw_items.extend(_read_pilot_queries_readonly(lib))
    for source in sources or []:
        raw_items.extend(_read_external_query_source(Path(source)))

    configs = _known_semantic_configs(lib)
    deduped: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        raw_query = item.get('query', '')
        preserve = bool(item.get('has_vector'))
        try:
            query_text = _normalize_query(str(raw_query), preserve_spacing=preserve)
        except ValueError:
            continue
        key = _query_key(query_text)
        cached_engines = find_cached_embedding_engines(lib, query_text, configs=configs)
        sidecar_engine = _optional_engine_name(item.get('engine'))
        if item.get('has_vector') and sidecar_engine and str(raw_query) == query_text and sidecar_engine not in cached_engines:
            cached_engines = sorted({*cached_engines, sidecar_engine})
        raw_qtype = item.get('query_type')
        explicit_qtype = isinstance(raw_qtype, str) and raw_qtype in QUERY_TYPES
        qtype = raw_qtype if explicit_qtype else classify_query_type(query_text)
        candidate = {
            'query': query_text,
            'query_type': qtype,
            '_explicit_query_type': explicit_qtype,
            'source': str(item.get('source') or 'semantic_query_cache'),
            'source_detail': str(item.get('source_detail') or ''),
            'has_cached_embedding': bool(cached_engines),
            'cached_embedding_engines': cached_engines,
            'relevant_passage_ids': _dedupe_ids(item.get('relevant_passage_ids') or [], 'relevant passage ID'),
            'relevant_section_ids': _dedupe_ids(item.get('relevant_section_ids') or [], 'relevant section ID'),
            'relevant_work_ids': _dedupe_ids(item.get('relevant_work_ids') or [], 'relevant work ID'),
            'notes': _optional_utf8_text(item.get('notes'), 'Notes', max_len=MAX_NOTES_LENGTH),
        }
        prior = deduped.get(key)
        if prior is None:
            deduped[key] = candidate
        else:
            # Prefer the exact string that matches a cached query vector on disk.
            if not prior['has_cached_embedding'] and candidate['has_cached_embedding']:
                prior['query'] = candidate['query']
                prior['cached_embedding_engines'] = list(candidate['cached_embedding_engines'])
                prior['has_cached_embedding'] = True
            elif prior['query'] == candidate['query']:
                merged_engines = sorted({*prior['cached_embedding_engines'], *candidate['cached_embedding_engines']})
                prior['cached_embedding_engines'] = merged_engines
                prior['has_cached_embedding'] = bool(merged_engines)
            prior_has_ids = bool(prior['relevant_passage_ids'] or prior['relevant_section_ids'])
            cand_has_ids = bool(candidate['relevant_passage_ids'] or candidate['relevant_section_ids'])
            if not prior_has_ids and cand_has_ids:
                prior['relevant_passage_ids'] = candidate['relevant_passage_ids']
                prior['relevant_section_ids'] = candidate['relevant_section_ids']
                prior['relevant_work_ids'] = candidate['relevant_work_ids']
                prior_has_ids = True
                if candidate['_explicit_query_type'] or not prior['_explicit_query_type']:
                    prior['query_type'] = candidate['query_type']
                    prior['_explicit_query_type'] = candidate['_explicit_query_type']
            elif not prior['_explicit_query_type'] and candidate['_explicit_query_type']:
                if candidate['query_type'] != 'no_support' or not prior_has_ids:
                    prior['query_type'] = candidate['query_type']
                    prior['_explicit_query_type'] = True
            if not prior['notes'] and candidate['notes']:
                prior['notes'] = candidate['notes']
            if prior['source'] != 'semantic_query_cache' and candidate['source'] == 'semantic_query_cache':
                prior['source'] = 'semantic_query_cache'
                prior['source_detail'] = candidate['source_detail']

    pool = list(deduped.values())
    if cached_only_candidates:
        pool = [item for item in pool if item['has_cached_embedding']]
    selected = _select_candidates(pool, limit=limit, seed=seed, balanced=balanced)

    with _eval_writer(lib):
        prior_golden = load_golden_set(lib)
        if merge:
            golden = prior_golden
        else:
            golden = _empty_golden_set()
            golden['version'] = prior_golden['version']
            golden['created_at'] = prior_golden.get('created_at')
        existing_by_key = {_query_key(q['query']): q for q in golden['queries']}
        added = 0
        skipped_existing = 0
        mutated = not merge
        stamp = now()
        for item in selected:
            key = _query_key(item['query'])
            if key in existing_by_key:
                existing = existing_by_key[key]
                verified_engines = find_cached_embedding_engines(lib, existing['query'], configs=configs)
                if item['query'] == existing['query']:
                    verified_engines = sorted({*verified_engines, *item['cached_embedding_engines']})
                if verified_engines != existing['cached_embedding_engines']:
                    existing['cached_embedding_engines'] = verified_engines
                    existing['has_cached_embedding'] = bool(verified_engines)
                    mutated = True
                if populate_candidates and not existing['candidates']:
                    pooled = pool_local_candidates(
                        lib,
                        existing['query'],
                        limit=candidates_per_query,
                        include_semantic_cached=include_semantic_cached_candidates,
                    )
                    if pooled:
                        existing['candidates'] = pooled
                        mutated = True
                skipped_existing += 1
                continue
            candidates = (
                pool_local_candidates(
                    lib,
                    item['query'],
                    limit=candidates_per_query,
                    include_semantic_cached=include_semantic_cached_candidates,
                )
                if populate_candidates
                else []
            )
            # Ensure any pre-supplied relevant passage IDs also appear in the candidate list for review.
            if item['relevant_passage_ids']:
                present = {c['passage_id'] for c in candidates}
                extra_meta = _passage_metadata(lib, [pid for pid in item['relevant_passage_ids'] if pid not in present])
                for pid in item['relevant_passage_ids']:
                    if pid in extra_meta:
                        candidates.append(_normalize_candidate({**extra_meta[pid], 'candidate_engines': [item['source']]}))
            record = _normalize_query_record({
                'id': stable('evalq', key),
                'query': item['query'],
                'query_type': item['query_type'],
                'status': 'pending',
                'source': item['source'],
                'source_detail': item['source_detail'],
                'has_cached_embedding': item['has_cached_embedding'],
                'cached_embedding_engines': item['cached_embedding_engines'],
                'relevant_passage_ids': item['relevant_passage_ids'],
                'relevant_section_ids': item['relevant_section_ids'],
                'relevant_work_ids': item['relevant_work_ids'],
                'not_relevant_passage_ids': [],
                'candidates': candidates,
                'notes': item['notes'],
                'created_at': stamp,
                'updated_at': stamp,
                'reviewed_at': None,
            })
            golden['queries'].append(record)
            existing_by_key[key] = record
            added += 1
            mutated = True
        saved = _save_golden_set_locked(lib, golden) if mutated else golden

    return {
        'added': added,
        'skipped_existing': skipped_existing,
        'candidates_discovered': len(deduped),
        'candidates_selected': len(selected),
        'total_queries': len(saved['queries']),
        'version': saved['version'],
        'status_counts': _status_counts(saved['queries']),
        'query_type_counts': _query_type_counts(saved['queries']),
        'cache_inspection': {**cache_stats, 'pilot_queries_available': inspect_query_cache(lib)['pilot_queries_available']},
        'golden_set_path': str(_golden_set_path(lib)),
    }


def _status_counts(queries: list[dict[str, Any]]) -> dict[str, int]:
    counts = {status: 0 for status in QUERY_STATUSES}
    for item in queries:
        status = item.get('status', 'pending')
        if status in counts:
            counts[status] += 1
    return counts


def _query_type_counts(queries: list[dict[str, Any]]) -> dict[str, int]:
    counts = {qtype: 0 for qtype in QUERY_TYPES}
    for item in queries:
        qtype = item.get('query_type', 'direct')
        if qtype in counts:
            counts[qtype] += 1
    return counts


def list_queries(
    lib,
    *,
    status: str = 'all',
    query_type: str = '',
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """List private golden-set queries with filtering and pagination (read-only)."""
    if status != 'all' and status not in QUERY_STATUSES:
        raise ValueError(f'Status must be all or one of: {", ".join(QUERY_STATUSES)}.')
    if query_type and query_type not in QUERY_TYPES:
        raise ValueError(f'Query type must be one of: {", ".join(QUERY_TYPES)}.')
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    golden = load_golden_set(lib)
    filtered = [
        item for item in golden['queries']
        if (status == 'all' or item['status'] == status)
        and (not query_type or item['query_type'] == query_type)
    ]
    page = filtered[offset:offset + limit]
    return {
        'version': golden['version'],
        'total': len(golden['queries']),
        'filtered_total': len(filtered),
        'offset': offset,
        'limit': limit,
        'has_more': offset + limit < len(filtered),
        'status_counts': _status_counts(golden['queries']),
        'query_type_counts': _query_type_counts(golden['queries']),
        'queries': page,
    }


def get_query(lib, query_id: str) -> dict[str, Any]:
    """Return one golden-set query record along with the golden-set version (read-only)."""
    qid = _validate_identifier(query_id, 'query ID')
    golden = load_golden_set(lib)
    item = next((q for q in golden['queries'] if q['id'] == qid), None)
    if item is None:
        raise EvaluationNotFoundError('That evaluation question is not in the golden set.')
    return {'version': golden['version'], 'query': item}


def add_query(
    lib,
    query: str,
    *,
    query_type: str | None = None,
    relevant_passage_ids: list[str] | None = None,
    relevant_section_ids: list[str] | None = None,
    notes: str = '',
    status: str = 'pending',
    source: str = 'manual',
    populate_candidates: bool = True,
    candidates_per_query: int = 5,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Add a single evaluation question to the private golden set."""
    cleaned = _normalize_query(query)
    resolved_type = query_type if query_type is not None else classify_query_type(cleaned)
    if resolved_type not in QUERY_TYPES:
        raise ValueError(f'Query type must be one of: {", ".join(QUERY_TYPES)}.')
    if status not in QUERY_STATUSES:
        raise ValueError(f'Status must be one of: {", ".join(QUERY_STATUSES)}.')
    normalized_notes = _normalize_notes(notes, 'Notes')
    rel_passages = _dedupe_ids(relevant_passage_ids or [], 'relevant passage ID')
    rel_sections = _dedupe_ids(relevant_section_ids or [], 'relevant section ID')
    if resolved_type == 'no_support' and (rel_passages or rel_sections):
        raise ValueError('A no_support question cannot also have relevant passages or sections.')
    if status == 'approved' and resolved_type != 'no_support' and not (rel_passages or rel_sections):
        raise ValueError('Mark at least one relevant passage (or set query_type to no_support) before approving.')

    with _eval_writer(lib):
        golden = load_golden_set(lib)
        if expected_version is not None and golden['version'] != expected_version:
            raise EvaluationConflictError('The golden query set changed in another session. Reload before saving.')
        key = _query_key(cleaned)
        existing = next((q for q in golden['queries'] if _query_key(q['query']) == key), None)
        if existing is not None:
            raise ValueError(f'That question is already in the golden set ({existing["id"]}).')
        candidates = (
            pool_local_candidates(lib, cleaned, limit=candidates_per_query, include_semantic_cached=True)
            if populate_candidates
            else []
        )
        meta_map = _passage_metadata(lib, rel_passages)
        present = {c['passage_id'] for c in candidates}
        for pid in rel_passages:
            if pid in meta_map and pid not in present:
                candidates.append(_normalize_candidate({**meta_map[pid], 'candidate_engines': ['manual']}))
        derived_sections = list(dict.fromkeys([
            *rel_sections,
            *(
                meta_map[pid]['section_id']
                for pid in rel_passages
                if pid in meta_map and _is_valid_identifier(meta_map[pid].get('section_id'))
            ),
        ]))
        derived_works = list(dict.fromkeys(
            meta_map[pid]['work_id']
            for pid in rel_passages
            if pid in meta_map and _is_valid_identifier(meta_map[pid].get('work_id'))
        ))
        cached_engines = find_cached_embedding_engines(lib, cleaned)
        stamp = now()
        record = _normalize_query_record({
            'id': stable('evalq', key),
            'query': cleaned,
            'query_type': resolved_type,
            'status': status,
            'source': source,
            'source_detail': '',
            'has_cached_embedding': bool(cached_engines),
            'cached_embedding_engines': cached_engines,
            'relevant_passage_ids': rel_passages,
            'explicit_relevant_section_ids': rel_sections,
            'relevant_section_ids': derived_sections,
            'relevant_work_ids': derived_works,
            'not_relevant_passage_ids': [],
            'candidates': candidates,
            'notes': normalized_notes.strip(),
            'created_at': stamp,
            'updated_at': stamp,
            'reviewed_at': stamp if status in ('approved', 'skipped') else None,
        })
        golden['queries'].append(record)
        saved = _save_golden_set_locked(lib, golden)
    return {'version': saved['version'], 'query': record}


def update_judgment(
    lib,
    query_id: str,
    *,
    query_type: str | None = None,
    status: str | None = None,
    relevant_passage_ids: list[str] | None = None,
    not_relevant_passage_ids: list[str] | None = None,
    relevant_section_ids: list[str] | None = None,
    add_relevant: list[str] | None = None,
    remove_relevant: list[str] | None = None,
    add_not_relevant: list[str] | None = None,
    remove_not_relevant: list[str] | None = None,
    add_relevant_sections: list[str] | None = None,
    remove_relevant_sections: list[str] | None = None,
    notes: str | None = None,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Update relevance judgments, query type, notes, and review status for one golden-set query."""
    qid = _validate_identifier(query_id, 'query ID')
    if query_type is not None and query_type not in QUERY_TYPES:
        raise ValueError(f'Query type must be one of: {", ".join(QUERY_TYPES)}.')
    if status is not None and status not in QUERY_STATUSES:
        raise ValueError(f'Status must be one of: {", ".join(QUERY_STATUSES)}.')
    normalized_notes: str | None = None
    if notes is not None:
        normalized_notes = _normalize_notes(notes, 'Notes')

    with _eval_writer(lib):
        golden = load_golden_set(lib)
        if expected_version is not None and golden['version'] != expected_version:
            raise EvaluationConflictError('The golden query set changed in another session. Reload before saving.')
        index = next((i for i, q in enumerate(golden['queries']) if q['id'] == qid), None)
        if index is None:
            raise EvaluationNotFoundError('That evaluation question is not in the golden set.')
        current = dict(golden['queries'][index])

        next_type = query_type if query_type is not None else current['query_type']
        next_status = status if status is not None else current['status']
        next_notes = normalized_notes.strip() if normalized_notes is not None else current['notes']

        rel = _dedupe_ids(relevant_passage_ids, 'relevant passage ID') if relevant_passage_ids is not None else list(current['relevant_passage_ids'])
        not_rel = _dedupe_ids(not_relevant_passage_ids, 'not-relevant passage ID') if not_relevant_passage_ids is not None else list(current['not_relevant_passage_ids'])
        explicit_sections = (
            _dedupe_ids(relevant_section_ids, 'relevant section ID')
            if relevant_section_ids is not None
            else list(current.get('explicit_relevant_section_ids', []))
        )
        if add_relevant_sections:
            added_sec = _dedupe_ids(add_relevant_sections, 'relevant section ID')
            explicit_sections = list(dict.fromkeys([*explicit_sections, *added_sec]))
        if remove_relevant_sections:
            removed_sec = set(_dedupe_ids(remove_relevant_sections, 'relevant section ID'))
            explicit_sections = [sid for sid in explicit_sections if sid not in removed_sec]

        if add_relevant:
            added = _dedupe_ids(add_relevant, 'relevant passage ID')
            rel = list(dict.fromkeys([*rel, *added]))
            not_rel = [pid for pid in not_rel if pid not in added]
        if remove_relevant:
            removed = set(_dedupe_ids(remove_relevant, 'relevant passage ID'))
            rel = [pid for pid in rel if pid not in removed]
        if add_not_relevant:
            added_nr = _dedupe_ids(add_not_relevant, 'not-relevant passage ID')
            not_rel = list(dict.fromkeys([*not_rel, *added_nr]))
            rel = [pid for pid in rel if pid not in added_nr]
        if remove_not_relevant:
            removed_nr = set(_dedupe_ids(remove_not_relevant, 'not-relevant passage ID'))
            not_rel = [pid for pid in not_rel if pid not in removed_nr]
        # Keep relevant and not-relevant mutually exclusive.
        rel_set = set(rel)
        not_rel = [pid for pid in not_rel if pid not in rel_set]

        if next_type == 'no_support' and (rel or explicit_sections):
            raise ValueError('A no_support question cannot also have relevant passages or sections; clear them first.')

        # Resolve section/work metadata for relevant passages and attach any manually entered relevant passages to candidates.
        candidates = list(current['candidates'])
        cand_by_id = {c['passage_id']: c for c in candidates}
        meta_map = _passage_metadata(lib, [pid for pid in rel if pid not in cand_by_id or not cand_by_id[pid].get('section_id')])
        for pid in rel:
            if pid not in cand_by_id and pid in meta_map:
                new_cand = _normalize_candidate({**meta_map[pid], 'candidate_engines': ['manual']})
                candidates.append(new_cand)
                cand_by_id[pid] = new_cand

        derived_sections: list[str] = []
        derived_works: list[str] = []
        for pid in rel:
            info = meta_map.get(pid) or cand_by_id.get(pid) or {}
            if info.get('section_id'):
                derived_sections.append(str(info['section_id']))
            if info.get('work_id'):
                derived_works.append(str(info['work_id']))

        if next_type == 'no_support':
            explicit_sections = []
            final_sections: list[str] = []
            final_works: list[str] = []
        else:
            final_sections = list(dict.fromkeys(
                s for s in [*explicit_sections, *derived_sections] if _is_valid_identifier(s)
            ))
            final_works = list(dict.fromkeys(
                w for w in derived_works if _is_valid_identifier(w)
            ))

        if next_status == 'approved' and next_type != 'no_support' and not (rel or final_sections):
            raise ValueError('Mark at least one relevant passage or section (or change the query type to no_support) before approving this question.')

        stamp = now()
        updated = _normalize_query_record({
            **current,
            'query_type': next_type,
            'status': next_status,
            'relevant_passage_ids': rel,
            'not_relevant_passage_ids': not_rel,
            'explicit_relevant_section_ids': explicit_sections,
            'relevant_section_ids': final_sections,
            'relevant_work_ids': final_works,
            'candidates': candidates,
            'notes': next_notes,
            'updated_at': stamp,
            'reviewed_at': stamp if next_status in ('approved', 'skipped') else None,
        })
        golden['queries'][index] = updated
        saved = _save_golden_set_locked(lib, golden)
    return {'version': saved['version'], 'query': updated}


def refresh_query_candidates(
    lib,
    query_id: str,
    *,
    limit: int = 8,
    include_semantic_cached: bool = True,
    expected_version: int | None = None,
) -> dict[str, Any]:
    """Refresh local candidate passages for one query without making paid calls or losing judgments."""
    qid = _validate_identifier(query_id, 'query ID')
    with _eval_writer(lib):
        golden = load_golden_set(lib)
        if expected_version is not None and golden['version'] != expected_version:
            raise EvaluationConflictError('The golden query set changed in another session. Reload before refreshing candidates.')
        index = next((i for i, q in enumerate(golden['queries']) if q['id'] == qid), None)
        if index is None:
            raise EvaluationNotFoundError('That evaluation question is not in the golden set.')
        current = dict(golden['queries'][index])
        fresh = pool_local_candidates(lib, current['query'], limit=limit, include_semantic_cached=include_semantic_cached)
        merged_map = {c['passage_id']: c for c in fresh}
        for existing in current['candidates']:
            pid = existing['passage_id']
            if pid not in merged_map and (pid in current['relevant_passage_ids'] or pid in current['not_relevant_passage_ids']):
                merged_map[pid] = existing
        cached_engines = find_cached_embedding_engines(lib, current['query'])
        updated = _normalize_query_record({
            **current,
            'candidates': list(merged_map.values()),
            'has_cached_embedding': bool(cached_engines),
            'cached_embedding_engines': cached_engines,
            'updated_at': now(),
        })
        golden['queries'][index] = updated
        saved = _save_golden_set_locked(lib, golden)
    return {'version': saved['version'], 'query': updated}


# ---------------------------------------------------------------------------
# Bootstrap confidence intervals & IR metrics
# ---------------------------------------------------------------------------

def _derived_seed(base_seed: int, *parts: str) -> int:
    payload = '\0'.join([str(base_seed), *parts]).encode('utf-8')
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], 'big')


def bootstrap_ci(
    values: list[float],
    *,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    confidence_level: float = DEFAULT_CONFIDENCE_LEVEL,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Compute sample mean and deterministic percentile bootstrap confidence interval."""
    if not _is_finite_number(confidence_level) or not 0.5 <= float(confidence_level) < 1.0:
        raise ValueError('Confidence level must be in [0.5, 1.0).')
    if not _is_real_int(resamples) or resamples < 0 or resamples > 50_000:
        raise ValueError('Bootstrap resamples must be between 0 and 50,000.')
    seed = _validate_seed(seed)
    n = len(values)
    if n == 0:
        return {
            'mean': None,
            'ci_low': None,
            'ci_high': None,
            'n': 0,
            'confidence_level': confidence_level,
            'resamples': 0,
        }
    if any(not _is_finite_number(v) for v in values):
        raise ValueError('Metric values must be finite numbers.')
    arr = np.asarray(values, dtype=np.float64)
    mean_val = float(arr.mean())
    if n == 1 or resamples == 0:
        note = 'Single observation; confidence interval requires at least 2 queries.' if n == 1 else 'Bootstrap disabled (resamples=0).'
        return {
            'mean': round(mean_val, 6),
            'ci_low': round(mean_val, 6),
            'ci_high': round(mean_val, 6),
            'n': n,
            'confidence_level': confidence_level,
            'resamples': 0,
            'note': note,
        }
    rng = np.random.default_rng(seed)
    means = np.empty(resamples, dtype=np.float64)
    # Bound temporary resample matrices to ~262k elements (~2-4 MB) regardless of n and resamples.
    batch_size = max(1, min(resamples, max(1, 262_144 // n)))
    offset = 0
    while offset < resamples:
        count = min(batch_size, resamples - offset)
        indices = rng.integers(0, n, size=(count, n))
        means[offset:offset + count] = arr[indices].mean(axis=1)
        offset += count
    alpha = (1.0 - confidence_level) / 2.0
    low, high = np.quantile(means, [alpha, 1.0 - alpha])
    return {
        'mean': round(mean_val, 6),
        'ci_low': round(float(low), 6),
        'ci_high': round(float(high), 6),
        'n': n,
        'confidence_level': confidence_level,
        'resamples': resamples,
    }


def _latency_summary(latencies: list[float]) -> dict[str, float | int | None]:
    if not latencies:
        return {'mean': None, 'median': None, 'p50': None, 'p95': None, 'measured_queries': 0}
    arr = np.asarray(latencies, dtype=np.float64)
    if not np.isfinite(arr).all():
        raise ValueError('Latency values must be finite numbers.')
    p50 = round(float(np.median(arr)), 3)
    return {
        'mean': round(float(arr.mean()), 3),
        'median': p50,
        'p50': p50,
        'p95': round(float(np.percentile(arr, 95)), 3),
        'measured_queries': int(arr.size),
    }


def _recall_and_ndcg(
    ranked_targets: list[str | None],
    gold_targets: set[str],
    ks: tuple[int, ...],
) -> tuple[dict[str, float], dict[str, float]]:
    """Compute binary-relevance Recall@k and nDCG@k, counting each gold target once."""
    if not gold_targets:
        zeros = {str(k): 0.0 for k in ks}
        return dict(zeros), dict(zeros)
    total_gold = len(gold_targets)
    recall_at: dict[str, float] = {}
    ndcg_at: dict[str, float] = {}
    for k in ks:
        matched: set[str] = set()
        dcg = 0.0
        for rank_idx, target in enumerate(ranked_targets[:k], start=1):
            if target is not None and target in gold_targets and target not in matched:
                matched.add(target)
                dcg += 1.0 / math.log2(rank_idx + 1)
        ideal_count = min(k, total_gold)
        idcg = sum(1.0 / math.log2(rank_idx + 1) for rank_idx in range(1, ideal_count + 1))
        recall_at[str(k)] = round(len(matched) / total_gold, 6)
        ndcg_at[str(k)] = round(dcg / idcg, 6) if idcg > 0.0 else 0.0
    return recall_at, ndcg_at


def _summarize_answerable_rows(
    rows: list[dict[str, Any]],
    *,
    ks: tuple[int, ...],
    resamples: int,
    confidence_level: float,
    seed: int,
    scope_key: str,
) -> dict[str, Any]:
    evaluated = [r for r in rows if r['status'] == 'ok']
    uncached = sum(1 for r in rows if r['status'] == 'uncached')
    errored = sum(1 for r in rows if r['status'] == 'error')
    has_recall = bool(rows) and all(
        isinstance(r.get('recall_at'), dict) and all(str(k) in r['recall_at'] for k in ks)
        for r in (evaluated if evaluated else rows)
    )
    has_ndcg = bool(rows) and all(
        isinstance(r.get('ndcg_at'), dict) and all(str(k) in r['ndcg_at'] for k in ks)
        for r in (evaluated if evaluated else rows)
    )
    hit_at: dict[str, dict[str, Any]] = {}
    recall_at: dict[str, dict[str, Any]] | None = {} if has_recall else None
    ndcg_at: dict[str, dict[str, Any]] | None = {} if has_ndcg else None
    for k in ks:
        key = str(k)
        hit_vals = [float(r['hits_at'][key]) for r in evaluated]
        hit_at[key] = bootstrap_ci(
            hit_vals,
            resamples=resamples,
            confidence_level=confidence_level,
            seed=_derived_seed(seed, scope_key, f'hit@{k}'),
        )
        if recall_at is not None:
            recall_vals = [float(r['recall_at'][key]) for r in evaluated]
            recall_at[key] = bootstrap_ci(
                recall_vals,
                resamples=resamples,
                confidence_level=confidence_level,
                seed=_derived_seed(seed, scope_key, f'recall@{k}'),
            )
        if ndcg_at is not None:
            ndcg_vals = [float(r['ndcg_at'][key]) for r in evaluated]
            ndcg_at[key] = bootstrap_ci(
                ndcg_vals,
                resamples=resamples,
                confidence_level=confidence_level,
                seed=_derived_seed(seed, scope_key, f'ndcg@{k}'),
            )
    mrr = bootstrap_ci(
        [float(r['reciprocal_rank']) for r in evaluated],
        resamples=resamples,
        confidence_level=confidence_level,
        seed=_derived_seed(seed, scope_key, 'mrr'),
    )
    section_rows = [r for r in evaluated if r.get('section_hits_at') is not None]
    section_hit_at = None
    if section_rows:
        section_hit_at = {
            str(k): bootstrap_ci(
                [float(r['section_hits_at'][str(k)]) for r in section_rows],
                resamples=resamples,
                confidence_level=confidence_level,
                seed=_derived_seed(seed, scope_key, f'section_hit@{k}'),
            )
            for k in ks
        }
    return {
        'answerable_queries': len(rows),
        'evaluated_queries': len(evaluated),
        'uncached_queries': uncached,
        'errored_queries': errored,
        'hit_at': hit_at,
        'recall_at': recall_at,
        'ndcg_at': ndcg_at,
        'mrr': mrr,
        'section_hit_at': section_hit_at,
        'latency_ms': _latency_summary([float(r['latency_ms']) for r in evaluated if r.get('latency_ms') is not None]),
        'fusion_latency_ms': _latency_summary([float(r['fusion_ms']) for r in evaluated if r.get('fusion_ms') is not None]),
        'rerank_latency_ms': _latency_summary([float(r['rerank_ms']) for r in evaluated if r.get('rerank_ms') is not None]),
    }


# ---------------------------------------------------------------------------
# Frozen pilot baseline reference importer (strictly read-only on `.library/pilot/`)
# ---------------------------------------------------------------------------

_PILOT_ENGINE_LABELS = {
    'exact': 'Local FTS5 exact baseline (frozen pilot)',
    'local': 'intfloat/multilingual-e5-small (frozen pilot)',
    'openai': 'text-embedding-3-large (frozen pilot)',
}


def _validated_pilot_float(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    if not _is_finite_number(value):
        raise ValueError(f'Pilot baseline metric "{field_name}" must be a finite number or null.')
    return float(value)


def _validated_pilot_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if not _is_real_int(value) or value < 0:
        raise ValueError(f'Pilot baseline metric "{field_name}" must be a nonnegative integer or null.')
    return int(value)


def import_pilot_baseline(
    lib,
    *,
    source_path: Path | str | None = None,
    save: bool = True,
    ks: tuple[int, ...] = DEFAULT_KS,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    confidence_level: float = DEFAULT_CONFIDENCE_LEVEL,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Import frozen pilot results strictly read-only as an aggregate baseline reference.

    Never modifies or writes inside `.library/pilot/` and never imports pilot
    model dependencies (`sentence-transformers`, `torch`). Retains aggregate
    metrics and provenance hashes only, omitting private pilot query text.
    """
    if not ks or any(not _is_real_int(k) or k <= 0 or k > PILOT_MAX_K for k in ks):
        raise ValueError(
            f'Top-k cutoffs for pilot baseline import must be integers between 1 and {PILOT_MAX_K} '
            f'(the frozen pilot records top-{PILOT_MAX_K} ranks).'
        )
    cleaned_ks = tuple(sorted({int(k) for k in ks}))
    if not _is_finite_number(confidence_level) or not 0.5 <= float(confidence_level) < 1.0:
        raise ValueError('Confidence level must be in [0.5, 1.0).')
    if not _is_real_int(resamples) or resamples < 0 or resamples > 50_000:
        raise ValueError('Bootstrap resamples must be between 0 and 50,000.')
    seed = _validate_seed(seed)

    if source_path is not None:
        raw_path = Path(source_path).expanduser()
    else:
        state = _check_ordinary_dir(Path(lib.state), 'Private library state')
        pilot_dir = _check_ordinary_dir(state / 'pilot', 'Frozen pilot directory')
        raw_path = pilot_dir / 'evaluation.json'
    try:
        raw_bytes = _read_ordinary_bytes(
            raw_path,
            label='Frozen pilot evaluation report',
            max_bytes=MAX_SOURCE_FILE_BYTES,
        )
    except FileNotFoundError:
        raise ValueError(
            'Frozen pilot evaluation report was not found. '
            'Provide an existing pilot evaluation.json or leave baseline reference unset.'
        ) from None
    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    try:
        raw = _loads_strict_json(raw_bytes.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f'Pilot evaluation file is malformed JSON: {exc}') from None
    if not isinstance(raw, dict) or not isinstance(raw.get('metrics'), dict) or not raw['metrics']:
        raise ValueError('Pilot evaluation file is missing its metrics object.')

    raw_frozen_sha = raw.get('frozen_manifest_sha256')
    expected_manifest_sha = (
        _ensure_utf8_text(raw_frozen_sha, 'frozen_manifest_sha256').strip()
        if isinstance(raw_frozen_sha, str) and raw_frozen_sha.strip()
        else None
    )
    manifest_path = raw_path.parent / 'manifest.json'
    manifest: dict[str, Any] = {}
    manifest_verified = False
    if expected_manifest_sha is not None:
        try:
            loaded = _read_ordinary_json(
                manifest_path,
                label='Pilot manifest',
                max_bytes=MAX_SOURCE_FILE_BYTES,
                missing=_MISSING,
            )
            if loaded is not _MISSING and isinstance(loaded, dict):
                if _canonical_hash(loaded) == expected_manifest_sha:
                    manifest = loaded
                    manifest_verified = True
        except (OSError, TypeError, ValueError):
            manifest = {}
            manifest_verified = False

    details = raw.get('details') if isinstance(raw.get('details'), list) else []
    max_k = max(cleaned_ks)
    engines: dict[str, Any] = {}
    for engine_name, reported in raw['metrics'].items():
        if not isinstance(reported, dict):
            continue
        engine_details = [
            d for d in details
            if isinstance(d, dict) and d.get('engine') == engine_name and d.get('kind') != 'no_support'
        ]
        derived_overall = None
        by_query_type: dict[str, Any] = {}
        if engine_details:
            synth_rows = []
            for d in engine_details:
                rank = d.get('known_anchor_rank')
                valid_rank = int(rank) if _is_real_int(rank) and rank > 0 else None
                raw_kind = d.get('kind')
                qtype = raw_kind if isinstance(raw_kind, str) and raw_kind in QUERY_TYPES else 'direct'
                lat_val = d.get('latency_ms')
                # Frozen pilot details record only minimum known_anchor_rank, not full
                # multi-gold judgments; never fabricate Recall@k or nDCG@k from it.
                synth_rows.append({
                    'query_type': qtype,
                    'status': 'ok',
                    'hits_at': {str(k): 1.0 if (valid_rank is not None and valid_rank <= k) else 0.0 for k in cleaned_ks},
                    'reciprocal_rank': (1.0 / valid_rank) if (valid_rank is not None and valid_rank <= max_k) else 0.0,
                    'section_hits_at': None,
                    'latency_ms': float(lat_val) if (_is_finite_number(lat_val) and float(lat_val) >= 0.0) else None,
                    'fusion_ms': None,
                    'rerank_ms': None,
                })
            derived_overall = _summarize_answerable_rows(
                synth_rows, ks=cleaned_ks, resamples=resamples, confidence_level=confidence_level,
                seed=seed, scope_key=f'pilot:{engine_name}:overall',
            )
            for qtype in sorted({r['query_type'] for r in synth_rows}):
                subset = [r for r in synth_rows if r['query_type'] == qtype]
                by_query_type[qtype] = _summarize_answerable_rows(
                    subset, ks=cleaned_ks, resamples=resamples, confidence_level=confidence_level,
                    seed=seed, scope_key=f'pilot:{engine_name}:{qtype}',
                )
        ename = _ensure_utf8_text(str(engine_name), 'Pilot engine name')
        engines[ename] = {
            'label': _PILOT_ENGINE_LABELS.get(ename, ename),
            'reported_metrics': {
                'mrr_at_10': _validated_pilot_float(reported.get('mrr_at_10'), f'{ename}.mrr_at_10'),
                'known_anchor_hit_at_5': _validated_pilot_float(reported.get('known_anchor_hit_at_5'), f'{ename}.known_anchor_hit_at_5'),
                'known_section_hit_at_5': _validated_pilot_float(reported.get('known_section_hit_at_5'), f'{ename}.known_section_hit_at_5'),
                'answerable_queries': _validated_pilot_int(reported.get('answerable_queries'), f'{ename}.answerable_queries'),
                'no_support_queries': _validated_pilot_int(reported.get('no_support_queries'), f'{ename}.no_support_queries'),
                'caption_queries': _validated_pilot_int(reported.get('caption_queries'), f'{ename}.caption_queries'),
                'caption_anchor_hit_at_5': _validated_pilot_float(reported.get('caption_anchor_hit_at_5'), f'{ename}.caption_anchor_hit_at_5'),
                'illustration_reachable_at_5': _validated_pilot_float(reported.get('illustration_reachable_at_5'), f'{ename}.illustration_reachable_at_5'),
                'query_latency_ms_median': _validated_pilot_float(reported.get('query_latency_ms_median'), f'{ename}.query_latency_ms_median'),
                'query_latency_ms_p95': _validated_pilot_float(reported.get('query_latency_ms_p95'), f'{ename}.query_latency_ms_p95'),
            },
            'derived_overall': derived_overall,
            'by_query_type': by_query_type,
        }
    if not engines:
        raise ValueError('Pilot evaluation file contains no valid engine metric objects.')

    raw_generation = raw.get('generation') or (manifest.get('generation') if manifest_verified else None)
    raw_evaluated_at = raw.get('evaluated_at')
    raw_query_count = manifest.get('query_count') if manifest_verified else None
    raw_limitations = raw.get('limitations') or (manifest.get('judgment_policy') if manifest_verified else None) or ''
    raw_work_ids = manifest.get('work_ids') if manifest_verified else None
    coverage_books = (
        len(raw_work_ids)
        if isinstance(raw_work_ids, list) and len(raw_work_ids) > 0 and all(isinstance(w, str) and w.strip() for w in raw_work_ids)
        else None
    )
    answerable_counts = {
        eng['reported_metrics']['answerable_queries']
        for eng in engines.values()
        if eng['reported_metrics']['answerable_queries'] is not None
    }
    verified_answerable = next(iter(answerable_counts)) if len(answerable_counts) == 1 else None
    if coverage_books is not None and verified_answerable is not None:
        comparability_note = (
            f'Historical reference imported read-only from the frozen {coverage_books}-book pilot '
            f'({verified_answerable} answerable {"query" if verified_answerable == 1 else "queries"}). '
            'Compare trends cautiously against full-library golden-set runs over different corpora or query sets.'
        )
    elif coverage_books is not None:
        comparability_note = (
            f'Historical reference imported read-only from a frozen {coverage_books}-book pilot '
            '(answerable query count not recorded). Compare trends cautiously against full-library '
            'golden-set runs over different corpora or query sets.'
        )
    elif verified_answerable is not None:
        comparability_note = (
            'Historical reference imported read-only from a pilot evaluation file '
            f'(corpus book count unverified; {verified_answerable} answerable '
            f'{"query" if verified_answerable == 1 else "queries"}). '
            'Compare trends cautiously against full-library golden-set runs over different corpora or query sets.'
        )
    else:
        comparability_note = (
            'Historical reference imported read-only from a pilot evaluation file '
            '(corpus book count and answerable query count unverified). '
            'Compare trends cautiously against full-library golden-set runs over different corpora or query sets.'
        )
    baseline = {
        'schema_version': BASELINE_SCHEMA_VERSION,
        'source_kind': 'frozen_pilot',
        'frozen_pilot_untouched': True,
        'imported_at': now(),
        'source_sha256': source_sha256,
        'frozen_manifest_sha256': expected_manifest_sha,
        'manifest_verified': manifest_verified,
        'generation': _ensure_utf8_text(raw_generation, 'generation') if isinstance(raw_generation, str) else None,
        'evaluated_at': _ensure_utf8_text(raw_evaluated_at, 'evaluated_at') if isinstance(raw_evaluated_at, str) else None,
        'coverage_books': coverage_books,
        'query_count': int(raw_query_count) if (_is_real_int(raw_query_count) and raw_query_count >= 0) else None,
        'limitations': _ensure_utf8_text(raw_limitations, 'limitations') if isinstance(raw_limitations, str) else '',
        'comparability_note': comparability_note,
        'engines': engines,
    }
    if save:
        with _eval_writer(lib):
            _atomic_json_strict(_baseline_path(lib), baseline, label='Pilot baseline reference')
    return baseline


def load_pilot_baseline(lib) -> dict[str, Any] | None:
    """Read the previously imported pilot baseline reference without mutating state."""
    path = _baseline_path(lib)
    data = _read_ordinary_json(path, label='Pilot baseline reference', max_bytes=MAX_STATE_FILE_BYTES, missing=_MISSING)
    if data is _MISSING:
        return None
    if not isinstance(data, dict) or not isinstance(data.get('engines'), dict):
        raise ValueError('Pilot baseline reference file is malformed.')
    return data


# ---------------------------------------------------------------------------
# Engine registry & retrieval evaluation harness
# ---------------------------------------------------------------------------

def _hits_from_search_result(result: dict[str, Any], top_k: int) -> tuple[list[RetrievalHit], int]:
    """Extract post-selection direct + connection hits identically across Library.search engines."""
    hits: list[RetrievalHit] = []
    seen: set[str] = set()
    direct = result.get('direct', [])
    for item in direct:
        pid = item['id']
        if pid in seen:
            continue
        seen.add(pid)
        hits.append(RetrievalHit(
            passage_id=pid,
            work_id=item.get('work_id'),
            section_id=item.get('section_id'),
            score=float(item['score']) if _is_finite_number(item.get('score')) else None,
            match_kind='direct',
        ))
    for item in result.get('connections', []):
        pid = item['id']
        if pid in seen:
            continue
        seen.add(pid)
        hits.append(RetrievalHit(
            passage_id=pid,
            work_id=item.get('work_id'),
            section_id=item.get('section_id'),
            score=float(item['score']) if _is_finite_number(item.get('score')) else None,
            match_kind='connection',
        ))
    return hits[:top_k], len(direct)


def _run_exact_engine(lib, query: str, top_k: int, options: dict[str, Any]) -> RetrievalResponse:
    limit = min(max(top_k, 12), 30)
    connections = min(max(top_k, 5), 10)
    result = lib.search(query, engine='exact', limit=limit, connections=connections, hybrid=False, rerank=False)
    hits, direct_count = _hits_from_search_result(result, top_k)
    return RetrievalResponse(
        hits=hits,
        direct_count=direct_count,
        warnings=tuple(str(w) for w in result.get('warnings', [])),
    )


def _semantic_coverage_metadata_and_warnings(info: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    if info.get('permission_store_unavailable'):
        warnings.append(
            'AI processing permissions are unavailable; external semantic search excluded all sources until permissions are restored.'
        )
    raw_unindexed = info.get('eligible_unindexed_books', 0)
    unindexed_books = int(raw_unindexed) if (_is_real_int(raw_unindexed) and raw_unindexed > 0) else 0
    if info.get('pending') or unindexed_books > 0:
        if unindexed_books > 0:
            warnings.append(
                f'Semantic indexing has pending changes ({unindexed_books} eligible '
                f'{"book is" if unindexed_books == 1 else "books are"} not yet indexed); stale semantic candidates are excluded.'
            )
        else:
            warnings.append(
                'Semantic indexing has pending changes; stale semantic candidates are excluded.'
            )
    raw_skipped = info.get('local_only_skipped_books', 0)
    skipped_books = int(raw_skipped) if (_is_real_int(raw_skipped) and raw_skipped > 0) else 0
    if skipped_books > 0:
        warnings.append(
            f'{skipped_books} local-only {"source is" if skipped_books == 1 else "sources are"} excluded from '
            'external semantic search; exact search covers local-only files that are present and unchanged.'
        )
    metadata: dict[str, Any] = {
        'semantic_engine': info.get('engine'),
        'pending': bool(info.get('pending', False)),
    }
    for key in (
        'coverage_books',
        'total_books',
        'eligible_books',
        'eligible_unindexed_books',
        'local_only_books',
        'local_only_skipped_books',
        'local_only_skipped_files',
        'excluded_source_files',
    ):
        val = info.get(key)
        if _is_real_int(val) and val >= 0:
            metadata[key] = int(val)
    if info.get('permission_store_unavailable'):
        metadata['permission_store_unavailable'] = True
    return metadata, warnings


def _run_semantic_engine(lib, query: str, top_k: int, options: dict[str, Any]) -> RetrievalResponse:
    allow_paid = bool(options.get('allow_paid', False))
    # Paid-access enforcement runs inside semantic_library._search under its
    # semantic_reader lock using the exact engine resolved there (no TOCTOU gap).
    raw = semantic_library.search(lib, query, limit=max(top_k, 10), allow_paid=allow_paid)
    deduped_raw: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw:
        pid = item.get('passage_id')
        if not isinstance(pid, str) or pid in seen_ids:
            continue
        seen_ids.add(pid)
        deduped_raw.append(item)
        if len(deduped_raw) >= top_k:
            break
    hits: list[RetrievalHit] = []
    work_hints = {
        item['passage_id']: item['work_id']
        for item in deduped_raw
        if isinstance(item.get('work_id'), str) and item['work_id']
    }
    section_map = _passage_metadata(lib, [item['passage_id'] for item in deduped_raw], work_hints=work_hints)
    for item in deduped_raw:
        pid = item['passage_id']
        meta = section_map.get(pid, {})
        distance = item.get('distance')
        hits.append(RetrievalHit(
            passage_id=pid,
            work_id=item.get('work_id') or meta.get('work_id'),
            section_id=meta.get('section_id'),
            score=(-float(distance)) if _is_finite_number(distance) else None,
            match_kind='semantic',
        ))
    info = semantic_library.status(lib)
    cov_metadata, warnings = _semantic_coverage_metadata_and_warnings(info)
    metadata: dict[str, Any] = {**cov_metadata, 'allow_paid': allow_paid}
    return RetrievalResponse(
        hits=hits,
        direct_count=len(hits),
        warnings=tuple(warnings),
        metadata=metadata,
    )


def _run_combined_engine(lib, query: str, top_k: int, options: dict[str, Any]) -> RetrievalResponse:
    approved_engine, _ = semantic_library._approved(lib)
    allow_paid = bool(options.get('allow_paid', False)) and bool(semantic_library._ALLOW_PAID_QUERIES.get())
    limit = min(max(top_k, 12), 30)
    connections = min(max(top_k, 5), 10)
    started = time.perf_counter()
    with semantic_library.paid_queries_allowed(allow_paid):
        result = lib.search(
            query,
            limit=limit,
            connections=connections,
            engine=approved_engine,
            hybrid=False,
            rerank=False,
        )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    warnings = [str(w) for w in result.get('warnings', [])]
    # Combined evaluation must never silently score an exact-only fallback as a combined hit.
    for warning in warnings:
        lower = warning.lower()
        if 'semantic search unavailable' in lower:
            if 'cached-only mode makes no provider requests' in lower:
                raise semantic_library.CachedQueryMissing(warning)
            raise RuntimeError(warning)
        if 'no full-library semantic engine is configured' in lower or 'exact-text search only' in lower:
            raise ValueError(warning)
    # Guard early-return paths (such as punctuation-only queries where Library.search
    # returns before invoking semantic_library.search) so combined evaluation never
    # scores status='ok' without an approved, ready full-library semantic index.
    if result.get('holdings_gap') == 'No searchable words.' or not result.get('coverage'):
        if semantic_library.is_external_semantic_engine(approved_engine):
            semantic_library.local_only_work_ids(lib)
        primary_cand = semantic_library._local_candidate_id(approved_engine)
        if primary_cand is not None:
            from . import local_embeddings as le

            cov = le.local_candidate_coverage(lib, primary_cand, check_freshness=True)
            if cov.get('state') not in ('ready', 'pending_update') or (
                int(cov.get('windows') or 0) > 0 and not (cov.get('fresh_work_ids') or [])
            ):
                raise RuntimeError('Semantic index is not ready for combined retrieval evaluation.')
        else:
            root = semantic_library._root(lib)
            with semantic_library.semantic_reader(root, create=False):
                active = semantic_library._current(lib)
                if active.get('engine') != approved_engine or not semantic_library._generation_ready(root, active):
                    raise RuntimeError('Semantic index is not ready for combined retrieval evaluation.')
    hits, direct_count = _hits_from_search_result(result, top_k)
    return RetrievalResponse(
        hits=hits,
        direct_count=direct_count,
        latency_ms=elapsed_ms,
        warnings=tuple(warnings),
        metadata={'allow_paid': allow_paid},
    )


def _run_hybrid_search(lib, query: str, top_k: int, options: dict[str, Any], *, rerank: bool) -> RetrievalResponse:
    sem_info = semantic_library.status(lib)
    if sem_info.get('permission_store_unavailable'):
        raise ValueError('Source AI permissions could not be verified for hybrid evaluation.')
    if sem_info.get('state') in ('disabled', 'awaiting_engine_selection') or not sem_info.get('full_build_approved'):
        raise ValueError('No full-library semantic engine is configured or enabled for hybrid evaluation.')
    if int(sem_info.get('windows') or 0) <= 0:
        raise ValueError('No eligible books are currently indexed for semantic search; hybrid evaluation requires active semantic coverage.')
    approved_engine, _ = semantic_library._approved(lib)
    allow_paid = bool(options.get('allow_paid', False)) and bool(semantic_library._ALLOW_PAID_QUERIES.get()) and paid_requests_are_allowed()
    limit = min(max(top_k, 12), 30)
    connections = min(max(top_k, 5), 10)
    search_kwargs: dict[str, Any] = {
        'limit': limit,
        'connections': connections,
        'engine': approved_engine,
        'hybrid': True,
        'rerank': rerank,
        '_require_semantic': True,
    }
    if options.get('rrf_k') is not None:
        search_kwargs['rrf_k'] = options['rrf_k']
    if rerank:
        if options.get('reranker') is not None:
            search_kwargs['reranker'] = options['reranker']
        if options.get('reranker_model') is not None:
            search_kwargs['reranker_model'] = options['reranker_model']
        if options.get('rerank_top_n') is not None:
            search_kwargs['rerank_top_n'] = options['rerank_top_n']
    started = time.perf_counter()
    with semantic_library.paid_queries_allowed(allow_paid):
        result = lib.search(query, **search_kwargs)
    elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
    warnings = [str(w) for w in result.get('warnings', [])]
    # Never silently score an exact-only fallback as a hybrid run.
    for warning in warnings:
        lower = warning.lower()
        if 'semantic search unavailable' in lower:
            if 'cached-only mode makes no provider requests' in lower:
                raise semantic_library.CachedQueryMissing(warning)
            raise RuntimeError(warning)
        if 'no full-library semantic engine is configured' in lower or 'exact-text search only' in lower:
            raise ValueError(warning)
    hybrid_info = result.get('hybrid') if isinstance(result.get('hybrid'), dict) else {}
    if not hybrid_info.get('hybrid_fusion'):
        raise ValueError('Hybrid evaluation requires active semantic fusion; exact-only fallback cannot be scored as hybrid.')
    hits, direct_count = _hits_from_search_result(result, top_k)
    fusion_info = hybrid_info.get('fusion') if isinstance(hybrid_info.get('fusion'), dict) else {}
    rerank_info = hybrid_info.get('rerank') if isinstance(hybrid_info.get('rerank'), dict) else {}
    sem_info = semantic_library.status(lib)
    cov_metadata, cov_warnings = _semantic_coverage_metadata_and_warnings(sem_info)
    merged_warnings: list[str] = []
    has_specific_pending = any('eligible' in w and 'not yet indexed' in w for w in cov_warnings)
    for w in warnings:
        if has_specific_pending and w.startswith('Semantic indexing has pending changes; exact search includes'):
            continue
        if w not in merged_warnings:
            merged_warnings.append(w)
    for w in cov_warnings:
        if w not in merged_warnings:
            merged_warnings.append(w)
    return RetrievalResponse(
        hits=hits,
        direct_count=direct_count,
        latency_ms=elapsed_ms,
        fusion_ms=float(fusion_info['latency_ms']) if _is_finite_number(fusion_info.get('latency_ms')) else None,
        rerank_ms=float(rerank_info['latency_ms']) if _is_finite_number(rerank_info.get('latency_ms')) else None,
        warnings=tuple(merged_warnings),
        metadata={
            **cov_metadata,
            'allow_paid': allow_paid,
            'fusion_method': fusion_info.get('method', 'rrf'),
            'rrf_k': fusion_info.get('rrf_k'),
            'rerank_enabled': bool(rerank),
            'reranker': rerank_info.get('backend'),
            'reranker_model': rerank_info.get('model'),
            'rerank_top_n': rerank_info.get('top_n'),
        },
    )


def _run_hybrid_engine(lib, query: str, top_k: int, options: dict[str, Any]) -> RetrievalResponse:
    return _run_hybrid_search(lib, query, top_k, options, rerank=False)


def _run_hybrid_rerank_engine(lib, query: str, top_k: int, options: dict[str, Any]) -> RetrievalResponse:
    return _run_hybrid_search(lib, query, top_k, options, rerank=True)


def _make_local_dense_runner(candidate_id: str) -> Callable[[Any, str, int, dict[str, Any]], RetrievalResponse]:
    def _runner(lib, query: str, top_k: int, options: dict[str, Any]) -> RetrievalResponse:
        from . import local_embeddings as le

        spec = le.get_candidate(candidate_id)
        started = time.perf_counter()
        raw = le.search_local_candidate(
            lib,
            query,
            candidate_id=spec.id,
            limit=max(top_k, 10),
            cache_dir=options.get('cache_dir'),
        )
        elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        deduped_raw: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for item in raw:
            pid = item.get('passage_id')
            if not isinstance(pid, str) or pid in seen_ids:
                continue
            seen_ids.add(pid)
            deduped_raw.append(item)
            if len(deduped_raw) >= top_k:
                break
        work_hints = {
            item['passage_id']: item['work_id']
            for item in deduped_raw
            if isinstance(item.get('work_id'), str) and item['work_id']
        }
        section_map = _passage_metadata(lib, [item['passage_id'] for item in deduped_raw], work_hints=work_hints)
        hits: list[RetrievalHit] = []
        for item in deduped_raw:
            pid = item['passage_id']
            meta = section_map.get(pid, {})
            distance = item.get('distance')
            hits.append(RetrievalHit(
                passage_id=pid,
                work_id=item.get('work_id') or meta.get('work_id'),
                section_id=meta.get('section_id'),
                score=(-float(distance)) if _is_finite_number(distance) else None,
                match_kind='semantic',
            ))
        cov = le.local_candidate_coverage(lib, spec.id)
        cov_warnings: list[str] = []
        if cov.get('pending'):
            cov_warnings.append(
                f'Local embedding candidate "{spec.id}" has pending changes; '
                f'coverage is {cov.get("coverage_books", 0)}/{cov.get("total_books", 0)} books.'
            )
        return RetrievalResponse(
            hits=hits,
            direct_count=len(hits),
            latency_ms=elapsed_ms,
            warnings=tuple(cov_warnings),
            metadata={
                'semantic_engine': 'local_candidate',
                'candidate_id': spec.id,
                'model_id': spec.model_id,
                'revision': spec.revision,
                'license': spec.license,
                'dimensions': spec.dimensions,
                'max_seq_length': spec.max_seq_length,
                'local_only': True,
                'coverage_books': cov.get('coverage_books'),
                'total_books': cov.get('total_books'),
                'pending': bool(cov.get('pending')),
            },
        )
    return _runner


def _make_local_hybrid_runner(candidate_id: str, *, rerank: bool) -> Callable[[Any, str, int, dict[str, Any]], RetrievalResponse]:
    def _runner(lib, query: str, top_k: int, options: dict[str, Any]) -> RetrievalResponse:
        from . import local_embeddings as le

        spec = le.get_candidate(candidate_id)
        st = le.local_candidate_coverage(lib, spec.id)
        if st.get('state') not in ('ready', 'pending_update'):
            raise ValueError(
                f'Local embedding candidate "{spec.id}" is not built for this library. '
                f'Run `library local-embed build {spec.id}` before running hybrid evaluation.'
            )
        if int(st.get('windows') or 0) <= 0:
            raise ValueError(
                f'Local embedding candidate "{spec.id}" has no indexed books; '
                'hybrid evaluation requires active semantic coverage.'
            )
        limit = min(max(top_k, 12), 30)
        connections = min(max(top_k, 5), 10)
        search_kwargs: dict[str, Any] = {
            'limit': limit,
            'connections': connections,
            'local_candidate': spec.id,
            'hybrid': True,
            'rerank': rerank,
            '_require_semantic': True,
        }
        if options.get('cache_dir') is not None:
            search_kwargs['local_candidate_cache_dir'] = options['cache_dir']
        if options.get('rrf_k') is not None:
            search_kwargs['rrf_k'] = options['rrf_k']
        if rerank:
            if options.get('reranker') is not None:
                search_kwargs['reranker'] = options['reranker']
            if options.get('reranker_model') is not None:
                search_kwargs['reranker_model'] = options['reranker_model']
            if options.get('rerank_top_n') is not None:
                search_kwargs['rerank_top_n'] = options['rerank_top_n']
        started = time.perf_counter()
        result = lib.search(query, **search_kwargs)
        elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        warnings = [str(w) for w in result.get('warnings', [])]
        for warning in warnings:
            lower = warning.lower()
            if 'semantic search unavailable' in lower:
                raise RuntimeError(warning)
        hybrid_info = result.get('hybrid') if isinstance(result.get('hybrid'), dict) else {}
        if not hybrid_info.get('hybrid_fusion'):
            raise ValueError('Hybrid evaluation requires active semantic fusion; exact-only fallback cannot be scored as hybrid.')
        hits, direct_count = _hits_from_search_result(result, top_k)
        fusion_info = hybrid_info.get('fusion') if isinstance(hybrid_info.get('fusion'), dict) else {}
        rerank_info = hybrid_info.get('rerank') if isinstance(hybrid_info.get('rerank'), dict) else {}
        cov = le.local_candidate_coverage(lib, spec.id)
        return RetrievalResponse(
            hits=hits,
            direct_count=direct_count,
            latency_ms=elapsed_ms,
            warnings=tuple(warnings),
            metadata={
                'semantic_engine': 'local_candidate',
                'candidate_id': spec.id,
                'model_id': spec.model_id,
                'revision': spec.revision,
                'license': spec.license,
                'dimensions': spec.dimensions,
                'max_seq_length': spec.max_seq_length,
                'local_only': True,
                'coverage_books': cov.get('coverage_books'),
                'total_books': cov.get('total_books'),
                'pending': bool(cov.get('pending')),
                'fusion_method': fusion_info.get('method', 'rrf'),
                'rrf_k': fusion_info.get('rrf_k'),
                'rerank_enabled': bool(rerank),
                'reranker': rerank_info.get('backend'),
                'reranker_model': rerank_info.get('model'),
                'rerank_top_n': rerank_info.get('top_n'),
            },
            fusion_ms=float(fusion_info['latency_ms']) if _is_finite_number(fusion_info.get('latency_ms')) else None,
            rerank_ms=float(rerank_info['latency_ms']) if _is_finite_number(rerank_info.get('latency_ms')) else None,
        )
    return _runner


def _local_candidate_engine_specs() -> dict[str, EngineSpec]:
    """Synthesize EngineSpecs for every registered on-device local embedding candidate."""
    from . import local_embeddings as le

    specs: dict[str, EngineSpec] = {}
    for entry in le.candidate_registry()['candidates']:
        cid = entry['id']
        base_meta = {
            'candidate_id': cid,
            'model_id': entry['model_id'],
            'revision': entry['revision'],
            'license': entry['license'],
            'dimensions': entry['dimensions'],
            'max_seq_length': entry['max_seq_length'],
        }
        specs[f'local:{cid}'] = EngineSpec(
            name=f'local:{cid}',
            description=f'On-device dense local embedding candidate {entry["model_id"]} ({cid}).',
            runner=_make_local_dense_runner(cid),
            local_only=True,
            max_k=200,
            metadata={**base_meta, 'configuration_role': 'local_only'},
        )
        specs[f'local_hybrid:{cid}'] = EngineSpec(
            name=f'local_hybrid:{cid}',
            description=f'Exact + local {entry["model_id"]} ({cid}) Reciprocal Rank Fusion without reranking.',
            runner=_make_local_hybrid_runner(cid, rerank=False),
            local_only=True,
            max_k=30,
            metadata={**base_meta, 'configuration_role': 'local_hybrid'},
        )
        specs[f'local_hybrid_rerank:{cid}'] = EngineSpec(
            name=f'local_hybrid_rerank:{cid}',
            description=f'Local + fusion + rerank using {entry["model_id"]} ({cid}) strictly on-device.',
            runner=_make_local_hybrid_runner(cid, rerank=True),
            local_only=True,
            max_k=30,
            metadata={**base_meta, 'configuration_role': 'local_hybrid_rerank'},
        )
    return specs


def _collect_engine_index_metrics(lib, spec: EngineSpec) -> dict[str, Any] | None:
    """Strictly read-only index size, indexing time, and build peak memory for one engine."""
    if not hasattr(lib, 'state'):
        return None

    def _local_candidate_metrics(cid: str) -> dict[str, Any] | None:
        from . import local_embeddings as le

        try:
            st = le.local_candidate_status(lib, cid, include_disk_estimate=False, check_download=False)
        except (OSError, ValueError):
            return None
        metrics = st.get('metrics') if isinstance(st.get('metrics'), dict) else {}
        return {
            'engine_kind': 'local_candidate',
            'engine': f'local:{st["candidate_id"]}',
            'candidate_id': st['candidate_id'],
            'model_id': st['model_id'],
            'revision': st['revision'],
            'license': st['license'],
            'dimensions': st['dimensions'],
            'max_seq_length': st['max_seq_length'],
            'local_only': True,
            'storage_layout': le.LOCAL_GENERATION_FORMAT,
            'state': st['state'],
            'scope': st['scope'],
            'scoped_work_ids': st['scoped_work_ids'],
            'coverage_books': st['coverage_books'],
            'total_books': st['total_books'],
            'windows': st['windows'],
            'shard_count': st['shard_count'],
            'indexing_seconds': metrics.get('indexing_seconds'),
            'windowing_seconds': metrics.get('windowing_seconds'),
            'embedding_seconds': metrics.get('embedding_seconds'),
            'shard_build_seconds': metrics.get('shard_build_seconds'),
            'index_size_bytes': metrics.get('index_size_bytes'),
            'shard_index_bytes': metrics.get('shard_index_bytes'),
            'shard_windows_bytes': metrics.get('shard_windows_bytes'),
            'cache_size_bytes': st['cache_bytes'],
            'total_storage_bytes': st['storage_bytes'],
            'peak_rss_bytes': metrics.get('peak_rss_bytes'),
            'peak_rss_delta_bytes': metrics.get('peak_rss_delta_bytes'),
            'tracemalloc_peak_bytes': metrics.get('tracemalloc_peak_bytes'),
            'mps_driver_allocated_bytes': metrics.get('mps_driver_allocated_bytes'),
            'estimated_model_memory_bytes': metrics.get('estimated_model_memory_bytes'),
            'device': metrics.get('device'),
        }

    name = spec.name
    if name.startswith(('local:', 'local_hybrid:', 'local_hybrid_rerank:')):
        cid = name.split(':', 1)[1]
        return _local_candidate_metrics(cid)

    if name in ('semantic', 'combined', 'hybrid', 'hybrid_rerank'):
        from . import local_embeddings as le

        try:
            sem_cfg = semantic_library._settings(lib)
            primary_cand = semantic_library._local_candidate_id(sem_cfg.get('engine'))
        except (OSError, ValueError):
            primary_cand = None
        if primary_cand is not None:
            return _local_candidate_metrics(primary_cand)

        sem_root = Path(lib.state) / 'semantic'
        if not sem_root.is_dir() or sem_root.is_symlink():
            return None
        try:
            current = le._read_json_strict_dict(sem_root / 'current.json')
        except (OSError, ValueError):
            return None
        if not current:
            return None
        cfg = current.get('config') if isinstance(current.get('config'), dict) else {}
        index_bytes = 0
        storage_layout = str(current.get('format') or 'monolithic')
        if isinstance(current.get('works'), dict):
            for entry in current['works'].values():
                if isinstance(entry, dict):
                    ib = entry.get('index_bytes')
                    wb = entry.get('windows_bytes')
                    if type(ib) is int and ib > 0:
                        index_bytes += ib
                    elif isinstance(entry.get('index_file'), str) and entry['index_file']:
                        try:
                            index_bytes += le._plain_file_size(le._safe_rel_path(sem_root, entry['index_file']))
                        except ValueError:
                            pass
                    if type(wb) is int and wb > 0:
                        index_bytes += wb
                    elif isinstance(entry.get('windows_file'), str) and entry['windows_file']:
                        try:
                            index_bytes += le._plain_file_size(le._safe_rel_path(sem_root, entry['windows_file']))
                        except ValueError:
                            pass
        else:
            for key in ('index_file', 'windows_file'):
                rel = current.get(key)
                if isinstance(rel, str) and rel:
                    try:
                        p = le._safe_rel_path(sem_root, rel)
                        index_bytes += le._plain_file_size(p)
                    except ValueError:
                        pass
        cache_bytes = 0
        if cfg:
            cache_dir = sem_root / 'cache' / provider.canonical_hash(cfg)
            cache_bytes = le._dir_logical_bytes(cache_dir)
        return {
            'engine_kind': 'provider_semantic',
            'engine': current.get('engine'),
            'model_id': cfg.get('model'),
            'revision': cfg.get('model_revision'),
            'dimensions': cfg.get('dimensions'),
            'local_only': current.get('engine') == 'local',
            'storage_layout': storage_layout,
            'coverage_books': current.get('coverage_books'),
            'total_books': current.get('total_books'),
            'windows': current.get('windows'),
            'indexing_seconds': round(float(current['seconds']), 4) if _is_finite_number(current.get('seconds')) else None,
            'index_size_bytes': index_bytes,
            'cache_size_bytes': cache_bytes,
        }

    if name == 'exact':
        from . import disk_guard, exact_index

        try:
            size_bytes, active = disk_guard._current_exact_generation_bytes(lib)
        except (OSError, ValueError):
            active = lib._active() if hasattr(lib, '_active') else {}
            size_bytes = 0
        if not isinstance(active, dict):
            active = {}
        storage_layout = exact_index.GENERATION_FORMAT if exact_index.is_sharded_active(active) else 'monolithic'
        return {
            'engine_kind': 'exact',
            'local_only': True,
            'storage_layout': storage_layout,
            'index_size_bytes': size_bytes,
            'exact_generation': active.get('generation'),
        }
    return None


_BUILTIN_ENGINES: dict[str, EngineSpec] = {
    'exact': EngineSpec(
        name='exact',
        description='Wholly local FTS5 exact-text search (Library.search with engine="exact").',
        runner=_run_exact_engine,
        local_only=True,
        max_k=30,
    ),
    'semantic': EngineSpec(
        name='semantic',
        description='Active full-library semantic index (cached-only for OpenAI unless allow_paid=True).',
        runner=_run_semantic_engine,
        local_only=False,
        max_k=200,
    ),
    'combined': EngineSpec(
        name='combined',
        description='Current default Library.search combining exact and semantic retrieval (cached-only for OpenAI unless allow_paid=True).',
        runner=_run_combined_engine,
        local_only=False,
        max_k=30,
    ),
    'hybrid': EngineSpec(
        name='hybrid',
        description='Feature-flagged exact + semantic Reciprocal Rank Fusion without reranking (cached-only for OpenAI unless allow_paid=True).',
        runner=_run_hybrid_engine,
        local_only=False,
        max_k=30,
    ),
    'hybrid_rerank': EngineSpec(
        name='hybrid_rerank',
        description='Feature-flagged exact + semantic Reciprocal Rank Fusion with on-device local reranking (cached-only for OpenAI unless allow_paid=True).',
        runner=_run_hybrid_rerank_engine,
        local_only=False,
        max_k=30,
    ),
}
_REGISTERED_ENGINES: dict[str, EngineSpec] = dict(_BUILTIN_ENGINES)


def register_engine(spec: EngineSpec, *, replace: bool = False) -> None:
    """Register a named retrieval engine adapter for evaluation runs."""
    if not isinstance(spec, EngineSpec):
        raise ValueError('EngineSpec requires a valid engine name.')
    _validate_identifier(spec.name, 'engine name')
    if spec.name in _REGISTERED_ENGINES and not replace:
        raise ValueError(f'Retrieval engine "{spec.name}" is already registered.')
    _REGISTERED_ENGINES[spec.name] = spec


def unregister_engine(name: str) -> None:
    """Remove a non-builtin registered engine adapter."""
    if name in _BUILTIN_ENGINES:
        raise ValueError(f'Built-in engine "{name}" cannot be unregistered.')
    _REGISTERED_ENGINES.pop(name, None)


def list_engines() -> list[dict[str, Any]]:
    """Return metadata for all currently registered evaluation engines (including local candidates)."""
    combined = {**_REGISTERED_ENGINES, **_local_candidate_engine_specs()}
    return [
        {
            'name': spec.name,
            'description': spec.description,
            'local_only': spec.local_only,
            'max_k': spec.max_k,
            'metadata': dict(spec.metadata),
        }
        for spec in combined.values()
    ]


def _coerce_response(raw: Any, top_k: int) -> RetrievalResponse:
    if isinstance(raw, RetrievalResponse):
        if raw.direct_count is not None and (not _is_real_int(raw.direct_count) or raw.direct_count < 0):
            raise ValueError('RetrievalResponse.direct_count must be a nonnegative integer or None.')
        if raw.latency_ms is not None and (not _is_finite_number(raw.latency_ms) or float(raw.latency_ms) < 0.0):
            raise ValueError('RetrievalResponse.latency_ms must be a finite nonnegative number or None.')
        if raw.fusion_ms is not None and (not _is_finite_number(raw.fusion_ms) or float(raw.fusion_ms) < 0.0):
            raise ValueError('RetrievalResponse.fusion_ms must be a finite nonnegative number or None.')
        if raw.rerank_ms is not None and (not _is_finite_number(raw.rerank_ms) or float(raw.rerank_ms) < 0.0):
            raise ValueError('RetrievalResponse.rerank_ms must be a finite nonnegative number or None.')
        if not isinstance(raw.hits, (list, tuple)):
            raise ValueError('RetrievalResponse.hits must be a list of RetrievalHit items.')
        clean_hits: list[RetrievalHit] = []
        seen_pids: set[str] = set()
        for item in raw.hits:
            if not isinstance(item, RetrievalHit):
                raise ValueError('RetrievalResponse.hits items must be RetrievalHit instances.')
            pid = _ensure_utf8_text(item.passage_id, 'hit passage_id')
            if not pid or pid in seen_pids:
                continue
            if item.score is not None and not _is_finite_number(item.score):
                raise ValueError('RetrievalHit.score must be a finite number or None.')
            seen_pids.add(pid)
            clean_hits.append(RetrievalHit(
                passage_id=pid,
                work_id=_ensure_utf8_text(item.work_id, 'hit work_id') if isinstance(item.work_id, str) else None,
                section_id=_ensure_utf8_text(item.section_id, 'hit section_id') if isinstance(item.section_id, str) else None,
                score=float(item.score) if item.score is not None else None,
                match_kind=_ensure_utf8_text(str(item.match_kind), 'hit match_kind'),
            ))
            if len(clean_hits) >= top_k:
                break
        clean_metadata = _ensure_finite_json_value(raw.metadata or {}, 'RetrievalResponse.metadata')
        if not isinstance(clean_metadata, dict):
            raise ValueError('RetrievalResponse.metadata must be a JSON object.')
        clean_warnings = tuple(_ensure_utf8_text(str(w), 'RetrievalResponse warning') for w in (raw.warnings or ()))
        return RetrievalResponse(
            hits=clean_hits,
            direct_count=raw.direct_count,
            latency_ms=float(raw.latency_ms) if raw.latency_ms is not None else None,
            fusion_ms=float(raw.fusion_ms) if raw.fusion_ms is not None else None,
            rerank_ms=float(raw.rerank_ms) if raw.rerank_ms is not None else None,
            warnings=clean_warnings,
            metadata=clean_metadata,
        )
    if isinstance(raw, list):
        hits: list[RetrievalHit] = []
        seen: set[str] = set()
        for item in raw:
            if isinstance(item, RetrievalHit):
                pid = _ensure_utf8_text(item.passage_id, 'hit passage_id')
                if not pid or pid in seen:
                    continue
                if item.score is not None and not _is_finite_number(item.score):
                    raise ValueError('RetrievalHit.score must be a finite number or None.')
                seen.add(pid)
                hits.append(RetrievalHit(
                    passage_id=pid,
                    work_id=_ensure_utf8_text(item.work_id, 'hit work_id') if isinstance(item.work_id, str) else None,
                    section_id=_ensure_utf8_text(item.section_id, 'hit section_id') if isinstance(item.section_id, str) else None,
                    score=float(item.score) if item.score is not None else None,
                    match_kind=_ensure_utf8_text(str(item.match_kind), 'hit match_kind'),
                ))
            elif isinstance(item, str):
                pid = _ensure_utf8_text(item, 'hit passage_id')
                if not pid or pid in seen:
                    continue
                seen.add(pid)
                hits.append(RetrievalHit(passage_id=pid))
            elif isinstance(item, dict) and (item.get('passage_id') or item.get('id')):
                raw_pid = item.get('passage_id') or item.get('id')
                if not isinstance(raw_pid, str):
                    continue
                pid = _ensure_utf8_text(raw_pid, 'hit passage_id')
                if not pid or pid in seen:
                    continue
                raw_score = item.get('score')
                if raw_score is not None and not _is_finite_number(raw_score):
                    score_val = None
                else:
                    score_val = float(raw_score) if raw_score is not None else None
                seen.add(pid)
                hits.append(RetrievalHit(
                    passage_id=pid,
                    work_id=_ensure_utf8_text(item['work_id'], 'hit work_id') if isinstance(item.get('work_id'), str) else None,
                    section_id=_ensure_utf8_text(item['section_id'], 'hit section_id') if isinstance(item.get('section_id'), str) else None,
                    score=score_val,
                    match_kind=_ensure_utf8_text(str(item.get('match_kind', 'direct')), 'hit match_kind'),
                ))
            if len(hits) >= top_k:
                break
        return RetrievalResponse(hits=hits, direct_count=len(hits))
    raise ValueError('Engine runner must return a RetrievalResponse or a list of hits.')


def _resolve_engines(
    engines: list[str] | tuple[str, ...] | None,
    custom_engines: dict[str, EngineSpec | Callable[..., Any]] | None,
) -> list[EngineSpec]:
    pool: dict[str, EngineSpec] = {**_REGISTERED_ENGINES, **_local_candidate_engine_specs()}
    for name, entry in (custom_engines or {}).items():
        _validate_identifier(name, 'engine name')
        if isinstance(entry, EngineSpec):
            pool[name] = entry
        elif callable(entry):
            pool[name] = EngineSpec(name=name, description=f'Custom engine {name}', runner=entry, local_only=True)
        else:
            raise ValueError(f'Custom engine "{name}" must be an EngineSpec or callable.')
    names = list(engines) if engines is not None else (list(custom_engines) if custom_engines else ['exact'])
    if not names:
        raise ValueError('Choose at least one retrieval engine to evaluate.')
    resolved: list[EngineSpec] = []
    seen: set[str] = set()
    for name in names:
        if name in seen:
            continue
        if name not in pool:
            raise ValueError(f'Unknown retrieval engine "{name}". Available: {", ".join(sorted(pool))}.')
        seen.add(name)
        resolved.append(pool[name])
    return resolved


def _paired_comparison(
    reference_name: str,
    candidate_name: str,
    ref_rows: dict[str, dict[str, Any]],
    cand_rows: dict[str, dict[str, Any]],
    *,
    ks: tuple[int, ...],
    resamples: int,
    confidence_level: float,
    seed: int,
) -> dict[str, Any]:
    shared_ids = sorted(
        qid for qid in set(ref_rows) & set(cand_rows)
        if ref_rows[qid]['status'] == 'ok' and cand_rows[qid]['status'] == 'ok'
    )
    mrr_deltas = [float(cand_rows[qid]['reciprocal_rank']) - float(ref_rows[qid]['reciprocal_rank']) for qid in shared_ids]
    wins = sum(1 for d in mrr_deltas if d > 1e-12)
    losses = sum(1 for d in mrr_deltas if d < -1e-12)
    ties = len(mrr_deltas) - wins - losses
    hit_deltas = {
        str(k): bootstrap_ci(
            [float(cand_rows[qid]['hits_at'][str(k)]) - float(ref_rows[qid]['hits_at'][str(k)]) for qid in shared_ids],
            resamples=resamples,
            confidence_level=confidence_level,
            seed=_derived_seed(seed, 'pair', reference_name, candidate_name, f'hit@{k}'),
        )
        for k in ks
    }
    has_recall_pair = bool(shared_ids) and all(
        isinstance(cand_rows[qid].get('recall_at'), dict)
        and isinstance(ref_rows[qid].get('recall_at'), dict)
        and all(str(k) in cand_rows[qid]['recall_at'] and str(k) in ref_rows[qid]['recall_at'] for k in ks)
        for qid in shared_ids
    )
    has_ndcg_pair = bool(shared_ids) and all(
        isinstance(cand_rows[qid].get('ndcg_at'), dict)
        and isinstance(ref_rows[qid].get('ndcg_at'), dict)
        and all(str(k) in cand_rows[qid]['ndcg_at'] and str(k) in ref_rows[qid]['ndcg_at'] for k in ks)
        for qid in shared_ids
    )
    recall_deltas = (
        {
            str(k): bootstrap_ci(
                [
                    float(cand_rows[qid]['recall_at'][str(k)]) - float(ref_rows[qid]['recall_at'][str(k)])
                    for qid in shared_ids
                ],
                resamples=resamples,
                confidence_level=confidence_level,
                seed=_derived_seed(seed, 'pair', reference_name, candidate_name, f'recall@{k}'),
            )
            for k in ks
        }
        if has_recall_pair
        else None
    )
    ndcg_deltas = (
        {
            str(k): bootstrap_ci(
                [
                    float(cand_rows[qid]['ndcg_at'][str(k)]) - float(ref_rows[qid]['ndcg_at'][str(k)])
                    for qid in shared_ids
                ],
                resamples=resamples,
                confidence_level=confidence_level,
                seed=_derived_seed(seed, 'pair', reference_name, candidate_name, f'ndcg@{k}'),
            )
            for k in ks
        }
        if has_ndcg_pair
        else None
    )
    latency_diffs = [
        float(cand_rows[qid]['latency_ms']) - float(ref_rows[qid]['latency_ms'])
        for qid in shared_ids
        if _is_finite_number(cand_rows[qid].get('latency_ms')) and _is_finite_number(ref_rows[qid].get('latency_ms'))
    ]
    improved = worsened = unchanged = gained_hit = lost_hit = 0
    both_found_diffs: list[int] = []
    per_query_deltas: list[dict[str, Any]] = []
    for qid in shared_ids:
        ref_rank = ref_rows[qid].get('first_relevant_rank')
        cand_rank = cand_rows[qid].get('first_relevant_rank')
        rank_delta: int | None = None
        if ref_rank is None and cand_rank is not None:
            improved += 1
            gained_hit += 1
        elif ref_rank is not None and cand_rank is None:
            worsened += 1
            lost_hit += 1
        elif ref_rank is not None and cand_rank is not None:
            rank_delta = int(ref_rank) - int(cand_rank)
            both_found_diffs.append(rank_delta)
            if rank_delta > 0:
                improved += 1
            elif rank_delta < 0:
                worsened += 1
            else:
                unchanged += 1
        else:
            unchanged += 1
        per_query_deltas.append({
            'query_id': qid,
            'query_type': cand_rows[qid]['query_type'],
            'reference_rank': ref_rank,
            'candidate_rank': cand_rank,
            'rank_delta': rank_delta,
            'mrr_delta': round(float(cand_rows[qid]['reciprocal_rank']) - float(ref_rows[qid]['reciprocal_rank']), 6),
        })
    return {
        'reference_engine': reference_name,
        'candidate_engine': candidate_name,
        'shared_queries': len(shared_ids),
        'mrr_delta': bootstrap_ci(
            mrr_deltas,
            resamples=resamples,
            confidence_level=confidence_level,
            seed=_derived_seed(seed, 'pair', reference_name, candidate_name, 'mrr'),
        ),
        'hit_at_delta': hit_deltas,
        'recall_at_delta': recall_deltas,
        'ndcg_at_delta': ndcg_deltas,
        'latency_delta_ms': _latency_summary(latency_diffs),
        'rank_deltas': {
            'improved': improved,
            'worsened': worsened,
            'unchanged': unchanged,
            'gained_hit': gained_hit,
            'lost_hit': lost_hit,
            'mean_rank_improvement': round(float(np.mean(both_found_diffs)), 4) if both_found_diffs else None,
            'per_query': per_query_deltas,
        },
        'mrr_wins': wins,
        'mrr_losses': losses,
        'mrr_ties': ties,
    }


def evaluate_golden_set(
    lib,
    *,
    engines: list[str] | tuple[str, ...] | None = None,
    custom_engines: dict[str, EngineSpec | Callable[..., Any]] | None = None,
    statuses: tuple[str, ...] = ('approved',),
    query_types: tuple[str, ...] | None = None,
    ks: tuple[int, ...] = DEFAULT_KS,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    confidence_level: float = DEFAULT_CONFIDENCE_LEVEL,
    seed: int = DEFAULT_SEED,
    allow_paid: bool = False,
    strict: bool = False,
    save: bool = True,
    include_baseline: bool = True,
    golden_set: dict[str, Any] | None = None,
    reranker: Any = None,
    reranker_model: str | None = None,
    rrf_k: int | None = None,
    rerank_top_n: int | None = None,
    cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run retrieval evaluation across registered engines and save the report privately."""
    from . import hybrid as hybrid_mod
    from . import local_embeddings as le
    from . import rerank as rerank_mod

    if not ks or any(not _is_real_int(k) or k <= 0 or k > 200 for k in ks):
        raise ValueError('Top-k cutoffs must be integers between 1 and 200.')
    cleaned_ks = tuple(sorted({int(k) for k in ks}))
    if not _is_finite_number(confidence_level) or not 0.5 <= float(confidence_level) < 1.0:
        raise ValueError('Confidence level must be in [0.5, 1.0).')
    if not _is_real_int(resamples) or resamples < 0 or resamples > 50_000:
        raise ValueError('Bootstrap resamples must be between 0 and 50,000.')
    seed = _validate_seed(seed)
    for status in statuses:
        if status not in QUERY_STATUSES:
            raise ValueError(f'Unknown query status filter "{status}".')
    if query_types is not None:
        for qtype in query_types:
            if qtype not in QUERY_TYPES:
                raise ValueError(f'Unknown query type filter "{qtype}".')
    validated_rrf_k = hybrid_mod.validate_rrf_k(rrf_k) if rrf_k is not None else None
    validated_rerank_top_n = hybrid_mod.validate_rerank_top_n(rerank_top_n) if rerank_top_n is not None else None
    validated_reranker_model = rerank_mod._validate_model_name(reranker_model) if reranker_model is not None else None
    validated_cache_dir = le._validate_cache_dir(cache_dir) if cache_dir is not None else None
    validated_reranker_label: str | None = None
    effective_reranker_opt = reranker
    if reranker is not None or validated_reranker_model is not None:
        if effective_reranker_opt is None and hasattr(lib, 'state'):
            effective_reranker_opt = hybrid_mod.hybrid_settings(lib.state, root_path=getattr(lib, 'root', None))['reranker']
        resolved_rr = rerank_mod.get_reranker(effective_reranker_opt, model=validated_reranker_model)
        validated_reranker_label = _ensure_utf8_text(resolved_rr.name, 'reranker name')

    loaded = golden_set if golden_set is not None else load_golden_set(lib)
    if not isinstance(loaded, dict) or not isinstance(loaded.get('queries'), list):
        raise ValueError('The private golden query set file is malformed.')
    golden_version = loaded.get('version', 0)
    if not _is_real_int(golden_version) or golden_version < 0:
        raise ValueError('The private golden query set has an invalid version.')
    normalized_queries = [_normalize_query_record(q) for q in loaded.get('queries', [])]
    seen_qids: set[str] = set()
    for q in normalized_queries:
        if q['id'] in seen_qids:
            raise ValueError(f'The private golden query set contains duplicate query ID "{q["id"]}".')
        seen_qids.add(q['id'])
    selected = [
        q for q in normalized_queries
        if q['status'] in statuses and (query_types is None or q['query_type'] in query_types)
    ]
    if not selected:
        raise ValueError(
            'No golden-set questions match the selected filter. '
            'Extract candidates and approve judgments before running an evaluation.'
        )

    specs = _resolve_engines(engines, custom_engines)
    max_k = max(cleaned_ks)
    for spec in specs:
        if spec.max_k is not None and max_k > spec.max_k:
            raise ValueError(
                f'Cutoff k={max_k} exceeds engine "{spec.name}" supported limit of {spec.max_k}. '
                f'Choose cutoffs at or below {spec.max_k}.'
            )
    if save:
        _latest_report_path(lib)
        _reports_dir(lib)

    effective_allow_paid = bool(allow_paid and semantic_library._ALLOW_PAID_QUERIES.get() and paid_requests_are_allowed())
    runner_options: dict[str, Any] = {'allow_paid': effective_allow_paid}
    if effective_reranker_opt is not None:
        runner_options['reranker'] = effective_reranker_opt
    if validated_reranker_model is not None:
        runner_options['reranker_model'] = validated_reranker_model
    if validated_rrf_k is not None:
        runner_options['rrf_k'] = validated_rrf_k
    if validated_rerank_top_n is not None:
        runner_options['rerank_top_n'] = validated_rerank_top_n
    if validated_cache_dir is not None:
        runner_options['cache_dir'] = validated_cache_dir

    engine_reports: dict[str, Any] = {}
    answerable_by_engine: dict[str, dict[str, dict[str, Any]]] = {}
    all_details: list[dict[str, Any]] = []
    warnings: list[str] = []
    observed_generations: list[str] = []

    def observe_generation() -> None:
        if hasattr(lib, '_active'):
            gen = lib._active().get('generation')
            if isinstance(gen, str) and gen and gen not in observed_generations:
                observed_generations.append(gen)

    from . import local_embeddings as le

    query_memory_scope_note = (
        'Cumulative process high-water RSS across sequential engines in one process; '
        'not an isolated per-engine memory measurement (run each candidate in a separate process for isolated RSS).'
    )

    with track_requests() as paid_counter:
        prev_local_cid: str | None = None
        for spec in specs:
            raw_cid = (
                spec.metadata.get('candidate_id') or spec.metadata.get('local_candidate')
                if isinstance(spec.metadata, dict)
                else None
            )
            cur_local_cid = raw_cid if isinstance(raw_cid, str) and raw_cid else None
            if prev_local_cid is not None and cur_local_cid != prev_local_cid:
                le.clear_encoder_cache()
                gc.collect()
                torch_mod = sys.modules.get('torch')
                mps_mod = getattr(torch_mod, 'mps', None) if torch_mod is not None else None
                if mps_mod is not None and callable(getattr(mps_mod, 'empty_cache', None)):
                    try:
                        mps_mod.empty_cache()
                    except Exception:
                        pass
                prev_local_cid = None

            answerable_rows: list[dict[str, Any]] = []
            no_support_rows: list[dict[str, Any]] = []
            engine_metadata: dict[str, Any] = _ensure_finite_json_value(dict(spec.metadata), f'engine.{spec.name}.metadata')
            engine_warnings: list[str] = []

            with le.measure_memory() as query_mem:
                for q in selected:
                    gold_passages = set(q['relevant_passage_ids'])
                    gold_sections = set(q['relevant_section_ids'])
                    if q['query_type'] != 'no_support' and not gold_passages and not gold_sections:
                        err = 'Answerable query has no relevant passage or section judgments.'
                        if strict:
                            raise ValueError(err)
                        row = {
                            'engine': spec.name,
                            'query_id': q['id'],
                            'query_type': q['query_type'],
                            'status': 'error',
                            'error': err,
                            'latency_ms': 0.0,
                            'fusion_ms': None,
                            'rerank_ms': None,
                            'first_relevant_rank': None,
                            'first_relevant_section_rank': None,
                            'hits_at': {str(k): 0.0 for k in cleaned_ks},
                            'recall_at': {str(k): 0.0 for k in cleaned_ks},
                            'ndcg_at': {str(k): 0.0 for k in cleaned_ks},
                            'section_hits_at': None,
                            'reciprocal_rank': 0.0,
                            'direct_count': 0,
                            'returned_count': 0,
                            'top_passage_ids': [],
                            'top_match_kinds': [],
                        }
                        answerable_rows.append(row)
                        all_details.append(row)
                        continue

                    observe_generation()
                    started = time.perf_counter()
                    status_code = 'ok'
                    error_msg = None
                    response: RetrievalResponse | None = None
                    try:
                        with semantic_library.paid_queries_allowed(effective_allow_paid):
                            raw_response = spec.runner(lib, q['query'], max_k, dict(runner_options))
                        response = _coerce_response(raw_response, max_k)
                    except semantic_library.CachedQueryMissing as exc:
                        status_code = 'uncached'
                        error_msg = str(exc)
                        if strict:
                            raise
                    except Exception as exc:
                        status_code = 'error'
                        if isinstance(exc, OSError):
                            error_msg = _safe_exc_message(exc)
                        elif isinstance(exc, (ValueError, RuntimeError)):
                            error_msg = str(exc) or type(exc).__name__
                        else:
                            error_msg = type(exc).__name__
                        if strict:
                            raise
                    observe_generation()
                    measured_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
                    elapsed_ms = (
                        float(response.latency_ms)
                        if (response and response.latency_ms is not None and _is_finite_number(response.latency_ms) and float(response.latency_ms) >= 0.0)
                        else measured_ms
                    )
                    fusion_ms = (
                        round(float(response.fusion_ms), 3)
                        if (status_code == 'ok' and response and _is_finite_number(response.fusion_ms) and float(response.fusion_ms) >= 0.0)
                        else None
                    )
                    rerank_ms = (
                        round(float(response.rerank_ms), 3)
                        if (status_code == 'ok' and response and _is_finite_number(response.rerank_ms) and float(response.rerank_ms) >= 0.0)
                        else None
                    )
                    if response and response.metadata:
                        engine_metadata.update(response.metadata)
                    row_warnings: list[str] = []
                    if response and response.warnings:
                        for raw_w in response.warnings:
                            cleaned_w = str(raw_w).strip()
                            if cleaned_w and cleaned_w not in row_warnings:
                                row_warnings.append(cleaned_w)
                            if cleaned_w and cleaned_w not in engine_warnings:
                                engine_warnings.append(cleaned_w)

                    ranked_passages: list[str] = []
                    ranked_sections: list[str | None] = []
                    ranked_match_kinds: list[str] = []
                    seen_p: set[str] = set()
                    if response:
                        for hit in response.hits:
                            if hit.passage_id in seen_p:
                                continue
                            seen_p.add(hit.passage_id)
                            ranked_passages.append(hit.passage_id)
                            ranked_sections.append(hit.section_id or None)
                            ranked_match_kinds.append(str(hit.match_kind or 'direct'))
                            if len(ranked_passages) >= max_k:
                                break

                    resolved_direct_count = (
                        int(response.direct_count)
                        if (status_code == 'ok' and response and response.direct_count is not None)
                        else (len(ranked_passages) if status_code == 'ok' else 0)
                    )

                    if q['query_type'] == 'no_support':
                        abstained = (resolved_direct_count == 0) if status_code == 'ok' else None
                        row = {
                            'engine': spec.name,
                            'query_id': q['id'],
                            'query_type': q['query_type'],
                            'status': status_code,
                            'error': error_msg,
                            'latency_ms': round(elapsed_ms, 3),
                            'fusion_ms': fusion_ms,
                            'rerank_ms': rerank_ms,
                            'direct_count': resolved_direct_count,
                            'returned_count': len(ranked_passages) if status_code == 'ok' else 0,
                            'abstained': abstained,
                            'top_passage_ids': ranked_passages[:max_k] if status_code == 'ok' else [],
                            'top_match_kinds': ranked_match_kinds[:max_k] if status_code == 'ok' else [],
                            **({'warnings': row_warnings} if row_warnings else {}),
                        }
                        no_support_rows.append(row)
                        all_details.append(row)
                        continue

                    first_rank: int | None = None
                    if status_code == 'ok':
                        if gold_passages:
                            for idx, pid in enumerate(ranked_passages, start=1):
                                if pid in gold_passages:
                                    first_rank = idx
                                    break
                        elif gold_sections:
                            for idx, sid in enumerate(ranked_sections, start=1):
                                if sid is not None and sid in gold_sections:
                                    first_rank = idx
                                    break

                    first_section_rank: int | None = None
                    section_hits_at: dict[str, float] | None = None
                    if status_code == 'ok' and gold_sections:
                        for idx, sid in enumerate(ranked_sections, start=1):
                            if sid is not None and sid in gold_sections:
                                first_section_rank = idx
                                break
                        section_hits_at = {
                            str(k): 1.0 if (first_section_rank is not None and first_section_rank <= k) else 0.0
                            for k in cleaned_ks
                        }

                    hits_at = {
                        str(k): 1.0 if (status_code == 'ok' and first_rank is not None and first_rank <= k) else 0.0
                        for k in cleaned_ks
                    }
                    if status_code == 'ok':
                        if gold_passages:
                            recall_at, ndcg_at = _recall_and_ndcg(ranked_passages, gold_passages, cleaned_ks)
                        else:
                            recall_at, ndcg_at = _recall_and_ndcg(ranked_sections, gold_sections, cleaned_ks)
                    else:
                        recall_at = {str(k): 0.0 for k in cleaned_ks}
                        ndcg_at = {str(k): 0.0 for k in cleaned_ks}
                    rr = (1.0 / first_rank) if (status_code == 'ok' and first_rank is not None and first_rank <= max_k) else 0.0
                    row = {
                        'engine': spec.name,
                        'query_id': q['id'],
                        'query_type': q['query_type'],
                        'status': status_code,
                        'error': error_msg,
                        'latency_ms': round(elapsed_ms, 3),
                        'fusion_ms': fusion_ms,
                        'rerank_ms': rerank_ms,
                        'first_relevant_rank': first_rank,
                        'first_relevant_section_rank': first_section_rank,
                        'hits_at': hits_at,
                        'recall_at': recall_at,
                        'ndcg_at': ndcg_at,
                        'section_hits_at': section_hits_at,
                        'reciprocal_rank': round(rr, 6),
                        'direct_count': resolved_direct_count,
                        'returned_count': len(ranked_passages) if status_code == 'ok' else 0,
                        'top_passage_ids': ranked_passages[:max_k] if status_code == 'ok' else [],
                        'top_match_kinds': ranked_match_kinds[:max_k] if status_code == 'ok' else [],
                        **({'warnings': row_warnings} if row_warnings else {}),
                    }
                    answerable_rows.append(row)
                    all_details.append(row)

            overall = _summarize_answerable_rows(
                answerable_rows,
                ks=cleaned_ks,
                resamples=resamples,
                confidence_level=confidence_level,
                seed=seed,
                scope_key=f'{spec.name}:overall',
            )
            by_type: dict[str, Any] = {}
            for qtype in QUERY_TYPES:
                if qtype == 'no_support':
                    continue
                subset = [r for r in answerable_rows if r['query_type'] == qtype]
                if subset:
                    by_type[qtype] = _summarize_answerable_rows(
                        subset,
                        ks=cleaned_ks,
                        resamples=resamples,
                        confidence_level=confidence_level,
                        seed=seed,
                        scope_key=f'{spec.name}:{qtype}',
                    )

            eval_ns = [r for r in no_support_rows if r['status'] == 'ok']
            no_support_summary = {
                'total_queries': len(no_support_rows),
                'evaluated_queries': len(eval_ns),
                'uncached_queries': sum(1 for r in no_support_rows if r['status'] == 'uncached'),
                'errored_queries': sum(1 for r in no_support_rows if r['status'] == 'error'),
                'abstain_rate': bootstrap_ci(
                    [1.0 if r['abstained'] else 0.0 for r in eval_ns],
                    resamples=resamples,
                    confidence_level=confidence_level,
                    seed=_derived_seed(seed, spec.name, 'no_support:abstain'),
                ),
                'mean_direct_hits': round(float(np.mean([r['direct_count'] for r in eval_ns])), 4) if eval_ns else None,
            }
            if overall['uncached_queries']:
                warnings.append(
                    f'Engine "{spec.name}" skipped {overall["uncached_queries"]} uncached answerable '
                    f'{"query" if overall["uncached_queries"] == 1 else "queries"} in cached-only mode; no paid requests were sent.'
                )
            if overall['errored_queries']:
                warnings.append(
                    f'Engine "{spec.name}" could not evaluate {overall["errored_queries"]} answerable '
                    f'{"query" if overall["errored_queries"] == 1 else "queries"}.'
                )
            if no_support_summary['uncached_queries']:
                warnings.append(
                    f'Engine "{spec.name}" skipped {no_support_summary["uncached_queries"]} uncached no_support '
                    f'{"query" if no_support_summary["uncached_queries"] == 1 else "queries"} in cached-only mode; no paid requests were sent.'
                )
            if no_support_summary['errored_queries']:
                warnings.append(
                    f'Engine "{spec.name}" could not evaluate {no_support_summary["errored_queries"]} no_support '
                    f'{"query" if no_support_summary["errored_queries"] == 1 else "queries"}.'
                )
            for engine_warning in engine_warnings:
                formatted_w = f'Engine "{spec.name}": {engine_warning}'
                if formatted_w not in warnings:
                    warnings.append(formatted_w)

            all_ok_rows = [r for r in [*answerable_rows, *no_support_rows] if r['status'] == 'ok']
            engine_reports[spec.name] = {
                'name': spec.name,
                'description': spec.description,
                'local_only': spec.local_only,
                'metadata': engine_metadata,
                'warnings': engine_warnings,
                'index_metrics': _collect_engine_index_metrics(lib, spec),
                'query_memory': {
                    'measurement_scope': 'cumulative_process_rss',
                    'note': query_memory_scope_note,
                    'peak_rss_bytes': query_mem['peak_rss_bytes'],
                    'peak_rss_delta_bytes': query_mem['peak_rss_delta_bytes'],
                    'tracemalloc_peak_bytes': query_mem['tracemalloc_peak_bytes'],
                    'mps_driver_allocated_bytes': query_mem['mps_driver_allocated_bytes'],
                },
                'overall': overall,
                'by_query_type': by_type,
                'no_support': no_support_summary,
                'rerank_latency_ms': _latency_summary([float(r['rerank_ms']) for r in all_ok_rows if r.get('rerank_ms') is not None]),
                'fusion_latency_ms': _latency_summary([float(r['fusion_ms']) for r in all_ok_rows if r.get('fusion_ms') is not None]),
            }
            answerable_by_engine[spec.name] = {r['query_id']: r for r in answerable_rows}
            if cur_local_cid is not None:
                prev_local_cid = cur_local_cid

    comparisons: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    if len(specs) >= 2:
        ref_name = specs[0].name
        for candidate in specs[1:]:
            pair = (ref_name, candidate.name)
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                comparisons.append(_paired_comparison(
                    ref_name,
                    candidate.name,
                    answerable_by_engine[ref_name],
                    answerable_by_engine[candidate.name],
                    ks=cleaned_ks,
                    resamples=resamples,
                    confidence_level=confidence_level,
                    seed=seed,
                ))
        if 'hybrid_rerank' in answerable_by_engine:
            for spec in specs:
                if spec.name.startswith('local_hybrid_rerank:'):
                    pair = ('hybrid_rerank', spec.name)
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        comparisons.append(_paired_comparison(
                            'hybrid_rerank',
                            spec.name,
                            answerable_by_engine['hybrid_rerank'],
                            answerable_by_engine[spec.name],
                            ks=cleaned_ks,
                            resamples=resamples,
                            confidence_level=confidence_level,
                            seed=seed,
                        ))

    paid_requests_made = paid_counter['requests']
    if len(observed_generations) > 1:
        warnings.append(
            'Exact index generation changed during evaluation (observed: '
            + ', '.join(observed_generations)
            + '); results span multiple generations.'
        )
    exact_generation = observed_generations[0] if len(observed_generations) == 1 else None

    answerable_total = sum(1 for q in selected if q['query_type'] != 'no_support')
    no_support_total = sum(1 for q in selected if q['query_type'] == 'no_support')
    total_selected = len(selected)

    def _engine_eval_outcome(eng_name: str, *, require_openai: bool = False) -> dict[str, Any]:
        rep = engine_reports.get(eng_name)
        if not isinstance(rep, dict):
            return {
                'included': False,
                'status': 'not_included',
                'complete': False,
                'partial': False,
                'evaluated_queries': 0,
                'total_queries': total_selected,
                'uncached_queries': 0,
                'errored_queries': 0,
                'answerable_evaluated': 0,
                'answerable_total': answerable_total,
                'no_support_evaluated': 0,
                'no_support_total': no_support_total,
            }
        overall_rep = rep.get('overall') if isinstance(rep.get('overall'), dict) else {}
        ns_rep = rep.get('no_support') if isinstance(rep.get('no_support'), dict) else {}
        ans_eval = int(overall_rep.get('evaluated_queries') or 0)
        ans_uncached = int(overall_rep.get('uncached_queries') or 0)
        ans_errored = int(overall_rep.get('errored_queries') or 0)
        ns_eval = int(ns_rep.get('evaluated_queries') or 0)
        ns_uncached = int(ns_rep.get('uncached_queries') or 0)
        ns_errored = int(ns_rep.get('errored_queries') or 0)
        evaluated_total = ans_eval + ns_eval
        uncached_total = ans_uncached + ns_uncached
        errored_total = ans_errored + ns_errored
        provider_ok = True
        if require_openai:
            sem_eng = rep.get('metadata', {}).get('semantic_engine')
            idx_eng = (rep.get('index_metrics') or {}).get('engine')
            provider_ok = (sem_eng or idx_eng) == 'openai'
        if not provider_ok:
            status = 'failed'
            is_complete = False
            is_partial = False
        elif (
            total_selected > 0
            and evaluated_total == total_selected
            and ans_eval == answerable_total
            and ns_eval == no_support_total
            and uncached_total == 0
            and errored_total == 0
        ):
            status = 'complete'
            is_complete = True
            is_partial = False
        elif evaluated_total > 0:
            status = 'partial'
            is_complete = False
            is_partial = True
        else:
            status = 'failed'
            is_complete = False
            is_partial = False
        return {
            'included': True,
            'status': status,
            'complete': is_complete,
            'partial': is_partial,
            'evaluated_queries': evaluated_total,
            'total_queries': total_selected,
            'uncached_queries': uncached_total,
            'errored_queries': errored_total,
            'answerable_evaluated': ans_eval,
            'answerable_total': answerable_total,
            'no_support_evaluated': ns_eval,
            'no_support_total': no_support_total,
        }

    all_local_engines = [s.name for s in specs if s.name.startswith(('local:', 'local_hybrid:', 'local_hybrid_rerank:'))]
    local_hr_engines = [n for n in all_local_engines if n.startswith('local_hybrid_rerank:')]
    local_hr_outcomes = {n: _engine_eval_outcome(n) for n in local_hr_engines}
    local_hr_succeeded = [n for n in local_hr_engines if local_hr_outcomes[n]['complete']]
    local_hr_partial = [n for n in local_hr_engines if local_hr_outcomes[n]['partial']]
    local_hr_failed = [n for n in local_hr_engines if local_hr_outcomes[n]['status'] == 'failed']
    if not local_hr_engines:
        local_hr_status = 'not_included'
        local_hr_ok = False
        local_hr_is_partial = False
    elif len(local_hr_succeeded) == len(local_hr_engines):
        local_hr_status = 'complete'
        local_hr_ok = True
        local_hr_is_partial = False
    elif local_hr_succeeded or local_hr_partial:
        local_hr_status = 'partial'
        local_hr_ok = False
        local_hr_is_partial = True
    else:
        local_hr_status = 'failed'
        local_hr_ok = False
        local_hr_is_partial = False

    openai_only_out = _engine_eval_outcome('semantic', require_openai=True)
    openai_hr_out = _engine_eval_outcome('hybrid_rerank', require_openai=True)

    # Warn honestly whenever any partial --work-id local subset engine is evaluated, describing
    # the observed comparison engine and its actual indexed/eligible coverage (never assuming OpenAI
    # covers the whole library when disabled, pending, historical local, or excluding local-only works).
    comparison_provider_notes: list[str] = []
    for prov_name in ('semantic', 'hybrid_rerank'):
        if prov_name not in engine_reports:
            continue
        prov_rep = engine_reports[prov_name]
        prov_out = _engine_eval_outcome(prov_name)
        prov_meta = prov_rep.get('metadata') if isinstance(prov_rep.get('metadata'), dict) else {}
        prov_idx = prov_rep.get('index_metrics') if isinstance(prov_rep.get('index_metrics'), dict) else {}
        prov_engine = prov_meta.get('semantic_engine') or prov_idx.get('engine')
        prov_cov = prov_meta.get('coverage_books') if _is_real_int(prov_meta.get('coverage_books')) else prov_idx.get('coverage_books')
        prov_tot = prov_meta.get('total_books') if _is_real_int(prov_meta.get('total_books')) else prov_idx.get('total_books')
        prov_local_only = prov_meta.get('local_only_skipped_books')
        prov_pending = bool(prov_meta.get('pending'))
        eng_label = str(prov_engine) if prov_engine else 'configured semantic'
        qualifiers: list[str] = []
        if _is_real_int(prov_local_only) and prov_local_only > 0:
            qualifiers.append(f'{prov_local_only} local-only excluded')
        if prov_pending:
            qualifiers.append('pending update')
        q_str = f' ({", ".join(qualifiers)})' if qualifiers else ''
        if prov_out['complete'] and _is_real_int(prov_cov) and _is_real_int(prov_tot):
            comparison_provider_notes.append(f'"{prov_name}" ({eng_label}) covers {prov_cov}/{prov_tot} books{q_str}')
        elif prov_out['complete']:
            comparison_provider_notes.append(f'"{prov_name}" ({eng_label}) evaluated with unreported book coverage')
        elif prov_out['partial'] and _is_real_int(prov_cov) and _is_real_int(prov_tot):
            comparison_provider_notes.append(
                f'"{prov_name}" ({eng_label}) partially evaluated '
                f'({prov_out["evaluated_queries"]}/{prov_out["total_queries"]} queries; '
                f'covers {prov_cov}/{prov_tot} books{q_str})'
            )
        elif prov_out['partial']:
            comparison_provider_notes.append(
                f'"{prov_name}" ({eng_label}) partially evaluated '
                f'({prov_out["evaluated_queries"]}/{prov_out["total_queries"]} queries)'
            )
        else:
            comparison_provider_notes.append(f'"{prov_name}" did not complete evaluation')

    for eng_name in all_local_engines:
        idx_m = engine_reports[eng_name].get('index_metrics') or {}
        if idx_m.get('scoped_work_ids') is not None:
            subset_count = len(idx_m['scoped_work_ids'])
            cov_total = idx_m.get('total_books')
            scope_desc = (
                f'{subset_count} of {cov_total} library books'
                if _is_real_int(cov_total) and cov_total > 0
                else f'{subset_count} selected works'
            )
            if comparison_provider_notes:
                prov_summary = '; '.join(comparison_provider_notes)
                warnings.append(
                    f'Engine "{eng_name}" covers only a work subset ({scope_desc}), whereas {prov_summary}; '
                    'rebuild without --work-id for a full-library comparison.'
                )
            else:
                warnings.append(
                    f'Engine "{eng_name}" covers only a work subset ({scope_desc}); '
                    'rebuild without --work-id for a full-library comparison.'
                )

    all_plans_included = openai_only_out['included'] and openai_hr_out['included'] and bool(local_hr_engines)
    all_plans_complete = openai_only_out['complete'] and openai_hr_out['complete'] and local_hr_ok
    any_plan_progress = (
        openai_only_out['complete']
        or openai_only_out['partial']
        or openai_hr_out['complete']
        or openai_hr_out['partial']
        or bool(local_hr_succeeded)
        or bool(local_hr_partial)
    )
    if all_plans_complete:
        plan_status = 'complete'
    elif not all_plans_included:
        plan_status = 'incomplete'
    elif any_plan_progress:
        plan_status = 'partial'
    else:
        plan_status = 'failed'

    plan_configurations = {
        'openai_only': {
            'label': 'OpenAI-only',
            'engine': 'semantic' if 'semantic' in engine_reports else None,
            'included': openai_only_out['included'],
            'status': openai_only_out['status'],
            'succeeded': openai_only_out['complete'],
            'partial': openai_only_out['partial'],
            'evaluated_queries': openai_only_out['evaluated_queries'],
            'total_queries': openai_only_out['total_queries'],
            'uncached_queries': openai_only_out['uncached_queries'],
            'errored_queries': openai_only_out['errored_queries'],
        },
        'openai_hybrid_rerank': {
            'label': 'OpenAI + fusion + rerank',
            'engine': 'hybrid_rerank' if 'hybrid_rerank' in engine_reports else None,
            'included': openai_hr_out['included'],
            'status': openai_hr_out['status'],
            'succeeded': openai_hr_out['complete'],
            'partial': openai_hr_out['partial'],
            'evaluated_queries': openai_hr_out['evaluated_queries'],
            'total_queries': openai_hr_out['total_queries'],
            'uncached_queries': openai_hr_out['uncached_queries'],
            'errored_queries': openai_hr_out['errored_queries'],
        },
        'local_hybrid_rerank': {
            'label': 'Local + fusion + rerank',
            'engines': local_hr_engines,
            'succeeded_engines': local_hr_succeeded,
            'partial_engines': local_hr_partial,
            'failed_engines': local_hr_failed,
            'included': bool(local_hr_engines),
            'status': local_hr_status,
            'succeeded': local_hr_ok,
            'partial': local_hr_is_partial,
            'total_queries': total_selected,
            'engine_counts': {
                n: {
                    'status': local_hr_outcomes[n]['status'],
                    'evaluated_queries': local_hr_outcomes[n]['evaluated_queries'],
                    'total_queries': local_hr_outcomes[n]['total_queries'],
                    'uncached_queries': local_hr_outcomes[n]['uncached_queries'],
                    'errored_queries': local_hr_outcomes[n]['errored_queries'],
                }
                for n in local_hr_engines
            },
        },
        'status': plan_status,
        'complete': all_plans_complete,
        'partial': plan_status == 'partial',
    }

    baseline_ref = None
    if include_baseline:
        try:
            baseline_ref = load_pilot_baseline(lib)
        except (OSError, ValueError) as exc:
            warnings.append(
                f'Saved pilot baseline reference could not be loaded ({_safe_exc_message(exc)}); '
                'continuing without baseline reference.'
            )
    report_id = uid('eval')
    report = {
        'schema_version': REPORT_SCHEMA_VERSION,
        'report_id': report_id,
        'created_at': now(),
        'exact_generation': exact_generation,
        'observed_exact_generations': observed_generations,
        'golden_set_version': int(golden_version),
        'golden_set_sha256': _canonical_hash(selected),
        'query_count': len(selected),
        'answerable_query_count': sum(1 for q in selected if q['query_type'] != 'no_support'),
        'no_support_query_count': sum(1 for q in selected if q['query_type'] == 'no_support'),
        'config': {
            'engines': [s.name for s in specs],
            'statuses': list(statuses),
            'query_types': list(query_types) if query_types is not None else None,
            'ks': list(cleaned_ks),
            'mrr_cutoff': max_k,
            'bootstrap_resamples': resamples,
            'confidence_level': confidence_level,
            'seed': seed,
            'allow_paid': effective_allow_paid,
            'reranker': validated_reranker_label,
            'reranker_model': validated_reranker_model,
            'rrf_k': validated_rrf_k,
            'rerank_top_n': validated_rerank_top_n,
        },
        'plan_configurations': plan_configurations,
        'paid_requests_made': paid_requests_made,
        'warnings': warnings,
        'engines': engine_reports,
        'comparisons': comparisons,
        'baseline_reference': baseline_ref,
        'details': all_details,
    }
    if save:
        with _eval_writer(lib):
            latest_path = _latest_report_path(lib)
            reports_folder = _mkdir_ordinary(_reports_dir(lib), 'Evaluation reports directory')
            report_path = _ensure_ordinary_file(reports_folder / f'{report_id}.json', 'Evaluation report')
            _atomic_json_strict(report_path, report, label='Evaluation report')
            _atomic_json_strict(latest_path, report, label='Latest evaluation report')
        report['report_path'] = str(report_path)
    return report


def compare_plan_configurations(
    lib,
    *,
    local_candidates: list[str] | tuple[str, ...] | None = None,
    statuses: tuple[str, ...] = ('approved',),
    query_types: tuple[str, ...] | None = None,
    ks: tuple[int, ...] = DEFAULT_KS,
    resamples: int = DEFAULT_BOOTSTRAP_RESAMPLES,
    confidence_level: float = DEFAULT_CONFIDENCE_LEVEL,
    seed: int = DEFAULT_SEED,
    allow_paid: bool = False,
    strict: bool = False,
    save: bool = True,
    include_baseline: bool = True,
    golden_set: dict[str, Any] | None = None,
    reranker: Any = None,
    reranker_model: str | None = None,
    rrf_k: int | None = None,
    rerank_top_n: int | None = None,
    cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run the three-configuration plan comparison (OpenAI-only, OpenAI + fusion + rerank, Local + fusion + rerank).

    Defaults to cached-only (`allow_paid=False`) so zero new paid requests occur.
    """
    from . import local_embeddings as le

    if local_candidates is not None:
        if isinstance(local_candidates, (str, bytes, bytearray)) or not isinstance(local_candidates, (list, tuple, set, frozenset)):
            raise ValueError('local_candidates must be a sequence of local candidate ID strings, not a single string.')
        cleaned_cids: list[str] = []
        for cid in local_candidates:
            if not isinstance(cid, str) or not cid.strip():
                raise ValueError('Each local candidate ID must be a non-empty string.')
            _ensure_utf8_text(cid, 'local candidate ID')
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in cid):
                raise ValueError('Local candidate ID cannot contain control characters.')
            cleaned_cids.append(cid.strip())
        resolved = [le.get_candidate(cid).id for cid in dict.fromkeys(cleaned_cids)]
        if not resolved:
            raise ValueError('Choose at least one local embedding candidate for the three-configuration comparison.')
    else:
        resolved = []
        subset_only: list[str] = []
        for item in le.candidate_registry()['candidates']:
            cov = le.local_candidate_coverage(lib, item['id'])
            if cov.get('state') in ('ready', 'pending_update'):
                if cov.get('scoped_work_ids') is None:
                    resolved.append(item['id'])
                else:
                    subset_only.append(item['id'])
        if not resolved:
            available = ', '.join(item['id'] for item in le.candidate_registry()['candidates'])
            if subset_only:
                raise ValueError(
                    f'Only work-subset local candidate indexes are built ({", ".join(subset_only)}). '
                    'Rebuild a whole-library index (`library local-embed build <candidate_id>`) '
                    'or pass `--local-candidate` explicitly.'
                )
            raise ValueError(
                'No local embedding candidate index is built for this library yet. '
                f'Build one first (e.g. `library local-embed build <candidate_id>` from: {available}).'
            )

    engines = [
        'semantic',
        'hybrid_rerank',
        *(f'local_hybrid_rerank:{cid}' for cid in resolved),
    ]
    return evaluate_golden_set(
        lib,
        engines=engines,
        statuses=statuses,
        query_types=query_types,
        ks=ks,
        resamples=resamples,
        confidence_level=confidence_level,
        seed=seed,
        allow_paid=allow_paid,
        strict=strict,
        save=save,
        include_baseline=include_baseline,
        golden_set=golden_set,
        reranker=reranker,
        reranker_model=reranker_model,
        rrf_k=rrf_k,
        rerank_top_n=rerank_top_n,
        cache_dir=cache_dir,
    )


def list_reports(lib, *, limit: int = 25) -> list[dict[str, Any]]:
    """List saved private evaluation reports newest-first (read-only)."""
    folder = _reports_dir(lib)
    limit = max(1, min(int(limit), 200))
    summaries: list[dict[str, Any]] = []
    try:
        with os.scandir(folder) as it:
            entries = sorted(
                (e for e in it if e.name.startswith('eval_') and e.name.endswith('.json') and e.is_file(follow_symlinks=False)),
                key=lambda e: e.name,
                reverse=True,
            )
    except FileNotFoundError:
        return []
    except OSError:
        raise ValueError('Evaluation reports directory is not accessible.') from None
    for entry in entries:
        path = folder / entry.name
        try:
            data = _read_ordinary_json(path, label=entry.name, max_bytes=MAX_STATE_FILE_BYTES, missing=_MISSING)
        except (OSError, ValueError):
            continue
        if data is _MISSING or not isinstance(data, dict) or not isinstance(data.get('report_id'), str) or not data['report_id']:
            continue
        cfg = data.get('config') if isinstance(data.get('config'), dict) else {}
        engines = cfg.get('engines') if isinstance(cfg.get('engines'), list) else []
        summaries.append({
            'report_id': data['report_id'],
            'created_at': data.get('created_at'),
            'query_count': data.get('query_count', 0),
            'answerable_query_count': data.get('answerable_query_count', 0),
            'engines': engines,
            'paid_requests_made': data.get('paid_requests_made', 0),
        })
    summaries.sort(key=lambda item: str(item.get('created_at') or ''), reverse=True)
    return summaries[:limit]


def load_report(lib, report_id: str | None = None) -> dict[str, Any] | None:
    """Load the latest private evaluation report or one specific report by ID (read-only)."""
    if report_id is None:
        path = _latest_report_path(lib)
        data = _read_ordinary_json(path, label='Latest evaluation report', max_bytes=MAX_STATE_FILE_BYTES, missing=_MISSING)
        if data is _MISSING:
            return None
        if not isinstance(data, dict) or not isinstance(data.get('report_id'), str) or not data['report_id']:
            raise ValueError('Latest evaluation report file is malformed.')
        return data
    if not isinstance(report_id, str) or not _REPORT_ID_RE.fullmatch(report_id):
        raise ValueError('Invalid evaluation report ID.')
    folder = _reports_dir(lib)
    raw_target = folder / f'{report_id}.json'
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(raw_target, flags)
    except FileNotFoundError:
        raise EvaluationNotFoundError('That evaluation report was not found.') from None
    except OSError as exc:
        if exc.errno in _NON_ORDINARY_FILE_ERRNOS:
            raise EvaluationNotFoundError('That evaluation report was not found.') from None
        raise ValueError('Evaluation report is not accessible.') from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise EvaluationNotFoundError('That evaluation report was not found.')
        if st.st_size > MAX_STATE_FILE_BYTES:
            raise ValueError(f'Evaluation report exceeds {MAX_STATE_FILE_BYTES:,} bytes.')
        chunks: list[bytes] = []
        total = 0
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                raise ValueError('Evaluation report could not be read.') from None
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_STATE_FILE_BYTES:
                raise ValueError(f'Evaluation report exceeds {MAX_STATE_FILE_BYTES:,} bytes.')
            chunks.append(chunk)
        raw_bytes = b''.join(chunks)
    finally:
        os.close(fd)
    try:
        data = _loads_strict_json(raw_bytes.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f'Evaluation report file is malformed: {exc}') from None
    if not isinstance(data, dict) or not isinstance(data.get('report_id'), str) or not data['report_id']:
        raise ValueError('Evaluation report file is malformed.')
    return data


def evaluation_view_snapshot(lib, *, include_cache_scan: bool = True) -> dict[str, Any]:
    """Read-only single snapshot of golden set, status, baseline, and latest report without torn reads."""
    golden, golden_exists = _load_golden_set_with_exists(lib)
    queries = golden['queries']
    warnings: list[str] = []
    baseline = None
    baseline_error = ''
    try:
        baseline = load_pilot_baseline(lib)
    except (OSError, ValueError) as exc:
        baseline_error = f'Pilot baseline reference is unavailable: {_safe_exc_message(exc)}'
        warnings.append(baseline_error)
    latest = None
    latest_report_error = ''
    try:
        latest = load_report(lib)
    except (OSError, ValueError) as exc:
        latest_report_error = f'Latest evaluation report is unavailable: {_safe_exc_message(exc)}'
        warnings.append(latest_report_error)
    cache_info = (
        inspect_query_cache(lib)
        if include_cache_scan
        else {'pilot_baseline_available': _pilot_baseline_available(lib)}
    )
    latest_summary = None
    if isinstance(latest, dict):
        cfg = latest.get('config') if isinstance(latest.get('config'), dict) else {}
        engines = cfg.get('engines') if isinstance(cfg.get('engines'), list) else []
        latest_summary = {
            'report_id': latest['report_id'],
            'created_at': latest.get('created_at'),
            'query_count': latest.get('query_count'),
            'engines': engines,
            'paid_requests_made': latest.get('paid_requests_made', 0),
        }
    summary = {
        'golden_set_exists': golden_exists,
        'version': golden['version'],
        'total_queries': len(queries),
        'status_counts': _status_counts(queries),
        'query_type_counts': _query_type_counts(queries),
        'cached_embedding_queries': sum(1 for q in queries if q['has_cached_embedding']),
        'cache': cache_info,
        'baseline_imported': baseline is not None,
        'baseline_reference': baseline,
        'baseline_error': baseline_error,
        'latest_report_summary': latest_summary,
        'latest_report_error': latest_report_error,
        'warnings': warnings,
        'registered_engines': list_engines(),
    }
    return {
        'golden': golden,
        'status': summary,
        'latest_report': latest,
    }


def evaluation_status(lib) -> dict[str, Any]:
    """Read-only summary of golden-set readiness, cache coverage, pilot baseline, and latest report."""
    return evaluation_view_snapshot(lib)['status']
