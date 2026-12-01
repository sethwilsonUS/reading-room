"""Verification of single-fact exact-index storage, legacy readability, and storage reports."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3

import pytest

from book_library import block_records, exact_index
from book_library.cli import parser, run
from book_library.service import INDEX_VERSION, Library, compact
from book_library.storage import atomic_json, open_sqlite
from book_library.storage_maintenance import storage
from test_block_records_characterization import (
    _synthetic_docx,
    _synthetic_epub,
    build_synthetic_library,
)
from test_semantic import fake_openai
from test_semantic_library import approve


_LEGACY_SCHEMA = '''
PRAGMA page_size=4096;
PRAGMA journal_mode=DELETE;
PRAGMA synchronous=FULL;
CREATE TABLE works(id TEXT PRIMARY KEY,title TEXT,author TEXT,data TEXT);
CREATE TABLE sections(id TEXT PRIMARY KEY,work_id TEXT,title TEXT,ordinal INTEGER,data TEXT);
CREATE INDEX sections_work ON sections(work_id,ordinal);
CREATE TABLE blocks(id TEXT PRIMARY KEY,work_id TEXT,section_id TEXT,ordinal INTEGER,file_id TEXT,text TEXT,data TEXT);
CREATE INDEX blocks_context ON blocks(work_id,ordinal);
CREATE INDEX blocks_section ON blocks(section_id,ordinal);
CREATE TABLE passages(id TEXT PRIMARY KEY,work_id TEXT,section_id TEXT,ordinal INTEGER,first_ordinal INTEGER,last_ordinal INTEGER,text TEXT,heading TEXT,attribution TEXT,boilerplate INTEGER,data TEXT);
CREATE INDEX passages_work ON passages(work_id,ordinal);
CREATE INDEX passages_section ON passages(section_id,ordinal);
CREATE VIRTUAL TABLE passage_fts USING fts5(text,heading,attribution,content='passages',content_rowid='rowid',tokenize='unicode61 remove_diacritics 2');
CREATE TABLE facets(target_id TEXT,work_id TEXT,facet TEXT,value TEXT,origin TEXT,status TEXT,evidence TEXT);
CREATE INDEX facets_lookup ON facets(facet,value,work_id);
CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);
'''


def _materialize_legacy_v6_generation(
    lib: Library,
    dst_db_path: Path,
    *,
    legacy_gen_id: str | None = None,
) -> None:
    """Create an authentic pre-05 (INDEX_VERSION='6') generation DB from a library's active index.

    Mirrors the pre-05 schema (4 KB pages, no block_* lookup tables, no block_format
    metadata) and legacy row layout (full duplicated block JSON including text,
    search_text, path, location, heading_path, source_heading_path, id, file_id,
    global_ordinal, plus post-insert UPDATE blocks per nonblank block).
    """
    from book_library.structure import STRUCTURE_SCHEMA

    with lib._db() as src, open_sqlite(dst_db_path) as dst:
        dst.executescript(_LEGACY_SCHEMA)
        dst.executescript(STRUCTURE_SCHEMA)

        for table in ('works', 'sections', 'passages', 'facets', 'outline_nodes', 'reading_units', 'unit_blocks'):
            rows = src.execute(f'SELECT * FROM "{table}"').fetchall()
            if rows:
                placeholders = ','.join('?' for _ in rows[0])
                dst.executemany(f'INSERT INTO "{table}" VALUES({placeholders})', [tuple(r) for r in rows])

        for key, value in src.execute('SELECT key, value FROM metadata'):
            if key == 'generation':
                dst.execute('INSERT INTO metadata VALUES(?,?)', ('generation', legacy_gen_id or value))
            elif key not in ('block_format', 'format', 'index_version', 'structure_version'):
                dst.execute('INSERT INTO metadata VALUES(?,?)', (key, value))

        work_ids = [row[0] for row in src.execute('SELECT id FROM works')]
        for work_id in work_ids:
            for blk in block_records.iter_blocks_for_work(src, work_id):
                legacy_initial = {
                    k: v
                    for k, v in blk.items()
                    if k not in ('work_id', 'section_id', 'text_type', 'attribution_scope', 'segment_id', 'passage_id')
                }
                legacy_initial['search_text'] = ' '.join(blk['text'].split())
                legacy_initial.setdefault('links', [])
                legacy_initial.setdefault('supplemental', False)
                legacy_initial.setdefault('is_navigation', False)
                dst.execute(
                    'INSERT INTO blocks VALUES(?,?,?,?,?,?,?)',
                    (
                        blk['id'],
                        blk['work_id'],
                        blk['section_id'],
                        blk['global_ordinal'],
                        blk['file_id'],
                        blk['text'],
                        compact(legacy_initial),
                    ),
                )
                if blk['text'].strip():
                    legacy_final = dict(legacy_initial)
                    for extra_key in ('text_type', 'attribution', 'attribution_scope', 'segment_id', 'passage_id'):
                        if extra_key in blk:
                            legacy_final[extra_key] = blk[extra_key]
                    dst.execute('UPDATE blocks SET data=? WHERE id=?', (compact(legacy_final), blk['id']))

        dst.execute("INSERT INTO passage_fts(passage_fts) VALUES('rebuild')")
        dst.commit()
        dst.execute('PRAGMA optimize')


def _build_multi_book_synthetic_fixture(root: Path) -> Library:
    """Build a deterministic 5-book synthetic library (3 EPUBs + 2 split-DOCX commentaries)."""
    root.mkdir(parents=True, exist_ok=True)
    (root / '.catalog').mkdir(exist_ok=True)
    vocab = [
        'harbor', 'beacon', 'lantern', 'tidewater', 'channel', 'breakwater', 'acoustic', 'maritime',
        'notebook', 'ledger', 'chronicle', 'coastal', 'estuary', 'current', 'vessel', 'sounding',
        'compass', 'bell', 'winter', 'granite', 'archive', 'keeper', 'horizon', 'signal',
        'resonance', 'limestone', 'survey', 'measure', 'weather', 'crossing', 'station', 'anchor',
    ]

    def prose(seed_n: int, nwords: int) -> str:
        body = ' '.join(vocab[(seed_n * 17 + k * 7 + (k * k)) % len(vocab)] for k in range(nwords))
        return f'Entry {seed_n}: ' + body.capitalize() + '.'

    books = []
    for b_i in range(3):
        docs = {
            'front.xhtml': (
                '<p>NOTICE</p>'
                '<p>Synthetic Bookshare accessible export wrapper.</p>'
                '<p>Begin Content</p>'
                '<p>Synthetic Monograph Title Page</p>'
            )
        }
        spine = ['front.xhtml']
        page_num = 1
        for p_part in range(1, 3):
            for c_i in range(1, 5):
                rel = f'Text/part{p_part}_chapter_{c_i:02d}_observations.xhtml'
                parts = [
                    f'<h1 id="p{p_part}c{c_i}">Part {p_part}: Northern Coastal Surveys and Acoustic Archives</h1>',
                    f'<h2 id="c{p_part}_{c_i}">Chapter {c_i}: Seasonal Resonance Measurements and Harbor Stations</h2>',
                ]
                for s_i in range(1, 3):
                    parts.append(
                        f'<h3 id="s{p_part}_{c_i}_{s_i}">Section {c_i}.{s_i}: Field Observations and Station Logs</h3>'
                    )
                    for k in range(15):
                        if k % 3 == 0:
                            parts.append(f'<span epub:type="pagebreak" id="pg{page_num}" title="{page_num}"/>')
                            page_num += 1
                        nwords = 8 if k % 4 == 0 else 22
                        parts.append(
                            f'<p id="p_{p_part}_{c_i}_{s_i}_{k}">{prose(b_i * 10000 + p_part * 1000 + c_i * 100 + s_i * 20 + k, nwords)}</p>'
                        )
                docs[rel] = ''.join(parts)
                spine.append(rel)
        ep = _synthetic_epub(
            root / f'Northern Coastal Surveys Volume {b_i + 1}' / f'northern-coastal-surveys-vol-{b_i + 1}.epub',
            docs,
            spine,
        )
        books.append({
            'title': f'Northern Coastal Surveys Vol. {b_i + 1}',
            'author': 'Hannah Lindqvist and Martin Solberg',
            'folder': str(ep.parent),
            'files': [{'path': str(ep), 'name': ep.name, 'format': 'epub'}],
        })

    for b_i in range(2):
        folder = root / f'Edited Commentary on Coastal Architecture Volume {b_i + 1}'
        file_recs = []
        for part_i in range(3):
            elements: list[str | tuple[str, str]] = []
            for c_i in range(1, 4):
                elements.append(
                    ('Heading1', f'Contribution {part_i * 3 + c_i}: Historical Architecture of Northern Breakwaters')
                )
                for k in range(24):
                    nwords = 10 if k % 3 == 0 else 20
                    elements.append(prose(50000 + b_i * 5000 + part_i * 1000 + c_i * 100 + k, nwords))
            dp = _synthetic_docx(folder / f'{part_i + 1:03d}-commentary-part-{part_i + 1}.docx', elements)
            file_recs.append({'path': str(dp), 'name': dp.name, 'format': 'docx', 'sequence': part_i})
        books.append({
            'title': f'Edited Commentary on Coastal Architecture Vol. {b_i + 1}',
            'author': 'Tomas Rivera and Elena Morales',
            'editors': ['Tomas Rivera', 'Elena Morales'],
            'folder': str(folder),
            'files': file_recs,
        })

    (root / '.catalog' / 'library.json').write_text(json.dumps({'books': books}), encoding='utf-8')
    lib = Library(root)
    lib.sync(semantic=False)
    return lib


def test_rebuilt_index_stores_each_paragraph_fact_once(tmp_path):
    root = tmp_path / 'books'
    lib, _ = build_synthetic_library(root)
    assert lib._active()['index_version'] == INDEX_VERSION

    with lib._db() as db:
        meta = dict(db.execute('SELECT key, value FROM metadata').fetchall())
        assert meta['block_format'] == block_records.BLOCK_FORMAT

        file_rows = db.execute('SELECT * FROM block_files').fetchall()
        section_rows = db.execute('SELECT * FROM block_sections').fetchall()
        hp_rows = db.execute('SELECT * FROM block_heading_paths').fetchall()
        member_rows = db.execute('SELECT * FROM block_members').fetchall()
        block_rows = db.execute('SELECT id, text, data FROM blocks').fetchall()

        assert len(file_rows) == 3  # 1 EPUB + 2 split DOCX files
        assert len(section_rows) >= 5
        assert len(hp_rows) >= 4
        assert len(member_rows) >= 5  # EPUB spine items + word/document.xml once for split DOCX

        # Split DOCX work stores 'word/document.xml' once across both part files.
        docx_work_id = next(
            b['id'] for b in lib.books() if b['title'] == 'Collected Studies in Maritime Memory'
        )
        docx_members = [
            row['member']
            for row in db.execute('SELECT member FROM block_members WHERE work_id=?', (docx_work_id,))
        ]
        assert docx_members == ['word/document.xml']

        compact_prefix = f'{block_records.COMPACT_RECORD_PREFIX}{block_records.NORMALIZED_BLOCK_VERSION}:'
        for row in block_rows:
            assert row['data'].startswith(compact_prefix)
            payload = json.loads(row['data'][len(compact_prefix):])
            for duplicated_key in (
                'text',
                'search_text',
                'id',
                'file_id',
                'global_ordinal',
                'path',
                'location',
                'heading_path',
                'source_heading_path',
                'extraction_warnings',
            ):
                assert duplicated_key not in payload, f'Unexpected duplicated key {duplicated_key}'
            if len(row['text'].strip()) > 20:
                assert row['text'] not in row['data']


def test_legacy_pre_05_generation_remains_readable_and_rebuilds_cleanly(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    lib, sources = build_synthetic_library(root)

    # Set up saved selection, usage history, and an approved semantic index with fake OpenAI
    # so we verify durable preservation and zero paid calls across the rebuild.
    books_by_title = {b['title']: b for b in lib.books()}
    epub_work_id = books_by_title['Harbor Acoustics and Signals']['id']
    contents = lib.contents(epub_work_id)
    ch1_node = next(n for n in contents['nodes'] if 'Harbor Acoustics' in n['title'])
    ch1_unit_id = ch1_node['unit_id']
    unit_reading = lib.read_unit(ch1_unit_id)
    p12_block = next(b for b in unit_reading['blocks'] if 'Coastal bells carried' in b['text'])
    saved_sel = lib.create_selection(
        ch1_unit_id,
        [{'block_id': p12_block['id'], 'start': 0, 'end': len(p12_block['text'])}],
    )
    lib.record_target_usage(
        'selection',
        saved_sel['id'],
        {'kind': 'used', 'purpose': 'class-prep', 'project': 'Synthetic seminar', 'notes': 'Kept across rebuild.'},
    )

    initial_calls = fake_openai(monkeypatch, lib.state)
    approve(lib, 'openai')
    first_sem = lib.sync(semantic=True)
    assert first_sem['semantic']['embedded_windows'] > 0
    assert lib.status()['semantic']['state'] == 'ready'
    initial_call_count = len(initial_calls)
    assert initial_call_count > 0

    # Capture exact raw outputs on the normalized v7 generation before switching to legacy v6.
    v7_search = lib.search('harbor bell measurements', engine='exact')
    v7_hit = v7_search['direct'][0]
    v7_read = lib.read(v7_hit['id'], context=1)
    v7_unit = lib.read_unit(ch1_unit_id)
    v7_cite = lib.cite(v7_hit['id'])
    v7_cite_unit = lib.cite_unit(ch1_unit_id)
    v7_sel = lib.selection(saved_sel['id'])
    v7_cite_sel = lib.cite_selection(saved_sel['id'])
    v7_review = lib.review_context(epub_work_id)

    # Replace the active generation with an authentic legacy pre-05 (INDEX_VERSION='6') DB
    # containing the exact same logical rows in legacy duplicated format.
    active = lib._active()
    legacy_gen_id = 'gen_' + 'a' * 20
    legacy_db_name = legacy_gen_id + '.sqlite3'
    legacy_db_path = lib.state / 'generations' / legacy_db_name
    _materialize_legacy_v6_generation(lib, legacy_db_path, legacy_gen_id=legacy_gen_id)
    for item in list((lib.state / 'generations').iterdir()):
        if item == legacy_db_path:
            continue
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()
    legacy_active = {
        'generation': legacy_gen_id,
        'database': legacy_db_name,
        'built_at': active['built_at'],
        'curation_hash': active['curation_hash'],
        'source_signature': active['source_signature'],
        'extract_version': active['extract_version'],
        'index_version': '6',
        'structure_version': active['structure_version'],
    }
    atomic_json(lib.state / 'current.json', legacy_active)

    # Confirm the legacy DB genuinely has no block_* lookup tables and duplicates text in blocks.data.
    with lib._db() as db:
        table_names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert not ({'block_files', 'block_sections', 'block_heading_paths', 'block_members'} & table_names)
        raw_legacy = db.execute('SELECT data FROM blocks WHERE length(text) > 20 LIMIT 1').fetchone()[0]
        assert not raw_legacy.startswith(block_records.COMPACT_RECORD_PREFIX)
        sample_legacy = json.loads(raw_legacy)
        assert 'text' in sample_legacy and 'search_text' in sample_legacy and 'path' in sample_legacy

    def _without_generation(citation: dict) -> dict:
        out = {k: v for k, v in citation.items() if k != 'citation_id'}
        if isinstance(out.get('source_identity'), dict):
            out['source_identity'] = {k: v for k, v in out['source_identity'].items() if k != 'generation'}
        return out

    # Verify every major read surface works on the legacy pre-05 generation and matches v7 verbatim.
    legacy_status = lib.status()
    assert legacy_status['index_pending'] is True
    legacy_search = lib.search('harbor bell measurements', engine='exact')
    assert legacy_search['direct'] == v7_search['direct']
    assert legacy_search['connections'] == v7_search['connections']
    assert lib.read(v7_hit['id'], context=1) == v7_read
    assert lib.read_unit(ch1_unit_id) == v7_unit
    assert _without_generation(lib.cite(v7_hit['id'])) == _without_generation(v7_cite)
    assert _without_generation(lib.cite_unit(ch1_unit_id)) == _without_generation(v7_cite_unit)
    assert lib.selection(saved_sel['id']) == v7_sel
    assert _without_generation(lib.cite_selection(saved_sel['id'])) == _without_generation(v7_cite_sel)
    assert lib.review_context(epub_work_id) == v7_review
    assert v7_sel['available'] is True
    assert v7_cite_sel['locator']['value'] == '12'

    # Snapshot every durable record and every original source file before rebuilding.
    durable_files = [
        *sources.values(),
        lib.state / 'curation.jsonl',
        lib.state / 'selections.jsonl',
        lib.state / 'usage.jsonl',
        lib.state / 'costs.jsonl',
        lib.state / 'config.json',
    ]
    durable_before = {path: path.read_bytes() for path in durable_files}

    # Switch to a failing fake OpenAI provider to prove normal exact rebuild triggers ZERO paid calls.
    def fail_if_called(*_args, **_kwargs):
        raise AssertionError('Exact rebuild must not invoke paid embedding providers.')

    monkeypatch.setattr('book_library.semantic.embed_openai', fail_if_called)

    # A normal sync (without rebuild=True) upgrades v6 -> v7 automatically.
    upgraded = lib.sync(semantic=False)
    assert upgraded['changed'] is True
    assert lib._active()['index_version'] == INDEX_VERSION
    assert lib.status()['index_pending'] is False

    # ADR 0009 retention: previous legacy generation stays on disk as the rollback copy.
    assert legacy_db_path.exists()
    assert (lib.state / 'generations' / upgraded['generation'] / 'generation.json').exists()
    assert storage(lib)['exact']['retained_generations'] == sorted([legacy_gen_id, upgraded['generation']])

    # A repeat sync is a clean no-op.
    assert lib.sync(semantic=False)['changed'] is False

    # Every durable file and original book is byte-for-byte intact.
    for path, expected_bytes in durable_before.items():
        assert path.read_bytes() == expected_bytes, f'Durable file changed during rebuild: {path.name}'

    # Core surfaces stay identical after the normal upgrade rebuild.
    rebuilt_search = lib.search('harbor bell measurements', engine='exact')
    assert rebuilt_search['direct'] == v7_search['direct']
    assert lib.read(v7_hit['id'], context=1) == v7_read
    rebuilt_unit = lib.read_unit(ch1_unit_id)
    assert rebuilt_unit['blocks'] == v7_unit['blocks']
    assert rebuilt_unit['unit'] == v7_unit['unit']
    assert rebuilt_unit['source_paths'] == v7_unit['source_paths']
    assert _without_generation(lib.cite(v7_hit['id'])) == _without_generation(v7_cite)
    assert _without_generation(lib.cite_unit(ch1_unit_id)) == _without_generation(v7_cite_unit)
    assert lib.selection(saved_sel['id']) == v7_sel
    assert _without_generation(lib.cite_selection(saved_sel['id'])) == _without_generation(v7_cite_sel)
    rebuilt_review = lib.review_context(epub_work_id)
    assert rebuilt_review['revision'] == v7_review['revision']
    assert rebuilt_review['book_revision'] == v7_review['book_revision']
    assert rebuilt_review['source_fingerprint'] == v7_review['source_fingerprint']
    assert [(e['id'], e['text'], e['content_hash'], e['location']) for e in rebuilt_review['evidence']] == [
        (e['id'], e['text'], e['content_hash'], e['location']) for e in v7_review['evidence']
    ]

    # Even a full sync(semantic=True) makes ZERO paid API requests because the paid vector cache hits.
    sem_res = lib.sync(semantic=True)
    assert sem_res['changed'] is False
    assert sem_res['semantic']['embedded_windows'] == 0
    assert sem_res['semantic']['cached_windows'] > 0
    assert lib.status()['semantic']['state'] == 'ready'
    assert len(initial_calls) == initial_call_count
    assert (lib.state / 'costs.jsonl').read_bytes() == durable_before[lib.state / 'costs.jsonl']


def test_synthetic_multi_book_generation_is_substantially_smaller_and_storage_reports_accurately(tmp_path):
    root = tmp_path / 'books'
    lib = _build_multi_book_synthetic_fixture(root)

    legacy_db_path = tmp_path / 'legacy-v6.sqlite3'
    legacy_gen_id = 'gen_' + 'b' * 20
    _materialize_legacy_v6_generation(lib, legacy_db_path, legacy_gen_id=legacy_gen_id)

    manifest = exact_index.load_active_manifest(lib)
    manifest_file = lib.state / 'generations' / manifest['generation'] / 'generation.json'
    shard_paths = [
        lib.state / 'generations' / entry['shard_file'] for entry in manifest['works'].values()
    ]
    exact_files = [manifest_file, *shard_paths]
    legacy_bytes = legacy_db_path.stat().st_size
    normalized_bytes = sum(p.lstat().st_size for p in exact_files)

    with open_sqlite(f'file:{legacy_db_path}?mode=ro', uri=True) as old_db, lib._db() as new_db:
        old_data_bytes = old_db.execute('SELECT sum(length(CAST(data AS BLOB))) FROM blocks').fetchone()[0]
        new_data_bytes = new_db.execute('SELECT sum(length(CAST(data AS BLOB))) FROM blocks').fetchone()[0]
        old_block_count = old_db.execute('SELECT count(*) FROM blocks').fetchone()[0]
        new_block_count = new_db.execute('SELECT count(*) FROM blocks').fetchone()[0]

    assert old_block_count == new_block_count > 1000
    assert legacy_bytes / normalized_bytes >= 2.0
    assert old_data_bytes / new_data_bytes >= 10.0

    # Verify `storage` (both API and CLI --json) reports the exact new generation sizes.
    report = storage(lib)
    cli_report = run(parser().parse_args(['--root', str(root), 'storage', '--json']))
    all_gen_files = [p for p in (lib.state / 'generations').rglob('*') if p.is_file() and not p.is_symlink()]
    expected_initial_logical = sum(p.lstat().st_size for p in all_gen_files)
    expected_initial_allocated = sum(p.lstat().st_blocks * 512 for p in all_gen_files)
    for output in (report, cli_report):
        gen_usage = output['components']['generations']
        assert gen_usage['files'] == len(all_gen_files)
        assert gen_usage['logical_bytes'] == expected_initial_logical
        assert gen_usage['allocated_bytes'] == expected_initial_allocated
        assert output['exact']['unique_bytes'] == normalized_bytes
        assert output['exact']['shared_bytes'] == 0

    # Simulate retiring a larger older legacy generation across a rebuild and confirm storage reflects the drop.
    retained_legacy = lib.state / 'generations' / f'{legacy_gen_id}.sqlite3'
    retained_legacy.write_bytes(legacy_db_path.read_bytes())
    older_mtime = manifest_file.stat().st_mtime - 60.0
    os.utime(retained_legacy, (older_mtime, older_mtime))
    with_legacy_report = storage(lib)
    assert with_legacy_report['components']['generations']['logical_bytes'] == expected_initial_logical + legacy_bytes

    lib.sync(rebuild=True, semantic=False)
    after_retire_report = storage(lib)
    assert len(after_retire_report['exact']['retained_generations']) == 2
    assert not retained_legacy.exists()
    retained_files = [p for p in (lib.state / 'generations').rglob('*') if p.is_file() and not p.is_symlink()]
    expected_logical = sum(p.lstat().st_size for p in retained_files)
    expected_allocated = sum(p.lstat().st_blocks * 512 for p in retained_files)
    assert after_retire_report['components']['generations']['logical_bytes'] == expected_logical
    assert after_retire_report['components']['generations']['allocated_bytes'] == expected_allocated
    assert after_retire_report['components']['generations']['logical_bytes'] < (
        with_legacy_report['components']['generations']['logical_bytes']
    )
