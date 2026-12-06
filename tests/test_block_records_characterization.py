"""Byte-identical characterization suite across every block-record consumer.

Builds a deterministic synthetic multi-book library (EPUB with printed page
markers, Bookshare boilerplate, nested headings, images, captions, and owned
endnotes; plus a split-file DOCX volume with tables, segments, and curation)
and verifies that search results, passage reads, reading units, citations,
selections, review contexts, historical extents, section-identity migration,
and pilot query mapping produce byte-identical canonical JSON.
"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import re
from xml.sax.saxutils import escape
from zipfile import ZipFile, ZipInfo

from book_library import pilot, structure
from book_library.service import Library

# Per-surface (utf8_byte_length, sha256) captured on the canonical synthetic library.
# Updated for EXTRACT_VERSION='3' (`doc-pagelist`/NCX page-list support), citation locator
# ladder fields (`rung`, `origin_label`, `ladder_reason`), `standard_reference` schema support,
# structured quotation receipts on selection payloads, explicit ladder warnings, and
# navigation-only `bookshare_reader_url` links on Bookshare search/read/contents/unit surfaces;
# all underlying block records, passages, citations, review payloads, and evidence spans
# remain byte-identical.
EXPECTED_SURFACE_DIGESTS: dict[str, tuple[int, str]] = {
    'cite_epub_passage': (6181, 'e7ae96e3cec578acf8af65000b7e6263955347e2507572dbe8a23caa078a702b'),
    'cite_psalm_commentary': (8052, '505f23bef218bda255486cf4fdc25611a8de494a880141d34120dab82cf441e6'),
    'cite_psalm_mixed': (17279, 'a3678bd7f0a4f5a05df6fae8ad4668b30d11e3d9dd2c9f971ea9e76c6f9bd960'),
    'cite_psalm_scripture': (5158, '1eb91077416586e919144571a721ab731267e5117d52bb9a3f35d85a978749fc'),
    'cite_selection_narrow': (8442, 'd8892e60db213005fa1543f1ba86da2638f3b9f151d3047fc5360fc2e4e6af23'),
    'cite_selection_span': (10984, '55ea0f6f3bb87e57c73f51b77e992059ea765e1be647d6ed7bf58251d1b27b7c'),
    'cite_unit_ch1': (6582, '4cec313de4ad4ca26fa4ccf8430df2a2c14a61af528537ee15a0fbbcebf7236f'),
    'contents_epub': (15502, '3eee4dfc87e80bb45366bdffd2c6977f691ea2ce1d27adb5b61b5e37b3531d7c'),
    'historical_cite': (6338, 'eb71802422d6ebdca1fddc99462c95259fd29ac3405333914764e23f1917f850'),
    'historical_read': (4410, '223607190eaf753adf8fddb9aa920e2bd9660e5806893b6e007c5ec1e78ebb16'),
    'migrated_registry': (1466, '3b13c285c8fabb578d093f52e8a89982ff25d9f6710dea162c55318ea781a0c6'),
    'pilot_mapped': (1934, '8794107fa22502dc55f831acb1e45eac6ffbabd355837d518fd30ea50db6f0b1'),
    'read_epub_context': (5467, '713489c1a071ecb629e0fc4b7a53fd5039120dafcd6122257708ba51010eb904'),
    'read_epub_fragment': (3499, 'e5841dcb0ff3afd2eb502be23e4eb62a80102d8a9cfc5515de1d6490786fe75b'),
    'read_psalm_segmented': (6301, '09f10cc4a99cd95788b1eb8696268dbdc228220097ccf70eea9cb8647617662b'),
    'read_split_continuation': (8026, 'b34bd8c00ea01a597265078aaff9493803f13aafdae157f5e477da1f0788a1d9'),
    'read_table': (5719, 'e612b31719901d7dc38a7dfc72a2c3bd5eba78adb02f071d98703a968b3ff389'),
    'read_unit_full': (15856, '74a3b5d1dba9d9f3f0ea078b8226d619de0601405877735c6849d5033fc29370'),
    'read_unit_match': (15906, '068ac4d64d55b67c612cc3fd5a008d1103e49142703e61395e483511fc52f1d8'),
    'read_unit_pagebreak': (15864, 'b582d9f17826f9b065f7bd59888fa6d6ccd4bdeed9f8136123743c302e8cab7e'),
    'read_unit_paged': (13571, '5141aa9bf50d8ed123ce76e55492be7ecfb75c5de6f77462d3efc41df1dc56f2'),
    'review_docx_work': (34659, '2bec36643fc943b785b6cc3b49eecfe33869c83df4ba02f8e33ec44efab98949'),
    'review_passage': (24563, '1144d529e70bfb96535ddbff32bcda71e44887f5b4aab976d334bb380f879822'),
    'review_section': (40471, 'e24dbb1d542595143be17af30b5ade54fced0d7f965f83537c43f1b95b1e1c02'),
    'review_work': (37282, 'fa9383e796203f0292ab96cf4c49efcc22c1eb204188aae3a111ad9befb23f67'),
    'search_harbor': (5617, '86d086e71fc7603d11f27954c0464a3e4e5d9edc0a65363b1fc89126c9355e62'),
    'search_lantern': (4331, 'b296998c35f900d751e75a280de77ef8f95cf610de661946783934cf44ea652b'),
    'search_scripture': (2644, '8b7aae5fa39ad84e4c6dbc30c0b7399157573c389d857f9d171f972f61924c05'),
    'search_split': (4028, '735a06eabcddf9b9902fb43129e4d4e7d46d6f35f39306da830f297b33706d71'),
    'search_table': (4758, '910cab019396fb7f88b552637dfbdbd92364ad879a1a2fc49d4d61c8c2999230'),
    'selection_span': (6872, 'e8ad55f0fcaa06524b7f312a65d814c3fc4c4b4ce9168f245c8918b2408ee45f'),
}

W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
ZIP_TIMESTAMP = (2025, 1, 1, 0, 0, 0)
TINY_PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
)

_ID_PREFIXES = (
    'work',
    'edition',
    'volume',
    'acquisition',
    'file',
    'person',
    'section',
    'gen',
    'edit',
    'block',
    'passage',
    'unit',
    'outline',
    'selection',
    'receipt',
    'citation',
    'extent',
)
_ID_RE = re.compile(r'\b(' + '|'.join(_ID_PREFIXES) + r')_[0-9a-f]{20,24}\b')
_ANCHOR_RE = re.compile(r'\b(anchor|section_signature)_[0-9a-f]{24}\b')
_ISO_TS_RE = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:\+00:00|Z)')
_VOLATILE_HASH_KEYS = frozenset({'revision', 'book_revision', 'source_fingerprint', 'source_signature'})


def _write_deterministic_zip(path: Path, members: dict[str, str | bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, 'w') as archive:
        for name, content in members.items():
            info = ZipInfo(name, date_time=ZIP_TIMESTAMP)
            archive.writestr(info, content.encode('utf-8') if isinstance(content, str) else content)
    return path


def _synthetic_epub(
    path: Path,
    documents: dict[str, str],
    spine: list[str],
    extra_members: dict[str, bytes] | None = None,
) -> Path:
    items = ''.join(
        f'<item id="d{i}" href="{name}" media-type="application/xhtml+xml"/>'
        for i, name in enumerate(documents)
    )
    extra_manifest = ''.join(
        f'<item id="m{i}" href="{name.removeprefix("EPUB/")}" media-type="image/png"/>'
        for i, name in enumerate(extra_members or {})
    )
    name_ids = {name: f'd{i}' for i, name in enumerate(documents)}
    refs = ''.join(f'<itemref idref="{name_ids[name]}"/>' for name in spine)
    members: dict[str, str | bytes] = {
        'mimetype': 'application/epub+zip',
        'META-INF/container.xml': (
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="EPUB/package.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>'
        ),
        'EPUB/package.opf': (
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:title>Harbor Acoustics and Signals</dc:title>'
            '<dc:creator>Hannah Lindqvist</dc:creator>'
            '</metadata>'
            f'<manifest>{items}{extra_manifest}</manifest>'
            f'<spine>{refs}</spine></package>'
        ),
    }
    for name, body in documents.items():
        members['EPUB/' + name] = (
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            '<head><title>Synthetic Fixture</title></head>'
            f'<body>{body}</body></html>'
        )
    if extra_members:
        members.update(extra_members)
    return _write_deterministic_zip(path, members)


def _synthetic_docx(path: Path, elements: list[str | tuple[str, str] | list[list[str]]]) -> Path:
    body_parts = []
    for item in elements:
        if isinstance(item, list):
            rows_xml = []
            for row in item:
                cells_xml = ''.join(
                    f'<w:tc><w:p><w:r><w:t xml:space="preserve">{escape(cell)}</w:t></w:r></w:p></w:tc>'
                    for cell in row
                )
                rows_xml.append(f'<w:tr>{cells_xml}</w:tr>')
            body_parts.append(f'<w:tbl>{"".join(rows_xml)}</w:tbl>')
        else:
            style, text = item if isinstance(item, tuple) else ('', item)
            props = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ''
            runs = '<w:br/>'.join(
                f'<w:t xml:space="preserve">{escape(line)}</w:t>' for line in text.split('\n')
            )
            body_parts.append(f'<w:p>{props}<w:r>{runs}</w:r></w:p>')
    members: dict[str, str | bytes] = {
        '[Content_Types].xml': (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '</Types>'
        ),
        'word/document.xml': f'<w:document xmlns:w="{W}"><w:body>{"".join(body_parts)}</w:body></w:document>',
        'word/styles.xml': (
            f'<w:styles xmlns:w="{W}">'
            '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/>'
            '<w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
            '</w:styles>'
        ),
    }
    return _write_deterministic_zip(path, members)


def build_synthetic_library(root: Path) -> tuple[Library, dict[str, Path]]:
    """Construct a rich deterministic synthetic library inside ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    (root / '.catalog').mkdir(exist_ok=True)

    epub_path = _synthetic_epub(
        root / 'Harbor Acoustics' / 'harbor-acoustics.epub',
        {
            'front.xhtml': (
                '<p>NOTICE</p>'
                '<p>This synthetic Bookshare accessible export wrapper precedes source content.</p>'
                '<p>Begin Content</p>'
                '<p>Harbor Acoustics and Signals</p>'
                '<p>Second Edition. Published by Meridian Academic Press, 2024.</p>'
                '<p>Copyright © 2024 Hannah Lindqvist. ISBN 978-0-12345-678-9.</p>'
            ),
            'ch1.xhtml': (
                '<h1 id="ch1">Chapter 1: Harbor Acoustics</h1>'
                '<span epub:type="pagebreak" id="p12" title="12"/>'
                '<p id="p12a">Coastal bells carried clear acoustic signals across the winter fog'
                '<a epub:type="noteref" href="notes.xhtml#fn1">1</a> '
                'long before automated beacons were installed along the northern pier.</p>'
                '<h2 id="ch1s1">Acoustic Resonance</h2>'
                '<span epub:type="pagebreak" id="p13" title="13"/>'
                '<figure><img src="fig1.png" alt="Synthetic harbor bell diagram"/>'
                '<figcaption>Figure 1. Acoustic bell profile measured at dawn.</figcaption></figure>'
                '<p id="p13a">Repeated harbor bell measurements showed how tide height shifted resonance '
                'across the limestone breakwater. Careful observers logged wind direction, air temperature, '
                'and audible carry distances during every misty watch from November through March, comparing '
                'brass castings with iron chimes across three sheltered coves along the eastern channel.</p>'
                '<p id="p13b">Community keepers preserved these notebooks as shared maritime evidence.</p>'
            ),
            'ch2.xhtml': (
                '<h1 id="ch2">Chapter 2: Lantern Signals</h1>'
                '<span epub:type="pagebreak" id="p24" title="24"/>'
                '<p id="p24a">Lantern signals answered the harbor bell when squalls masked the acoustic tone.</p>'
                '<p id="p24b">Keepers recorded shared memory of every storm crossing in the station ledger.</p>'
            ),
            'notes.xhtml': (
                '<h1 id="notes">Notes</h1>'
                '<span epub:type="pagebreak" id="p98" title="98"/>'
                '<aside epub:type="footnote" id="fn1">'
                '<p>Note 1: Early harbor bell measurements come from the 1894 station register.</p>'
                '</aside>'
            ),
        },
        ['front.xhtml', 'ch1.xhtml', 'ch2.xhtml', 'notes.xhtml'],
        extra_members={'EPUB/fig1.png': TINY_PNG},
    )

    part1 = _synthetic_docx(
        root / 'Collected Studies' / '001-part.docx',
        [
            'Collected Studies in Maritime Memory. Edited by Tomas Rivera. Copyright © 2023 Harbor Press.',
            ('Heading1', 'Psalm 107:23–30'),
            'Synthetic scripture fixture verse: mariners launched timber vessels across deep tidewater currents.',
            '   ',
            'The maritime psalm frames storm and calm as an occasion for communal gratitude.',
            ('Heading1', 'Reflections on Memory'),
            'Memory in coastal communities relies on shared song and documented notebooks.',
        ],
    )
    part2 = _synthetic_docx(
        root / 'Collected Studies' / '002-part.docx',
        [
            'Split-part notebooks continue the coastal memory argument without losing source order.',
            ('Heading1', 'Closing Survey'),
            'Lantern keepers compared winter visibility tables across neighboring ports.',
            [['Term', 'Meaning'], ['Beacon', 'Coastal guiding light']],
        ],
    )

    catalog = {
        'books': [
            {
                'title': 'Harbor Acoustics and Signals',
                'author': 'Hannah Lindqvist',
                'folder': str(epub_path.parent),
                'bookshare_id': '9000001',
                'publisher': 'Meridian Academic Press',
                'publication_year': '2024',
                'edition': 'Second Edition',
                'isbn': '978-0-12345-678-9',
                'files': [{'path': str(epub_path), 'name': epub_path.name, 'format': 'epub'}],
            },
            {
                'title': 'Collected Studies in Maritime Memory',
                'author': 'Tomas Rivera',
                'editors': ['Tomas Rivera'],
                'folder': str(part1.parent),
                'bookshare_id': '9000002',
                'publisher': 'Harbor Press',
                'publication_year': '2023',
                'files': [
                    {'path': str(part1), 'name': part1.name, 'format': 'docx', 'sequence': 0},
                    {'path': str(part2), 'name': part2.name, 'format': 'docx', 'sequence': 1},
                ],
            },
        ]
    }
    (root / '.catalog' / 'library.json').write_text(json.dumps(catalog), encoding='utf-8')

    lib = Library(root)
    lib.sync(semantic=False)

    # Apply realistic durable curation (book bibliography, profile, passage segments).
    books_by_title = {book['title']: book for book in lib.books()}
    epub_work = books_by_title['Harbor Acoustics and Signals']
    docx_work = books_by_title['Collected Studies in Maritime Memory']

    lib.annotate(
        epub_work['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'Harbor Acoustics and Signals',
                'short_title': 'Harbor Acoustics',
                'authors': [{'given': 'Hannah', 'family': 'Lindqvist'}],
                'publisher': 'Meridian Academic Press',
                'year': '2024',
                'edition': '2nd ed.',
                'format': 'EPUB',
            },
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Verified against synthetic copyright page.',
        },
    )
    lib.annotate(
        epub_work['id'],
        {
            'field': 'profile',
            'value': {'subjects': ['memory', 'acoustics'], 'forms': ['monograph']},
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Synthetic book profile.',
        },
    )
    lib.annotate(
        docx_work['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'Collected Studies in Maritime Memory',
                'short_title': 'Maritime Memory',
                'authors': [],
                'editors': [{'given': 'Tomas', 'family': 'Rivera'}],
                'publisher': 'Harbor Press',
                'year': '2023',
                'format': 'Bookshare Word edition',
            },
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Verified against synthetic title page.',
        },
    )

    psalm_hit = lib.search('timber vessels', engine='exact')['direct'][0]
    psalm_read = lib.read(psalm_hit['id'], context=0)
    nonblank_blocks = [b for b in psalm_read['blocks'] if b['text'].strip()]
    scripture_block = next(b for b in nonblank_blocks if 'timber vessels' in b['text'])
    commentary_block = next(b for b in nonblank_blocks if 'communal gratitude' in b['text'])
    heading_block = nonblank_blocks[0]
    lib.annotate(
        psalm_hit['id'],
        {
            'field': 'segments',
            'value': [
                {
                    'first_block_id': heading_block['id'],
                    'last_block_id': scripture_block['id'],
                    'text_type': 'scripture',
                    'attribution': 'Synthetic Standard Version (Fixture)',
                    'bibliography': {
                        'type': 'scripture',
                        'scripture_scope': 'text_only',
                        'bible_translation': 'Synthetic Standard Version',
                        'bible_translation_short': 'SSV',
                        'locator': {
                            'type': 'verse',
                            'value': 'Psalm 107:23–30',
                            'verified': True,
                            'evidence': 'Verified in synthetic fixture.',
                        },
                    },
                },
                {
                    'first_block_id': commentary_block['id'],
                    'last_block_id': commentary_block['id'],
                    'text_type': 'commentary',
                    'attribution': 'Nora Vance',
                    'bibliography': {
                        'type': 'chapter',
                        'title': 'Storm and Calm in Psalm 107',
                        'authors': [{'given': 'Nora', 'family': 'Vance'}],
                    },
                },
            ],
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Synthetic passage splits scripture from commentary.',
        },
    )
    lib.sync(semantic=False)
    return lib, {'epub': epub_path, 'part1': part1, 'part2': part2}


