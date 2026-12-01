"""Private golden query set, candidate extraction, pilot baseline reference, and retrieval evaluation harness.

All golden-set queries, relevance judgments, and evaluation reports live inside
the library's private `.library/evaluation/` directory and never enter Git or
public fixtures. The frozen pilot under `.library/pilot/` is read-only.
Evaluation defaults to cached-only semantic queries so no paid API calls happen
unexpectedly.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import re
import time
from typing import Any, Callable

import numpy as np

from . import semantic as provider
from . import semantic_library
from .budget import track_requests
from .storage import atomic_json, digest, now, read_json, stable, uid, writer

SCHEMA_VERSION = 1
REPORT_SCHEMA_VERSION = 1
BASELINE_SCHEMA_VERSION = 1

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

_ID_RE = re.compile(r'[A-Za-z0-9_.:-]{1,160}')
_REPORT_ID_RE = re.compile(r'eval_[0-9a-f]{20}')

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


@dataclass(frozen=True)
class EngineSpec:
    """Registered retrieval engine adapter for evaluation comparisons."""

    name: str
    description: str
    runner: Callable[[Any, str, int, dict[str, Any]], RetrievalResponse]
    local_only: bool = True
    max_k: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _canonical_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()


def _normalize_query(text: str, *, preserve_spacing: bool = False) -> str:
    if not isinstance(text, str):
        raise ValueError('Query text must be a string.')
    cleaned = text if preserve_spacing else ' '.join(text.split())
    if not cleaned.strip() or len(cleaned) > MAX_QUERY_LENGTH:
        raise ValueError(f'Enter a query between 1 and {MAX_QUERY_LENGTH} characters.')
    return cleaned


def _query_key(text: str) -> str:
    return ' '.join(text.split()).casefold()


def _validate_identifier(value: str, label: str = 'identifier') -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f'Invalid {label}.')
    return value


def _is_real_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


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
    state = Path(lib.state)
    if state.is_symlink() or (state.exists() and not state.is_dir()):
        raise ValueError('Private library state must be an ordinary directory.')
    root = state / 'evaluation'
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise ValueError('Private evaluation storage must be an ordinary directory.')
    return root


def _ensure_ordinary_file(path: Path, label: str) -> Path:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f'{label} must be an ordinary file.')
    return path


def _golden_set_path(lib) -> Path:
    return _ensure_ordinary_file(_eval_root(lib) / 'golden-set.json', 'Golden query set')


def _baseline_path(lib) -> Path:
    return _ensure_ordinary_file(_eval_root(lib) / 'baseline-pilot.json', 'Pilot baseline reference')


def _reports_dir(lib) -> Path:
    folder = _eval_root(lib) / 'reports'
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise ValueError('Evaluation reports directory must be an ordinary directory.')
    return folder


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


def _normalize_candidate(raw: dict[str, Any]) -> dict[str, Any]:
    passage_id = _validate_identifier(str(raw.get('passage_id', '')), 'candidate passage ID')
    engines = raw.get('candidate_engines')
    if not isinstance(engines, list):
        engines = []
    return {
        'passage_id': passage_id,
        'work_id': str(raw.get('work_id') or ''),
        'section_id': str(raw.get('section_id') or ''),
        'title': str(raw.get('title') or '')[:500],
        'attribution': str(raw.get('attribution') or '')[:500],
        'heading': str(raw.get('heading') or '')[:500],
        'location': str(raw.get('location') or '')[:500],
        'excerpt': str(raw.get('excerpt') or '')[:900],
        'candidate_engines': list(dict.fromkeys(str(e) for e in engines if isinstance(e, str) and e)),
        'candidate_rank': int(raw['candidate_rank']) if _is_real_int(raw.get('candidate_rank')) and raw['candidate_rank'] > 0 else None,
    }


def _normalize_query_record(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError('Invalid golden-set query record.')
    qid = _validate_identifier(str(raw.get('id', '')), 'query ID')
    query = _normalize_query(str(raw.get('query', '')), preserve_spacing=True)
    qtype = str(raw.get('query_type', 'direct'))
    if qtype not in QUERY_TYPES:
        qtype = 'direct'
    status = str(raw.get('status', 'pending'))
    if status not in QUERY_STATUSES:
        status = 'pending'
    relevant = _dedupe_ids(raw.get('relevant_passage_ids') or [], 'relevant passage ID')
    not_relevant = [
        pid for pid in _dedupe_ids(raw.get('not_relevant_passage_ids') or [], 'not-relevant passage ID')
        if pid not in relevant
    ]
    candidates = []
    seen_candidates: set[str] = set()
    for item in raw.get('candidates') or []:
        if isinstance(item, dict) and item.get('passage_id'):
            normalized = _normalize_candidate(item)
            if normalized['passage_id'] not in seen_candidates:
                seen_candidates.add(normalized['passage_id'])
                candidates.append(normalized)
    relevant_sections = _dedupe_ids(raw.get('relevant_section_ids') or [], 'relevant section ID')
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
    relevant_works = _dedupe_ids(raw.get('relevant_work_ids') or [], 'relevant work ID')
    cached_engines = [
        str(e) for e in (raw.get('cached_embedding_engines') or [])
        if isinstance(e, str) and e.strip()
    ]
    notes = str(raw.get('notes') or '')[:MAX_NOTES_LENGTH]
    return {
        'id': qid,
        'query': query,
        'query_type': qtype,
        'status': status,
        'source': str(raw.get('source') or 'manual'),
        'source_detail': str(raw.get('source_detail') or '')[:500],
        'has_cached_embedding': bool(raw.get('has_cached_embedding', bool(cached_engines))),
        'cached_embedding_engines': list(dict.fromkeys(cached_engines)),
        'relevant_passage_ids': relevant,
        'explicit_relevant_section_ids': explicit_sections,
        'relevant_section_ids': relevant_sections,
        'relevant_work_ids': relevant_works,
        'not_relevant_passage_ids': not_relevant,
        'candidates': candidates,
        'notes': notes,
        'created_at': raw.get('created_at'),
        'updated_at': raw.get('updated_at'),
        'reviewed_at': raw.get('reviewed_at'),
    }


def load_golden_set(lib) -> dict[str, Any]:
    """Read the private golden set without creating files or mutating library state."""
    path = _golden_set_path(lib)
    if not path.exists():
        return _empty_golden_set()
    raw = read_json(path)
    if not isinstance(raw, dict) or not isinstance(raw.get('queries'), list):
        raise ValueError('The private golden query set file is malformed.')
    queries = [_normalize_query_record(item) for item in raw['queries']]
    version = raw.get('version', 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise ValueError('The private golden query set has an invalid version.')
    return {
        'schema_version': int(raw.get('schema_version', SCHEMA_VERSION)),
        'name': str(raw.get('name') or 'library-golden-set'),
        'description': str(raw.get('description') or 'Private retrieval evaluation questions and relevance judgments.'),
        'created_at': raw.get('created_at'),
        'updated_at': raw.get('updated_at'),
        'version': version,
        'query_types': list(QUERY_TYPES),
        'queries': queries,
    }


def _save_golden_set_locked(lib, data: dict[str, Any]) -> dict[str, Any]:
    stamp = now()
    data['schema_version'] = SCHEMA_VERSION
    data['query_types'] = list(QUERY_TYPES)
    if not data.get('created_at'):
        data['created_at'] = stamp
    data['updated_at'] = stamp
    data['version'] = int(data.get('version', 0)) + 1
    atomic_json(_golden_set_path(lib), data)
    return data


def _known_semantic_configs(lib) -> list[dict[str, Any]]:
    """Collect known semantic query-cache configs strictly read-only."""
    configs: dict[str, dict[str, Any]] = {}
    root = Path(lib.state) / 'semantic'
    if root.is_dir() and not root.is_symlink():
        candidates = [
            root / 'current.json',
            root / 'windowing-openai.json',
        ]
        snapshots = root / 'snapshots'
        if snapshots.is_dir() and not snapshots.is_symlink():
            candidates.extend(sorted(snapshots.glob('*.json')))
        generations = root / 'generations'
        if generations.is_dir() and not generations.is_symlink():
            candidates.extend(sorted(generations.glob('*/generation.json')))
        for path in candidates:
            if not path.is_file() or path.is_symlink():
                continue
            try:
                payload = read_json(path, {})
            except (OSError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            cfg = payload.get('config') if isinstance(payload.get('config'), dict) else payload
            if isinstance(cfg, dict) and cfg.get('engine') in ('local', 'openai') and cfg.get('model') and cfg.get('dimensions'):
                configs[_canonical_hash(cfg)] = cfg
    pilot = Path(lib.state) / 'pilot'
    if pilot.is_dir() and not pilot.is_symlink():
        for engine in ('local', 'openai'):
            info_path = pilot / engine / 'engine.json'
            if not info_path.is_file() or info_path.is_symlink():
                continue
            try:
                info = read_json(info_path, {})
            except (OSError, ValueError):
                continue
            if not isinstance(info, dict):
                continue
            keys = (
                'cache_version', 'engine', 'model', 'model_revision', 'dimensions',
                'normalization', 'metric', 'passage_prefix', 'query_prefix',
                'window_tokenizer', 'window_tokenizer_revision', 'window_max_tokens',
            )
            if all(k in info for k in keys):
                cfg = {k: info[k] for k in keys}
                configs[_canonical_hash(cfg)] = cfg
    return list(configs.values())


def find_cached_embedding_engines(lib, query: str, *, configs: list[dict[str, Any]] | None = None) -> list[str]:
    """Check read-only whether a query already has a cached semantic query vector on disk."""
    known = configs if configs is not None else _known_semantic_configs(lib)
    engines: set[str] = set()
    state = Path(lib.state)
    for cfg in known:
        engine = str(cfg.get('engine', ''))
        if not engine:
            continue
        config_hash = _canonical_hash(cfg)
        stem = _canonical_hash({'query': query, 'kind': 'query', 'config': cfg})
        filename = stem + '.npy'
        full_path = state / 'semantic' / 'queries' / config_hash / filename
        pilot_path = state / 'pilot' / engine / 'queries' / config_hash / filename
        if (full_path.is_file() and not full_path.is_symlink()) or (pilot_path.is_file() and not pilot_path.is_symlink()):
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
    queries_root = Path(lib.state) / 'semantic' / 'queries'
    if not queries_root.is_dir() or queries_root.is_symlink():
        return records, stats

    def scan_dir(folder: Path, config_hash: str) -> None:
        indexed_stems: set[str] = set()
        npy_stems: set[str] = set()
        for child in sorted(folder.iterdir()):
            if child.is_symlink() or not child.is_file():
                continue
            if child.suffix == '.npy':
                npy_stems.add(child.stem)
                stats['cached_vector_files'] += 1
            elif child.suffix == '.json':
                try:
                    item = read_json(child)
                except (OSError, ValueError):
                    continue
                if isinstance(item, dict) and isinstance(item.get('query'), str) and item['query'].strip():
                    indexed_stems.add(str(item.get('query_hash') or child.stem))
                    records.append({
                        'query': item['query'],
                        'query_type': item.get('query_type'),
                        'source': 'semantic_query_cache',
                        'source_detail': f'semantic/queries/{config_hash}',
                        'engine': item.get('engine'),
                        'cached_at': item.get('cached_at'),
                        'has_vector': (folder / f"{item.get('query_hash') or child.stem}.npy").is_file(),
                    })
                elif isinstance(item, list):
                    for entry in item:
                        if isinstance(entry, str) and entry.strip():
                            records.append({'query': entry, 'source': 'semantic_query_cache', 'source_detail': str(child.name)})
                        elif isinstance(entry, dict) and isinstance(entry.get('query'), str) and entry['query'].strip():
                            records.append({
                                'query': entry['query'],
                                'query_type': entry.get('query_type'),
                                'source': 'semantic_query_cache',
                                'source_detail': str(child.name),
                            })
            elif child.suffix == '.jsonl':
                try:
                    lines = child.read_text(encoding='utf-8').splitlines()
                except OSError:
                    continue
                for line in lines:
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(entry, dict) and isinstance(entry.get('query'), str) and entry['query'].strip():
                        if entry.get('query_hash'):
                            indexed_stems.add(str(entry['query_hash']))
                        records.append({
                            'query': entry['query'],
                            'query_type': entry.get('query_type'),
                            'source': 'semantic_query_cache',
                            'source_detail': f'semantic/queries/{config_hash}/{child.name}',
                            'engine': entry.get('engine'),
                        })
        stats['unindexed_cached_vectors'] += len(npy_stems - indexed_stems)

    # Scan top-level files and per-config subdirectories.
    scan_dir(queries_root, 'root')
    for child in sorted(queries_root.iterdir()):
        if child.is_dir() and not child.is_symlink():
            stats['config_dirs'] += 1
            scan_dir(child, child.name)
    stats['indexed_query_records'] = len(records)
    return records, stats


def _read_pilot_queries_readonly(lib) -> list[dict[str, Any]]:
    """Read `.library/pilot/queries.json` strictly read-only without modifying pilot state."""
    path = Path(lib.state) / 'pilot' / 'queries.json'
    if not path.is_file() or path.is_symlink():
        return []
    raw = read_json(path)
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get('query'), str) or not item['query'].strip():
            continue
        kind = str(item.get('kind') or 'direct')
        qtype = kind if kind in QUERY_TYPES else classify_query_type(item['query'])
        result.append({
            'query': item['query'],
            'query_type': qtype,
            'source': 'pilot',
            'source_detail': f"pilot:{item.get('id', 'unknown')}",
            'relevant_passage_ids': list(item.get('expected_passage_ids') or []),
            'relevant_section_ids': list(item.get('expected_section_ids') or []),
            'relevant_work_ids': [item['work_id']] if item.get('work_id') else [],
            'notes': 'Imported from frozen pilot queries for review; frozen pilot files remain untouched.',
        })
    return result


def _read_external_query_source(path: Path) -> list[dict[str, Any]]:
    """Load candidate queries from an explicit local JSON, JSONL, or plain-text file."""
    raw_path = Path(path).expanduser()
    if raw_path.is_symlink():
        raise ValueError(f'Candidate query source must be an ordinary file: {raw_path.name}')
    source_path = raw_path.resolve()
    if not source_path.is_file():
        raise ValueError(f'Candidate query source must be an ordinary file: {source_path.name}')
    if source_path.stat().st_size > MAX_SOURCE_FILE_BYTES:
        raise ValueError(f'Candidate query source exceeds {MAX_SOURCE_FILE_BYTES:,} bytes.')
    raw_text = source_path.read_text(encoding='utf-8')
    suffix = source_path.suffix.lower()
    records: list[dict[str, Any]] = []

    def add_entry(entry: Any) -> None:
        if isinstance(entry, str) and entry.strip():
            records.append({'query': entry, 'source': 'imported_file', 'source_detail': source_path.name})
        elif isinstance(entry, dict):
            text = entry.get('query') or entry.get('q') or entry.get('text')
            if isinstance(text, str) and text.strip():
                qtype = entry.get('query_type') or entry.get('kind')
                rel_p = entry.get('relevant_passage_ids') or entry.get('expected_passage_ids') or []
                rel_s = entry.get('relevant_section_ids') or entry.get('expected_section_ids') or []
                records.append({
                    'query': text,
                    'query_type': qtype if qtype in QUERY_TYPES else None,
                    'source': 'imported_file',
                    'source_detail': source_path.name,
                    'relevant_passage_ids': rel_p if isinstance(rel_p, list) else [],
                    'relevant_section_ids': rel_s if isinstance(rel_s, list) else [],
                    'notes': str(entry.get('notes') or ''),
                })

    if suffix == '.jsonl':
        for line in raw_text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                add_entry(json.loads(stripped))
            except json.JSONDecodeError:
                raise ValueError(f'Invalid JSONL line in candidate source {source_path.name}.') from None
    elif suffix == '.json':
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError:
            raise ValueError(f'Invalid JSON in candidate source {source_path.name}.') from None
        if isinstance(payload, dict) and isinstance(payload.get('queries'), list):
            items = payload['queries']
        elif isinstance(payload, list):
            items = payload
        else:
            raise ValueError('JSON candidate source must be a list of queries or an object with a "queries" list.')
        for item in items:
            add_entry(item)
    else:
        for line in raw_text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith('#'):
                continue
            add_entry(stripped)
    return records


def inspect_query_cache(lib) -> dict[str, Any]:
    """Read-only summary of cached queries and pilot files available inside `.library`."""
    _, stats = _iter_cached_query_records(lib)
    pilot_dir = Path(lib.state) / 'pilot'
    pilot_queries_path = pilot_dir / 'queries.json'
    pilot_eval_path = pilot_dir / 'evaluation.json'
    pilot_queries_count = 0
    if pilot_queries_path.is_file() and not pilot_queries_path.is_symlink():
        try:
            raw = read_json(pilot_queries_path)
            if isinstance(raw, list):
                pilot_queries_count = len(raw)
        except (OSError, ValueError):
            pilot_queries_count = 0
    return {
        **stats,
        'pilot_queries_available': pilot_queries_count > 0,
        'pilot_queries_count': pilot_queries_count,
        'pilot_baseline_available': pilot_eval_path.is_file() and not pilot_eval_path.is_symlink(),
    }


def _passage_metadata(lib, passage_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Resolve current index details for passage IDs without opening original books."""
    if not passage_ids or not lib._active():
        return {}
    result: dict[str, dict[str, Any]] = {}
    with lib._db() as db:
        for pid in passage_ids:
            row = db.execute(
                'SELECT p.id, p.work_id, p.section_id, p.text, p.heading, p.attribution, p.data, w.title '
                'FROM passages p JOIN works w ON w.id = p.work_id WHERE p.id = ?',
                (pid,),
            ).fetchone()
            if not row:
                continue
            data = json.loads(row['data'])
            text = row['text']
            result[pid] = {
                'passage_id': row['id'],
                'work_id': row['work_id'],
                'section_id': row['section_id'],
                'title': row['title'],
                'attribution': row['attribution'],
                'heading': row['heading'],
                'location': str(data.get('location', ''))[:500],
                'excerpt': text[:700] + ('…' if len(text) > 700 else ''),
            }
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
    exact_res = lib.search(query, engine='exact', limit=min(limit, 30), connections=min(limit, 10))
    exact_hits = [*exact_res.get('direct', []), *exact_res.get('connections', [])]
    for rank, hit in enumerate(exact_hits[:limit], start=1):
        pid = hit['id']
        if pid in pooled:
            continue
        pooled[pid] = {
            'passage_id': pid,
            'work_id': hit.get('work_id', ''),
            'section_id': hit.get('section_id', ''),
            'title': hit.get('title', ''),
            'attribution': hit.get('attribution', ''),
            'heading': hit.get('heading', ''),
            'location': hit.get('location', ''),
            'excerpt': hit.get('text', '')[:700],
            'candidate_engines': ['exact'],
            'candidate_rank': rank,
        }
    if include_semantic_cached:
        try:
            sem_hits = semantic_library.search(lib, query, limit=limit, cached_only=True)
        except (ValueError, RuntimeError, OSError):
            sem_hits = []
        missing_ids = [item['passage_id'] for item in sem_hits if item['passage_id'] not in pooled]
        meta_map = _passage_metadata(lib, missing_ids)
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
        if item.get('has_vector') and item.get('engine') and str(raw_query) == query_text and str(item['engine']) not in cached_engines:
            cached_engines = sorted({*cached_engines, str(item['engine'])})
        qtype = item.get('query_type')
        if qtype not in QUERY_TYPES:
            qtype = classify_query_type(query_text)
        candidate = {
            'query': query_text,
            'query_type': qtype,
            'source': str(item.get('source') or 'semantic_query_cache'),
            'source_detail': str(item.get('source_detail') or ''),
            'has_cached_embedding': bool(cached_engines),
            'cached_embedding_engines': cached_engines,
            'relevant_passage_ids': _dedupe_ids(item.get('relevant_passage_ids') or [], 'relevant passage ID'),
            'relevant_section_ids': _dedupe_ids(item.get('relevant_section_ids') or [], 'relevant section ID'),
            'relevant_work_ids': _dedupe_ids(item.get('relevant_work_ids') or [], 'relevant work ID'),
            'notes': str(item.get('notes') or '')[:MAX_NOTES_LENGTH],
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
            if not (prior['relevant_passage_ids'] or prior['relevant_section_ids']) and (
                candidate['relevant_passage_ids'] or candidate['relevant_section_ids']
            ):
                prior['relevant_passage_ids'] = candidate['relevant_passage_ids']
                prior['relevant_section_ids'] = candidate['relevant_section_ids']
                prior['relevant_work_ids'] = candidate['relevant_work_ids']
                prior['query_type'] = candidate['query_type']
            if prior['source'] != 'semantic_query_cache' and candidate['source'] == 'semantic_query_cache':
                prior['source'] = 'semantic_query_cache'
                prior['source_detail'] = candidate['source_detail']

    pool = list(deduped.values())
    if cached_only_candidates:
        pool = [item for item in pool if item['has_cached_embedding']]
    selected = _select_candidates(pool, limit=limit, seed=seed, balanced=balanced)

    root = _eval_root(lib)
    with writer(root):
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
        'cache_inspection': {**cache_stats, 'pilot_queries_available': bool(include_pilot or inspect_query_cache(lib)['pilot_queries_available'])},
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
    if not isinstance(notes, str) or len(notes) > MAX_NOTES_LENGTH:
        raise ValueError(f'Notes must be at most {MAX_NOTES_LENGTH:,} characters.')
    rel_passages = _dedupe_ids(relevant_passage_ids or [], 'relevant passage ID')
    rel_sections = _dedupe_ids(relevant_section_ids or [], 'relevant section ID')
    if resolved_type == 'no_support' and (rel_passages or rel_sections):
        raise ValueError('A no_support question cannot also have relevant passages or sections.')
    if status == 'approved' and resolved_type != 'no_support' and not (rel_passages or rel_sections):
        raise ValueError('Mark at least one relevant passage (or set query_type to no_support) before approving.')

    root = _eval_root(lib)
    with writer(root):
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
            *(meta_map[pid]['section_id'] for pid in rel_passages if pid in meta_map and meta_map[pid].get('section_id')),
        ]))
        derived_works = list(dict.fromkeys(
            meta_map[pid]['work_id'] for pid in rel_passages if pid in meta_map and meta_map[pid].get('work_id')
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
            'notes': notes.strip(),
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
    if notes is not None and (not isinstance(notes, str) or len(notes) > MAX_NOTES_LENGTH):
        raise ValueError(f'Notes must be at most {MAX_NOTES_LENGTH:,} characters.')

    root = _eval_root(lib)
    with writer(root):
        golden = load_golden_set(lib)
        if expected_version is not None and golden['version'] != expected_version:
            raise EvaluationConflictError('The golden query set changed in another session. Reload before saving.')
        index = next((i for i, q in enumerate(golden['queries']) if q['id'] == qid), None)
        if index is None:
            raise EvaluationNotFoundError('That evaluation question is not in the golden set.')
        current = dict(golden['queries'][index])

        next_type = query_type if query_type is not None else current['query_type']
        next_status = status if status is not None else current['status']
        next_notes = notes.strip() if notes is not None else current['notes']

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
                s for s in [*explicit_sections, *derived_sections] if _ID_RE.fullmatch(s)
            ))
            final_works = list(dict.fromkeys(
                w for w in derived_works if _ID_RE.fullmatch(w)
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
    root = _eval_root(lib)
    with writer(root):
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
    if not _is_real_int(seed):
        raise ValueError('Bootstrap seed must be an integer.')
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
    arr = np.asarray(values, dtype=np.float64)
    if not np.isfinite(arr).all():
        raise ValueError('Metric values must be finite numbers.')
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


def _latency_summary(latencies: list[float]) -> dict[str, float | None]:
    if not latencies:
        return {'mean': None, 'median': None, 'p95': None}
    arr = np.asarray(latencies, dtype=np.float64)
    return {
        'mean': round(float(arr.mean()), 3),
        'median': round(float(np.median(arr)), 3),
        'p95': round(float(np.percentile(arr, 95)), 3),
    }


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
    hit_at: dict[str, dict[str, Any]] = {}
    for k in ks:
        vals = [float(r['hits_at'][str(k)]) for r in evaluated]
        hit_at[str(k)] = bootstrap_ci(
            vals,
            resamples=resamples,
            confidence_level=confidence_level,
            seed=_derived_seed(seed, scope_key, f'hit@{k}'),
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
        'mrr': mrr,
        'section_hit_at': section_hit_at,
        'latency_ms': _latency_summary([float(r['latency_ms']) for r in evaluated if r.get('latency_ms') is not None]),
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
    if not ks or any(not _is_real_int(k) or k <= 0 or k > 200 for k in ks):
        raise ValueError('Top-k cutoffs must be integers between 1 and 200.')
    cleaned_ks = tuple(sorted({int(k) for k in ks}))
    if not _is_finite_number(confidence_level) or not 0.5 <= float(confidence_level) < 1.0:
        raise ValueError('Confidence level must be in [0.5, 1.0).')
    if not _is_real_int(resamples) or resamples < 0 or resamples > 50_000:
        raise ValueError('Bootstrap resamples must be between 0 and 50,000.')

    if source_path is not None:
        raw_path = Path(source_path).expanduser()
        if raw_path.is_symlink():
            raise ValueError('Frozen pilot evaluation report must be an ordinary file, not a symbolic link.')
    else:
        pilot_dir = Path(lib.state) / 'pilot'
        raw_path = pilot_dir / 'evaluation.json'
        if pilot_dir.is_symlink() or raw_path.is_symlink():
            raise ValueError('Frozen pilot evaluation report must be an ordinary file, not a symbolic link.')
    path = raw_path.resolve()
    if not path.is_file():
        raise ValueError(
            'Frozen pilot evaluation report was not found. '
            'Provide an existing pilot evaluation.json or leave baseline reference unset.'
        )
    if path.stat().st_size > MAX_SOURCE_FILE_BYTES:
        raise ValueError(f'Pilot evaluation file exceeds {MAX_SOURCE_FILE_BYTES:,} bytes.')
    raw = read_json(path)
    if not isinstance(raw, dict) or not isinstance(raw.get('metrics'), dict) or not raw['metrics']:
        raise ValueError('Pilot evaluation file is missing its metrics object.')

    manifest_path = raw_path.parent / 'manifest.json'
    manifest = {}
    if not manifest_path.is_symlink() and manifest_path.is_file():
        try:
            loaded = read_json(manifest_path, {})
            if isinstance(loaded, dict):
                manifest = loaded
        except (OSError, ValueError):
            manifest = {}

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
                kind = str(d.get('kind') or 'direct')
                qtype = kind if kind in QUERY_TYPES else 'direct'
                synth_rows.append({
                    'query_type': qtype,
                    'status': 'ok',
                    'hits_at': {str(k): 1.0 if (valid_rank is not None and valid_rank <= k) else 0.0 for k in cleaned_ks},
                    'reciprocal_rank': (1.0 / valid_rank) if (valid_rank is not None and valid_rank <= max_k) else 0.0,
                    'section_hits_at': None,
                    'latency_ms': float(d['latency_ms']) if _is_finite_number(d.get('latency_ms')) else None,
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
        engines[str(engine_name)] = {
            'label': _PILOT_ENGINE_LABELS.get(str(engine_name), str(engine_name)),
            'reported_metrics': {
                'mrr_at_10': _validated_pilot_float(reported.get('mrr_at_10'), f'{engine_name}.mrr_at_10'),
                'known_anchor_hit_at_5': _validated_pilot_float(reported.get('known_anchor_hit_at_5'), f'{engine_name}.known_anchor_hit_at_5'),
                'known_section_hit_at_5': _validated_pilot_float(reported.get('known_section_hit_at_5'), f'{engine_name}.known_section_hit_at_5'),
                'answerable_queries': _validated_pilot_int(reported.get('answerable_queries'), f'{engine_name}.answerable_queries'),
                'no_support_queries': _validated_pilot_int(reported.get('no_support_queries'), f'{engine_name}.no_support_queries'),
                'caption_queries': _validated_pilot_int(reported.get('caption_queries'), f'{engine_name}.caption_queries'),
                'caption_anchor_hit_at_5': _validated_pilot_float(reported.get('caption_anchor_hit_at_5'), f'{engine_name}.caption_anchor_hit_at_5'),
                'illustration_reachable_at_5': _validated_pilot_float(reported.get('illustration_reachable_at_5'), f'{engine_name}.illustration_reachable_at_5'),
                'query_latency_ms_median': _validated_pilot_float(reported.get('query_latency_ms_median'), f'{engine_name}.query_latency_ms_median'),
                'query_latency_ms_p95': _validated_pilot_float(reported.get('query_latency_ms_p95'), f'{engine_name}.query_latency_ms_p95'),
            },
            'derived_overall': derived_overall,
            'by_query_type': by_query_type,
        }
    if not engines:
        raise ValueError('Pilot evaluation file contains no valid engine metric objects.')

    baseline = {
        'schema_version': BASELINE_SCHEMA_VERSION,
        'source_kind': 'frozen_pilot',
        'frozen_pilot_untouched': True,
        'imported_at': now(),
        'source_sha256': digest(path),
        'frozen_manifest_sha256': raw.get('frozen_manifest_sha256'),
        'generation': raw.get('generation') or manifest.get('generation'),
        'evaluated_at': raw.get('evaluated_at'),
        'coverage_books': len(manifest.get('work_ids', [])) if isinstance(manifest.get('work_ids'), list) else 12,
        'query_count': manifest.get('query_count'),
        'limitations': raw.get('limitations') or manifest.get('judgment_policy') or '',
        'comparability_note': (
            'Historical reference imported read-only from the frozen 12-book pilot '
            '(22 answerable queries). Compare trends cautiously against full-library '
            'golden-set runs over different corpora or query sets.'
        ),
        'engines': engines,
    }
    if save:
        with writer(_eval_root(lib)):
            atomic_json(_baseline_path(lib), baseline)
    return baseline


def load_pilot_baseline(lib) -> dict[str, Any] | None:
    """Read the previously imported pilot baseline reference without mutating state."""
    path = _baseline_path(lib)
    if path.is_symlink() or not path.is_file():
        return None
    data = read_json(path)
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# Engine registry & retrieval evaluation harness
# ---------------------------------------------------------------------------

def _run_exact_engine(lib, query: str, top_k: int, options: dict[str, Any]) -> RetrievalResponse:
    limit = min(max(top_k, 12), 30)
    connections = min(max(top_k, 5), 10)
    result = lib.search(query, engine='exact', limit=limit, connections=connections)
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
            score=float(item['score']) if isinstance(item.get('score'), (int, float)) else None,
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
            score=float(item['score']) if isinstance(item.get('score'), (int, float)) else None,
            match_kind='connection',
        ))
    return RetrievalResponse(
        hits=hits[:top_k],
        direct_count=len(direct),
        warnings=tuple(str(w) for w in result.get('warnings', [])),
    )


def _run_semantic_engine(lib, query: str, top_k: int, options: dict[str, Any]) -> RetrievalResponse:
    allow_paid = bool(options.get('allow_paid', False))
    # Paid-access enforcement runs inside semantic_library._search under its
    # semantic_reader lock using the exact engine resolved there (no TOCTOU gap).
    raw = semantic_library.search(lib, query, limit=max(top_k, 10), allow_paid=allow_paid)
    hits: list[RetrievalHit] = []
    section_map = _passage_metadata(lib, [item['passage_id'] for item in raw[:top_k]])
    for item in raw[:top_k]:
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
    return RetrievalResponse(
        hits=hits,
        direct_count=len(hits),
        metadata={'semantic_engine': info.get('engine'), 'allow_paid': allow_paid},
    )


def _run_combined_engine(lib, query: str, top_k: int, options: dict[str, Any]) -> RetrievalResponse:
    allow_paid = bool(options.get('allow_paid', False))
    limit = min(max(top_k, 12), 30)
    connections = min(max(top_k, 5), 10)
    started = time.perf_counter()
    with semantic_library.paid_queries_allowed(allow_paid):
        result = lib.search(query, limit=limit, connections=connections)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    warnings = [str(w) for w in result.get('warnings', [])]
    # Combined evaluation must never silently score an exact-only fallback as a combined hit.
    for warning in warnings:
        lower = warning.lower()
        if 'semantic search unavailable' in lower:
            if 'cached-only' in lower:
                raise semantic_library.CachedQueryMissing(warning)
            raise RuntimeError(warning)
        if 'no full-library semantic engine is configured' in lower or 'exact-text search only' in lower:
            raise ValueError(warning)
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
    return RetrievalResponse(
        hits=hits[:top_k],
        direct_count=len(direct),
        latency_ms=elapsed_ms,
        warnings=tuple(warnings),
        metadata={'allow_paid': allow_paid},
    )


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
        description='Current Library.search combining exact and semantic retrieval (cached-only for OpenAI unless allow_paid=True).',
        runner=_run_combined_engine,
        local_only=False,
        max_k=30,
    ),
}
_REGISTERED_ENGINES: dict[str, EngineSpec] = dict(_BUILTIN_ENGINES)


def register_engine(spec: EngineSpec, *, replace: bool = False) -> None:
    """Register a named retrieval engine adapter for evaluation runs."""
    if not isinstance(spec, EngineSpec) or not _ID_RE.fullmatch(spec.name):
        raise ValueError('EngineSpec requires a valid engine name.')
    if spec.name in _REGISTERED_ENGINES and not replace:
        raise ValueError(f'Retrieval engine "{spec.name}" is already registered.')
    _REGISTERED_ENGINES[spec.name] = spec


def unregister_engine(name: str) -> None:
    """Remove a non-builtin registered engine adapter."""
    if name in _BUILTIN_ENGINES:
        raise ValueError(f'Built-in engine "{name}" cannot be unregistered.')
    _REGISTERED_ENGINES.pop(name, None)


def list_engines() -> list[dict[str, Any]]:
    """Return metadata for all currently registered evaluation engines."""
    return [
        {
            'name': spec.name,
            'description': spec.description,
            'local_only': spec.local_only,
            'max_k': spec.max_k,
            'metadata': dict(spec.metadata),
        }
        for spec in _REGISTERED_ENGINES.values()
    ]


def _coerce_response(raw: Any, top_k: int) -> RetrievalResponse:
    if isinstance(raw, RetrievalResponse):
        return raw
    if isinstance(raw, list):
        hits: list[RetrievalHit] = []
        for item in raw[:top_k]:
            if isinstance(item, RetrievalHit):
                hits.append(item)
            elif isinstance(item, str):
                hits.append(RetrievalHit(passage_id=item))
            elif isinstance(item, dict) and (item.get('passage_id') or item.get('id')):
                hits.append(RetrievalHit(
                    passage_id=str(item.get('passage_id') or item.get('id')),
                    work_id=item.get('work_id'),
                    section_id=item.get('section_id'),
                    score=float(item['score']) if isinstance(item.get('score'), (int, float)) else None,
                    match_kind=str(item.get('match_kind', 'direct')),
                ))
        return RetrievalResponse(hits=hits, direct_count=len(hits))
    raise ValueError('Engine runner must return a RetrievalResponse or a list of hits.')


def _resolve_engines(
    engines: list[str] | tuple[str, ...] | None,
    custom_engines: dict[str, EngineSpec | Callable[..., Any]] | None,
) -> list[EngineSpec]:
    pool: dict[str, EngineSpec] = dict(_REGISTERED_ENGINES)
    for name, entry in (custom_engines or {}).items():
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
) -> dict[str, Any]:
    """Run retrieval evaluation across registered engines and save the report privately."""
    if not ks or any(not _is_real_int(k) or k <= 0 or k > 200 for k in ks):
        raise ValueError('Top-k cutoffs must be integers between 1 and 200.')
    cleaned_ks = tuple(sorted({int(k) for k in ks}))
    if not _is_finite_number(confidence_level) or not 0.5 <= float(confidence_level) < 1.0:
        raise ValueError('Confidence level must be in [0.5, 1.0).')
    if not _is_real_int(resamples) or resamples < 0 or resamples > 50_000:
        raise ValueError('Bootstrap resamples must be between 0 and 50,000.')
    for status in statuses:
        if status not in QUERY_STATUSES:
            raise ValueError(f'Unknown query status filter "{status}".')
    if query_types is not None:
        for qtype in query_types:
            if qtype not in QUERY_TYPES:
                raise ValueError(f'Unknown query type filter "{qtype}".')

    loaded = golden_set if golden_set is not None else load_golden_set(lib)
    normalized_queries = [_normalize_query_record(q) for q in loaded.get('queries', [])]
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

    with track_requests() as paid_counter:
        for spec in specs:
            answerable_rows: list[dict[str, Any]] = []
            no_support_rows: list[dict[str, Any]] = []
            engine_metadata: dict[str, Any] = dict(spec.metadata)

            for q in selected:
                observe_generation()
                started = time.perf_counter()
                status_code = 'ok'
                error_msg = None
                response: RetrievalResponse | None = None
                try:
                    raw_response = spec.runner(lib, q['query'], max_k, {'allow_paid': allow_paid})
                    response = _coerce_response(raw_response, max_k)
                except semantic_library.CachedQueryMissing as exc:
                    status_code = 'uncached'
                    error_msg = str(exc)
                    if strict:
                        raise
                except Exception as exc:
                    status_code = 'error'
                    error_msg = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
                    if strict:
                        raise
                observe_generation()
                elapsed_ms = response.latency_ms if (response and response.latency_ms is not None) else (time.perf_counter() - started) * 1000.0
                if response and response.metadata:
                    engine_metadata.update(response.metadata)

                ranked_passages: list[str] = []
                ranked_sections: list[str | None] = []
                seen_p: set[str] = set()
                if response:
                    for hit in response.hits:
                        if hit.passage_id in seen_p:
                            continue
                        seen_p.add(hit.passage_id)
                        ranked_passages.append(hit.passage_id)
                        ranked_sections.append(hit.section_id or None)
                        if len(ranked_passages) >= max_k:
                            break

                gold_passages = set(q['relevant_passage_ids'])
                gold_sections = set(q['relevant_section_ids'])
                if q['query_type'] == 'no_support':
                    abstained = (
                        ((response.direct_count == 0) if (response and response.direct_count is not None) else (len(ranked_passages) == 0))
                        if status_code == 'ok'
                        else None
                    )
                    row = {
                        'engine': spec.name,
                        'query_id': q['id'],
                        'query_type': q['query_type'],
                        'status': status_code,
                        'error': error_msg,
                        'latency_ms': round(elapsed_ms, 3),
                        'direct_count': response.direct_count if (status_code == 'ok' and response) else 0,
                        'returned_count': len(ranked_passages) if status_code == 'ok' else 0,
                        'abstained': abstained,
                        'top_passage_ids': ranked_passages[:max_k] if status_code == 'ok' else [],
                    }
                    no_support_rows.append(row)
                    all_details.append(row)
                    continue

                if not gold_passages and not gold_sections:
                    status_code = 'error'
                    error_msg = 'Answerable query has no relevant passage or section judgments.'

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
                rr = (1.0 / first_rank) if (status_code == 'ok' and first_rank is not None and first_rank <= max_k) else 0.0
                row = {
                    'engine': spec.name,
                    'query_id': q['id'],
                    'query_type': q['query_type'],
                    'status': status_code,
                    'error': error_msg,
                    'latency_ms': round(elapsed_ms, 3),
                    'first_relevant_rank': first_rank,
                    'first_relevant_section_rank': first_section_rank,
                    'hits_at': hits_at,
                    'section_hits_at': section_hits_at,
                    'reciprocal_rank': round(rr, 6),
                    'direct_count': response.direct_count if response else 0,
                    'returned_count': len(ranked_passages),
                    'top_passage_ids': ranked_passages[:max_k],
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

            engine_reports[spec.name] = {
                'name': spec.name,
                'description': spec.description,
                'local_only': spec.local_only,
                'metadata': engine_metadata,
                'overall': overall,
                'by_query_type': by_type,
                'no_support': no_support_summary,
            }
            answerable_by_engine[spec.name] = {r['query_id']: r for r in answerable_rows}

    comparisons: list[dict[str, Any]] = []
    if len(specs) >= 2:
        ref_name = specs[0].name
        for candidate in specs[1:]:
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

    paid_requests_made = paid_counter['requests']
    if len(observed_generations) > 1:
        warnings.append(
            'Exact index generation changed during evaluation (observed: '
            + ', '.join(observed_generations)
            + '); results span multiple generations.'
        )
    exact_generation = observed_generations[0] if len(observed_generations) == 1 else None

    baseline_ref = load_pilot_baseline(lib) if include_baseline else None
    report_id = uid('eval')
    report = {
        'schema_version': REPORT_SCHEMA_VERSION,
        'report_id': report_id,
        'created_at': now(),
        'exact_generation': exact_generation,
        'observed_exact_generations': observed_generations,
        'golden_set_version': loaded.get('version', 0),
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
            'allow_paid': allow_paid,
        },
        'paid_requests_made': paid_requests_made,
        'warnings': warnings,
        'engines': engine_reports,
        'comparisons': comparisons,
        'baseline_reference': baseline_ref,
        'details': all_details,
    }
    if save:
        root = _eval_root(lib)
        reports_folder = _reports_dir(lib)
        with writer(root):
            reports_folder.mkdir(parents=True, exist_ok=True)
            report_path = reports_folder / f'{report_id}.json'
            atomic_json(report_path, report)
            atomic_json(_latest_report_path(lib), report)
        report['report_path'] = str(report_path)
    return report


