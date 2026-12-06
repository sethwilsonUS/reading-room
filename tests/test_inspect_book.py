"""Tests for skills/bookshare-download/scripts/inspect_book.py and Bookshare EPUB intake E2E."""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace
import warnings
from xml.sax.saxutils import escape
from zipfile import ZipFile, ZipInfo

import pytest

from book_library import semantic_library
from book_library.cli import parser, run
from book_library.extract import extract_file
from book_library.public_config import accept_budget
from book_library.semantic_library import configure_engine
from book_library.service import Library

CHECKOUT = Path(__file__).resolve().parents[1]
INSPECT_BOOK_PATH = CHECKOUT / 'skills' / 'bookshare-download' / 'scripts' / 'inspect_book.py'
W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'


def _load_inspect_book():
    spec = importlib.util.spec_from_file_location('inspect_book', INSPECT_BOOK_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_inspector(path: Path, *extra_args: str) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, str(INSPECT_BOOK_PATH), str(path), *extra_args],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_epub3(
    path: Path,
    *,
    title: str = 'Lanterns by the Harbor',
    author: str = 'Elena Vance',
    isbn: str = '978-0-306-40615-7',
    spine_media_type: str = 'text/html',
    spine_ext: str = 'html',
    with_bookshare_wrapper: bool = True,
    use_doc_pagelist_role: bool = True,
    non_spine_nav: bool = True,
    with_ncx: bool = False,
    body_phrase: str = 'fog settled over pine needles',
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    wrapper = (
        '<div class="wrapper">'
        '<p>Lanterns by the Harbor</p>'
        '<p>Elena Vance</p>'
        '<p>NOTICE</p>'
        '<p>Distributed by Bookshare for an individual user.</p>'
        '<p>Begin Content</p>'
        '</div>'
        if with_bookshare_wrapper
        else ''
    )
    ch1 = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        '<head><title>Chapter One</title></head>'
        '<body>'
        f'{wrapper}'
        '<h1 id="ch1">Chapter One: Harbor Signals</h1>'
        '<p id="p_intro">Opening coastal prose before the first page break.</p>'
        '<span role="doc-pagebreak" id="pg14" title="14"/>'
        f'<h2>Harbor Fog Section</h2><p>{escape(body_phrase)}.</p>'
        '<p id="pg15_anchor">Second anchored passage on the next printed page.</p>'
        '</body></html>'
    )
    ch2 = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        '<head><title>Chapter Two</title></head>'
        '<body>'
        '<h1 id="ch2">Chapter Two: Quiet Cove</h1>'
        '<p id="p_cove">Afternoon bells echoed across the stone pier.</p>'
        '</body></html>'
    )
    nav_attr = 'role="doc-pagelist"' if use_doc_pagelist_role else 'epub:type="page-list"'
    nav_doc = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        '<head><title>Navigation</title></head>'
        '<body>'
        f'<nav epub:type="toc" id="toc"><ol><li><a href="text/ch1.{spine_ext}#ch1">Chapter One</a></li></ol></nav>'
        f'<nav {nav_attr} id="pagelist"><ol>'
        f'<li><a href="text/ch1.{spine_ext}#pg14">14</a></li>'
        f'<li><a href="text/ch1.{spine_ext}#pg15_anchor">15</a></li>'
        '</ol></nav>'
        '</body></html>'
    )
    manifest_items = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        f'<item id="c1" href="text/ch1.{spine_ext}" media-type="{spine_media_type}"/>',
        f'<item id="c2" href="text/ch2.{spine_ext}" media-type="{spine_media_type}"/>',
    ]
    spine_refs = [
        '<itemref idref="c1"/>',
        '<itemref idref="c2"/>',
    ]
    if not non_spine_nav:
        spine_refs.insert(0, '<itemref idref="nav"/>')
    if with_ncx:
        manifest_items.append('<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>')
    spine_attr = ' toc="ncx"' if with_ncx else ''
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<dc:identifier id="uid">urn:isbn:{isbn}</dc:identifier>'
        f'<dc:title>{escape(title)}</dc:title>'
        f'<dc:creator>{escape(author)}</dc:creator>'
        '<dc:language>en</dc:language>'
        '<meta property="schema:accessibilityFeature">printPageNumbers</meta>'
        '<meta property="schema:accessibilityFeature">structuralNavigation</meta>'
        '<meta property="a11y:pageBreakSource">urn:isbn:9780306406157</meta>'
        '</metadata>'
        f'<manifest>{"".join(manifest_items)}</manifest>'
        f'<spine{spine_attr}>{"".join(spine_refs)}</spine>'
        '</package>'
    )
    with ZipFile(path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr(
            'META-INF/container.xml',
            '<?xml version="1.0"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/package.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            '</container>',
        )
        zf.writestr('OEBPS/package.opf', opf)
        zf.writestr('OEBPS/nav.xhtml', nav_doc)
        zf.writestr(f'OEBPS/text/ch1.{spine_ext}', ch1)
        zf.writestr(f'OEBPS/text/ch2.{spine_ext}', ch2)
        if with_ncx:
            zf.writestr(
                'OEBPS/toc.ncx',
                '<?xml version="1.0"?>'
                '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
                '<pageList>'
                f'<pageTarget id="pt1" type="normal" value="14"><navLabel><text>14</text></navLabel><content src="text/ch1.{spine_ext}#pg14"/></pageTarget>'
                f'<pageTarget id="pt2" type="normal" value="15"><navLabel><text>15</text></navLabel><content src="text/ch1.{spine_ext}#pg15_anchor"/></pageTarget>'
                '</pageList></ncx>',
            )
    return path


def _make_docx(path: Path, paragraphs: list[tuple[str | None, str]], *, with_wrapper: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    items = list(paragraphs)
    if with_wrapper:
        items = [
            (None, 'Synthetic Monograph'),
            (None, 'NOTICE'),
            (None, 'Bookshare accessible copy notice.'),
            (None, 'Begin Content'),
            *items,
        ]
    body_xml = []
    for idx, (style, text) in enumerate(items, 1):
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ''
        bm = f'<w:bookmarkStart w:id="{idx}" w:name="bm_{idx}"/>'
        body_xml.append(f'<w:p>{ppr}{bm}<w:r><w:t>{escape(text)}</w:t></w:r></w:p>')
    with ZipFile(path, 'w') as zf:
        zf.writestr(
            '[Content_Types].xml',
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        zf.writestr(
            'word/styles.xml',
            f'<w:styles xmlns:w="{W}"><w:style w:styleId="Heading1"><w:name w:val="heading 1"/>'
            '<w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style></w:styles>',
        )
        zf.writestr(
            'word/document.xml',
            f'<w:document xmlns:w="{W}"><w:body>{"".join(body_xml)}</w:body></w:document>',
        )
    return path


def test_inspect_book_is_strictly_stdlib_only():
    tree = ast.parse(INSPECT_BOOK_PATH.read_text(encoding='utf-8'))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split('.')[0])
    assert imported <= sys.stdlib_module_names


def test_inspect_epub3_pagelist_text_html_deep_links_and_wrapper(tmp_path):
    epub_path = _make_epub3(tmp_path / 'harbor.epub')
    before = _sha256(epub_path)

    code, payload = _run_inspector(epub_path, '--query', 'pine needles')
    assert code == 0
    assert payload['read_only'] is True
    assert payload['all_selected_packages_valid'] is True
    book = payload['books'][0]
    assert book['format'] == 'epub'
    assert book['package_valid'] is True
    assert book['bookshare_wrapper_detected'] is True
    assert book['boilerplate_paragraphs_skipped'] == 5

    # Opening paragraphs must skip Bookshare NOTICE ... Begin Content boilerplate.
    assert book['opening_paragraphs'][0]['text'] == 'Chapter One: Harbor Signals'
    assert all(p['text'] not in {'NOTICE', 'Begin Content'} for p in book['opening_paragraphs'])

    # Printed-page readiness reports non-spine doc-pagelist nav, inline doc-pagebreak, and OPF meta.
    pp = book['printed_pages']
    assert pp['has_printed_pages'] is True
    assert set(pp['sources']) >= {'epub3_page_list', 'inline_pagebreak', 'opf_accessibility_feature'}
    assert pp['epub3_page_list']['present'] is True
    assert pp['epub3_page_list']['non_spine_nav'] is True
    assert pp['epub3_page_list']['entry_count'] == 2
    assert pp['epub3_page_list']['resolved_spine_entry_count'] == 2
    assert pp['epub3_page_list']['resolved_anchor_count'] == 2
    assert pp['epub3_page_list']['unresolved_anchor_count'] == 0
    assert pp['inline_pagebreaks']['present'] is True
    assert pp['inline_pagebreaks']['count'] == 1
    assert pp['inline_pagebreaks']['with_id_count'] == 1
    assert pp['opf_accessibility']['has_print_page_numbers'] is True
    assert 'printPageNumbers' in pp['opf_accessibility']['accessibility_features']
    assert pp['opf_accessibility']['page_break_sources'] == ['urn:isbn:9780306406157']

    # Deep-link readiness captures OPF-relative text/html spine hrefs and page/anchor coverage.
    dl = book['deep_link_readiness']
    assert dl['book_level_ready'] is True
    assert dl['spine_href_ready'] is True
    assert dl['opf_relative_spine_hrefs'] == ['text/ch1.html', 'text/ch2.html']
    assert dl['anchor_coverage']['headings_with_id_count'] == 2
    assert dl['anchor_coverage']['pagebreaks_with_id_count'] == 1
    assert dl['anchor_coverage']['page_list_resolved_anchor_count'] == 2
    assert dl['level'] == 'page_and_anchor'
    assert 'pine needles' in book['matches'][0]['match']['text']
    assert _sha256(epub_path) == before

    # Confirm extract_file also extracts role="doc-pagelist", text/html spine, and page-list-targeted IDs.
    extracted = extract_file(epub_path)
    assert extracted['metadata']['spine_hrefs']['OEBPS/text/ch1.html'] == 'text/ch1.html'
    blocks = [b for b in extracted['blocks'] if not b['is_boilerplate']]
    p15 = next(b for b in blocks if 'Second anchored passage' in b['text'])
    assert p15['locator']['page'] == '15'
    assert p15['locator']['element_id'] == 'pg15_anchor'


def test_inspect_epub2_ncx_pagelist_and_malformed_ncx_warning(tmp_path):
    epub_path = _make_epub3(
        tmp_path / 'ncx.epub',
        spine_media_type='application/xhtml+xml',
        spine_ext='xhtml',
        with_bookshare_wrapper=False,
        with_ncx=True,
    )
    # Strip EPUB 3 page-list & inline pagebreaks so NCX <pageList> alone provides pages.
    with ZipFile(epub_path) as zin:
        members = {n: zin.read(n) for n in zin.namelist()}
    members['OEBPS/nav.xhtml'] = (
        b'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        b'<body><nav epub:type="toc"><ol><li><a href="text/ch1.xhtml#ch1">Ch1</a></li></ol></nav></body></html>'
    )
    members['OEBPS/text/ch1.xhtml'] = members['OEBPS/text/ch1.xhtml'].replace(
        b'<span role="doc-pagebreak" id="pg14" title="14"/>',
        b'<span id="pg14"/>',
    )
    with ZipFile(epub_path, 'w') as zout:
        for name, data in members.items():
            zout.writestr(name, data)

    code, payload = _run_inspector(epub_path)
    assert code == 0
    pp = payload['books'][0]['printed_pages']
    assert pp['has_printed_pages'] is True
    assert pp['ncx_page_list']['present'] is True
    assert pp['ncx_page_list']['entry_count'] == 2
    assert pp['ncx_page_list']['resolved_anchor_count'] == 2
    assert payload['books'][0]['deep_link_readiness']['level'] == 'page_and_anchor'

    # Malformed optional NCX XML degrades to a warning instead of failing inspection.
    bad_ncx = tmp_path / 'bad-ncx.epub'
    members['OEBPS/toc.ncx'] = b'<ncx><pageList><unclosed>'
    with ZipFile(bad_ncx, 'w') as zout:
        for name, data in members.items():
            zout.writestr(name, data)
    code_bad, payload_bad = _run_inspector(bad_ncx)
    assert code_bad == 0
    assert any('Optional NCX page list' in w for w in payload_bad['books'][0]['warnings'])


def test_inspect_docx_and_outer_split_zip(tmp_path):
    part1 = _make_docx(tmp_path / 'part1.docx', [('Heading1', 'Part One'), (None, 'First orchard study.')], with_wrapper=True)
    part2 = _make_docx(tmp_path / 'part2.docx', [('Heading1', 'Part Two'), (None, 'Second meadow study.')], with_wrapper=False)
    outer = tmp_path / 'split-bundle.zip'
    with ZipFile(outer, 'w') as zf:
        zf.write(part1, 'Book - 01.docx')
        zf.write(part2, 'Book - 02.docx')
    before = _sha256(outer)

    code, payload = _run_inspector(outer, '--offset', '1', '--max-books', '1', '--query', 'meadow')
    assert code == 0
    assert payload['archive_valid'] is True
    assert payload['eligible_member_count'] == 2
    assert payload['selected_members'] == ['Book - 02.docx']
    assert payload['uninspected_package_count'] == 1
    assert payload['books'][0]['format'] == 'docx'
    assert payload['books'][0]['matches'][0]['match']['fragment'] == 'bm_2'

    code_p1, payload_p1 = _run_inspector(outer, '--member', 'Book - 01.docx')
    assert code_p1 == 0
    assert payload_p1['books'][0]['bookshare_wrapper_detected'] is True
    assert payload_p1['books'][0]['opening_paragraphs'][0]['text'] == 'Part One'
    assert _sha256(outer) == before


def test_inspect_book_security_and_cap_bounds(tmp_path, monkeypatch):
    inspector = _load_inspect_book()

    # 1. ZIP member traversal, absolute path, drive prefix, duplicate, encrypted, and symlink entries.
    for bad_name in ('../escape.xml', '/abs.xml', 'C:/drive.xml', 'dir\\bad.xml'):
        bad_zip = tmp_path / 'bad-path.zip'
        with ZipFile(bad_zip, 'w') as zf:
            zf.writestr(bad_name, '<x/>')
        code, payload = _run_inspector(bad_zip)
        assert code == 1
        assert 'error' in payload

    dup_zip = tmp_path / 'dup.docx'
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        with ZipFile(dup_zip, 'w') as zf:
            zf.writestr('word/document.xml', '<x/>')
            zf.writestr('word/document.xml', '<x/>')
    code_dup, payload_dup = _run_inspector(dup_zip)
    assert code_dup == 1
    assert 'Duplicate' in payload_dup['error']

    # Non-Bookshare NOTICE ... Begin Content must NOT be skipped as wrapper boilerplate.
    non_bs = _make_docx(
        tmp_path / 'non-bs.docx',
        [(None, 'NOTICE'), (None, 'Publisher copyright notice only.'), (None, 'Begin Content'), (None, 'Actual prose.')],
        with_wrapper=False,
    )
    code_nbs, payload_nbs = _run_inspector(non_bs)
    assert code_nbs == 0
    assert payload_nbs['books'][0]['bookshare_wrapper_detected'] is False
    assert payload_nbs['books'][0]['opening_paragraphs'][0]['text'] == 'NOTICE'

    sym_zip = tmp_path / 'sym-member.zip'
    info = ZipInfo('word/document.xml')
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with ZipFile(sym_zip, 'w') as zf:
        zf.writestr(info, '/etc/passwd')
    code_sym, payload_sym = _run_inspector(sym_zip)
    assert code_sym == 1
    assert 'symlink' in payload_sym['error'].lower()

    # 2. Symlinked input file on disk is rejected cleanly without following.
    real_docx = _make_docx(tmp_path / 'real.docx', [('Heading1', 'Real Title')])
    link_docx = tmp_path / 'link.docx'
    link_docx.symlink_to(real_docx)
    code_link, payload_link = _run_inspector(link_docx)
    assert code_link == 1
    assert 'symlink' in payload_link['error'].lower()

    # 2b. Encrypted ZIP member is rejected.
    import io
    enc_zip = tmp_path / 'enc.docx'
    buf = io.BytesIO()
    with ZipFile(buf, 'w') as zf:
        zf.writestr(ZipInfo('word/document.xml'), '<x/>')
    patched = bytearray(buf.getvalue())
    patched[6] |= 1
    cd_idx = patched.index(b'PK\x01\x02')
    patched[cd_idx + 8] |= 1
    enc_zip.write_bytes(bytes(patched))
    code_enc, payload_enc = _run_inspector(enc_zip)
    assert code_enc == 1
    assert 'Encrypted' in payload_enc['error']

    # 2c. EPUB with epub:type="page-list" (no role) and inline epub:type="pagebreak" (no role).
    epub_type_only = _make_epub3(
        tmp_path / 'epub-type-only.epub',
        spine_media_type='application/xhtml+xml',
        spine_ext='xhtml',
        use_doc_pagelist_role=False,
        with_bookshare_wrapper=False,
    )
    with ZipFile(epub_type_only) as zin:
        m = {n: zin.read(n) for n in zin.namelist()}
    m['OEBPS/text/ch1.xhtml'] = m['OEBPS/text/ch1.xhtml'].replace(
        b'role="doc-pagebreak"',
        b'epub:type="pagebreak"',
    )
    with ZipFile(epub_type_only, 'w') as zout:
        for k, v in m.items():
            zout.writestr(k, v)
    code_et, payload_et = _run_inspector(epub_type_only)
    assert code_et == 0
    assert payload_et['books'][0]['printed_pages']['epub3_page_list']['present'] is True
    assert payload_et['books'][0]['printed_pages']['inline_pagebreaks']['present'] is True

    # 3. XML entity declaration in EPUB nav/spine/DOCX is rejected.
    entity_docx = tmp_path / 'entity.docx'
    with ZipFile(entity_docx, 'w') as zf:
        zf.writestr('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        zf.writestr('word/document.xml', '<!DOCTYPE d [<!ENTITY boom "expanded">]><d>&boom;</d>')
    code_ent, payload_ent = _run_inspector(entity_docx)
    assert code_ent == 1
    assert 'entity' in payload_ent['books'][0]['error'].lower()

    # 4. Page-list nav traversal link fails closed.
    trav_epub = _make_epub3(tmp_path / 'trav.epub')
    with ZipFile(trav_epub) as zin:
        members = {n: zin.read(n) for n in zin.namelist()}
    members['OEBPS/nav.xhtml'] = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        '<body><nav role="doc-pagelist"><ol><li><a href="../../outside.xhtml#p1">1</a></li></ol></nav></body></html>'
    )
    with ZipFile(trav_epub, 'w') as zout:
        for name, data in members.items():
            zout.writestr(name, data)
    code_trav, payload_trav = _run_inspector(trav_epub)
    assert code_trav == 1
    assert payload_trav['books'][0]['package_valid'] is False

    # 5. Size, member count, and output cap bounds.
    monkeypatch.setattr(inspector, 'MAX_BYTES', 64)
    monkeypatch.setattr(sys, 'argv', ['inspect_book.py', str(real_docx)])
    assert inspector.main() == 1

    monkeypatch.setattr(inspector, 'MAX_BYTES', 512 * 1024 * 1024)
    monkeypatch.setattr(inspector, 'MAX_MEMBERS', 1)
    monkeypatch.setattr(sys, 'argv', ['inspect_book.py', str(real_docx)])
    assert inspector.main() == 1

    monkeypatch.setattr(inspector, 'MAX_MEMBERS', 10000)
    monkeypatch.setattr(inspector, 'MAX_OUTPUT_BYTES', 64)
    monkeypatch.setattr(sys, 'argv', ['inspect_book.py', str(real_docx)])
    assert inspector.main() == 0


def test_bookshare_epub_e2e_inspect_intake_semantic_cite_deep_link_and_course_holdings(
    tmp_path,
    monkeypatch,
    capsys,
):
    # 1. Inspect original Bookshare EPUB package (strictly read-only).
    download_dir = tmp_path / 'Downloads' / 'Bookshare'
    original_epub = _make_epub3(
        download_dir / 'Harbor Signals.epub',
        title='Lanterns by the Harbor',
        author='Elena Vance',
        isbn='978-0-306-40615-7',
    )
    orig_sha = _sha256(original_epub)

    code, inspected = _run_inspector(original_epub)
    assert code == 0
    assert inspected['sha256'] == orig_sha
    assert inspected['books'][0]['printed_pages']['has_printed_pages'] is True
    assert inspected['books'][0]['deep_link_readiness']['level'] == 'page_and_anchor'
    assert inspected['books'][0]['opening_paragraphs'][0]['text'] == 'Chapter One: Harbor Signals'

    # Initialize empty index BEFORE placing the book so `intake --run-exact` indexes it from scratch.
    root = tmp_path / 'library'
    root.mkdir()
    lib = Library(root)
    lib.sync(semantic=False)

    # 2. Place byte-identical copy in disposable library and build intake context JSON.
    book_folder = root / 'Vance, Elena - Lanterns by the Harbor'
    book_folder.mkdir(parents=True)
    placed_epub = book_folder / 'Lanterns by the Harbor.epub'
    placed_epub.write_bytes(original_epub.read_bytes())
    placed_bytes = placed_epub.stat().st_size

    context_path = tmp_path / 'context.json'
    context_path.write_text(
        json.dumps({
            'provider': 'bookshare',
            'provider_id': '778899',
            'source_label': 'Bookshare accessible export',
            'metadata': {
                'title': 'Lanterns by the Harbor',
                'authors': ['Elena Vance'],
                'publisher': 'Harbor Press',
                'publication_year': '2025',
                'isbn': '978-0-306-40615-7',
                'source_url': 'https://www.bookshare.org/browse/book/778899',
            },
            'files': [
                {
                    'path': str(placed_epub),
                    'sequence': 0,
                    'sha256': orig_sha,
                    'bytes': placed_bytes,
                }
            ],
            'provenance': {
                'source_file': str(original_epub),
                'source_sha256': orig_sha,
                'source_bytes': placed_bytes,
            },
            'inspection_evidence': [],
            'discrepancies': [],
        }),
        encoding='utf-8',
    )

    # 3. Run synchronous zero-paid `library intake --run-exact --json` as author.
    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)
    monkeypatch.delenv('LIBRARY_PROJECT', raising=False)
    intake_res = run(
        parser().parse_args([
            '--root', str(root),
            'intake',
            '--path', str(book_folder),
            '--context', str(context_path),
            '--run-exact',
            '--json',
        ])
    )
    assert intake_res['readiness']['text'] == 'ready'
    assert intake_res['readiness']['metadata_review'] == 'not_requested'
    assert intake_res['ai_processing_permission']['permission'] == 'external_allowed'
    assert len(intake_res['work_ids']) == 1
    work_id = intake_res['work_ids'][0]

    status_res = run(parser().parse_args(['--root', str(root), 'intake', 'status', intake_res['id'], '--json']))
    assert status_res['worker_active'] is False
    assert status_res['readiness']['text'] == 'ready'
    assert _sha256(original_epub) == orig_sha
    assert _sha256(placed_epub) == orig_sha

    # 4. Incremental semantic sync with fake OpenAI provider; second build makes zero repeated calls.
    accept_budget(
        lib,
        initial_usd='10',
        monthly_usd='10',
        timezone='UTC',
        approval_evidence='Synthetic E2E budget authorization.',
    )
    configure_engine(lib, 'openai', approval_evidence='Synthetic E2E semantic authorization.')
    embed_calls: list[list[str]] = []

    class _FakeEmbeddings:
        def create(self, **request):
            texts = list(request.get('input') or [])
            embed_calls.append(texts)
            dims = int(request.get('dimensions') or 3072)
            rows = []
            for idx, _ in enumerate(texts):
                vec = [0.0] * dims
                vec[idx % dims] = 1.0
                rows.append(SimpleNamespace(index=idx, embedding=vec))
            return SimpleNamespace(data=rows, usage=SimpleNamespace(total_tokens=max(1, sum(len(t.split()) for t in texts))))

    monkeypatch.setenv('OPENAI_API_KEY', 'sk-synthetic-test-key')
    monkeypatch.setitem(
        sys.modules,
        'openai',
        SimpleNamespace(OpenAI=lambda **_opts: SimpleNamespace(embeddings=_FakeEmbeddings(), close=lambda: None)),
    )

    from book_library.budget import Budget

    first_sem = semantic_library.build_index(lib)
    assert first_sem['engine'] == 'openai'
    assert first_sem['embedded_windows'] > 0
    first_call_count = len(embed_calls)
    assert first_call_count >= 1
    budget_after_first = Budget(lib.state).report()['requests']

    second_sem = semantic_library.build_index(lib)
    assert second_sem['reused_works'] == 1
    assert second_sem['rebuilt_works'] == 0
    assert Budget(lib.state).report()['requests'] == budget_after_first
    assert len(embed_calls) == first_call_count

    # Add a second synthetic book and verify incremental semantic sync only embeds the new book.
    book2_folder = root / 'Vale, Jordan - Granite Cove Notes'
    book2_epub = _make_epub3(
        book2_folder / 'Granite Cove Notes.epub',
        title='Granite Cove Notes',
        author='Jordan Vale',
        isbn='978-0-13-110362-7',
        with_bookshare_wrapper=False,
        body_phrase='moss covered coastal basalt',
    )
    book2_sha = _sha256(book2_epub)
    book2_ctx = tmp_path / 'context2.json'
    book2_ctx.write_text(
        json.dumps({
            'provider': 'bookshare',
            'provider_id': '889900',
            'metadata': {
                'title': 'Granite Cove Notes',
                'authors': ['Jordan Vale'],
                'isbn': '978-0-13-110362-7',
            },
            'files': [{'path': str(book2_epub), 'sequence': 0, 'sha256': book2_sha, 'bytes': book2_epub.stat().st_size}],
            'provenance': {'source_file': str(book2_epub), 'source_sha256': book2_sha},
        }),
        encoding='utf-8',
    )
    run(
        parser().parse_args([
            '--root', str(root),
            'intake',
            '--path', str(book2_folder),
            '--context', str(book2_ctx),
            '--run-exact',
            '--json',
        ])
    )
    third_sem = semantic_library.build_index(lib)
    assert third_sem['reused_works'] == 1
    assert third_sem['rebuilt_works'] == 1
    new_batches = embed_calls[first_call_count:]
    assert new_batches
    assert all('pine needles' not in text for batch in new_batches for text in batch)
    assert any('coastal basalt' in text for batch in new_batches for text in batch)
    after_third_count = len(embed_calls)

    # 5. Course reading-list holdings check (ISBN + title/author + missing entry).
    course = lib.create_course(
        term='Spring 2027',
        title='Coastal History Seminar',
        reading_list=[
            {
                'title': 'Lanterns by the Harbor',
                'author': 'Vance, Elena',
                'isbn': '9780306406157',
                'requirement': 'required',
            },
            {
                'title': 'Lanterns by the Harbor',
                'author': 'E. Vance',
                'requirement': 'recommended',
            },
            {
                'title': 'Unacquired Monograph',
                'author': 'Jordan Vale',
                'isbn': '978-0-201-63361-0',
                'requirement': 'required',
            },
        ],
    )
    project = lib.create_project(title='Harbor Essay', course_id=course['id'])

    course_with_holdings = run(
        parser().parse_args(['--root', str(root), 'course', 'show', course['id'], '--with-holdings', '--json'])
    )
    holdings = course_with_holdings['holdings']
    assert holdings['read_only'] is True
    assert holdings['summary']['total_readings'] == 3
    assert holdings['summary']['matched_readings'] == 2
    assert holdings['summary']['unmatched_readings'] == 1
    assert holdings['summary']['with_printed_pages'] == 2

    isbn_row, title_row, missing_row = holdings['readings']
    assert isbn_row['matched'] is True and isbn_row['match_basis'] == 'isbn'
    assert isbn_row['matches'][0]['work_id'] == work_id
    assert isbn_row['matches'][0]['formats'] == ['epub']
    assert isbn_row['matches'][0]['has_printed_pages'] is True
    assert isbn_row['matches'][0]['bookshare_id'] == '778899'
    assert isbn_row['matches'][0]['ai_processing_permission'] == 'external_allowed'
    assert title_row['matched'] is True and title_row['match_basis'] == 'title_author'
    assert missing_row['matched'] is False and missing_row['matches'] == []

    # 6. Agent CLI verification: exact search, read, printed-page citation, and Bookshare deep link.
    monkeypatch.setenv('LIBRARY_PROJECT', project['id'])
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'antigravity')

    ctx = run(
        parser().parse_args([
            '--root', str(root),
            'agent', 'context',
            '--project', project['id'],
            '--agent-name', 'antigravity',
            '--json',
        ])
    )
    assert ctx['project']['id'] == project['id']

    search_out = run(
        parser().parse_args([
            '--root', str(root),
            'search', 'pine needles',
            '--with-context',
            '--json',
        ])
    )
    assert len(embed_calls) == after_third_count  # Agent search defaults to local exact search
    hit = search_out['direct'][0]
    assert hit['bookshare_reader_url'] == (
        'https://read.bookshare.org/?bookshareId=778899&href=text%2Fch1.html%23pg14'
    )

    read_out = run(parser().parse_args(['--root', str(root), 'read', hit['id'], '--json']))
    assert read_out['bookshare_reader_url'] == (
        'https://read.bookshare.org/?bookshareId=778899&href=text%2Fch1.html%23pg14'
    )
    page14_block = next(b for b in read_out['blocks'] if 'pine needles' in b['text'])
    assert page14_block['locator']['page'] == '14'

    cite_out = run(parser().parse_args(['--root', str(root), 'cite', hit['id'], '--json']))
    assert cite_out['locator']['rung'] == 'printed_page'
    assert cite_out['locator']['type'] == 'page'
    assert cite_out['locator']['value'] == '14–15'
    assert '14–15' in cite_out['full_note']
    assert 'bookshare.org' not in cite_out['full_note']
    assert 'bookshare.org' not in cite_out['short_note']
    assert 'bookshare.org' not in cite_out['bibliography']

    capsys.readouterr()
    wr = lib.project_work_record(project['id'])
    assert wr['verification']['valid'] is True
    assert len(wr['entries']) >= 3
    assert any(e.get('actor', {}).get('name') == 'antigravity' for e in wr['entries'])
    assert os.stat(original_epub).st_size == placed_bytes