def collect_characterization_payload(root: Path, monkeypatch=None) -> dict:
    """Exercise every block-record consumer and return a JSON-serializable dict."""
    lib, _ = build_synthetic_library(root)

    books = lib.books()
    books_by_title = {book['title']: book for book in books}
    epub_work_id = books_by_title['Harbor Acoustics and Signals']['id']
    docx_work_id = books_by_title['Collected Studies in Maritime Memory']['id']

    # 1. Search (exact, multi-file, filtered by segment text_type, reading-unit targets).
    search_harbor = lib.search('harbor bell measurements', engine='exact')
    search_lantern = lib.search('lantern signals', engine='exact')
    search_scripture = lib.search('timber vessels', filters={'text_type': 'scripture'}, engine='exact')
    search_split = lib.search('split-part notebooks', engine='exact')
    search_table = lib.search('coastal guiding light', engine='exact')

    epub_hit = search_harbor['direct'][0]
    psalm_hit = search_scripture['direct'][0]
    split_hit = search_split['direct'][0]
    table_hit = search_table['direct'][0]

    # 2. Passage reading (with context, fragment/offset, images/captions, tables, and segments).
    read_epub_context = lib.read(epub_hit['id'], context=2)
    read_epub_fragment = lib.read(epub_hit['id'], context=1, offset=25, max_chars=500)
    read_psalm_segmented = lib.read(psalm_hit['id'], context=1)
    read_split_continuation = lib.read(split_hit['id'], context=1)
    read_table = lib.read(table_hit['id'], context=1)

    # 3. Outline & reading units (notes, match ranges, pagebreak anchor, cursor paging).
    contents_epub = lib.contents(epub_work_id)
    ch1_node = next(n for n in contents_epub['nodes'] if 'Harbor Acoustics' in n['title'])
    ch1_unit_id = ch1_node['unit_id']
    ch1_section_id = ch1_node['section_id']

    read_unit_full = lib.read_unit(ch1_unit_id)
    read_unit_paged = lib.read_unit(ch1_unit_id, cursor=0, max_chars=500)
    read_unit_match = lib.read_unit(
        ch1_unit_id,
        match={
            'passage_id': epub_hit['id'],
            'start': epub_hit['excerpt_start'],
            'end': epub_hit['excerpt_end'],
        },
    )

    # Resolve a real pagebreak block ID in ch1 for pagebreak anchor redirection.
    with lib._db() as db:
        pagebreak_row = db.execute(
            "SELECT b.id FROM unit_blocks ub JOIN blocks b ON b.id=ub.block_id "
            "WHERE ub.unit_id=? AND b.text='13' ORDER BY ub.ordinal LIMIT 1",
            (ch1_unit_id,),
        ).fetchone()
    assert pagebreak_row is not None
    read_unit_pagebreak = lib.read_unit(ch1_unit_id, anchor=pagebreak_row['id'])

    # 4. Citations (passage, segmented components, unit, selections across pages and narrow page).
    cite_epub_passage = lib.cite(epub_hit['id'])
    cite_psalm_mixed = lib.cite(psalm_hit['id'])
    first_segment_id = psalm_hit['segments'][0]['segment_id']
    second_segment_id = psalm_hit['segments'][1]['segment_id']
    cite_psalm_scripture = lib.cite(psalm_hit['id'], segment_id=first_segment_id)
    cite_psalm_commentary = lib.cite(psalm_hit['id'], segment_id=second_segment_id)
    cite_unit_ch1 = lib.cite_unit(ch1_unit_id)

    p12_block = next(b for b in read_unit_full['blocks'] if 'Coastal bells carried' in b['text'])
    p13_block = next(b for b in read_unit_full['blocks'] if 'Community keepers preserved' in b['text'])
    p12_index = read_unit_full['blocks'].index(p12_block)
    p13_index = read_unit_full['blocks'].index(p13_block)
    span_blocks = [
        b for b in read_unit_full['blocks'][p12_index:p13_index + 1] if b['text'].strip()
    ]
    span_ranges = []
    for idx, blk in enumerate(span_blocks):
        start_pos = 8 if idx == 0 else 0
        end_pos = len(blk['text']) - 5 if idx == len(span_blocks) - 1 else len(blk['text'])
        span_ranges.append({'block_id': blk['id'], 'start': start_pos, 'end': end_pos})
    created_span = lib.create_selection(ch1_unit_id, span_ranges)
    fetched_span = lib.selection(created_span['id'])
    cite_selection_span = lib.cite_selection(created_span['id'])

    narrow_selection = lib.create_selection(
        ch1_unit_id,
        [{'block_id': p13_block['id'], 'start': 0, 'end': len(p13_block['text'])}],
    )
    cite_selection_narrow = lib.cite_selection(narrow_selection['id'])

    # 5. Review contexts (work, section, and passage scopes — exercises _publication_evidence too).
    review_work = lib.review_context(epub_work_id)
    review_section = lib.review_context(ch1_section_id)
    review_passage = lib.review_context(psalm_hit['id'])
    review_docx_work = lib.review_context(docx_work_id)

    # 6. Pilot anchor mapping (block lookup by file_id + source ordinal + global_ordinal).
    pilot_mapped = pilot.map_queries(
        lib,
        [
            {
                'id': 'q_harbor_bell',
                'kind': 'direct',
                'query': 'harbor bell measurements',
                'bookshare_id': '9000001',
                'file_name_contains': 'harbor-acoustics.epub',
                'ordinal_ranges': [[7, 13]],
                'expected_image_refs': [{'member': 'EPUB/fig1.png', 'caption_ordinals': [11]}],
            }
        ],
    )

    # 7. Section-identity migration from existing generation blocks when registry file is absent.
    registry_path = lib.state / 'section-identities.json'
    saved_registry = registry_path.read_text(encoding='utf-8')
    try:
        registry_path.unlink()
        lib._prepare_section_registry()
        migrated_registry = sorted(
            (
                {k: v for k, v in rec.items() if k != 'created_at'}
                for rec in lib._section_registry['records'].values()
            ),
            key=lambda rec: (
                books_by_title['Harbor Acoustics and Signals']['id'] != rec['work_id'],
                rec['title'],
                rec['origin'],
            ),
        )
    finally:
        registry_path.write_text(saved_registry, encoding='utf-8')

    # 8. Historical extent recovery across resegmentation (passage_history.snapshot + resolve).
    prepare_original = structure.prepare_work

    def _split_lantern_chapter(library, work, files, extractions):
        for extraction in extractions.values():
            for blk in extraction['blocks']:
                if 'Keepers recorded shared memory' in blk['text']:
                    blk.update(kind='heading', level=1, heading_path=[blk['text']])
        return prepare_original(library, work, files, extractions)

    old_lantern_hit = search_lantern['direct'][0]
    if monkeypatch is not None:
        with monkeypatch.context() as scoped:
            scoped.setattr(structure, 'prepare_work', _split_lantern_chapter)
            lib.sync(rebuild=True, semantic=False)
    else:
        structure.prepare_work = _split_lantern_chapter
        try:
            lib.sync(rebuild=True, semantic=False)
        finally:
            structure.prepare_work = prepare_original
    historical_read_result = lib.read(old_lantern_hit['id'], context=1)
    historical_cite_result = lib.cite(old_lantern_hit['id'])

    return {
        # Ordered book list anchors deterministic canonical ID assignment for works/files first.
        'books': books,
        'search_harbor': search_harbor,
        'search_lantern': search_lantern,
        'search_scripture': search_scripture,
        'search_split': search_split,
        'search_table': search_table,
        'read_epub_context': read_epub_context,
        'read_epub_fragment': read_epub_fragment,
        'read_psalm_segmented': read_psalm_segmented,
        'read_split_continuation': read_split_continuation,
        'read_table': read_table,
        'contents_epub': contents_epub,
        'read_unit_full': read_unit_full,
        'read_unit_paged': read_unit_paged,
        'read_unit_match': read_unit_match,
        'read_unit_pagebreak': read_unit_pagebreak,
        'cite_epub_passage': cite_epub_passage,
        'cite_psalm_mixed': cite_psalm_mixed,
        'cite_psalm_scripture': cite_psalm_scripture,
        'cite_psalm_commentary': cite_psalm_commentary,
        'cite_unit_ch1': cite_unit_ch1,
        'selection_span': fetched_span,
        'cite_selection_span': cite_selection_span,
        'cite_selection_narrow': cite_selection_narrow,
        'review_work': review_work,
        'review_section': review_section,
        'review_passage': review_passage,
        'review_docx_work': review_docx_work,
        'pilot_mapped': pilot_mapped,
        'migrated_registry': migrated_registry,
        'historical_read': historical_read_result,
        'historical_cite': historical_cite_result,
    }


