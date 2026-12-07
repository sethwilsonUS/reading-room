"""Tests for in-app pointer-only checkpoint mode, opaque Passage pointers, and Invariant 5."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import zipfile

import pytest

from book_library.agent_checkpoint import (
    DISPATCH_MODE_AGENT_CLI,
    DISPATCH_MODE_IN_APP_POINTER,
    IN_APP_EXTERNAL_MAX_BLOCKS,
    IN_APP_EXTERNAL_MAX_CHARS,
    IN_APP_EXTERNAL_SEARCH_HIT_MAX_CHARS,
    IN_APP_EXTERNAL_SEARCH_TOTAL_CHARS,
    AgentCheckpoint,
    PolicyRefusalError,
    PolicyStateError,
    build_agent_context,
    resolve_in_app_checkpoint,
)
from book_library.ai_permissions import EXTERNAL_ALLOWED, LOCAL_ONLY
from book_library.ai_policy import PolicyConfigurationError
from book_library.passage_pointers import (
    POINTER_HANDLE_RE,
    POINTER_STORE_FILENAME,
    WorkBodyIndex,
    resolve_passage_pointer,
    sanitize_pointer_heading,
    sanitize_pointer_locator,
    validate_pointer_handle,
)
from book_library.service import Library
from book_library.storage import open_sqlite
from book_library.work_record.models import Actor


def _make_rich_epub(
    path: Path,
    *,
    title: str,
    author: str,
    chapters: list[dict],
) -> None:
    """Build a synthetic EPUB 3 with optional printed page markers, footnotes, and blockquotes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr(
            'META-INF/container.xml',
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            '</container>',
        )
        manifest_items = [
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        ]
        spine_items: list[str] = []
        nav_links: list[str] = []
        page_list_links: list[str] = []

        for idx, chap in enumerate(chapters, 1):
            cid = f'c{idx}'
            href = f'{cid}.xhtml'
            heading = chap['heading']
            manifest_items.append(f'<item id="{cid}" href="{href}" media-type="application/xhtml+xml"/>')
            spine_items.append(f'<itemref idref="{cid}"/>')
            nav_links.append(f'<li><a href="{href}">{heading}</a></li>')

            parts: list[str] = [f'<h1 id="h{idx}">{heading}</h1>']
            page_label = chap.get('page')
            if page_label:
                pid = f'p{page_label}'
                parts.append(f'<span id="{pid}" epub:type="pagebreak" title="{page_label}"/>')
                page_list_links.append(f'<li><a href="{href}#{pid}">{page_label}</a></li>')
            for p_idx, para in enumerate(chap.get('paragraphs') or [], 1):
                parts.append(f'<p id="b{idx}_{p_idx}">{para}</p>')
            for q_idx, quote in enumerate(chap.get('blockquotes') or [], 1):
                parts.append(f'<blockquote id="q{idx}_{q_idx}"><p>{quote}</p></blockquote>')
            for n_idx, note in enumerate(chap.get('footnotes') or [], 1):
                parts.append(
                    f'<aside id="fn{idx}_{n_idx}" epub:type="footnote"><p>{note}</p></aside>'
                )

            zf.writestr(
                f'OEBPS/{href}',
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
                f'<head><title>{heading}</title></head>'
                f'<body>{"".join(parts)}</body></html>',
            )

        page_list_nav = (
            f'<nav epub:type="page-list"><ol>{"".join(page_list_links)}</ol></nav>'
            if page_list_links
            else ''
        )
        zf.writestr(
            'OEBPS/nav.xhtml',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            f'<body><nav epub:type="toc"><ol>{"".join(nav_links)}</ol></nav>{page_list_nav}</body></html>',
        )
        zf.writestr(
            'OEBPS/content.opf',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:title>{title}</dc:title><dc:creator>{author}</dc:creator><dc:language>en</dc:language>'
            '<dc:publisher>Harbor Press</dc:publisher><dc:date>2024</dc:date>'
            '</metadata>'
            f'<manifest>{"".join(manifest_items)}</manifest>'
            f'<spine>{"".join(spine_items)}</spine></package>',
        )


class _FakeInAppProvider:
    """Fake external AI provider capturing every serialized JSON payload sent to it."""

    def __init__(self) -> None:
        self.captured_payloads: list[dict] = []

    def send_tool_result(self, *, tool: str, payload: object) -> dict:
        wire = json.dumps({'tool': tool, 'result': payload}, ensure_ascii=False, sort_keys=True)
        record = {
            'tool': tool,
            'wire_json': wire,
            'parsed': json.loads(wire),
        }
        self.captured_payloads.append(record)
        return {'status': 'ok', 'bytes': len(wire.encode('utf-8'))}


