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
    extra_members: dict[str, str | bytes] | None = None,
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
    assert details['page_witness_identity'] == 'Publisher Search Inside'
    assert details['page_witness_checked_by'] == 'Jordan Reviewer'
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


def test_audit_regressions_extract_and_partial_epub_coverage(tmp_path: Path, monkeypatch):
    # Finding #12: malformed optional NCX emits warning and still extracts spine XHTML; <!ENTITY still fails
    malformed_ncx_epub = _write_epub(
        tmp_path / 'bad_ncx.epub',
        {'chapter1.xhtml': '<h1>Chapter One</h1><p>Readable spine paragraph despite bad NCX.</p>'},
        ['chapter1.xhtml'],
        extra_manifest='<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        spine_attrs=' toc="ncx"',
        extra_members={'EPUB/toc.ncx': '<ncx><unclosed'},
    )
    bad_ncx_ext = extract_file(malformed_ncx_epub)
    assert any('Readable spine paragraph' in b['text'] for b in bad_ncx_ext['blocks'])
    assert any('Optional NCX page list' in w for w in bad_ncx_ext['warnings'])

    entity_ncx_epub = _write_epub(
        tmp_path / 'entity_ncx.epub',
        {'chapter1.xhtml': '<h1>Chapter One</h1><p>Text.</p>'},
        ['chapter1.xhtml'],
        extra_manifest='<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        spine_attrs=' toc="ncx"',
        extra_members={'EPUB/toc.ncx': '<!DOCTYPE ncx [<!ENTITY x "1">]><ncx/>'},
    )
    with pytest.raises(Exception, match='entity declarations'):
        extract_file(entity_ncx_epub)

    # Finding #13: <img id="p42"> targeted by page-list keeps image/alt and applies page '42'
    tiny_png = (
        b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
        b'\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01'
        b'\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
    )
    img_epub = _write_epub(
        tmp_path / 'img_pagelist.epub',
        {
            'nav.xhtml': '<nav epub:type="page-list"><ol><li><a href="chapter1.xhtml#p42">42</a></li></ol></nav>',
            'chapter1.xhtml': '<h1>Chapter One</h1><p><img id="p42" src="fig1.png" alt="Harbor Map"/></p>',
        },
        ['chapter1.xhtml'],
        extra_manifest='<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="img1" href="fig1.png" media-type="image/png"/>',
        extra_members={'EPUB/fig1.png': tiny_png},
    )
    img_ext = extract_file(img_epub)
    img_block = next(b for b in img_ext['blocks'] if b.get('image_refs'))
    assert img_block['image_refs'] == ['EPUB/fig1.png']
    assert img_block['locator']['page'] == '42'
    img_item = next(item for item in img_ext['images'] if item['member'] == 'EPUB/fig1.png')
    assert 'Harbor Map' in img_item['alt_texts']

    # Finding #10 & #6: partial EPUB coverage after rejected marker is unverified; exact selection wins over broader section curation
    partial_epub = _write_epub(
        tmp_path / 'partial.epub',
        {
            'chapter1.xhtml': (
                '<h1>Chapter One</h1>'
                '<span epub:type="pagebreak" title="42"/><p>First page sentence about harbor bells.</p>'
                '<span epub:type="pagebreak" title="43"/><p>Second page sentence on page forty-three.</p>'
                '<span epub:type="pagebreak" title="PDF page 9"/><p>Unverified post-rejection tail.</p>'
            ),
        },
        ['chapter1.xhtml'],
    )
    root = tmp_path / 'books_partial'
    epub_dest = root / 'Partial' / 'partial.epub'
    epub_dest.parent.mkdir(parents=True, exist_ok=True)
    epub_dest.write_bytes(partial_epub.read_bytes())
    lib = Library(root)
    lib.sync(semantic=False)
    hit = lib.search('harbor bells', engine='exact')['direct'][0]
    verified_book(lib, hit, title='Partial EPUB', edition='1st ed.', year='2024')
    cit = lib.cite(hit['id'])
    assert cit['locator']['rung'] == 'printed_page'
    assert cit['locator']['origin'] == 'epub_page_markers_partial'
    assert cit['locator']['partial_coverage'] is True
    assert cit['locator']['verified'] is False
    assert any('incomplete' in w for w in cit['warnings'])

    # Complete selection on page 43 inside a section curated with '42–43' still cites '43'
    clean_epub = _write_epub(
        tmp_path / 'sel_vs_bib.epub',
        {
            'chapter1.xhtml': (
                '<h1>Chapter One</h1>'
                '<span epub:type="pagebreak" title="42"/><p>Opening sentence on page forty-two.</p>'
                '<span epub:type="pagebreak" title="43"/><p>Narrower selection on page forty-three.</p>'
            ),
        },
        ['chapter1.xhtml'],
    )
    root2 = tmp_path / 'books_sel'
    dest2 = root2 / 'SelBook' / 'sel.epub'
    dest2.parent.mkdir(parents=True, exist_ok=True)
    dest2.write_bytes(clean_epub.read_bytes())
    lib2 = Library(root2)
    lib2.sync(semantic=False)
    hit2 = lib2.search('forty-two', engine='exact')['direct'][0]
    verified_book(lib2, hit2, title='Selection Priority', edition='1st ed.', year='2024')
    lib2.annotate(
        hit2['section_id'],
        {
            'field': 'bibliography',
            'value': {'locator': {'type': 'page', 'value': '42–43', 'verified': True, 'evidence': 'Section page range.'}},
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Section page range.',
        },
    )
    unit_id, unit_blocks = install_unit(lib2, hit2['work_id'], [hit2['section_id']], unit_id='unit_sel_43')
    p43_block = next(b for b in unit_blocks if 'forty-three' in b['text'])
    sel43 = create_selection(lib2, unit_id, [source_range(p43_block, 0, len(p43_block['text']))])
    sel_cit = cite_selection(lib2, sel43['id'])
    assert sel_cit['locator']['origin'] == 'source_page_markers'
    assert sel_cit['locator']['value'] == '43'

    # Finding #5: cached EXTRACT_VERSION='2' extraction upgrades automatically to v3
    from book_library import service as service_mod
    assert service_mod.EXTRACT_VERSION == '3'
    upgrade_epub = _write_epub(
        tmp_path / 'upgrade.epub',
        {
            'nav.xhtml': '<nav role="doc-pagelist"><ol><li><a href="chapter1.xhtml#p88">88</a></li></ol></nav>',
            'chapter1.xhtml': '<h1>Chapter One</h1><p id="p88">Doc-pagelist target paragraph.</p>',
        },
        ['chapter1.xhtml'],
        extra_manifest='<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
    )
    root3 = tmp_path / 'books_upgrade'
    dest3 = root3 / 'Upgrade' / 'book.epub'
    dest3.parent.mkdir(parents=True, exist_ok=True)
    dest3.write_bytes(upgrade_epub.read_bytes())
    monkeypatch.setattr(service_mod, 'EXTRACT_VERSION', '2')
    lib_v2 = Library(root3)
    lib_v2.sync(semantic=False)
    monkeypatch.setattr(service_mod, 'EXTRACT_VERSION', '3')
    lib_v3 = Library(root3)
    lib_v3.sync(semantic=False)
    hit3 = lib_v3.search('Doc-pagelist target', engine='exact')['direct'][0]
    assert lib_v3.cite(hit3['id'])['locator']['value'] == '88'


