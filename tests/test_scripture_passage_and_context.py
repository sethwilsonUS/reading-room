"""Tests for contextual Scripture references, Passage View API, and CLI parity."""
from __future__ import annotations

import json
from pathlib import Path
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from book_library import cli, exact_index, scripture_cli, scripture_refs
from book_library.agent_checkpoint import PolicyRefusalError
from book_library.bookshare_links import build_bookshare_reader_url
from book_library.service import Library
from book_library.storage import open_sqlite
from book_library.web import create_app


def _synthetic_epub(
    path: Path,
    spine_html: dict[str, str],
    order: list[str],
    *,
    title: str = 'Synthetic Theology Volume',
    author: str = 'Synthetic Author',
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest_items = '\n'.join(
        f'<item id="item_{i}" href="xhtml/{name}" media-type="application/xhtml+xml"/>'
        for i, name in enumerate(order)
    )
    spine_items = '\n'.join(f'<itemref idref="item_{i}"/>' for i in range(len(order)))
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<dc:title>{title}</dc:title><dc:creator>{author}</dc:creator>'
        '</metadata>'
        f'<manifest>{manifest_items}</manifest>'
        f'<spine>{spine_items}</spine>'
        '</package>'
    )
    container = (
        '<?xml version="1.0"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles>'
        '</container>'
    )
    with ZipFile(path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr('META-INF/container.xml', container)
        zf.writestr('OEBPS/content.opf', opf)
        for name in order:
            body = spine_html[name]
            xhtml = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:epub="http://www.idpf.org/2007/ops">'
                '<head><title>Synthetic</title></head>'
                f'<body>{body}</body></html>'
            )
            zf.writestr(f'OEBPS/xhtml/{name}', xhtml)
    return path


def _build_context_library(root: Path) -> tuple[Library, dict[str, str]]:
    (root / '.catalog').mkdir(parents=True, exist_ok=True)

    romans_epub = _synthetic_epub(
        root / 'RomansStudy' / 'romans-study.epub',
        {
            'ch01.xhtml': (
                '<h1 id="h_rom8">Romans 8</h1>'
                '<p id="p_rom8_1"><span epub:type="pagebreak" id="pg42" title="42"/>'
                'Paul opens Rom 8:1 with assurance, and in v. 25 he speaks of waiting in patience.</p>'
                '<h2 id="h_sub">Life in the Spirit</h2>'
                '<p id="p_rom8_19">Notice vv. 19–31 and especially verse 26 here.</p>'
                '<p id="p_ch5">Compare ch. 5 and chap. 8:1–4 in this argument.</p>'
                '<p id="p_verses">Read verses 4–8 alongside Rom 8:1.</p>'
            ),
            'ch02.xhtml': (
                '<h1 id="h_unrelated">Chapter 2: Civic Virtue</h1>'
                '<p id="p_leak_check">In v. 25 of the treatise and ch. 5 of this book, '
                'and Smith v. Jones, no biblical book is active here.</p>'
                '<h1 id="h_rom_book">Commentary on Romans</h1>'
                '<p id="p_no_chap">Here v. 25 must not resolve before a chapter is named.</p>'
                '<p id="p_with_ch">Turning to ch. 12, Paul urges renewal in v. 2.</p>'
            ),
            'ch03.xhtml': (
                '<h1 id="h_part">Part III: Pauline Themes</h1>'
                '<h2 id="h_phlm">Philemon</h2>'
                '<p id="p_phlm">In v. 12 Paul sends Onesimus back.</p>'
                '<h2 id="h_after">Closing Remarks</h2>'
                '<p id="p_after_no_leak">In v. 12 of the closing hymn, nothing from Philemon leaks.</p>'
            ),
        },
        ['ch01.xhtml', 'ch02.xhtml', 'ch03.xhtml'],
        title='Synthetic Romans Study',
        author='Dr. A. Scholar',
    )

    local_epub = _synthetic_epub(
        root / 'LocalSermons' / 'local-sermons.epub',
        {
            'sermon1.xhtml': (
                '<h1 id="s_h1">John 3:16–21</h1>'
                '<p id="s_p1">In Rom 8:25 we wait with hope.</p>'
                '<p id="s_p2">And in v. 17 of the Gospel? Wait: Rom 8:25 changed the local anchor to Rom 8!</p>'
            ),
        },
        ['sermon1.xhtml'],
        title='Synthetic Local Sermons',
        author='Rev. B. Preacher',
    )

    (root / '.catalog' / 'library.json').write_text(
        json.dumps({
            'books': [
                {
                    'title': 'Synthetic Romans Study',
                    'author': 'Dr. A. Scholar',
                    'contributors': [{'name': 'Dr. A. Scholar', 'role': 'author'}],
                    'bookshare_id': '987654',
                    'folder': str(romans_epub.parent),
                    'files': [{'path': str(romans_epub), 'name': romans_epub.name, 'format': 'epub'}],
                },
                {
                    'title': 'Synthetic Local Sermons',
                    'author': 'Rev. B. Preacher',
                    'folder': str(local_epub.parent),
                    'files': [{'path': str(local_epub), 'name': local_epub.name, 'format': 'epub'}],
                },
            ]
        }),
        encoding='utf-8',
    )
    lib = Library(root)
    lib.sync(semantic=False)
    by_title = {b['title']: b['id'] for b in lib.books()}
    return lib, by_title


