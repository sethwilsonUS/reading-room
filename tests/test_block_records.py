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


def test_block_writer_round_trips_normalized_blocks_and_deduplicates_storage():
    with _make_db() as db:
        writer = block_records.BlockWriter('work_1')
        file_one_path = '/synthetic/series/vol1/part1.epub'
        file_two_path = '/synthetic/series/vol1/part2.epub'
        writer.register_file('file_1', file_one_path, ['Synthetic warning one'])
        writer.register_file('file_2', file_two_path, [])

        records = [
            {
                'id': 'b1',
                'ordinal': 0,
                'global_ordinal': 1,
                'file_id': 'file_1',
                'kind': 'heading',
                'level': 1,
                'source_kind': 'heading',
                'source_level': 1,
                'text': 'Chapter 1: Harbor Bells',
                'search_text': 'Chapter 1: Harbor Bells',
                'heading_path': ['Chapter 1: Harbor Bells'],
                'source_heading_path': ['Chapter 1: Harbor Bells'],
                'locator': {'member': 'EPUB/ch1.xhtml', 'element_ordinal': 1, 'element_id': 'h1'},
                'path': file_one_path,
                'location': 'part1.epub · EPUB/ch1.xhtml · block 1',
                'attribution': 'Hannah Lindqvist',
                'text_type': 'unknown',
                'is_boilerplate': False,
                'note_refs': [],
                'image_refs': [],
                'extraction_warnings': ['Synthetic warning one'],
            },
            {
                'id': 'b2',
                'ordinal': 1,
                'global_ordinal': 2,
                'file_id': 'file_1',
                'kind': 'paragraph',
                'source_kind': 'paragraph',
                'source_level': None,
                'text': 'Coastal bells sounded across the winter fog.',
                'search_text': 'Coastal bells sounded across the winter fog.',
                'heading_path': ['Chapter 1: Harbor Bells'],
                'source_heading_path': ['Chapter 1: Harbor Bells'],
                'locator': {'member': 'EPUB/ch1.xhtml', 'element_ordinal': 2, 'page': '12'},
                'path': file_one_path,
                'location': 'part1.epub · EPUB/ch1.xhtml · page 12',
                'attribution': 'Hannah Lindqvist',
                'text_type': 'unknown',
                'is_boilerplate': False,
                'note_refs': [{'id': 'fn1', 'label': '1'}],
                'image_refs': [],
                'extraction_warnings': ['Synthetic warning one'],
                # Colliding compact keys must be escaped without clobbering internal fields.
                'k': 'custom-k-value',
                'hp': 'custom-hp-value',
            },
            {
                'id': 'b3',
                'ordinal': 2,
                'global_ordinal': 3,
                'file_id': 'file_1',
                'kind': 'pagebreak',
                'source_kind': 'pagebreak',
                'source_level': None,
                'text': '13',
                'search_text': '13',
                'heading_path': ['Chapter 1: Harbor Bells'],
                'source_heading_path': ['Chapter 1: Harbor Bells'],
                'locator': {'member': 'EPUB/ch1.xhtml', 'element_ordinal': 3, 'page': '13'},
                'path': file_one_path,
                'location': 'part1.epub · EPUB/ch1.xhtml · page 13',
                'attribution': 'Hannah Lindqvist',
                'text_type': 'unknown',
                'printed_page': True,
                'is_boilerplate': False,
                'note_refs': [],
                'image_refs': [],
                'extraction_warnings': ['Synthetic warning one'],
            },
            {
                'id': 'b4',
                'ordinal': 3,
                'global_ordinal': 4,
                'file_id': 'file_1',
                'kind': 'image',
                'source_kind': 'image',
                'source_level': None,
                'text': '',
                'search_text': '',
                'heading_path': ['Chapter 1: Harbor Bells'],
                'source_heading_path': ['Chapter 1: Harbor Bells'],
                'locator': {'member': 'EPUB/ch1.xhtml', 'element_ordinal': 4, 'page': '13'},
                'path': file_one_path,
                'location': 'part1.epub · EPUB/ch1.xhtml · page 13',
                'attribution': 'Hannah Lindqvist',
                'is_boilerplate': False,
                'note_refs': [],
                'image_refs': ['EPUB/fig1.png'],
                'extraction_warnings': ['Synthetic warning one'],
            },
            {
                'id': 'b5',
                'ordinal': 0,
                'global_ordinal': 5,
                'file_id': 'file_2',
                'kind': 'note',
                'source_kind': 'paragraph',
                'source_level': None,
                'text': 'Note 1: Measured from the northern pier.',
                'search_text': 'Note 1: Measured from the northern pier.',
                'heading_path': ['Chapter 1: Harbor Bells'],
                'source_heading_path': ['Notes'],
                'locator': {'element_ordinal': 1},  # no member in locator
                'path': file_two_path,
                'location': 'custom explicit location label',
                'attribution': 'Hannah Lindqvist',
                'text_type': 'unknown',
                'is_boilerplate': False,
                'note_refs': [],
                'image_refs': [],
            },
            {
                'id': 'b6',
                'ordinal': 1,
                'global_ordinal': 6,
                'file_id': 'file_2',
                'kind': 'paragraph',
                'text': 'Minimal block lacking optional structure metadata.',
                'locator': {'member': 'EPUB/ch2.xhtml'},
                'path': file_two_path,
                'location': 'part2.epub · EPUB/ch2.xhtml · block 2',
                'heading_path': [],
                'is_boilerplate': True,
                'note_refs': [],
                'image_refs': [],
                'text_type': None,
            },
        ]

        for rec in records:
            writer.add_block(
                rec['id'],
                'sec_1' if rec['id'] != 'b6' else 'sec_2',
                rec['global_ordinal'],
                rec['file_id'],
                rec['text'],
                dict(rec),
            )
        # Apply passage/segment update through BlockWriter before flushing.
        writer.update_block(
            'b2',
            {
                'attribution': 'Nora Vance',
                'attribution_scope': 'segment',
                'text_type': 'commentary',
                'segment_id': 'b2',
                'passage_id': 'p_1',
            },
        )
        records[1].update(
            attribution='Nora Vance',
            attribution_scope='segment',
            text_type='commentary',
            segment_id='b2',
            passage_id='p_1',
        )
        writer.flush(db)
        # Double flush is a safe no-op.
        writer.flush(db)

        db.execute('INSERT INTO unit_blocks VALUES(?,?,?,?)', ('u1', 'b5', 5, 'note'))
        db.execute('INSERT INTO unit_blocks VALUES(?,?,?,?)', ('u1', 'b2', 2, 'body'))

        # Verify normalized reference tables store each shared fact once.
        assert db.execute('SELECT count(*) FROM block_files').fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM block_sections').fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM block_heading_paths').fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM block_members').fetchone()[0] == 2

        # Verify raw blocks.data uses the non-JSON compact prefix and does not duplicate shared fields.
        compact_prefix = f'{block_records.COMPACT_RECORD_PREFIX}{block_records.NORMALIZED_BLOCK_VERSION}:'
        raw_by_id = {}
        for row in db.execute('SELECT id, data FROM blocks'):
            assert row['data'].startswith(compact_prefix)
            raw_by_id[row['id']] = json.loads(row['data'][len(compact_prefix):])
        for bid, payload in raw_by_id.items():
            for forbidden in ('text', 'search_text', 'id', 'file_id', 'global_ordinal', 'path', 'heading_path'):
                assert forbidden not in payload, f'{forbidden} leaked into {bid}'
            if bid != 'b5':
                assert 'location' not in payload
        assert raw_by_id['b5']['location'] == 'custom explicit location label'
        assert 'k' not in raw_by_id['b2']  # default paragraph kind omitted; colliding 'k' escaped in _x
        assert raw_by_id['b2']['_x'] == {'k': 'custom-k-value', 'hp': 'custom-hp-value'}

        # Verify lossless round-trip through every accessor path.
        loaded_work = block_records.blocks_for_work(db, 'work_1')
        assert len(loaded_work) == len(records)
        for expected, actual in zip(records, loaded_work, strict=True):
            expected_copy = {k: v for k, v in expected.items() if k != 'search_text'}
            expected_copy['work_id'] = 'work_1'
            expected_copy['section_id'] = 'sec_1' if expected['id'] != 'b6' else 'sec_2'
            assert actual == expected_copy

        assert block_records.blocks_in_range(db, 'work_1', 2, 3) == loaded_work[1:3]
        assert block_records.blocks_for_section(db, 'sec_2') == [loaded_work[5]]
        assert block_records.blocks_for_file(db, 'file_2') == loaded_work[4:6]
        assert block_records.blocks_matching_text(db, 'work_1', ['winter fog']) == [loaded_work[1]]

        unit_blocks = block_records.blocks_for_unit(db, 'u1')
        assert [(b['id'], b['role']) for b in unit_blocks] == [('b2', 'body'), ('b5', 'note')]
        assert unit_blocks[1]['source_heading_path'] == ['Notes']
        assert unit_blocks[1]['heading_path'] == ['Chapter 1: Harbor Bells']

        # decode_block_row with db=... reconstructs normalized rows too.
        raw_row = db.execute('SELECT * FROM blocks WHERE id=?', ('b2',)).fetchone()
        assert block_records.decode_block_row(raw_row, db=db) == loaded_work[1]

        # Lazy BlockTextView understands compact normalized kind encoding (including escaped _x.kind).
        views = list(block_records.iter_block_text_views_in_range(db, 'work_1', 1, 3))
        assert [(v.id, v.kind) for v in views] == [
            ('b1', 'heading'),
            ('b2', 'paragraph'),
            ('b3', 'pagebreak'),
        ]
        assert block_records.BlockTextView('bx', 'x', compact_prefix + json.dumps({'_x': {'kind': None}})).kind == ''
        assert block_records.BlockTextView('by', 'y', compact_prefix + json.dumps({'_x': {'kind': 7}})).kind == '7'
        with pytest.raises(ValueError, match='extra payload'):
            _ = block_records.BlockTextView('bz', 'z', compact_prefix + json.dumps({'_x': ['bad']})).kind