def canonicalize_payload(payload: dict, root: Path) -> bytes:
    """Normalize only ephemeral run values (root path, timestamps, random IDs).

    Content hashes, file SHA-256 digests, text, locations, locators, citation
    notes, previews, ranges, warnings, and structure stay verbatim.
    """
    root_str = str(root.resolve())
    id_map: dict[str, str] = {}
    counts: dict[str, int] = {}

    def replace_id(match: re.Match[str]) -> str:
        raw = match.group(0)
        if raw not in id_map:
            prefix = match.group(1)
            counts[prefix] = counts.get(prefix, 0) + 1
            id_map[raw] = f'<{prefix}:{counts[prefix]}>'
        return id_map[raw]

    def replace_text(text: str) -> str:
        text = text.replace(root_str, '<LIBRARY_ROOT>')
        text = _ISO_TS_RE.sub('<TIMESTAMP>', text)
        text = _ID_RE.sub(replace_id, text)
        text = _ANCHOR_RE.sub(lambda m: f'<{m.group(1)}>', text)
        return text

    # Seed work/file IDs in deterministic title + file-sequence order so maps keyed
    # by file_id (e.g., source_hashes, source_fingerprints) sort identically every run.
    for book in payload.get('books', []):
        replace_text(book.get('id', ''))
        for file_rec in book.get('files', []):
            replace_text(file_rec.get('id', ''))

    def normalize(value, key: str | None = None):
        if isinstance(value, dict):
            entries = []
            for k, v in value.items():
                nk = replace_text(k)
                entries.append((nk, k, v))
            entries.sort(key=lambda item: item[0])
            return {nk: normalize(v, raw_k) for nk, raw_k, v in entries}
        if isinstance(value, list):
            items = [normalize(item) for item in value]
            if key == 'source_files' and all(isinstance(i, str) for i in items):
                return sorted(items)
            return items
        if isinstance(value, str):
            if key in _VOLATILE_HASH_KEYS and re.fullmatch(r'[0-9a-f]{64}', value):
                return f'<{key}_sha256>'
            return replace_text(value)
        if isinstance(value, int) and key == 'mtime_ns':
            return 0
        return value

    # Traverse in explicit key order so canonical IDs are assigned deterministically.
    ordered_result = {}
    for top_key, top_val in payload.items():
        if top_key == 'books':
            continue
        ordered_result[top_key] = normalize(top_val, top_key)
    return (json.dumps(ordered_result, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8')


def test_block_record_consumers_are_byte_identical(tmp_path, monkeypatch):
    """Search, reading, units, citations, review, history, and pilot outputs match the golden bytes."""
    root = tmp_path / 'books'
    payload = collect_characterization_payload(root, monkeypatch=monkeypatch)
    canonical = json.loads(canonicalize_payload(payload, root))

    actual_digests = {}
    for surface in sorted(canonical):
        encoded = json.dumps(
            canonical[surface], ensure_ascii=False, sort_keys=True, separators=(',', ':')
        ).encode('utf-8')
        actual_digests[surface] = (len(encoded), hashlib.sha256(encoded).hexdigest())

    assert actual_digests == EXPECTED_SURFACE_DIGESTS

    # Explicit behavioral sanity checks confirming every major feature was exercised.
    assert any(blk.get('note_links') for blk in canonical['read_unit_full']['blocks'])
    assert any(blk.get('image_refs') for blk in canonical['read_unit_full']['blocks'])
    assert any(blk.get('cells') for blk in canonical['read_table']['blocks'])
    assert canonical['cite_selection_span']['locator']['value'] == '12–13'
    assert canonical['cite_selection_narrow']['locator']['value'] == '13'
    assert canonical['cite_unit_ch1']['locator']['source_labels'] == ['12', '13', '98']
    assert canonical['pilot_mapped'][0]['expected_caption_passage_ids']
    assert canonical['review_work']['target']['preview'].startswith('Harbor Acoustics and Signals')
    assert canonical['review_section']['target']['preview'].startswith('Coastal bells carried')
    assert canonical['review_passage']['target']['preview'].startswith('Synthetic scripture fixture verse:')
    assert canonical['historical_read']['passage']['text']
    assert len(canonical['migrated_registry']) == 9


def test_review_fingerprints_and_content_hashes_are_well_formed(tmp_path):
    """Verify normalized volatile fields still have exact SHA-256 format and stable content hashes."""
    root = tmp_path / 'books'
    lib, _ = build_synthetic_library(root)
    work_id = lib.books()[0]['id']
    ctx = lib.review_context(work_id)
    for key in ('revision', 'book_revision', 'source_fingerprint'):
        assert re.fullmatch(r'[0-9a-f]{64}', ctx[key]), f'Unexpected digest format for {key}'
    assert ctx['evidence']
    assert all(re.fullmatch(r'[0-9a-f]{64}', item['content_hash']) for item in ctx['evidence'])
    # Re-reading the same unmodified library yields identical raw bytes including all hashes.
    first_raw = json.dumps(ctx, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    second_raw = json.dumps(
        lib.review_context(work_id), ensure_ascii=False, sort_keys=True, separators=(',', ':')
    ).encode('utf-8')
    assert first_raw == second_raw