def test_inspect_book_works_through_project_agents_skill_symlink(tmp_path):
    checkout = tmp_path / 'staged checkout'
    skill_dir = checkout / 'skills' / 'bookshare-download' / 'scripts'
    skill_dir.mkdir(parents=True)
    (skill_dir.parent / 'SKILL.md').write_text('bookshare-download\n', encoding='utf-8')
    linked_script = skill_dir / 'inspect_book.py'
    linked_script.write_text(INSPECT_BOOK_PATH.read_text(encoding='utf-8'), encoding='utf-8')

    agents_skills = checkout / '.agents' / 'skills'
    agents_skills.mkdir(parents=True)
    (agents_skills / 'bookshare-download').symlink_to(Path('../../skills/bookshare-download'), target_is_directory=True)

    book = _make_docx(tmp_path / 'Example.docx', [('Heading1', 'Shared paths'), (None, 'Invented sample text.')])
    before = _sha256(book)
    via_agents = agents_skills / 'bookshare-download' / 'scripts' / 'inspect_book.py'
    proc = subprocess.run([sys.executable, str(via_agents), str(book)], capture_output=True, text=True, check=True)
    payload = json.loads(proc.stdout)
    assert payload['read_only'] is True
    assert payload['all_selected_packages_valid'] is True
    assert payload['books'][0]['format'] == 'docx'
    assert _sha256(book) == before