def test_contextual_parser_unit_patterns_and_negative_guards():
    # Direct unit test of extract_block_scripture_references with anchor & guards
    anchor = scripture_refs.ScriptureContextAnchor(
        book_code='Rom',
        chapter=8,
        ref_label='Rom 8',
        block_id='blk_h1',
        heading_text='Romans 8',
    )
    refs, next_anchor = scripture_refs.extract_block_scripture_references(
        'In v. 25, vv. 19–31, verse 12, verses 4–8, and verses 28 and 30, plus ch. 5 and chap. 8:1–4.',
        source_kind='paragraph',
        anchor=anchor,
        block_id='blk_p1',
        current_heading='Romans 8',
    )
    assert [(r.normalized_ref, r.resolution_kind) for r in refs] == [
        ('Rom 8:25', 'inferred'),
        ('Rom 8:19-31', 'inferred'),
        ('Rom 8:12', 'inferred'),
        ('Rom 8:4-8', 'inferred'),
        ('Rom 8:28', 'inferred'),
        ('Rom 8:30', 'inferred'),
        ('Rom 5', 'inferred'),
        ('Rom 8:1-4', 'inferred'),
    ]
    assert refs[0].inferred_from_ref == 'Rom 8'
    assert refs[0].inferred_from_block_id == 'blk_h1'
    assert refs[0].inferred_from_heading == 'Romans 8'
    assert next_anchor is not None and next_anchor.book_code == 'Rom' and next_anchor.chapter == 8

    # Zero prior context -> rejected cleanly
    empty_refs, empty_anchor = scripture_refs.extract_block_scripture_references(
        'In v. 25, vv. 19–31, verse 12, verses 4–8, ch. 5, chap. 8:1–4.',
        source_kind='paragraph',
        anchor=None,
    )
    assert empty_refs == []
    assert empty_anchor is None

    # Prose / legal / book-chapter false-positive guards even WITH active anchor
    guarded_refs, _ = scripture_refs.extract_block_scripture_references(
        'In Chapter 5 of this book, Smith v. Jones (Vol. v. 2), verse 4 reasons, and v. 25% fail.',
        source_kind='paragraph',
        anchor=anchor,
    )
    assert guarded_refs == []

    # Multi-chapter explicit range leaves chapter ambiguous so v. 1 does not guess
    ps_refs, ps_anchor = scripture_refs.extract_block_scripture_references(
        'Ps 22–23. Notice v. 1.',
        source_kind='paragraph',
        anchor=None,
    )
    assert [(r.normalized_ref, r.resolution_kind) for r in ps_refs] == [('Ps 22-23', 'explicit')]
    assert ps_anchor is not None and ps_anchor.book_code == 'Ps' and ps_anchor.chapter is None

    # Verse-only / contextual queries stay rejected in parse_scripture_query
    for bad_query in ('v. 25', 'vv. 19-31', 'verse 12', 'verses 4-8', 'ch. 5', 'chap. 8:1-4'):
        with pytest.raises(ValueError):
            scripture_refs.parse_scripture_query(bad_query)

    # Compact explicit `Rom ch8` works while standalone contextual `ch8` is ignored
    compact_explicit = scripture_refs.extract_scripture_references('See Rom ch8.')
    assert [(r.normalized_ref, r.resolution_kind) for r in compact_explicit] == [('Rom 8', 'explicit')]
    compact_ctx, _ = scripture_refs.extract_block_scripture_references(
        'Check ch8 for context.',
        source_kind='paragraph',
        anchor=anchor,
    )
    assert compact_ctx == []

    # Cross-chapter colon continuation after explicit/contextual v./vv. prefix
    cross_explicit = scripture_refs.extract_scripture_references('See Rom 8, vv. 31–9:2.')
    assert [(r.normalized_ref, r.resolution_kind) for r in cross_explicit] == [('Rom 8:31-9:2', 'explicit')]
    cross_ctx, cross_anchor = scripture_refs.extract_block_scripture_references(
        'Notice vv. 31–9:2.',
        source_kind='paragraph',
        anchor=anchor,
    )
    assert [(r.normalized_ref, r.resolution_kind) for r in cross_ctx] == [('Rom 8:31-9:2', 'inferred')]
    assert cross_anchor is not None and cross_anchor.book_code == 'Rom'

    # Contextual chapter list joined with "and" / ", and"
    and_chaps, and_chaps_anchor = scripture_refs.extract_block_scripture_references(
        'Compare chapters 5 and 6, and 7.',
        source_kind='paragraph',
        anchor=anchor,
    )
    assert [(r.normalized_ref, r.resolution_kind) for r in and_chaps] == [
        ('Rom 5', 'inferred'),
        ('Rom 6', 'inferred'),
        ('Rom 7', 'inferred'),
    ]
    assert and_chaps_anchor is not None and and_chaps_anchor.chapter == 7

    # Gentilic and competing book headings must not seed contextual anchors
    for non_biblical_heading in (
        'The Romans and their Empire',
        'History of the Romans',
        'Romans and Galatians',
    ):
        h_refs, h_anchor = scripture_refs.extract_block_scripture_references(
            non_biblical_heading,
            source_kind='heading',
            anchor=None,
        )
        assert h_refs == []
        assert h_anchor is None

    # Trailing qualifiers (other book, nested non-biblical chapter, poem) reject contextual parse
    qual_refs, _ = scripture_refs.extract_block_scripture_references(
        'Read chapter 3 of John, verse 1 of chapter 9, v. 25 of the poem, and v. 25 of John 3:16.',
        source_kind='paragraph',
        anchor=anchor,
    )
    assert [(r.normalized_ref, r.resolution_kind) for r in qual_refs] == [('John 3:16', 'explicit')]

    # Ambiguous multi-chapter / multi-book headings clear active context rather than guessing the last item
    for ambig_heading in ('Romans 8, 12', 'Genesis 1 and Exodus 20', 'Romans 8 and 1 Corinthians'):
        _h_refs, ambig_anchor = scripture_refs.extract_block_scripture_references(
            ambig_heading,
            source_kind='heading',
            anchor=anchor,
            block_id='blk_ambig',
        )
        assert ambig_anchor is None
        follow_refs, _ = scripture_refs.extract_block_scripture_references(
            'In v. 25 we wait.',
            source_kind='paragraph',
            anchor=ambig_anchor,
            block_id='blk_follow',
        )
        assert follow_refs == []

    # Multi-verse heading in the SAME single chapter keeps unambiguous chapter anchor active
    _same_ch_refs, same_ch_anchor = scripture_refs.extract_block_scripture_references(
        'Romans 8:1, 4',
        source_kind='heading',
        anchor=None,
        block_id='blk_same_ch',
    )
    assert same_ch_anchor is not None
    assert same_ch_anchor.book_code == 'Rom' and same_ch_anchor.chapter == 8
    same_follow, _ = scripture_refs.extract_block_scripture_references(
        'Look closely at v. 25.',
        source_kind='paragraph',
        anchor=same_ch_anchor,
        block_id='blk_same_follow',
    )
    assert [(r.normalized_ref, r.resolution_kind) for r in same_follow] == [('Rom 8:25', 'inferred')]


