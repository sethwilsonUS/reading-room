"""Single accessor for indexed paragraph (block) records.

Every code path that reads indexed block rows, block text, or block JSON
metadata routes through this module so the storage representation can evolve
in one place while older index generations remain readable.
"""
from __future__ import annotations

import collections
from collections.abc import Collection, Iterator, Mapping, Sequence
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

NORMALIZED_BLOCK_VERSION = 1
BLOCK_FORMAT = 'normalized_v1'
COMPACT_RECORD_PREFIX = '!br:'

_VERSION_TOKEN_RE = re.compile(r'^(?:0|[1-9][0-9]*)$')
FORBIDDEN_PAGE_LABEL_RE = re.compile(
    r'(?:^|[^a-z0-9])(?:'
    r'(?:blocks?|paragraphs?|positions?|locations?|offsets?|rendered)(?:$|[^a-z])'
    r'|pdf(?:\s*[-_./:#]*\s*(?:pages?|pgs?\.?|pp?\.?|index(?:es|ed)?|indices|num(?:ber)?s?|\d)|$|[^a-z])'
    r')',
    re.I,
)
_BLOCK_COLUMNS = 'id, work_id, section_id, ordinal, file_id, text, data'
_QUALIFIED_BLOCK_COLUMNS = (
    'b.id, b.work_id, b.section_id, b.ordinal, b.file_id, b.text, b.data'
)
_SQL_COLUMN_KEYS = frozenset({'id', 'work_id', 'section_id', 'global_ordinal', 'file_id', 'text'})
_DEFAULT_FIELD_SPECS: tuple[tuple[int, str, bool], ...] = (
    (1 << 0, 'is_boilerplate', False),
    (1 << 1, 'note_refs', True),
    (1 << 2, 'image_refs', True),
    (1 << 3, 'is_navigation', False),
    (1 << 4, 'supplemental', False),
    (1 << 5, 'links', True),
    (1 << 6, 'bookmarks', True),
)
_ALL_DEFAULT_FLAGS_MASK = (1 << len(_DEFAULT_FIELD_SPECS)) - 1
_DEFAULT_FIELD_BIT_BY_NAME = {name: bit for bit, name, _is_list in _DEFAULT_FIELD_SPECS}
_RESERVED_COMPACT_KEYS = frozenset({
    '_x',
    'o',
    'k',
    'd',
    'hp',
    'shp',
    'm',
    'l',
    'a',
    'tt',
    'no_loc',
    'no_a',
    'no_hp',
    'no_sk',
    'no_sl',
    'no_ew',
})
_OMITTED_HANDLED_KEYS = (
    _SQL_COLUMN_KEYS
    | frozenset({
        'search_text',
        'ordinal',
        'kind',
        'source_kind',
        'source_level',
        'heading_path',
        'source_heading_path',
        'locator',
        'path',
        'location',
        'extraction_warnings',
        'attribution',
        'text_type',
    })
)


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def format_block_location(
    file_path: str,
    locator: Mapping[str, Any] | None,
    ordinal: int = 0,
    page: Any = None,
) -> str:
    """Format the reader-facing source location label for an extracted block."""
    loc = locator or {}
    parts = [Path(file_path).name]
    if loc.get('member'):
        parts.append(str(loc['member']))
    raw_pdf_page = loc.get('pdf_page')
    pdf_page = raw_pdf_page if isinstance(raw_pdf_page, int) and not isinstance(raw_pdf_page, bool) and raw_pdf_page > 0 else None
    if loc.get('page'):
        parts.append('page ' + str(loc['page']))
    elif isinstance(loc.get('printed_page_evidence'), Mapping) and loc['printed_page_evidence'].get('label'):
        ev = loc['printed_page_evidence']
        label = str(ev['label']).strip()
        if label and not FORBIDDEN_PAGE_LABEL_RE.search(label):
            suffix = f' (pending verification; PDF page {pdf_page})' if pdf_page else ' (pending verification)'
            parts.append('printed page ' + label + suffix)
        elif pdf_page:
            parts.append('PDF page ' + str(pdf_page))
        else:
            parts.append('block ' + str((0 if ordinal is None else ordinal) + 1))
    elif pdf_page:
        parts.append('PDF page ' + str(pdf_page))
    elif page:
        parts.append('page ' + str(page))
    else:
        parts.append('block ' + str((0 if ordinal is None else ordinal) + 1))
    return ' · '.join(parts)


def _validate_limit(limit: int | None) -> int | None:
    if limit is None:
        return None
    if type(limit) is not int or limit < 0:
        raise ValueError('Block query limit must be a nonnegative integer.')
    return limit


def _validate_normalized_version(version: Any) -> None:
    if type(version) is not int or version != NORMALIZED_BLOCK_VERSION:
        raise ValueError(f'Unsupported normalized block record version: {version!r}.')


def _validate_default_flags(flags: Any, *, label: str) -> int:
    if flags is None:
        return 0
    if not _is_strict_int(flags) or not 0 <= flags <= _ALL_DEFAULT_FLAGS_MASK:
        raise ValueError(f'{label} must be a valid default-flags bitmask.')
    return flags


def _compute_default_flags(rec: Mapping[str, Any]) -> int:
    flags = 0
    for bit, name, is_list in _DEFAULT_FIELD_SPECS:
        if name not in rec:
            continue
        value = rec[name]
        if is_list:
            if type(value) is list and not value:
                flags |= bit
        elif value is False:
            flags |= bit
    return flags


def _parse_block_data(raw_data: Any) -> dict[str, Any]:
    if isinstance(raw_data, str):
        try:
            parsed = json.loads(raw_data)
        except json.JSONDecodeError as exc:
            raise ValueError('Block record data is not valid JSON.') from exc
    elif isinstance(raw_data, Mapping):
        parsed = dict(raw_data)
    else:
        raise ValueError('Block record data must be a JSON object.')
    if not isinstance(parsed, dict):
        raise ValueError('Block record data must decode to a JSON object.')
    return parsed