def test_printed_page_readiness_requires_usable_labels_and_valid_targets(tmp_path):
    """Unusable placeholder labels, missing anchors, and non-spine targets must not report usable printed pages."""
    epub = tmp_path / 'unusable_pages.epub'
    nav = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        '<head><title>Nav</title></head><body>'
        '<nav epub:type="page-list"><ol>'
        '<li><a href="ch1.xhtml#missing">12</a></li>'
        '<li><a href="ch1.xhtml#p1">block 4</a></li>'
        '<li><a href="appendix.xhtml#p2">15</a></li>'
        '</ol></nav>'
        '</body></html>'
    )
    ch1 = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        '<head><title>Ch1</title></head><body>'
        '<span id="p1" epub:type="pagebreak" title="pdf page 3"/>'
        '<p id="para1">Signal smoke curled past the breakwater.</p>'
        '</body></html>'
    )
    appendix = (
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        '<head><title>Appendix</title></head><body><p id="p2">Non-spine content.</p></body></html>'
    )
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:title>Placeholder Labels</dc:title>'
        '<dc:creator>Elena Vance</dc:creator>'
        '<meta property="schema:accessibilityFeature">printPageNumbers</meta>'
        '</metadata>'
        '<manifest>'
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        '<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="app" href="appendix.xhtml" media-type="application/xhtml+xml"/>'
        '</manifest>'
        '<spine><itemref idref="ch1"/></spine>'
        '</package>'
    )
    with ZipFile(epub, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr('META-INF/container.xml', '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr('OEBPS/content.opf', opf)
        zf.writestr('OEBPS/nav.xhtml', nav)
        zf.writestr('OEBPS/ch1.xhtml', ch1)
        zf.writestr('OEBPS/appendix.xhtml', appendix)

    code, data = _run_inspector(epub)
    assert code == 0
    pp = data['books'][0]['printed_pages']
    assert pp['has_printed_pages'] is False
    assert pp['epub3_page_list']['entry_count'] == 3
    assert pp['epub3_page_list']['unresolved_anchor_count'] == 1
    assert pp['epub3_page_list']['usable_entry_count'] == 0
    assert pp['epub3_page_list']['sample_labels'] == []
    assert pp['inline_pagebreaks']['count'] == 1
    assert pp['inline_pagebreaks']['usable_count'] == 0
    assert pp['inline_pagebreaks']['sample_labels'] == []
    assert pp['sample_pages'] == []
    assert data['books'][0]['deep_link_readiness']['level'] == 'page_and_anchor'


def test_deep_link_readiness_filters_unsafe_hrefs_and_fragments(tmp_path):
    """Deep-link readiness must ignore unsafe spine hrefs and unsafe/oversized fragment IDs."""
    epub = tmp_path / 'unsafe_links.epub'
    long_id = 'x' * 520
    nav = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        '<head><title>Nav</title></head><body>'
        '<nav epub:type="page-list"><ol>'
        '<li><a href="good.xhtml#bad frag">10</a></li>'
        f'<li><a href="good.xhtml#{long_id}">11</a></li>'
        '</ol></nav>'
        '</body></html>'
    )
    good = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        '<head><title>Good</title></head><body>'
        '<span id="bad frag" epub:type="pagebreak" title="10"/>'
        f'<span id="{long_id}" epub:type="pagebreak" title="11"/>'
        '<p id="has%pct">Paragraph with invalid percent fragment.</p>'
        '</body></html>'
    )
    bad_href_doc = (
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        '<head><title>BadHref</title></head><body><p id="ok_inside_bad_file">Ignored file.</p></body></html>'
    )
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Unsafe Links</dc:title></metadata>'
        '<manifest>'
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        '<item id="good" href="good.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="bad" href="bad;name.xhtml" media-type="application/xhtml+xml"/>'
        '</manifest>'
        '<spine><itemref idref="good"/><itemref idref="bad"/></spine>'
        '</package>'
    )
    with ZipFile(epub, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr('META-INF/container.xml', '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr('OEBPS/content.opf', opf)
        zf.writestr('OEBPS/nav.xhtml', nav)
        zf.writestr('OEBPS/good.xhtml', good)
        zf.writestr('OEBPS/bad;name.xhtml', bad_href_doc)

    code, data = _run_inspector(epub)
    assert code == 0
    dl = data['books'][0]['deep_link_readiness']
    assert dl['opf_relative_spine_hrefs'] == ['good.xhtml']
    assert dl['anchor_coverage']['total_anchor_ids'] == 0
    assert dl['anchor_coverage']['pagebreaks_with_id_count'] == 0
    assert dl['anchor_coverage']['page_list_resolved_anchor_count'] == 0
    assert dl['level'] == 'chapter_only'


def test_summarize_printed_pages_keeps_mechanism_sample_labels_separate():
    """Multi-package aggregation must not copy combined sample_pages into absent mechanisms."""
    inspector = _load_inspect_book()
    summary = inspector._summarize_printed_pages([
        {
            'printed_pages': {
                'has_printed_pages': True,
                'sources': ['epub3_page_list'],
                'epub3_page_list': {
                    'present': True, 'non_spine_nav': False, 'nav_members': ['nav.xhtml'],
                    'entry_count': 1, 'resolved_spine_entry_count': 1,
                    'resolved_anchor_count': 1, 'valid_anchor_count': 1,
                    'unresolved_anchor_count': 0, 'usable_entry_count': 1,
                    'sample_labels': ['11'],
                },
                'inline_pagebreaks': {
                    'present': False, 'count': 0, 'with_id_count': 0,
                    'with_label_count': 0, 'usable_count': 0, 'sample_labels': [],
                },
                'ncx_page_list': {
                    'present': False, 'ncx_members': [], 'entry_count': 0,
                    'resolved_spine_entry_count': 0, 'resolved_anchor_count': 0,
                    'valid_anchor_count': 0, 'usable_entry_count': 0, 'sample_labels': [],
                },
                'opf_accessibility': {'accessibility_features': [], 'has_print_page_numbers': False, 'page_break_sources': []},
                'sample_pages': ['11'],
            }
        },
        {
            'printed_pages': {
                'has_printed_pages': True,
                'sources': ['ncx_page_list'],
                'epub3_page_list': {
                    'present': False, 'non_spine_nav': False, 'nav_members': [],
                    'entry_count': 0, 'resolved_spine_entry_count': 0,
                    'resolved_anchor_count': 0, 'valid_anchor_count': 0,
                    'unresolved_anchor_count': 0, 'usable_entry_count': 0, 'sample_labels': [],
                },
                'inline_pagebreaks': {
                    'present': False, 'count': 0, 'with_id_count': 0,
                    'with_label_count': 0, 'usable_count': 0, 'sample_labels': [],
                },
                'ncx_page_list': {
                    'present': True, 'ncx_members': ['toc.ncx'], 'entry_count': 1,
                    'resolved_spine_entry_count': 1, 'resolved_anchor_count': 1,
                    'valid_anchor_count': 1, 'usable_entry_count': 1, 'sample_labels': ['22'],
                },
                'opf_accessibility': {'accessibility_features': [], 'has_print_page_numbers': False, 'page_break_sources': []},
                'sample_pages': ['22'],
            }
        },
    ])
    assert summary['epub3_page_list']['sample_labels'] == ['11']
    assert summary['ncx_page_list']['sample_labels'] == ['22']
    assert summary['inline_pagebreaks']['sample_labels'] == []
    assert summary['sample_pages'] == ['11', '22']