def test_normalized_decode_rejects_malformed_payloads_and_missing_lookups():
    with _make_db() as db:
        writer = block_records.BlockWriter('work_1')
        writer.register_file('file_1', '/synthetic/book.epub', [])
        writer.add_block(
            'b1',
            'sec_1',
            1,
            'file_1',
            'Valid paragraph.',
            {
                'ordinal': 0,
                'kind': 'paragraph',
                'heading_path': ['Chapter 1'],
                'source_heading_path': ['Chapter 1'],
                'source_kind': 'paragraph',
                'source_level': None,
                'locator': {'member': 'ch1.xhtml'},
                'path': '/synthetic/book.epub',
                'location': 'book.epub · ch1.xhtml · block 1',
                'attribution': 'Author',
                'text_type': 'unknown',
                'is_boilerplate': False,
                'note_refs': [],
                'image_refs': [],
            },
        )
        with pytest.raises(KeyError, match='Unknown block ID'):
            writer.update_block('missing', {'text_type': 'prose'})
        writer.flush(db)

        raw_row = db.execute('SELECT * FROM blocks WHERE id=?', ('b1',)).fetchone()
        # Decoding a normalized row without a database connection must fail explicitly.
        with pytest.raises(ValueError, match='require a database connection'):
            block_records.decode_block_row(raw_row)

        # Unsupported or malformed compact header versions must fail on both decode and BlockTextView.
        compact_prefix = f'{block_records.COMPACT_RECORD_PREFIX}{block_records.NORMALIZED_BLOCK_VERSION}:'
        for bad_payload in (
            f'{block_records.COMPACT_RECORD_PREFIX}0:{{}}',
            f'{block_records.COMPACT_RECORD_PREFIX}2:{{}}',
            f'{block_records.COMPACT_RECORD_PREFIX}+1:{{}}',
            f'{block_records.COMPACT_RECORD_PREFIX}01:{{}}',
            f'{block_records.COMPACT_RECORD_PREFIX}true:{{}}',
            f'{block_records.COMPACT_RECORD_PREFIX}1',
            f'{block_records.COMPACT_RECORD_PREFIX}:{{}}',
        ):
            with pytest.raises(ValueError, match='Unsupported normalized block record version'):
                block_records.decode_block_row(
                    {
                        'id': 'bx',
                        'work_id': 'work_1',
                        'section_id': 'sec_1',
                        'ordinal': 1,
                        'file_id': 'file_1',
                        'text': 'x',
                        'data': bad_payload,
                    },
                    db=db,
                )
            with pytest.raises(ValueError, match='Unsupported normalized block record version'):
                _ = block_records.BlockTextView('bx', 'x', bad_payload).kind

        # Invalid field types inside a compact v1 payload must be rejected at the boundary.
        bad_payloads = [
            {'o': True},
            {'o': '0'},
            {'o': 0, 'k': 42},
            {'o': 0, 'd': -1},
            {'o': 0, 'd': 128},
            {'o': 0, 'd': True},
            {'o': 0, 'd': '0'},
            {'o': 0, 'hp': -1},
            {'o': 0, 'hp': True},
            {'o': 0, 'shp': -2},
            {'o': 0, 'm': 0},
            {'o': 0, 'm': False},
            {'o': 0, 'l': ['not-an-object']},
            {'o': 0, '_x': ['not-an-object']},
            {'o': 0, 'path': 123},
        ]
        for bad in bad_payloads:
            with pytest.raises(ValueError):
                block_records.decode_block_row(
                    {
                        'id': 'bx',
                        'work_id': 'work_1',
                        'section_id': 'sec_1',
                        'ordinal': 1,
                        'file_id': 'file_1',
                        'text': 'x',
                        'data': compact_prefix + json.dumps(bad),
                    },
                    db=db,
                )

        # Missing referenced lookup rows fail clearly on both lazy and preloaded paths.
        db.execute('DELETE FROM block_heading_paths')
        with pytest.raises(ValueError, match='Missing normalized heading path'):
            block_records.blocks_in_range(db, 'work_1', 1, 1)
        with pytest.raises(ValueError, match='Missing normalized heading path'):
            block_records.blocks_for_work(db, 'work_1')

        # Corrupt lookup JSON fails clearly.
        db.execute('INSERT INTO block_heading_paths VALUES(?,?,?)', ('work_1', 1, 'not-json'))
        with pytest.raises(ValueError, match='not valid JSON'):
            block_records.blocks_in_range(db, 'work_1', 1, 1)

        # Missing lookup tables altogether on a normalized row fails cleanly.
        db.execute('DROP TABLE block_files')
        with pytest.raises(ValueError, match='missing or unreadable'):
            block_records.blocks_in_range(db, 'work_1', 1, 1)
        with pytest.raises(ValueError, match='missing or unreadable'):
            block_records.blocks_for_work(db, 'work_1')