def test_contextual_indexing_boundaries_provenance_and_text_type_groups(tmp_path):
    lib, by_title = _build_context_library(tmp_path / 'books')
    romans_id = by_title['Synthetic Romans Study']

    # Verify SCRIPTURE_INDEX_VERSION is '3' and unchanged sync reuses shards cleanly
    assert scripture_refs.SCRIPTURE_INDEX_VERSION == '3'
    assert lib._active()['scripture_index_version'] == '3'
    second_sync = lib.sync(semantic=False)
    assert second_sync['changed'] is False

    # Annotate one passage as 'commentary' and another as 'scripture'
    with lib._db() as db:
        p_rows = db.shard_for_work(romans_id).execute(
            'SELECT id, text FROM passages WHERE work_id=? ORDER BY ordinal',
            (romans_id,),
        ).fetchall()
    p_rom8_1 = next(r[0] for r in p_rows if 'Rom 8:1' in r[1] and 'v. 25' in r[1])
    p_rom8_19 = next(r[0] for r in p_rows if 'vv. 19–31' in r[1])
    lib.annotate(
        p_rom8_1,
        {'field': 'text_type', 'value': 'scripture', 'evidence': 'Scripture reading text', 'status': 'confirmed'},
    )
    lib.annotate(
        p_rom8_19,
        {'field': 'text_type', 'value': 'commentary', 'evidence': 'Commentary discussion', 'status': 'confirmed'},
    )
    lib.sync(semantic=False)

    # Query Rom 8:25 -> finds explicit + inferred across both books, separated cleanly
    res_all = lib.scripture_passage('Rom 8:25')
    assert res_all['versification'] == 'english'
    assert 'Hebrew and Septuagint' in res_all['versification_note']
    rom_book = next(b for b in res_all['books'] if b['work_id'] == romans_id)
    assert rom_book['explicit_count'] == 1
    assert rom_book['inferred_count'] >= 2
    assert [g['text_type'] for g in rom_book['text_type_groups']] == ['scripture', 'commentary']

    first_inferred = next(m for m in rom_book['matches'] if m['resolution_kind'] == 'inferred')
    assert first_inferred['resolution_kind'] == 'inferred'
    assert first_inferred['normalized_ref'] == 'Rom 8:25'
    assert first_inferred['inferred_from_ref'] == 'Rom 8:1'
    assert first_inferred['inferred_from_heading'] == 'Romans 8'
    assert first_inferred['spot_check_url'].startswith('/read/')
    assert first_inferred['bookshare_reader_url'] == build_bookshare_reader_url(
        '987654', 'xhtml/ch01.xhtml#p_rom8_1'
    )
    # Bookshare URL must NEVER enter locator or citation
    assert 'bookshare_reader_url' not in first_inferred['locator']
    assert 'read.bookshare.org' not in json.dumps(first_inferred['locator'])

    # Local book omits bookshare_reader_url
    local_book = next(b for b in res_all['books'] if b['work_id'] == by_title['Synthetic Local Sermons'])
    assert 'bookshare_reader_url' not in local_book
    assert all('bookshare_reader_url' not in m for m in local_book['matches'])

    # Check ch. 5 and chap. 8:1-4 and Rom 12:2 (from book-only heading "Commentary on Romans" -> ch. 12 -> v. 2)
    rom5 = lib.scripture_passage('Rom 5:1', work_id=romans_id)
    assert any(m['normalized_ref'] == 'Rom 5' and m['resolution_kind'] == 'inferred' for m in rom5['books'][0]['matches'])

    rom12 = lib.scripture_passage('Rom 12:2', work_id=romans_id)
    assert any(
        m['normalized_ref'] == 'Rom 12:2'
        and m['resolution_kind'] == 'inferred'
        and m['inferred_from_ref'] == 'Rom 12'
        for m in rom12['books'][0]['matches']
    )
    # Ensure p_no_chap ("Here v. 25 must not resolve before a chapter is named") did NOT falsely index Rom 8:25
    assert not any('before a chapter is named' in m['raw_text'] for m in rom_book['matches'])

    # Boundary isolation: Chapter 2 ("Civic Virtue") and "Closing Remarks" must not inherit Romans 8 or Philemon
    phlm = lib.scripture_passage('Phlm 12', work_id=romans_id)
    assert phlm['total_matches'] == 1
    assert phlm['books'][0]['matches'][0]['inferred_from_ref'] == 'Phlm'

    # Filter by resolution_kind and text_type
    only_explicit = lib.scripture_passage('Rom 8:25', resolution_kind='explicit')
    assert only_explicit['inferred_matches'] == 0
    assert only_explicit['explicit_matches'] >= 2

    only_commentary = lib.scripture_passage('Rom 8:25', text_type='commentary', resolution_kind='inferred')
    assert only_commentary['total_matches'] >= 1
    assert all(m['text_type'] == 'commentary' and m['resolution_kind'] == 'inferred'
               for b in only_commentary['books'] for m in b['matches'])