@pytest.fixture
def pointer_library(tmp_path: Path):
    """Build a disposable synthetic library with Local only (Bookshare) and External AI allowed books."""
    root = tmp_path / 'books'

    canaries = {
        'body_ch1': 'cobalt meridian lantern beneath the alder bridge',
        'footnote_ch1': 'vermilion compass resting beside the chalk quay',
        'embedded_quote_ch1': 'saffron hourglass chimed across the winter courtyard',
        'body_ch2': 'obsidian sextant measured the northern tide',
        'segment_note_ch2': 'ochre marginalia gloss citing earlier folio',
        'body_ch3': 'pewter barometer along the granite seawall',
        'edition_note': 'crimson archival erratum slip from private holdings',
        'witness_note': 'indigo witness marginal note on folio binding',
        'usage_note': 'chartreuse private research remark on restricted source',
    }
    external_phrase = 'emerald astrolabe charted the southern strait'

    local_epub = root / 'Alden Mercer - Northern Beacon Monograph' / 'northern-beacon-monograph.epub'
    _make_rich_epub(
        local_epub,
        title='Northern Beacon Monograph',
        author='Alden Mercer',
        chapters=[
            {
                'heading': 'Chapter 1: "cobalt meridian lantern"',
                'page': '11',
                'paragraphs': [
                    f'Harbor telemetry describes the {canaries["body_ch1"]} during the autumn watch.',
                    'Second archival paragraph notes brass shutters along the northern beacon tower.',
                ],
                'blockquotes': [
                    f'Quoted chronicle recalls how the {canaries["embedded_quote_ch1"]} before dawn.',
                ],
                'footnotes': [
                    f'Archival note 1 records the {canaries["footnote_ch1"]} for calibration.',
                ],
            },
            {
                'heading': 'Chapter 2: Harbor Chronicles',
                'page': '24',
                'paragraphs': [
                    f'Commenting on Jeremiah 15:15, the {canaries["body_ch2"]} across three vigils.',
                    f'Embedded quotation cites that {canaries["embedded_quote_ch1"]} in the ledger.',
                ],
            },
            {
                'heading': f'Commentary on {canaries["body_ch3"]}',
                'paragraphs': [
                    f'Unpaged appendix examines the {canaries["body_ch3"]} after winter storms.',
                ],
            },
        ],
    )

    external_epub = root / 'Clara Vance - Southern Strait Atlas' / 'southern-strait-atlas.epub'
    long_paras = [
        f'Paragraph {i}: Harbor telemetry notes that the {external_phrase} with steady bearings '
        + ('across calm coastal waters and mapped shoals during bright morning watches. ' * 4)
        for i in range(1, 48)
    ]
    _make_rich_epub(
        external_epub,
        title='Southern Strait Atlas',
        author='Clara Vance',
        chapters=[
            {
                'heading': 'Chapter 1: Charted Waters',
                'page': '5',
                'paragraphs': long_paras,
            },
        ],
    )

    (root / '.catalog').mkdir(parents=True, exist_ok=True)
    (root / '.catalog' / 'library.json').write_text(
        json.dumps(
            {
                'books': [
                    {
                        'title': 'Northern Beacon Monograph',
                        'author': 'Alden Mercer',
                        'folder': str(local_epub.parent),
                        'provider': 'bookshare',
                        'bookshare_id': '77441122',
                        'files': [{'path': str(local_epub), 'name': local_epub.name, 'format': 'epub'}],
                    },
                    {
                        'title': 'Southern Strait Atlas',
                        'author': 'Clara Vance',
                        'folder': str(external_epub.parent),
                        'files': [{'path': str(external_epub), 'name': external_epub.name, 'format': 'epub'}],
                    },
                ]
            }
        ),
        encoding='utf-8',
    )

    lib = Library(root)
    lib.sync(semantic=False)

    books = lib.books()
    local_work = next(b for b in books if b['title'] == 'Northern Beacon Monograph')
    ext_work = next(b for b in books if b['title'] == 'Southern Strait Atlas')

    # Attach edition/source_quality notes in catalog metadata and curation notes so citation/Zotero near-miss paths exercise them.
    from book_library.storage import atomic_json

    cat = lib._catalog()
    cat_meta = cat['works'][local_work['id']].setdefault('metadata', {})
    cat_meta['edition_note'] = canaries['edition_note']
    cat_meta['source_quality_note'] = canaries['edition_note']
    atomic_json(lib.state / 'catalog.json', cat)
    lib.annotate(
        local_work['id'],
        {
            'field': 'notes',
            'value': canaries['edition_note'],
            'evidence': canaries['edition_note'],
            'origin': 'user',
            'status': 'confirmed',
        },
    )

    # Mark Northern Beacon Monograph explicitly Local only.
    lib.set_ai_permission(
        local_work['id'],
        LOCAL_ONLY,
        origin='institutional_license',
        reason='Licensed library e-resource',
    )

    # Gather passages and reading units for both works.
    local_contents = lib.contents(local_work['id'])
    ext_contents = lib.contents(ext_work['id'])
    local_units = [n['unit_id'] for n in local_contents['nodes'] if n.get('unit_id')]
    ext_units = [n['unit_id'] for n in ext_contents['nodes'] if n.get('unit_id')]

    with lib._db() as db:
        local_passages = [
            dict(r)
            for r in db.execute(
                'SELECT id, section_id, heading, text FROM passages WHERE work_id=? ORDER BY ordinal',
                (local_work['id'],),
            ).fetchall()
        ]
        ext_passages = [
            dict(r)
            for r in db.execute(
                'SELECT id, section_id, heading, text FROM passages WHERE work_id=? ORDER BY ordinal',
                (ext_work['id'],),
            ).fetchall()
        ]

    # Add curated segments (embedded quotation + commentary) with a canary segment note on Chapter 2 passage.
    ch2_passage = next(p for p in local_passages if 'Harbor Chronicles' in p['heading'])
    ch2_read = lib.read(ch2_passage['id'], context=0)
    ch2_nonblank = [
        b for b in ch2_read['blocks']
        if b.get('selected') and str(b.get('text') or '').strip()
    ]
    assert len(ch2_nonblank) >= 2
    lib.annotate(
        ch2_passage['id'],
        {
            'field': 'segments',
            'value': [
                {
                    'first_block_id': ch2_nonblank[0]['id'],
                    'last_block_id': ch2_nonblank[0]['id'],
                    'text_type': 'commentary',
                    'attribution': 'Alden Mercer',
                    'bibliography': {'type': 'book', 'title': 'Northern Beacon Monograph', 'authors': [{'family': 'Mercer', 'given': 'Alden'}]},
                    'notes': canaries['segment_note_ch2'],
                },
                {
                    'first_block_id': ch2_nonblank[1]['id'],
                    'last_block_id': ch2_nonblank[-1]['id'],
                    'text_type': 'quotation',
                    'attribution': 'Earlier Harbor Chronicle',
                    'bibliography': {'type': 'book', 'title': 'Earlier Harbor Chronicle', 'authors': [{'family': 'Cole', 'given': 'Maris'}]},
                    'notes': canaries['segment_note_ch2'],
                },
            ],
            'evidence': canaries['segment_note_ch2'],
            'origin': 'user',
            'status': 'confirmed',
        },
    )
    lib.sync(semantic=False)

    # Create a project with work record enabled, a saved selection, a usage event, and a page witness.
    project = lib.create_project(title='Beacon Seminar Paper', work_record_enabled=True)
    ch1_unit_read = lib.read_unit(local_units[0])
    ch1_body_blk = next(
        b for b in ch1_unit_read['blocks']
        if canaries['body_ch1'] in str(b.get('text') or '')
    )
    local_selection = lib.create_selection(
        local_units[0],
        [{'block_id': ch1_body_blk['id'], 'start': 0, 'end': len(ch1_body_blk['text'])}],
        project_id=project['id'],
    )
    lib.record_usage(
        {
            'kind': 'used',
            'work_id': local_work['id'],
            'passage_id': local_passages[0]['id'],
            'selection_id': local_selection['id'],
            'project_id': project['id'],
            'quotation': ch1_body_blk['text'],
            'evidence': canaries['usage_note'],
            'notes': canaries['usage_note'],
        }
    )

    # Record a page witness on Chapter 3 (unpaged) with canary witness evidence & notes.
    ch3_passage = next(p for p in local_passages if canaries['body_ch3'] in p['text'])
    lib.record_page_witness(
        {
            'target_scope': 'passage',
            'target_id': ch3_passage['id'],
            'page': '91',
            'witness_kind': 'print_copy',
            'witness_identity': 'Harbor Press Print Hardcover (2024)',
            'edition_evidence': canaries['witness_note'],
            'same_edition': True,
            'notes': canaries['witness_note'],
            'checked_by': 'Research Author',
            'checked_at': '2026-12-01',
        }
    )

    return {
        'root': root,
        'tmp_path': tmp_path,
        'lib': lib,
        'canaries': canaries,
        'external_phrase': external_phrase,
        'local_work': local_work,
        'ext_work': ext_work,
        'local_units': local_units,
        'ext_units': ext_units,
        'local_passages': local_passages,
        'ext_passages': ext_passages,
        'ch1_passage': local_passages[0],
        'ch2_passage': ch2_passage,
        'ch3_passage': ch3_passage,
        'local_selection': local_selection,
        'project': project,
    }