def test_mixed_normalized_and_legacy_rows_coexist_in_same_database():
    with _make_db() as db:
        writer = block_records.BlockWriter('work_1')
        writer.register_file('file_1', '/synthetic/book.epub', [])
        writer.add_block(
            'b1',
            'sec_1',
            1,
            'file_1',
            'Normalized paragraph.',
            {
                'ordinal': 0,
                'kind': 'paragraph',
                'heading_path': ['Chapter 1'],
                'source_heading_path': ['Chapter 1'],
                'source_kind': 'paragraph',
                'source_level': None,
                'locator': {'member': 'ch1.xhtml', 'page': '10'},
                'path': '/synthetic/book.epub',
                'location': 'book.epub · ch1.xhtml · page 10',
                'attribution': 'Author',
                'text_type': 'unknown',
                'is_boilerplate': False,
                'note_refs': [],
                'image_refs': [],
            },
        )
        writer.flush(db)
        # Insert a full legacy-style block row directly into the same database.
        _insert_block(db, bid='b2', work_id='work_1', section_id='sec_1', global_ordinal=2, file_id='file_1', text='Legacy row.')

        loaded = block_records.blocks_for_work(db, 'work_1')
        assert [(b['id'], b['text'], b['location']) for b in loaded] == [
            ('b1', 'Normalized paragraph.', 'book.epub · ch1.xhtml · page 10'),
            ('b2', 'Legacy row.', 'book.epub · ch1.xhtml · page 12'),
        ]