def test_legacy_v1_scripture_table_graceful_fallback(tmp_path):
    lib, by_title = _build_context_library(tmp_path / 'books_legacy')
    romans_id = by_title['Synthetic Romans Study']
    legacy_db_path = tmp_path / 'legacy_v1.sqlite3'
    with open_sqlite(legacy_db_path) as ldb:
        ldb.executescript(
            'CREATE TABLE works(id TEXT PRIMARY KEY,title TEXT,author TEXT,data TEXT);'
            'CREATE TABLE sections(id TEXT PRIMARY KEY,work_id TEXT,title TEXT,ordinal INTEGER,data TEXT);'
            'CREATE TABLE blocks(id TEXT PRIMARY KEY,work_id TEXT,section_id TEXT,ordinal INTEGER,file_id TEXT,text TEXT,data TEXT);'
            'CREATE TABLE block_sections(section_id TEXT PRIMARY KEY,work_id TEXT,attribution TEXT,heading_path_id INTEGER,member_id INTEGER,text_type TEXT,default_flags INTEGER);'
            'CREATE TABLE passages(id TEXT PRIMARY KEY,work_id TEXT,section_id TEXT,ordinal INTEGER,first_ordinal INTEGER,last_ordinal INTEGER,text TEXT,heading TEXT,attribution TEXT,boilerplate INTEGER,data TEXT);'
            'CREATE TABLE unit_blocks(unit_id TEXT,block_id TEXT,ordinal INTEGER,role TEXT,PRIMARY KEY(unit_id,block_id));'
            "CREATE TABLE scripture_refs(id TEXT PRIMARY KEY,work_id TEXT NOT NULL,section_id TEXT NOT NULL,block_id TEXT NOT NULL,ordinal INTEGER NOT NULL,source_kind TEXT NOT NULL,resolution_kind TEXT NOT NULL DEFAULT 'explicit',raw_text TEXT NOT NULL,normalized_ref TEXT NOT NULL,book_code TEXT NOT NULL,start_chapter INTEGER NOT NULL,start_verse INTEGER,end_chapter INTEGER NOT NULL,end_verse INTEGER,start_key INTEGER NOT NULL,end_key INTEGER NOT NULL,open_ended INTEGER NOT NULL DEFAULT 0,locator_json TEXT NOT NULL);"
        )
        ldb.execute('INSERT INTO works VALUES(?,?,?,?)', (romans_id, 'Legacy V1 Book', 'Auth', '{}'))
        ldb.execute('INSERT INTO sections VALUES(?,?,?,?,?)', ('sec1', romans_id, 'Romans 8', 1, '{}'))
        ldb.execute(
            'INSERT INTO scripture_refs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                's1', romans_id, 'sec1', 'b1', 1, 'paragraph', 'explicit',
                'Rom 8:25', 'Rom 8:25', 'Rom', 8, 25, 8, 25, 8025, 8025, 0,
                json.dumps({'rung': 'section', 'display': 'Romans 8', 'verified': False, 'status': 'unverified'}),
            ),
        )
        res = exact_index.query_scripture_refs(ldb, 'Rom 8:25')
        assert res['total_matches'] == 1
        assert res['books'][0]['matches'][0]['normalized_ref'] == 'Rom 8:25'
        assert any('older Scripture index' in w for w in res['warnings'])