def test_audit_regressions_witness_scopes_edition_files_and_midnight_idempotency(tmp_path: Path, monkeypatch):
    from book_library import page_witness as pw_mod

    # 1. Findings #7 & #17: midnight UTC rollover idempotency + live edition mismatch recheck
    root = tmp_path / 'books'
    doc_a = docx(
        root / 'Multi' / 'a_part1.docx',
        [('Heading1', 'Chapter One'), *[f'Paragraph {i} in chapter one.' for i in range(25)]],
    )
    lib = seed(root, [{'title': 'Witness Scope Test', 'author': 'A. Writer', 'paths': [doc_a]}])
    hit = lib.search('Paragraph 1 in chapter one', engine='exact')['direct'][0]
    verified_book(lib, hit, title='Witness Scope Test', edition='1st ed.', year='2024')

    real_dt = pw_mod.dt

    class _MidnightDt:
        dates = [real_dt.date(2026, 12, 5), real_dt.date(2026, 12, 6)]
        idx = 0

        class timezone:
            utc = real_dt.timezone.utc

        class date:
            fromisoformat = real_dt.date.fromisoformat

        class datetime:
            fromisoformat = real_dt.datetime.fromisoformat

            @classmethod
            def now(cls, tz=None):
                d = _MidnightDt.dates[min(_MidnightDt.idx, len(_MidnightDt.dates) - 1)]
                _MidnightDt.idx += 1
                return real_dt.datetime(d.year, d.month, d.day, 23, 59, tzinfo=tz)

    monkeypatch.setattr(pw_mod, 'dt', _MidnightDt)
    first_w = record_page_witness(
        lib,
        {
            'target_scope': 'passage',
            'target_id': hit['id'],
            'page': '77',
            'witness_identity': 'Logos Midnight Copy',
            'witness_kind': 'logos',
            'edition_evidence': 'Same 2024 1st edition.',
            'witness_edition': '1st ed.',
            'witness_year': '2024',
            'same_edition': True,
            'checked_by': 'Jordan Reviewer',
            'request_id': 'req_midnight_1',
        },
    )
    replay_w = record_page_witness(
        lib,
        {
            'target_scope': 'passage',
            'target_id': hit['id'],
            'page': '77',
            'witness_identity': 'Logos Midnight Copy',
            'witness_kind': 'logos',
            'edition_evidence': 'Same 2024 1st edition.',
            'witness_edition': '1st ed.',
            'witness_year': '2024',
            'same_edition': True,
            'checked_by': 'Jordan Reviewer',
            'request_id': 'req_midnight_1',
        },
    )
    assert replay_w['idempotent'] is True
    assert replay_w['checked_at'] == '2026-12-05'

    # Updating bibliography to 2nd ed. invalidates live resolution of 1st ed. witness
    lib.annotate(
        hit['work_id'],
        {
            'field': 'bibliography',
            'value': {'edition': '2nd ed.'},
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Edition corrected to 2nd ed.',
        },
    )
    mismatched_cite = lib.cite(hit['id'])
    assert mismatched_cite['locator']['origin'] != 'page_witness'
    assert any('no longer matches the current edition metadata' in w for w in mismatched_cite['warnings'])

    # 2. Findings #8 & #14: multi-section unit does not stretch root-section witness; cross-scope HTTP revoke blocked
    root2 = tmp_path / 'books_multi'
    doc_multi = docx(
        root2 / 'MultiSec' / 'book.docx',
        [
            ('Heading1', 'Chapter One'),
            'Root section opening prose.',
            ('Heading2', 'Subordinate Section'),
            'Subordinate section continuation prose.',
        ],
    )
    lib2 = seed(root2, [{'title': 'Multi Section Book', 'author': 'B. Writer', 'paths': [doc_multi]}])
    hit_root = lib2.search('Root section opening', engine='exact')['direct'][0]
    hit_sub = lib2.search('Subordinate section continuation', engine='exact')['direct'][0]
    verified_book(lib2, hit_root, title='Multi Section Book', edition='1st ed.', year='2024')
    sec_witness = lib2.record_page_witness({
        'target_scope': 'section',
        'target_id': hit_root['section_id'],
        'page': '51',
        'witness_identity': 'Logos Copy',
        'witness_kind': 'logos',
        'edition_evidence': 'Matched chapter one print edition.',
        'same_edition': True,
        'checked_by': 'Jordan Reviewer',
        'checked_at': '2026-12-05',
    })
    unit_id, unit_blocks = install_unit(
        lib2,
        hit_root['work_id'],
        [hit_root['section_id'], hit_sub['section_id']],
        unit_id='unit_multi_sec',
    )
    assert hit_sub['section_id'] != hit_root['section_id']
    unit_cit = cite_unit(lib2, unit_id)
    assert unit_cit['locator']['origin'] != 'page_witness'
    assert any('not stretched across subordinate sections' in w for w in unit_cit['warnings'])

    with TestClient(create_app(lib2, enable_intake_worker=False), base_url=ORIGIN) as client:
        wrong_scope = _csrf_post(
            client,
            f"/cite/{hit_root['id']}/page-witness/revoke",
            {'witness_id': sec_witness['id'], 'reason': 'Cross-scope attempt'},
        )
        assert wrong_scope.status_code == 400
        assert 'different target' in wrong_scope.json()['error']

    # 3. Finding #9: single-component selection still applies selection-scoped witness
    sel = create_selection(lib2, unit_id, [source_range(unit_blocks[1], 0, len(unit_blocks[1]['text']))])
    lib2.annotate(
        hit_root['id'],
        {
            'field': 'segments',
            'value': [
                {
                    'first_block_id': unit_blocks[0]['id'],
                    'last_block_id': unit_blocks[1]['id'],
                    'text_type': 'commentary',
                    'attribution': 'Segment Author',
                    'bibliography': {'type': 'chapter', 'title': 'Component Essay'},
                }
            ],
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Confirmed component credit.',
        },
    )
    lib2.record_page_witness({
        'target_scope': 'selection',
        'target_id': sel['id'],
        'page': '89',
        'witness_identity': 'Print Desk Copy',
        'witness_kind': 'print_copy',
        'edition_evidence': 'Verified 1st ed. page 89.',
        'same_edition': True,
        'checked_by': 'Jordan Reviewer',
        'checked_at': '2026-12-05',
    })
    comp_sel_cit = cite_selection(lib2, sel['id'])
    assert comp_sel_cit['locator']['origin'] == 'page_witness'
    assert comp_sel_cit['locator']['value'] == '89'