def test_lookup_context_enforces_work_scope_on_warm_cache_and_tuple_rows():
    with _make_db(row_factory=None) as db:
        writer = block_records.BlockWriter('work_1')
        writer.register_file('file_1', '/synthetic/book1.epub', ['Synthetic note'])
        writer.add_block(
            'b1',
            'sec_1',
            1,
            'file_1',
            'Normalized work one text.',
            {
                'ordinal': 0,
                'kind': 'paragraph',
                'heading_path': ['Chapter 1'],
                'source_heading_path': ['Chapter 1'],
                'source_kind': 'paragraph',
                'source_level': None,
                'locator': {'member': 'ch1.xhtml', 'page': '4'},
                'path': '/synthetic/book1.epub',
                'location': 'book1.epub · ch1.xhtml · page 4',
                'attribution': 'Author One',
                'text_type': 'unknown',
                'is_boilerplate': False,
                'note_refs': [],
                'image_refs': [],
                'extraction_warnings': ['Synthetic note'],
            },
        )
        writer.flush(db)
        db.execute('INSERT INTO unit_blocks VALUES(?,?,?,?)', ('u1', 'b1', 1, 'body'))

        # All normalized query accessors must work with default tuple row_factory=None.
        assert block_records.blocks_for_work(db, 'work_1')[0]['location'] == 'book1.epub · ch1.xhtml · page 4'
        assert block_records.blocks_in_range(db, 'work_1', 1, 1)[0]['heading_path'] == ['Chapter 1']
        assert block_records.blocks_for_section(db, 'sec_1')[0]['extraction_warnings'] == ['Synthetic note']
        assert block_records.blocks_for_file(db, 'file_1')[0]['attribution'] == 'Author One'
        assert block_records.blocks_for_unit(db, 'u1')[0]['role'] == 'body'
        assert block_records.blocks_matching_text(db, 'work_1', ['work one'])[0]['id'] == 'b1'

        # Warm cache for work_1 must NOT satisfy cross-work lookups for work_2.
        ctx = block_records._LookupContext(db)
        assert ctx.file_info('work_1', 'file_1').path == '/synthetic/book1.epub'
        assert ctx.section_defaults('work_1', 'sec_1').attribution == 'Author One'
        with pytest.raises(ValueError, match='Missing normalized block file record'):
            ctx.file_info('work_2', 'file_1')
        with pytest.raises(ValueError, match='Missing normalized block section record'):
            ctx.section_defaults('work_2', 'sec_1')


