"""Per-book sharded exact index with shared rollback generations and ADR 0009 retention.

Each book's indexed tables (works, sections, normalized blocks and lookup tables,
passages, FTS5 index, facets, outline nodes, reading units, and unit blocks) live
in an immutable per-book SQLite shard under ``.library/generations/shards/``.
Each published exact generation under ``.library/generations/<gen_id>/`` holds a
lightweight ``generation.json`` manifest referencing the shards for that snapshot.

Unchanged books reuse their existing immutable shards across syncs, so adding,
changing, or removing a book rewrites only affected books and the retained
rollback copy shares unchanged shards without duplicating them. Pre-sharded
single-database generations remain readable until replaced by a normal sync.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator, Mapping, Sequence
import datetime as dt
import fcntl
import hashlib
import heapq
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
from typing import Any
import unicodedata
from urllib.parse import parse_qs, quote, urlsplit

from .storage import (
    ClosingConnection,
    atomic_json,
    connect,
    now,
    open_sqlite,
    read_json,
    stable,
    uid,
    writer,
)

GENERATION_FORMAT = 'sharded_v1'
MANIFEST_VERSION = 1
GENERATION_RE = re.compile(r'gen_[0-9a-f]{20}')
SHARD_RE = re.compile(r'shard_[0-9a-f]{20}')
SHA256_RE = re.compile(r'[0-9a-f]{64}')
MAX_OPEN_SHARDS = 16
_ROUTING_CACHE_MAX = 4096

# Per-book shards hold a single work each, so WITHOUT ROWID on compact
# primary-key tables, single-work ordinal indexes, and 2 KiB pages keep shard
# overhead tiny while preserving exact relational and FTS5 semantics.
SHARD_SCHEMA = '''
PRAGMA page_size=2048;
PRAGMA journal_mode=DELETE;
PRAGMA synchronous=FULL;
CREATE TABLE works(id TEXT PRIMARY KEY,title TEXT,author TEXT,data TEXT) WITHOUT ROWID;
CREATE TABLE sections(id TEXT PRIMARY KEY,work_id TEXT,title TEXT,ordinal INTEGER,data TEXT) WITHOUT ROWID;
CREATE TABLE blocks(id TEXT PRIMARY KEY,work_id TEXT,section_id TEXT,ordinal INTEGER,file_id TEXT,text TEXT,data TEXT);
CREATE INDEX blocks_ordinal ON blocks(ordinal);
CREATE INDEX blocks_section ON blocks(section_id,ordinal);
CREATE TABLE block_files(file_id TEXT PRIMARY KEY,work_id TEXT,path TEXT,warnings TEXT) WITHOUT ROWID;
CREATE TABLE block_sections(section_id TEXT PRIMARY KEY,work_id TEXT,attribution TEXT,heading_path_id INTEGER,member_id INTEGER,text_type TEXT,default_flags INTEGER) WITHOUT ROWID;
CREATE TABLE block_heading_paths(work_id TEXT,path_id INTEGER,headings TEXT,PRIMARY KEY(work_id,path_id)) WITHOUT ROWID;
CREATE TABLE block_members(work_id TEXT,member_id INTEGER,member TEXT,PRIMARY KEY(work_id,member_id)) WITHOUT ROWID;
CREATE TABLE passages(id TEXT PRIMARY KEY,work_id TEXT,section_id TEXT,ordinal INTEGER,first_ordinal INTEGER,last_ordinal INTEGER,text TEXT,heading TEXT,attribution TEXT,boilerplate INTEGER,data TEXT);
CREATE INDEX passages_ordinal ON passages(ordinal);
CREATE INDEX passages_section ON passages(section_id,ordinal);
CREATE VIRTUAL TABLE passage_fts USING fts5(text,heading,attribution,content='passages',content_rowid='rowid',tokenize='unicode61 remove_diacritics 2');
CREATE TABLE facets(target_id TEXT,work_id TEXT,facet TEXT,value TEXT,origin TEXT,status TEXT,evidence TEXT);
CREATE INDEX facets_lookup ON facets(facet,value);
CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT) WITHOUT ROWID;
CREATE TABLE outline_nodes(id TEXT PRIMARY KEY,work_id TEXT,parent_id TEXT,ordinal INTEGER,depth INTEGER,title TEXT,unit_id TEXT,data TEXT) WITHOUT ROWID;
CREATE TABLE reading_units(id TEXT PRIMARY KEY,work_id TEXT,node_id TEXT,title TEXT,ordinal INTEGER,data TEXT) WITHOUT ROWID;
CREATE TABLE unit_blocks(unit_id TEXT,block_id TEXT,ordinal INTEGER,role TEXT,PRIMARY KEY(unit_id,block_id)) WITHOUT ROWID;
CREATE INDEX unit_blocks_block ON unit_blocks(block_id);
CREATE TABLE scripture_refs(id TEXT PRIMARY KEY,work_id TEXT NOT NULL,section_id TEXT NOT NULL,block_id TEXT NOT NULL,ordinal INTEGER NOT NULL,source_kind TEXT NOT NULL,resolution_kind TEXT NOT NULL DEFAULT 'explicit',raw_text TEXT NOT NULL,normalized_ref TEXT NOT NULL,book_code TEXT NOT NULL,start_chapter INTEGER NOT NULL,start_verse INTEGER,end_chapter INTEGER NOT NULL,end_verse INTEGER,start_key INTEGER NOT NULL,end_key INTEGER NOT NULL,open_ended INTEGER NOT NULL DEFAULT 0,locator_json TEXT NOT NULL,inferred_from_ref TEXT,inferred_from_block_id TEXT,inferred_from_heading TEXT,inferred_chain_block_ids TEXT) WITHOUT ROWID;
CREATE INDEX scripture_refs_range ON scripture_refs(book_code,start_key,end_key);
CREATE INDEX scripture_refs_block ON scripture_refs(block_id);
'''

_EXACT_TABLES = (
    'works',
    'sections',
    'blocks',
    'block_files',
    'block_sections',
    'block_heading_paths',
    'block_members',
    'passages',
    'facets',
    'outline_nodes',
    'reading_units',
    'unit_blocks',
    'scripture_refs',
)
_KNOWN_GEN_DIRS = frozenset({'shards', 'operations'})
_KNOWN_GEN_FILES = frozenset({'.DS_Store', 'readers.lock'})
_TRANSIENT_WORK_KEYS = frozenset({'files', 'available', 'contributor_detection', 'structure'})
_INDEXED_FILE_INPUT_KEYS = (
    'id',
    'work_id',
    'edition_id',
    'path',
    'previous_paths',
    'versions',
    'sequence',
    'catalog_metadata',
    'acquisition_id',
    'available',
    'state',
    'sha256',
    'size',
    'mtime_ns',
    'extract_version',
    'cache',
    'error',
)

_ROUTING_LOCK = threading.RLock()
_ROUTING_CACHE: OrderedDict[tuple[str, str, str, str], str] = OrderedDict()

_WORK_ID_CONJUNCT_RE = re.compile(r'^(?:[a-z_][a-z0-9_]*\.)?work_id\s*=\s*\?$', re.I)
_ID_CONJUNCT_RE = re.compile(r'^(?:([a-z_][a-z0-9_]*)\.)?id\s*=\s*\?$', re.I)
_SECTION_ID_CONJUNCT_RE = re.compile(r'^(?:[a-z_][a-z0-9_]*\.)?section_id\s*=\s*\?$', re.I)
_UNIT_ID_CONJUNCT_RE = re.compile(r'^(?:[a-z_][a-z0-9_]*\.)?unit_id\s*=\s*\?$', re.I)
_FILE_ID_CONJUNCT_RE = re.compile(r'^(?:[a-z_][a-z0-9_]*\.)?file_id\s*=\s*\?$', re.I)
_BLOCK_ID_CONJUNCT_RE = re.compile(r'^(?:[a-z_][a-z0-9_]*\.)?block_id\s*=\s*\?$', re.I)
_TABLE_REF_RE = re.compile(
    r'\b(?:from|join)\s+([a-z_][a-z0-9_]*)(?:\s+(?:as\s+)?([a-z_][a-z0-9_]*))?',
    re.I,
)
_SQL_KEYWORDS = frozenset({
    'where', 'join', 'inner', 'left', 'right', 'outer', 'cross', 'on',
    'group', 'order', 'limit', 'having', 'union', 'set', 'values',
})
_SINGLE_AGG_RE = re.compile(
    r'^select\s+(count|sum)\s*\(([^()]+|\([^()]*\))+\)\s*(?:as\s+[a-z_][a-z0-9_]*)?\s+from\b',
    re.I,
)
_AGG_FUNC_RE = re.compile(r'\b(?:count|sum|avg|min|max|total|group_concat)\s*\(', re.I)
_WINDOW_RE = re.compile(r'\bover\s*\(', re.I)
_SUBQUERY_RE = re.compile(r'\(\s*select\b', re.I)
_COMPLEX_CLAUSE_RE = re.compile(r'\b(?:group\s+by|order\s+by|limit|having|union|except|intersect)\b', re.I)
_COMPOUND_KEYWORDS = ('union', 'except', 'intersect')


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _plain(path: Path, *, directory: bool = False) -> bool:
    return not path.is_symlink() and (path.is_dir() if directory else path.is_file())


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _timestamp(value: Any) -> dt.datetime:
    if not isinstance(value, str):
        raise ValueError('Exact generation timestamp must be an ISO-8601 string.')
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError('Exact generation timestamp needs a timezone.')
    return parsed


def generations_root(lib) -> Path:
    return lib.state / 'generations'


def shards_dir(lib) -> Path:
    return generations_root(lib) / 'shards'


def operations_dir(lib) -> Path:
    return generations_root(lib) / 'operations'


def is_sharded_active(active: Mapping[str, Any] | None) -> bool:
    return isinstance(active, Mapping) and (
        active.get('format') == GENERATION_FORMAT or 'manifest' in active
    )


def _record(path: Path) -> dict[str, Any]:
    if not _plain(path):
        raise ValueError(f'Expected an ordinary JSON file: {path.name}')
    value = read_json(path, None)
    if not isinstance(value, dict):
        raise ValueError(f'Invalid exact generation metadata in {path.name}.')
    return value


def _validate_work_entry(work_id: Any, entry: Any) -> dict[str, Any]:
    if not isinstance(work_id, str) or not work_id or not isinstance(entry, dict):
        raise ValueError('Invalid work entry in exact generation manifest.')
    shard_id = entry.get('shard_id')
    if not isinstance(shard_id, str) or not SHARD_RE.fullmatch(shard_id):
        raise ValueError('Invalid shard identity in exact generation manifest.')
    if entry.get('shard_file') != f'shards/{shard_id}.sqlite3':
        raise ValueError('Invalid shard file binding in exact generation manifest.')
    work_sig = entry.get('work_signature')
    if not isinstance(work_sig, str) or not SHA256_RE.fullmatch(work_sig):
        raise ValueError('Invalid work signature in exact generation manifest.')
    struct_sig = entry.get('structure_signature')
    if struct_sig is not None and (not isinstance(struct_sig, str) or not SHA256_RE.fullmatch(struct_sig)):
        raise ValueError('Invalid structure signature in exact generation manifest.')
    for key in ('passages', 'nonboilerplate_passages', 'sections', 'fts_total_tokens'):
        val = entry.get(key)
        if not _is_strict_int(val) or val < 0:
            raise ValueError(f'Invalid integer field {key!r} in exact generation manifest.')
    if not isinstance(entry.get('title'), str) or not isinstance(entry.get('author'), str):
        raise ValueError('Invalid work title or author in exact generation manifest.')
    if type(entry.get('available')) is not bool:
        raise ValueError('Invalid work availability flag in exact generation manifest.')
    if 'has_facets' in entry and type(entry['has_facets']) is not bool:
        raise ValueError('Invalid work facet flag in exact generation manifest.')
    if 'shard_bytes' in entry and (not _is_strict_int(entry['shard_bytes']) or entry['shard_bytes'] < 0):
        raise ValueError('Invalid shard byte count in exact generation manifest.')
    if 'shard_mtime_ns' in entry and (not _is_strict_int(entry['shard_mtime_ns']) or entry['shard_mtime_ns'] < 0):
        raise ValueError('Invalid shard mtime in exact generation manifest.')
    return entry


def validate_manifest(info: Any, expected_gen: str | None = None) -> dict[str, Any]:
    """Validate every required field and invariant on a sharded generation manifest."""
    if not isinstance(info, dict):
        raise ValueError('Exact generation manifest must be a JSON object.')
    if info.get('version') != MANIFEST_VERSION or info.get('format') != GENERATION_FORMAT:
        raise ValueError('Unsupported exact generation manifest version or format.')
    gen = info.get('generation')
    if not isinstance(gen, str) or not GENERATION_RE.fullmatch(gen):
        raise ValueError('Invalid generation identity in exact generation manifest.')
    if expected_gen is not None and gen != expected_gen:
        raise ValueError('Exact generation directory does not match its manifest identity.')
    prev = info.get('previous_generation')
    if prev is not None and (not isinstance(prev, str) or not GENERATION_RE.fullmatch(prev)):
        raise ValueError('Invalid previous generation identity in exact generation manifest.')
    _timestamp(info.get('built_at'))
    totals = info.get('totals')
    if not isinstance(totals, dict):
        raise ValueError('Missing totals in exact generation manifest.')
    for key in ('works', 'passages', 'nonboilerplate_passages', 'sections', 'fts_total_tokens'):
        val = totals.get(key)
        if not _is_strict_int(val) or val < 0:
            raise ValueError(f'Invalid total {key!r} in exact generation manifest.')
    works = info.get('works')
    if not isinstance(works, dict):
        raise ValueError('Missing works mapping in exact generation manifest.')
    seen_shards: set[str] = set()
    for work_id, entry in works.items():
        validated = _validate_work_entry(work_id, entry)
        sid = validated['shard_id']
        if sid in seen_shards:
            raise ValueError(f'Duplicate shard identity {sid!r} in exact generation manifest.')
        seen_shards.add(sid)
    work_order = info.get('work_order')
    if work_order is not None:
        if (
            not isinstance(work_order, list)
            or not all(isinstance(wid, str) for wid in work_order)
            or len(work_order) != len(works)
            or set(work_order) != set(works)
        ):
            raise ValueError('Invalid work_order in exact generation manifest.')
    if totals['works'] != len(works):
        raise ValueError('Work count total does not match manifest entries.')
    return info


def load_manifest(lib, generation_id: str) -> dict[str, Any]:
    if not isinstance(generation_id, str) or not GENERATION_RE.fullmatch(generation_id):
        raise ValueError('Invalid exact generation identity.')
    folder = generations_root(lib) / generation_id
    if not _plain(folder, directory=True):
        raise ValueError(f'Exact generation directory is missing: {generation_id}')
    manifest_path = folder / 'generation.json'
    return validate_manifest(_record(manifest_path), expected_gen=generation_id)


def load_active_manifest(lib, active: Mapping[str, Any] | None = None) -> dict[str, Any]:
    current = lib._active() if active is None else active
    if not is_sharded_active(current):
        raise ValueError('Active exact generation is not sharded.')
    gen = current.get('generation')
    manifest_rel = current.get('manifest')
    if not isinstance(gen, str) or not GENERATION_RE.fullmatch(gen) or manifest_rel != f'{gen}/generation.json':
        raise ValueError('Active exact generation manifest pointer is inconsistent.')
    return load_manifest(lib, gen)


def work_shard_path(lib, work_id: str) -> Path:
    """Return the SQLite database path holding ``work_id`` in the active generation."""
    active = lib._active()
    if not active:
        raise ValueError('No index yet. Run library sync.')
    if not is_sharded_active(active):
        return generations_root(lib) / active['database']
    manifest = load_active_manifest(lib, active)
    entry = manifest['works'].get(work_id)
    if entry is None:
        raise ValueError(f'Unknown book in exact generation: {work_id}')
    return generations_root(lib) / entry['shard_file']


# ---------------------------------------------------------------------------
# ADR 0009 ownership journals for exact generations and shards
# ---------------------------------------------------------------------------

def _operation_path(gen_root: Path, kind: str, identity: str) -> Path:
    return gen_root / 'operations' / f'{kind}-{identity}.json'


def begin_operation(gen_root: Path, kind: str, identity: str, *, action: str = 'build') -> dict[str, Any]:
    """Record ownership before creating temporary files or deleting obsolete ones."""
    pattern = GENERATION_RE if kind == 'generation' else SHARD_RE if kind == 'shard' else None
    if pattern is None or not isinstance(identity, str) or not pattern.fullmatch(identity) or action not in {'build', 'delete'}:
        raise ValueError('Invalid exact operation identity.')
    folder = gen_root / 'operations'
    if folder.exists() and not _plain(folder, directory=True):
        raise ValueError('Exact operations require an ordinary directory.')
    path = _operation_path(gen_root, kind, identity)
    if path.is_symlink():
        raise ValueError('Exact operation journal must not be a symlink.')
    operation = {'version': 1, 'kind': kind, 'identity': identity, 'action': action}
    atomic_json(path, operation)
    return operation


def finish_operation(gen_root: Path, kind: str, identity: str) -> None:
    _operation_path(gen_root, kind, identity).unlink(missing_ok=True)


def _operations(gen_root: Path) -> tuple[dict[tuple[str, str], dict[str, Any]], list[str]]:
    folder = gen_root / 'operations'
    if not folder.exists() and not folder.is_symlink():
        return {}, []
    if not _plain(folder, directory=True):
        raise ValueError('Exact operations require an ordinary directory.')
    operations: dict[tuple[str, str], dict[str, Any]] = {}
    skipped: list[str] = []
    for path in sorted(folder.iterdir()):
        if path.name == '.DS_Store' and _plain(path):
            continue
        try:
            info = _record(path)
            kind, identity = info['kind'], info['identity']
            pattern = GENERATION_RE if kind == 'generation' else SHARD_RE if kind == 'shard' else None
            if (
                info.get('version') != 1
                or pattern is None
                or not isinstance(identity, str)
                or not pattern.fullmatch(identity)
                or info.get('action') not in {'build', 'delete'}
                or path != _operation_path(gen_root, kind, identity)
            ):
                raise ValueError('Invalid exact operation journal.')
            operations[(kind, identity)] = info
        except (ValueError, KeyError, TypeError, OSError):
            skipped.append(str(path))
    return operations, skipped


def _shard_files(gen_root: Path, shard_id: str) -> list[Path]:
    folder = gen_root / 'shards'
    return [
        folder / f'{shard_id}{suffix}'
        for suffix in ('.pending.sqlite3-journal', '.pending.sqlite3', '.sqlite3-journal', '.sqlite3')
    ]


def _remove_generation_dir(folder: Path) -> bool:
    if not folder.exists():
        return False
    for child in list(folder.iterdir()):
        if not _plain(child):
            raise ValueError(f'Refusing to remove non-ordinary generation entry: {child}')
        child.unlink()
    folder.rmdir()
    return True


def _cleanup_failed_build(gen_root: Path, gen_id: str, new_shards: Sequence[str]) -> None:
    """Clean up only uncommitted artifacts from an interrupted build."""
    folder = gen_root / gen_id
    if folder.exists() and _plain(folder, directory=True):
        for child in list(folder.iterdir()):
            if _plain(child):
                child.unlink(missing_ok=True)
        try:
            folder.rmdir()
        except OSError:
            pass
    for shard_id in new_shards:
        for path in _shard_files(gen_root, shard_id):
            if path.exists() and _plain(path):
                path.unlink(missing_ok=True)
        finish_operation(gen_root, 'shard', shard_id)
    finish_operation(gen_root, 'generation', gen_id)


# ---------------------------------------------------------------------------
# Per-work signature, shard creation, and FTS5 token helpers
# ---------------------------------------------------------------------------

def decode_docsize_tokens(blob: bytes | memoryview) -> int:
    """Decode SQLite FTS5 ``_docsize.sz`` big-endian varints and return total tokens."""
    data = bytes(blob)
    total = 0
    idx = 0
    length = len(data)
    while idx < length:
        value = 0
        for step in range(9):
            if idx >= length:
                raise ValueError('Truncated FTS5 docsize varint.')
            byte = data[idx]
            idx += 1
            if step < 8:
                value = (value << 7) | (byte & 0x7F)
                if not (byte & 0x80):
                    break
            else:
                value = (value << 8) | byte
        total += value
    return total


def _file_cache_stamp(state: Path, file_record: Mapping[str, Any]) -> list[int] | None:
    if not file_record.get('available') or file_record.get('state') != 'ready' or not file_record.get('cache'):
        return None
    cache = state / 'extractions' / str(file_record['cache'])
    try:
        info = cache.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return [info.st_size, info.st_mtime_ns]


def compute_work_signature(
    work_id: str,
    effective_work: Mapping[str, Any],
    files: Sequence[Mapping[str, Any]],
    work_edits: Sequence[tuple[str, str, Mapping[str, Any]]],
    state: Path,
    *,
    index_version: str,
    extract_version: str,
    structure_version: str,
    block_format: str,
    scripture_index_version: str | None = None,
) -> str:
    """Compute a deterministic hash covering every input to one work's exact shard."""
    from .scripture_refs import SCRIPTURE_INDEX_VERSION

    resolved_scripture_version = (
        SCRIPTURE_INDEX_VERSION if scripture_index_version is None else scripture_index_version
    )
    work_payload = {
        key: value
        for key, value in effective_work.items()
        if key not in _TRANSIENT_WORK_KEYS
    }
    file_payloads = [
        {
            **{key: f.get(key) for key in _INDEXED_FILE_INPUT_KEYS},
            '_cache_stamp': _file_cache_stamp(state, f),
        }
        for f in files
    ]
    sorted_edits = sorted(work_edits, key=lambda item: (item[0], item[1]))
    payload = {
        'work_id': work_id,
        'index_version': index_version,
        'extract_version': extract_version,
        'structure_version': structure_version,
        'block_format': block_format,
        'scripture_index_version': resolved_scripture_version,
        'work': work_payload,
        'files': file_payloads,
        'edits': sorted_edits,
    }
    return hashlib.sha256(_canonical_json(payload).encode('utf-8')).hexdigest()