def _unpack_block_data(raw_data: Any) -> tuple[int | None, dict[str, Any]]:
    """Unpack ``blocks.data`` into ``(compact_version, payload_dict)``.

    Compact rows use the non-JSON ``!br:<version>:<json-object>`` framing so
    legacy JSON objects (including ones with a literal ``_v`` field) can never
    collide with compact version dispatch.
    """
    if isinstance(raw_data, str) and raw_data.startswith(COMPACT_RECORD_PREFIX):
        remainder = raw_data[len(COMPACT_RECORD_PREFIX):]
        version_token, sep, body = remainder.partition(':')
        if not sep or not _VERSION_TOKEN_RE.fullmatch(version_token):
            raise ValueError(f'Unsupported normalized block record version: {version_token!r}.')
        version = int(version_token)
        _validate_normalized_version(version)
        return version, _parse_block_data(body)
    return None, _parse_block_data(raw_data)


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _parse_heading_path_json(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, str):
        raise ValueError('Normalized heading path record must be a JSON string.')
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError('Normalized heading path record is not valid JSON.') from exc
    if not _is_str_list(parsed):
        raise ValueError('Normalized heading path record must decode to a list of strings.')
    return tuple(parsed)


def _parse_warnings_json(raw: Any) -> tuple[Any, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, str):
        raise ValueError('Normalized file warnings record must be a JSON string or null.')
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError('Normalized file warnings record is not valid JSON.') from exc
    if not isinstance(parsed, list):
        raise ValueError('Normalized file warnings record must decode to a JSON array.')
    return tuple(parsed)


class _FileInfo:
    __slots__ = ('path', 'warnings')

    def __init__(self, path: str, warnings: tuple[Any, ...]) -> None:
        self.path = path
        self.warnings = warnings


class _SectionDefaults:
    __slots__ = ('attribution', 'heading_path_id', 'member_id', 'text_type', 'default_flags')

    def __init__(
        self,
        attribution: str | None,
        heading_path_id: int | None,
        member_id: int | None,
        text_type: str | None,
        default_flags: int = 0,
    ) -> None:
        self.attribution = attribution
        self.heading_path_id = heading_path_id
        self.member_id = member_id
        self.text_type = text_type
        self.default_flags = default_flags


def _validate_section_defaults(
    attribution: Any,
    heading_path_id: Any,
    member_id: Any,
    text_type: Any,
    default_flags: Any = 0,
) -> _SectionDefaults:
    if attribution is not None and not isinstance(attribution, str):
        raise ValueError('Normalized section attribution must be a string or null.')
    if heading_path_id is not None and (not _is_strict_int(heading_path_id) or heading_path_id < 0):
        raise ValueError('Normalized section heading_path_id must be a nonnegative integer or null.')
    if member_id is not None and (not _is_strict_int(member_id) or member_id < 1):
        raise ValueError('Normalized section member_id must be a positive integer or null.')
    if text_type is not None and not isinstance(text_type, str):
        raise ValueError('Normalized section text_type must be a string or null.')
    checked_flags = _validate_default_flags(default_flags, label='Normalized section default_flags')
    return _SectionDefaults(attribution, heading_path_id, member_id, text_type, checked_flags)


