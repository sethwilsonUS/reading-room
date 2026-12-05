"""Pluggable on-device local rerankers with measured per-query latency.

All rerankers in this module run strictly on-device (`local_only = True`) and
never transmit source passages or queries to external APIs. The built-in
`lexical` reranker requires no extra dependencies and works offline across
Python 3.12–3.15. Optional neural cross-encoder backends (`fastembed` ONNX and
`cross-encoder` via sentence-transformers) are lazy-imported only when selected.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import importlib.util
import math
import numbers
import re
import threading
import time
import unicodedata
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

DEFAULT_RERANKER = 'lexical'
DEFAULT_FASTEMBED_MODEL = 'Xenova/ms-marco-MiniLM-L-6-v2'
DEFAULT_CROSS_ENCODER_MODEL = 'BAAI/bge-reranker-v2-m3'
MAX_RERANK_TEXT_CHARS = 2000
MAX_RERANK_CANDIDATES = 200
MAX_MODEL_NAME_LENGTH = 200

_NAME_RE = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}', re.ASCII)
_MODEL_SEGMENT_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}', re.ASCII)
_TOKEN_RE = re.compile(r'[^\W_]+(?::[0-9]+)?', re.UNICODE)
_QUOTED_RE = re.compile(r'["“]([^"”]{2,200})["”]')
_REFERENCE_HEADING_RE = re.compile(
    r'^(?:(?:Table of )?Contents|List of (?:Figures|Illustrations|Tables)|'
    r'Contributors|Bibliography|Index|Loans|Credits|Acknowledgments)$',
    re.I,
)
_STOPWORDS = frozenset({
    'a', 'an', 'and', 'are', 'as', 'at', 'be', 'by', 'for', 'from', 'how',
    'in', 'is', 'it', 'of', 'on', 'or', 'that', 'the', 'their', 'this',
    'to', 'was', 'were', 'what', 'when', 'where', 'which', 'who', 'why',
    'with', 'does', 'do', 'did',
})


@dataclass(frozen=True)
class RerankCandidate:
    """Bounded local text payload passed to an on-device reranker."""

    passage_id: str
    text: str
    heading: str = ''
    title: str = ''
    attribution: str = ''
    match_kind: str = 'connection'
    exact_rank: int | None = None
    semantic_rank: int | None = None
    fused_rank: int | None = None


@dataclass(frozen=True)
class RerankHit:
    """Single reranked candidate with its 1-based rank and local rerank score."""

    passage_id: str
    score: float
    rank: int


@dataclass(frozen=True)
class RerankResult:
    """Measured output of one on-device reranking pass."""

    hits: tuple[RerankHit, ...]
    backend: str
    model: str
    latency_ms: float
    candidates_scored: int
    local_only: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class LocalReranker(Protocol):
    """Protocol implemented by on-device reranking backends."""

    name: str
    model: str
    local_only: bool

    def score(self, query: str, candidates: Sequence[RerankCandidate]) -> Sequence[float]:
        """Return one finite relevance score per candidate in input order."""


def _is_finite_score(value: Any) -> bool:
    return isinstance(value, numbers.Real) and not isinstance(value, bool) and math.isfinite(float(value))


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize('NFKD', text or '')
    stripped = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.casefold()


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(_fold(text))


def _content_terms(tokens: Sequence[str]) -> list[str]:
    meaningful = [tok for tok in tokens if tok not in _STOPWORDS and (len(tok) > 1 or tok.isdigit())]
    return meaningful if meaningful else list(tokens)


def _min_span(positions_by_term: dict[str, list[int]]) -> int | None:
    """Shortest token window containing at least one occurrence of every matched term."""
    if len(positions_by_term) < 2:
        return None
    streams: list[tuple[int, str]] = []
    for term, positions in positions_by_term.items():
        for pos in positions:
            streams.append((pos, term))
    streams.sort()
    needed = len(positions_by_term)
    counts: dict[str, int] = {}
    have = 0
    left = 0
    best: int | None = None
    for right, (pos_r, term_r) in enumerate(streams):
        counts[term_r] = counts.get(term_r, 0) + 1
        if counts[term_r] == 1:
            have += 1
        while have == needed and left <= right:
            pos_l, term_l = streams[left]
            span = pos_r - pos_l + 1
            if best is None or span < best:
                best = span
            counts[term_l] -= 1
            if counts[term_l] == 0:
                have -= 1
            left += 1
    return best


def _is_reference_heading(heading: str, text: str) -> bool:
    if not _REFERENCE_HEADING_RE.fullmatch((heading or '').strip()):
        return False
    # Weak ebook markup can leave real chapter prose under a lingering Contents heading.
    if re.fullmatch(r'(?:Table of )?Contents', (heading or '').strip(), re.I):
        if any(len(line) > 250 for line in (text or '').splitlines()):
            return False
    return True


def _candidate_document(candidate: RerankCandidate) -> str:
    header_parts = [part.strip() for part in (candidate.title, candidate.heading, candidate.attribution) if part and part.strip()]
    header = ' · '.join(header_parts)
    body = (candidate.text or '').strip()
    combined = f'{header}\n{body}' if header and body else (header or body)
    return combined[:MAX_RERANK_TEXT_CHARS]


class LexicalLocalReranker:
    """Deterministic on-device BM25 + phrase + proximity + heading reranker.

    Requires zero external packages, makes zero network calls, and runs in
    sub-millisecond to single-digit-millisecond time across Python 3.12–3.15.
    Does not inspect or calibrate raw semantic distances or SQLite BM25 scores;
    when two candidates have identical lexical scores (for example purely
    conceptual semantic candidates with zero wording overlap), stable sorting
    preserves their fused rank order.
    """

    name: str = 'lexical'
    local_only: bool = True

    def __init__(self, model: str | None = None) -> None:
        self.model = _validate_model_name(model) if model is not None else 'lexical-bm25-proximity-v1'

    def score(self, query: str, candidates: Sequence[RerankCandidate]) -> list[float]:
        if not candidates:
            return []
        raw_query_tokens = _tokenize(query)
        query_terms = list(dict.fromkeys(_content_terms(raw_query_tokens)))
        if not query_terms:
            return [0.0 for _ in candidates]

        quoted_phrases = [
            ' '.join(_tokenize(match))
            for match in _QUOTED_RE.findall(query)
            if len(_tokenize(match)) >= 2
        ]
        full_phrase = ' '.join(raw_query_tokens) if len(raw_query_tokens) >= 2 else ''
        query_bigrams = [
            (query_terms[i], query_terms[i + 1])
            for i in range(len(query_terms) - 1)
        ]

        docs: list[dict[str, Any]] = []
        df: dict[str, int] = {term: 0 for term in query_terms}
        total_body_len = 0

        for cand in candidates:
            body_text = (cand.text or '')[:MAX_RERANK_TEXT_CHARS]
            body_tokens = _tokenize(body_text)
            heading_tokens = _tokenize(cand.heading)
            title_tokens = _tokenize(cand.title)
            attr_tokens = _tokenize(cand.attribution)
            body_tf: dict[str, int] = {}
            positions: dict[str, list[int]] = {}
            for idx, tok in enumerate(body_tokens):
                body_tf[tok] = body_tf.get(tok, 0) + 1
                if tok in df:
                    positions.setdefault(tok, []).append(idx)
            heading_set = set(heading_tokens)
            meta_set = heading_set | set(title_tokens) | set(attr_tokens)
            all_set = set(body_tf) | meta_set
            for term in query_terms:
                if term in all_set:
                    df[term] += 1
            total_body_len += len(body_tokens)
            body_norm = ' '.join(body_tokens)
            heading_norm = ' '.join(heading_tokens)
            docs.append({
                'cand': cand,
                'body_tokens': body_tokens,
                'body_padded': f' {body_norm} ' if body_norm else '',
                'heading_padded': f' {heading_norm} ' if heading_norm else '',
                'body_tf': body_tf,
                'positions': positions,
                'heading_set': heading_set,
                'meta_set': meta_set,
                'all_set': all_set,
                'body_bigrams': set(zip(body_tokens, body_tokens[1:])) if len(body_tokens) >= 2 else set(),
            })

        pool_size = len(docs)
        avgdl = max(1.0, total_body_len / pool_size)
        idf = {
            term: math.log(1.0 + (pool_size - freq + 0.5) / (freq + 0.5))
            for term, freq in df.items()
        }
        total_idf = sum(idf.values()) or 1.0
        k1 = 1.2
        b = 0.75

        scores: list[float] = []
        for doc in docs:
            cand = doc['cand']
            body_len = len(doc['body_tokens'])
            body_tf = doc['body_tf']
            bm25 = 0.0
            matched_idf = 0.0
            heading_idf = 0.0
            meta_idf = 0.0
            for term in query_terms:
                w = idf[term]
                tf = body_tf.get(term, 0)
                if tf > 0:
                    denom = tf + k1 * (1.0 - b + b * (body_len / avgdl))
                    bm25 += w * ((tf * (k1 + 1.0)) / denom)
                if term in doc['all_set']:
                    matched_idf += w
                if term in doc['heading_set']:
                    heading_idf += w
                if term in doc['meta_set']:
                    meta_idf += w

            coverage = matched_idf / total_idf
            heading_ratio = heading_idf / total_idf
            meta_ratio = meta_idf / total_idf
            coverage_weight = 0.25 + 0.75 * coverage

            phrase_bonus = 0.0
            for phrase in quoted_phrases:
                bounded = f' {phrase} '
                if bounded in doc['body_padded']:
                    phrase_bonus += 2.2
                elif bounded in doc['heading_padded']:
                    phrase_bonus += 1.6
            if full_phrase and full_phrase not in quoted_phrases:
                bounded_full = f' {full_phrase} '
                if bounded_full in doc['body_padded']:
                    phrase_bonus += 1.5
                elif bounded_full in doc['heading_padded']:
                    phrase_bonus += 1.1
            elif len(raw_query_tokens) == 1 and len(raw_query_tokens[0]) >= 4:
                if f' {raw_query_tokens[0]} ' in doc['heading_padded']:
                    phrase_bonus += 0.9

            proximity_bonus = 0.0
            if query_bigrams:
                hits = sum(1 for bg in query_bigrams if bg in doc['body_bigrams'])
                proximity_bonus += 1.1 * (hits / len(query_bigrams))
            matched_positions = {t: pos for t, pos in doc['positions'].items() if pos}
            span = _min_span(matched_positions)
            if span is not None:
                tightness = len(matched_positions) / max(len(matched_positions), span)
                proximity_bonus += 1.2 * tightness

            # Rank-only fused prior (never raw scores): keeps strong conceptual semantic hits
            # ahead of single-term stray lexical noise while genuine phrase/multi-term evidence wins.
            rank_prior = (
                1.0 / (1.0 + 0.20 * (cand.fused_rank - 1))
                if (cand.fused_rank is not None and cand.fused_rank >= 1)
                else 0.0
            )

            lexical_evidence = (
                (bm25 * coverage_weight)
                + 1.6 * (coverage * coverage)
                + 0.75 * (heading_ratio * coverage_weight)
                + 0.35 * (meta_ratio * coverage_weight)
                + phrase_bonus
                + proximity_bonus
            )
            raw = rank_prior + lexical_evidence
            if _is_reference_heading(cand.heading, cand.text):
                raw = raw * 0.25 - 1.5
            scores.append(round(float(raw), 6))
        return scores


_CACHE_LOCK = threading.Lock()
_FASTEMBED_CACHE: dict[tuple[str, str | None, bool, int | None], Any] = {}
_CROSS_ENCODER_CACHE: dict[tuple[str, str | None, bool], Any] = {}


class FastEmbedCrossEncoderReranker:
    """Optional on-device ONNX cross-encoder via `fastembed.rerank.cross_encoder`.

    Requires optional extra `.[rerank]` (Python <3.15 while onnxruntime lacks
    Python 3.15 binary wheels). Runs strictly on-device; source passages never
    leave the local machine.
    """

    name: str = 'fastembed'
    local_only: bool = True

    def __init__(
        self,
        model: str | None = None,
        *,
        cache_dir: str | None = None,
        local_files_only: bool = True,
        threads: int | None = None,
    ) -> None:
        self.model = _validate_model_name(DEFAULT_FASTEMBED_MODEL if model is None else model)
        self.cache_dir = cache_dir
        self.local_files_only = bool(local_files_only)
        self.threads = threads

    def _encoder(self) -> Any:
        key = (self.model, self.cache_dir, self.local_files_only, self.threads)
        with _CACHE_LOCK:
            cached = _FASTEMBED_CACHE.get(key)
            if cached is not None:
                return cached
            try:
                from fastembed.rerank.cross_encoder import TextCrossEncoder
            except ImportError:
                raise ValueError(
                    'The "fastembed" local reranker requires optional dependency "fastembed" '
                    '(Python <3.15). Install with `pip install -e ".[rerank]"` or use the '
                    'built-in "lexical" reranker.'
                ) from None
            kwargs: dict[str, Any] = {
                'model_name': self.model,
                'local_files_only': self.local_files_only,
            }
            if self.cache_dir is not None:
                kwargs['cache_dir'] = self.cache_dir
            if self.threads is not None:
                kwargs['threads'] = self.threads
            try:
                encoder = TextCrossEncoder(**kwargs)
            except OSError as exc:
                raise ValueError(
                    f'Local reranker model "{self.model}" is not available locally for "fastembed". '
                    'Pre-cache the model locally or use the built-in "lexical" reranker.'
                ) from exc
            _FASTEMBED_CACHE[key] = encoder
            return encoder

    def score(self, query: str, candidates: Sequence[RerankCandidate]) -> list[float]:
        if not candidates:
            return []
        encoder = self._encoder()
        documents = [_candidate_document(cand) for cand in candidates]
        try:
            raw_scores = list(encoder.rerank(query, documents))
        except OSError as exc:
            raise ValueError(
                f'Local reranker model "{self.model}" is not available locally for "fastembed". '
                'Pre-cache the model locally or use the built-in "lexical" reranker.'
            ) from exc
        scores: list[float] = []
        for val in raw_scores:
            if not _is_finite_score(val):
                raise ValueError('Local reranker "fastembed" returned a non-finite score.')
            scores.append(float(val))
        return scores


class SentenceTransformersCrossEncoderReranker:
    """Optional on-device PyTorch CrossEncoder via `sentence-transformers`.

    Requires optional extra `.[rerank-cross-encoder]` (or `.[pilot]`). Uses
    Apple Silicon MPS when available, otherwise CPU, with `trust_remote_code=False`.
    """

    name: str = 'cross-encoder'
    local_only: bool = True

    def __init__(
        self,
        model: str | None = None,
        *,
        device: str | None = None,
        local_files_only: bool = True,
    ) -> None:
        self.model = _validate_model_name(DEFAULT_CROSS_ENCODER_MODEL if model is None else model)
        self.device = device
        self.local_files_only = bool(local_files_only)

    def _encoder(self) -> Any:
        key = (self.model, self.device, self.local_files_only)
        with _CACHE_LOCK:
            cached = _CROSS_ENCODER_CACHE.get(key)
            if cached is not None:
                return cached
            try:
                import torch
                from sentence_transformers import CrossEncoder
            except ImportError:
                raise ValueError(
                    'The "cross-encoder" local reranker requires optional dependency '
                    '"sentence-transformers". Install with `pip install -e ".[rerank-cross-encoder]"` '
                    'or use the built-in "lexical" reranker.'
                ) from None
            mps_backend = getattr(getattr(torch, 'backends', None), 'mps', None)
            has_mps = bool(
                mps_backend is not None
                and callable(getattr(mps_backend, 'is_available', None))
                and mps_backend.is_available()
            )
            resolved_device = self.device or ('mps' if has_mps else 'cpu')
            kwargs: dict[str, Any] = {
                'device': resolved_device,
                'trust_remote_code': False,
                'local_files_only': self.local_files_only,
            }
            try:
                encoder = CrossEncoder(self.model, **kwargs)
            except OSError as exc:
                raise ValueError(
                    f'Local reranker model "{self.model}" is not available locally for "cross-encoder". '
                    'Pre-cache the model locally or use the built-in "lexical" reranker.'
                ) from exc
            _CROSS_ENCODER_CACHE[key] = encoder
            return encoder

    def score(self, query: str, candidates: Sequence[RerankCandidate]) -> list[float]:
        if not candidates:
            return []
        encoder = self._encoder()
        pairs = [(query, _candidate_document(cand)) for cand in candidates]
        try:
            raw_scores = encoder.predict(pairs, show_progress_bar=False)
        except OSError as exc:
            raise ValueError(
                f'Local reranker model "{self.model}" is not available locally for "cross-encoder". '
                'Pre-cache the model locally or use the built-in "lexical" reranker.'
            ) from exc
        scores: list[float] = []
        for val in raw_scores:
            if not _is_finite_score(val):
                raise ValueError('Local reranker "cross-encoder" returned a non-finite score.')
            scores.append(float(val))
        return scores


@dataclass(frozen=True)
class RerankerSpec:
    """Registry entry describing one local reranker backend."""

    name: str
    description: str
    factory: Callable[..., LocalReranker]
    default_model: str
    optional_package: str | None = None
    local_only: bool = True


def _validate_reranker_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValueError('Reranker name must use lowercase letters, digits, hyphens, or underscores.')
    return name


def _validate_model_name(model: str) -> str:
    if not isinstance(model, str):
        raise ValueError('Invalid local reranker model identifier.')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in model):
        raise ValueError('Local reranker model identifier cannot contain control characters.')
    try:
        model.encode('utf-8', errors='strict')
    except UnicodeEncodeError:
        raise ValueError('Local reranker model identifier must contain valid UTF-8 text.') from None
    cleaned = model.strip()
    if not cleaned or len(cleaned) > MAX_MODEL_NAME_LENGTH or '\\' in cleaned:
        raise ValueError('Invalid local reranker model identifier.')
    if cleaned.startswith('/') or cleaned.endswith('/') or '//' in cleaned:
        raise ValueError('Local reranker model identifier must be a model name, not a filesystem path.')
    segments = cleaned.split('/')
    if not 1 <= len(segments) <= 2:
        raise ValueError('Local reranker model identifier must use "model" or "org/model" format.')
    for segment in segments:
        if segment in ('.', '..') or segment.startswith('.') or '..' in segment or not _MODEL_SEGMENT_RE.fullmatch(segment):
            raise ValueError('Local reranker model identifier contains invalid path or name characters.')
    return cleaned


_BUILTIN_RERANKERS: dict[str, RerankerSpec] = {
    'lexical': RerankerSpec(
        name='lexical',
        description='Built-in deterministic on-device BM25, phrase, proximity, and heading reranker (zero extra dependencies, offline).',
        factory=lambda model=None, **kw: LexicalLocalReranker(model=model),
        default_model='lexical-bm25-proximity-v1',
        optional_package=None,
        local_only=True,
    ),
    'fastembed': RerankerSpec(
        name='fastembed',
        description='Optional on-device ONNX cross-encoder reranker via fastembed (install `.[rerank]`, Python <3.15).',
        factory=lambda model=None, **kw: FastEmbedCrossEncoderReranker(model=model, **kw),
        default_model=DEFAULT_FASTEMBED_MODEL,
        optional_package='fastembed',
        local_only=True,
    ),
    'cross-encoder': RerankerSpec(
        name='cross-encoder',
        description='Optional on-device neural CrossEncoder via sentence-transformers (install `.[rerank-cross-encoder]`).',
        factory=lambda model=None, **kw: SentenceTransformersCrossEncoderReranker(model=model, **kw),
        default_model=DEFAULT_CROSS_ENCODER_MODEL,
        optional_package='sentence_transformers',
        local_only=True,
    ),
}
_REGISTERED_RERANKERS: dict[str, RerankerSpec] = dict(_BUILTIN_RERANKERS)


def register_reranker(
    name: str,
    factory: Callable[..., LocalReranker],
    *,
    description: str,
    default_model: str,
    optional_package: str | None = None,
    replace: bool = False,
) -> None:
    """Register a custom on-device reranker backend."""
    validated = _validate_reranker_name(name)
    if validated in _REGISTERED_RERANKERS and not replace:
        raise ValueError(f'Local reranker "{validated}" is already registered.')
    if not callable(factory):
        raise ValueError('Reranker factory must be callable.')
    _REGISTERED_RERANKERS[validated] = RerankerSpec(
        name=validated,
        description=_validate_utf8_text(description, 'Reranker description', reject_control=True, require_nonempty=True),
        factory=factory,
        default_model=_validate_model_name(default_model),
        optional_package=optional_package,
        local_only=True,
    )


def unregister_reranker(name: str) -> None:
    """Remove a non-builtin registered reranker backend."""
    if name in _BUILTIN_RERANKERS:
        raise ValueError(f'Built-in local reranker "{name}" cannot be unregistered.')
    _REGISTERED_RERANKERS.pop(name, None)


def _package_available(package_name: str | None) -> bool:
    if not package_name:
        return True
    try:
        return importlib.util.find_spec(package_name) is not None
    except (ImportError, ValueError):
        return False


def list_rerankers() -> list[dict[str, Any]]:
    """List registered local reranker backends and whether their optional dependency is installed."""
    return [
        {
            'name': spec.name,
            'description': spec.description,
            'default_model': spec.default_model,
            'local_only': spec.local_only,
            'available': _package_available(spec.optional_package),
            'optional_package': spec.optional_package,
        }
        for spec in _REGISTERED_RERANKERS.values()
    ]


def _validate_utf8_text(
    value: Any,
    label: str,
    *,
    reject_control: bool = False,
    require_nonempty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ValueError(f'{label} must be a string.')
    if require_nonempty and not value.strip():
        raise ValueError(f'{label} must be a non-empty string.')
    if reject_control and any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f'{label} cannot contain control characters.')
    try:
        value.encode('utf-8', errors='strict')
    except UnicodeEncodeError:
        raise ValueError(f'{label} must contain valid UTF-8 text.') from None
    return value


def get_reranker(
    reranker: str | LocalReranker | None = None,
    *,
    model: str | None = None,
    **kwargs: Any,
) -> LocalReranker:
    """Resolve a reranker backend by name or validate a supplied LocalReranker instance."""
    validated_model = _validate_model_name(model) if model is not None else None
    if reranker is not None and not isinstance(reranker, str):
        if not isinstance(reranker, LocalReranker):
            raise ValueError('Custom reranker must implement the LocalReranker protocol.')
        if getattr(reranker, 'local_only', False) is not True:
            raise ValueError('Rerankers must run strictly on-device (`local_only=True`).')
        _validate_utf8_text(getattr(reranker, 'name', None), 'Reranker name', reject_control=True, require_nonempty=True)
        _validate_utf8_text(getattr(reranker, 'model', None), 'Reranker model', reject_control=True, require_nonempty=True)
        return reranker
    backend_name = DEFAULT_RERANKER if reranker is None else reranker
    if not isinstance(backend_name, str) or backend_name not in _REGISTERED_RERANKERS:
        available = ', '.join(sorted(_REGISTERED_RERANKERS))
        raise ValueError(f'Unknown local reranker "{backend_name}". Available: {available}.')
    instance = _REGISTERED_RERANKERS[backend_name].factory(model=validated_model, **kwargs)
    if getattr(instance, 'local_only', False) is not True:
        raise ValueError('Rerankers must run strictly on-device (`local_only=True`).')
    _validate_utf8_text(getattr(instance, 'name', None), 'Reranker name', reject_control=True, require_nonempty=True)
    _validate_utf8_text(getattr(instance, 'model', None), 'Reranker model', reject_control=True, require_nonempty=True)
    return instance


def validate_rerank_query(query: Any) -> str:
    """Validate that a query string is safe for on-device reranking before retrieval runs."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError('Reranking requires a non-empty query string.')
    if any((ord(ch) < 32 and ch not in ('\n', '\r', '\t')) or ord(ch) == 127 for ch in query):
        raise ValueError('Reranking query cannot contain control characters.')
    return _validate_utf8_text(query, 'Reranking query')


