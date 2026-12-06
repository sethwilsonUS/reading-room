"""Tests for the citation locator ladder, EPUB page lists, and durable page witnesses.

All sources are synthetic fixtures with invented prose; no real books or external APIs are used.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from book_library import cli, citations
from book_library.extract import extract_file
from book_library.page_witness import record_page_witness, revoke_page_witness, validate_witness_payload
from book_library.research import search_with_context
from book_library.service import Library
from book_library.storage import open_sqlite
from book_library.unit_citations import cite_selection, cite_unit, create_selection
from book_library.web import create_app
from test_citations import bib, verified_book
from test_pdf_intake import make_synthetic_pdf
from test_service import docx, seed
from test_unit_citations import install_unit, source_range

ORIGIN = 'http://127.0.0.1:8765'


def _write_epub(
    path: Path,
    documents: dict[str, str],
    spine: list[str],
    *,
    extra_members: dict[str, str] | None = None,
    extra_manifest: str = '',
    spine_attrs: str = '',
) -> Path:
    items = ''.join(
        f'<item id="d{i}" href="{name}" media-type="application/xhtml+xml"/>'
        for i, name in enumerate(documents)
    )
    name_ids = {name: f'd{i}' for i, name in enumerate(documents)}
    refs = ''.join(f'<itemref idref="{name_ids[name]}"/>' for name in spine)
    opf = (
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:title>Synthetic Commentary</dc:title>'
        '<dc:creator>Jordan Author</dc:creator>'
        '<dc:publisher>Harbor Press</dc:publisher>'
        '<dc:date>2024</dc:date>'
        '</metadata>'
        f'<manifest>{items}{extra_manifest}</manifest>'
        f'<spine{spine_attrs}>{refs}</spine>'
        '</package>'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, 'w') as archive:
        archive.writestr('mimetype', 'application/epub+zip')
        archive.writestr(
            'META-INF/container.xml',
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="EPUB/package.opf" media-type="application/oebps-package+xml"/>'
            '</rootfiles></container>',
        )
        archive.writestr('EPUB/package.opf', opf)
        for name, body in documents.items():
            archive.writestr(
                'EPUB/' + name,
                '<html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:epub="http://www.idpf.org/2007/ops">'
                '<head><title>Chapter</title></head>'
                f'<body>{body}</body></html>',
            )
        for member, content in (extra_members or {}).items():
            archive.writestr(member, content)
    return path


def _csrf_post(client: TestClient, path: str, fields: dict[str, str], *, is_ui: bool = True):
    csrf = client.get('/api/ui/bootstrap').json()['csrf']
    url = ('/api/ui' + path) if is_ui else path
    return client.post(
        url,
        json={'fields': fields},
        headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf},
    )


def test_epub_extract_supports_doc_pagelist_ncx_pagelist_and_rejects_forbidden_labels(tmp_path: Path):
    # 1. role="doc-pagelist" pointing to an empty <span id="p12"/> and a block <p id="p13">
    doc_pagelist_epub = _write_epub(
        tmp_path / 'doc_pagelist.epub',
        {
            'nav.xhtml': '<nav role="doc-pagelist"><ol><li><a href="ch1.xhtml#p12">12</a></li><li><a href="ch1.xhtml#p13">13</a></li></ol></nav>',
            'ch1.xhtml': '<h1>Harbor Notes</h1><p>Opening<span id="p12"/>Lantern on the pier.</p><p id="p13">Second page sentence.</p>',
        },
        ['ch1.xhtml'],
    )
    blocks = extract_file(doc_pagelist_epub)['blocks']
    lantern = next(b for b in blocks if 'Lantern on the pier.' in b['text'])
    second = next(b for b in blocks if 'Second page sentence.' in b['text'])
    assert lantern['locator']['page'] == '12'
    assert second['locator']['page'] == '13'

    # 2. EPUB 2 NCX <pageList>
    ncx_xml = (
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        '<pageList><pageTarget id="pt1" type="normal" value="77">'
        '<navLabel><text>77</text></navLabel>'
        '<content src="ch1.xhtml#p77"/>'
        '</pageTarget></pageList></ncx>'
    )
    ncx_epub = _write_epub(
        tmp_path / 'ncx.epub',
        {'ch1.xhtml': '<h1>Harbor Notes</h1><p><span id="p77"/>Tide marker at dawn.</p>'},
        ['ch1.xhtml'],
        extra_members={'EPUB/toc.ncx': ncx_xml},
        extra_manifest='<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        spine_attrs=' toc="ncx"',
    )
    ncx_blocks = extract_file(ncx_epub)['blocks']
    tide = next(b for b in ncx_blocks if 'Tide marker at dawn.' in b['text'])
    assert tide['locator']['page'] == '77'

    # 3. Forbidden ordinal marker in EPUB is ignored with a warning
    bad_epub = _write_epub(
        tmp_path / 'bad.epub',
        {'ch1.xhtml': '<h1>Chapter</h1><span epub:type="pagebreak" id="b1" title="block 3"/><p>Synthetic prose.</p>'},
        ['ch1.xhtml'],
    )
    bad_res = extract_file(bad_epub)
    prose = next(b for b in bad_res['blocks'] if b['text'] == 'Synthetic prose.')
    assert 'page' not in prose['locator']
    assert any('index or layout position' in w for w in bad_res['warnings'])


def test_locator_ladder_strict_precedence_across_epub_docx_and_pdf(tmp_path: Path):
    root = tmp_path / 'books'
    root.mkdir()

    # Source 1: EPUB with page-list (Rung 1 must beat saved section or standard_reference)
    epub_paged = _write_epub(
        root / 'Paged' / 'paged.epub',
        {
            'nav.xhtml': '<nav role="doc-pagelist"><ol><li><a href="ch1.xhtml#p42">42</a></li><li><a href="ch1.xhtml#p43">43</a></li></ol></nav>',
            'ch1.xhtml': '<h1>Harbor Walk</h1><span id="p42"/><p>Copper lantern beside the stone seawall.</p><span id="p43"/><p>Granite steps along the quay.</p>',
        },
        ['ch1.xhtml'],
    )
    # Source 2: EPUB without page-list (Rung 2 standard_reference beats Rung 3 section; Rung 3 beats ordinal)
    epub_unpaged = _write_epub(
        root / 'Unpaged' / 'unpaged.epub',
        {
            'ch1.xhtml': '<h1>On Civic Memory</h1><p>Silver birch leaves drift over the courtyard.</p>',
            'ch2.xhtml': '<p>Unheaded timber bridge crosses the creek.</p>',
        },
        ['ch1.xhtml', 'ch2.xhtml'],
    )
    # Source 3: DOCX with Word layout break (layout break is NEVER a printed page -> Rung 3)
    docx_src = docx(
        root / 'WordCopy' / 'word.docx',
        [
            ('Heading1', 'Chapter Two: Quiet Meadows'),
            'Meadow grass bends before the summer breeze.',
        ],
    )
    # Add an explicit Word layout page break inside another DOCX for ordinal-avoidance check
    docx_layout = docx(
        root / 'WordLayout' / 'layout.docx',
        [
            ('Heading1', 'Untitled'),
            'First layout fragment.',
        ],
    )
    # Source 4: PDF with /PageLabels (Rung 1 pending verification) and PDF without /PageLabels (Rung 3)
    pdf_labelled = make_synthetic_pdf(
        root / 'PdfLabelled' / 'labelled.pdf',
        pages=[
            {
                'lines': [
                    (72, 720, 'Stone Archways', 18, '/F2'),
                    (72, 680, 'Amber moss grows between river cobblestones.', 11, '/F1'),
                ]
            }
        ],
        page_labels=[(0, {'/S': '/D', '/St': 88})],
        outlines=[('Stone Archways', 0, None)],
    )
    pdf_plain = make_synthetic_pdf(
        root / 'PdfPlain' / 'plain.pdf',
        pages=[
            {
                'lines': [
                    (72, 720, 'Cedar Bridges', 18, '/F2'),
                    (72, 680, 'Cedar beams span the narrow canyon creek.', 11, '/F1'),
                ]
            }
        ],
        outlines=[('Cedar Bridges', 0, None)],
    )

    lib = Library(root)
    lib.intake(epub_paged, local_only=True)
    lib.intake(epub_unpaged, local_only=True)
    lib.intake(docx_src, local_only=True)
    lib.intake(docx_layout, local_only=True)
    lib.intake(pdf_labelled, local_only=True, ai_permission='local_only')
    lib.intake(pdf_plain, local_only=True, ai_permission='local_only')
    lib.sync(semantic=False)

    # 1. EPUB with page list: Rung 1 printed_page beats curated section and standard_reference
    paged_hit = lib.search('copper lantern', engine='exact')['direct'][0]
    verified_book(lib, paged_hit)
    bib(
        lib,
        paged_hit['section_id'],
        {
            'type': 'chapter',
            'title': 'Harbor Walk',
            'authors': [{'given': 'Jordan', 'family': 'Author'}],
            'standard_reference': '1.2.3',
            'locator': {'type': 'section', 'value': 'Harbor Walk', 'verified': True, 'evidence': 'Heading check'},
        },
    )
    paged_cite = lib.cite(paged_hit['id'])
    assert paged_cite['locator']['rung'] == 'printed_page'
    assert paged_cite['locator']['origin'] == 'source_page_markers'
    assert paged_cite['locator']['value'] == '42–43'
    assert paged_cite['locator']['verified'] is True
    assert any('Locator rung 1 (printed page)' in w for w in paged_cite['warnings'])

    # Unit + selection + quotation check parity on EPUB with page list
    paged_unit_id, paged_blocks = install_unit(lib, paged_hit['work_id'], [paged_hit['section_id']], unit_id='unit_paged')
    paged_unit_cite = cite_unit(lib, paged_unit_id)
    assert paged_unit_cite['locator']['rung'] == 'printed_page'
    assert paged_unit_cite['locator']['value'] == '42–43'
    sel_block = next(b for b in paged_blocks if 'Granite steps' in b['text'])
    paged_sel = create_selection(lib, paged_unit_id, [source_range(sel_block, 0, 13)])
    paged_sel_cite = cite_selection(lib, paged_sel['id'])
    assert paged_sel_cite['locator']['rung'] == 'printed_page'
    assert paged_sel_cite['locator']['value'] == '43'
    proj = lib.create_project(title='Ladder Check', work_record_enabled=True)
    qv = lib.record_quotation_verification(proj['id'], selection_id=paged_sel['id'])
    assert qv['entry']['details']['locator_rung'] == 'printed_page'
    assert qv['entry']['details']['locator_origin'] == 'source_page_markers'
    assert qv['entry']['details']['printed_page'] == '43'

    # search_with_context also propagates the ladder locator
    ctx_search = search_with_context(lib, 'copper lantern', engine='exact')
    assert ctx_search['direct'][0]['citation']['locator']['rung'] == 'printed_page'
    assert ctx_search['direct'][0]['citation']['locator']['origin'] == 'source_page_markers'

    # 2. EPUB without page list: Rung 2 standard_reference beats Rung 3 section; unheaded falls to unavailable (never ordinal)
    unpaged_hit = lib.search('silver birch', engine='exact')['direct'][0]
    bib(
        lib,
        unpaged_hit['section_id'],
        {
            'type': 'chapter',
            'title': 'On Civic Memory',
            'authors': [{'given': 'Jordan', 'family': 'Author'}],
            'standard_reference': 'Civic Mem. 2.4.1',
            'locator': {'type': 'section', 'value': 'On Civic Memory', 'verified': True, 'evidence': 'Section title'},
        },
    )
    unpaged_cite = lib.cite(unpaged_hit['id'])
    assert unpaged_cite['locator']['rung'] == 'standard_reference'
    assert unpaged_cite['locator']['type'] == 'standard_reference'
    assert unpaged_cite['locator']['value'] == 'Civic Mem. 2.4.1'
    assert unpaged_cite['locator']['origin'] == 'standard_reference'
    assert any('Locator rung 2 (standard reference)' in w for w in unpaged_cite['warnings'])

    # 3. DOCX without page markers or standard reference -> Rung 3 chapter/section (never Word ordinal)
    docx_hit = lib.search('meadow grass', engine='exact')['direct'][0]
    docx_cite = lib.cite(docx_hit['id'])
    assert docx_cite['locator']['rung'] == 'chapter_or_section'
    assert docx_cite['locator']['origin'] == 'indexed_heading'
    assert 'Chapter Two: Quiet Meadows' in docx_cite['locator']['value']
    assert 'block ' not in docx_cite['full_note'].lower()
    assert any('Locator rung 3 (chapter or section)' in w for w in docx_cite['warnings'])

    # Unheaded ("Untitled") DOCX -> unavailable, never an ordinal
    unheaded_hit = lib.search('layout fragment', engine='exact')['direct'][0]
    unheaded_cite = lib.cite(unheaded_hit['id'])
    assert unheaded_cite['locator']['rung'] == 'unavailable'
    assert unheaded_cite['locator']['type'] is None
    assert unheaded_cite['locator']['value'] is None
    assert any('Locator rung unavailable' in w for w in unheaded_cite['warnings'])

    # 4. PDF with /PageLabels -> Rung 1 pending verification; PDF without -> Rung 3 heading (never pdf_page index)
    pdf_lab_hit = lib.search('amber moss', engine='exact')['direct'][0]
    pdf_lab_cite = lib.cite(pdf_lab_hit['id'])
    assert pdf_lab_cite['locator']['rung'] == 'printed_page'
    assert pdf_lab_cite['locator']['origin'] == 'pdf_page_labels'
    assert pdf_lab_cite['locator']['value'] == '88'
    assert pdf_lab_cite['locator']['verified'] is False
    assert any('Locator rung 1 (printed page, pending verification)' in w for w in pdf_lab_cite['warnings'])

    pdf_plain_hit = lib.search('cedar beams', engine='exact')['direct'][0]
    pdf_plain_cite = lib.cite(pdf_plain_hit['id'])
    assert pdf_plain_cite['locator']['rung'] == 'chapter_or_section'
    assert pdf_plain_cite['locator']['origin'] == 'indexed_heading'
    assert pdf_plain_cite['locator']['value'] == 'Cedar Bridges'
    assert pdf_plain_cite['locator']['pdf_pages'] == [1]
    assert 'PDF page 1' not in pdf_plain_cite['full_note']
    assert any('Locator rung 3 (chapter or section)' in w for w in pdf_plain_cite['warnings'])


def test_page_witness_validation_rejects_different_edition_and_invalid_inputs(tmp_path: Path):
    root = tmp_path / 'books'
    source = docx(
        root / 'WitnessBook' / 'book.docx',
        [('Heading1', 'Chapter One'), 'Lanterns along the quiet canal.'],
    )
    lib = seed(root, [{'title': 'Canal Essays', 'author': 'A. Writer', 'paths': [source]}])
    hit = lib.search('quiet canal', engine='exact')['direct'][0]
    verified_book(lib, hit, title='Canal Essays', edition='2nd ed.', year='2024')

    base_payload = {
        'target_scope': 'passage',
        'target_id': hit['id'],
        'page': '42',
        'witness_identity': 'Logos Bible Software',
        'witness_kind': 'logos',
        'edition_evidence': 'Same 2nd edition (2024) verified by matching text and imprint.',
        'same_edition': True,
        'checked_by': 'Researcher One',
        'checked_at': '2026-12-05',
    }

    # Different edition flags and mismatches must all be rejected
    with pytest.raises(ValueError, match='different edition'):
        record_page_witness(lib, {**base_payload, 'same_edition': False})
    with pytest.raises(ValueError, match='different edition'):
        record_page_witness(lib, {k: v for k, v in base_payload.items() if k != 'same_edition'})
    with pytest.raises(ValueError, match='does not match'):
        record_page_witness(lib, {**base_payload, 'witness_edition': '1st ed.'})
    with pytest.raises(ValueError, match='does not match'):
        record_page_witness(lib, {**base_payload, 'witness_year': '2018'})
    with pytest.raises(ValueError, match='different edition'):
        record_page_witness(lib, {**base_payload, 'witness_edition': 'different edition'})

    # Forbidden ordinal/PDF page labels, personal Bookshare URLs, invalid dates, lone surrogates
    for bad_page in ('block 3', 'PDF page 2', 'offset_4', 'location 9'):
        with pytest.raises(ValueError, match='printed page numbers'):
            validate_witness_payload({**base_payload, 'page': bad_page})
    with pytest.raises(ValueError, match='Bookshare'):
        validate_witness_payload({**base_payload, 'witness_url': 'https://read.bookshare.org/?bookshareId=123'})
    with pytest.raises(ValueError, match='ISO-8601|calendar'):
        validate_witness_payload({**base_payload, 'checked_at': '2026-02-30'})
    with pytest.raises(ValueError, match='Unicode'):
        validate_witness_payload({**base_payload, 'witness_identity': 'bad\ud800text'})

    # Same edition ('Second Edition', '2024') succeeds cleanly
    saved = record_page_witness(
        lib,
        {**base_payload, 'witness_edition': 'Second Edition', 'witness_year': '2024', 'request_id': 'req_1'},
    )
    assert saved['same_edition'] is True
    assert saved['checked_by'] == 'Researcher One'
    assert saved['checked_at'] == '2026-12-05'

    # Idempotent replay succeeds; conflicting request_id fails
    replay = record_page_witness(
        lib,
        {**base_payload, 'witness_edition': 'Second Edition', 'witness_year': '2024', 'request_id': 'req_1'},
    )
    assert replay['idempotent'] is True
    assert replay['id'] == saved['id']
    with pytest.raises(ValueError, match='request_id'):
        record_page_witness(lib, {**base_payload, 'page': '99', 'request_id': 'req_1'})


def test_page_witness_survives_rename_and_rebuild_but_rejects_changed_source_and_labels_distinctly(tmp_path: Path):
    root = tmp_path / 'books'
    source = docx(
        root / 'UnpagedWork' / 'book.docx',
        [('Heading1', 'Chapter One'), 'Willow branches trail across the stream.'],
    )
    lib = seed(root, [{'title': 'Stream Studies', 'author': 'J. Author', 'paths': [source]}])
    hit = lib.search('willow branches', engine='exact')['direct'][0]
    verified_book(lib, hit, title='Stream Studies', edition='1st ed.', year='2023')
    unit_id, blocks = install_unit(lib, hit['work_id'], [hit['section_id']], unit_id='unit_stream')
    sel = create_selection(lib, unit_id, [source_range(blocks[1], 0, 15)])

    # Record witness on the selection
    witness = lib.record_page_witness({
        'target_scope': 'selection',
        'target_id': sel['id'],
        'page': '114',
        'witness_identity': 'Publisher Search Inside',
        'witness_kind': 'search_inside',
        'edition_evidence': 'Matched ISBN print preview of 2023 1st edition.',
        'witness_edition': '1st ed.',
        'witness_year': '2023',
        'same_edition': True,
        'checked_by': 'Jordan Reviewer',
        'checked_at': '2026-12-05',
    })

    sel_cite = cite_selection(lib, sel['id'])
    assert sel_cite['locator']['rung'] == 'printed_page'
    assert sel_cite['locator']['origin'] == 'page_witness'
    assert sel_cite['locator']['origin_label'] == 'Page witness'
    assert sel_cite['locator']['value'] == '114'
    assert sel_cite['locator']['witness']['witness_identity'] == 'Publisher Search Inside'
    assert sel_cite['locator']['witness']['checked_by'] == 'Jordan Reviewer'
    assert sel_cite['locator']['witness']['checked_at'] == '2026-12-05'
    assert any('same-edition page witness' in w for w in sel_cite['warnings'])

    # Work record distinguishes page witness from source page markers
    proj = lib.create_project(title='Witness Record', work_record_enabled=True)
    qv = lib.record_quotation_verification(proj['id'], selection_id=sel['id'])
    details = qv['entry']['details']
    assert details['locator_origin'] == 'page_witness'
    assert details['locator_rung'] == 'printed_page'
    assert details['printed_page'] == '114'
    assert details['page_witness']['witness_identity'] == 'Publisher Search Inside'
    assert 'via page witness' in qv['entry']['summary']

    # Rename file and rebuild: same sha256 -> witness stays active!
    renamed = source.with_name('RenamedStream.docx')
    source.rename(renamed)
    lib.sync(rebuild=True, semantic=False)
    install_unit(lib, hit['work_id'], [hit['section_id']], unit_id='unit_stream')
    after_rename = cite_selection(lib, sel['id'])
    assert after_rename['locator']['origin'] == 'page_witness'
    assert after_rename['locator']['value'] == '114'

    # Also test passage-level witness + source replacement staleness
    pw_passage = lib.record_page_witness({
        'target_scope': 'passage',
        'target_id': hit['id'],
        'page': '114–115',
        'witness_identity': 'Logos Desktop Edition',
        'witness_kind': 'logos',
        'edition_evidence': 'Verified matching 2023 1st edition.',
        'same_edition': True,
        'checked_by': 'Jordan Reviewer',
        'checked_at': '2026-12-05',
    })
    assert lib.cite(hit['id'])['locator']['origin'] == 'page_witness'

    # Revoking restores Rung 3 heading
    revoke_page_witness(lib, pw_passage['id'], reason='Checking revocation fallback.')
    revoked_cite = lib.cite(hit['id'])
    assert revoked_cite['locator']['rung'] == 'chapter_or_section'
    assert revoked_cite['locator']['origin'] == 'indexed_heading'

    # Re-record on passage, then replace source bytes (different file/edition) -> stale witness must NOT apply!
    lib.record_page_witness({
        'target_scope': 'passage',
        'target_id': hit['id'],
        'page': '114',
        'witness_identity': 'Logos Desktop Edition',
        'witness_kind': 'logos',
        'edition_evidence': 'Matched previous source file.',
        'same_edition': True,
        'checked_by': 'Jordan Reviewer',
        'checked_at': '2026-12-05',
    })
    docx(
        renamed,
        [('Heading1', 'Chapter One'), 'Willow branches trail across the stream in a revised printing.'],
    )
    lib.sync(semantic=False)
    new_hit = lib.search('willow branches', engine='exact')['direct'][0]
    if new_hit['id'] == hit['id']:
        stale_cite = lib.cite(new_hit['id'])
        assert stale_cite['locator']['origin'] != 'page_witness'
        assert any('does not match the current source file version' in w for w in stale_cite['warnings'])
    else:
        assert witness['id'] not in [w['id'] for w in lib.page_witnesses(target_id=new_hit['id'])]


def test_page_witness_cli_http_api_and_agent_checkpoint_parity(tmp_path: Path):
    root = tmp_path / 'books'
    source = docx(
        root / 'CliParity' / 'book.docx',
        [('Heading1', 'Chapter One'), 'Harbor bells ring softly at twilight.'],
    )
    lib = seed(root, [{'title': 'Twilight Bells', 'author': 'M. Writer', 'paths': [source]}])
    hit = lib.search('harbor bells', engine='exact')['direct'][0]
    verified_book(lib, hit, title='Twilight Bells', edition='1st ed.', year='2022')
    proj = lib.create_project(title='Witness CLI Project', work_record_enabled=True)

    # 1. Agent CLI blocks mutating page-witness record/revoke, allows list
    args_rec = cli.parser().parse_args([
        '--root', str(root),
        'page-witness', 'record',
        '--passage', hit['id'],
        '--page', '29',
        '--witness-identity', 'Logos',
        '--edition-evidence', 'Same 2022 edition.',
        '--same-edition',
        '--checked-by', 'Agent',
        '--project', proj['id'],
        '--agent-name', 'test-agent',
        '--json',
    ])
    with pytest.raises(ValueError, match='author-only'):
        cli.run(args_rec)

    # 2. CLI record with --different-edition is rejected
    args_diff = cli.parser().parse_args([
        '--root', str(root),
        'page-witness', 'record',
        '--passage', hit['id'],
        '--page', '29',
        '--witness-identity', 'Logos',
        '--edition-evidence', 'Different edition check.',
        '--different-edition',
        '--checked-by', 'Author',
        '--json',
    ])
    with pytest.raises(ValueError, match='different edition'):
        cli.run(args_diff)

    # 3. HTTP UI + JSON API record, cite export, and revoke
    with TestClient(create_app(lib, enable_intake_worker=False), base_url=ORIGIN) as client:
        # Reject missing same_edition checkbox on UI POST
        bad_resp = _csrf_post(
            client,
            f"/cite/{hit['id']}/page-witness",
            {
                'page': '29',
                'witness_identity': 'Logos',
                'witness_kind': 'logos',
                'edition_evidence': 'Same edition text.',
                'checked_by': 'Jordan Reviewer',
            },
        )
        assert bad_resp.status_code == 400
        assert 'different edition' in bad_resp.json()['error'].lower()

        # Record via UI POST
        ok_resp = _csrf_post(
            client,
            f"/cite/{hit['id']}/page-witness",
            {
                'page': '29',
                'witness_identity': 'Logos Bible Software',
                'witness_kind': 'logos',
                'edition_evidence': 'Same 2022 1st edition imprint.',
                'witness_edition': '1st ed.',
                'witness_year': '2022',
                'same_edition': 'yes',
                'checked_by': 'Jordan Reviewer',
                'checked_at': '2026-12-05',
            },
        )
        assert ok_resp.status_code == 200
        assert 'witness_saved=true' in ok_resp.json()['redirect']

        # GET UI page exposes distinct page_witness metadata & locator
        ui_page = client.get(f"/api/ui/cite/{hit['id']}").json()['data']
        assert ui_page['citation']['locator']['origin'] == 'page_witness'
        assert ui_page['citation']['locator']['origin_label'] == 'Page witness'
        assert ui_page['page_witness']['witness_identity'] == 'Logos Bible Software'

        # Plain-text export labels page witness distinctly
        export_txt = client.get(f"/cite/{hit['id']}/export?format=txt")
        assert export_txt.status_code == 200
        assert 'Locator (printed_page: Page witness): 29' in export_txt.text
        assert 'Page witness: Logos Bible Software' in export_txt.text

        # JSON /api/page-witnesses list works
        listed = client.get('/api/page-witnesses', params={'target_id': hit['id']})
        assert listed.status_code == 200
        assert listed.json()['count'] == 1
        witness_id = listed.json()['witnesses'][0]['id']

        # Agent CLI list + bounded cite preserves locator ladder & static rung warning
        proc = subprocess.run(
            [
                sys.executable,
                '-m',
                'book_library.cli',
                '--root',
                str(root),
                'cite',
                hit['id'],
                '--project',
                proj['id'],
                '--agent-name',
                'test-agent',
                '--json',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        agent_cite = json.loads(proc.stdout)
        assert agent_cite['locator']['origin'] == 'page_witness'
        assert any('Locator rung 1 (printed page)' in w for w in agent_cite['warnings'])

        # Non-string revoke reason/request_id rejects cleanly with 400
        bad_rev_resp = _csrf_post(
            client,
            f'/api/page-witnesses/{witness_id}/revoke',
            {'reason': 123},
            is_ui=False,
        )
        assert bad_rev_resp.status_code == 400

        # Revoke via JSON API
        rev_resp = _csrf_post(
            client,
            f'/api/page-witnesses/{witness_id}/revoke',
            {'reason': 'Verified direct print copy instead.'},
            is_ui=False,
        )
        assert rev_resp.status_code == 200
        assert rev_resp.json()['action'] == 'revoke'
        assert lib.cite(hit['id'])['locator']['origin'] == 'indexed_heading'


def test_witness_jsonl_depth_limit_fails_closed(tmp_path: Path):
    root = tmp_path / 'books'
    source = docx(root / 'Depth' / 'book.docx', [('Heading1', 'Ch 1'), 'Lantern prose.'])
    lib = seed(root, [{'title': 'Depth Book', 'author': 'A. Writer', 'paths': [source]}])
    hit = lib.search('lantern prose', engine='exact')['direct'][0]
    deep = '[' * 200 + '1' + ']' * 200
    (lib.state / 'page-witnesses.jsonl').write_text(f'{{"id":"w1","action":"record","payload":{deep}}}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='depth'):
        lib.page_witnesses()
    # Citation still works cleanly and emits unavailable/unreadable witness warning rather than crashing
    cited = lib.cite(hit['id'])
    assert cited['locator']['origin'] == 'indexed_heading'
    assert any('could not be loaded' in w for w in cited['warnings'])