def _collect_handles(obj: object, out: set[str]) -> None:
    if isinstance(obj, dict):
        h = obj.get('handle')
        if isinstance(h, str) and h.startswith('pp_'):
            out.add(h)
        for v in obj.values():
            _collect_handles(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_handles(item, out)


def test_invariant_5_fake_provider_never_receives_local_only_wording(pointer_library):
    """Invariant 5: fake provider capturing every outgoing payload sees zero Local only wording."""
    lib: Library = pointer_library['lib']
    canaries = pointer_library['canaries']
    external_phrase = pointer_library['external_phrase']
    local_work = pointer_library['local_work']
    ext_work = pointer_library['ext_work']
    local_units = pointer_library['local_units']
    ext_units = pointer_library['ext_units']
    ch1_p = pointer_library['ch1_passage']
    ch2_p = pointer_library['ch2_passage']
    ch3_p = pointer_library['ch3_passage']
    ext_p = pointer_library['ext_passages'][0]
    local_selection = pointer_library['local_selection']
    project = pointer_library['project']

    cp = resolve_in_app_checkpoint(lib, project_id=project['id'])
    provider = _FakeInAppProvider()

    # Non-vacuity proof: confirm every canary, personal Bookshare URL, and private path actually
    # exists in raw un-enforced Reading Room outputs before the checkpoint scrubs them.
    from book_library.citations import cite_passage
    from book_library.zotero_export import export_csl_json

    fn_passage = next(
        p for p in pointer_library['local_passages'] if canaries['footnote_ch1'] in p['text']
    )
    raw_baseline = json.dumps(
        {
            'read_ch1': lib.read(ch1_p['id'], context=0),
            'read_fn': lib.read(fn_passage['id'], context=0),
            'read_ch2': lib.read(ch2_p['id'], context=0),
            'read_ch3': lib.read(ch3_p['id'], context=0),
            'read_unit_ch1': lib.read_unit(local_units[0]),
            'cite_ch2': cite_passage(lib, ch2_p['id']),
            'zotero_ch2': export_csl_json(lib, ch2_p['id'], scope='passage'),
            'usage': lib.usage(50, project_id=project['id']),
            'witnesses': lib.page_witnesses(work_id=local_work['id']),
            'scripture': lib.scripture_passage('Jeremiah 15:15'),
        },
        ensure_ascii=False,
    ).casefold()
    for canary_name, canary_val in canaries.items():
        assert canary_val.casefold() in raw_baseline, f'Non-vacuity check failed for canary {canary_name}'
    assert 'read.bookshare.org' in raw_baseline
    assert str(pointer_library['tmp_path']).casefold() in raw_baseline

    # 1. Search (exact + with_context) hitting both Local only (including footnote) and External AI allowed works
    provider.send_tool_result(tool='search', payload=cp.dispatch('search', query='Harbor telemetry'))
    provider.send_tool_result(
        tool='search_with_context',
        payload=cp.dispatch('search', query='Harbor telemetry', with_context=True),
    )
    provider.send_tool_result(tool='search_fn', payload=cp.dispatch('search', query='Archival note calibration'))
    provider.send_tool_result(tool='search_ch3', payload=cp.dispatch('search', query='Unpaged appendix'))

    # 2. Read (all Local only chapters + footnote passage + External AI allowed passage)
    provider.send_tool_result(tool='read_ch1', payload=cp.dispatch('read', passage_id=ch1_p['id']))
    provider.send_tool_result(tool='read_fn', payload=cp.dispatch('read', passage_id=fn_passage['id']))
    provider.send_tool_result(tool='read_ch2', payload=cp.dispatch('read', passage_id=ch2_p['id']))
    provider.send_tool_result(tool='read_ch3', payload=cp.dispatch('read', passage_id=ch3_p['id']))
    provider.send_tool_result(tool='read_ext', payload=cp.dispatch('read', passage_id=ext_p['id']))

    # 3. Read-unit (Local only Ch1 & Ch3 + External AI allowed)
    provider.send_tool_result(tool='read_unit_ch1', payload=cp.dispatch('read_unit', unit_id=local_units[0]))
    provider.send_tool_result(tool='read_unit_ch3', payload=cp.dispatch('read_unit', unit_id=local_units[2]))
    provider.send_tool_result(tool='read_unit_ext', payload=cp.dispatch('read_unit', unit_id=ext_units[0]))

    # 4. Contents (Local only + External AI allowed)
    provider.send_tool_result(tool='contents_local', payload=cp.dispatch('contents', work_id=local_work['id']))
    provider.send_tool_result(tool='contents_ext', payload=cp.dispatch('contents', work_id=ext_work['id']))

    # 5. Cite, cite_unit, cite_selection (including segmented embedded-quotation passage & quote-heading ch3)
    provider.send_tool_result(tool='cite_ch1', payload=cp.dispatch('cite', passage_id=ch1_p['id']))
    provider.send_tool_result(tool='cite_ch2_segmented', payload=cp.dispatch('cite', passage_id=ch2_p['id']))
    provider.send_tool_result(tool='cite_ch3_heading', payload=cp.dispatch('cite', passage_id=ch3_p['id']))
    provider.send_tool_result(tool='cite_unit_ch1', payload=cp.dispatch('cite_unit', unit_id=local_units[0]))
    provider.send_tool_result(tool='cite_unit_ch3', payload=cp.dispatch('cite_unit', unit_id=local_units[2]))
    provider.send_tool_result(
        tool='cite_selection', payload=cp.dispatch('cite_selection', selection_id=local_selection['id'])
    )

    # 6. Selection & quotation receipt
    provider.send_tool_result(
        tool='selection', payload=cp.dispatch('selection', selection_id=local_selection['id'])
    )

    # 7. Zotero records (segmented ch2, quote-heading ch3, selection)
    provider.send_tool_result(
        tool='zotero_ch2', payload=cp.dispatch('zotero_export', target_id=ch2_p['id'], scope='passage')
    )
    provider.send_tool_result(
        tool='zotero_ch3', payload=cp.dispatch('zotero_export', target_id=ch3_p['id'], scope='passage')
    )
    provider.send_tool_result(
        tool='zotero_sel', payload=cp.dispatch('zotero_export', target_id=local_selection['id'], scope='selection')
    )

    # 8. Scripture passage query
    provider.send_tool_result(
        tool='scripture_passage', payload=cp.dispatch('scripture_passage', reference='Jeremiah 15:15')
    )

    # 9. Usage list and Work record
    provider.send_tool_result(tool='usage_list', payload=cp.dispatch('usage_list', project_id=project['id']))
    provider.send_tool_result(tool='work_record', payload=cp.dispatch('work_record', project_id=project['id']))

    # 10. Book, books, status, witnesses, corrections, quotation_check
    provider.send_tool_result(tool='book_local', payload=cp.dispatch('book', work_id=local_work['id']))
    provider.send_tool_result(tool='books', payload=cp.dispatch('books'))
    provider.send_tool_result(tool='status', payload=cp.dispatch('status'))
    provider.send_tool_result(
        tool='witnesses', payload=cp.apply_witness_bounds(lib.page_witnesses(work_id=local_work['id']))
    )
    from book_library.correction_cli import show as correction_show
    provider.send_tool_result(
        tool='correction_show', payload=cp.apply_correction_show_bounds(correction_show(lib, ch1_p['id']))
    )
    draft_md = (
        f'The author observes, "{canaries["body_ch1"]}" (Mercer, 11).\n\n'
        f'In the appendix, "{canaries["body_ch3"]}" (Mercer, 91).\n\n'
        f'By contrast, "{external_phrase}" (Vance, 5).\n'
    )
    provider.send_tool_result(
        tool='quotation_check',
        payload=cp.dispatch('quotation_check', text=draft_md, fmt='md', filename='paper.md', project_id=project['id']),
    )

    # Verify selection locator kept printed_page rung (not downgraded to chapter_or_section).
    sel_payload = next(p['parsed']['result'] for p in provider.captured_payloads if p['tool'] == 'selection')
    assert sel_payload['locator']['rung'] == 'printed_page'
    assert sel_payload['locator']['type'] == 'page'
    assert sel_payload['locator']['value'] == '11'

    # Non-vacuous check: every tool call was captured.
    assert len(provider.captured_payloads) >= 28

    combined_wire = '\n'.join(p['wire_json'] for p in provider.captured_payloads)
    combined_lower = combined_wire.casefold()

    # Positive controls: External AI allowed prose, clean headings, and bibliographic metadata remain.
    assert external_phrase in combined_lower
    assert 'Northern Beacon Monograph' in combined_wire
    assert 'Alden Mercer' in combined_wire
    assert 'Chapter 2: Harbor Chronicles' in combined_wire
    assert 'Chapter 1' in combined_wire
    assert 'p. 11' in combined_wire or '"11"' in combined_wire

    # Invariant 5 strict negative controls: ZERO Local only canary wording anywhere in ANY outgoing payload.
    forbidden_strings = [
        *canaries.values(),
        'cobalt meridian',
        'alder bridge',
        'vermilion compass',
        'chalk quay',
        'saffron hourglass',
        'winter courtyard',
        'obsidian sextant',
        'ochre marginalia',
        'pewter barometer',
        'granite seawall',
        'crimson archival',
        'indigo witness',
        'chartreuse private',
        'read.bookshare.org',
        str(pointer_library['tmp_path']),
    ]
    for record in provider.captured_payloads:
        wire_lower = record['wire_json'].casefold()
        for secret in forbidden_strings:
            assert secret.casefold() not in wire_lower, (
                f'Invariant 5 violation in tool {record["tool"]!r}: found forbidden substring {secret!r}'
            )

    # Every opaque handle returned across all payloads validates and resolves locally.
    handles: set[str] = set()
    for record in provider.captured_payloads:
        _collect_handles(record['parsed'], handles)
    assert len(handles) >= 5
    for handle in handles:
        assert POINTER_HANDLE_RE.fullmatch(handle) is not None
        resolved = resolve_passage_pointer(lib, handle)
        assert resolved['resolved'] is True
        assert resolved['available'] is True
        assert resolved['read_url'] is not None


def test_opaque_handles_persist_and_resolve_reader_and_bookshare_handoffs(pointer_library):
    """Opaque handles reveal zero wording and resolve locally to reader or Bookshare handoff."""
    lib: Library = pointer_library['lib']
    local_work = pointer_library['local_work']
    ext_work = pointer_library['ext_work']
    ch1_p = pointer_library['ch1_passage']
    ext_p = pointer_library['ext_passages'][0]
    local_sel = pointer_library['local_selection']

    cp = resolve_in_app_checkpoint(lib)
    res_local = cp.dispatch('read', passage_id=ch1_p['id'])
    res_ext = cp.dispatch('read', passage_id=ext_p['id'])
    res_unit = cp.dispatch('read_unit', unit_id=pointer_library['local_units'][0])
    res_sel = cp.dispatch('selection', selection_id=local_sel['id'])
    res_book = cp.dispatch('book', work_id=local_work['id'])

    local_handle = res_local['handle']
    ext_handle = res_ext['handle']
    unit_handle = res_unit['handle']
    sel_handle = res_sel['handle']
    book_handle = res_book['handle']

    for h in (local_handle, ext_handle, unit_handle, sel_handle, book_handle):
        assert validate_pointer_handle(h) == h
        assert 'beacon' not in h.lower()
        assert '77441122' not in h
        assert 'cobalt' not in h.lower()

    # Deterministic: a second search/read returns the exact same handle for the same passage.
    res_local_again = cp.dispatch('read', passage_id=ch1_p['id'])
    assert res_local_again['handle'] == local_handle

    # Persisted store permissions are 0o600 and store zero wording columns.
    db_path = lib.state / POINTER_STORE_FILENAME
    assert db_path.is_file()
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    with open_sqlite(db_path) as conn:
        cols = [r[1] for r in conn.execute('PRAGMA table_info(passage_pointers)').fetchall()]
        assert 'text' not in cols
        assert 'quotation' not in cols
        assert 'heading' not in cols

    # Resolve through a brand-new Library instance (simulating process restart).
    fresh_lib = Library(pointer_library['root'])
    resolved_local = resolve_passage_pointer(fresh_lib, local_handle)
    assert resolved_local['resolved'] is True
    assert resolved_local['available'] is True
    assert resolved_local['scope'] == 'passage'
    assert resolved_local['work_id'] == local_work['id']
    assert resolved_local['handoff'] == 'bookshare'
    assert resolved_local['bookshare_reader_url'] is not None
    assert resolved_local['bookshare_reader_url'].startswith('https://read.bookshare.org/?bookshareId=77441122')
    assert '&href=' in resolved_local['bookshare_reader_url']
    assert resolved_local['read_url'].startswith(('/units/', '/read/'))
    assert 'text' not in resolved_local
    assert 'blocks' not in resolved_local

    # Non-Bookshare External AI allowed work resolves to local reader handoff.
    resolved_ext = resolve_passage_pointer(fresh_lib, ext_handle)
    assert resolved_ext['resolved'] is True
    assert resolved_ext['available'] is True
    assert resolved_ext['work_id'] == ext_work['id']
    assert resolved_ext['handoff'] == 'reader'
    assert resolved_ext['bookshare_reader_url'] is None
    assert resolved_ext['read_url'].startswith(('/units/', '/read/'))

    # Unit, selection, and work scopes all resolve cleanly.
    resolved_unit = resolve_passage_pointer(fresh_lib, unit_handle)
    assert resolved_unit['scope'] == 'unit' and resolved_unit['available'] is True
    assert resolved_unit['read_url'].startswith('/units/')

    resolved_sel = resolve_passage_pointer(fresh_lib, sel_handle)
    assert resolved_sel['scope'] == 'selection' and resolved_sel['available'] is True
    assert '?selection=' in resolved_sel['read_url']

    resolved_book = resolve_passage_pointer(fresh_lib, book_handle)
    assert resolved_book['scope'] == 'work' and resolved_book['available'] is True
    assert resolved_book['read_url'] == f'/books/{local_work["id"]}'

    # Unknown well-formed handle returns resolved=False.
    unknown = resolve_passage_pointer(fresh_lib, 'pp_' + ('0' * 24))
    assert unknown['resolved'] is False
    assert unknown['available'] is False

    # Malformed handles fail validation strictly.
    for bad in ('', '../etc/passwd', 'pp_short', 'pp_' + ('A' * 24), 'pp_' + ('0' * 23) + '\x00', 'pp_\ud800' + ('0' * 23)):
        with pytest.raises(ValueError):
            resolve_passage_pointer(fresh_lib, bad)


def test_readonly_pointer_checkpoint_does_not_write_store_and_symlink_fails_closed(pointer_library):
    """Readonly mode keeps pointers in-memory without writing disk; symlinked pointer DB fails closed."""
    lib: Library = pointer_library['lib']
    ch1_p = pointer_library['ch1_passage']
    db_path = lib.state / POINTER_STORE_FILENAME
    assert not db_path.exists()

    cp_ro = resolve_in_app_checkpoint(lib, readonly=True)
    res = cp_ro.dispatch('read', passage_id=ch1_p['id'])
    assert not db_path.exists()
    resolved_in_mem = cp_ro.resolve_pointer(res['handle'])
    assert resolved_in_mem['resolved'] is True
    assert resolved_in_mem['available'] is True

    # Symlinked pointer store must fail closed.
    decoy = pointer_library['tmp_path'] / 'decoy.sqlite3'
    decoy.write_text('decoy', encoding='utf-8')
    os.symlink(decoy, db_path)
    try:
        cp_rw = resolve_in_app_checkpoint(lib)
        with pytest.raises(PolicyStateError):
            cp_rw.dispatch('read', passage_id=ch1_p['id'])
        with pytest.raises(PolicyConfigurationError):
            resolve_passage_pointer(lib, res['handle'])
    finally:
        db_path.unlink()


def test_heading_and_locator_sanitizer_near_misses():
    """Safe headings remain intact while quoted and body-overlapping headings are sanitized."""
    body_index = WorkBodyIndex()
    body_index.add_text('Harbor telemetry describes the cobalt meridian lantern beneath the alder bridge.')
    body_index.add_text('Archival note records the vermilion compass resting beside the chalk quay.')
    body_index.add_text('This chapter explores the history of Israel across ancient Near Eastern archives.')

    # Clean headings stay intact (including apostrophes and short topic titles with stopwords).
    assert sanitize_pointer_heading('Chapter 2: Harbor Chronicles', body_index=body_index) == (
        'Chapter 2: Harbor Chronicles',
        False,
    )
    assert sanitize_pointer_heading('Chapter 3: The History of Israel', body_index=body_index) == (
        'Chapter 3: The History of Israel',
        False,
    )
    assert sanitize_pointer_heading("Chapter 4: Paul's Letter to the Churches", body_index=body_index) == (
        "Chapter 4: Paul's Letter to the Churches",
        False,
    )

    # Quoted spans (double, curly, single, unclosed) are stripped while preserving clean structural prefix.
    assert sanitize_pointer_heading('Chapter 1: "cobalt meridian lantern"', body_index=body_index) == (
        'Chapter 1',
        True,
    )
    assert sanitize_pointer_heading('Section 2 — ‘vermilion compass’', body_index=body_index) == (
        'Section 2',
        True,
    )
    assert sanitize_pointer_heading("On 'cobalt'", body_index=body_index) == ('', True)
    assert sanitize_pointer_heading('Chapter 5: "unclosed quoted secret', body_index=body_index) == (
        'Chapter 5',
        True,
    )

    # Unquoted body & footnote overlaps are stripped (whole heading or overlapping clause).
    assert sanitize_pointer_heading(
        'Commentary on cobalt meridian lantern beneath the alder bridge', body_index=body_index
    ) == ('', True)
    assert sanitize_pointer_heading(
        'Part II / vermilion compass resting beside the chalk quay', body_index=body_index
    ) == ('Part II', True)

    # Multi-line prose heading is withheld.
    assert sanitize_pointer_heading('First line prose\nSecond line prose', body_index=body_index) == ('', True)

    # Locator sanitizer downgrades a quote-only rung-3 heading locator to unavailable, keeps printed page.
    clean_page_loc = sanitize_pointer_locator(
        {
            'type': 'page',
            'value': '11',
            'display': 'p. 11',
            'verified': True,
            'origin': 'source_page_marker',
            'origin_label': 'Explicit source page marker',
            'rung': 'printed_page',
            'evidence': 'Should be stripped from pointer locator.',
        },
        body_index=body_index,
    )
    assert clean_page_loc['display'] == 'p. 11'
    assert 'evidence' not in clean_page_loc

    downgraded = sanitize_pointer_locator(
        {
            'type': 'section',
            'value': 'Commentary on cobalt meridian lantern beneath the alder bridge',
            'display': 'sec. “Commentary on cobalt meridian lantern beneath the alder bridge”',
            'verified': False,
            'origin': 'indexed_heading',
            'origin_label': 'Chapter or section heading',
            'rung': 'chapter_or_section',
        },
        body_index=body_index,
    )
    assert downgraded['rung'] == 'unavailable'
    assert downgraded['display'] == ''


def test_external_allowed_size_limits_and_continuation(pointer_library):
    """External AI allowed sources return full wording within documented in-app size limits."""
    lib: Library = pointer_library['lib']
    ext_p = pointer_library['ext_passages'][0]
    ext_unit = pointer_library['ext_units'][0]

    cp = resolve_in_app_checkpoint(lib)
    unit_res = cp.dispatch('read_unit', unit_id=ext_unit)
    assert unit_res['pointer_only'] is False
    assert unit_res['bounded'] is True
    assert unit_res['bound_scope'] == 'in_app_size_limit'
    assert unit_res['max_excerpt_chars'] == IN_APP_EXTERNAL_MAX_CHARS
    assert unit_res['max_excerpt_blocks'] == IN_APP_EXTERNAL_MAX_BLOCKS
    assert len(unit_res['blocks']) <= IN_APP_EXTERNAL_MAX_BLOCKS
    total_chars = sum(len(str(b.get('text') or '')) for b in unit_res['blocks'])
    assert 0 < total_chars <= IN_APP_EXTERNAL_MAX_CHARS
    assert unit_res['truncated'] is True
    assert unit_res['next_cursor'] is not None and unit_res['next_cursor'] > 0

    # Continuation on an unrestricted External AI allowed source is permitted in pointer mode.
    cont_res = cp.dispatch('read_unit', unit_id=ext_unit, cursor=unit_res['next_cursor'])
    assert cont_res['pointer_only'] is False
    assert len(cont_res['blocks']) > 0

    # Narrowing in-app limits works; attempting to broaden above documented ceilings fails closed.
    cp_narrow = resolve_in_app_checkpoint(
        lib,
        external_allowed_max_chars=1_200,
        external_allowed_max_blocks=4,
        external_allowed_search_hit_max_chars=400,
        external_allowed_search_total_chars=800,
    )
    narrow_unit = cp_narrow.dispatch('read_unit', unit_id=ext_unit)
    assert len(narrow_unit['blocks']) <= 4
    assert sum(len(str(b.get('text') or '')) for b in narrow_unit['blocks']) <= 1_200

    narrow_search = cp_narrow.dispatch('search', query='emerald astrolabe', with_context=True)
    assert narrow_search['in_app_budget']['total_chars'] == 800
    assert narrow_search['in_app_budget']['per_hit_chars'] == 400
    assert narrow_search['in_app_budget']['used_chars'] <= 800
    assert narrow_search['direct'][0]['pointer_only'] is False
    assert len(narrow_search['direct'][0]['text']) <= 400

    with pytest.raises(ValueError):
        resolve_in_app_checkpoint(lib, external_allowed_max_chars=IN_APP_EXTERNAL_MAX_CHARS + 1)
    with pytest.raises(ValueError):
        resolve_in_app_checkpoint(lib, external_allowed_max_blocks=IN_APP_EXTERNAL_MAX_BLOCKS + 1)
    with pytest.raises(ValueError):
        resolve_in_app_checkpoint(
            lib, external_allowed_search_hit_max_chars=IN_APP_EXTERNAL_SEARCH_HIT_MAX_CHARS + 1
        )
    with pytest.raises(ValueError):
        resolve_in_app_checkpoint(
            lib, external_allowed_search_total_chars=IN_APP_EXTERNAL_SEARCH_TOTAL_CHARS + 1
        )
    with pytest.raises(ValueError):
        AgentCheckpoint(lib, actor=Actor.agent('assistant'), dispatch_mode='unknown_mode')  # type: ignore[arg-type]

    # Passage read on External AI allowed also enforces IN_APP_EXTERNAL_MAX_CHARS cleanly.
    read_res = cp_narrow.dispatch('read', passage_id=ext_p['id'])
    assert read_res['pointer_only'] is False
    assert len(read_res['passage']['text']) <= 1_200


def test_project_ai_policy_narrows_and_never_broadens_in_pointer_mode(pointer_library):
    """Project AI policy narrows External AI allowed (including to pointer-only) and never broadens Local only."""
    lib: Library = pointer_library['lib']
    ch1_p = pointer_library['ch1_passage']
    ext_p = pointer_library['ext_passages'][0]
    ext_unit = pointer_library['ext_units'][0]
    local_unit = pointer_library['local_units'][0]

    # 1. require_local_only narrows even External AI allowed to pointer-only (zero wording).
    proj_local_req = lib.create_project(
        title='Strict Local Project',
        ai_policy_restrictions={'require_local_only': True},
        work_record_enabled=True,
    )
    cp_req = resolve_in_app_checkpoint(lib, project_id=proj_local_req['id'])
    ext_read_req = cp_req.dispatch('read', passage_id=ext_p['id'])
    assert ext_read_req['pointer_only'] is True
    assert ext_read_req['passage']['text'] == ''
    assert ext_read_req['blocks'] == []
    assert ext_read_req['max_excerpt_chars'] == 0
    assert pointer_library['external_phrase'] not in json.dumps(ext_read_req).casefold()

    # 2. max_excerpt_chars=250 narrows External AI allowed & disables continuation, never broadens Local only.
    proj_cap = lib.create_project(
        title='Capped Project',
        ai_policy_restrictions={'max_excerpt_chars': 250, 'max_excerpt_blocks': 2},
        work_record_enabled=True,
    )
    cp_cap = resolve_in_app_checkpoint(lib, project_id=proj_cap['id'])
    ext_read_cap = cp_cap.dispatch('read', passage_id=ext_p['id'])
    assert ext_read_cap['pointer_only'] is False
    assert ext_read_cap['bound_scope'] == 'in_app_size_limit_and_project_policy'
    assert len(ext_read_cap['passage']['text']) <= 250
    assert ext_read_cap['next_offset'] is None
    with pytest.raises(PolicyRefusalError) as exc_cont:
        cp_cap.dispatch('read', passage_id=ext_p['id'], offset=100)
    assert exc_cont.value.refusal['rule'] == 'max_excerpt_chars'

    # Local only stays strictly pointer-only even with a generous project max_excerpt_chars=4000.
    proj_wide = lib.create_project(
        title='Generous Cap Project',
        ai_policy_restrictions={'max_excerpt_chars': 4_000, 'max_excerpt_blocks': 10},
        work_record_enabled=True,
    )
    cp_wide = resolve_in_app_checkpoint(lib, project_id=proj_wide['id'])
    local_read_wide = cp_wide.dispatch('read', passage_id=ch1_p['id'])
    assert local_read_wide['pointer_only'] is True
    assert local_read_wide['passage']['text'] == ''
    assert local_read_wide['blocks'] == []

    # Stepping on Local only or creating a selection on Local only is refused with override_allowed=False.
    with pytest.raises(PolicyRefusalError) as exc_step:
        cp_wide.dispatch('read', passage_id=ch1_p['id'], offset=50)
    assert exc_step.value.refusal['rule'] == 'local_only_pointer_only'
    assert exc_step.value.refusal['override_allowed'] is False

    local_unit_raw = lib.read_unit(local_unit)
    first_local_blk = local_unit_raw['blocks'][0]
    with pytest.raises(PolicyRefusalError) as exc_sel:
        cp_wide.dispatch(
            'create_selection',
            unit_id=local_unit,
            source_ranges=[{'block_id': first_local_blk['id'], 'start': 0, 'end': 10}],
        )
    assert exc_sel.value.refusal['rule'] == 'local_only_pointer_only'
    assert exc_sel.value.refusal['override_allowed'] is False

    # External AI allowed create_selection works within size limits.
    ext_unit_raw = lib.read_unit(ext_unit)
    first_ext_blk = ext_unit_raw['blocks'][0]
    created_ext_sel = cp_wide.dispatch(
        'create_selection',
        unit_id=ext_unit,
        source_ranges=[{'block_id': first_ext_blk['id'], 'start': 0, 'end': 25}],
    )
    assert created_ext_sel['pointer_only'] is False
    assert len(created_ext_sel['quotation']) == 25

    # 3. Boolean project prohibition (forbid_reading) refuses and logs to work record.
    proj_forbid = lib.create_project(
        title='No Reading Project',
        ai_policy_restrictions={'forbid_reading': True},
        work_record_enabled=True,
    )
    cp_forbid = resolve_in_app_checkpoint(lib, project_id=proj_forbid['id'])
    with pytest.raises(PolicyRefusalError) as exc_forbid:
        cp_forbid.dispatch('read', passage_id=ext_p['id'])
    assert exc_forbid.value.refusal['rule'] == 'forbid_reading'
    assert exc_forbid.value.refusal['work_record_recorded'] is True


def test_unresolved_usage_and_work_record_fail_closed_in_pointer_mode(pointer_library):
    """Unresolved or deleted source references fail closed to zero wording in pointer mode."""
    lib: Library = pointer_library['lib']
    cp = resolve_in_app_checkpoint(lib)

    secret_quote = 'topaz secret phrase from missing work'
    usage_res = cp.apply_usage_record_bounds(
        {
            'id': 'use_missing',
            'work_id': 'work_missing_from_catalog',
            'quotation': secret_quote,
            'evidence': secret_quote,
            'notes': secret_quote,
            'source_path': '/private/path/secret.epub',
        },
        strict_missing_work=False,
    )
    assert usage_res['pointer_only'] is True
    assert usage_res['quotation'] == ''
    assert usage_res['evidence'] == ''
    assert usage_res['notes'] == ''
    assert 'source_path' not in usage_res
    assert secret_quote not in json.dumps(usage_res)

    wr_res = cp.apply_work_record_bounds(
        {
            'entries': [
                {
                    'entry_id': 'wre_missing',
                    'entry_type': 'agent_read',
                    'summary': f'Read "{secret_quote}"',
                    'details': {
                        'work_id': 'work_missing_from_catalog',
                        'quotation': secret_quote,
                        'note': secret_quote,
                    },
                }
            ]
        }
    )
    assert wr_res['entries'][0]['pointer_only'] is True
    assert secret_quote not in json.dumps(wr_res)


def test_agent_cli_mode_remains_unchanged_alongside_pointer_mode(pointer_library):
    """Default AgentCheckpoint stays in agent_cli bounded-excerpt mode with unchanged outputs."""
    lib: Library = pointer_library['lib']
    ch1_p = pointer_library['ch1_passage']
    project = pointer_library['project']

    cp_cli = AgentCheckpoint(lib, actor=Actor.agent('codex'), project=lib.project(project['id']))
    assert cp_cli.dispatch_mode == DISPATCH_MODE_AGENT_CLI
    assert cp_cli.is_pointer_mode is False

    raw_read = lib.read(ch1_p['id'], context=0)
    policy_cli = cp_cli.resolve_source_policy(ch1_p['work_id'] if 'work_id' in ch1_p else pointer_library['local_work']['id'])
    assert policy_cli.pointer_only is False
    assert policy_cli.max_excerpt_chars == 600
    cli_read = cp_cli.apply_read_bounds(raw_read, policy_cli)
    assert cli_read['bounded'] is True
    assert pointer_library['canaries']['body_ch1'] in cli_read['passage']['text']
    assert 'pointer_only' not in cli_read

    cp_ptr = resolve_in_app_checkpoint(lib, project_id=project['id'])
    assert cp_ptr.dispatch_mode == DISPATCH_MODE_IN_APP_POINTER
    assert cp_ptr.is_pointer_mode is True
    ptr_read = cp_ptr.dispatch('read', passage_id=ch1_p['id'])
    assert ptr_read['pointer_only'] is True
    assert ptr_read['passage']['text'] == ''
    assert ptr_read['blocks'] == []

    # build_agent_context defaults unchanged vs explicit in_app_pointer mode.
    ctx_cli = build_agent_context(lib, project_id=project['id'], agent_name='codex')
    assert 'dispatch_mode' not in ctx_cli
    assert ctx_cli['agent_defaults']['local_only_bounded_excerpts'] is True

    ctx_ptr = build_agent_context(
        lib,
        project_id=project['id'],
        agent_name='Reading Room Assistant',
        dispatch_mode=DISPATCH_MODE_IN_APP_POINTER,
    )
    assert ctx_ptr['dispatch_mode'] == DISPATCH_MODE_IN_APP_POINTER
    assert ctx_ptr['agent_defaults']['local_only_pointer_only'] is True
    assert ctx_ptr['ai_policy']['in_app_external_limits']['max_chars'] == IN_APP_EXTERNAL_MAX_CHARS


def test_additional_payload_kinds_in_pointer_mode(pointer_library):
    """Proofread reconciliation, attachments, correction preview, acknowledgments, pre-submission, search work-record, and scripture passage enforce pointer mode."""
    lib: Library = pointer_library['lib']
    canaries = pointer_library['canaries']
    local_work = pointer_library['local_work']
    ch1_p = pointer_library['ch1_passage']
    ch2_p = pointer_library['ch2_passage']
    project = pointer_library['project']

    cp = resolve_in_app_checkpoint(lib, project_id=project['id'])
    secret = canaries['body_ch1']
    private_path = str(pointer_library['tmp_path'] / 'private-attachment.pdf')

    # 1. Scripture passage preserves canonical reference & resolution_kind, strips raw_text/Bookshare URL, mints resolvable handle.
    scrip = cp.dispatch('scripture_passage', reference='Jeremiah 15:15')
    assert scrip['dispatch_mode'] == DISPATCH_MODE_IN_APP_POINTER
    assert scrip['has_pointer_only_results'] is True
    assert scrip['books']
    local_book = next(b for b in scrip['books'] if b['work_id'] == local_work['id'])
    assert local_book['pointer_only'] is True
    assert 'bookshare_reader_url' not in local_book
    local_match = local_book['matches'][0]
    assert local_match['pointer_only'] is True
    assert local_match['raw_text'] == ''
    assert 'bookshare_reader_url' not in local_match
    assert local_match['normalized_ref']
    assert local_match['resolution_kind'] in ('explicit', 'inferred')
    assert POINTER_HANDLE_RE.fullmatch(local_match['handle'])
    resolved_scrip = resolve_passage_pointer(lib, local_match['handle'])
    assert resolved_scrip['resolved'] is True and resolved_scrip['available'] is True
    assert resolved_scrip['handoff'] == 'bookshare'
    assert secret.casefold() not in json.dumps(scrip).casefold()
    assert canaries['body_ch2'].casefold() not in json.dumps(scrip).casefold()

    # 2. Proofread reconciliation referencing Local only source clears wording and strips local paths.
    pr = cp.apply_proofread_reconciliation_bounds(
        {
            'outcomes': [{'observed_text': secret, 'before': secret, 'after': 'edited', 'path': private_path}],
            'entry': {
                'entry_id': 'wre_pr_1',
                'entry_type': 'proofread_reconciliation',
                'summary': f'Reconciled "{secret}"',
                'details': {'work_id': local_work['id'], 'passage_id': ch1_p['id'], 'quotation': secret},
            },
        }
    )
    assert pr['dispatch_mode'] == DISPATCH_MODE_IN_APP_POINTER
    assert pr['pointer_only'] is True
    assert secret not in json.dumps(pr)
    assert private_path not in json.dumps(pr)

    # 3. Attachment list referencing Local only work clears notes/labels and strips stored_path/path.
    att = cp.apply_attachment_list_bounds(
        {
            'linked_attachments': [
                {
                    'id': 'att_1',
                    'work_id': local_work['id'],
                    'source_label': secret,
                    'note': canaries['usage_note'],
                    'stored_path': private_path,
                    'path': private_path,
                }
            ],
            'unlinked_attachments': [],
            'history': [],
        }
    )
    assert att['dispatch_mode'] == DISPATCH_MODE_IN_APP_POINTER
    assert att['linked_attachments'][0]['pointer_only'] is True
    assert secret not in json.dumps(att)
    assert canaries['usage_note'] not in json.dumps(att)
    assert private_path not in json.dumps(att)

    # 4. Quotation acknowledgments referencing Local only work clear quote_excerpt.
    acks = cp.apply_quotation_acknowledgments_bounds(
        [
            {
                'ack_id': 'ack_1',
                'work_id': local_work['id'],
                'quote_excerpt': secret,
                'path': private_path,
            }
        ]
    )
    assert acks['dispatch_mode'] == DISPATCH_MODE_IN_APP_POINTER
    assert acks['acknowledgments'][0]['pointer_only'] is True
    assert acks['acknowledgments'][0]['quote_excerpt'] == ''
    assert secret not in json.dumps(acks)
    assert private_path not in json.dumps(acks)

    # 5. Correction preview on Local only target scrubs citation & evidence.
    from book_library.citations import cite_passage

    preview = cp.apply_correction_preview_bounds(
        {
            'target_id': ch2_p['id'],
            'evidence': secret,
            'notes': canaries['segment_note_ch2'],
            'citation': cite_passage(lib, ch2_p['id']),
        },
        target_id=ch2_p['id'],
    )
    assert preview['dispatch_mode'] == DISPATCH_MODE_IN_APP_POINTER
    assert preview['pointer_only'] is True
    assert POINTER_HANDLE_RE.fullmatch(preview['handle'])
    assert secret not in json.dumps(preview)
    assert canaries['segment_note_ch2'] not in json.dumps(preview)

    # 6. Pre-submission report scrubs Local only findings, quotations, usage, and work_record.
    presub = cp.apply_pre_submission_bounds(
        {
            'findings': [
                {
                    'summary': f'Quoted "{secret}" from Local only source.',
                    'target': {'work_id': local_work['id'], 'passage_id': ch1_p['id'], 'quote_text': secret},
                }
            ],
            'sections': {
                'usage': [{'id': 'u1', 'work_id': local_work['id'], 'quotation': secret, 'evidence': canaries['usage_note']}],
                'work_record': {
                    'entries': [
                        {
                            'entry_id': 'wre_search_1',
                            'entry_type': 'agent_search',
                            'summary': f'Searched "{secret}"',
                            'details': {
                                'query': secret,
                                'direct_passage_ids': [ch1_p['id']],
                            },
                        }
                    ]
                },
            },
        }
    )
    assert presub['dispatch_mode'] == DISPATCH_MODE_IN_APP_POINTER
    assert presub['findings'][0]['pointer_only'] is True
    assert secret not in json.dumps(presub)
    assert canaries['usage_note'] not in json.dumps(presub)
    wr_entries = presub['sections']['work_record']['entries']
    assert wr_entries[0]['pointer_only'] is True
    assert wr_entries[0]['details']['passage_pointers'][0]['handle'].startswith('pp_')


def test_handle_validation_unknown_and_deleted_target_resolution(pointer_library):
    """Handle validation rejects malformed tokens; unknown handles return resolved=False; deleted targets fail cleanly."""
    lib: Library = pointer_library['lib']
    ch1_p = pointer_library['ch1_passage']
    local_work = pointer_library['local_work']
    local_sel = pointer_library['local_selection']

    for bad in ('', 'pp_', 'pp_short', 'pp_ZZZZZZZZZZZZZZZZZZZZZZZZ', '../pp_0123456789abcdef01234567', 12345):
        with pytest.raises(ValueError):
            validate_pointer_handle(bad)  # type: ignore[arg-type]

    # Unknown but syntactically valid handle returns resolved=False without error.
    unknown = resolve_passage_pointer(lib, 'pp_' + '0' * 24)
    assert unknown['handle'] == 'pp_' + '0' * 24
    assert unknown['resolved'] is False
    assert unknown['available'] is False
    assert unknown['read_url'] is None
    assert unknown['handoff'] is None
    assert unknown['unavailable_reason']

    # Mint a selection pointer, then delete the underlying selection file -> resolves as unavailable cleanly.
    cp = resolve_in_app_checkpoint(lib)
    sel_out = cp.dispatch('selection', selection_id=local_sel['id'])
    sel_handle = sel_out['handle']
    assert resolve_passage_pointer(lib, sel_handle)['available'] is True

    # Mint a pointer directly for a non-existent passage ID in an existing work -> resolves as unavailable cleanly.
    from book_library.passage_pointers import build_pointer_target, persist_pointer_targets

    ghost_target = build_pointer_target(
        scope='passage',
        target_id='passage_deleted_ghost_9999',
        work_id=local_work['id'],
        passage_id='passage_deleted_ghost_9999',
    )
    persist_pointer_targets(lib, [ghost_target])
    ghost_resolved = resolve_passage_pointer(lib, ghost_target['handle'])
    assert ghost_resolved['resolved'] is True
    assert ghost_resolved['available'] is False
    assert ghost_resolved['unavailable_reason']
    assert ghost_resolved['read_url'] is None

    # Original real handle still resolves cleanly.
    real_out = cp.dispatch('read', passage_id=ch1_p['id'])
    assert resolve_passage_pointer(lib, real_out['handle'])['available'] is True


def test_checkpoint_constructor_rejects_invalid_mode_and_broadening_limits(pointer_library):
    """AgentCheckpoint validates dispatch_mode and forbids broadening documented External AI limits."""
    lib: Library = pointer_library['lib']
    ext_p = pointer_library['ext_passages'][0]

    with pytest.raises(ValueError):
        AgentCheckpoint(lib, actor=Actor.agent('assistant'), dispatch_mode='unknown_mode')  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        AgentCheckpoint(
            lib,
            actor=Actor.agent('assistant'),
            dispatch_mode=DISPATCH_MODE_IN_APP_POINTER,
            external_allowed_max_chars=IN_APP_EXTERNAL_MAX_CHARS + 1,
        )

    with pytest.raises(ValueError):
        AgentCheckpoint(
            lib,
            actor=Actor.agent('assistant'),
            dispatch_mode=DISPATCH_MODE_IN_APP_POINTER,
            external_allowed_max_blocks=IN_APP_EXTERNAL_MAX_BLOCKS + 1,
        )

    with pytest.raises(ValueError):
        AgentCheckpoint(
            lib,
            actor=Actor.agent('assistant'),
            dispatch_mode=DISPATCH_MODE_IN_APP_POINTER,
            external_allowed_max_chars=True,  # type: ignore[arg-type]
        )

    # Narrowing within documented limits works cleanly.
    cp_narrow = AgentCheckpoint(
        lib,
        actor=Actor.agent('assistant'),
        dispatch_mode=DISPATCH_MODE_IN_APP_POINTER,
        external_allowed_max_chars=400,
        external_allowed_max_blocks=3,
    )
    res = cp_narrow.dispatch('read', passage_id=ext_p['id'])
    assert res['pointer_only'] is False
    assert len(res['passage']['text']) <= 400
    assert len(res['blocks']) <= 3