class _LookupContext:
    """Per-query lazy lookup cache for normalized block reference tables."""

    __slots__ = (
        '_db',
        '_preload_work_id',
        '_preloaded_works',
        '_files',
        '_sections',
        '_heading_paths',
        '_members',
    )

    def __init__(self, db: sqlite3.Connection, *, preload_work_id: str | None = None) -> None:
        self._db = db
        self._preload_work_id = preload_work_id
        self._preloaded_works: set[str] = set()
        self._files: dict[tuple[str, str], _FileInfo] = {}
        self._sections: dict[tuple[str, str], _SectionDefaults] = {}
        self._heading_paths: dict[tuple[str, int], tuple[str, ...]] = {}
        self._members: dict[tuple[str, int], str] = {}

    def _preload_work(self, work_id: str) -> None:
        if work_id in self._preloaded_works:
            return
        try:
            for file_id, path, raw_warnings in self._db.execute(
                'SELECT file_id, path, warnings FROM block_files WHERE work_id=?',
                (work_id,),
            ):
                if not isinstance(path, str):
                    raise ValueError('Normalized block file path must be a string.')
                self._files[(work_id, file_id)] = _FileInfo(path, _parse_warnings_json(raw_warnings))
            for section_id, attribution, hp_id, member_id, text_type, default_flags in self._db.execute(
                'SELECT section_id, attribution, heading_path_id, member_id, text_type, default_flags '
                'FROM block_sections WHERE work_id=?',
                (work_id,),
            ):
                self._sections[(work_id, section_id)] = _validate_section_defaults(
                    attribution, hp_id, member_id, text_type, default_flags
                )
            for path_id, raw_headings in self._db.execute(
                'SELECT path_id, headings FROM block_heading_paths WHERE work_id=?',
                (work_id,),
            ):
                if not _is_strict_int(path_id) or path_id < 1:
                    raise ValueError('Normalized heading path ID must be a positive integer.')
                self._heading_paths[(work_id, path_id)] = _parse_heading_path_json(raw_headings)
            for member_id, member in self._db.execute(
                'SELECT member_id, member FROM block_members WHERE work_id=?',
                (work_id,),
            ):
                if not _is_strict_int(member_id) or member_id < 1 or not isinstance(member, str):
                    raise ValueError('Normalized block member record is invalid.')
                self._members[(work_id, member_id)] = member
        except sqlite3.OperationalError as exc:
            raise ValueError('Normalized block lookup tables are missing or unreadable.') from exc
        self._preloaded_works.add(work_id)

    def ensure_preloaded(self, work_id: str) -> None:
        if self._preload_work_id == work_id and work_id not in self._preloaded_works:
            self._preload_work(work_id)

    def file_info(self, work_id: str, file_id: str) -> _FileInfo:
        key = (work_id, file_id)
        cached = self._files.get(key)
        if cached is not None:
            return cached
        if work_id in self._preloaded_works:
            raise ValueError(f'Missing normalized block file record for {file_id!r}.')
        try:
            row = self._db.execute(
                'SELECT path, warnings FROM block_files WHERE file_id=? AND work_id=?',
                (file_id, work_id),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            raise ValueError('Normalized block_files table is missing or unreadable.') from exc
        if row is None:
            raise ValueError(f'Missing normalized block file record for {file_id!r}.')
        path, raw_warnings = row[0], row[1]
        if not isinstance(path, str):
            raise ValueError('Normalized block file path must be a string.')
        info = _FileInfo(path, _parse_warnings_json(raw_warnings))
        self._files[key] = info
        return info

    def section_defaults(self, work_id: str, section_id: str) -> _SectionDefaults:
        key = (work_id, section_id)
        cached = self._sections.get(key)
        if cached is not None:
            return cached
        if work_id in self._preloaded_works:
            raise ValueError(f'Missing normalized block section record for {section_id!r}.')
        try:
            row = self._db.execute(
                'SELECT attribution, heading_path_id, member_id, text_type, default_flags '
                'FROM block_sections WHERE section_id=? AND work_id=?',
                (section_id, work_id),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            raise ValueError('Normalized block_sections table is missing or unreadable.') from exc
        if row is None:
            raise ValueError(f'Missing normalized block section record for {section_id!r}.')
        info = _validate_section_defaults(row[0], row[1], row[2], row[3], row[4])
        self._sections[key] = info
        return info

    def heading_path(self, work_id: str, path_id: int) -> tuple[str, ...]:
        if path_id == 0:
            return ()
        key = (work_id, path_id)
        cached = self._heading_paths.get(key)
        if cached is not None:
            return cached
        if work_id in self._preloaded_works:
            raise ValueError(f'Missing normalized heading path {path_id} for work {work_id!r}.')
        try:
            row = self._db.execute(
                'SELECT headings FROM block_heading_paths WHERE work_id=? AND path_id=?',
                (work_id, path_id),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            raise ValueError('Normalized block_heading_paths table is missing or unreadable.') from exc
        if row is None:
            raise ValueError(f'Missing normalized heading path {path_id} for work {work_id!r}.')
        parsed = _parse_heading_path_json(row[0])
        self._heading_paths[key] = parsed
        return parsed

    def member(self, work_id: str, member_id: int) -> str:
        key = (work_id, member_id)
        cached = self._members.get(key)
        if cached is not None:
            return cached
        if work_id in self._preloaded_works:
            raise ValueError(f'Missing normalized locator member {member_id} for work {work_id!r}.')
        try:
            row = self._db.execute(
                'SELECT member FROM block_members WHERE work_id=? AND member_id=?',
                (work_id, member_id),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            raise ValueError('Normalized block_members table is missing or unreadable.') from exc
        if row is None:
            raise ValueError(f'Missing normalized locator member {member_id} for work {work_id!r}.')
        value = row[0]
        if not isinstance(value, str):
            raise ValueError('Normalized locator member must be a string.')
        self._members[key] = value
        return value


def _reconcile_sql_columns(
    block: dict[str, Any],
    *,
    block_id: Any,
    work_id: Any,
    section_id: Any,
    global_ordinal: Any,
    file_id: Any,
    text: Any,
    role: Any = None,
    unit_role: Any = None,
) -> dict[str, Any]:
    if block_id is not None:
        block['id'] = block_id
    if work_id is not None:
        block['work_id'] = work_id
    if section_id is not None:
        block['section_id'] = section_id
    if global_ordinal is not None:
        block['global_ordinal'] = global_ordinal
    if file_id is not None:
        block['file_id'] = file_id
    if text is not None:
        block['text'] = text
    if role is not None:
        block['role'] = role
    if unit_role is not None:
        block['unit_role'] = unit_role
    return block


def _decode_normalized(
    payload: dict[str, Any],
    *,
    version: int,
    block_id: Any,
    work_id: Any,
    section_id: Any,
    global_ordinal: Any,
    file_id: Any,
    text: Any,
    role: Any,
    unit_role: Any,
    lookup: _LookupContext | None,
) -> dict[str, Any]:
    _validate_normalized_version(version)
    if lookup is None:
        raise ValueError('Normalized block records require a database connection.')
    if not isinstance(work_id, str) or not isinstance(section_id, str) or not isinstance(file_id, str):
        raise ValueError('Normalized block records require work_id, section_id, and file_id.')
    lookup.ensure_preloaded(work_id)
    file_info = lookup.file_info(work_id, file_id)
    sec = lookup.section_defaults(work_id, section_id)

    block: dict[str, Any] = {}
    for key, value in payload.items():
        if key not in _RESERVED_COMPACT_KEYS:
            block[key] = value
    if '_x' in payload:
        extra = payload['_x']
        if not isinstance(extra, dict):
            raise ValueError('Normalized block extra payload must be a JSON object.')
        block.update(extra)

    if 'o' in payload:
        source_ordinal = payload['o']
        if not _is_strict_int(source_ordinal):
            raise ValueError('Normalized block ordinal must be an integer.')
        block['ordinal'] = source_ordinal

    if 'kind' in block:
        kind = block['kind']
    elif 'k' in payload:
        kind = payload['k']
        if not isinstance(kind, str):
            raise ValueError('Normalized block kind must be a string.')
        block['kind'] = kind
    else:
        kind = 'paragraph'
        block['kind'] = kind
    if not payload.get('no_sk') and 'source_kind' not in block:
        block['source_kind'] = kind
    if not payload.get('no_sl') and 'source_level' not in block:
        block['source_level'] = block.get('level')

    if 'd' in payload:
        raw_flags = payload['d']
        if not _is_strict_int(raw_flags) or not 0 <= raw_flags <= _ALL_DEFAULT_FLAGS_MASK:
            raise ValueError('Normalized block default flags must be a valid bitmask integer.')
        default_flags = raw_flags
    else:
        default_flags = sec.default_flags
    for bit, name, is_list in _DEFAULT_FIELD_SPECS:
        if default_flags & bit and name not in block:
            block[name] = [] if is_list else False

    if not payload.get('no_hp') and 'heading_path' not in block:
        if 'hp' in payload:
            hp_id = payload['hp']
            if not _is_strict_int(hp_id) or hp_id < 0:
                raise ValueError('Normalized block heading_path reference must be a nonnegative integer.')
        else:
            hp_id = sec.heading_path_id
        block['heading_path'] = [] if hp_id is None else list(lookup.heading_path(work_id, hp_id))

    if 'source_heading_path' not in block:
        if 'shp' in payload:
            shp_id = payload['shp']
            if not _is_strict_int(shp_id) or shp_id < -1:
                raise ValueError('Normalized block source_heading_path reference is invalid.')
            if shp_id >= 0:
                block['source_heading_path'] = list(lookup.heading_path(work_id, shp_id))
        elif 'heading_path' in block and isinstance(block['heading_path'], list):
            block['source_heading_path'] = list(block['heading_path'])

    if not payload.get('no_loc') and 'locator' not in block:
        if 'l' in payload:
            raw_loc = payload['l']
            if not isinstance(raw_loc, dict):
                raise ValueError('Normalized block locator payload must be a JSON object.')
            loc = dict(raw_loc)
        else:
            loc = {}
        if 'member' not in loc:
            if 'm' in payload:
                member_id = payload['m']
                if member_id is not None and (not _is_strict_int(member_id) or member_id < 1):
                    raise ValueError('Normalized block member reference must be a positive integer or null.')
            else:
                member_id = sec.member_id
            if member_id is not None:
                loc['member'] = lookup.member(work_id, member_id)
        block['locator'] = loc

    if 'path' not in block:
        block['path'] = file_info.path
    elif not isinstance(block['path'], str):
        raise ValueError('Normalized block path must be a string.')
    if not payload.get('no_ew') and 'extraction_warnings' not in block and file_info.warnings:
        block['extraction_warnings'] = list(file_info.warnings)
    if 'location' not in block:
        loc_value = block.get('locator')
        ord_value = block.get('ordinal', 0)
        block['location'] = format_block_location(
            block['path'],
            loc_value if isinstance(loc_value, Mapping) else None,
            ord_value if _is_strict_int(ord_value) else 0,
            block.get('page'),
        )

    if not payload.get('no_a') and 'attribution' not in block:
        if 'a' in payload:
            block['attribution'] = payload['a']
        elif sec.attribution is not None:
            block['attribution'] = sec.attribution

    if 'text_type' not in block:
        expected_tt = sec.text_type if isinstance(text, str) and text.strip() else None
        if 'tt' in payload:
            if payload['tt'] is not None:
                block['text_type'] = payload['tt']
        elif expected_tt is not None:
            block['text_type'] = expected_tt

    return _reconcile_sql_columns(
        block,
        block_id=block_id,
        work_id=work_id,
        section_id=section_id,
        global_ordinal=global_ordinal,
        file_id=file_id,
        text=text,
        role=role,
        unit_role=unit_role,
    )


def _decode_columns(
    block_id: Any,
    work_id: Any,
    section_id: Any,
    global_ordinal: Any,
    file_id: Any,
    text: Any,
    raw_data: Any,
    *,
    role: Any = None,
    unit_role: Any = None,
    lookup: _LookupContext | None = None,
) -> dict[str, Any]:
    version, parsed = _unpack_block_data(raw_data)
    if version is not None:
        return _decode_normalized(
            parsed,
            version=version,
            block_id=block_id,
            work_id=work_id,
            section_id=section_id,
            global_ordinal=global_ordinal,
            file_id=file_id,
            text=text,
            role=role,
            unit_role=unit_role,
            lookup=lookup,
        )
    return _reconcile_sql_columns(
        parsed,
        block_id=block_id,
        work_id=work_id,
        section_id=section_id,
        global_ordinal=global_ordinal,
        file_id=file_id,
        text=text,
        role=role,
        unit_role=unit_role,
    )


def decode_block_row(
    row: sqlite3.Row | Mapping[str, Any],
    *,
    db: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Decode a block database row or return a shallow copy of a decoded block dict.

    Reconciles authoritative SQL columns (``id``, ``work_id``, ``section_id``,
    ``ordinal`` as ``global_ordinal``, ``file_id``, ``text``, and joined
    ``role``/``unit_role``) with the JSON payload while keeping any per-file
    extraction ordinal intact under ``ordinal``. When decoding a normalized row,
    pass ``db`` so file, section, heading-path, and locator-member records can
    be reconstructed.
    """
    if not isinstance(row, (sqlite3.Row, Mapping)):
        raise TypeError('Block record must be a database row or mapping.')
    keys = row.keys()
    if 'data' in keys:
        work_id = row['work_id'] if 'work_id' in keys else None
        resolved_db = db
        if db is not None and getattr(db, 'is_sharded', False) and isinstance(work_id, str):
            from .exact_index import resolve_work_db
            resolved_db = resolve_work_db(db, work_id)
        lookup = _LookupContext(resolved_db) if resolved_db is not None else None
        return _decode_columns(
            row['id'] if 'id' in keys else None,
            work_id,
            row['section_id'] if 'section_id' in keys else None,
            row['ordinal'] if 'ordinal' in keys else None,
            row['file_id'] if 'file_id' in keys else None,
            row['text'] if 'text' in keys else None,
            row['data'],
            role=row['role'] if 'role' in keys else None,
            unit_role=row['unit_role'] if 'unit_role' in keys else None,
            lookup=lookup,
        )
    return dict(row)


class BlockWriter:
    """Buffer one work's blocks and write normalized single-fact tables once."""

    def __init__(self, work_id: str) -> None:
        self.work_id = work_id
        self._files: dict[str, tuple[str, list[Any]]] = {}
        self._entries: list[tuple[str, str, int, str, str, dict[str, Any]]] = []
        self._by_id: dict[str, dict[str, Any]] = {}

    def register_file(
        self,
        file_id: str,
        path: str,
        warnings: Sequence[Any] | None = None,
    ) -> None:
        self._files[file_id] = (path, list(warnings or ()))

    def add_block(
        self,
        block_id: str,
        section_id: str,
        global_ordinal: int,
        file_id: str,
        text: str,
        record: dict[str, Any],
    ) -> None:
        if file_id not in self._files:
            raw_warnings = record.get('extraction_warnings')
            self._files[file_id] = (
                record['path'] if isinstance(record.get('path'), str) else '',
                list(raw_warnings) if isinstance(raw_warnings, list) else [],
            )
        self._entries.append((block_id, section_id, global_ordinal, file_id, text, record))
        self._by_id[block_id] = record

    def update_block(self, block_id: str, updates: Mapping[str, Any]) -> None:
        target = self._by_id.get(block_id)
        if target is None:
            raise KeyError(f'Unknown block ID in BlockWriter: {block_id!r}')
        target.update(updates)

    def flush(self, db: sqlite3.Connection) -> None:
        if not self._entries and not self._files:
            return

        hp_ids: dict[tuple[str, ...], int] = {}
        member_ids: dict[str, int] = {}

        def intern_hp(headings: list[str]) -> int:
            if not headings:
                return 0
            key = tuple(headings)
            existing = hp_ids.get(key)
            if existing is None:
                existing = len(hp_ids) + 1
                hp_ids[key] = existing
            return existing

        def intern_member(member: str) -> int:
            existing = member_ids.get(member)
            if existing is None:
                existing = len(member_ids) + 1
                member_ids[member] = existing
            return existing

        # Pass 1: derive per-section defaults from finalized blocks so repeated
        # attribution, heading paths, locator members, and text_types live once per section.
        sec_ids: list[str] = []
        sec_seen: set[str] = set()
        sec_attr: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
        sec_hp: dict[str, collections.Counter[int]] = collections.defaultdict(collections.Counter)
        sec_member: dict[str, collections.Counter[int | None]] = collections.defaultdict(collections.Counter)
        sec_tt: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
        sec_flags: dict[str, collections.Counter[int]] = collections.defaultdict(collections.Counter)
        entry_flags: list[int] = []

        for _bid, section_id, _global_ordinal, _file_id, text, rec in self._entries:
            if section_id not in sec_seen:
                sec_seen.add(section_id)
                sec_ids.append(section_id)
            attr = rec.get('attribution')
            if isinstance(attr, str):
                sec_attr[section_id][attr] += 1
            hp = rec.get('heading_path')
            if _is_str_list(hp):
                sec_hp[section_id][intern_hp(hp)] += 1
            loc = rec.get('locator')
            if isinstance(loc, Mapping):
                if 'member' in loc and isinstance(loc['member'], str):
                    sec_member[section_id][intern_member(loc['member'])] += 1
                elif 'member' not in loc:
                    sec_member[section_id][None] += 1
            if text.strip():
                tt = rec.get('text_type')
                if isinstance(tt, str):
                    sec_tt[section_id][tt] += 1
            flags = _compute_default_flags(rec)
            entry_flags.append(flags)
            sec_flags[section_id][flags] += 1

        section_defaults: dict[str, _SectionDefaults] = {}
        for section_id in sec_ids:
            section_defaults[section_id] = _SectionDefaults(
                attribution=sec_attr[section_id].most_common(1)[0][0] if sec_attr[section_id] else None,
                heading_path_id=sec_hp[section_id].most_common(1)[0][0] if sec_hp[section_id] else None,
                member_id=sec_member[section_id].most_common(1)[0][0] if sec_member[section_id] else None,
                text_type=sec_tt[section_id].most_common(1)[0][0] if sec_tt[section_id] else None,
                default_flags=sec_flags[section_id].most_common(1)[0][0] if sec_flags[section_id] else 0,
            )

        # Pass 2: encode each block against file/section/work tables without duplicating text
        # or repeated per-file/per-section strings.
        compact_header = f'{COMPACT_RECORD_PREFIX}{NORMALIZED_BLOCK_VERSION}:'
        block_rows: list[tuple[str, str, str, int, str, str, str]] = []
        for (bid, section_id, global_ordinal, file_id, text, rec), flags in zip(
            self._entries, entry_flags, strict=True
        ):
            file_path, file_warnings = self._files.get(file_id, ('', []))
            sec = section_defaults[section_id]
            slim: dict[str, Any] = {}
            escaped: dict[str, Any] = {}
            if flags != sec.default_flags:
                slim['d'] = flags

            if 'ordinal' in rec:
                if _is_strict_int(rec['ordinal']):
                    slim['o'] = rec['ordinal']
                else:
                    escaped['ordinal'] = rec['ordinal']

            kind = rec.get('kind', 'paragraph')
            if isinstance(kind, str):
                if kind != 'paragraph':
                    slim['k'] = kind
            else:
                escaped['kind'] = kind

            if 'source_kind' not in rec:
                slim['no_sk'] = 1
            elif rec['source_kind'] != kind:
                slim['source_kind'] = rec['source_kind']

            if 'source_level' not in rec:
                slim['no_sl'] = 1
            elif rec['source_level'] != rec.get('level'):
                slim['source_level'] = rec['source_level']

            if 'heading_path' not in rec:
                slim['no_hp'] = 1
            elif _is_str_list(rec['heading_path']):
                hp_id = intern_hp(rec['heading_path'])
                if hp_id != sec.heading_path_id:
                    slim['hp'] = hp_id
            else:
                slim['heading_path'] = rec['heading_path']

            if 'source_heading_path' not in rec:
                slim['shp'] = -1
            elif not (
                'heading_path' in rec
                and _is_str_list(rec['heading_path'])
                and rec['source_heading_path'] == rec['heading_path']
            ):
                if _is_str_list(rec['source_heading_path']):
                    slim['shp'] = intern_hp(rec['source_heading_path'])
                else:
                    slim['source_heading_path'] = rec['source_heading_path']

            if 'locator' not in rec:
                slim['no_loc'] = 1
            elif isinstance(rec['locator'], Mapping):
                raw_loc = rec['locator']
                rest = {k: v for k, v in raw_loc.items() if k != 'member'}
                if 'member' in raw_loc:
                    if isinstance(raw_loc['member'], str):
                        m_id = intern_member(raw_loc['member'])
                        if m_id != sec.member_id:
                            slim['m'] = m_id
                    else:
                        rest['member'] = raw_loc['member']
                elif sec.member_id is not None:
                    slim['m'] = None
                if rest:
                    slim['l'] = rest
            else:
                slim['locator'] = rec['locator']

            effective_path = rec.get('path', file_path)
            if 'path' in rec and rec['path'] != file_path:
                slim['path'] = rec['path']

            if 'extraction_warnings' in rec:
                if not file_warnings or rec['extraction_warnings'] != file_warnings:
                    slim['extraction_warnings'] = rec['extraction_warnings']
            elif file_warnings:
                slim['no_ew'] = 1

            if 'location' in rec:
                expected_loc = format_block_location(
                    effective_path if isinstance(effective_path, str) else file_path,
                    rec.get('locator') if isinstance(rec.get('locator'), Mapping) else None,
                    rec.get('ordinal', 0) if _is_strict_int(rec.get('ordinal')) else 0,
                    rec.get('page'),
                )
                if rec['location'] != expected_loc:
                    slim['location'] = rec['location']

            if 'attribution' not in rec:
                if sec.attribution is not None:
                    slim['no_a'] = 1
            elif rec['attribution'] is None or rec['attribution'] != sec.attribution:
                slim['a'] = rec['attribution']

            expected_tt = sec.text_type if text.strip() else None
            if 'text_type' in rec:
                tt = rec['text_type']
                if tt is None:
                    escaped['text_type'] = None
                elif tt != expected_tt:
                    slim['tt'] = tt
            elif expected_tt is not None:
                slim['tt'] = None

            for key, value in rec.items():
                if key in _OMITTED_HANDLED_KEYS:
                    continue
                default_bit = _DEFAULT_FIELD_BIT_BY_NAME.get(key)
                if default_bit is not None and (flags & default_bit):
                    continue
                if key in _RESERVED_COMPACT_KEYS:
                    escaped[key] = value
                else:
                    slim[key] = value

            if escaped:
                slim['_x'] = escaped

            block_rows.append(
                (bid, self.work_id, section_id, global_ordinal, file_id, text, compact_header + _compact_json(slim))
            )

        db.executemany(
            'INSERT OR REPLACE INTO block_files VALUES(?,?,?,?)',
            (
                (file_id, self.work_id, path, _compact_json(warnings) if warnings else None)
                for file_id, (path, warnings) in self._files.items()
            ),
        )
        if hp_ids:
            db.executemany(
                'INSERT INTO block_heading_paths VALUES(?,?,?)',
                ((self.work_id, path_id, _compact_json(list(headings))) for headings, path_id in hp_ids.items()),
            )
        if member_ids:
            db.executemany(
                'INSERT INTO block_members VALUES(?,?,?)',
                ((self.work_id, member_id, member) for member, member_id in member_ids.items()),
            )
        if section_defaults:
            db.executemany(
                'INSERT INTO block_sections VALUES(?,?,?,?,?,?,?)',
                (
                    (
                        section_id,
                        self.work_id,
                        info.attribution,
                        info.heading_path_id,
                        info.member_id,
                        info.text_type,
                        info.default_flags,
                    )
                    for section_id, info in section_defaults.items()
                ),
            )
        if block_rows:
            db.executemany('INSERT INTO blocks VALUES(?,?,?,?,?,?,?)', block_rows)

        self._files.clear()
        self._entries.clear()
        self._by_id.clear()


class BlockTextView:
    """Lean block view exposing ``id``, ``text``, and lazily resolved ``kind``."""

    __slots__ = ('id', 'text', '_raw_data', '_kind')

    def __init__(self, block_id: str, text: str, raw_data: Any) -> None:
        self.id = block_id
        self.text = text
        self._raw_data = raw_data
        self._kind: str | None = None

    @property
    def kind(self) -> str:
        if self._kind is None:
            version, parsed = _unpack_block_data(self._raw_data)
            if version is not None:
                extra = parsed.get('_x')
                if '_x' in parsed and not isinstance(extra, dict):
                    raise ValueError('Normalized block extra payload must be a JSON object.')
                if isinstance(extra, dict) and 'kind' in extra:
                    raw_kind = extra['kind']
                elif 'k' in parsed:
                    raw_kind = parsed['k']
                    if not isinstance(raw_kind, str):
                        raise ValueError('Normalized block kind must be a string.')
                else:
                    raw_kind = 'paragraph'
            else:
                raw_kind = parsed.get('kind', '')
            self._kind = raw_kind if isinstance(raw_kind, str) else ('' if raw_kind is None else str(raw_kind))
        return self._kind


def _target_db_for_work(db: Any, work_id: str) -> sqlite3.Connection | None:
    if getattr(db, 'is_sharded', False):
        from .exact_index import resolve_work_db
        return resolve_work_db(db, work_id)
    return db


def _target_db_for_entity(db: Any, kind: str, entity_id: str) -> sqlite3.Connection | None:
    if getattr(db, 'is_sharded', False):
        from .exact_index import resolve_entity_db
        return resolve_entity_db(db, kind, entity_id)
    return db


def iter_block_text_views_in_range(
    db: sqlite3.Connection,
    work_id: str,
    first_ordinal: int,
    last_ordinal: int,
) -> Iterator[BlockTextView]:
    """Stream lean text views across an inclusive work-ordinal range."""
    target = _target_db_for_work(db, work_id)
    if target is None:
        return
    cursor = target.execute(
        'SELECT id, text, data FROM blocks '
        'WHERE work_id=? AND ordinal BETWEEN ? AND ? ORDER BY ordinal',
        (work_id, first_ordinal, last_ordinal),
    )
    try:
        for block_id, text, raw_data in cursor:
            yield BlockTextView(block_id, text, raw_data)
    finally:
        cursor.close()


def iter_blocks_in_range(
    db: sqlite3.Connection,
    work_id: str,
    first_ordinal: int,
    last_ordinal: int,
    *,
    limit: int | None = None,
    allowed_file_ids: Collection[str] | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream decoded block records across an inclusive work-ordinal range."""
    checked_limit = _validate_limit(limit)
    if checked_limit == 0:
        return
    if allowed_file_ids is not None and not allowed_file_ids:
        return
    target = _target_db_for_work(db, work_id)
    if target is None:
        return
    allowed = (
        allowed_file_ids
        if allowed_file_ids is None or isinstance(allowed_file_ids, (set, frozenset))
        else set(allowed_file_ids)
    )
    sql = (
        f'SELECT {_BLOCK_COLUMNS} FROM blocks '
        'WHERE work_id=? AND ordinal BETWEEN ? AND ? ORDER BY ordinal'
    )
    params: list[Any] = [work_id, first_ordinal, last_ordinal]
    if checked_limit is not None and allowed is None:
        sql += ' LIMIT ?'
        params.append(checked_limit)
    lookup = _LookupContext(target)
    yielded = 0
    cursor = target.execute(sql, params)
    try:
        for block_id, row_work_id, section_id, global_ordinal, file_id, text, raw_data in cursor:
            if allowed is not None and file_id not in allowed:
                continue
            yield _decode_columns(
                block_id,
                row_work_id,
                section_id,
                global_ordinal,
                file_id,
                text,
                raw_data,
                lookup=lookup,
            )
            yielded += 1
            if checked_limit is not None and yielded >= checked_limit:
                break
    finally:
        cursor.close()


def blocks_in_range(
    db: sqlite3.Connection,
    work_id: str,
    first_ordinal: int,
    last_ordinal: int,
    *,
    limit: int | None = None,
    allowed_file_ids: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Return decoded block records across an inclusive work-ordinal range."""
    return list(
        iter_blocks_in_range(
            db,
            work_id,
            first_ordinal,
            last_ordinal,
            limit=limit,
            allowed_file_ids=allowed_file_ids,
        )
    )


def iter_blocks_for_work(
    db: sqlite3.Connection,
    work_id: str,
    *,
    limit: int | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream decoded block records for a work in reading order."""
    checked_limit = _validate_limit(limit)
    if checked_limit == 0:
        return
    target = _target_db_for_work(db, work_id)
    if target is None:
        return
    sql = f'SELECT {_BLOCK_COLUMNS} FROM blocks WHERE work_id=? ORDER BY ordinal'
    params: list[Any] = [work_id]
    if checked_limit is not None:
        sql += ' LIMIT ?'
        params.append(checked_limit)
    lookup = _LookupContext(target, preload_work_id=work_id if checked_limit is None else None)
    cursor = target.execute(sql, params)
    try:
        for block_id, row_work_id, section_id, global_ordinal, file_id, text, raw_data in cursor:
            yield _decode_columns(
                block_id,
                row_work_id,
                section_id,
                global_ordinal,
                file_id,
                text,
                raw_data,
                lookup=lookup,
            )
    finally:
        cursor.close()


def blocks_for_work(
    db: sqlite3.Connection,
    work_id: str,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Return decoded block records for a work in reading order."""
    return list(iter_blocks_for_work(db, work_id, limit=limit))


def iter_blocks_for_section(
    db: sqlite3.Connection,
    section_id: str,
    *,
    limit: int | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream decoded block records for a section in reading order."""
    checked_limit = _validate_limit(limit)
    if checked_limit == 0:
        return
    target = _target_db_for_entity(db, 'section', section_id)
    if target is None:
        return
    sql = f'SELECT {_BLOCK_COLUMNS} FROM blocks WHERE section_id=? ORDER BY ordinal'
    params: list[Any] = [section_id]
    if checked_limit is not None:
        sql += ' LIMIT ?'
        params.append(checked_limit)
    lookup = _LookupContext(target)
    cursor = target.execute(sql, params)
    try:
        for block_id, work_id, row_section_id, global_ordinal, file_id, text, raw_data in cursor:
            yield _decode_columns(
                block_id,
                work_id,
                row_section_id,
                global_ordinal,
                file_id,
                text,
                raw_data,
                lookup=lookup,
            )
    finally:
        cursor.close()


def blocks_for_section(
    db: sqlite3.Connection,
    section_id: str,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Return decoded block records for a section in reading order."""
    return list(iter_blocks_for_section(db, section_id, limit=limit))


def blocks_for_unit(
    db: sqlite3.Connection,
    unit_id: str,
) -> list[dict[str, Any]]:
    """Return decoded block records belonging to a reading unit in unit order."""
    target = _target_db_for_entity(db, 'unit', unit_id)
    if target is None:
        return []
    sql = (
        f'SELECT {_QUALIFIED_BLOCK_COLUMNS}, ub.role '
        'FROM unit_blocks ub '
        'JOIN blocks b ON b.id=ub.block_id '
        'WHERE ub.unit_id=? '
        "ORDER BY CASE ub.role WHEN 'note' THEN 1 ELSE 0 END, ub.ordinal, b.id"
    )
    lookup = _LookupContext(target)
    return [
        _decode_columns(
            block_id,
            work_id,
            section_id,
            global_ordinal,
            file_id,
            text,
            raw_data,
            role=role,
            lookup=lookup,
        )
        for block_id, work_id, section_id, global_ordinal, file_id, text, raw_data, role in target.execute(sql, (unit_id,))
    ]


def blocks_for_file(
    db: sqlite3.Connection,
    file_id: str,
) -> list[dict[str, Any]]:
    """Return decoded block records belonging to one source file in reading order."""
    target = _target_db_for_entity(db, 'file', file_id)
    if target is None:
        return []
    sql = f'SELECT {_BLOCK_COLUMNS} FROM blocks WHERE file_id=? ORDER BY ordinal'
    lookup = _LookupContext(target)
    return [
        _decode_columns(
            block_id,
            work_id,
            section_id,
            global_ordinal,
            row_file_id,
            text,
            raw_data,
            lookup=lookup,
        )
        for block_id, work_id, section_id, global_ordinal, row_file_id, text, raw_data in target.execute(sql, (file_id,))
    ]


def _escape_like(value: str) -> str:
    return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def blocks_matching_text(
    db: sqlite3.Connection,
    work_id: str,
    substrings: Sequence[str],
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Return blocks in a work whose text matches any literal substring (SQLite LIKE)."""
    checked_limit = _validate_limit(limit)
    if checked_limit == 0 or not substrings:
        return []
    target = _target_db_for_work(db, work_id)
    if target is None:
        return []
    patterns: list[str] = []
    for token in substrings:
        if not isinstance(token, str) or not token:
            raise ValueError('Block text search markers must be nonempty strings.')
        patterns.append('%' + _escape_like(token) + '%')
    clauses = ' OR '.join("text LIKE ? ESCAPE '\\'" for _ in patterns)
    sql = f'SELECT {_BLOCK_COLUMNS} FROM blocks WHERE work_id=? AND ({clauses}) ORDER BY ordinal'
    params: list[Any] = [work_id, *patterns]
    if checked_limit is not None:
        sql += ' LIMIT ?'
        params.append(checked_limit)
    lookup = _LookupContext(target)
    return [
        _decode_columns(
            block_id,
            row_work_id,
            section_id,
            global_ordinal,
            file_id,
            text,
            raw_data,
            lookup=lookup,
        )
        for block_id, row_work_id, section_id, global_ordinal, file_id, text, raw_data in target.execute(sql, params)
    ]


def block_by_id(db: sqlite3.Connection, work_id: str, block_id: str) -> dict[str, Any] | None:
    """Return a single decoded block record by ID within ``work_id``, or None."""
    target = _target_db_for_work(db, work_id)
    if target is None:
        return None
    row = target.execute(
        f'SELECT {_BLOCK_COLUMNS} FROM blocks WHERE id=? AND work_id=?',
        (block_id, work_id),
    ).fetchone()
    if row is None:
        return None
    lookup = _LookupContext(target)
    return _decode_columns(*row, lookup=lookup)


def find_preceding_pagebreak(
    db: sqlite3.Connection,
    work_id: str,
    target_ordinal: int,
    *,
    member: str,
    page: Any,
    file_id: str | None = None,
) -> dict[str, Any] | None:
    """Return the nearest preceding ``pagebreak`` block matching member/page with an element ID."""
    target = _target_db_for_work(db, work_id)
    if target is None or not member or not page:
        return None
    sql = f'SELECT {_BLOCK_COLUMNS} FROM blocks WHERE work_id=? AND ordinal <= ? '
    params: list[Any] = [work_id, target_ordinal]
    if file_id is not None:
        sql += 'AND file_id=? '
        params.append(file_id)
    sql += 'ORDER BY ordinal DESC'
    lookup = _LookupContext(target)
    cursor = target.execute(sql, params)
    try:
        for row in cursor:
            raw_data = row[6]
            if not isinstance(raw_data, str) or 'pagebreak' not in raw_data:
                continue
            decoded = _decode_columns(*row, lookup=lookup)
            if decoded.get('kind') != 'pagebreak':
                continue
            loc = decoded.get('locator')
            if not isinstance(loc, Mapping):
                continue
            if loc.get('member') != member or loc.get('page') != page:
                continue
            cand_el = loc.get('element_id')
            if isinstance(cand_el, str) and cand_el:
                return decoded
    finally:
        cursor.close()
    return None


def block_ordinal(db: sqlite3.Connection, work_id: str, block_id: str) -> int | None:
    """Return the work-wide ordinal for a block ID, or None if not present."""
    target = _target_db_for_work(db, work_id)
    if target is None:
        return None
    row = target.execute(
        'SELECT ordinal FROM blocks WHERE id=? AND work_id=?',
        (block_id, work_id),
    ).fetchone()
    return int(row[0]) if row is not None else None


def passage_boundary_rows(
    db: sqlite3.Connection,
    *,
    work_ids: Collection[str] | None = None,
) -> Iterator[sqlite3.Row]:
    """Stream passage rows joined with their first and last block IDs."""
    sql = (
        'SELECT p.*, a.id AS first_block_id, z.id AS last_block_id '
        'FROM passages p '
        'JOIN blocks a ON a.work_id=p.work_id AND a.ordinal=p.first_ordinal '
        'JOIN blocks z ON z.work_id=p.work_id AND z.ordinal=p.last_ordinal'
    )
    if getattr(db, 'is_sharded', False):
        if work_ids is not None and not work_ids:
            return
        targets = None if work_ids is None else [wid for wid in db.work_order if wid in work_ids]
        for _wid, shard_db in db.iter_work_shards(targets):
            cursor = shard_db.execute(sql)
            try:
                yield from cursor.fetchall()
            finally:
                cursor.close()
        return
    if work_ids is not None:
        ordered = sorted(work_ids)
        if not ordered:
            return
        for offset in range(0, len(ordered), 500):
            batch = ordered[offset:offset + 500]
            placeholders = ','.join('?' for _ in batch)
            cursor = db.execute(f'{sql} WHERE p.work_id IN ({placeholders})', batch)
            try:
                yield from cursor.fetchall()
            finally:
                cursor.close()
        return
    cursor = db.execute(sql)
    try:
        yield from cursor
    finally:
        cursor.close()


def create_memory_blocks(
    db: sqlite3.Connection,
    work_id: str,
    section_id: str,
    blocks: Sequence[Mapping[str, Any]],
) -> None:
    """Populate a standard-column in-memory ``blocks`` table for isolated adapters."""
    db.execute(
        'CREATE TABLE blocks('
        'id TEXT, work_id TEXT, section_id TEXT, ordinal INTEGER, '
        'file_id TEXT, text TEXT, data TEXT)'
    )
    db.executemany(
        'INSERT INTO blocks VALUES(?,?,?,?,?,?,?)',
        (
            (
                str(block['id']) if block.get('id') is not None else f'mem_block_{i}',
                work_id,
                str(block['section_id']) if block.get('section_id') is not None else section_id,
                i,
                str(block['file_id']) if block.get('file_id') is not None else '',
                str(block['text']) if block.get('text') is not None else '',
                json.dumps(dict(block), ensure_ascii=False),
            )
            for i, block in enumerate(blocks)
        ),
    )