def test_normalized_round_trip_preserves_none_and_omitted_edge_keys_and_validates_view_kind():
    with _make_db() as db:
        writer = block_records.BlockWriter('work_1')
        writer.register_file('file_1', '/synthetic/edge.epub', ['File-level warning'])
        records = [
            {
                'id': 'b_none_attr_and_shp',
                'ordinal': 0,
                'global_ordinal': 1,
                'file_id': 'file_1',
                'kind': 'paragraph',
                'source_kind': 'paragraph',
                'source_level': None,
                'text': 'Explicit None attribution and source_heading_path without heading_path.',
                'source_heading_path': None,
                'locator': {'member': 'edge.xhtml'},
                'path': '/synthetic/edge.epub',
                'location': 'edge.epub · edge.xhtml · block 1',
                'attribution': None,
                'text_type': 'unknown',
                'is_boilerplate': False,
                'note_refs': [],
                'image_refs': [],
                # Deliberately omit extraction_warnings despite file-level warnings.
            },
            {
                'id': 'b_nonlist_hp',
                'ordinal': 1,
                'global_ordinal': 2,
                'file_id': 'file_1',
                'kind': 'paragraph',
                'source_kind': 'paragraph',
                'source_level': None,
                'text': 'Equal non-list heading_path and source_heading_path.',
                'heading_path': 'non-list-heading',
                'source_heading_path': 'non-list-heading',
                'locator': {'member': 'edge.xhtml'},
                'path': '/synthetic/edge.epub',
                'location': 'edge.epub · edge.xhtml · block 2',
                'text_type': 'unknown',
                'is_boilerplate': False,
                'note_refs': [],
                'image_refs': [],
                'extraction_warnings': ['File-level warning'],
            },
        ]
        for rec in records:
            writer.add_block(rec['id'], 'sec_edge', rec['global_ordinal'], 'file_1', rec['text'], dict(rec))
        writer.flush(db)

        loaded = block_records.blocks_for_work(db, 'work_1')
        assert len(loaded) == 2
        for expected, actual in zip(records, loaded, strict=True):
            assert actual == {**expected, 'work_id': 'work_1', 'section_id': 'sec_edge'}
        assert 'attribution' in loaded[0] and loaded[0]['attribution'] is None
        assert 'source_heading_path' in loaded[0] and loaded[0]['source_heading_path'] is None
        assert 'heading_path' not in loaded[0]
        assert 'extraction_warnings' not in loaded[0]
        assert loaded[1]['source_heading_path'] == 'non-list-heading'
        assert 'attribution' not in loaded[1]

    # BlockTextView.kind must reject non-string compact 'k' just like _decode_normalized.
    compact_prefix = f'{block_records.COMPACT_RECORD_PREFIX}{block_records.NORMALIZED_BLOCK_VERSION}:'
    for bad_k in (42, True, None, ['paragraph']):
        with pytest.raises(ValueError, match='Normalized block kind must be a string'):
            _ = block_records.BlockTextView('bx', 'x', compact_prefix + json.dumps({'k': bad_k})).kind