def test_web_api_and_cli_json_parity_plus_agent_work_record_logging(tmp_path, monkeypatch):
    lib, by_title = _build_context_library(tmp_path / 'books_parity')
    romans_id = by_title['Synthetic Romans Study']
    p = cli.parser()

    # 1. Non-agent CLI parity vs HTTP GET /api/scripture/passage
    cli_json = cli.run(
        p.parse_args([
            '--root', str(lib.root),
            'scripture', 'passage', 'Rom 8:25',
            '--resolution-kind', 'all',
            '--json',
        ])
    )
    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://127.0.0.1:18765') as client:
        api_resp = client.get('/api/scripture/passage', params={'ref': 'Rom 8:25', 'resolution_kind': 'all'})
        assert api_resp.status_code == 200
        api_json = api_resp.json()
        assert api_json == cli_json

        # Invalid / verse-only query returns HTTP 400
        bad_resp = client.get('/api/scripture/passage', params={'ref': 'v. 25'})
        assert bad_resp.status_code == 400
        assert 'error' in bad_resp.json()

        # UI page metadata route returns ScripturePage
        ui_resp = client.get('/api/ui/scripture')
        assert ui_resp.status_code == 200
        assert ui_resp.json()['page'] == 'scripture'

    # Plain-text CLI formatting includes text_type groups, inferred provenance, and Bookshare Reader URL
    plain_text = scripture_cli.format_passage_text(cli_json)
    assert 'inferred from Rom 8:1' in plain_text
    assert 'Bookshare Reader: https://read.bookshare.org/?bookshareId=987654' in plain_text

    # 2. Agent CLI: work-record logging, local_only bounds (including inferred_from_heading), and policy refusals
    lib.set_ai_permission(romans_id, 'local_only', reason='Synthetic test license')
    lib.configure_agent_policy(local_only_max_excerpt_chars=100, local_only_max_blocks=1)

    proj = lib.create_project(title='Romans Seminar', work_record_enabled=True)
    proj_refused = lib.create_project(
        title='No Search Project',
        work_record_enabled=True,
        ai_policy_restrictions={'forbid_search': True},
    )

    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'codex')
    monkeypatch.setenv('LIBRARY_PROJECT', proj['id'])
    agent_res = cli.run(
        p.parse_args([
            '--root', str(lib.root),
            'scripture', 'passage', 'Rom 8:25',
            '--resolution-kind', 'inferred',
            '--json',
        ])
    )
    assert agent_res['bounded'] is True
    rom_agent_book = next(b for b in agent_res['books'] if b['work_id'] == romans_id)
    assert len(rom_agent_book['matches']) >= 2
    first_m, second_m = rom_agent_book['matches'][0], rom_agent_book['matches'][1]
    assert first_m['excerpt_exhausted'] is False
    assert (
        len(first_m['raw_text'])
        + len(first_m['section_title'])
        + len(first_m.get('inferred_from_heading') or '')
        <= 100
    )
    assert second_m['excerpt_exhausted'] is True
    assert second_m['raw_text'] == ''
    assert second_m['section_title'] == ''
    assert (second_m.get('inferred_from_heading') or '') == ''
    # text_type_groups must also reflect bounded matches (no prose leak!)
    assert rom_agent_book['text_type_groups'][0]['matches'][1]['raw_text'] == ''
    # Bookshare URL stays available even when prose is bounded, and never inside locator
    assert second_m['bookshare_reader_url']
    assert 'read.bookshare.org' not in json.dumps(second_m['locator'])

    # Work record logged allowed agent_search entry
    wr = lib.project_work_record(proj['id'])
    entries = wr['entries']
    assert any(
        e['entry_type'] == 'agent_search'
        and e['details'].get('cli_command') == 'scripture passage'
        and e['details'].get('resolution_kind') == 'inferred'
        for e in entries
    )

    # Scholarly citation for the matched passage never includes bookshare_reader_url
    cit = lib.cite(first_m['passage_id'])
    assert 'bookshare_reader_url' not in json.dumps(cit)
    assert 'read.bookshare.org' not in json.dumps(cit)

    # Restrictive project refuses and logs agent_policy_refusal
    with pytest.raises(PolicyRefusalError) as exc_info:
        cli.run(
            p.parse_args([
                '--root', str(lib.root),
                'scripture', 'passage', 'Rom 8:25',
                '--project', proj_refused['id'],
                '--agent-name', 'codex',
                '--json',
            ])
        )
    assert exc_info.value.refusal['rule'] == 'forbid_search'
    refused_wr = lib.project_work_record(proj_refused['id'])
    assert any(
        e['entry_type'] == 'agent_policy_refusal'
        and e['details'].get('cli_command') == 'scripture passage'
        for e in refused_wr['entries']
    )

    # Human --project invocation logs author_action when work record is enabled
    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)
    monkeypatch.delenv('LIBRARY_PROJECT', raising=False)
    cli.run(
        p.parse_args([
            '--root', str(lib.root),
            'scripture', 'passage', 'Rom 8:25',
            '--project', proj['id'],
            '--json',
        ])
    )
    wr_after_human = lib.project_work_record(proj['id'])
    assert any(
        e['entry_type'] == 'author_action'
        and e['details'].get('cli_command') == 'scripture passage'
        for e in wr_after_human['entries']
    )