def list_reports(lib, *, limit: int = 25) -> list[dict[str, Any]]:
    """List saved private evaluation reports newest-first (read-only)."""
    folder = _reports_dir(lib)
    if not folder.exists():
        return []
    limit = max(1, min(int(limit), 200))
    summaries: list[dict[str, Any]] = []
    for path in sorted(folder.glob('eval_*.json'), reverse=True):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            data = read_json(path)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data.get('report_id'):
            continue
        summaries.append({
            'report_id': data['report_id'],
            'created_at': data.get('created_at'),
            'query_count': data.get('query_count', 0),
            'answerable_query_count': data.get('answerable_query_count', 0),
            'engines': data.get('config', {}).get('engines', []),
            'paid_requests_made': data.get('paid_requests_made', 0),
        })
    summaries.sort(key=lambda item: str(item.get('created_at') or ''), reverse=True)
    return summaries[:limit]


def load_report(lib, report_id: str | None = None) -> dict[str, Any] | None:
    """Load the latest private evaluation report or one specific report by ID (read-only)."""
    if report_id is None:
        path = _latest_report_path(lib)
        if path.is_symlink() or not path.is_file():
            return None
        data = read_json(path)
        return data if isinstance(data, dict) else None
    if not isinstance(report_id, str) or not _REPORT_ID_RE.fullmatch(report_id):
        raise ValueError('Invalid evaluation report ID.')
    folder = _reports_dir(lib)
    raw_target = folder / f'{report_id}.json'
    if raw_target.is_symlink() or not raw_target.is_file():
        raise EvaluationNotFoundError('That evaluation report was not found.')
    target = raw_target.resolve()
    if folder.resolve() not in target.parents or not target.is_file():
        raise EvaluationNotFoundError('That evaluation report was not found.')
    data = read_json(target)
    if not isinstance(data, dict):
        raise ValueError('Evaluation report file is malformed.')
    return data


def evaluation_status(lib) -> dict[str, Any]:
    """Read-only summary of golden-set readiness, cache coverage, pilot baseline, and latest report."""
    golden = load_golden_set(lib)
    queries = golden['queries']
    baseline = load_pilot_baseline(lib)
    latest = load_report(lib)
    cache_info = inspect_query_cache(lib)
    return {
        'golden_set_exists': _golden_set_path(lib).exists(),
        'version': golden['version'],
        'total_queries': len(queries),
        'status_counts': _status_counts(queries),
        'query_type_counts': _query_type_counts(queries),
        'cached_embedding_queries': sum(1 for q in queries if q['has_cached_embedding']),
        'cache': cache_info,
        'baseline_imported': baseline is not None,
        'baseline_reference': baseline,
        'latest_report_summary': (
            {
                'report_id': latest['report_id'],
                'created_at': latest.get('created_at'),
                'query_count': latest.get('query_count'),
                'engines': latest.get('config', {}).get('engines', []),
                'paid_requests_made': latest.get('paid_requests_made', 0),
            }
            if latest
            else None
        ),
        'registered_engines': list_engines(),
    }