def rerank_candidates(
    query: str,
    candidates: Sequence[RerankCandidate],
    *,
    reranker: str | LocalReranker | None = None,
    model: str | None = None,
    **kwargs: Any,
) -> RerankResult:
    """Rerank candidate passages locally, measuring and validating inference latency."""
    validate_rerank_query(query)
    items = list(candidates)
    if len(items) > MAX_RERANK_CANDIDATES:
        raise ValueError(f'Reranker candidate pool exceeds maximum of {MAX_RERANK_CANDIDATES}.')
    backend = get_reranker(reranker, model=model, **kwargs)
    if not items:
        return RerankResult(
            hits=(),
            backend=str(backend.name),
            model=str(backend.model),
            latency_ms=0.0,
            candidates_scored=0,
            local_only=True,
        )
    started = time.perf_counter()
    raw_scores = list(backend.score(query, items))
    elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
    if len(raw_scores) != len(items):
        raise ValueError(
            f'Local reranker "{backend.name}" returned {len(raw_scores)} scores for {len(items)} candidates.'
        )
    validated_scores: list[float] = []
    for raw in raw_scores:
        if not _is_finite_score(raw):
            raise ValueError(f'Local reranker "{backend.name}" returned a non-finite score.')
        validated_scores.append(float(raw))

    indexed = list(enumerate(validated_scores))
    # Stable deterministic tie-breaking preserves fused order when lexical scores tie.
    indexed.sort(key=lambda pair: (-pair[1], pair[0], items[pair[0]].passage_id))
    hits = tuple(
        RerankHit(
            passage_id=items[orig_idx].passage_id,
            score=round(score_val, 6),
            rank=new_rank,
        )
        for new_rank, (orig_idx, score_val) in enumerate(indexed, start=1)
    )
    return RerankResult(
        hits=hits,
        backend=str(backend.name),
        model=str(backend.model),
        latency_ms=round(elapsed_ms, 3),
        candidates_scored=len(items),
        local_only=True,
    )


def clear_reranker_cache() -> None:
    """Clear cached optional neural reranker instances (primarily for tests)."""
    with _CACHE_LOCK:
        _FASTEMBED_CACHE.clear()
        _CROSS_ENCODER_CACHE.clear()