def populate_work_scripture_refs(
    db: sqlite3.Connection,
    work_id: str,
    *,
    edits: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> int:
    """Extract and index explicit and contextual Scripture references from normalized work blocks."""
    from . import block_records, citations
    from .scripture_refs import ScriptureContextAnchor, extract_block_scripture_references

    sections_by_id: dict[str, dict[str, Any]] = {}
    for sec_id, sec_title, sec_raw_data in db.execute(
        'SELECT id, title, data FROM sections WHERE work_id=?',
        (work_id,),
    ):
        sec_data = json.loads(sec_raw_data) if sec_raw_data else {}
        if not isinstance(sec_data, dict):
            sec_data = {}
        sec_data.setdefault('id', sec_id)
        sec_data.setdefault('title', sec_title or '')
        sections_by_id[sec_id] = sec_data

    unit_by_block: dict[str, str] = {}
    for blk_id, uid_val in db.execute('SELECT block_id, unit_id FROM unit_blocks'):
        if isinstance(blk_id, str) and isinstance(uid_val, str) and uid_val:
            unit_by_block[blk_id] = uid_val

    # Stack entries: (heading_path, section_id, unit_id, is_heading_anchor, anchor)
    anchor_stack: list[tuple[tuple[str, ...], str, str | None, bool, ScriptureContextAnchor | None]] = []
    prev_unit_id: str | None = None
    prev_sec_id: str | None = None
    prev_file_id: str | None = None

    rows: list[tuple[Any, ...]] = []
    for blk in block_records.iter_blocks_for_work(db, work_id):
        kind = blk.get('kind')
        if kind == 'pagebreak':
            loc = blk.get('locator') if isinstance(blk.get('locator'), Mapping) else {}
            if blk.get('unreadable_page') or loc.get('break_type') == 'pdf_unreadable_page':
                anchor_stack.clear()
            continue
        if kind not in ('heading', 'paragraph'):
            continue
        if blk.get('is_boilerplate') or blk.get('is_navigation'):
            continue
        text = blk.get('text')
        if not isinstance(text, str) or not text.strip():
            continue

        sec_id = str(blk.get('section_id') or '')
        block_id = str(blk.get('id') or '')
        unit_id = unit_by_block.get(block_id)
        file_id = str(blk.get('file_id') or '')
        raw_hp = blk.get('heading_path') or ()
        hp = tuple(str(h).strip() for h in raw_hp if isinstance(h, str) and h.strip())

        if prev_file_id is not None and file_id != prev_file_id:
            if unit_id is None or unit_id != prev_unit_id:
                anchor_stack.clear()

        if kind == 'heading' or sec_id != prev_sec_id or unit_id != prev_unit_id:
            kept: list[tuple[tuple[str, ...], str, str | None, bool, ScriptureContextAnchor]] = []
            for a_hp, a_sec, a_unit, a_is_heading, a_val in anchor_stack:
                if unit_id is not None and a_unit is not None and unit_id != a_unit:
                    continue
                same_unit = unit_id is not None and a_unit == unit_id
                same_section = a_sec == sec_id
                hp_prefix = bool(a_hp and hp and len(a_hp) <= len(hp) and hp[:len(a_hp)] == a_hp)
                if a_is_heading:
                    if hp_prefix or (same_unit and not hp and not a_hp):
                        kept.append((a_hp, a_sec, a_unit, a_is_heading, a_val))
                else:
                    if same_section or (same_unit and (hp_prefix or (not hp and not a_hp))):
                        kept.append((a_hp, a_sec, a_unit, a_is_heading, a_val))
            anchor_stack = kept

        prev_unit_id = unit_id
        prev_sec_id = sec_id
        prev_file_id = file_id

        sec = sections_by_id.get(sec_id, {})
        sec_title = str(sec.get('title') or '').strip()
        current_heading = hp[-1] if hp else (sec_title if sec_title and sec_title != 'Front matter' else None)
        active_anchor = anchor_stack[-1][4] if anchor_stack else None

        refs, next_anchor = extract_block_scripture_references(
            text,
            source_kind=kind,
            anchor=active_anchor,
            block_id=block_id,
            current_heading=current_heading,
        )
        if next_anchor != active_anchor:
            is_h = kind == 'heading'
            if is_h:
                anchor_stack = [
                    entry for entry in anchor_stack
                    if not (entry[0] == hp and entry[3])
                ]
            else:
                anchor_stack = [
                    entry for entry in anchor_stack
                    if entry[3] or entry[0] != hp or entry[1] != sec_id
                ]
            anchor_stack.append((hp, sec_id, unit_id, is_h, next_anchor))

        if not refs:
            continue

        if not sec.get('structure_role') and blk.get('structure_role'):
            sec = {**sec, 'structure_role': blk['structure_role']}

        section_event = edits.get((sec_id, 'bibliography'), {}) if edits else {}
        sb = section_event.get('value', {}) if isinstance(section_event, Mapping) else {}
        if not isinstance(sb, Mapping):
            sb = {}
        field_events = section_event.get('field_events', {}) if isinstance(section_event, Mapping) else {}
        std_ref_event = field_events.get('standard_reference', section_event) if isinstance(field_events, Mapping) else section_event
        if not isinstance(std_ref_event, Mapping):
            std_ref_event = {}
        bib_std_verified = (
            std_ref_event.get('status') == 'confirmed'
            and bool(str(std_ref_event.get('evidence') or '').strip())
        )
        bib_std_evidence = str(std_ref_event.get('evidence') or '')

        locator_warnings: list[str] = []
        resolved_locator = citations.resolve_locator_ladder(
            None,
            [blk],
            sec,
            bib_locator=sb.get('locator'),
            bib_standard_reference=sb.get('standard_reference'),
            bib_standard_reference_verified=bib_std_verified,
            bib_standard_reference_evidence=bib_std_evidence,
            warnings=locator_warnings,
        )
        locator_json = json.dumps(resolved_locator, ensure_ascii=False, separators=(',', ':'))

        raw_ord = blk.get('global_ordinal')
        ordinal = raw_ord if _is_strict_int(raw_ord) else (
            blk.get('ordinal') if _is_strict_int(blk.get('ordinal')) else 0
        )
        for idx, ref in enumerate(refs):
            ref_id = stable(
                'sref',
                work_id,
                block_id,
                idx,
                ref.resolution_kind,
                ref.book_code,
                ref.start_key,
                ref.end_key,
            )
            chain_json = (
                json.dumps(list(ref.inferred_chain_block_ids), ensure_ascii=False, separators=(',', ':'))
                if ref.inferred_chain_block_ids
                else None
            )
            rows.append((
                ref_id,
                work_id,
                sec_id,
                block_id,
                ordinal,
                kind,
                ref.resolution_kind,
                ref.raw_text,
                ref.normalized_ref,
                ref.book_code,
                ref.start_chapter,
                ref.start_verse,
                ref.end_chapter,
                ref.end_verse,
                ref.start_key,
                ref.end_key,
                1 if ref.open_ended else 0,
                locator_json,
                ref.inferred_from_ref,
                ref.inferred_from_block_id,
                ref.inferred_from_heading,
                chain_json,
            ))

    if rows:
        db.executemany(
            'INSERT INTO scripture_refs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            rows,
        )
    return len(rows)


def resolve_edit_owners(
    lib,
    old_conn,
    edits: Mapping[tuple[str, str], Mapping[str, Any]],
    cat: Mapping[str, Any],
    section_registry: Mapping[str, Any] | None = None,
    *,
    unreadable_works: set[str] | None = None,
) -> dict[str, list[tuple[str, str, Mapping[str, Any]]]]:
    """Group active curation edits by owning ``work_id`` for per-work signatures.

    When ``unreadable_works`` is provided, any sharded work whose old shard was
    missing or raised a read error during owner lookup is recorded in it so the
    caller forces a rebuild of that work rather than reusing a potentially stale
    shard under an updated ``curation_hash``.
    """
    by_work: dict[str, list[tuple[str, str, Mapping[str, Any]]]] = {}
    if not edits:
        return by_work
    known_works = set(cat.get('works', ()))
    reg_records = (section_registry or {}).get('records', {})
    unresolved_sections: set[str] = set()
    unresolved_passages: set[str] = set()
    for (target_id, field), event in edits.items():
        if target_id in known_works:
            by_work.setdefault(target_id, []).append((target_id, field, event))
            continue
        if target_id in reg_records and isinstance(reg_records[target_id], Mapping):
            wid = reg_records[target_id].get('work_id')
            if isinstance(wid, str) and wid in known_works:
                by_work.setdefault(wid, []).append((target_id, field, event))
                continue
        if target_id.startswith('section_'):
            unresolved_sections.add(target_id)
        elif target_id.startswith('passage_'):
            unresolved_passages.add(target_id)

    if old_conn is not None and (unresolved_sections or unresolved_passages):
        owner_map: dict[str, str] = {}
        if getattr(old_conn, 'is_sharded', False):
            for wid in old_conn.work_order:
                if not unresolved_sections and not unresolved_passages:
                    break
                if wid not in known_works:
                    continue
                if not _plain(old_conn.shard_path(wid)):
                    if unreadable_works is not None:
                        unreadable_works.add(wid)
                    continue
                try:
                    shard_db = old_conn.shard_for_work(wid)
                    if unresolved_sections:
                        ordered = sorted(unresolved_sections)
                        for offset in range(0, len(ordered), 500):
                            batch = ordered[offset:offset + 500]
                            placeholders = ','.join('?' * len(batch))
                            for row in shard_db.execute(
                                f'SELECT id, work_id FROM sections WHERE id IN ({placeholders})',
                                batch,
                            ):
                                if row[1] in known_works:
                                    owner_map[row[0]] = row[1]
                                    unresolved_sections.discard(row[0])
                    if unresolved_passages:
                        ordered = sorted(unresolved_passages)
                        for offset in range(0, len(ordered), 500):
                            batch = ordered[offset:offset + 500]
                            placeholders = ','.join('?' * len(batch))
                            for row in shard_db.execute(
                                f'SELECT id, work_id FROM passages WHERE id IN ({placeholders})',
                                batch,
                            ):
                                if row[1] in known_works:
                                    owner_map[row[0]] = row[1]
                                    unresolved_passages.discard(row[0])
                except (ValueError, OSError, sqlite3.Error):
                    if unreadable_works is not None:
                        unreadable_works.add(wid)
                    continue
        else:
            for table, pending in (('sections', unresolved_sections), ('passages', unresolved_passages)):
                ordered = sorted(pending)
                for offset in range(0, len(ordered), 500):
                    batch = ordered[offset:offset + 500]
                    placeholders = ','.join('?' * len(batch))
                    for row in old_conn.execute(
                        f'SELECT id, work_id FROM {table} WHERE id IN ({placeholders})',
                        batch,
                    ):
                        if row[1] in known_works:
                            owner_map[row[0]] = row[1]
        for (target_id, field), event in edits.items():
            owner = owner_map.get(target_id)
            if owner is not None:
                by_work.setdefault(owner, []).append((target_id, field, event))
    return by_work


def active_shards_intact(lib, active: Mapping[str, Any] | None = None) -> bool:
    """Return True iff the active sharded manifest validates and every shard is an ordinary non-empty file."""
    pointer = active if active is not None else lib._active()
    if not is_sharded_active(pointer):
        return False
    try:
        manifest = load_active_manifest(lib, pointer)
    except (ValueError, KeyError, TypeError, OSError):
        return False
    gen_root = generations_root(lib)
    for work_entry in manifest['works'].values():
        shard_path = gen_root / work_entry['shard_file']
        if not _plain(shard_path):
            return False
        try:
            st = shard_path.lstat()
        except OSError:
            return False
        if st.st_size <= 0:
            return False
        if 'shard_bytes' in work_entry and st.st_size != work_entry['shard_bytes']:
            return False
    return True


def can_reuse_shard(
    lib,
    work_id: str,
    old_entry: Mapping[str, Any] | None,
    work_signature: str,
) -> bool:
    """Return True when ``old_entry`` references an intact, identical immutable shard."""
    if not isinstance(old_entry, Mapping):
        return False
    if old_entry.get('work_signature') != work_signature:
        return False
    shard_id = old_entry.get('shard_id')
    if not isinstance(shard_id, str) or not SHARD_RE.fullmatch(shard_id):
        return False
    shard_path = shards_dir(lib) / f'{shard_id}.sqlite3'
    if not _plain(shard_path):
        return False
    try:
        info = shard_path.lstat()
    except OSError:
        return False
    if info.st_size <= 0:
        return False
    if 'shard_bytes' in old_entry and info.st_size != old_entry['shard_bytes']:
        return False
    if 'shard_mtime_ns' in old_entry and info.st_mtime_ns != old_entry['shard_mtime_ns']:
        return False
    return True


def build_work_shard(
    lib,
    work_id: str,
    w: dict[str, Any],
    files: list[dict[str, Any]],
    edits: dict[tuple[str, str], dict[str, Any]],
    work_signature: str,
    *,
    index_version: str,
    structure_version: str,
    extract_version: str | None = None,
    scripture_index_version: str | None = None,
    section_registry: Mapping[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Index one work into a brand-new immutable SQLite shard under an ADR 0009 journal."""
    from . import block_records
    from .scripture_refs import SCRIPTURE_INDEX_VERSION
    from .service import EXTRACT_VERSION, compact

    resolved_extract_version = EXTRACT_VERSION if extract_version is None else extract_version
    resolved_scripture_version = (
        SCRIPTURE_INDEX_VERSION if scripture_index_version is None else scripture_index_version
    )
    gen_root = generations_root(lib)
    if (gen_root.exists() or gen_root.is_symlink()) and not _plain(gen_root, directory=True):
        raise ValueError('Exact generations require an ordinary directory.')
    folder = shards_dir(lib)
    if (folder.exists() or folder.is_symlink()) and not _plain(folder, directory=True):
        raise ValueError('Exact shards require an ordinary directory.')
    folder.mkdir(parents=True, exist_ok=True)
    shard_id = uid('shard')
    begin_operation(gen_root, 'shard', shard_id, action='build')
    pending = folder / f'{shard_id}.pending.sqlite3'
    final = folder / f'{shard_id}.sqlite3'
    pending.unlink(missing_ok=True)
    db = open_sqlite(pending)
    actual_work_signature = work_signature
    try:
        db.executescript(SHARD_SCHEMA)
        lib._index_work(db, w, files, edits)
        populate_work_scripture_refs(db, work_id, edits=edits)
        # Derive the persisted work signature from the exact work, section, and passage
        # targets materialized in this rebuilt shard (plus section_registry owners) so
        # restored passage/section edits after a tombstone round-trip are always hashed.
        shard_targets: set[str] = {work_id}
        shard_targets.update(row[0] for row in db.execute('SELECT id FROM sections'))
        shard_targets.update(row[0] for row in db.execute('SELECT id FROM passages'))
        reg_records = (section_registry or {}).get('records', {})
        if isinstance(reg_records, Mapping):
            for tid, rec in reg_records.items():
                if isinstance(tid, str) and isinstance(rec, Mapping) and rec.get('work_id') == work_id:
                    shard_targets.add(tid)
        applied_work_edits = [
            (target_id, field, event)
            for (target_id, field), event in edits.items()
            if target_id in shard_targets
        ]
        actual_work_signature = compute_work_signature(
            work_id,
            w,
            files,
            applied_work_edits,
            lib.state,
            index_version=index_version,
            extract_version=resolved_extract_version,
            structure_version=structure_version,
            block_format=block_records.BLOCK_FORMAT,
            scripture_index_version=resolved_scripture_version,
        )
        db.execute(
            'INSERT INTO works VALUES(?,?,?,?)',
            (work_id, w['title'], w['author'], compact(w)),
        )
        db.execute("INSERT INTO passage_fts(passage_fts) VALUES('rebuild')")
        passages_total = int(db.execute('SELECT count(*) FROM passages').fetchone()[0])
        nonboilerplate_total = int(
            db.execute('SELECT count(*) FROM passages WHERE boilerplate=0').fetchone()[0]
        )
        sections_total = int(db.execute('SELECT count(*) FROM sections').fetchone()[0])
        fts_total_tokens = sum(
            decode_docsize_tokens(row[0])
            for row in db.execute('SELECT sz FROM passage_fts_docsize')
        )
        has_facets = bool(db.execute('SELECT 1 FROM facets LIMIT 1').fetchone())
        structure_info = w.get('structure', {}) if isinstance(w.get('structure'), dict) else {}
        structure_signature = structure_info.get('source_signature')
        if not isinstance(structure_signature, str) or not SHA256_RE.fullmatch(structure_signature):
            structure_signature = None
        db.executemany(
            'INSERT INTO metadata VALUES(?,?)',
            [
                ('shard_id', shard_id),
                ('work_id', work_id),
                ('work_signature', actual_work_signature),
                ('block_format', block_records.BLOCK_FORMAT),
                ('index_version', index_version),
                ('structure_version', structure_version),
                ('scripture_index_version', resolved_scripture_version),
                ('passages', str(passages_total)),
                ('fts_total_tokens', str(fts_total_tokens)),
            ],
        )
        db.commit()
        db.execute('PRAGMA optimize')
        db.execute('VACUUM')
        db.close()
        os.replace(pending, final)
    except BaseException:
        db.close()
        pending.unlink(missing_ok=True)
        Path(str(pending) + '-journal').unlink(missing_ok=True)
        final.unlink(missing_ok=True)
        finish_operation(gen_root, 'shard', shard_id)
        raise

    st = final.lstat()
    entry = {
        'shard_id': shard_id,
        'shard_file': f'shards/{shard_id}.sqlite3',
        'work_signature': actual_work_signature,
        'structure_signature': structure_signature,
        'title': str(w.get('title', '')),
        'author': str(w.get('author', '')),
        'available': bool(w.get('available', False)),
        'passages': passages_total,
        'nonboilerplate_passages': nonboilerplate_total,
        'sections': sections_total,
        'fts_total_tokens': fts_total_tokens,
        'has_facets': has_facets,
        'shard_bytes': st.st_size,
        'shard_mtime_ns': st.st_mtime_ns,
    }
    return shard_id, entry


def publish_generation(
    lib,
    *,
    previous_generation: str | None,
    works_entries: dict[str, dict[str, Any]],
    work_order: list[str],
    new_shards: list[str],
    curation_hash: str,
    source_signature: str,
    extract_version: str,
    index_version: str,
    structure_version: str,
    section_registry: dict[str, Any],
    gen_id: str,
    scripture_index_version: str | None = None,
) -> dict[str, Any]:
    """Write ``generation.json`` and atomically switch ``current.json`` to ``gen_id``."""
    from . import block_records
    from .scripture_refs import SCRIPTURE_INDEX_VERSION

    resolved_scripture_version = (
        SCRIPTURE_INDEX_VERSION if scripture_index_version is None else scripture_index_version
    )

    gen_root = generations_root(lib)
    built_at = now()
    totals = {
        'works': len(works_entries),
        'passages': sum(entry['passages'] for entry in works_entries.values()),
        'nonboilerplate_passages': sum(
            entry['nonboilerplate_passages'] for entry in works_entries.values()
        ),
        'sections': sum(entry['sections'] for entry in works_entries.values()),
        'fts_total_tokens': sum(entry['fts_total_tokens'] for entry in works_entries.values()),
    }
    manifest = {
        'version': MANIFEST_VERSION,
        'format': GENERATION_FORMAT,
        'generation': gen_id,
        'previous_generation': previous_generation,
        'built_at': built_at,
        'curation_hash': curation_hash,
        'source_signature': source_signature,
        'extract_version': extract_version,
        'index_version': index_version,
        'structure_version': structure_version,
        'block_format': block_records.BLOCK_FORMAT,
        'scripture_index_version': resolved_scripture_version,
        'totals': totals,
        'work_order': work_order,
        'works': works_entries,
    }
    gen_folder = gen_root / gen_id
    if (gen_folder.exists() or gen_folder.is_symlink()) and not _plain(gen_folder, directory=True):
        raise ValueError('Exact generation path must be an ordinary directory.')
    gen_folder.mkdir(parents=True, exist_ok=True)
    atomic_json(gen_folder / 'generation.json', manifest)
    atomic_json(lib.state / 'section-identities.json', section_registry)
    # Ensure readers.lock exists before readers open the published sharded generation.
    readers_lock = gen_root / 'readers.lock'
    if (readers_lock.exists() or readers_lock.is_symlink()) and not _plain(readers_lock):
        raise ValueError('Exact readers lock must be an ordinary file.')
    if not readers_lock.exists():
        readers_lock.touch()
    current = {
        'format': GENERATION_FORMAT,
        'generation': gen_id,
        'previous_generation': previous_generation,
        'manifest': f'{gen_id}/generation.json',
        'built_at': built_at,
        'curation_hash': curation_hash,
        'source_signature': source_signature,
        'extract_version': extract_version,
        'index_version': index_version,
        'structure_version': structure_version,
        'block_format': block_records.BLOCK_FORMAT,
        'scripture_index_version': resolved_scripture_version,
    }
    atomic_json(lib.state / 'current.json', current)
    # Atomic pointer replacement is the publication commit point. Clearing build
    # ownership journals is best-effort afterward: leave any un-unlinked journal
    # for maintenance rather than failing or deleting the published generation.
    try:
        finish_operation(gen_root, 'generation', gen_id)
    except OSError:
        pass
    for shard_id in new_shards:
        try:
            finish_operation(gen_root, 'shard', shard_id)
        except OSError:
            pass
    return current


# ---------------------------------------------------------------------------
# Exact generation rollback
# ---------------------------------------------------------------------------

def _legacy_generation_info(db_path: Path) -> tuple[dict[str, Any], dt.datetime]:
    if not _plain(db_path) or db_path.suffix != '.sqlite3' or not GENERATION_RE.fullmatch(db_path.stem):
        raise ValueError('Not a recognized legacy exact generation.')
    with connect(db_path) as db:
        row = db.execute("SELECT value FROM metadata WHERE key='generation'").fetchone()
        if not row or row[0] != db_path.stem:
            raise ValueError('Legacy exact generation metadata is incomplete.')
        block_fmt = db.execute("SELECT value FROM metadata WHERE key='block_format'").fetchone()
    st = db_path.lstat()
    stamp = dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc)
    info = {
        'format': 'legacy_sqlite',
        'generation': db_path.stem,
        'database': db_path.name,
        'built_at': stamp.isoformat(),
        'block_format': block_fmt[0] if block_fmt else None,
    }
    return info, stamp


def _sharded_generation_info(gen_root: Path, folder: Path) -> tuple[dict[str, Any], dt.datetime]:
    if not _plain(folder, directory=True) or not GENERATION_RE.fullmatch(folder.name):
        raise ValueError('Not a recognized sharded exact generation.')
    entries = {p.name for p in folder.iterdir() if not (p.name == '.DS_Store' and _plain(p))}
    if entries != {'generation.json'}:
        raise ValueError('Incomplete or unexpected files in exact generation directory.')
    info = validate_manifest(_record(folder / 'generation.json'), expected_gen=folder.name)
    for work_entry in info['works'].values():
        shard_path = gen_root / work_entry['shard_file']
        if not _plain(shard_path):
            raise ValueError(f"Referenced exact shard is missing: {work_entry['shard_id']}")
    return info, _timestamp(info['built_at'])


def _active_shard_operation(
    manifest: Mapping[str, Any],
    operations: Mapping[tuple[str, str], Mapping[str, Any]],
) -> str | None:
    for work_entry in manifest.get('works', {}).values():
        sid = work_entry.get('shard_id')
        if isinstance(sid, str) and ('shard', sid) in operations:
            return sid
    return None


def rollback_exact_generation(lib, target_generation: str | None = None) -> dict[str, Any]:
    """Atomically switch ``current.json`` back to the retained rollback generation."""
    gen_root = generations_root(lib)
    with writer(lib.state):
        if not _plain(gen_root, directory=True):
            raise ValueError('Exact generations directory is unavailable.')
        active = lib._active()
        active_id = active.get('generation') if isinstance(active, dict) else None
        operations, _ = _operations(gen_root)
        target = target_generation
        if target is None:
            prev = active.get('previous_generation') if isinstance(active, dict) else None
            prev_usable = False
            if (
                isinstance(prev, str)
                and GENERATION_RE.fullmatch(prev)
                and prev != active_id
                and ('generation', prev) not in operations
            ):
                prev_folder = gen_root / prev
                prev_legacy = gen_root / f'{prev}.sqlite3'
                has_folder = prev_folder.exists() or prev_folder.is_symlink()
                has_legacy = prev_legacy.exists() or prev_legacy.is_symlink()
                try:
                    if has_folder and has_legacy:
                        prev_usable = False
                    elif has_folder:
                        prev_manifest, _ = _sharded_generation_info(gen_root, prev_folder)
                        prev_usable = _active_shard_operation(prev_manifest, operations) is None
                    elif has_legacy:
                        _legacy_generation_info(prev_legacy)
                        prev_usable = True
                except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
                    prev_usable = False
            if prev_usable:
                target = prev
            else:
                # Fall back to the newest valid non-active retained generation on disk.
                candidates: list[tuple[dt.datetime, str]] = []
                for item in gen_root.iterdir():
                    if item.name in _KNOWN_GEN_DIRS or item.name in _KNOWN_GEN_FILES:
                        continue
                    try:
                        if item.is_dir():
                            alt = gen_root / f'{item.name}.sqlite3'
                            if alt.exists() or alt.is_symlink():
                                continue
                            info, stamp = _sharded_generation_info(gen_root, item)
                            if _active_shard_operation(info, operations) is not None:
                                continue
                        else:
                            alt = gen_root / item.stem
                            if item.suffix == '.sqlite3' and (alt.exists() or alt.is_symlink()):
                                continue
                            info, stamp = _legacy_generation_info(item)
                        if info['generation'] != active_id and ('generation', info['generation']) not in operations:
                            candidates.append((stamp, info['generation']))
                    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
                        continue
                if not candidates:
                    raise ValueError('No retained rollback exact generation is available.')
                candidates.sort(reverse=True)
                target = candidates[0][1]
        if not isinstance(target, str) or not GENERATION_RE.fullmatch(target):
            raise ValueError('Invalid rollback exact generation identity.')
        if ('generation', target) in operations:
            raise ValueError(f'Rollback target {target} has an incomplete operation journal.')

        folder = gen_root / target
        legacy = gen_root / f'{target}.sqlite3'
        has_folder = folder.exists() or folder.is_symlink()
        has_legacy = legacy.exists() or legacy.is_symlink()
        if has_folder and has_legacy:
            raise ValueError(f'Rollback target {target} has conflicting generation representations.')
        if has_folder:
            manifest, _ = _sharded_generation_info(gen_root, folder)
            blocked_shard = _active_shard_operation(manifest, operations)
            if blocked_shard is not None:
                raise ValueError(
                    f'Rollback target {target} references shard {blocked_shard} with an incomplete operation journal.'
                )
            # Quick-check every referenced shard can open and serve reads before switching.
            for work_id, work_entry in manifest['works'].items():
                with connect(gen_root / work_entry['shard_file']) as shard_db:
                    meta = dict(shard_db.execute('SELECT key, value FROM metadata').fetchall())
                    if meta.get('shard_id') != work_entry['shard_id'] or meta.get('work_id') != work_id:
                        raise ValueError(f"Rollback shard metadata mismatch: {work_entry['shard_id']}")
                    shard_db.execute('SELECT 1 FROM passages LIMIT 1').fetchall()
                    shard_db.execute(
                        "SELECT 1 FROM passage_fts WHERE passage_fts MATCH 'probe' LIMIT 1"
                    ).fetchall()
                    shard_db.execute('SELECT 1 FROM passage_fts_docsize LIMIT 1').fetchall()
            readers_lock = gen_root / 'readers.lock'
            if (readers_lock.exists() or readers_lock.is_symlink()) and not _plain(readers_lock):
                raise ValueError('Exact readers lock must be an ordinary file.')
            if not readers_lock.exists():
                readers_lock.touch()
            pointer = {
                'format': GENERATION_FORMAT,
                'generation': manifest['generation'],
                'previous_generation': manifest.get('previous_generation'),
                'manifest': f"{manifest['generation']}/generation.json",
                'built_at': manifest['built_at'],
                'curation_hash': manifest.get('curation_hash', ''),
                'source_signature': manifest.get('source_signature', ''),
                'extract_version': manifest.get('extract_version'),
                'index_version': manifest.get('index_version'),
                'structure_version': manifest.get('structure_version'),
                'block_format': manifest.get('block_format'),
                'scripture_index_version': manifest.get('scripture_index_version'),
            }
        elif has_legacy:
            info, _ = _legacy_generation_info(legacy)
            with connect(legacy) as legacy_db:
                legacy_db.execute('SELECT 1 FROM passages LIMIT 1').fetchall()
                legacy_db.execute(
                    "SELECT 1 FROM passage_fts WHERE passage_fts MATCH 'probe' LIMIT 1"
                ).fetchall()
                legacy_db.execute('SELECT 1 FROM passage_fts_docsize LIMIT 1').fetchall()
            pointer = {
                'generation': info['generation'],
                'database': info['database'],
                'built_at': info['built_at'],
                'curation_hash': '',
                'source_signature': '',
                'index_version': '7' if info.get('block_format') else '6',
            }
        else:
            raise ValueError(f'Rollback exact generation is missing: {target}')

        atomic_json(lib.state / 'current.json', pointer)
        return pointer


# ---------------------------------------------------------------------------
# ADR 0009 exact retention planner and safe compaction
# ---------------------------------------------------------------------------

def _file_sizes(path: Path) -> tuple[int, int]:
    st = path.lstat()
    return st.st_size, st.st_blocks * 512


def _dir_sizes(folder: Path) -> tuple[int, int]:
    logical = 0
    allocated = 0
    for child in folder.iterdir():
        if _plain(child):
            l_bytes, a_bytes = _file_sizes(child)
            logical += l_bytes
            allocated += a_bytes
    return logical, allocated


def plan_exact_retention(lib) -> dict[str, Any]:
    """Read-only, advisory retention plan for exact generations and shared shards."""
    gen_root = generations_root(lib)
    if not gen_root.exists() and not gen_root.is_symlink():
        return {'applied': False, 'state': 'not_initialized', 'reclaimable_bytes': 0}
    if not _plain(gen_root, directory=True):
        raise ValueError('Exact retention requires an ordinary generations directory.')
    for subdir in (gen_root / 'shards', gen_root / 'operations'):
        if (subdir.exists() or subdir.is_symlink()) and not _plain(subdir, directory=True):
            raise ValueError('Exact retention requires ordinary state subdirectories.')
    readers_lock = gen_root / 'readers.lock'
    if (readers_lock.exists() or readers_lock.is_symlink()) and not _plain(readers_lock):
        raise ValueError('Exact readers lock must be an ordinary file.')

    pointer = lib.state / 'current.json'
    if pointer.exists() or pointer.is_symlink():
        if not _plain(pointer):
            raise ValueError('Exact retention requires an ordinary current pointer.')
        current = _record(pointer)
        active = current.get('generation', '')
        if not isinstance(active, str) or not GENERATION_RE.fullmatch(active):
            raise ValueError('Invalid current exact generation identity.')
        prev = current.get('previous_generation')
        if prev is not None and (not isinstance(prev, str) or not GENERATION_RE.fullmatch(prev)):
            raise ValueError('Invalid previous exact generation identity.')
    else:
        current, active = {}, None

    operations, skipped = _operations(gen_root)
    records: dict[str, tuple[str, dict[str, Any], dt.datetime, Path]] = {}
    cleanup: dict[tuple[str, str], dict[str, Any]] = {}
    uncertain_generation = bool(skipped)
    protected = {active, current.get('previous_generation')}

    collided_ids: set[str] = set()
    for item in sorted(gen_root.iterdir()):
        if item.name in _KNOWN_GEN_DIRS or item.name in _KNOWN_GEN_FILES:
            continue
        if _plain(item, directory=True) and GENERATION_RE.fullmatch(item.name):
            op = operations.get(('generation', item.name))
            owned = bool(
                op
                and all(_plain(child) for child in item.iterdir())
                and all(
                    child.name == 'generation.json'
                    or child.name == '.DS_Store'
                    or child.name.startswith('.generation.json')
                    for child in item.iterdir()
                )
            )
            if owned and item.name not in protected:
                cleanup[('generation', item.name)] = op
                continue
            if item.name in records or item.name in collided_ids:
                existing = records.pop(item.name, None)
                if existing is not None:
                    skipped.append(str(existing[3]))
                skipped.append(str(item))
                collided_ids.add(item.name)
                uncertain_generation = True
                continue
            try:
                info, stamp = _sharded_generation_info(gen_root, item)
                records[item.name] = ('sharded', info, stamp, item)
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
                skipped.append(str(item))
                uncertain_generation = True
        elif _plain(item) and item.suffix == '.sqlite3' and GENERATION_RE.fullmatch(item.stem):
            op = operations.get(('generation', item.stem))
            if op and item.stem not in protected:
                cleanup[('generation', item.stem)] = op
                continue
            if item.stem in records or item.stem in collided_ids:
                existing = records.pop(item.stem, None)
                if existing is not None:
                    skipped.append(str(existing[3]))
                skipped.append(str(item))
                collided_ids.add(item.stem)
                uncertain_generation = True
                continue
            try:
                info, stamp = _legacy_generation_info(item)
                records[item.stem] = ('legacy', info, stamp, item)
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
                skipped.append(str(item))
                uncertain_generation = True
        else:
            skipped.append(str(item))
            uncertain_generation = True

    if active:
        if active not in records:
            raise ValueError('Current exact generation is missing or incomplete; nothing pruned.')
        active_kind, active_info, active_time, _ = records[active]
        if active_kind == 'sharded':
            if (
                current.get('format') != GENERATION_FORMAT
                or current.get('manifest') != f'{active}/generation.json'
                or (current.get('built_at') and current.get('built_at') != active_info.get('built_at'))
            ):
                raise ValueError('Current exact generation manifest pointer is inconsistent; nothing pruned.')
        else:
            if current.get('database') != f'{active}.sqlite3':
                raise ValueError('Current exact generation database pointer is inconsistent; nothing pruned.')
    else:
        active_time = None

    older = sorted(
        (
            key
            for key, (_, _, stamp, _) in records.items()
            if active and key != active and stamp <= active_time
        ),
        key=lambda key: (records[key][2], key),
        reverse=True,
    )
    previous = current.get('previous_generation')
    if previous not in older:
        previous = older[0] if older else None
    keep = {active} if active else set(records)
    if previous:
        keep.add(previous)
    # Protect complete unjournaled generations newer than active (e.g. right after rollback).
    keep.update(
        key
        for key, (_, _, stamp, _) in records.items()
        if active and stamp > active_time
    )

    for key in older:
        if key not in keep:
            kind_str = records[key][0]
            cleanup[('generation', key)] = {
                'kind': 'generation',
                'identity': key,
                'storage_kind': kind_str,
            }

    # Count how many distinct retained generations reference each shard ID.
    shard_ref_counts: dict[str, int] = {}
    for key in keep:
        kind_str, info, _, _ = records[key]
        if kind_str == 'sharded':
            for sid in {work_entry['shard_id'] for work_entry in info['works'].values()}:
                shard_ref_counts[sid] = shard_ref_counts.get(sid, 0) + 1
    retained_shards = set(shard_ref_counts)

    discard_journals: list[Path] = []
    for key, op in operations.items():
        if op['kind'] != 'generation':
            continue
        ident = op['identity']
        folder = gen_root / ident
        legacy = gen_root / f'{ident}.sqlite3'
        if ident in keep and op['action'] == 'build':
            discard_journals.append(_operation_path(gen_root, *key))
        elif (
            not folder.exists()
            and not folder.is_symlink()
            and not legacy.exists()
            and not legacy.is_symlink()
            and ident not in protected
        ):
            cleanup[key] = op

    sdir = gen_root / 'shards'
    if sdir.exists():
        for path in sorted(sdir.iterdir()):
            if path.name == '.DS_Store' and _plain(path):
                continue
            match = re.fullmatch(
                r'(shard_[0-9a-f]{20})(\.pending\.sqlite3-journal|\.pending\.sqlite3|\.sqlite3-journal|\.sqlite3)',
                path.name,
            )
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
                if any((p.exists() or p.is_symlink()) and not _plain(p) for p in _shard_files(gen_root, sid)):
                    skipped.append(str(path))
                    continue
                cleanup[('shard', sid)] = op
            elif suffix == '.sqlite3' and active is not None:
                if any((p.exists() or p.is_symlink()) and not _plain(p) for p in _shard_files(gen_root, sid)):
                    skipped.append(str(path))
                    continue
                cleanup[('shard', sid)] = {'kind': 'shard', 'identity': sid}
            else:
                if suffix != '.sqlite3':
                    skipped.append(str(path))

    if not uncertain_generation:
        for key, op in operations.items():
            if op['kind'] != 'shard':
                continue
            sid = op['identity']
            paths = _shard_files(gen_root, sid)
            if any((p.exists() or p.is_symlink()) and not _plain(p) for p in paths):
                skipped.append(str(_operation_path(gen_root, *key)))
                continue
            if sid in retained_shards:
                if op['action'] == 'build' and _plain(sdir / f'{sid}.sqlite3'):
                    discard_journals.append(_operation_path(gen_root, *key))
                continue
            cleanup[key] = op

    # Compute accurate shared vs unique usage across retained generations without double-counting.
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
        sp = sdir / f'{sid}.sqlite3'
        if _plain(sp):
            lb, ab = _count_once(sp)
            shared_bytes += lb
            shared_allocated += ab
    for sid in unique_shard_ids:
        sp = sdir / f'{sid}.sqlite3'
        if _plain(sp):
            lb, ab = _count_once(sp)
            unique_bytes += lb
            unique_allocated += ab
    for key in sorted(keep):
        kind_str, _, _, path = records[key]
        if kind_str == 'sharded':
            manifest_file = path / 'generation.json'
            if _plain(manifest_file):
                lb, ab = _count_once(manifest_file)
                unique_bytes += lb
                unique_allocated += ab
        elif _plain(path):
            lb, ab = _count_once(path)
            unique_bytes += lb
            unique_allocated += ab

    generation_paths: list[Path] = []
    shard_paths: list[Path] = []
    reclaimable = 0
    for (kind, identity), _op in sorted(cleanup.items()):
        if kind == 'generation':
            folder = gen_root / identity
            legacy = gen_root / f'{identity}.sqlite3'
            if folder.exists() and _plain(folder, directory=True):
                generation_paths.append(folder)
                _, ab = _dir_sizes(folder)
                reclaimable += ab
            elif legacy.exists() and _plain(legacy):
                generation_paths.append(legacy)
                _, ab = _file_sizes(legacy)
                reclaimable += ab
        else:
            for sp in _shard_files(gen_root, identity):
                if sp.exists() and _plain(sp):
                    shard_paths.append(sp)
                    _, ab = _file_sizes(sp)
                    reclaimable += ab

    return {
        'current_generation': active,
        'retained_generations': sorted(keep),
        'retained_shard_ids': sorted(retained_shards),
        'shared_shard_ids': shared_shard_ids,
        'unique_shard_ids': unique_shard_ids,
        'shared_bytes': shared_bytes,
        'shared_allocated_bytes': shared_allocated,
        'unique_bytes': unique_bytes,
        'unique_allocated_bytes': unique_allocated,
        'skipped_paths': sorted(set(skipped)),
        'generation_paths': [str(p) for p in sorted(generation_paths)],
        'shard_paths': [str(p) for p in sorted(shard_paths)],
        'operation_paths': [str(_operation_path(gen_root, *key)) for key in sorted(cleanup)],
        'completed_operation_paths': [str(p) for p in sorted(discard_journals)],
        'operations': [cleanup[key] for key in sorted(cleanup)],
        'reclaimable_bytes': reclaimable,
    }


def prune_exact_locked(lib, *, apply: bool = False) -> dict[str, Any]:
    """Plan or prune obsolete exact generations and unreferenced shards.

    Caller holds ``writer(lib.state)``. Active exact readers defer deletion cleanly.
    """
    gen_root = generations_root(lib)
    if not gen_root.exists() and not gen_root.is_symlink():
        return {'applied': False, 'state': 'not_initialized', 'reclaimable_bytes': 0}
    if not _plain(gen_root, directory=True):
        raise ValueError('Exact retention requires an ordinary generations directory.')
    readers_lock_path = gen_root / 'readers.lock'
    if (readers_lock_path.exists() or readers_lock_path.is_symlink()) and not _plain(readers_lock_path):
        raise ValueError('Exact readers lock must be an ordinary file.')

    if not apply:
        return {**plan_exact_retention(lib), 'applied': False}

    with readers_lock_path.open('a+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'applied': False, 'deferred': 'Exact index readers are active.'}
        try:
            plan = plan_exact_retention(lib)
            removed: list[str] = []
            # Delete obsolete generations first, then unreferenced shards.
            gen_ops = [op for op in plan['operations'] if op['kind'] == 'generation']
            shard_ops = [op for op in plan['operations'] if op['kind'] == 'shard']
            for operation in gen_ops:
                identity = operation['identity']
                begin_operation(gen_root, 'generation', identity, action='delete')
                folder = gen_root / identity
                legacy = gen_root / f'{identity}.sqlite3'
                if folder.exists() and _plain(folder, directory=True):
                    if _remove_generation_dir(folder):
                        removed.append(str(folder))
                elif legacy.exists() and _plain(legacy):
                    legacy.unlink()
                    removed.append(str(legacy))
                finish_operation(gen_root, 'generation', identity)
            for operation in shard_ops:
                identity = operation['identity']
                if identity in plan['retained_shard_ids']:
                    continue
                begin_operation(gen_root, 'shard', identity, action='delete')
                for sp in _shard_files(gen_root, identity):
                    if sp.exists() and _plain(sp):
                        sp.unlink()
                        removed.append(str(sp))
                finish_operation(gen_root, 'shard', identity)
            for path_str in plan['completed_operation_paths']:
                Path(path_str).unlink(missing_ok=True)
            return {**plan, 'applied': True, 'removed_paths': removed}
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# Sharded exact reader and exact corpus-wide FTS5 BM25
# ---------------------------------------------------------------------------

def _fts5_idf(total_docs: int, hit_docs: int) -> float:
    idf = math.log((total_docs - hit_docs + 0.5) / (hit_docs + 0.5))
    return idf if idf > 0.0 else 1e-6


def _invert_bm25_freq(score: float, idf: float, doc_len: int, avgdl: float) -> float:
    if score >= 0.0 or idf <= 0.0:
        return 0.0
    ratio = -score / idf
    denom = 2.2 - ratio
    if denom <= 1e-12:
        return 1e6
    k_term = 1.2 * (0.25 + 0.75 * doc_len / avgdl)
    raw = ratio * k_term / denom
    rounded = round(raw)
    return float(rounded) if rounded >= 1 and abs(raw - rounded) < 1e-3 else max(0.0, raw)


def _split_top_level_and(clause: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote: str | None = None
    i = 0
    n = len(clause)
    while i < n:
        ch = clause[i]
        if in_quote is not None:
            buf.append(ch)
            if ch == in_quote:
                if i + 1 < n and clause[i + 1] == in_quote:
                    buf.append(clause[i + 1])
                    i += 2
                    continue
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == '(':
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ')':
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
            continue
        if (
            depth == 0
            and clause[i:i + 3].lower() == 'and'
            and (i == 0 or not (clause[i - 1].isalnum() or clause[i - 1] == '_'))
            and (i + 3 == n or not (clause[i + 3].isalnum() or clause[i + 3] == '_'))
        ):
            parts.append(''.join(buf).strip())
            buf.clear()
            i += 3
            continue
        buf.append(ch)
        i += 1
    tail = ''.join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _count_qmarks(text: str) -> int:
    count = 0
    in_quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_quote is not None:
            if ch == in_quote:
                if i + 1 < n and text[i + 1] == in_quote:
                    i += 2
                    continue
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == '?':
            count += 1
        i += 1
    return count


def _has_top_level_or(clause: str) -> bool:
    depth = 0
    in_quote: str | None = None
    i = 0
    n = len(clause)
    while i < n:
        ch = clause[i]
        if in_quote is not None:
            if ch == in_quote:
                if i + 1 < n and clause[i + 1] == in_quote:
                    i += 2
                    continue
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
        elif ch == '(':
            depth += 1
        elif ch == ')':
            depth = max(0, depth - 1)
        elif (
            depth == 0
            and clause[i:i + 2].lower() == 'or'
            and (i == 0 or not (clause[i - 1].isalnum() or clause[i - 1] == '_'))
            and (i + 2 == n or not (clause[i + 2].isalnum() or clause[i + 2] == '_'))
        ):
            return True
        i += 1
    return False


def _strip_sql_quotes(sql: str) -> str:
    """Replace quoted literal contents with spaces for keyword/function scanning."""
    out: list[str] = []
    in_quote: str | None = None
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if in_quote is not None:
            if ch == in_quote:
                if i + 1 < n and sql[i + 1] == in_quote:
                    out.append('  ')
                    i += 2
                    continue
                in_quote = None
            out.append(' ')
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            out.append(' ')
        else:
            out.append(ch)
        i += 1
    return ''.join(out)


def _has_top_level_compound(sql: str) -> bool:
    """Return True if ``sql`` has a top-level UNION, EXCEPT, or INTERSECT operator."""
    depth = 0
    in_quote: str | None = None
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if in_quote is not None:
            if ch == in_quote:
                if i + 1 < n and sql[i + 1] == in_quote:
                    i += 2
                    continue
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            i += 1
            continue
        if ch == '(':
            depth += 1
            i += 1
            continue
        if ch == ')':
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == '_')):
            rem = sql[i:].lower()
            for kw in _COMPOUND_KEYWORDS:
                klen = len(kw)
                if rem.startswith(kw) and (
                    i + klen == n or not (sql[i + klen].isalnum() or sql[i + klen] == '_')
                ):
                    return True
        i += 1
    return False


def _has_aggregate_func(sql: str) -> bool:
    return bool(_AGG_FUNC_RE.search(_strip_sql_quotes(sql)))


def _extract_where_span(sql: str) -> tuple[int, int] | None:
    """Return ``(start, end)`` character offsets of the outermost WHERE body."""
    depth = 0
    in_quote: str | None = None
    i = 0
    n = len(sql)
    where_start = None
    while i < n:
        ch = sql[i]
        if in_quote is not None:
            if ch == in_quote:
                if i + 1 < n and sql[i + 1] == in_quote:
                    i += 2
                    continue
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            i += 1
            continue
        if ch == '(':
            depth += 1
            i += 1
            continue
        if ch == ')':
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0:
            rem = sql[i:].lower()
            if where_start is None and rem.startswith('where') and (i == 0 or sql[i - 1].isspace()) and (
                i + 5 < n and sql[i + 5].isspace()
            ):
                where_start = i + 6
                i += 6
                continue
            if where_start is not None:
                for stopper in ('group by', 'order by', 'limit ', 'having ', 'union ', 'except ', 'intersect '):
                    if rem.startswith(stopper) and sql[i - 1].isspace():
                        return where_start, i
        i += 1
    return (where_start, n) if where_start is not None else None


_COL_EQ_COL_RE = re.compile(
    r'^(?:([a-z_][a-z0-9_]*)\.)?([a-z_][a-z0-9_]*)\s*=\s*(?:([a-z_][a-z0-9_]*)\.)?([a-z_][a-z0-9_]*)$',
    re.I,
)
_SHARD_LOCAL_KEY_TABLES = {
    'work_id': 'works',
    'section_id': 'sections',
    'passage_id': 'passages',
    'unit_id': 'reading_units',
    'block_id': 'blocks',
    'file_id': 'block_files',
}


def _extract_outer_and_subqueries(sql: str) -> tuple[str, list[str]]:
    """Return depth-0 outer SQL (with parenthesized bodies blanked) and all ``(SELECT ...)`` bodies."""
    outer_chars: list[str] = []
    subqueries: list[str] = []
    paren_stack: list[tuple[int, bool]] = []
    in_quote: str | None = None
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if in_quote is not None:
            if not paren_stack:
                outer_chars.append(ch)
            if ch == in_quote:
                if i + 1 < n and sql[i + 1] == in_quote:
                    if not paren_stack:
                        outer_chars.append(sql[i + 1])
                    i += 2
                    continue
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            in_quote = ch
            if not paren_stack:
                outer_chars.append(ch)
            i += 1
            continue
        if ch == '(':
            if not paren_stack:
                outer_chars.append(' ')
            j = i + 1
            while j < n and sql[j].isspace():
                j += 1
            is_select = (
                sql[j:j + 6].lower() == 'select'
                and (j + 6 == n or not (sql[j + 6].isalnum() or sql[j + 6] == '_'))
            )
            paren_stack.append((i + 1, is_select))
            i += 1
            continue
        if ch == ')':
            if paren_stack:
                start_idx, is_select = paren_stack.pop()
                if is_select:
                    subqueries.append(sql[start_idx:i].strip())
            else:
                outer_chars.append(ch)
            i += 1
            continue
        if not paren_stack:
            outer_chars.append(ch)
        i += 1
    return ''.join(outer_chars), subqueries


def _subqueries_are_shard_local(norm: str) -> tuple[bool, list[tuple[str, str]]]:
    """Return ``(all_local, outer_table_pairs)`` proving every subquery is shard-local."""
    outer_sql, subqueries = _extract_outer_and_subqueries(norm)
    outer_pairs, _ = _referenced_tables(outer_sql)
    if not subqueries:
        return True, outer_pairs
    outer_aliases: dict[str, str] = {}
    for table, alias in outer_pairs:
        outer_aliases[table] = table
        if alias:
            outer_aliases[alias] = table
    if not outer_aliases:
        return False, outer_pairs

    for sub in subqueries:
        sub_stripped = _strip_sql_quotes(sub)
        if _has_top_level_compound(sub) or _SUBQUERY_RE.search(sub_stripped):
            return False, outer_pairs
        sub_pairs, sub_tables = _referenced_tables(sub)
        if not sub_tables or sub_tables <= {'json_each'}:
            continue
        if not _tables_proven_shard_local(sub, sub_pairs):
            return False, outer_pairs
        span = _extract_where_span(sub)
        if span is None:
            return False, outer_pairs
        sub_where = sub[span[0]:span[1]]
        if _has_top_level_or(sub_where):
            return False, outer_pairs
        inner_aliases: dict[str, str] = {}
        for table, alias in sub_pairs:
            inner_aliases[table] = table
            if alias:
                inner_aliases[alias] = table
        correlated = False
        for conjunct in _split_top_level_and(sub_where):
            m = _COL_EQ_COL_RE.fullmatch(conjunct.strip())
            if not m:
                continue
            q1, c1, q2, c2 = (g.lower() if g else '' for g in m.groups())
            for inner_q, inner_c, outer_q, outer_c in ((q1, c1, q2, c2), (q2, c2, q1, c1)):
                if not outer_q or outer_q not in outer_aliases or outer_q in inner_aliases:
                    continue
                if inner_q and inner_q not in inner_aliases:
                    continue
                outer_table = outer_aliases[outer_q]
                expected_table = _SHARD_LOCAL_KEY_TABLES.get(inner_c)
                if expected_table is None:
                    continue
                if outer_c == inner_c:
                    correlated = True
                    break
                if expected_table == 'block_files' and outer_table == 'block_files' and outer_c == 'file_id':
                    correlated = True
                    break
                if outer_table == expected_table and outer_c == 'id':
                    correlated = True
                    break
            if correlated:
                break
        if not correlated:
            return False, outer_pairs
    return True, outer_pairs


_COMMA_JOIN_RE = re.compile(
    r'\bfrom\s+[a-z_][a-z0-9_]*(?:\s+(?:as\s+)?[a-z_][a-z0-9_]*)?\s*,',
    re.I,
)
_UNSAFE_JOIN_RE = re.compile(r'\b(?:cross|left|right|full|natural)\s+(?:outer\s+)?join\b', re.I)
_BETWEEN_RE = re.compile(r'\bbetween\b', re.I)
_JOIN_EQ_RE = re.compile(
    r'([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)\s*=\s*([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)',
    re.I,
)


def _is_shard_local_column_pair(table1: str, col1: str, table2: str, col2: str) -> bool:
    for ta, ca, tb, cb in ((table1, col1, table2, col2), (table2, col2, table1, col1)):
        expected = _SHARD_LOCAL_KEY_TABLES.get(ca)
        if expected is None:
            continue
        if cb == ca:
            return True
        if expected == 'block_files' and tb == 'block_files' and cb == 'file_id':
            return True
        if tb == expected and cb == 'id':
            return True
    return False


def _tables_proven_shard_local(norm: str, table_pairs: list[tuple[str, str]]) -> bool:
    """Return True iff every outer table reference is proven local to the same work shard."""
    outer_sql, _ = _extract_outer_and_subqueries(norm)
    stripped_outer = _strip_sql_quotes(outer_sql)
    if _COMMA_JOIN_RE.search(stripped_outer):
        return False
    outer_pairs, _ = _referenced_tables(outer_sql)
    if len(outer_pairs) <= 1:
        return True
    if _UNSAFE_JOIN_RE.search(stripped_outer):
        return False
    # Map each unique alias/table identifier to its node index; duplicate unqualified names fail closed.
    alias_to_node: dict[str, int] = {}
    node_tables: list[str] = []
    for idx, (table, alias) in enumerate(outer_pairs):
        ident = alias or table
        if ident in alias_to_node:
            return False
        alias_to_node[ident] = idx
        node_tables.append(table)
    # Extract ON clauses and top-level WHERE AND conjuncts to verify shard-key connectivity.
    parent = list(range(len(outer_pairs)))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[ra] = rb

    clauses: list[str] = []
    # Collect ON ... spans between JOIN and the next JOIN/WHERE/GROUP/ORDER/LIMIT/HAVING.
    for match in re.finditer(
        r'\bon\s+(.*?)(?=\b(?:inner\s+join|join|where|group\s+by|order\s+by|limit|having)\b|$)',
        stripped_outer,
        re.I,
    ):
        body = match.group(1).strip()
        if not body or _has_top_level_or(body) or _BETWEEN_RE.search(body):
            return False
        clauses.extend(_split_top_level_and(body))
    wspan = _extract_where_span(stripped_outer)
    if wspan is not None:
        wbody = stripped_outer[wspan[0]:wspan[1]]
        if _BETWEEN_RE.search(wbody):
            return False
        if not _has_top_level_or(wbody):
            clauses.extend(_split_top_level_and(wbody))

    for part in clauses:
        eq = _JOIN_EQ_RE.fullmatch(part.strip())
        if not eq:
            continue
        q1, c1, q2, c2 = (g.lower() for g in eq.groups())
        n1 = alias_to_node.get(q1)
        n2 = alias_to_node.get(q2)
        if n1 is None or n2 is None or n1 == n2:
            continue
        if _is_shard_local_column_pair(node_tables[n1], c1, node_tables[n2], c2):
            _union(n1, n2)

    roots = {_find(i) for i in range(len(outer_pairs))}
    return len(roots) == 1


def _referenced_tables(sql: str) -> tuple[list[tuple[str, str]], set[str]]:
    pairs: list[tuple[str, str]] = []
    names: set[str] = set()
    for match in _TABLE_REF_RE.finditer(sql):
        table = match.group(1).lower()
        alias = (match.group(2) or '').lower()
        if alias in _SQL_KEYWORDS:
            alias = ''
        pairs.append((table, alias))
        names.add(table)
    return pairs, names


class _StaticCursor:
    """Minimal cursor wrapper yielding already-fetched rows (``sqlite3.Row``)."""

    __slots__ = ('_rows', '_index', 'description')

    def __init__(self, rows: Sequence[Any], description: Any = None) -> None:
        self._rows = list(rows)
        self._index = 0
        self.description = description

    def fetchone(self):
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    def fetchall(self):
        rest = self._rows[self._index:]
        self._index = len(self._rows)
        return rest

    def fetchmany(self, size: int = 1):
        end = min(len(self._rows), self._index + max(0, size))
        chunk = self._rows[self._index:end]
        self._index = end
        return chunk

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def close(self) -> None:
        self._rows.clear()


def _make_single_value_row(col_name: str, value: Any) -> sqlite3.Row:
    escaped = col_name.replace('"', '""')
    with open_sqlite(':memory:') as mem:
        mem.row_factory = sqlite3.Row
        return mem.execute(f'SELECT ? AS "{escaped}"', (value,)).fetchone()


def _acquire_reader_lock(gen_root: Path):
    """Acquire shared ``LOCK_SH`` on ``readers.lock`` if present; refuse symlinks."""
    if gen_root.is_symlink():
        raise ValueError('Exact generations directory must be an ordinary directory.')
    lock_path = gen_root / 'readers.lock'
    if lock_path.is_symlink() or (lock_path.exists() and not _plain(lock_path)):
        raise ValueError('Exact readers lock must be an ordinary file.')
    if not lock_path.exists():
        return None
    lock_file = lock_path.open('rb')
    try:
        fcntl.flock(lock_file, fcntl.LOCK_SH)
    except BaseException:
        lock_file.close()
        raise
    return lock_file


def _release_reader_lock(lock_file) -> None:
    if lock_file is None or lock_file.closed:
        return
    try:
        fcntl.flock(lock_file, fcntl.LOCK_UN)
    finally:
        lock_file.close()


class ShardedConnection:
    """Read-only connection facade over a sharded exact generation.

    Holds a shared ``LOCK_SH`` on ``generations/readers.lock`` (opened read-only
    when present) so concurrent sync or compaction never deletes a shard referenced
    by this generation while the connection is open. Open SQLite shard handles are
    bounded by an LRU of ``MAX_OPEN_SHARDS`` to stay well below OS FD limits.
    """

    is_sharded = True

    def __init__(self, lib, active: Mapping[str, Any], *, _lock_file=None) -> None:
        self._lib = lib
        self._gen_root = generations_root(lib)
        self._state_key = str(Path(lib.state).resolve())
        self._lock_file = _lock_file
        self._closed = False
        self.row_factory = sqlite3.Row
        self._shards: OrderedDict[str, ClosingConnection] = OrderedDict()
        self._empty_db: ClosingConnection | None = None
        self._metadata_db: ClosingConnection | None = None

        if self._lock_file is None:
            self._lock_file = _acquire_reader_lock(self._gen_root)

        try:
            self.manifest = load_active_manifest(lib, active)
        except BaseException:
            self.close()
            raise

        self.generation: str = self.manifest['generation']
        self._works: dict[str, dict[str, Any]] = self.manifest['works']
        self.work_order: tuple[str, ...] = tuple(
            self.manifest.get('work_order') or list(self._works.keys())
        )

    @property
    def work_ids(self) -> tuple[str, ...]:
        return self.work_order

    def __enter__(self) -> ShardedConnection:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        while self._shards:
            _, conn = self._shards.popitem(last=False)
            conn.close()
        if self._empty_db is not None:
            self._empty_db.close()
            self._empty_db = None
        if self._metadata_db is not None:
            self._metadata_db.close()
            self._metadata_db = None
        _release_reader_lock(self._lock_file)
        self._lock_file = None

    def _ensure_open(self) -> None:
        if self._closed:
            raise sqlite3.ProgrammingError('Cannot operate on a closed exact index connection.')

    def shard_path(self, work_id: str) -> Path:
        entry = self._works.get(work_id)
        if entry is None:
            raise KeyError(f'Unknown work_id in generation {self.generation}: {work_id!r}')
        return self._gen_root / entry['shard_file']

    def shard_for_work(self, work_id: str) -> ClosingConnection:
        """Return a read-only SQLite connection for ``work_id`` using the bounded LRU."""
        self._ensure_open()
        cached = self._shards.get(work_id)
        if cached is not None:
            self._shards.move_to_end(work_id)
            return cached
        path = self.shard_path(work_id)
        if not _plain(path):
            raise ValueError(f'Exact shard is missing or not an ordinary file: {path.name}')
        conn = connect(path)
        self._shards[work_id] = conn
        self._shards.move_to_end(work_id)
        while len(self._shards) > MAX_OPEN_SHARDS:
            _, evicted = self._shards.popitem(last=False)
            evicted.close()
        return conn

    def open_standalone_shard(self, work_id: str) -> ClosingConnection:
        """Open a dedicated read-only shard connection (e.g. for TEMP views in HistoricalLibrary)."""
        self._ensure_open()
        path = self.shard_path(work_id)
        if not _plain(path):
            raise ValueError(f'Exact shard is missing or not an ordinary file: {path.name}')
        return connect(path)

    def iter_work_shards(
        self,
        work_ids: Sequence[str] | None = None,
    ) -> Iterator[tuple[str, ClosingConnection]]:
        self._ensure_open()
        targets = self.work_order if work_ids is None else tuple(wid for wid in work_ids if wid in self._works)
        for work_id in targets:
            yield work_id, self.shard_for_work(work_id)

    def _get_empty_db(self) -> ClosingConnection:
        self._ensure_open()
        if self._empty_db is None:
            conn = open_sqlite(':memory:')
            try:
                conn.row_factory = sqlite3.Row
                conn.executescript(SHARD_SCHEMA)
                self._populate_metadata(conn)
            except BaseException:
                conn.close()
                raise
            self._empty_db = conn
        return self._empty_db

    def _populate_metadata(self, conn: sqlite3.Connection) -> None:
        rows = [
            ('generation', self.generation),
            ('format', GENERATION_FORMAT),
        ]
        for key in ('block_format', 'index_version', 'structure_version', 'scripture_index_version'):
            val = self.manifest.get(key)
            if val is not None:
                rows.append((key, str(val)))
        conn.executemany('INSERT OR REPLACE INTO metadata VALUES(?,?)', rows)

    def _get_metadata_db(self) -> ClosingConnection:
        self._ensure_open()
        if self._metadata_db is None:
            conn = open_sqlite(':memory:')
            try:
                conn.row_factory = sqlite3.Row
                conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT)')
                self._populate_metadata(conn)
            except BaseException:
                conn.close()
                raise
            self._metadata_db = conn
        return self._metadata_db

    def _cache_owner(self, kind: str, entity_id: str, work_id: str) -> None:
        key = (self._state_key, self.generation, kind, entity_id)
        with _ROUTING_LOCK:
            _ROUTING_CACHE[key] = work_id
            _ROUTING_CACHE.move_to_end(key)
            while len(_ROUTING_CACHE) > _ROUTING_CACHE_MAX:
                _ROUTING_CACHE.popitem(last=False)

    def find_owner(self, kind: str, entity_id: str) -> str | None:
        """Locate the ``work_id`` owning an entity ID without scanning all tables."""
        self._ensure_open()
        if not isinstance(entity_id, str) or not entity_id:
            return None
        if kind == 'work':
            return entity_id if entity_id in self._works else None
        key = (self._state_key, self.generation, kind, entity_id)
        with _ROUTING_LOCK:
            cached = _ROUTING_CACHE.get(key)
            if cached is not None and cached in self._works:
                _ROUTING_CACHE.move_to_end(key)
                return cached
        if len(self.work_order) == 1:
            wid = self.work_order[0]
            if self._probe_shard(wid, kind, entity_id):
                self._cache_owner(kind, entity_id, wid)
                return wid
            return None
        # Fast hint from catalog.json for file_id and section-identities.json for section_id.
        hint_wid: str | None = None
        if kind == 'file':
            cat_file = self._lib._catalog().get('files', {}).get(entity_id)
            if isinstance(cat_file, Mapping):
                candidate = cat_file.get('work_id')
                if isinstance(candidate, str) and candidate in self._works:
                    hint_wid = candidate
        elif kind == 'section':
            reg = read_json(self._lib.state / 'section-identities.json', {})
            rec = reg.get('records', {}).get(entity_id) if isinstance(reg, Mapping) else None
            if isinstance(rec, Mapping):
                candidate = rec.get('work_id')
                if isinstance(candidate, str) and candidate in self._works:
                    hint_wid = candidate
        if hint_wid is not None and self._probe_shard(hint_wid, kind, entity_id):
            self._cache_owner(kind, entity_id, hint_wid)
            return hint_wid
        for wid in self.work_order:
            if wid == hint_wid:
                continue
            if self._probe_shard(wid, kind, entity_id):
                self._cache_owner(kind, entity_id, wid)
                return wid
        return None

    def _probe_shard(self, work_id: str, kind: str, entity_id: str) -> bool:
        sdb = self.shard_for_work(work_id)
        if kind == 'section':
            sql = 'SELECT 1 FROM sections WHERE id=? LIMIT 1'
        elif kind == 'passage':
            sql = 'SELECT 1 FROM passages WHERE id=? LIMIT 1'
        elif kind == 'unit':
            sql = 'SELECT 1 FROM reading_units WHERE id=? LIMIT 1'
        elif kind == 'outline':
            sql = 'SELECT 1 FROM outline_nodes WHERE id=? LIMIT 1'
        elif kind == 'file':
            sql = 'SELECT 1 FROM block_files WHERE file_id=? LIMIT 1'
        elif kind == 'block':
            sql = 'SELECT 1 FROM blocks WHERE id=? LIMIT 1'
        else:
            return False
        row = sdb.execute(sql, (entity_id,)).fetchone()
        if row is not None:
            return True
        # Fallback for test fixtures that insert blocks/unit_blocks without block_files or reading_units.
        if kind == 'file':
            return sdb.execute('SELECT 1 FROM blocks WHERE file_id=? LIMIT 1', (entity_id,)).fetchone() is not None
        if kind == 'unit':
            return sdb.execute('SELECT 1 FROM unit_blocks WHERE unit_id=? LIMIT 1', (entity_id,)).fetchone() is not None
        if kind == 'block':
            return sdb.execute('SELECT 1 FROM unit_blocks WHERE block_id=? LIMIT 1', (entity_id,)).fetchone() is not None
        return False

    def search_passages_fts(
        self,
        phrases: Sequence[str],
        *,
        eligible_works: Sequence[str] | None = None,
        text_type: str | None = None,
        subject: str | None = None,
        form: str | None = None,
        limit: int = 400,
    ) -> list[sqlite3.Row]:
        """Run FTS5 search across shards with exact corpus-wide BM25 ranking."""
        self._ensure_open()
        if not phrases or limit <= 0 or not self.work_order:
            return []
        totals = self.manifest['totals']
        global_n = totals['passages']
        if global_n <= 0:
            return []
        global_tokens = totals['fts_total_tokens']
        global_avgdl = (global_tokens / global_n) if global_tokens > 0 else 1.0
        eligible_set = (
            set(self.work_order)
            if eligible_works is None
            else (set(eligible_works) & set(self._works))
        )
        if not eligible_set:
            return []

        full_expr = ' OR '.join(phrases)
        cand_parts = [
            'SELECT p.rowid AS _fts_rowid, ds.sz AS _fts_sz '
            'FROM passage_fts '
            'JOIN passages p ON p.rowid = passage_fts.rowid '
            'JOIN passage_fts_docsize ds ON ds.id = p.rowid '
            'WHERE passage_fts MATCH ? AND p.boilerplate=0'
        ]
        filter_args: list[Any] = []
        if text_type:
            cand_parts.append(
                " AND (COALESCE(json_extract(p.data,'$.text_type'),'unknown')=?"
                " OR EXISTS (SELECT 1 FROM json_each(p.data,'$.text_types') WHERE value=?))"
            )
            filter_args.extend([text_type, text_type])
        if subject:
            cand_parts.append(
                ' AND EXISTS (SELECT 1 FROM facets f '
                'WHERE f.target_id IN (p.work_id,p.section_id) '
                'AND f.facet=? AND f.value=? COLLATE NOCASE)'
            )
            filter_args.extend(['subjects', subject])
        if form:
            cand_parts.append(
                ' AND EXISTS (SELECT 1 FROM facets f '
                'WHERE f.target_id IN (p.work_id,p.section_id) '
                'AND f.facet=? AND f.value=? COLLATE NOCASE)'
            )
            filter_args.extend(['forms', form])
        cand_sql = ''.join(cand_parts)

        multi_phrase = len(phrases) > 1
        needs_facets = bool(subject or form)
        global_nhit = [0] * len(phrases)
        # Keep only compact scoring inputs until global IDF totals are complete;
        # full passage rows are hydrated only for the final top-`limit` winners.
        candidates: list[tuple[int, int, int, dict[int, float]]] = []

        for work_index, work_id in enumerate(self.work_order):
            wmeta = self._works[work_id]
            n_s = wmeta['passages']
            if n_s <= 0:
                continue
            can_return = work_id in eligible_set and (
                not needs_facets or wmeta.get('has_facets', True)
            )
            # For single-phrase queries, global IDF is a single positive scalar across all hits,
            # so ineligible shards cannot alter relative ranking order.
            if not multi_phrase and not can_return:
                continue

            sdb = self.shard_for_work(work_id)
            if sdb.execute(
                'SELECT 1 FROM passage_fts WHERE passage_fts MATCH ? LIMIT 1',
                (full_expr,),
            ).fetchone() is None:
                continue

            if not can_return:
                for pi, phrase in enumerate(phrases):
                    global_nhit[pi] += int(
                        sdb.execute(
                            'SELECT count(*) FROM passage_fts WHERE passage_fts MATCH ?',
                            (phrase,),
                        ).fetchone()[0]
                    )
                continue

            tokens_s = wmeta['fts_total_tokens']
            avgdl_s = (tokens_s / n_s) if tokens_s > 0 else 1.0
            cand_dl: dict[int, int] = {
                int(row[0]): decode_docsize_tokens(row[1])
                for row in sdb.execute(cand_sql, [full_expr, *filter_args])
            }
            freqs_by_doc: dict[int, dict[int, float]] = {}

            for pi, phrase in enumerate(phrases):
                if not cand_dl:
                    if multi_phrase:
                        global_nhit[pi] += int(
                            sdb.execute(
                                'SELECT count(*) FROM passage_fts WHERE passage_fts MATCH ?',
                                (phrase,),
                            ).fetchone()[0]
                        )
                    continue
                pm = sdb.execute(
                    'SELECT rowid, bm25(passage_fts, 1, 2, 1) FROM passage_fts WHERE passage_fts MATCH ?',
                    (phrase,),
                ).fetchall()
                nhit_s = len(pm)
                global_nhit[pi] += nhit_s
                if nhit_s == 0:
                    continue
                idf_s = _fts5_idf(n_s, nhit_s)
                for rowid_val, score_s in pm:
                    rid = int(rowid_val)
                    dl = cand_dl.get(rid)
                    if dl is not None:
                        freq = _invert_bm25_freq(float(score_s), idf_s, dl, avgdl_s)
                        if freq > 0.0:
                            freqs_by_doc.setdefault(rid, {})[pi] = freq

            for rid, dl in cand_dl.items():
                pfreqs = freqs_by_doc.get(rid)
                if pfreqs:
                    candidates.append((work_index, rid, dl, pfreqs))

        if not candidates:
            return []

        global_idfs = [_fts5_idf(global_n, nh) if nh > 0 else 0.0 for nh in global_nhit]

        def _scored_items() -> Iterator[tuple[float, int, int]]:
            for work_index, rid, dl, pfreqs in candidates:
                k_term = 1.2 * (0.25 + 0.75 * dl / global_avgdl)
                score = -sum(
                    global_idfs[pi] * (freq * 2.2) / (freq + k_term)
                    for pi, freq in pfreqs.items()
                )
                yield (score, work_index, rid)

        winners = heapq.nsmallest(limit, _scored_items())
        rids_by_work: dict[int, list[int]] = {}
        for _score, work_index, rid in winners:
            rids_by_work.setdefault(work_index, []).append(rid)

        hydrated: dict[tuple[int, int], sqlite3.Row] = {}
        for work_index, rids in rids_by_work.items():
            sdb = self.shard_for_work(self.work_order[work_index])
            for offset in range(0, len(rids), 500):
                batch = rids[offset:offset + 500]
                placeholders = ','.join('?' * len(batch))
                for row in sdb.execute(
                    f'SELECT rowid AS _fts_rowid, * FROM passages WHERE rowid IN ({placeholders})',
                    batch,
                ):
                    hydrated[(work_index, int(row['_fts_rowid']))] = row

        return [
            hydrated[(work_index, rid)]
            for _score, work_index, rid in winners
            if (work_index, rid) in hydrated
        ]

    def _route_single_shard(
        self,
        sql: str,
        params: Sequence[Any],
        table_pairs: list[tuple[str, str]],
    ) -> tuple[bool, str | None]:
        """Return ``(routed, work_id_or_None)`` if ``sql`` targets a single work/entity."""
        span = _extract_where_span(sql)
        if span is None:
            return False, None
        where_start, where_end = span
        where_body = sql[where_start:where_end]
        if _has_top_level_or(where_body):
            return False, None
        base_qmarks = _count_qmarks(sql[:where_start])
        alias_to_table: dict[str, str] = {}
        primary_table = table_pairs[0][0] if table_pairs else ''
        for table, alias in table_pairs:
            alias_to_table[table] = table
            if alias:
                alias_to_table[alias] = table

        offset_q = base_qmarks
        entity_fallback: tuple[str, Any] | None = None
        for part in _split_top_level_and(where_body):
            q_in_part = _count_qmarks(part)
            if q_in_part == 1 and offset_q < len(params):
                val = params[offset_q]
                if _WORK_ID_CONJUNCT_RE.fullmatch(part):
                    return True, val if isinstance(val, str) and val in self._works else None
                id_match = _ID_CONJUNCT_RE.fullmatch(part)
                if id_match:
                    qualifier = (id_match.group(1) or '').lower()
                    target_table = alias_to_table.get(qualifier, primary_table) if qualifier else primary_table
                    if target_table == 'works':
                        return True, val if isinstance(val, str) and val in self._works else None
                    if entity_fallback is None:
                        kind_map = {
                            'sections': 'section',
                            'passages': 'passage',
                            'reading_units': 'unit',
                            'outline_nodes': 'outline',
                            'blocks': 'block',
                        }
                        entity_kind = kind_map.get(target_table)
                        if entity_kind is not None:
                            entity_fallback = (entity_kind, val)
                elif entity_fallback is None:
                    if _SECTION_ID_CONJUNCT_RE.fullmatch(part):
                        entity_fallback = ('section', val)
                    elif _UNIT_ID_CONJUNCT_RE.fullmatch(part):
                        entity_fallback = ('unit', val)
                    elif _FILE_ID_CONJUNCT_RE.fullmatch(part):
                        entity_fallback = ('file', val)
                    elif _BLOCK_ID_CONJUNCT_RE.fullmatch(part):
                        entity_fallback = ('block', val)
            offset_q += q_in_part
        if entity_fallback is not None:
            kind, val = entity_fallback
            return True, self.find_owner(kind, val) if isinstance(val, str) else None
        return False, None

    def execute(self, sql: str, params: Any = ()):
        """Execute a read-only SQL query across the sharded exact generation."""
        self._ensure_open()
        norm = ' '.join(sql.split())
        lower = norm.lower()
        table_pairs, table_names = _referenced_tables(norm)

        if 'sqlite_master' in table_names or 'sqlite_schema' in table_names:
            target = self.shard_for_work(self.work_order[0]) if self.work_order else self._get_empty_db()
            return target.execute(sql, params)
        if table_names == {'metadata'}:
            return self._get_metadata_db().execute(sql, params)
        if not self.work_order:
            return self._get_empty_db().execute(sql, params)
        if len(self.work_order) == 1:
            return self.shard_for_work(self.work_order[0]).execute(sql, params)

        stripped = _strip_sql_quotes(norm)
        stripped_lower = stripped.lower()
        has_compound = _has_top_level_compound(norm)
        has_subquery = bool(_SUBQUERY_RE.search(stripped))
        is_cte = stripped_lower.lstrip().startswith('with ')
        tables_local = _tables_proven_shard_local(norm, table_pairs)
        if not has_compound and not is_cte and tables_local and isinstance(params, (tuple, list)):
            can_route = True
            routing_tables = table_pairs
            if has_subquery:
                can_route, routing_tables = _subqueries_are_shard_local(norm)
            if can_route:
                routed, owner = self._route_single_shard(norm, params, routing_tables)
                if routed:
                    if owner is None:
                        return self._get_empty_db().execute(sql, params)
                    return self.shard_for_work(owner).execute(sql, params)

        # Aggregate COUNT / SUM across all shards without GROUP BY, DISTINCT, LIMIT, subqueries, CTEs, cross-work joins, or compound ops.
        agg_match = (
            _SINGLE_AGG_RE.match(norm)
            if (
                not has_compound
                and not has_subquery
                and not is_cte
                and tables_local
                and not _WINDOW_RE.search(stripped)
            )
            else None
        )
        if (
            agg_match
            and not _COMPLEX_CLAUSE_RE.search(stripped)
            and not re.search(r'\bdistinct\b', stripped[:agg_match.end()], re.I)
        ):
            func = agg_match.group(1).lower()
            total = 0
            any_non_null = False
            col_name = func
            for work_id in self.work_order:
                cur = self.shard_for_work(work_id).execute(sql, params)
                if cur.description:
                    col_name = cur.description[0][0]
                row = cur.fetchone()
                if row is not None and row[0] is not None:
                    total += row[0]
                    any_non_null = True
            value = total if (func == 'count' or any_non_null) else None
            return _StaticCursor([_make_single_value_row(col_name, value)])

        # Simple multi-shard SELECT (no aggregates, windows, subqueries, CTEs, cross-work joins, GROUP/ORDER/LIMIT/HAVING, or compound ops).
        if (
            not has_compound
            and not has_subquery
            and not is_cte
            and tables_local
            and not _has_aggregate_func(norm)
            and not _WINDOW_RE.search(stripped)
            and not _COMPLEX_CLAUSE_RE.search(stripped)
        ):
            distinct = lower.startswith('select distinct ')
            rows: list[Any] = []
            seen: set[tuple[Any, ...]] = set()
            description = None
            for work_id in self.work_order:
                cur = self.shard_for_work(work_id).execute(sql, params)
                if description is None:
                    description = cur.description
                for row in cur.fetchall():
                    if distinct:
                        key = tuple(row)
                        if key in seen:
                            continue
                        seen.add(key)
                    rows.append(row)
            return _StaticCursor(rows, description=description)

        # General multi-shard fallback: copy only referenced tables into an in-memory SQLite DB.
        needed = [t for t in _EXACT_TABLES if t in table_names]
        with open_sqlite(':memory:') as mem:
            mem.row_factory = sqlite3.Row
            mem.executescript(SHARD_SCHEMA)
            self._populate_metadata(mem)
            for table in needed:
                for work_id in self.work_order:
                    shard_rows = self.shard_for_work(work_id).execute(f'SELECT * FROM "{table}"').fetchall()
                    if shard_rows:
                        placeholders = ','.join('?' for _ in shard_rows[0])
                        mem.executemany(
                            f'INSERT INTO "{table}" VALUES({placeholders})',
                            [tuple(r) for r in shard_rows],
                        )
            cur = mem.execute(sql, params)
            return _StaticCursor(cur.fetchall(), description=cur.description)


class _LockedShardConnection:
    """Read-only single-shard connection that holds ``readers.lock`` until closed."""

    def __init__(self, shard_path: Path, lock_file) -> None:
        self._lock_file = lock_file
        try:
            self._conn = connect(shard_path)
        except BaseException:
            _release_reader_lock(self._lock_file)
            self._lock_file = None
            raise

    def __getattr__(self, name: str):
        return getattr(self._conn, name)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def close(self) -> None:
        try:
            self._conn.close()
        finally:
            _release_reader_lock(self._lock_file)
            self._lock_file = None


def _acquire_active_under_reader_lock(lib) -> tuple[dict[str, Any], Any]:
    """Read ``current.json`` pinned under ``LOCK_SH`` for sharded generations.

    If ``readers.lock`` did not yet exist on the first check (e.g. a concurrent
    first sharded publish created ``readers.lock`` before switching
    ``current.json``), acquire ``LOCK_SH`` and re-read ``current.json`` so any
    sharded pointer is pinned under an active shared lock before opening shards.
    """
    gen_root = generations_root(lib)
    lock_file = _acquire_reader_lock(gen_root)
    try:
        active = lib._active()
        if not active:
            raise ValueError('No index yet. Run library sync.')
        if is_sharded_active(active) and lock_file is None:
            lock_file = _acquire_reader_lock(gen_root)
            active = lib._active()
            if not active:
                raise ValueError('No index yet. Run library sync.')
        return active, lock_file
    except BaseException:
        _release_reader_lock(lock_file)
        raise


def open_work_shard_connection(lib, work_id: str):
    """Open a read-only SQLite connection scoped to ``work_id`` (safe for TEMP views)."""
    gen_root = generations_root(lib)
    active, lock_file = _acquire_active_under_reader_lock(lib)
    try:
        if not is_sharded_active(active):
            conn = connect(gen_root / active['database'])
            _release_reader_lock(lock_file)
            return conn
        manifest = load_active_manifest(lib, active)
        entry = manifest['works'].get(work_id)
        if entry is None:
            raise ValueError(f'Unknown book in exact generation: {work_id}')
        path = gen_root / entry['shard_file']
        if not _plain(path):
            raise ValueError(f'Exact shard is missing or not an ordinary file: {path.name}')
        # Ownership of lock_file transfers to _LockedShardConnection.
        return _LockedShardConnection(path, lock_file)
    except BaseException:
        _release_reader_lock(lock_file)
        raise


def open_exact_db(lib):
    """Open the active exact index (sharded or legacy monolithic) read-only.

    Acquires ``LOCK_SH`` on ``generations/readers.lock`` (re-acquiring and
    re-reading ``current.json`` if a first sharded publish raced with the check)
    so concurrent retention cannot prune the resolved generation mid-open.
    """
    gen_root = generations_root(lib)
    active, lock_file = _acquire_active_under_reader_lock(lib)
    try:
        if is_sharded_active(active):
            # Ownership of lock_file transfers to ShardedConnection.
            return ShardedConnection(lib, active, _lock_file=lock_file)
        conn = connect(gen_root / active['database'])
        _release_reader_lock(lock_file)
        return conn
    except BaseException:
        _release_reader_lock(lock_file)
        raise


def resolve_work_db(db, work_id: str):
    """Return the native SQLite connection for ``work_id`` (or ``None`` if absent)."""
    if isinstance(db, ShardedConnection):
        return db.shard_for_work(work_id) if work_id in db._works else None
    return db


def resolve_entity_db(db, kind: str, entity_id: str):
    """Return the native SQLite connection owning ``entity_id`` (or ``None`` if absent)."""
    if isinstance(db, ShardedConnection):
        owner = db.find_owner(kind, entity_id)
        return db.shard_for_work(owner) if owner is not None else None
    return db


_MAX_SCRIPTURE_LIMIT = 500
_MAX_BOOK_FILTER_CHARS = 500
_SCRIPTURE_SOURCE_KINDS = frozenset({'heading', 'paragraph'})
_UNAVAILABLE_SCRIPTURE_LOCATOR = {
    'type': None,
    'value': None,
    'display': '',
    'verified': False,
    'origin': 'unavailable',
    'origin_label': 'Unavailable',
    'rung': 'unavailable',
    'ladder_reason': (
        'Locator rung unavailable: no printed page, page witness, standard reference, '
        'or chapter/section heading is available.'
    ),
    'evidence': '',
}


def _norm_filter_text(value: str) -> str:
    return ''.join(
        ch for ch in unicodedata.normalize('NFKD', value).casefold()
        if not unicodedata.combining(ch)
    )


def _validate_book_filter(book: str | None) -> str | None:
    if book is None:
        return None
    if not isinstance(book, str):
        raise ValueError('Book filter must be a string.')
    try:
        book.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError('Book filter must contain valid UTF-8 text.') from None
    if any((ord(ch) < 32 and ch != '\t') or ord(ch) == 127 for ch in book):
        raise ValueError('Book filter cannot contain control characters.')
    cleaned = ' '.join(book.split()).strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_BOOK_FILTER_CHARS:
        raise ValueError(f'Book filter must be at most {_MAX_BOOK_FILTER_CHARS} characters.')
    return cleaned


def _has_scripture_refs_table(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scripture_refs' LIMIT 1"
        ).fetchone()
        is not None
    )


def _scripture_refs_columns(conn: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in conn.execute('PRAGMA table_info(scripture_refs)')}


def _format_text_type_label(text_type: str) -> str:
    return text_type.replace('_', ' ').capitalize()


def _resolve_match_text_type(
    conn: sqlite3.Connection,
    work_id: str,
    section_id: str,
    block_id: str,
    passage_id: str | None,
    *,
    live_edits: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    section_tt_cache: dict[str, tuple[str, str]],
    passage_tt_cache: dict[str, tuple[str, str]],
    block_tt_cache: dict[str, str],
    passage_seg_cache: dict[str, dict[str, tuple[str, str]]],
) -> tuple[str, str]:
    """Return normalized ``(text_type, text_type_status)`` for a Scripture match block."""
    from . import block_records, passage_segments
    from .passage_segments import TEXT_TYPES

    valid_types = frozenset(TEXT_TYPES)

    if live_edits and passage_id:
        if passage_id not in passage_seg_cache:
            seg_map: dict[str, tuple[str, str]] = {}
            seg_ev = live_edits.get((passage_id, 'segments'))
            if isinstance(seg_ev, Mapping) and isinstance(seg_ev.get('value'), list):
                prow = conn.execute(
                    'SELECT first_ordinal, last_ordinal FROM passages WHERE id=? AND work_id=? LIMIT 1',
                    (passage_id, work_id),
                ).fetchone()
                if prow is not None:
                    p_blocks = block_records.blocks_in_range(conn, work_id, prow[0], prow[1])
                    try:
                        segs = passage_segments.segments_for_passage(passage_id, live_edits, p_blocks)
                    except (ValueError, KeyError, TypeError):
                        segs = []
                    for seg in segs:
                        cand_tt = str(seg.get('text_type') or '').strip()
                        ev = seg.get('event')
                        ev_status = str((ev if isinstance(ev, Mapping) else seg_ev).get('status') or 'provisional')
                        if cand_tt in valid_types:
                            for sb in seg.get('blocks') or ():
                                if isinstance(sb, Mapping):
                                    sb_id = str(sb.get('id') or '').strip()
                                    if sb_id:
                                        seg_map[sb_id] = (cand_tt, ev_status)
            passage_seg_cache[passage_id] = seg_map

        seg_hit = passage_seg_cache[passage_id].get(block_id)
        if seg_hit is not None:
            return seg_hit

        p_tt_ev = live_edits.get((passage_id, 'text_type'))
        if isinstance(p_tt_ev, Mapping):
            cand_tt = str(p_tt_ev.get('value') or '').strip()
            if cand_tt in valid_types:
                return cand_tt, str(p_tt_ev.get('status') or 'provisional')

    if live_edits and section_id:
        s_tt_ev = live_edits.get((section_id, 'text_type'))
        if isinstance(s_tt_ev, Mapping):
            cand_tt = str(s_tt_ev.get('value') or '').strip()
            if cand_tt in valid_types:
                return cand_tt, str(s_tt_ev.get('status') or 'provisional')

    if block_id not in block_tt_cache:
        blk = block_records.block_by_id(conn, work_id, block_id)
        blk_tt = str((blk or {}).get('text_type') or '').strip()
        block_tt_cache[block_id] = blk_tt if blk_tt in valid_types else ''
    blk_tt = block_tt_cache[block_id]

    p_tt = ''
    p_status = 'unknown'
    if passage_id:
        if passage_id not in passage_tt_cache:
            prow = conn.execute(
                'SELECT data FROM passages WHERE id=? AND work_id=? LIMIT 1',
                (passage_id, work_id),
            ).fetchone()
            parsed_tt = ''
            parsed_status = 'unknown'
            if prow is not None and prow[0]:
                try:
                    pdata = json.loads(prow[0])
                    if isinstance(pdata, Mapping):
                        cand = str(pdata.get('text_type') or '').strip()
                        if cand in valid_types:
                            parsed_tt = cand
                        parsed_status = str(pdata.get('text_type_status') or 'unknown')
                except (ValueError, TypeError):
                    pass
            passage_tt_cache[passage_id] = (parsed_tt, parsed_status)
        p_tt, p_status = passage_tt_cache[passage_id]

    s_tt = ''
    s_status = 'unknown'
    if section_id:
        if section_id not in section_tt_cache:
            bs_row = conn.execute(
                'SELECT text_type FROM block_sections WHERE section_id=? AND work_id=? LIMIT 1',
                (section_id, work_id),
            ).fetchone()
            cand_s = str(bs_row[0] or '').strip() if bs_row is not None else ''
            if cand_s not in valid_types:
                srow = conn.execute(
                    'SELECT data FROM sections WHERE id=? AND work_id=? LIMIT 1',
                    (section_id, work_id),
                ).fetchone()
                if srow is not None and srow[0]:
                    try:
                        sdata = json.loads(srow[0])
                        if isinstance(sdata, Mapping):
                            bib = sdata.get('bibliography')
                            if isinstance(bib, Mapping) and bib.get('type') == 'scripture':
                                cand_s = 'scripture'
                    except (ValueError, TypeError):
                        pass
            section_tt_cache[section_id] = (cand_s if cand_s in valid_types else '', 'unknown')
        s_tt, s_status = section_tt_cache[section_id]

    resolved_tt = blk_tt or p_tt or s_tt or 'unknown'
    if resolved_tt not in valid_types:
        resolved_tt = 'unknown'
    resolved_status = p_status if p_tt == resolved_tt else (s_status if s_tt == resolved_tt else 'unknown')
    if resolved_tt == 'unknown':
        resolved_status = 'unknown'
    return resolved_tt, resolved_status


def _group_matches_by_text_type(matches: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    from .passage_segments import TEXT_TYPES

    order_map = {tt: idx for idx, tt in enumerate(TEXT_TYPES)}
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for match in matches:
        tt = str(match.get('text_type') or 'unknown')
        grouped.setdefault(tt, []).append(match)
    ordered_keys = sorted(grouped.keys(), key=lambda tt: (order_map.get(tt, len(TEXT_TYPES)), tt))
    groups_out: list[dict[str, Any]] = []
    for tt in ordered_keys:
        grp_matches = list(grouped[tt])
        groups_out.append({
            'text_type': tt,
            'text_type_label': _format_text_type_label(tt),
            'match_count': len(grp_matches),
            'explicit_count': sum(1 for m in grp_matches if m.get('resolution_kind') == 'explicit'),
            'inferred_count': sum(1 for m in grp_matches if m.get('resolution_kind') == 'inferred'),
            'matches': grp_matches,
        })
    return groups_out


def _decode_scripture_locator(raw_json: Any) -> dict[str, Any]:
    if not isinstance(raw_json, str) or not raw_json.strip():
        return dict(_UNAVAILABLE_SCRIPTURE_LOCATOR)
    try:
        parsed = json.loads(raw_json)
    except (ValueError, TypeError):
        return dict(_UNAVAILABLE_SCRIPTURE_LOCATOR)
    if not isinstance(parsed, dict):
        return dict(_UNAVAILABLE_SCRIPTURE_LOCATOR)
    return parsed


def _work_matches_book_filter(work_id: str, title: str, book_filter: str | None) -> bool:
    if book_filter is None:
        return True
    if book_filter == work_id:
        return True
    return _norm_filter_text(book_filter) in _norm_filter_text(title)


def _build_file_currency_map(
    wdata: Mapping[str, Any],
    cat_files: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    lookup: dict[str, dict[str, Any]] = {}
    raw_files = wdata.get('files')
    if isinstance(raw_files, list):
        for item in raw_files:
            if isinstance(item, Mapping) and isinstance(item.get('id'), str):
                lookup[item['id']] = dict(item)
    if isinstance(cat_files, Mapping):
        work_id = wdata.get('id')
        for fid, item in cat_files.items():
            if (
                isinstance(fid, str)
                and isinstance(item, Mapping)
                and (work_id is None or item.get('work_id') == work_id)
                and fid not in lookup
            ):
                lookup[fid] = dict(item)
    return lookup


def _is_source_file_current(
    file_id: str | None,
    file_lookup: Mapping[str, Mapping[str, Any]],
    cache: dict[str, bool],
) -> bool:
    if not file_id or file_id not in file_lookup:
        return True
    if file_id in cache:
        return cache[file_id]
    frec = file_lookup[file_id]
    path_str = frec.get('path')
    if not isinstance(path_str, str) or not path_str:
        cache[file_id] = False
        return False
    try:
        st = Path(path_str).stat()
    except OSError:
        cache[file_id] = False
        return False
    is_current = st.st_size == frec.get('size') and st.st_mtime_ns == frec.get('mtime_ns')
    cache[file_id] = is_current
    return is_current


def _resolve_live_match_locator(
    lib,
    conn: sqlite3.Connection,
    work_id: str,
    work_data: Mapping[str, Any],
    section_id: str,
    block_id: str,
    passage_id: str | None,
    *,
    section_cache: dict[str, dict[str, Any]],
    file_lookup: Mapping[str, Mapping[str, Any]],
    live_edits: Mapping[tuple[str, str], Mapping[str, Any]],
    fallback_locator_json: Any,
) -> dict[str, Any]:
    from . import block_records, citations

    blk = block_records.block_by_id(conn, work_id, block_id)
    if blk is None:
        return _decode_scripture_locator(fallback_locator_json)

    if section_id not in section_cache:
        srow = conn.execute(
            'SELECT title, data FROM sections WHERE id=? AND work_id=?',
            (section_id, work_id),
        ).fetchone()
        sec_data: dict[str, Any] = {}
        if srow is not None:
            try:
                parsed = json.loads(srow[1]) if srow[1] else {}
                if isinstance(parsed, dict):
                    sec_data = parsed
            except (ValueError, TypeError):
                sec_data = {}
            sec_data.setdefault('title', srow[0] or '')
        sec_data.setdefault('id', section_id)
        section_cache[section_id] = sec_data
    sec_data = section_cache[section_id]
    if not sec_data.get('structure_role') and blk.get('structure_role'):
        sec_data = {**sec_data, 'structure_role': blk['structure_role']}

    section_event, sb = citations._annotation(live_edits, section_id, sec_data.get('source_bibliography'))
    if passage_id:
        passage_bib = live_edits.get((passage_id, 'bibliography'))
        if passage_bib:
            section_event, sb = citations._annotation(live_edits, passage_id, section_event)

    field_events = section_event.get('field_events', {}) if isinstance(section_event, Mapping) else {}
    std_ref_event = field_events.get('standard_reference', section_event) if isinstance(field_events, Mapping) else section_event
    if not isinstance(std_ref_event, Mapping):
        std_ref_event = {}

    witness_targets: list[tuple[str, str]] = []
    if passage_id:
        witness_targets.append(('passage', passage_id))
    urow = conn.execute('SELECT unit_id FROM unit_blocks WHERE block_id=? LIMIT 1', (block_id,)).fetchone()
    if urow is not None and isinstance(urow[0], str) and urow[0]:
        witness_targets.append(('unit', urow[0]))
    if section_id:
        witness_targets.append(('section', section_id))

    source_hashes: dict[str, Any] = {}
    fid = blk.get('file_id')
    if isinstance(fid, str) and fid in file_lookup:
        sha = file_lookup[fid].get('sha256')
        if sha:
            source_hashes[fid] = sha

    locator_warnings: list[str] = []
    return citations.resolve_locator_ladder(
        lib,
        [blk],
        sec_data,
        bib_locator=sb.get('locator') if isinstance(sb, Mapping) else None,
        bib_standard_reference=sb.get('standard_reference') if isinstance(sb, Mapping) else None,
        bib_standard_reference_verified=citations._verified(section_event, 'standard_reference'),
        bib_standard_reference_evidence=str(std_ref_event.get('evidence') or ''),
        warnings=locator_warnings,
        work_id=work_id,
        edition_id=work_data.get('edition_id'),
        source_hashes=source_hashes,
        witness_targets=witness_targets,
        work=work_data,
        edits=live_edits,
    )


def _collect_work_scripture_matches(
    conn: sqlite3.Connection,
    work_id: str,
    spans: Sequence[Mapping[str, Any]],
    *,
    source_kind: str | None,
    resolution_kind_filter: str = 'all',
    text_type_filter: str | None = None,
    limit: int,
    file_lookup: Mapping[str, Mapping[str, Any]],
    probe_only: bool = False,
    lib: Any = None,
    work_data: Mapping[str, Any] | None = None,
    live_edits: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], bool, int]:
    from . import block_records, bookshare_links

    cols = _scripture_refs_columns(conn)
    has_inferred_cols = {'inferred_from_ref', 'inferred_from_block_id', 'inferred_from_heading'}.issubset(cols)
    has_chain_col = 'inferred_chain_block_ids' in cols
    inferred_select = (
        's.inferred_from_ref, s.inferred_from_block_id, s.inferred_from_heading'
        if has_inferred_cols
        else 'NULL AS inferred_from_ref, NULL AS inferred_from_block_id, NULL AS inferred_from_heading'
    )
    chain_select = (
        's.inferred_chain_block_ids'
        if has_chain_col
        else 'NULL AS inferred_chain_block_ids'
    )
    sql = (
        'SELECT s.id, s.work_id, s.section_id, s.block_id, s.ordinal, s.source_kind, '
        's.resolution_kind, s.raw_text, s.normalized_ref, s.book_code, '
        's.start_chapter, s.start_verse, s.end_chapter, s.end_verse, '
        f's.start_key, s.end_key, s.open_ended, s.locator_json, {inferred_select}, '
        f'b.file_id, {chain_select} '
        'FROM scripture_refs s '
        'LEFT JOIN blocks b ON b.id = s.block_id '
        'WHERE s.work_id = ? AND s.book_code = ? AND s.start_key <= ? AND s.end_key >= ?'
    )
    if source_kind is not None:
        sql += ' AND s.source_kind = ?'
    if resolution_kind_filter in ('explicit', 'inferred'):
        sql += ' AND s.resolution_kind = ?'

    seen_ids: set[str] = set()
    candidate_rows: list[tuple[tuple[Any, ...], tuple[str, ...]]] = []
    all_dep_ids: set[str] = set()
    file_currency_cache: dict[str, bool] = {}
    stale_skipped = 0

    for span in spans:
        params: list[Any] = [
            work_id,
            span['book_code'],
            span['end_key'],
            span['start_key'],
        ]
        if source_kind is not None:
            params.append(source_kind)
        if resolution_kind_filter in ('explicit', 'inferred'):
            params.append(resolution_kind_filter)
        for row in conn.execute(sql, params):
            row_id = row[0]
            if row_id in seen_ids:
                continue
            seen_ids.add(row_id)
            file_id = row[21]
            if not _is_source_file_current(file_id, file_lookup, file_currency_cache):
                stale_skipped += 1
                continue
            dep_ids: list[str] = []
            raw_chain = row[22]
            if has_chain_col and isinstance(raw_chain, str) and raw_chain.strip():
                try:
                    parsed_chain = json.loads(raw_chain)
                    if isinstance(parsed_chain, list):
                        for item in parsed_chain:
                            if isinstance(item, str) and item and item not in dep_ids:
                                dep_ids.append(item)
                except (ValueError, TypeError):
                    pass
            inferred_block_id = row[19] if has_inferred_cols else None
            if isinstance(inferred_block_id, str) and inferred_block_id and inferred_block_id not in dep_ids:
                dep_ids.append(inferred_block_id)
            all_dep_ids.update(dep_ids)
            candidate_rows.append((row, tuple(dep_ids)))

    # For pre-v3 shards lacking inferred_chain_block_ids, walk upstream inferred_from_block_id
    # links across scripture_refs with cycle/depth protection so chained anchors still verify cleanly.
    if not has_chain_col and has_inferred_cols and all_dep_ids:
        legacy_upstream: dict[str, list[str]] = {}
        frontier = set(all_dep_ids)
        visited_blocks: set[str] = set()
        for _depth in range(16):
            pending = sorted(frontier - visited_blocks)
            if not pending:
                break
            visited_blocks.update(pending)
            next_frontier: set[str] = set()
            for offset in range(0, len(pending), 500):
                chunk = pending[offset:offset + 500]
                placeholders = ','.join('?' for _ in chunk)
                for blk_id, anc_id in conn.execute(
                    f'SELECT block_id, inferred_from_block_id FROM scripture_refs '
                    f'WHERE work_id=? AND block_id IN ({placeholders}) AND inferred_from_block_id IS NOT NULL',
                    [work_id, *chunk],
                ):
                    if isinstance(anc_id, str) and anc_id:
                        legacy_upstream.setdefault(blk_id, []).append(anc_id)
                        if anc_id not in visited_blocks:
                            next_frontier.add(anc_id)
            frontier = next_frontier
        if legacy_upstream:
            expanded_rows: list[tuple[tuple[Any, ...], tuple[str, ...]]] = []
            for row, dep_ids in candidate_rows:
                expanded = list(dep_ids)
                queue = list(dep_ids)
                seen_dep = set(dep_ids)
                while queue:
                    cur = queue.pop(0)
                    for anc_id in legacy_upstream.get(cur, ()):
                        if anc_id not in seen_dep:
                            seen_dep.add(anc_id)
                            expanded.append(anc_id)
                            queue.append(anc_id)
                all_dep_ids.update(expanded)
                expanded_rows.append((row, tuple(expanded)))
            candidate_rows = expanded_rows

    dep_block_files: dict[str, str | None] = {}
    if all_dep_ids:
        dep_list = sorted(all_dep_ids)
        for offset in range(0, len(dep_list), 500):
            chunk = dep_list[offset:offset + 500]
            placeholders = ','.join('?' for _ in chunk)
            for blk_id, blk_file_id in conn.execute(
                f'SELECT id, file_id FROM blocks WHERE work_id=? AND id IN ({placeholders})',
                [work_id, *chunk],
            ):
                dep_block_files[blk_id] = blk_file_id

    valid_rows: list[tuple[Any, ...]] = []
    for row, dep_ids in candidate_rows:
        if any(
            (dep_id not in dep_block_files)
            or not _is_source_file_current(dep_block_files[dep_id], file_lookup, file_currency_cache)
            for dep_id in dep_ids
        ):
            stale_skipped += 1
            continue
        valid_rows.append(row)

    if not valid_rows:
        return [], False, stale_skipped

    passage_cache: dict[int, str | None] = {}
    section_tt_cache: dict[str, tuple[str, str]] = {}
    passage_tt_cache: dict[str, tuple[str, str]] = {}
    block_tt_cache: dict[str, str] = {}
    passage_seg_cache: dict[str, dict[str, tuple[str, str]]] = {}

    def _passage_for_ordinal(ordinal_val: int) -> str | None:
        if ordinal_val not in passage_cache:
            prow = conn.execute(
                'SELECT id FROM passages WHERE work_id=? AND first_ordinal<=? AND last_ordinal>=? ORDER BY ordinal LIMIT 1',
                (work_id, ordinal_val, ordinal_val),
            ).fetchone()
            passage_cache[ordinal_val] = prow[0] if prow else None
        return passage_cache[ordinal_val]

    if text_type_filter is not None:
        filtered_rows: list[tuple[Any, ...]] = []
        for row in valid_rows:
            passage_id = _passage_for_ordinal(row[4])
            tt, _ = _resolve_match_text_type(
                conn,
                work_id,
                row[2],
                row[3],
                passage_id,
                live_edits=live_edits,
                section_tt_cache=section_tt_cache,
                passage_tt_cache=passage_tt_cache,
                block_tt_cache=block_tt_cache,
                passage_seg_cache=passage_seg_cache,
            )
            if tt == text_type_filter:
                filtered_rows.append(row)
        valid_rows = filtered_rows
        if not valid_rows:
            return [], False, stale_skipped

    if probe_only:
        return [], True, stale_skipped

    valid_rows.sort(key=lambda r: (r[4], r[14], r[0]))
    has_more = len(valid_rows) > limit
    winners = valid_rows[:limit]

    wanted_section_ids = {r[2] for r in winners if r[2]}
    section_titles: dict[str, str] = {}
    if wanted_section_ids:
        placeholders = ','.join('?' for _ in wanted_section_ids)
        for sec_id, sec_title in conn.execute(
            f'SELECT id, title FROM sections WHERE work_id=? AND id IN ({placeholders})',
            [work_id, *sorted(wanted_section_ids)],
        ):
            section_titles[sec_id] = sec_title or ''

    has_bookshare = (
        work_data is not None
        and bookshare_links.work_bookshare_id(work_data) is not None
    )
    epub_spine_hrefs = (
        bookshare_links.load_work_epub_spine_hrefs(
            conn,
            lib.state if lib is not None else None,
            work_data,
        )
        if has_bookshare
        else None
    )

    section_cache: dict[str, dict[str, Any]] = {}
    unit_cache: dict[str, str | None] = {}
    matches: list[dict[str, Any]] = []
    for (
        ref_id,
        row_work_id,
        section_id,
        block_id,
        ordinal,
        row_source_kind,
        resolution_kind,
        raw_text,
        normalized_ref,
        book_code,
        start_chapter,
        start_verse,
        end_chapter,
        end_verse,
        _start_key,
        _end_key,
        open_ended,
        locator_json,
        inferred_from_ref,
        inferred_from_block_id,
        inferred_from_heading,
        _file_id,
        _chain_json,
    ) in winners:
        passage_id = _passage_for_ordinal(ordinal)
        if block_id not in unit_cache:
            urow = conn.execute(
                'SELECT unit_id FROM unit_blocks WHERE block_id=? LIMIT 1',
                (block_id,),
            ).fetchone()
            unit_cache[block_id] = str(urow[0]) if (urow is not None and isinstance(urow[0], str) and urow[0]) else None
        unit_id = unit_cache[block_id]

        if lib is not None and work_data is not None and live_edits is not None:
            locator = _resolve_live_match_locator(
                lib,
                conn,
                work_id,
                work_data,
                section_id,
                block_id,
                passage_id,
                section_cache=section_cache,
                file_lookup=file_lookup,
                live_edits=live_edits,
                fallback_locator_json=locator_json,
            )
        else:
            locator = _decode_scripture_locator(locator_json)

        resolved_tt, resolved_tt_status = _resolve_match_text_type(
            conn,
            work_id,
            section_id,
            block_id,
            passage_id,
            live_edits=live_edits,
            section_tt_cache=section_tt_cache,
            passage_tt_cache=passage_tt_cache,
            block_tt_cache=block_tt_cache,
            passage_seg_cache=passage_seg_cache,
        )
        sec_title = section_titles.get(section_id, '')
        if passage_id:
            spot_check_url = f"/read/{quote(passage_id, safe='')}"
        elif unit_id:
            spot_check_url = f"/units/{quote(unit_id, safe='')}"
        else:
            spot_check_url = f"/books/{quote(row_work_id, safe='')}"

        reader_extras: dict[str, Any] = {}
        if has_bookshare and work_data is not None:
            blk_for_link = block_records.block_by_id(conn, work_id, block_id)
            reader_url = bookshare_links.resolve_block_bookshare_reader_url(
                conn,
                lib.state if lib is not None else None,
                work_data,
                blk_for_link,
                epub_spine_hrefs=epub_spine_hrefs,
            )
            if reader_url:
                reader_extras['bookshare_reader_url'] = reader_url
                href_vals = parse_qs(urlsplit(reader_url).query).get('href')
                if href_vals and href_vals[0]:
                    reader_extras['bookshare_reader_href'] = href_vals[0]
                    reader_extras['bookshare_reader_scope'] = 'anchor' if '#' in href_vals[0] else 'chapter'
                else:
                    reader_extras['bookshare_reader_scope'] = 'book'
                cue_title = sec_title or str(work_data.get('title') or '').strip()
                reader_extras['bookshare_reader_label'] = (
                    f'Open in Bookshare Reader ({cue_title})'
                    if cue_title
                    else 'Open in Bookshare Reader'
                )

        match_item: dict[str, Any] = {
            'id': ref_id,
            'work_id': row_work_id,
            'section_id': section_id,
            'section_title': sec_title,
            'block_id': block_id,
            'passage_id': passage_id,
            'unit_id': unit_id,
            'source_kind': row_source_kind,
            'resolution_kind': resolution_kind,
            'raw_text': raw_text,
            'normalized_ref': normalized_ref,
            'book_code': book_code,
            'start_chapter': start_chapter,
            'start_verse': start_verse,
            'end_chapter': end_chapter,
            'end_verse': end_verse,
            'open_ended': bool(open_ended),
            'text_type': resolved_tt,
            'text_type_label': _format_text_type_label(resolved_tt),
            'text_type_status': resolved_tt_status,
            'spot_check_url': spot_check_url,
            'locator': locator,
            **reader_extras,
        }
        if resolution_kind == 'inferred':
            match_item['inferred_from_ref'] = inferred_from_ref
            match_item['inferred_from_block_id'] = inferred_from_block_id
            match_item['inferred_from_heading'] = inferred_from_heading
        matches.append(match_item)
    return matches, has_more, stale_skipped


def query_scripture_refs(
    db,
    reference: str,
    *,
    book: str | None = None,
    work_id: str | None = None,
    limit: int = 100,
    source_kind: str | None = None,
    text_type: str | None = None,
    resolution_kind: str | None = None,
    lib: Any = None,
) -> dict[str, Any]:
    """Query explicit and contextual Scripture references overlapping ``reference``, grouped by book.

    Supports both :class:`ShardedConnection` and legacy SQLite connections, and
    degrades gracefully when an older exact index lacks ``scripture_refs`` or
    contextual provenance columns.
    """
    from . import bookshare_links
    from .passage_segments import validate_text_type
    from .scripture_refs import (
        VERSIFICATION,
        VERSIFICATION_NOTE,
        parse_scripture_query,
        validate_resolution_kind_filter,
    )

    parsed_query = parse_scripture_query(reference)
    book_filter = _validate_book_filter(book)
    work_id_filter = _validate_book_filter(work_id)
    if not _is_strict_int(limit) or not 1 <= limit <= _MAX_SCRIPTURE_LIMIT:
        raise ValueError(f'Limit must be an integer between 1 and {_MAX_SCRIPTURE_LIMIT}.')
    if source_kind is not None and source_kind not in _SCRIPTURE_SOURCE_KINDS:
        raise ValueError("Source kind must be 'heading' or 'paragraph'.")
    clean_text_type: str | None = None
    if text_type is not None:
        if not isinstance(text_type, str):
            raise ValueError('Text type filter must be a string.')
        stripped_tt = text_type.strip()
        if stripped_tt:
            validate_text_type(stripped_tt)
            clean_text_type = stripped_tt
    clean_resolution_kind = validate_resolution_kind_filter(resolution_kind)
    active_resolution_kinds = (
        ['explicit', 'inferred']
        if clean_resolution_kind == 'all'
        else [clean_resolution_kind]
    )

    spans = parsed_query['spans']
    warnings: list[str] = []
    missing_scripture_shards = 0
    legacy_context_shards = 0
    indexed_shards = 0
    stale_skipped_total = 0

    cat_files: Mapping[str, Any] | None = None
    live_edits: Mapping[tuple[str, str], Mapping[str, Any]] | None = None
    if lib is not None:
        cat = lib._catalog()
        cat_files = cat.get('files') if isinstance(cat, Mapping) else None
        _, live_edits = lib._effective(cat)

    def _extract_work_meta(
        wid: str,
        raw_title: Any,
        raw_author: Any,
        raw_data: Any,
    ) -> tuple[str, str, str | None, dict[str, Any]]:
        title = str(raw_title or '')
        author = str(raw_author or '')
        edition: str | None = None
        wdata: dict[str, Any] = {}
        try:
            parsed = json.loads(raw_data) if raw_data else {}
            if isinstance(parsed, dict):
                wdata = parsed
                meta = wdata.get('metadata')
                if isinstance(meta, dict):
                    raw_ed = meta.get('edition')
                    edition = str(raw_ed) if raw_ed is not None else None
        except (ValueError, TypeError):
            wdata = {}
        return title, author, edition, wdata

    work_candidates: list[tuple[str, str]] = []
    if isinstance(db, ShardedConnection):
        db._ensure_open()
        for wid in db.work_order:
            if work_id_filter is not None and wid != work_id_filter:
                continue
            wmeta = db._works[wid]
            title = str(wmeta.get('title', ''))
            if _work_matches_book_filter(wid, title, book_filter):
                work_candidates.append((wid, title))
    else:
        if not _has_scripture_refs_table(db):
            return {
                'query': parsed_query,
                'versification': VERSIFICATION,
                'versification_note': VERSIFICATION_NOTE,
                'resolution_kinds': active_resolution_kinds,
                'resolution_kind_filter': clean_resolution_kind,
                'text_type_filter': clean_text_type,
                'source_kind_filter': source_kind,
                'index_available': False,
                'total_matches': 0,
                'explicit_matches': 0,
                'inferred_matches': 0,
                'total_books': 0,
                'truncated': False,
                'books': [],
                'warnings': [
                    'The active exact index does not include Scripture reference data yet; '
                    'run `library sync --exact` to build it.'
                ],
            }
        for wid, wtitle in db.execute('SELECT id, title FROM works'):
            wid_str = str(wid)
            if work_id_filter is not None and wid_str != work_id_filter:
                continue
            title = str(wtitle or '')
            if _work_matches_book_filter(wid_str, title, book_filter):
                work_candidates.append((wid_str, title))

    work_candidates.sort(key=lambda item: (item[1].casefold(), item[0]))

    books_out: list[dict[str, Any]] = []
    remaining = limit
    truncated = False
    total_matches = 0
    explicit_matches = 0
    inferred_matches = 0
    is_sharded = isinstance(db, ShardedConnection)

    for wid, candidate_title in work_candidates:
        if is_sharded:
            conn = db.shard_for_work(wid)
            if not _has_scripture_refs_table(conn):
                missing_scripture_shards += 1
                continue
            indexed_shards += 1
            manifest_meta = db._works.get(wid, {})
            fallback_author = str(manifest_meta.get('author', ''))
        else:
            conn = db
            fallback_author = ''

        if 'inferred_from_ref' not in _scripture_refs_columns(conn):
            legacy_context_shards += 1

        wrow = conn.execute(
            'SELECT title, author, data FROM works WHERE id=?',
            (wid,),
        ).fetchone()
        if wrow is not None:
            title, author, edition, wdata = _extract_work_meta(
                wid, wrow[0] or candidate_title, wrow[1] or fallback_author, wrow[2]
            )
        else:
            title, author, edition, wdata = candidate_title, fallback_author, None, {}

        wdata_with_id = {'id': wid, **wdata}
        file_lookup = _build_file_currency_map(wdata_with_id, cat_files)

        if remaining <= 0:
            if truncated:
                continue
            _, has_any, stale_count = _collect_work_scripture_matches(
                conn,
                wid,
                spans,
                source_kind=source_kind,
                resolution_kind_filter=clean_resolution_kind,
                text_type_filter=clean_text_type,
                limit=1,
                file_lookup=file_lookup,
                probe_only=True,
                live_edits=live_edits,
            )
            stale_skipped_total += stale_count
            if has_any:
                truncated = True
            continue

        matches, has_more, stale_count = _collect_work_scripture_matches(
            conn,
            wid,
            spans,
            source_kind=source_kind,
            resolution_kind_filter=clean_resolution_kind,
            text_type_filter=clean_text_type,
            limit=remaining,
            file_lookup=file_lookup,
            probe_only=False,
            lib=lib,
            work_data=wdata_with_id,
            live_edits=live_edits,
        )
        stale_skipped_total += stale_count
        if has_more:
            truncated = True
        if not matches:
            continue

        remaining -= len(matches)
        total_matches += len(matches)
        book_explicit = sum(1 for m in matches if m.get('resolution_kind') == 'explicit')
        book_inferred = sum(1 for m in matches if m.get('resolution_kind') == 'inferred')
        explicit_matches += book_explicit
        inferred_matches += book_inferred
        book_reader_url = bookshare_links.work_bookshare_reader_url(wdata_with_id)
        book_dict: dict[str, Any] = {
            'work_id': wid,
            'title': title,
            'author': author,
            'edition': edition,
            'match_count': len(matches),
            'explicit_count': book_explicit,
            'inferred_count': book_inferred,
            'matches': matches,
            'text_type_groups': _group_matches_by_text_type(matches),
        }
        if book_reader_url:
            book_dict['bookshare_reader_url'] = book_reader_url
        books_out.append(book_dict)

    index_available = (not is_sharded) or not (indexed_shards == 0 and missing_scripture_shards > 0)

    if not index_available:
        warnings.append(
            'The active exact index does not include Scripture reference data yet; '
            'run `library sync --exact` to build it.'
        )
    elif missing_scripture_shards > 0:
        warnings.append(
            f'{missing_scripture_shards} indexed book(s) lack Scripture reference data; '
            'run `library sync --exact` to update them.'
        )
    elif legacy_context_shards > 0:
        warnings.append(
            f'{legacy_context_shards} indexed book(s) use an older Scripture index without contextual (inferred) reference data; '
            'run `library sync --exact` to update them.'
        )

    if stale_skipped_total > 0:
        warnings.append(
            f'Skipped {stale_skipped_total} Scripture match(es) from source file(s) '
            'that changed or disappeared since the last sync; run `library sync --exact` to refresh.'
        )

    if truncated:
        warnings.append(
            f'Showing the first {limit} matching Scripture reference(s); '
            'narrow your reference or increase --limit to see more.'
        )

    return {
        'query': parsed_query,
        'versification': VERSIFICATION,
        'versification_note': VERSIFICATION_NOTE,
        'resolution_kinds': active_resolution_kinds,
        'resolution_kind_filter': clean_resolution_kind,
        'text_type_filter': clean_text_type,
        'source_kind_filter': source_kind,
        'index_available': index_available,
        'total_matches': total_matches,
        'explicit_matches': explicit_matches,
        'inferred_matches': inferred_matches,
        'total_books': len(books_out),
        'truncated': truncated,
        'books': books_out,
        'warnings': warnings,
    }