def test_multi_unit_boundary_isolation_segment_text_types_and_stale_anchor_file(tmp_path):
    root = tmp_path / 'books'
    (root / '.catalog').mkdir(parents=True, exist_ok=True)

    # 1. Multi-unit anthology where matching subheading text across distinct reading units
    #    must never carry a context anchor across unit boundaries.
    anthology_epub = _synthetic_epub(
        root / 'AnthologyVolume' / 'anthology.epub',
        {
            'essay1.xhtml': (
                '<h1>Essay One: Romans 8</h1>'
                '<h2>Conclusion</h2>'
                '<p>In v. 25 we wait in hope.</p>'
            ),
            'essay2.xhtml': (
                '<h1>Essay Two: Civic Ethics</h1>'
                '<h2>Conclusion</h2>'
                '<p>In v. 25 of civic life, patience endures.</p>'
            ),
        },
        ['essay1.xhtml', 'essay2.xhtml'],
        title='Pauline Essays Collection',
        author='Dr. Ed Itor',
    )

    # 2. Multi-block commentary monograph + multi-file TXT source for stale anchor test
    seg_epub = _synthetic_epub(
        root / 'SegmentStudy' / 'segment-study.epub',
        {
            'unit.xhtml': (
                '<h1 id="sh1">Romans 8</h1>'
                '<p id="sp1">Opening remarks on patience.</p>'
                '<p id="sp2">As Paul writes in v. 25, we wait eagerly.</p>'
                '<p id="sp3">Closing reflection on hope.</p>'
            ),
        },
        ['unit.xhtml'],
        title='Romans Exegesis',
        author='Prof. C. Author',
    )

    anchor_epub = _synthetic_epub(
        root / 'SplitNotes' / '01-intro.epub',
        {'intro.xhtml': '<h1>Chapter 1: Romans 8</h1><p>Paul begins in Rom 8:1.</p>'},
        ['intro.xhtml'],
        title='Split Notes',
        author='Prof. D. Split',
    )
    body_epub = _synthetic_epub(
        root / 'SplitNotes' / '02-body.epub',
        {'body.xhtml': '<p>And in v. 25 he emphasizes waiting.</p>'},
        ['body.xhtml'],
        title='Split Notes',
        author='Prof. D. Split',
    )

    (root / '.catalog' / 'library.json').write_text(
        json.dumps({
            'books': [
                {
                    'title': 'Pauline Essays Collection',
                    'author': 'Dr. Ed Itor',
                    'contributors': [{'name': 'Dr. Ed Itor', 'role': 'editor'}],
                    'folder': str(anthology_epub.parent),
                    'files': [{'path': str(anthology_epub), 'name': anthology_epub.name, 'format': 'epub'}],
                },
                {
                    'title': 'Romans Exegesis',
                    'author': 'Prof. C. Author',
                    'contributors': [{'name': 'Prof. C. Author', 'role': 'author'}],
                    'folder': str(seg_epub.parent),
                    'files': [{'path': str(seg_epub), 'name': seg_epub.name, 'format': 'epub'}],
                },
                {
                    'title': 'Split Notes',
                    'author': 'Prof. D. Split',
                    'contributors': [{'name': 'Prof. D. Split', 'role': 'author'}],
                    'folder': str(anchor_epub.parent),
                    'files': [
                        {'path': str(anchor_epub), 'name': anchor_epub.name, 'format': 'epub'},
                        {'path': str(body_epub), 'name': body_epub.name, 'format': 'epub'},
                    ],
                },
            ]
        }),
        encoding='utf-8',
    )
    lib = Library(root)
    lib.sync(semantic=False)
    by_title = {b['title']: b['id'] for b in lib.books()}

    # Anthology boundary check: only Essay One resolves v. 25 -> Rom 8:25
    anth_res = lib.scripture_passage('Rom 8:25', work_id=by_title['Pauline Essays Collection'])
    assert anth_res['total_matches'] == 2  # heading "Romans 8" + Essay One p "v. 25"
    assert not any('civic life' in m['raw_text'] for m in anth_res['books'][0]['matches'])

    # Interior block in passage segment gets segment's text_type
    seg_id = by_title['Romans Exegesis']
    with lib._db() as db:
        shard = db.shard_for_work(seg_id)
        seg_passage = shard.execute(
            'SELECT id, first_ordinal, last_ordinal FROM passages WHERE work_id=? LIMIT 1',
            (seg_id,),
        ).fetchone()
        assert seg_passage is not None
        p_id, p_first, p_last = seg_passage
        blk_ids = [
            r[0]
            for r in shard.execute(
                'SELECT id FROM blocks WHERE work_id=? AND ordinal BETWEEN ? AND ? ORDER BY ordinal',
                (seg_id, p_first, p_last),
            ).fetchall()
        ]
    assert len(blk_ids) >= 3
    lib.annotate(
        p_id,
        {
            'field': 'segments',
            'origin': 'codex',
            'status': 'provisional',
            'evidence': 'Auto-segmented span',
            'value': [
                {
                    'first_block_id': blk_ids[0],
                    'last_block_id': blk_ids[-1],
                    'text_type': 'commentary',
                    'attribution': 'Prof. C. Author',
                    'bibliography': {'type': 'chapter'},
                }
            ],
        },
    )
    seg_res = lib.scripture_passage('Rom 8:25', work_id=seg_id, text_type='commentary')
    assert seg_res['inferred_matches'] == 1
    assert seg_res['books'][0]['matches'][0]['text_type'] == 'commentary'

    # User override on text_type wins via segment_conflict over automatic segments
    lib.annotate(
        p_id,
        {
            'field': 'text_type',
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Reader confirmed quotation',
            'value': 'quotation',
        },
    )
    conflict_res = lib.scripture_passage('Rom 8:25', work_id=seg_id)
    assert all(m['text_type'] == 'quotation' for m in conflict_res['books'][0]['matches'])

    # Split-file stale anchor detection: when anchor file changes without sync, inferred match
    # depending on it is skipped as stale and surfaces a warning.
    split_id = by_title['Split Notes']
    before_stale = lib.scripture_passage('Rom 8:25', work_id=split_id)
    assert before_stale['total_matches'] >= 1
    assert before_stale['warnings'] == []

    _synthetic_epub(
        anchor_epub,
        {'intro.xhtml': '<h1>Chapter 1: Acts 2</h1><p>Luke begins in Acts 2:1.</p>'},
        ['intro.xhtml'],
        title='Split Notes',
        author='Prof. D. Split',
    )
    after_stale = lib.scripture_passage('Rom 8:25', work_id=split_id)
    assert after_stale['inferred_matches'] == 0
    assert any('changed or disappeared since the last sync' in w for w in after_stale['warnings'])


