"""Unit tests for the single block-record accessor and boundary validation."""
from __future__ import annotations

import json
import sqlite3

import pytest

from book_library import block_records
from book_library.storage import SCHEMA, open_sqlite
from book_library.structure import STRUCTURE_SCHEMA


def _make_db(*, row_factory=sqlite3.Row) -> sqlite3.Connection:
    db = open_sqlite(':memory:')
    db.executescript(SCHEMA)
    db.executescript(STRUCTURE_SCHEMA)
    db.row_factory = row_factory
    return db


def _insert_block(
    db: sqlite3.Connection,
    *,
    bid: str,
    work_id: str = 'work_1',
    section_id: str = 'sec_1',
    global_ordinal: int,
    file_id: str = 'file_1',
    text: str,
    data: dict | str | None = None,
) -> None:
    if data is None:
        payload: str = json.dumps(
            {
                'id': bid,
                'ordinal': global_ordinal - 1,
                'global_ordinal': global_ordinal,
                'file_id': file_id,
                'kind': 'paragraph',
                'text': text,
                'locator': {'member': 'ch1.xhtml', 'page': '12'},
                'path': '/synthetic/book.epub',
                'location': 'book.epub · ch1.xhtml · page 12',
                'heading_path': ['Chapter 1'],
                'is_boilerplate': False,
            },
            ensure_ascii=False,
        )
    elif isinstance(data, dict):
        payload = json.dumps(data, ensure_ascii=False)
    else:
        payload = data
    db.execute(
        'INSERT INTO blocks VALUES(?,?,?,?,?,?,?)',
        (bid, work_id, section_id, global_ordinal, file_id, text, payload),
    )


def test_decode_reconciles_sql_columns_without_clobbering_source_ordinal():
    with _make_db() as db:
        # Simulate a slimmed JSON payload missing redundant text/id/file_id/global_ordinal.
        _insert_block(
            db,
            bid='block_a',
            work_id='work_1',
            section_id='sec_9',
            global_ordinal=7,
            file_id='file_2',
            text='Authoritative column text.',
            data={'ordinal': 0, 'kind': 'heading', 'locator': {'member': 'a.xhtml'}},
        )
        blocks = block_records.blocks_for_work(db, 'work_1')
    assert len(blocks) == 1
    blk = blocks[0]
    assert blk['id'] == 'block_a'
    assert blk['work_id'] == 'work_1'
    assert blk['section_id'] == 'sec_9'
    assert blk['file_id'] == 'file_2'
    assert blk['text'] == 'Authoritative column text.'
    assert blk['global_ordinal'] == 7
    assert blk['ordinal'] == 0  # per-file extraction ordinal stays intact
    assert blk['kind'] == 'heading'


def test_queries_work_with_default_tuple_row_factory():
    with _make_db(row_factory=None) as db:
        _insert_block(db, bid='b1', global_ordinal=1, file_id='f1', text='First block')
        _insert_block(db, bid='b2', global_ordinal=2, file_id='f2', text='Second block')
        # Place the note at a lower unit ordinal than the body block so the test
        # verifies the CASE notes-last clause rather than ordinal ordering alone.
        db.execute('INSERT INTO unit_blocks VALUES(?,?,?,?)', ('u1', 'b2', 1, 'note'))
        db.execute('INSERT INTO unit_blocks VALUES(?,?,?,?)', ('u1', 'b1', 2, 'body'))
        assert [b['id'] for b in block_records.blocks_for_work(db, 'work_1')] == ['b1', 'b2']
        assert [b['id'] for b in block_records.blocks_for_section(db, 'sec_1', limit=1)] == ['b1']
        assert [b['id'] for b in block_records.blocks_for_file(db, 'f2')] == ['b2']
        unit_blocks = block_records.blocks_for_unit(db, 'u1')
        assert [(b['id'], b['role']) for b in unit_blocks] == [('b1', 'body'), ('b2', 'note')]
        assert block_records.block_ordinal(db, 'work_1', 'b2') == 2
        assert block_records.block_ordinal(db, 'work_1', 'missing') is None


def test_range_allowed_file_ids_filters_before_limit_and_skips_unneeded_decode():
    with _make_db() as db:
        # Insert an intentionally invalid JSON row for an excluded file to prove it is never parsed.
        _insert_block(db, bid='b1', global_ordinal=1, file_id='excluded', text='Skip me', data='{not-json')
        _insert_block(db, bid='b2', global_ordinal=2, file_id='kept', text='Keep one')
        _insert_block(db, bid='b3', global_ordinal=3, file_id='kept', text='Keep two')

        result = block_records.blocks_in_range(
            db, 'work_1', 1, 3, limit=1, allowed_file_ids={'kept'}
        )
        assert [b['id'] for b in result] == ['b2']
        assert block_records.blocks_in_range(db, 'work_1', 1, 3, allowed_file_ids=set()) == []
        assert block_records.blocks_in_range(db, 'work_1', 1, 3, limit=0) == []


def test_block_text_view_decodes_kind_lazily():
    with _make_db() as db:
        _insert_block(db, bid='b1', global_ordinal=1, text='Skipped block', data='{not-json')
        _insert_block(
            db,
            bid='b2',
            global_ordinal=2,
            text='12',
            data={'ordinal': 1, 'kind': 'pagebreak'},
        )
        _insert_block(
            db,
            bid='b3',
            global_ordinal=3,
            text='Untyped',
            data={'ordinal': 2, 'kind': None},
        )
        views = list(block_records.iter_block_text_views_in_range(db, 'work_1', 1, 3))
    assert [(v.id, v.text) for v in views] == [('b1', 'Skipped block'), ('b2', '12'), ('b3', 'Untyped')]
    # b1's invalid JSON was never parsed because .kind was not accessed on b1.
    assert views[1].kind == 'pagebreak'
    assert views[2].kind == ''
    with pytest.raises(ValueError, match='not valid JSON'):
        _ = views[0].kind