def test_legacy_row_with_literal_underscore_v_field_decodes_as_legacy():
    legacy_json = json.dumps({'ordinal': 0, 'kind': 'heading', '_v': 'vendor-tag', 'text': 'Legacy heading'})
    with _make_db() as db:
        _insert_block(
            db,
            bid='b_legacy_v',
            work_id='work_1',
            section_id='sec_1',
            global_ordinal=1,
            file_id='file_1',
            text='Legacy heading',
            data=legacy_json,
        )
        loaded = block_records.blocks_for_work(db, 'work_1')
        assert len(loaded) == 1
        assert loaded[0]['kind'] == 'heading'
        assert loaded[0]['_v'] == 'vendor-tag'
        assert loaded[0]['text'] == 'Legacy heading'

        views = list(block_records.iter_block_text_views_in_range(db, 'work_1', 1, 1))
        assert [(v.id, v.kind) for v in views] == [('b_legacy_v', 'heading')]

    direct = block_records.decode_block_row({'id': 'b_legacy_v', 'text': 'Legacy heading', 'data': legacy_json})
    assert direct['kind'] == 'heading' and direct['_v'] == 'vendor-tag'


def test_explicit_false_and_empty_default_fields_round_trip_without_inventing_omitted_keys():
    with _make_db() as db:
        writer = block_records.BlockWriter('work_1')
        writer.register_file('file_1', '/synthetic/defaults.epub', [])
        explicit_epub = {
            'id': 'b_epub_explicit',
            'ordinal': 0,
            'global_ordinal': 1,
            'file_id': 'file_1',
            'kind': 'paragraph',
            'source_kind': 'paragraph',
            'source_level': None,
            'text': 'EPUB paragraph with explicit false and empty fields.',
            'heading_path': ['Chapter 1'],
            'source_heading_path': ['Chapter 1'],
            'locator': {'member': 'ch1.xhtml', 'element_ordinal': 1},
            'path': '/synthetic/defaults.epub',
            'location': 'defaults.epub · ch1.xhtml · block 1',
            'attribution': 'Author',
            'text_type': 'unknown',
            'is_boilerplate': False,
            'note_refs': [],
            'image_refs': [],
            'is_navigation': False,
            'supplemental': False,
            'links': [],
        }
        explicit_docx = {
            'id': 'b_docx_explicit',
            'ordinal': 1,
            'global_ordinal': 2,
            'file_id': 'file_1',
            'kind': 'paragraph',
            'source_kind': 'paragraph',
            'source_level': None,
            'text': 'DOCX paragraph with explicit bookmarks list and omitted EPUB keys.',
            'heading_path': ['Chapter 1'],
            'source_heading_path': ['Chapter 1'],
            'locator': {'member': 'word/document.xml', 'paragraph': 1},
            'path': '/synthetic/defaults.epub',
            'location': 'defaults.epub · word/document.xml · block 2',
            'attribution': 'Author',
            'text_type': 'unknown',
            'is_boilerplate': False,
            'note_refs': [],
            'image_refs': [],
            'bookmarks': [],
        }
        omitted_all = {
            'id': 'b_omitted',
            'ordinal': 2,
            'global_ordinal': 3,
            'file_id': 'file_1',
            'kind': 'paragraph',
            'source_kind': 'paragraph',
            'source_level': None,
            'text': 'Minimal block omitting every optional default field.',
            'heading_path': ['Chapter 1'],
            'source_heading_path': ['Chapter 1'],
            'locator': {'member': 'ch1.xhtml', 'element_ordinal': 3},
            'path': '/synthetic/defaults.epub',
            'location': 'defaults.epub · ch1.xhtml · block 3',
            'attribution': 'Author',
            'text_type': 'unknown',
            '_v': 'custom-user-v-value',
        }
        non_bool_falsy = {
            'id': 'b_non_bool',
            'ordinal': 3,
            'global_ordinal': 4,
            'file_id': 'file_1',
            'kind': 'paragraph',
            'source_kind': 'paragraph',
            'source_level': None,
            'text': 'Non-bool falsy and None values stay verbatim.',
            'heading_path': ['Chapter 1'],
            'source_heading_path': ['Chapter 1'],
            'locator': {'member': 'ch1.xhtml', 'element_ordinal': 4},
            'path': '/synthetic/defaults.epub',
            'location': 'defaults.epub · ch1.xhtml · block 4',
            'attribution': 'Author',
            'text_type': 'unknown',
            'is_navigation': 0,
            'links': None,
            'd': 'custom-d-value',
        }
        records = [explicit_epub, explicit_docx, omitted_all, non_bool_falsy]
        for rec in records:
            writer.add_block(rec['id'], 'sec_defaults', rec['global_ordinal'], 'file_1', rec['text'], dict(rec))
        writer.flush(db)

        # Ensure default fields are stored via compact bitmask rather than repeated verbose keys.
        compact_prefix = f'{block_records.COMPACT_RECORD_PREFIX}{block_records.NORMALIZED_BLOCK_VERSION}:'
        epub_raw = db.execute('SELECT data FROM blocks WHERE id=?', ('b_epub_explicit',)).fetchone()[0]
        epub_payload = json.loads(epub_raw[len(compact_prefix):])
        for stripped in ('is_boilerplate', 'note_refs', 'image_refs', 'is_navigation', 'supplemental', 'links'):
            assert stripped not in epub_payload

        loaded = block_records.blocks_for_work(db, 'work_1')
        assert len(loaded) == len(records)
        for expected, actual in zip(records, loaded, strict=True):
            assert actual == {**expected, 'work_id': 'work_1', 'section_id': 'sec_defaults'}
        # Explicitly verify presence/absence invariants.
        assert loaded[0]['is_navigation'] is False and loaded[0]['supplemental'] is False and loaded[0]['links'] == []
        assert 'bookmarks' not in loaded[0]
        assert loaded[1]['bookmarks'] == []
        assert all(k not in loaded[1] for k in ('is_navigation', 'supplemental', 'links'))
        assert all(
            k not in loaded[2]
            for k in ('is_boilerplate', 'note_refs', 'image_refs', 'is_navigation', 'supplemental', 'links', 'bookmarks')
        )
        assert loaded[2]['_v'] == 'custom-user-v-value'
        assert type(loaded[3]['is_navigation']) is int and loaded[3]['is_navigation'] == 0
        assert loaded[3]['links'] is None and loaded[3]['d'] == 'custom-d-value'