def test_transitive_chained_anchor_staleness_and_ambiguous_heading_index(tmp_path):
    root = tmp_path / 'books_chain'
    (root / '.catalog').mkdir(parents=True, exist_ok=True)

    # 3-file book sharing one reading unit:
    # File A: heading "Romans" (no chapter)
    # File B: paragraph "ch. 8" (inferred from File A, becomes chapter anchor)
    # File C: paragraph "v. 25" (inferred from File B, transitively dependent on File A)
    file_a = _synthetic_epub(
        root / 'ChainedStudy' / '01-heading.epub',
        {'a.xhtml': '<h1>Chapter 1: Study on Romans</h1>'},
        ['a.xhtml'],
        title='Chained Romans Notes',
        author='Dr. Chain',
    )
    file_b = _synthetic_epub(
        root / 'ChainedStudy' / '02-chapter.epub',
        {'b.xhtml': '<p id="pb">In ch. 8 Paul turns to life in the Spirit.</p>'},
        ['b.xhtml'],
        title='Chained Romans Notes',
        author='Dr. Chain',
    )
    file_c = _synthetic_epub(
        root / 'ChainedStudy' / '03-verse.epub',
        {'c.xhtml': '<p id="pc">Notice v. 25 on patient hope.</p>'},
        ['c.xhtml'],
        title='Chained Romans Notes',
        author='Dr. Chain',
    )

    # Separate book testing ambiguous heading inside an index build:
    # <h1>Romans 8</h1> -> <h2>Romans 8, 12</h2> -> <p>In v. 12...</p> must not infer Rom 12:12 or Rom 8:12.
    ambig_epub = _synthetic_epub(
        root / 'AmbiguousHeadings' / 'ambig.epub',
        {
            'h.xhtml': (
                '<h1>Romans 8</h1>'
                '<h2>Romans 8, 12</h2>'
                '<p>In v. 12 we are debtors.</p>'
                '<h2>Romans 8:1, 4</h2>'
                '<p>And v. 12 again stands firm.</p>'
            ),
        },
        ['h.xhtml'],
        title='Heading Scope Study',
        author='Dr. Scope',
    )

    (root / '.catalog' / 'library.json').write_text(
        json.dumps({
            'books': [
                {
                    'title': 'Chained Romans Notes',
                    'author': 'Dr. Chain',
                    'contributors': [{'name': 'Dr. Chain', 'role': 'author'}],
                    'folder': str(file_a.parent),
                    'files': [
                        {'path': str(file_a), 'name': file_a.name, 'format': 'epub'},
                        {'path': str(file_b), 'name': file_b.name, 'format': 'epub'},
                        {'path': str(file_c), 'name': file_c.name, 'format': 'epub'},
                    ],
                },
                {
                    'title': 'Heading Scope Study',
                    'author': 'Dr. Scope',
                    'contributors': [{'name': 'Dr. Scope', 'role': 'author'}],
                    'folder': str(ambig_epub.parent),
                    'files': [{'path': str(ambig_epub), 'name': ambig_epub.name, 'format': 'epub'}],
                },
            ]
        }),
        encoding='utf-8',
    )
    lib = Library(root)
    lib.sync(semantic=False)
    by_title = {b['title']: b['id'] for b in lib.books()}

    chain_id = by_title['Chained Romans Notes']
    ambig_id = by_title['Heading Scope Study']

    # Confirm ambiguous heading <h2>Romans 8, 12</h2> suppresses v. 12 while <h2>Romans 8:1, 4</h2> enables it
    ambig_res_12 = lib.scripture_passage('Rom 12:12', work_id=ambig_id, resolution_kind='inferred')
    assert ambig_res_12['total_matches'] == 0
    ambig_res_8 = lib.scripture_passage('Rom 8:12', work_id=ambig_id, resolution_kind='inferred')
    assert ambig_res_8['total_matches'] == 1
    assert ambig_res_8['books'][0]['matches'][0]['inferred_from_heading'] == 'Romans 8:1, 4'

    # Before mutation: File B's ch. 8 (Rom 8) and File C's v. 25 (Rom 8:25) both resolve
    before_chain = lib.scripture_passage('Rom 8:25', work_id=chain_id, resolution_kind='inferred')
    assert before_chain['total_matches'] == 2
    assert before_chain['warnings'] == []
    chain_matches = before_chain['books'][0]['matches']
    assert [(m['normalized_ref'], m['inferred_from_ref']) for m in chain_matches] == [
        ('Rom 8', 'Rom'),
        ('Rom 8:25', 'Rom 8'),
    ]

    # Modify File A without syncing -> File C's inferred Rom 8:25 MUST be skipped as stale with warning
    _synthetic_epub(
        file_a,
        {'a.xhtml': '<h1>Chapter 1: Study on Galatians</h1>'},
        ['a.xhtml'],
        title='Chained Romans Notes',
        author='Dr. Chain',
    )
    after_mod = lib.scripture_passage('Rom 8:25', work_id=chain_id, resolution_kind='inferred')
    assert after_mod['total_matches'] == 0
    assert any('changed or disappeared since the last sync' in w for w in after_mod['warnings'])

    # Deleting File A completely also keeps File C's stale transitive match hidden with warning
    file_a.unlink()
    after_unlink = lib.scripture_passage('Rom 8:25', work_id=chain_id, resolution_kind='inferred')
    assert after_unlink['total_matches'] == 0
    assert any('changed or disappeared since the last sync' in w for w in after_unlink['warnings'])