def test_blocks_matching_text_escapes_sql_like_wildcards():
    with _make_db() as db:
        _insert_block(db, bid='b1', global_ordinal=1, text='100% authentic copy')
        _insert_block(db, bid='b2', global_ordinal=2, text='1000 authentic copy')
        _insert_block(db, bid='b3', global_ordinal=3, text='file_name literal')
        _insert_block(db, bid='b4', global_ordinal=4, text='fileXname different')
        _insert_block(db, bid='b5', global_ordinal=5, text=r'path\segment literal')

        pct = block_records.blocks_matching_text(db, 'work_1', ['100%'])
        assert [b['id'] for b in pct] == ['b1']
        underscore = block_records.blocks_matching_text(db, 'work_1', ['file_name'])
        assert [b['id'] for b in underscore] == ['b3']
        backslash = block_records.blocks_matching_text(db, 'work_1', [r'path\segment'])
        assert [b['id'] for b in backslash] == ['b5']
        assert block_records.blocks_matching_text(db, 'work_1', []) == []
        assert block_records.blocks_matching_text(db, 'work_1', ['100%'], limit=0) == []


def test_decode_block_row_handles_already_decoded_and_rejects_bad_inputs():
    decoded = {'id': 'x', 'ordinal': 4, 'global_ordinal': 10, 'text': 'Hello'}
    copy_out = block_records.decode_block_row(decoded)
    assert copy_out == decoded
    assert copy_out is not decoded

    with _make_db() as db:
        _insert_block(
            db,
            bid='block_row_1',
            work_id='work_1',
            section_id='sec_2',
            global_ordinal=7,
            file_id='file_3',
            text='Column text wins',
            data={'ordinal': 0, 'kind': 'paragraph', 'text': 'JSON fallback text'},
        )
        row_with_null_role = db.execute(
            'SELECT id, work_id, section_id, ordinal, file_id, text, data, NULL AS unit_role '
            'FROM blocks WHERE id=?',
            ('block_row_1',),
        ).fetchone()
        from_row = block_records.decode_block_row(row_with_null_role)
        assert from_row['id'] == 'block_row_1'
        assert from_row['work_id'] == 'work_1'
        assert from_row['section_id'] == 'sec_2'
        assert from_row['file_id'] == 'file_3'
        assert from_row['global_ordinal'] == 7
        assert from_row['ordinal'] == 0
        assert from_row['text'] == 'Column text wins'
        assert 'unit_role' not in from_row

        row_with_null_text = db.execute(
            "SELECT id, work_id, section_id, ordinal, file_id, NULL AS text, data, 'body' AS unit_role "
            'FROM blocks WHERE id=?',
            ('block_row_1',),
        ).fetchone()
        fallback_row = block_records.decode_block_row(row_with_null_text)
        assert fallback_row['text'] == 'JSON fallback text'
        assert fallback_row['unit_role'] == 'body'
        assert fallback_row['global_ordinal'] == 7
        assert fallback_row['ordinal'] == 0

    with pytest.raises(TypeError, match='database row or mapping'):
        block_records.decode_block_row(['not', 'a', 'mapping'])  # type: ignore[arg-type]

    for bad_data in ('not json', '[1, 2, 3]', '42', None, 123):
        with pytest.raises(ValueError, match='Block record data'):
            block_records.decode_block_row({'data': bad_data})


def test_validation_rejects_invalid_limits_and_empty_search_markers():
    with _make_db() as db:
        for bad_limit in (-1, True, False, '5'):
            with pytest.raises(ValueError, match='nonnegative integer'):
                block_records.blocks_for_work(db, 'work_1', limit=bad_limit)  # type: ignore[arg-type]
            with pytest.raises(ValueError, match='nonnegative integer'):
                block_records.blocks_for_section(db, 'sec_1', limit=bad_limit)  # type: ignore[arg-type]
            with pytest.raises(ValueError, match='nonnegative integer'):
                block_records.blocks_in_range(db, 'work_1', 1, 2, limit=bad_limit)  # type: ignore[arg-type]
        for bad_markers in ([''], [123]):
            with pytest.raises(ValueError, match='nonempty strings'):
                block_records.blocks_matching_text(db, 'work_1', bad_markers)  # type: ignore[arg-type]


def test_create_memory_blocks_populates_standard_schema_readable_by_accessor():
    with open_sqlite(':memory:') as db:
        db.row_factory = sqlite3.Row
        sample = [
            {'id': 'b1', 'file_id': 'f1', 'text': 'Alpha', 'kind': 'paragraph', 'path': '/x/a.epub', 'locator': {'page': '5'}},
            {'id': None, 'section_id': None, 'file_id': None, 'text': 'Beta', 'kind': 'paragraph', 'path': '/x/a.epub', 'locator': {'page': '6'}},
        ]
        block_records.create_memory_blocks(db, 'w1', 's1', sample)
        loaded = block_records.blocks_in_range(db, 'w1', 0, 1)
        assert [b['id'] for b in loaded] == ['b1', 'mem_block_1']
        assert [b['section_id'] for b in loaded] == ['s1', 's1']
        assert [b['file_id'] for b in loaded] == ['f1', '']
        assert [b['text'] for b in loaded] == ['Alpha', 'Beta']
        assert [b['locator']['page'] for b in loaded] == ['5', '6']