def test_audit_regressions_section_all_files_agent_bounds_and_redactions(tmp_path: Path, monkeypatch):
    # Finding #11: section with >20 blocks spanning multiple files captures ALL contributing file hashes
    root = tmp_path / 'books_sec_files'
    f1 = docx(
        root / 'SecFiles' / '01_part.docx',
        [('Heading1', 'Chapter One'), *[f'Part one paragraph {i}.' for i in range(25)]],
    )
    f2 = docx(
        root / 'SecFiles' / '02_part.docx',
        ['Continuation paragraph in second file.'],
    )
    lib = seed(root, [{'title': 'Split Volume', 'author': 'C. Writer', 'paths': [f1, f2]}])
    hit2 = lib.search('Continuation paragraph in second file', engine='exact')['direct'][0]
    sec_w = lib.record_page_witness({
        'target_scope': 'section',
        'target_id': hit2['section_id'],
        'page': '15–16',
        'witness_identity': 'Logos Split Vol',
        'witness_kind': 'logos',
        'edition_evidence': 'Matched combined section.',
        'same_edition': True,
        'checked_by': 'Jordan Reviewer',
        'checked_at': '2026-12-05',
    })
    assert len(sec_w['source_hashes']) == 2

    # Findings #1, #2, #3, #4: work-record redactions + exports + agent bounds on list & cite & work-record
    root_b = tmp_path / 'books_agent'
    src = docx(
        root_b / 'Bounded' / 'book.docx',
        [('Heading1', 'Chapter One'), 'Confidential private volume passage wording for locator tests.'],
    )
    lib_b = seed(root_b, [{'title': 'Confidential Volume Title', 'author': 'D. Author', 'paths': [src]}])
    hit_b = lib_b.search('Confidential private volume', engine='exact')['direct'][0]
    verified_book(lib_b, hit_b, title='Confidential Volume Title', edition='1st ed.', year='2024')
    lib_b.set_ai_permission(hit_b['work_id'], 'local_only', reason='Local only fixture.')
    long_ev = 'EVIDENCE_' + ('X' * 500)
    long_notes = 'NOTES_' + ('Y' * 500)
    lib_b.record_page_witness({
        'target_scope': 'passage',
        'target_id': hit_b['id'],
        'page': '64',
        'witness_identity': 'Logos Restricted Copy',
        'witness_kind': 'logos',
        'edition_evidence': long_ev,
        'notes': long_notes,
        'same_edition': True,
        'checked_by': 'Jordan Reviewer',
        'checked_at': '2026-12-05',
    })
    proj = lib_b.create_project(
        title='Agent Policy Witness Project',
        work_record_enabled=True,
        ai_policy_restrictions={'max_excerpt_chars': 100},
    )

    # #2: page-witness list enforces CLI --project/--agent-name bounds on edition_evidence and notes
    list_args = cli.parser().parse_args([
        '--root', str(root_b),
        'page-witness', 'list',
        '--passage', hit_b['id'],
        '--project', proj['id'],
        '--agent-name', 'bound-agent',
        '--json',
    ])
    listed_bounded = cli.run(list_args)
    assert listed_bounded['bounded'] is True
    w_item = listed_bounded['witnesses'][0]
    assert w_item['bounded'] is True
    assert len(w_item['edition_evidence']) + len(w_item['notes']) <= 100

    # #2 refusal under forbid_all_ai
    proj_forbid = lib_b.create_project(
        title='Forbidden Project',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    forbid_args = cli.parser().parse_args([
        '--root', str(root_b),
        'page-witness', 'list',
        '--passage', hit_b['id'],
        '--project', proj_forbid['id'],
        '--agent-name', 'bound-agent',
        '--json',
    ])
    with pytest.raises(ValueError, match='forbids|prohibits|refused|forbid_all_ai'):
        cli.run(forbid_args)

    # #3: cite under agent bounds clips nested locator.witness.edition_evidence and notes across all 3 copies
    cite_proc = subprocess.run(
        [
            sys.executable, '-m', 'book_library.cli',
            '--root', str(root_b),
            'cite', hit_b['id'],
            '--project', proj['id'],
            '--agent-name', 'bound-agent',
            '--json',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cite_proc.returncode == 0, cite_proc.stderr
    bounded_cite = json.loads(cite_proc.stdout)
    for loc_obj in (
        bounded_cite['locator'],
        bounded_cite['metadata']['locator'],
        bounded_cite['source_identity']['locator'],
    ):
        assert len(loc_obj['witness']['edition_evidence']) <= 100
        assert len(loc_obj['witness']['notes']) <= 100

    # #1 & #4: witnessed quotation verification with redacted work_title & details.page_witness_edition_evidence
    qv = lib_b.record_quotation_verification(proj['id'], passage_id=hit_b['id'])
    eid = qv['entry']['entry_id']
    lib_b.redact_work_record_entry(proj['id'], entry_id=eid, field='details.work_title', start=0, end=12, reason='Hide title')
    lib_b.redact_work_record_entry(proj['id'], entry_id=eid, field='details.page_witness_edition_evidence', start=0, end=9, reason='Hide marker')
    md_out = lib_b.export_work_record(proj['id'], fmt='markdown')['content']
    html_out = lib_b.export_work_record(proj['id'], fmt='html')['content']
    assert 'Verified quotation and citation for passage in Confidential Volume Title' not in md_out
    assert 'Verified quotation and citation for passage in Confidential Volume Title' not in html_out
    assert '(p. 64 via page witness)' in md_out
    assert '(p. 64 via page witness)' in html_out
    assert 'EVIDENCE_' not in md_out and 'EVIDENCE_' not in html_out
    assert 'class="redaction-marker"' in html_out

    # #4: Agent work-record CLI read bounds details.page_witness_edition_evidence within excerpt budget
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'bound-agent')
    wr_args = cli.parser().parse_args([
        '--root', str(root_b),
        'work-record', 'show', proj['id'],
        '--json',
    ])
    wr_bounded = cli.run(wr_args)
    qv_entry = next(e for e in wr_bounded['entries'] if e['entry_id'] == eid)
    assert len(qv_entry['details']['page_witness_edition_evidence']) <= 100


def test_pr35_regressions_cumulative_witness_budget_multifile_section_inheritance_and_edition_snapshot(tmp_path: Path):
    # 1. Cumulative per-work budget on `page-witness list --include-revoked`
    root_a = tmp_path / 'books_budget'
    src_a = docx(
        root_a / 'Budget' / 'book.docx',
        [('Heading1', 'Chapter One'), 'Sentence one.', 'Sentence two.'],
    )
    lib_a = seed(root_a, [{'title': 'Budget Book', 'author': 'E. Author', 'paths': [src_a]}])
    hit_1 = lib_a.search('Sentence one', engine='exact')['direct'][0]
    hit_2 = lib_a.search('Sentence two', engine='exact')['direct'][0]
    verified_book(lib_a, hit_1, title='Budget Book', edition='1st ed.', year='2024')
    lib_a.set_ai_permission(hit_1['work_id'], 'local_only', reason='Local only fixture.')
    w1 = lib_a.record_page_witness({
        'target_scope': 'passage',
        'target_id': hit_1['id'],
        'page': '11',
        'witness_identity': 'Logos Copy 1',
        'witness_kind': 'logos',
        'edition_evidence': 'EVIDENCE_1_' + ('A' * 300),
        'notes': 'NOTES_1_' + ('B' * 300),
        'same_edition': True,
        'checked_by': 'Jordan Reviewer',
        'checked_at': '2026-12-05',
    })
    lib_a.revoke_page_witness(w1['id'], reason='REVOCATION_REASON_' + ('R' * 400))
    lib_a.record_page_witness({
        'target_scope': 'section',
        'target_id': hit_1['section_id'],
        'page': '12',
        'witness_identity': 'Logos Copy 2',
        'witness_kind': 'logos',
        'edition_evidence': 'EVIDENCE_2_' + ('C' * 300),
        'notes': 'NOTES_2_' + ('D' * 300),
        'same_edition': True,
        'checked_by': 'Jordan Reviewer',
        'checked_at': '2026-12-05',
    })
    if hit_2['id'] != hit_1['id']:
        lib_a.record_page_witness({
            'target_scope': 'passage',
            'target_id': hit_2['id'],
            'page': '13',
            'witness_identity': 'Logos Copy 3',
            'witness_kind': 'logos',
            'edition_evidence': 'EVIDENCE_3_' + ('E' * 300),
            'same_edition': True,
            'checked_by': 'Jordan Reviewer',
            'checked_at': '2026-12-05',
        })
    proj_a = lib_a.create_project(
        title='Cumulative Witness Budget',
        ai_policy_restrictions={'max_excerpt_chars': 100},
    )
    list_args = cli.parser().parse_args([
        '--root', str(root_a),
        'page-witness', 'list',
        '--work', hit_1['work_id'],
        '--include-revoked',
        '--project', proj_a['id'],
        '--agent-name', 'budget-agent',
        '--json',
    ])
    listed = cli.run(list_args)
    assert listed['count'] >= 2
    total_chars = sum(
        len(w.get('edition_evidence', ''))
        + len(w.get('notes', ''))
        + len(w.get('revocation_reason', ''))
        for w in listed['witnesses']
    )
    assert total_chars <= 100

    # Zero-char excerpt budget clears edition_evidence, notes, and revocation_reason completely
    from dataclasses import replace
    from book_library.agent_checkpoint import resolve_agent_cli_checkpoint
    cp_zero = resolve_agent_cli_checkpoint(
        lib_a,
        project_id=proj_a['id'],
        agent_name='budget-agent',
        command_name='page-witness list',
    )
    assert cp_zero is not None
    orig_policy = cp_zero.resolve_source_policy(hit_1['work_id'])
    cp_zero._source_cache[hit_1['work_id']] = replace(orig_policy, max_excerpt_chars=0)
    zero_bounded = cp_zero.apply_witness_bounds(lib_a.page_witnesses(work_id=hit_1['work_id'], include_revoked=True))
    assert zero_bounded['bounded'] is True
    for w_row in zero_bounded['witnesses']:
        assert w_row.get('edition_evidence', '') == ''
        assert w_row.get('notes', '') == ''
        assert w_row.get('revocation_reason', '') == ''

    # 2. Inherited multi-file section witness works for single-file passage, then turns stale if sibling file changes
    root_b = tmp_path / 'books_split'
    f1 = docx(
        root_b / 'Split' / '01_part.docx',
        [('Heading1', 'Chapter One'), 'Single file passage sentence inside split section.'],
    )
    f2 = docx(
        root_b / 'Split' / '02_part.docx',
        ['Second file continuation sentence inside same split section.'],
    )
    lib_b = seed(root_b, [{'title': 'Split Edition', 'author': 'F. Author', 'paths': [f1, f2]}])
    hit_f1 = lib_b.search('Single file passage sentence', engine='exact')['direct'][0]
    hit_f2 = lib_b.search('Second file continuation sentence', engine='exact')['direct'][0]
    assert hit_f1['section_id'] == hit_f2['section_id']
    verified_book(lib_b, hit_f1, title='Split Edition', edition='1st ed.', year='2024')
    lib_b.record_page_witness({
        'target_scope': 'section',
        'target_id': hit_f1['section_id'],
        'page': '210–211',
        'witness_identity': 'Logos Split Edition',
        'witness_kind': 'logos',
        'edition_evidence': 'Verified matching two-file chapter.',
        'same_edition': True,
        'checked_by': 'Jordan Reviewer',
        'checked_at': '2026-12-05',
    })
    cit_f1 = lib_b.cite(hit_f1['id'])
    assert cit_f1['locator']['origin'] == 'page_witness'
    assert cit_f1['locator']['value'] == '210–211'

    # Modify ONLY f2 and sync: inherited section witness must become stale on hit_f1 too
    docx(
        f2,
        ['Altered second file continuation sentence inside same split section.'],
    )
    lib_b.sync(semantic=False)
    hit_f1_after = lib_b.search('Single file passage sentence', engine='exact')['direct'][0]
    cit_f1_after = lib_b.cite(hit_f1_after['id'])
    assert cit_f1_after['locator']['origin'] != 'page_witness'
    assert any('does not match the current source file version' in w for w in cit_f1_after['warnings'])

    # 3. Blank witness_edition / witness_year still snapshot source edition/year and invalidate on edition OR year change
    root_c = tmp_path / 'books_snap'
    src_c = docx(
        root_c / 'Snap' / 'book.docx',
        [('Heading1', 'Chapter One'), 'Edition snapshot verification sentence.'],
    )
    lib_c = seed(root_c, [{'title': 'Snapshot Book', 'author': 'G. Author', 'paths': [src_c]}])
    hit_c = lib_c.search('Edition snapshot verification', engine='exact')['direct'][0]
    verified_book(lib_c, hit_c, title='Snapshot Book', edition='1st ed.', year='2024')
    snap_w = lib_c.record_page_witness({
        'target_scope': 'passage',
        'target_id': hit_c['id'],
        'page': '99',
        'witness_identity': 'Logos Copy Without Explicit Witness Edition Fields',
        'witness_kind': 'logos',
        'edition_evidence': 'Matched default 1st ed. 2024 copy.',
        'same_edition': True,
        'checked_by': 'Jordan Reviewer',
        'checked_at': '2026-12-05',
    })
    assert snap_w['source_edition'] == '1st ed.'
    assert snap_w['source_year'] == '2024'
    assert lib_c.cite(hit_c['id'])['locator']['origin'] == 'page_witness'

    # Changing edition -> 2nd ed. invalidates witness even with witness_edition left blank
    lib_c.annotate(
        hit_c['work_id'],
        {
            'field': 'bibliography',
            'value': {'edition': '2nd ed.', 'year': '2024'},
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Edition corrected to 2nd ed.',
        },
    )
    cit_ed_changed = lib_c.cite(hit_c['id'])
    assert cit_ed_changed['locator']['origin'] != 'page_witness'
    assert any('no longer matches the current edition metadata' in w for w in cit_ed_changed['warnings'])

    # Restoring edition to 1st ed. but changing year -> 2025 also invalidates witness
    lib_c.annotate(
        hit_c['work_id'],
        {
            'field': 'bibliography',
            'value': {'edition': '1st ed.', 'year': '2025'},
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Publication year corrected to 2025.',
        },
    )
    cit_yr_changed = lib_c.cite(hit_c['id'])
    assert cit_yr_changed['locator']['origin'] != 'page_witness'
    assert any('no longer matches the current edition metadata' in w for w in cit_yr_changed['warnings'])
