"""Single accessor for indexed paragraph (block) records.

Every code path that reads indexed block rows, block text, or block JSON
metadata routes through this module so the storage representation can evolve
in one place while older index generations remain readable.
"""
from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping, Sequence
import json
import sqlite3
from typing import Any

_BLOCK_COLUMNS = 'id, work_id, section_id, ordinal, file_id, text, data'
_QUALIFIED_BLOCK_COLUMNS = (
    'b.id, b.work_id, b.section_id, b.ordinal, b.file_id, b.text, b.data'
)


def _validate_limit(limit: int | None) -> int | None:
    if limit is None:
        return None
    if type(limit) is not int or limit < 0:
        raise ValueError('Block query limit must be a nonnegative integer.')
    return limit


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
) -> dict[str, Any]:
    block = _parse_block_data(raw_data)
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
    return block


def decode_block_row(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    """Decode a block database row or return a shallow copy of a decoded block dict.

    Reconciles authoritative SQL columns (``id``, ``work_id``, ``section_id``,
    ``ordinal`` as ``global_ordinal``, ``file_id``, ``text``, and joined
    ``role``/``unit_role``) with the JSON payload while keeping any per-file
    extraction ordinal intact under ``ordinal``.
    """
    if not isinstance(row, (sqlite3.Row, Mapping)):
        raise TypeError('Block record must be a database row or mapping.')
    keys = row.keys()
    if 'data' in keys:
        block = _parse_block_data(row['data'])
        if 'id' in keys and row['id'] is not None:
            block['id'] = row['id']
        if 'work_id' in keys and row['work_id'] is not None:
            block['work_id'] = row['work_id']
        if 'section_id' in keys and row['section_id'] is not None:
            block['section_id'] = row['section_id']
        if 'ordinal' in keys and row['ordinal'] is not None:
            block['global_ordinal'] = row['ordinal']
        if 'file_id' in keys and row['file_id'] is not None:
            block['file_id'] = row['file_id']
        if 'text' in keys and row['text'] is not None:
            block['text'] = row['text']
        if 'role' in keys and row['role'] is not None:
            block['role'] = row['role']
        if 'unit_role' in keys and row['unit_role'] is not None:
            block['unit_role'] = row['unit_role']
        return block
    return dict(row)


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
            parsed = _parse_block_data(self._raw_data)
            raw_kind = parsed.get('kind', '')
            self._kind = raw_kind if isinstance(raw_kind, str) else ('' if raw_kind is None else str(raw_kind))
        return self._kind


def iter_block_text_views_in_range(
    db: sqlite3.Connection,
    work_id: str,
    first_ordinal: int,
    last_ordinal: int,
) -> Iterator[BlockTextView]:
    """Stream lean text views across an inclusive work-ordinal range."""
    cursor = db.execute(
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
    yielded = 0
    cursor = db.execute(sql, params)
    try:
        for block_id, row_work_id, section_id, global_ordinal, file_id, text, raw_data in cursor:
            if allowed is not None and file_id not in allowed:
                continue
            yield _decode_columns(
                block_id, row_work_id, section_id, global_ordinal, file_id, text, raw_data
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
    sql = f'SELECT {_BLOCK_COLUMNS} FROM blocks WHERE work_id=? ORDER BY ordinal'
    params: list[Any] = [work_id]
    if checked_limit is not None:
        sql += ' LIMIT ?'
        params.append(checked_limit)
    cursor = db.execute(sql, params)
    try:
        for block_id, row_work_id, section_id, global_ordinal, file_id, text, raw_data in cursor:
            yield _decode_columns(
                block_id, row_work_id, section_id, global_ordinal, file_id, text, raw_data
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


def blocks_for_section(
    db: sqlite3.Connection,
    section_id: str,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Return decoded block records for a section in reading order."""
    checked_limit = _validate_limit(limit)
    if checked_limit == 0:
        return []
    sql = f'SELECT {_BLOCK_COLUMNS} FROM blocks WHERE section_id=? ORDER BY ordinal'
    params: list[Any] = [section_id]
    if checked_limit is not None:
        sql += ' LIMIT ?'
        params.append(checked_limit)
    return [
        _decode_columns(
            block_id, work_id, row_section_id, global_ordinal, file_id, text, raw_data
        )
        for block_id, work_id, row_section_id, global_ordinal, file_id, text, raw_data in db.execute(sql, params)
    ]


def blocks_for_unit(
    db: sqlite3.Connection,
    unit_id: str,
) -> list[dict[str, Any]]:
    """Return decoded block records belonging to a reading unit in unit order."""
    sql = (
        f'SELECT {_QUALIFIED_BLOCK_COLUMNS}, ub.role '
        'FROM unit_blocks ub '
        'JOIN blocks b ON b.id=ub.block_id '
        'WHERE ub.unit_id=? '
        "ORDER BY CASE ub.role WHEN 'note' THEN 1 ELSE 0 END, ub.ordinal, b.id"
    )
    return [
        _decode_columns(
            block_id, work_id, section_id, global_ordinal, file_id, text, raw_data, role=role
        )
        for block_id, work_id, section_id, global_ordinal, file_id, text, raw_data, role in db.execute(sql, (unit_id,))
    ]


def blocks_for_file(
    db: sqlite3.Connection,
    file_id: str,
) -> list[dict[str, Any]]:
    """Return decoded block records belonging to one source file in reading order."""
    sql = f'SELECT {_BLOCK_COLUMNS} FROM blocks WHERE file_id=? ORDER BY ordinal'
    return [
        _decode_columns(
            block_id, work_id, section_id, global_ordinal, row_file_id, text, raw_data
        )
        for block_id, work_id, section_id, global_ordinal, row_file_id, text, raw_data in db.execute(sql, (file_id,))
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
    return [
        _decode_columns(
            block_id, row_work_id, section_id, global_ordinal, file_id, text, raw_data
        )
        for block_id, row_work_id, section_id, global_ordinal, file_id, text, raw_data in db.execute(sql, params)
    ]


def block_ordinal(db: sqlite3.Connection, work_id: str, block_id: str) -> int | None:
    """Return the work-wide ordinal for a block ID, or None if not present."""
    row = db.execute(
        'SELECT ordinal FROM blocks WHERE id=? AND work_id=?',
        (block_id, work_id),
    ).fetchone()
    return int(row[0]) if row is not None else None


def passage_boundary_rows(db: sqlite3.Connection) -> sqlite3.Cursor:
    """Stream passage rows joined with their first and last block IDs."""
    return db.execute(
        'SELECT p.*, a.id AS first_block_id, z.id AS last_block_id '
        'FROM passages p '
        'JOIN blocks a ON a.work_id=p.work_id AND a.ordinal=p.first_ordinal '
        'JOIN blocks z ON z.work_id=p.work_id AND z.ordinal=p.last_ordinal'
    )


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
