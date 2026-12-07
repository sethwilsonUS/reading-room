"""Synthetic unit, HTTP, and checkpoint tests for footnote/endnote bibliographic-fact checking."""
from __future__ import annotations

import base64
from io import BytesIO
import json
from pathlib import Path
import typing
import urllib.request
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from book_library import (
    agent_checkpoint,
    footnote_check,
    pre_submission_check,
    quotation_check,
    studio,
    ui_models,
)
from book_library.agent_checkpoint import (
    AgentCheckpoint,
    DISPATCH_MODE_AGENT_CLI,
    DISPATCH_MODE_IN_APP_POINTER,
)
from book_library.footnote_check import NOT_IN_LIBRARY_MESSAGE
from book_library.service import Library
from book_library.web import create_app
from book_library.work_record import models as wr_models, pre_submission as wr_pre_sub
from book_library.work_record.models import Actor
from book_library.work_records import work_record_store
from test_service import docx


def _xml_escape(text: str) -> str:
    return text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def _render_runs_xml(runs: list[dict[str, object]]) -> str:
    parts: list[str] = []
    for run in runs:
        if 'footnote_id' in run:
            parts.append(f'<w:r><w:footnoteReference w:id="{run["footnote_id"]}"/></w:r>')
        elif 'endnote_id' in run:
            parts.append(f'<w:r><w:endnoteReference w:id="{run["endnote_id"]}"/></w:r>')
        elif 'zotero_csl' in run:
            payload = 'ADDIN ZOTERO_ITEM CSL_CITATION ' + json.dumps(run['zotero_csl'])
            escaped_payload = _xml_escape(payload)
            display = _xml_escape(str(run.get('display', '')))
            parts.append(
                '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                f'<w:r><w:instrText xml:space="preserve">{escaped_payload}</w:instrText></w:r>'
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                f'<w:r><w:t xml:space="preserve">{display}</w:t></w:r>'
                '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
            )
        else:
            rpr = '<w:rPr><w:i/></w:rPr>' if run.get('italic') else ''
            parts.append(f'<w:r>{rpr}<w:t xml:space="preserve">{_xml_escape(str(run.get("text", "")))}</w:t></w:r>')
    return ''.join(parts)


def _make_docx_bytes(
    body_paragraphs: list[str | list[dict[str, object]]],
    *,
    footnotes: dict[str, str | list[dict[str, object]]] | None = None,
    endnotes: dict[str, str | list[dict[str, object]]] | None = None,
) -> bytes:
    """Build a synthetic .docx with body paragraphs, footnotes, endnotes, italics, and Zotero fields."""
    body_xml: list[str] = []
    for para in body_paragraphs:
        if isinstance(para, str):
            body_xml.append(f'<w:p><w:r><w:t xml:space="preserve">{_xml_escape(para)}</w:t></w:r></w:p>')
        else:
            body_xml.append(f'<w:p>{_render_runs_xml(para)}</w:p>')

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{"".join(body_xml)}</w:body>'
        '</w:document>'
    )
    buf = BytesIO()
    with ZipFile(buf, 'w') as zf:
        zf.writestr(
            '[Content_Types].xml',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '</Types>',
        )
        zf.writestr('word/document.xml', doc_xml)
        if footnotes:
            fn_parts: list[str] = []
            for nid, content in footnotes.items():
                inner = (
                    f'<w:r><w:t xml:space="preserve">{_xml_escape(content)}</w:t></w:r>'
                    if isinstance(content, str)
                    else _render_runs_xml(content)
                )
                fn_parts.append(f'<w:footnote w:id="{nid}"><w:p>{inner}</w:p></w:footnote>')
            zf.writestr(
                'word/footnotes.xml',
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f'{"".join(fn_parts)}'
                '</w:footnotes>',
            )
        if endnotes:
            en_parts: list[str] = []
            for nid, content in endnotes.items():
                inner = (
                    f'<w:r><w:t xml:space="preserve">{_xml_escape(content)}</w:t></w:r>'
                    if isinstance(content, str)
                    else _render_runs_xml(content)
                )
                en_parts.append(f'<w:endnote w:id="{nid}"><w:p>{inner}</w:p></w:endnote>')
            zf.writestr(
                'word/endnotes.xml',
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:endnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f'{"".join(en_parts)}'
                '</w:endnotes>',
            )
    return buf.getvalue()


def _make_epub(path: Path, *, title: str, author: str, chapter_title: str, body_text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr(
            'META-INF/container.xml',
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            '</container>',
        )
        zf.writestr(
            'OEBPS/content.opf',
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:title>{_xml_escape(title)}</dc:title>'
            f'<dc:creator>{_xml_escape(author)}</dc:creator>'
            '</metadata>'
            '<manifest><item id="ch1" href="xhtml/ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="ch1"/></spine>'
            '</package>',
        )
        zf.writestr(
            'OEBPS/xhtml/ch1.xhtml',
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            f'<head><title>{_xml_escape(title)}</title></head>'
            f'<body><h1>{_xml_escape(chapter_title)}</h1><p>{_xml_escape(body_text)}</p></body></html>',
        )
    return path


def _build_synthetic_library(tmp_path: Path) -> dict[str, object]:
    """Create a rich synthetic library covering editions, formats, anthologies, translators, and verification states."""
    root = tmp_path / 'library'

    # 1a & 1b: Two editions of the same title ("River Chronicles" by Elena Vance):
    #          1st ed. (1997, verified) and 2nd ed. (2004, EPUB, verified).
    rc_1997 = docx(
        root / 'River Chronicles 1997' / 'River1997.docx',
        [
            ('Heading1', 'Chapter 1'),
            'Early river currents shaped the stone embankment long before the ferry opened.',
        ],
    )
    rc_2004 = _make_epub(
        root / 'River Chronicles 2004' / 'River2004.epub',
        title='River Chronicles',
        author='Elena Vance',
        chapter_title='Chapter 1',
        body_text='Revised river currents reshaped the harbor pier across two decades of storms.',
    )

    # 2: Edited anthology ("Collected Harbor Essays", ed. Arthur Finch, 2021, verified)
    #    Chapter 1 by Clara Sato (verified); Chapter 2 unrecorded contributor.
    anthology = docx(
        root / 'Collected Harbor Essays' / 'Anthology.docx',
        [
            ('Heading1', 'Lanterns at Low Tide'),
            'Tidal lanterns guide the morning ferry past the northern shoals.',
            ('Heading1', 'Unattributed Harbor Notes'),
            'Timber pilings require annual inspection before winter storms arrive.',
        ],
    )

    # 3: Translated work ("Northern Letters" by Martin Brandt, trans. Nora Klein, 2019, verified)
    translated = docx(
        root / 'Northern Letters' / 'Letters.docx',
        [
            ('Heading1', 'Letter One'),
            'Winter mail ships crossed the frozen sound only when the fog lifted.',
        ],
    )

    # 4: Recorded-but-unverified book ("Pine Ridge Almanac" by Owen Mercer, 2016, unverified catalog metadata)
    unverified_book = docx(
        root / 'Pine Ridge Almanac' / 'Almanac.docx',
        [
            ('Heading1', 'Autumn Ledger'),
            'Orchard ladders stood along the ridge until the first hard frost arrived.',
        ],
    )

    # 5: Format-only catalog edition trap ("Cedar Watch" by Tessa Brooks, 2022, verified; catalog says "EPUB edition")
    format_book = docx(
        root / 'Cedar Watch' / 'CedarWatch.docx',
        [
            ('Heading1', 'Signal Tower'),
            'Watchkeepers logged every lantern flash from the cedar cliff station.',
        ],
    )

    (root / '.catalog').mkdir(parents=True, exist_ok=True)
    (root / '.catalog' / 'library.json').write_text(
        json.dumps(
            {
                'books': [
                    {
                        'title': 'River Chronicles',
                        'author': 'Elena Vance',
                        'folder': str(rc_1997.parent),
                        'files': [{'path': str(rc_1997), 'name': rc_1997.name, 'format': 'docx'}],
                        'publication_year': '1997',
                        'edition': '1st edition',
                    },
                    {
                        'title': 'River Chronicles',
                        'author': 'Elena Vance',
                        'folder': str(rc_2004.parent),
                        'files': [{'path': str(rc_2004), 'name': rc_2004.name, 'format': 'epub'}],
                        'publication_year': '2004',
                        'edition': '2nd edition',
                        'format': 'EPUB',
                    },
                    {
                        'title': 'Collected Harbor Essays',
                        'author': 'Arthur Finch',
                        'folder': str(anthology.parent),
                        'files': [{'path': str(anthology), 'name': anthology.name, 'format': 'docx'}],
                        'publication_year': '2021',
                    },
                    {
                        'title': 'Northern Letters',
                        'author': 'Martin Brandt',
                        'folder': str(translated.parent),
                        'files': [{'path': str(translated), 'name': translated.name, 'format': 'docx'}],
                        'publication_year': '2019',
                    },
                    {
                        'title': 'Pine Ridge Almanac',
                        'author': 'Owen Mercer',
                        'folder': str(unverified_book.parent),
                        'files': [{'path': str(unverified_book), 'name': unverified_book.name, 'format': 'docx'}],
                        'publication_year': '2016',
                        'edition': '1st edition',
                    },
                    {
                        'title': 'Cedar Watch',
                        'author': 'Tessa Brooks',
                        'folder': str(format_book.parent),
                        'files': [{'path': str(format_book), 'name': format_book.name, 'format': 'docx'}],
                        'publication_year': '2022',
                        'edition': 'EPUB edition',
                    },
                ]
            }
        ),
        encoding='utf-8',
    )

    lib = Library(root)
    lib.sync(semantic=False)

    books = lib.books()
    rc_1997_work = next(b for b in books if b['title'] == 'River Chronicles' and b.get('metadata', {}).get('publication_year') == '1997')
    rc_2004_work = next(b for b in books if b['title'] == 'River Chronicles' and b.get('metadata', {}).get('publication_year') == '2004')
    anth_work = next(b for b in books if b['title'] == 'Collected Harbor Essays')
    trans_work = next(b for b in books if b['title'] == 'Northern Letters')
    unver_work = next(b for b in books if b['title'] == 'Pine Ridge Almanac')
    fmt_work = next(b for b in books if b['title'] == 'Cedar Watch')

    # Verify bibliography for verified works
    lib.annotate(
        rc_1997_work['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'River Chronicles',
                'authors': [{'given': 'Elena', 'family': 'Vance'}],
                'year': '1997',
                'edition': '1st edition',
                'publisher': 'Harbor Press',
            },
            'verified_fields': ['title', 'authors', 'year', 'edition'],
            'evidence': 'Synthetic title page of 1st edition (1997).',
            'status': 'confirmed',
        },
    )
    lib.annotate(
        rc_2004_work['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'River Chronicles',
                'authors': [{'given': 'Elena', 'family': 'Vance'}],
                'year': '2004',
                'edition': '2nd edition',
                'publisher': 'Harbor Press',
                'format': 'EPUB',
            },
            'verified_fields': ['title', 'authors', 'year', 'edition'],
            'evidence': 'Synthetic copyright page of 2nd edition EPUB (2004).',
            'status': 'confirmed',
        },
    )
    lib.annotate(
        anth_work['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'Collected Harbor Essays',
                'authors': [],
                'editors': [{'given': 'Arthur', 'family': 'Finch'}],
                'year': '2021',
                'publisher': 'Harbor Press',
            },
            'verified_fields': ['title', 'authors', 'editors', 'year'],
            'evidence': 'Synthetic anthology title page listing Arthur Finch as editor.',
            'status': 'confirmed',
        },
    )
    # Annotate Chapter 1 contributor on the anthology
    with lib._db() as db:
        sec_rows = db.execute('SELECT id, data FROM sections WHERE work_id = ?', (anth_work['id'],)).fetchall()
        lantern_sec = next(json.loads(r['data']) for r in sec_rows if json.loads(r['data']).get('title') == 'Lanterns at Low Tide')
    lib.annotate(
        lantern_sec['id'],
        {
            'field': 'bibliography',
            'value': {
                'type': 'chapter',
                'title': 'Lanterns at Low Tide',
                'authors': [{'given': 'Clara', 'family': 'Sato'}],
            },
            'verified_fields': ['title', 'authors'],
            'evidence': 'Synthetic essay byline for Clara Sato.',
            'status': 'confirmed',
        },
    )
    lib.annotate(
        trans_work['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'Northern Letters',
                'authors': [{'given': 'Martin', 'family': 'Brandt'}],
                'translators': [{'given': 'Nora', 'family': 'Klein'}],
                'year': '2019',
                'publisher': 'Harbor Press',
            },
            'verified_fields': ['title', 'authors', 'translators', 'year'],
            'evidence': 'Synthetic title page distinguishing author and translator.',
            'status': 'confirmed',
        },
    )
    lib.annotate(
        fmt_work['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'Cedar Watch',
                'authors': [{'given': 'Tessa', 'family': 'Brooks'}],
                'year': '2022',
                'publisher': 'Harbor Press',
                'format': 'Bookshare Word edition',
            },
            'verified_fields': ['title', 'authors', 'year'],
            'evidence': 'Synthetic title page of Cedar Watch (2022).',
            'status': 'confirmed',
        },
    )

    # Create a course + project
    course = lib.create_course(term='Spring 2027', title='Footnote Verification Seminar')
    project = lib.create_project(title='Harbor Historiography Paper', course_id=course['id'])

    return {
        'lib': lib,
        'project': project,
        'rc_1997': rc_1997_work,
        'rc_2004': rc_2004_work,
        'anthology': anth_work,
        'lantern_sec': lantern_sec,
        'translated': trans_work,
        'unverified': unver_work,
        'format_book': fmt_work,
    }


def _create_selection_for_work(lib: Library, work_id: str, project_id: str) -> dict[str, object]:
    with lib._db() as db:
        unit_row = db.execute(
            'SELECT id FROM reading_units WHERE work_id = ? ORDER BY ordinal LIMIT 1',
            (work_id,),
        ).fetchone()
        assert unit_row is not None
    unit_data = lib.read_unit(unit_row['id'])
    body_block = next(b for b in unit_data['blocks'] if b.get('kind') != 'heading')
    sel = lib.create_selection(
        unit_row['id'],
        [{'block_id': body_block['id'], 'start': 0, 'end': len(body_block['text'])}],
        project_id=project_id,
    )
    return sel


def _client_with_csrf(lib: Library) -> tuple[TestClient, dict[str, str]]:
    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://127.0.0.1:18765')
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    headers = {
        'Origin': 'http://127.0.0.1:18765',
        'X-CSRF-Token': boot.json()['csrf'],
        'Accept': 'application/json',
    }
    return client, headers


def test_receipt_pins_quoted_edition_and_reports_plain_language_verified_mismatch(tmp_path: Path) -> None:
    fx = _build_synthetic_library(tmp_path)
    lib: Library = fx['lib']  # type: ignore[assignment]
    project = fx['project']  # type: ignore[assignment]
    rc_2004 = fx['rc_2004']  # type: ignore[assignment]

    # Save a quotation receipt from the 2nd edition (2004)
    sel = _create_selection_for_work(lib, rc_2004['id'], project['id'])
    receipt_id = sel['quotation_receipt']['receipt_id']

    # Case 1: Saved selection quote matches the quoted passage in the draft even without an explicit token
    draft_no_token = _make_docx_bytes(
        [
            [
                {'text': 'Vance argues that "Revised river currents reshaped the harbor pier across two decades of storms."'},
                {'footnote_id': '7'},
            ]
        ],
        footnotes={
            '7': [
                {'text': 'Elena Vance, '},
                {'text': 'River Chronicles', 'italic': True},
                {'text': ' (Harbor Press, 1997), 42.'},
            ],
        },
    )
    report = lib.check_footnotes(
        raw_bytes=draft_no_token,
        fmt='docx',
        filename='seminar-draft.docx',
        project_id=project['id'],
    )
    assert report['total_notes'] == 1
    assert report['open_mismatches_count'] == 1
    item = report['items'][0]
    assert item['note_id'] == '7'
    assert item['match_method'] == 'quotation_receipt'
    assert item['source_match']['work_id'] == rc_2004['id']
    assert item['source_match']['receipt_id'] == receipt_id
    assert item['status'] == 'mismatch'
    assert item['metadata_verification'] == 'verified'
    assert 'Note 7 says 1997; the copy you quoted is the 2nd edition, 2004 (verified).' in item['summary']
    assert 'year' in item['mismatched_fields']
    assert 'edition' in item['mismatched_fields']

    # Case 2: Explicit receipt ID in a footnote without quoting prose still pins the exact copy
    md_explicit = (
        'Vance discusses the harbor pier.[^7]\n\n'
        f'[^7]: Elena Vance, *River Chronicles* (Harbor Press, 1997), 42. [{receipt_id}]\n'
    )
    rep_exp = lib.check_footnotes(text=md_explicit, fmt='md', filename='draft.md', project_id=project['id'])
    assert rep_exp['items'][0]['match_method'] == 'quotation_receipt'
    assert rep_exp['items'][0]['source_match']['work_id'] == rc_2004['id']
    assert rep_exp['items'][0]['status'] == 'mismatch'


def test_edition_vs_book_format_differences_are_never_edition_errors(tmp_path: Path) -> None:
    fx = _build_synthetic_library(tmp_path)
    lib: Library = fx['lib']  # type: ignore[assignment]
    project = fx['project']  # type: ignore[assignment]
    rc_2004 = fx['rc_2004']  # type: ignore[assignment]

    # Format differences alone across hardback, paperback, EPUB, PDF, Kindle edition, Bookshare Word edition
    draft = '\n'.join([
        'Check one.[^1] Check two.[^2] Check three.[^3] Check four.[^4] Check five.[^5] Check six.[^6]',
        '',
        '[^1]: Elena Vance, *River Chronicles*, 2nd ed., paperback (Harbor Press, 2004), 42.',
        '[^2]: Tessa Brooks, *Cedar Watch*, hardback (Harbor Press, 2022), 18.',
        '[^3]: Tessa Brooks, *Cedar Watch*, Kindle edition (Harbor Press, 2022), 19.',
        '[^4]: Tessa Brooks, *Cedar Watch*, PDF (Harbor Press, 2022), 20.',
        '[^5]: Tessa Brooks, *Cedar Watch*, Bookshare Word edition (Harbor Press, 2022), 21.',
        '[^6]: Elena Vance, *River Chronicles*, 1st ed., paperback (Harbor Press, 2004), 42.',
    ])
    # Quote from 2nd ed. on note 6 to pin 2nd ed. copy so note 6 is a genuine edition mismatch (1st vs 2nd)
    draft_with_quote = (
        'Check one.[^1] Check two.[^2] Check three.[^3] Check four.[^4] Check five.[^5] '
        '"Revised river currents reshaped the harbor pier across two decades of storms."[^6]\n\n'
        + '\n'.join(draft.splitlines()[2:])
    )
    report = lib.check_footnotes(text=draft_with_quote, fmt='md', filename='formats.md', project_id=project['id'])
    by_id = {it['note_id']: it for it in report['items']}

    for ok_id in ('1', '2', '3', '4', '5'):
        assert by_id[ok_id]['status'] == 'matched_verified', (ok_id, by_id[ok_id]['summary'])
        assert 'edition' not in by_id[ok_id]['mismatched_fields']
        ed_comp = next(fc for fc in by_id[ok_id]['field_comparisons'] if fc['field'] == 'edition')
        assert ed_comp['status'] in ('match', 'format_only_difference')

    # Note 6 states 1st ed. against verified 2nd edition copy -> genuine edition mismatch!
    assert by_id['6']['status'] == 'mismatch'
    assert by_id['6']['source_match']['work_id'] == rc_2004['id']
    assert by_id['6']['mismatched_fields'] == ['edition']


def test_anthology_contributors_editors_and_translators_kept_distinct(tmp_path: Path) -> None:
    fx = _build_synthetic_library(tmp_path)
    lib: Library = fx['lib']  # type: ignore[assignment]
    project = fx['project']  # type: ignore[assignment]

    draft_bytes = _make_docx_bytes(
        [
            # 1: Correct essay citation (Clara Sato in Collected Harbor Essays, ed. Arthur Finch)
            [{'text': 'Sato writes, "Tidal lanterns guide the morning ferry past the northern shoals."'}, {'footnote_id': '1'}],
            # 2: Editor conflation trap — quotes Clara Sato's essay but credits volume editor Arthur Finch as author
            [{'text': 'As argued, "Tidal lanterns guide the morning ferry past the northern shoals."'}, {'footnote_id': '2'}],
            # 3: Whole edited volume cited correctly WITH "ed."
            [{'text': 'See the edited collection as a whole.'}, {'footnote_id': '3'}],
            # 4: Whole edited volume cited WITHOUT "ed." -> mismatch!
            [{'text': 'Another reference to the edited collection.'}, {'footnote_id': '4'}],
            # 5: Translator credited as author trap (Nora Klein vs author Martin Brandt)
            [{'text': 'Brandt observed, "Winter mail ships crossed the frozen sound only when the fog lifted."'}, {'footnote_id': '5'}],
            # 6: Unrecorded anthology chapter contributor (should NOT falsely blame volume editor!)
            [{'text': 'Notes record, "Timber pilings require annual inspection before winter storms arrive."'}, {'footnote_id': '6'}],
            # 7: Endnote citing Clara Sato's essay while naming editor Arthur Finch as author (bibliographic match)
            [{'text': 'Endnote essay citation.'}, {'endnote_id': '1'}],
        ],
        footnotes={
            '1': [
                {'text': 'Clara Sato, "Lanterns at Low Tide," in '},
                {'text': 'Collected Harbor Essays', 'italic': True},
                {'text': ', ed. Arthur Finch (Harbor Press, 2021), 15.'},
            ],
            '2': [
                {'text': 'Arthur Finch, '},
                {'text': 'Collected Harbor Essays', 'italic': True},
                {'text': ' (Harbor Press, 2021), 15.'},
            ],
            '3': [
                {'text': 'Arthur Finch, ed., '},
                {'text': 'Collected Harbor Essays', 'italic': True},
                {'text': ' (Harbor Press, 2021).'},
            ],
            '4': [
                {'text': 'Arthur Finch, '},
                {'text': 'Collected Harbor Essays', 'italic': True},
                {'text': ' (Harbor Press, 2021).'},
            ],
            '5': [
                {'text': 'Nora Klein, '},
                {'text': 'Northern Letters', 'italic': True},
                {'text': ' (Harbor Press, 2019), 8.'},
            ],
            '6': [
                {'text': 'Guest Writer, "Unattributed Harbor Notes," in '},
                {'text': 'Collected Harbor Essays', 'italic': True},
                {'text': ', ed. Arthur Finch (Harbor Press, 2021), 40.'},
            ],
        },
        endnotes={
            '1': [
                {'text': 'Arthur Finch, "Lanterns at Low Tide," in '},
                {'text': 'Collected Harbor Essays', 'italic': True},
                {'text': ' (Harbor Press, 2021), 16.'},
            ],
        },
    )

    report = lib.check_footnotes(raw_bytes=draft_bytes, fmt='docx', filename='anthology-check.docx', project_id=project['id'])
    by_key = {(it['note_type'], it['note_id']): it for it in report['items']}

    # 1: Correct contributor citation passes with verified metadata
    assert by_key[('footnote', '1')]['status'] == 'matched_verified'

    # 2: Quoting Clara Sato's essay while crediting editor Arthur Finch is caught!
    assert by_key[('footnote', '2')]['status'] == 'mismatch'
    assert 'author' in by_key[('footnote', '2')]['mismatched_fields']
    assert 'Clara Sato' in by_key[('footnote', '2')]['summary']
    assert 'editor' in by_key[('footnote', '2')]['summary'].lower()

    # 3: Whole edited volume with "ed." matches verified metadata
    assert by_key[('footnote', '3')]['status'] == 'matched_verified'

    # 4: Whole edited volume without "ed." is flagged
    assert by_key[('footnote', '4')]['status'] == 'mismatch'
    assert 'author' in by_key[('footnote', '4')]['mismatched_fields']
    assert 'editor' in by_key[('footnote', '4')]['summary'].lower()

    # 5: Translator credited as author is flagged
    assert by_key[('footnote', '5')]['status'] == 'mismatch'
    assert 'author' in by_key[('footnote', '5')]['mismatched_fields']
    assert 'translator' in by_key[('footnote', '5')]['summary'].lower()
    assert 'Martin Brandt' in by_key[('footnote', '5')]['summary']

    # 6: Unrecorded contributor in anthology is NOT falsely flagged as a mismatch against the editor
    assert by_key[('footnote', '6')]['status'] != 'mismatch'
    author_fc6 = next(fc for fc in by_key[('footnote', '6')]['field_comparisons'] if fc['field'] == 'author')
    assert author_fc6['status'] == 'unknown_in_library'

    # 7: Endnote citing essay under volume editor is caught cleanly
    assert by_key[('endnote', '1')]['status'] == 'mismatch'
    assert 'Clara Sato' in by_key[('endnote', '1')]['summary']


def test_uncertain_matches_outside_sources_unverified_metadata_ibid_zotero_and_commentary(
    tmp_path: Path,
) -> None:
    fx = _build_synthetic_library(tmp_path)
    lib: Library = fx['lib']  # type: ignore[assignment]
    project = fx['project']  # type: ignore[assignment]

    draft_bytes = _make_docx_bytes(
        [
            [{'text': 'Note 1 ambiguous multi-edition.'}, {'footnote_id': '1'}],
            [{'text': 'Note 2 Ibid after uncertain.'}, {'footnote_id': '2'}],
            [{'text': 'Note 3 recorded unverified match.'}, {'footnote_id': '3'}],
            [{'text': 'Note 4 Ibid after matched unverified.'}, {'footnote_id': '4'}],
            [{'text': 'Note 5 recorded unverified year mismatch.'}, {'footnote_id': '5'}],
            [{'text': 'Note 6 outside source.'}, {'footnote_id': '6'}],
            [{'text': 'Note 7 different book by same author.'}, {'footnote_id': '7'}],
            [{'text': 'Note 8 author-only ambiguous.'}, {'footnote_id': '8'}],
            [{'text': 'Note 9 Zotero CSL citation.'}, {'footnote_id': '9'}],
            [{'text': 'Note 10 pure commentary.'}, {'footnote_id': '10'}],
        ],
        footnotes={
            # 1: Two editions of River Chronicles in library, no year/edition/receipt -> uncertain_match (never mismatch!)
            '1': [{'text': 'Elena Vance, '}, {'text': 'River Chronicles', 'italic': True}, {'text': ', 45.'}],
            # 2: Ibid. right after an uncertain note -> uncertain_match
            '2': 'Ibid., 46.',
            # 3: Matches Pine Ridge Almanac (catalog metadata only -> recorded_unverified!)
            '3': [{'text': 'Owen Mercer, '}, {'text': 'Pine Ridge Almanac', 'italic': True}, {'text': ' (Valley Press, 2016), 12.'}],
            # 4: Ibid. after unambiguous match -> matched_unverified
            '4': 'Ibid., 14.',
            # 5: Wrong year against Pine Ridge Almanac (unverified metadata -> wording says recorded, not yet verified!)
            '5': [{'text': 'Owen Mercer, '}, {'text': 'Pine Ridge Almanac', 'italic': True}, {'text': ' (Valley Press, 2011), 15.'}],
            # 6: Outside source not in library
            '6': [{'text': 'Dora Halstead, '}, {'text': 'Unowned Maritime Atlas', 'italic': True}, {'text': ' (Distant Press, 2018), 77.'}],
            # 7: Different book by an author who IS in library -> must NOT falsely match River Chronicles!
            '7': [{'text': 'Elena Vance, '}, {'text': 'Desert Cartography', 'italic': True}, {'text': ' (Canyon Press, 2020), 9.'}],
            # 8: Author-only citation -> uncertain_match
            '8': 'Mercer, 22.',
            # 9: Zotero CSL JSON footnote (matching verified Northern Letters with wrong year -> mismatch)
            '9': [
                {
                    'zotero_csl': {
                        'citationItems': [
                            {
                                'itemData': {
                                    'title': 'Northern Letters',
                                    'author': [{'given': 'Martin', 'family': 'Brandt'}],
                                    'issued': {'date-parts': [[2015]]},
                                }
                            }
                        ]
                    },
                    'display': 'Martin Brandt, Northern Letters (Harbor Press, 2015), 11.',
                }
            ],
            # 10: Pure commentary note (no citation cues) -> skipped cleanly
            '10': 'This debate began in the late nineteenth century and shaped local municipal planning.',
        },
    )

    report = lib.check_footnotes(raw_bytes=draft_bytes, fmt='docx', filename='cases.docx', project_id=project['id'])
    assert report['skipped_non_citation_count'] == 1
    assert report['total_notes'] == 9
    by_id = {it['note_id']: it for it in report['items']}

    # 1 & 2: Uncertain match (never reported as an error!)
    assert by_id['1']['status'] == 'uncertain_match'
    assert len(by_id['1']['candidates']) == 2
    assert 'not reported as an error' in by_id['1']['summary'].lower()
    assert by_id['2']['status'] == 'uncertain_match'

    # 3 & 4: Recorded-but-unverified metadata explicitly distinguished from verified!
    assert by_id['3']['status'] == 'matched_unverified'
    assert by_id['3']['metadata_verification'] == 'recorded_unverified'
    assert 'recorded, not yet verified' in by_id['3']['summary'].lower()
    assert by_id['4']['match_method'] == 'ibid'
    assert by_id['4']['status'] == 'matched_unverified'

    # 5: Mismatch against recorded-but-unverified metadata states "recorded, not yet verified" (never "verified")
    assert by_id['5']['status'] == 'mismatch'
    assert by_id['5']['metadata_verification'] == 'recorded_unverified'
    assert 'recorded, not yet verified' in by_id['5']['summary'].lower()
    assert '(verified)' not in by_id['5']['summary']

    # 6 & 7: Outside sources report exact phrase "Not checked: not in your library", never passing
    for out_id in ('6', '7'):
        assert by_id[out_id]['status'] == 'not_in_library'
        assert by_id[out_id]['status_label'] == NOT_IN_LIBRARY_MESSAGE
        assert NOT_IN_LIBRARY_MESSAGE in by_id[out_id]['summary']

    # 8: Author-only is uncertain, never mismatch
    assert by_id['8']['status'] == 'uncertain_match'

    # 9: Zotero CSL JSON parsed & mismatch detected against verified metadata
    assert by_id['9']['parsed_citation']['zotero_detected'] is True
    assert by_id['9']['status'] == 'mismatch'
    assert by_id['9']['metadata_verification'] == 'verified'
    assert '2015' in by_id['9']['summary'] and '2019' in by_id['9']['summary']


def test_studio_and_pre_submission_shared_acks_auto_expiration_guards_and_zero_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = _build_synthetic_library(tmp_path)
    lib: Library = fx['lib']  # type: ignore[assignment]
    project = fx['project']  # type: ignore[assignment]
    rc_2004 = fx['rc_2004']  # type: ignore[assignment]
    unver = fx['unverified']  # type: ignore[assignment]
    pid = project['id']

    # Forbid any outbound network calls
    def _forbid_network(*_args, **_kwargs):
        raise AssertionError('Footnote check must remain strictly local with zero network calls.')

    monkeypatch.setattr(urllib.request, 'urlopen', _forbid_network)

    _create_selection_for_work(lib, rc_2004['id'], pid)

    md_v1 = (
        'Vance writes, "Revised river currents reshaped the harbor pier across two decades of storms."[^1]\n'
        'See also Mercer.[^2] Outside claim.[^3]\n\n'
        '[^1]: Elena Vance, *River Chronicles* (Harbor Press, 1997), chap. 1.\n'
        '[^2]: Mercer, 12.\n'
        '[^3]: External Author, *Unowned Volume* (Outside Press, 2020), 5.\n'
    )

    client, headers = _client_with_csrf(lib)

    # 1. Studio page initially exposes empty footnote_acknowledgments
    page_res = client.get(f'/api/ui/projects/{pid}/studio')
    assert page_res.status_code == 200
    page_data = page_res.json()['data']
    assert page_data['footnote_report'] is None
    assert page_data['footnote_acknowledgments'] == []
    assert page_data['footnote_acknowledgments_unavailable'] is False

    # 2. Studio check returns both quotation report and footnote_report
    check_res = client.post(
        f'/api/projects/{pid}/studio/check-quotations',
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'paper-v1.md',
                'draft_format': 'md',
                'draft_base64': base64.b64encode(md_v1.encode('utf-8')).decode('ascii'),
            }
        },
    )
    assert check_res.status_code == 200
    body = check_res.json()
    fn_report = body['footnote_report']
    assert fn_report['total_notes'] == 3
    assert fn_report['open_mismatches_count'] == 1
    assert fn_report['uncertain_count'] == 1
    assert fn_report['not_in_library_count'] == 1
    assert '3 footnotes' in body['message']

    mismatch_item = next(it for it in fn_report['items'] if it['status'] == 'mismatch')
    assert mismatch_item['finding_kind'] == 'footnote_fact_mismatch'

    # 3. Pre-submission check surfaces mismatch as blocking and uncertain/not_in_library as non-blocking advisory
    pre_before = lib.pre_submission_check(pid, text=md_v1, fmt='md', filename='paper-v1.md')
    assert pre_before['ready'] is False
    assert pre_before['counts']['total_footnotes'] == 3
    assert pre_before['counts']['footnote_open_mismatches'] == 1
    assert pre_before['counts']['footnote_uncertain_count'] == 1
    assert pre_before['counts']['footnote_not_in_library_count'] == 1
    fn_findings = [f for f in pre_before['findings'] if f['section'] == 'footnotes']
    by_kind = {f['kind']: f for f in fn_findings}
    assert by_kind['footnote_fact_mismatch']['blocking'] is True
    assert by_kind['footnote_fact_mismatch']['blocks_when_open'] is True
    assert by_kind['footnote_match_uncertain']['blocking'] is False
    assert by_kind['footnote_match_uncertain']['blocks_when_open'] is False
    assert by_kind['footnote_not_in_library']['blocking'] is False
    assert by_kind['footnote_not_in_library']['blocks_when_open'] is False

    # 4. Agent actor is refused on acknowledgment endpoint (author-only!)
    with pytest.raises(ValueError, match='user actor'):
        lib.acknowledge_pre_submission_finding(
            pid,
            finding_kind=mismatch_item['finding_kind'],
            target_key=mismatch_item['target_key'],
            target_sha256=mismatch_item['target_sha256'],
            reason='Agent trying to ack',
            actor={'kind': 'agent', 'id': 'bot', 'name': 'bot'},
        )

    # 5. Author acknowledges mismatch via HTTP endpoint -> shared across Studio AND Pre-submission check!
    ack_res = client.post(
        f'/api/projects/{pid}/work-record/pre-submission-check/acknowledge',
        headers=headers,
        json={
            'fields': {
                'finding_kind': mismatch_item['finding_kind'],
                'target_key': mismatch_item['target_key'],
                'target_sha256': mismatch_item['target_sha256'],
                'reason': 'Citing 1997 pagination while cross-checking 2004 text.',
                'finding_label': 'Footnote 1 — Bibliographic mismatch',
                'request_id': 'fn_ack_shared_1',
            }
        },
    )
    assert ack_res.status_code == 200
    ack_id = ack_res.json()['acknowledgment']['acknowledgment_id']

    # Studio re-check sees it acknowledged
    check_after = lib.check_footnotes(text=md_v1, fmt='md', filename='paper-v1.md', project_id=pid)
    assert check_after['open_mismatches_count'] == 0
    assert check_after['acknowledged_count'] == 1
    m_after = next(it for it in check_after['items'] if it['status'] == 'mismatch')
    assert m_after['acknowledged'] is True

    # Pre-submission check sees it acknowledged -> ready (uncertain & not_in_library stay non-blocking!)
    pre_after = lib.pre_submission_check(pid, text=md_v1, fmt='md', filename='paper-v1.md')
    assert pre_after['ready'] is True
    assert pre_after['counts']['footnote_open_mismatches'] == 0
    assert pre_after['counts']['footnote_acknowledged'] == 1

    # Work record chain stays valid and recorded the acknowledgment
    wr_store = work_record_store(lib)
    assert wr_store.verify(pid).valid is True

    # 6a. Auto-expiration when note text changes
    md_edited = md_v1.replace('(Harbor Press, 1997), chap. 1.', '(Harbor Press, 1998), chap. 1.')
    check_expired_note = lib.check_footnotes(text=md_edited, fmt='md', filename='paper-v2.md', project_id=pid)
    m_exp1 = next(it for it in check_expired_note['items'] if it['status'] == 'mismatch')
    assert m_exp1['acknowledged'] is False
    assert m_exp1['expired_acknowledgment'] is not None
    assert m_exp1['expired_acknowledgment']['acknowledgment_id'] == ack_id

    # 6b. Auto-expiration when library metadata changes (even with identical note text!)
    lib.annotate(
        unver['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'Pine Ridge Almanac',
                'authors': [{'given': 'Owen', 'family': 'Mercer'}],
                'year': '2016',
                'edition': '1st edition',
            },
            'verified_fields': ['title', 'authors', 'year', 'edition'],
            'evidence': 'Verified synthetic title page.',
            'status': 'confirmed',
        },
    )
    # Acknowledge a mismatch on rc_2004, then update rc_2004 year metadata -> ack must expire!
    lib.annotate(
        rc_2004['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'River Chronicles',
                'authors': [{'given': 'Elena', 'family': 'Vance'}],
                'year': '2005',
                'edition': '2nd edition',
                'publisher': 'Harbor Press',
                'format': 'EPUB',
            },
            'verified_fields': ['title', 'authors', 'year', 'edition'],
            'evidence': 'Updated synthetic copyright year to 2005.',
            'status': 'confirmed',
        },
    )
    check_expired_meta = lib.check_footnotes(text=md_v1, fmt='md', filename='paper-v1.md', project_id=pid)
    m_exp2 = next(it for it in check_expired_meta['items'] if it['status'] == 'mismatch')
    assert m_exp2['acknowledged'] is False
    assert m_exp2['expired_acknowledgment'] is not None

    # 7. Revoke acknowledgment works, and archived project blocks new acks
    rev_res = client.post(
        f'/api/projects/{pid}/work-record/pre-submission-check/revoke',
        headers=headers,
        json={'fields': {'acknowledgment_id': ack_id, 'request_id': 'fn_rev_1'}},
    )
    assert rev_res.status_code == 200

    lib.archive_project(pid)
    arch_res = client.post(
        f'/api/projects/{pid}/work-record/pre-submission-check/acknowledge',
        headers=headers,
        json={
            'fields': {
                'finding_kind': mismatch_item['finding_kind'],
                'target_key': mismatch_item['target_key'],
                'target_sha256': mismatch_item['target_sha256'],
                'reason': 'Should fail on archived project.',
                'request_id': 'fn_ack_arch_1',
            }
        },
    )
    assert arch_res.status_code == 400


def test_pointer_mode_pre_submission_scrubs_local_only_footnote_prose_and_paths(tmp_path: Path) -> None:
    fx = _build_synthetic_library(tmp_path)
    lib: Library = fx['lib']  # type: ignore[assignment]
    project = fx['project']  # type: ignore[assignment]
    rc_2004 = fx['rc_2004']  # type: ignore[assignment]
    pid = project['id']

    # Mark rc_2004 as Local only (default for imported sources, set explicitly to be certain)
    lib.set_ai_permission(rc_2004['id'], 'local_only', reason='Synthetic test local-only source.')
    _create_selection_for_work(lib, rc_2004['id'], pid)

    md_draft = (
        'Vance writes, "Revised river currents reshaped the harbor pier across two decades of storms."[^1]\n\n'
        '[^1]: Elena Vance, *River Chronicles* (Harbor Press, 1997), 42: "Revised river currents reshaped the harbor pier."\n'
    )
    raw_report = lib.pre_submission_check(pid, text=md_draft, fmt='md', filename='pointer-test.md')

    cp = AgentCheckpoint(
        lib,
        actor=Actor(kind='agent', id='in-app-assistant', name='in-app-assistant'),
        project=project,
        dispatch_mode=DISPATCH_MODE_IN_APP_POINTER,
    )
    bounded = cp.apply_pre_submission_bounds(raw_report)
    assert bounded['pointer_only_mode'] is True

    # Local only footnote finding and section item must scrub ALL derived prose, not just note_text
    fn_findings = [f for f in bounded['findings'] if f['section'] == 'footnotes']
    assert len(fn_findings) == 1
    assert fn_findings[0]['target']['note_text'] == ''
    assert fn_findings[0]['pointer_only'] is True
    assert fn_findings[0]['bounded'] is True
    for fc in fn_findings[0]['target']['field_comparisons']:
        assert fc['note_value'] == ''
        assert fc['library_value'] == ''
        assert '1997' not in fc['message']
        assert '2004' not in fc['message']

    fn_items = bounded['sections']['footnotes']['items']
    assert len(fn_items) == 1
    assert fn_items[0]['note_text'] == ''
    assert fn_items[0]['pointer_only'] is True
    assert fn_items[0]['bounded'] is True
    assert fn_items[0]['parsed_citation']['title'] == ''
    assert fn_items[0]['parsed_citation']['authors'] == []
    assert fn_items[0]['parsed_citation']['year'] == ''
    assert '1997' not in fn_items[0]['summary']
    assert '1997' not in fn_items[0]['match_reason']
    for fc in fn_items[0]['field_comparisons']:
        assert fc['note_value'] == ''
        assert fc['library_value'] == ''
        assert '1997' not in fc['message']
    assert 'book_path' not in fn_items[0]['source_match']
    assert 'read_path' not in fn_items[0]['source_match']
    assert 'cite_path' not in fn_items[0]['source_match']
    assert 'Revised river currents' not in json.dumps(fn_items[0])
    assert 'Revised river currents' not in json.dumps(fn_findings[0])

    # Footnote-only Local only draft (zero quotations!) must ALSO set top-level bounded=True and scrub title/note prose
    fn_only_draft = (
        'A paraphrase without quotes.[^1]\n\n'
        '[^1]: Elena Vance, *River Chronicles Secret Wording* (Harbor Press, 1997), 42.\n'
    )
    raw_fn_only = lib.pre_submission_check(pid, text=fn_only_draft, fmt='md', filename='fn-only-local.md')
    bounded_fn_only = cp.apply_pre_submission_bounds(raw_fn_only)
    assert bounded_fn_only['bounded'] is True
    assert bounded_fn_only.get('bound_reason')
    assert bounded_fn_only['sections']['footnotes']['bounded'] is True
    assert 'Secret Wording' not in json.dumps(bounded_fn_only['sections']['footnotes'])
    assert 'Secret Wording' not in json.dumps(bounded_fn_only['findings'])


def test_semicolon_quoted_in_short_note_first_edition_txt_mixed_and_cross_kind_expiry(
    tmp_path: Path,
) -> None:
    fx = _build_synthetic_library(tmp_path)
    lib: Library = fx['lib']  # type: ignore[assignment]
    project = fx['project']  # type: ignore[assignment]
    rc_2004 = fx['rc_2004']  # type: ignore[assignment]
    unver = fx['unverified']  # type: ignore[assignment]
    pid = project['id']

    sel = _create_selection_for_work(lib, rc_2004['id'], pid)
    receipt_id = sel['quotation_receipt']['receipt_id']

    # Give Pine Ridge Almanac verified title & author ONLY, leaving year unverified -> 'mixed'!
    lib.annotate(
        unver['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'Pine Ridge Almanac',
                'authors': [{'given': 'Owen', 'family': 'Mercer'}],
                'year': '2016',
            },
            'verified_fields': ['title', 'authors'],
            'evidence': 'Verified title and author from title page; year still provisional.',
            'status': 'confirmed',
        },
    )

    # Plain-text (.txt) draft with [1]..[5] footnotes covering:
    # [1] Full note omitting "1st ed." against verified 1st edition (1997) -> matched_verified
    # [2] Shortened note pinned via receipt omitting "2nd ed." -> matched_verified
    # [3] "quoted in" secondary source -> checks enclosing library copy (Northern Letters, 2019), NOT 1950!
    # [4] Semicolon multi-citation note -> uncertain_match (never mixes fields across clauses)
    # [5] Mixed metadata verification (verified title/author + unverified year) -> matched_unverified with 'mixed'
    txt_draft = (
        'First edition claim.[1] Shortened second edition claim.[2] Embedded quote.[3] '
        'Multiple citations.[4] Partially verified source.[5]\n\n'
        '[1] Elena Vance, River Chronicles (Harbor Press, 1997), 12.\n'
        f'[2] Vance, River Chronicles, 42. [{receipt_id}]\n'
        '[3] Old Chronicler, Lost Ledger (1950), quoted in Martin Brandt, Northern Letters (Harbor Press, 2019), 8.\n'
        '[4] Martin Brandt, Northern Letters (Harbor Press, 2019), 8; Tessa Brooks, Cedar Watch (Harbor Press, 2022), 9.\n'
        '[5] Owen Mercer, Pine Ridge Almanac (Valley Press, 2016), 20.\n'
    )
    report = lib.check_footnotes(text=txt_draft, fmt='txt', filename='notes.txt', project_id=pid)
    by_id = {it['note_id']: it for it in report['items']}

    assert by_id['1']['status'] == 'matched_verified'
    assert by_id['2']['status'] == 'matched_verified'
    assert by_id['3']['status'] == 'matched_verified'
    assert by_id['3']['parsed_citation']['quoted_in'] is True
    assert by_id['3']['source_match']['work_title'] == 'Northern Letters'
    assert by_id['4']['status'] == 'uncertain_match'
    assert len(by_id['4']['candidates']) == 2
    assert by_id['5']['status'] == 'matched_unverified'
    assert by_id['5']['metadata_verification'] == 'mixed'

    # Cross-kind expiration: acknowledge Note 1 as mismatch, then edit Note 1 to an outside source -> prior ack expires!
    md_mis = 'Claim.[^1]\n\n[^1]: Martin Brandt, *Northern Letters* (Harbor Press, 2015), 8.\n'
    rep_mis = lib.check_footnotes(text=md_mis, fmt='md', filename='x.md', project_id=pid)
    item_mis = rep_mis['items'][0]
    assert item_mis['status'] == 'mismatch'
    lib.acknowledge_pre_submission_finding(
        pid,
        finding_kind=item_mis['finding_kind'],
        target_key=item_mis['target_key'],
        target_sha256=item_mis['target_sha256'],
        reason='Checking edition date offline.',
        finding_label='Footnote 1 — Bibliographic mismatch',
    )
    md_out = 'Claim.[^1]\n\n[^1]: Unknown Writer, *Outside Monograph* (Other Press, 2015), 8.\n'
    rep_out = lib.check_footnotes(text=md_out, fmt='md', filename='x.md', project_id=pid)
    item_out = rep_out['items'][0]
    assert item_out['status'] == 'not_in_library'
    assert item_out['acknowledged'] is False
    assert item_out['expired_acknowledgment'] is not None

    # Fixing the note so it cleanly matches verified metadata must NOT show an expired-ack banner
    md_fixed = 'Claim.[^1]\n\n[^1]: Martin Brandt, *Northern Letters* (Harbor Press, 2019), 8.\n'
    rep_fixed = lib.check_footnotes(text=md_fixed, fmt='md', filename='x.md', project_id=pid)
    item_fixed = rep_fixed['items'][0]
    assert item_fixed['status'] == 'matched_verified'
    assert item_fixed['acknowledged'] is False
    assert item_fixed['expired_acknowledgment'] is None


def test_receipt_binding_body_order_ibid_note_free_unindexed_and_books_route(tmp_path: Path) -> None:
    # 1. Note-free draft in a fresh UNINDEXED library must short-circuit without raising or opening SQLite
    fresh_root = tmp_path / 'fresh-unindexed'
    fresh_root.mkdir()
    fresh_lib = Library(fresh_root)
    empty_rep = fresh_lib.check_footnotes(text='Just plain prose with no footnotes at all.\n', fmt='md', filename='plain.md')
    assert empty_rep['total_notes'] == 0
    assert empty_rep['items'] == []

    # 2. Receipt beside [^1] must NOT leak onto [^2] in the same paragraph; ambiguous straddling stays unassigned
    fx = _build_synthetic_library(tmp_path)
    lib: Library = fx['lib']  # type: ignore[assignment]
    project = fx['project']  # type: ignore[assignment]
    rc_2004 = fx['rc_2004']  # type: ignore[assignment]
    pid = project['id']

    sel = _create_selection_for_work(lib, rc_2004['id'], pid)
    receipt_id = sel['quotation_receipt']['receipt_id']

    md_same_para = (
        f'First claim[^1] [{receipt_id}] and second claim[^2].\n\n'
        '[^1]: Elena Vance, *River Chronicles*, 2nd ed. (Harbor Press, 2004), 42.\n'
        '[^2]: Martin Brandt, *Northern Letters* (Harbor Press, 2019), 8.\n'
    )
    rep_para = lib.check_footnotes(text=md_same_para, fmt='md', filename='same-para.md', project_id=pid)
    by_id = {it['note_id']: it for it in rep_para['items']}
    assert by_id['1']['match_method'] == 'quotation_receipt'
    assert by_id['1']['status'] == 'matched_verified'
    assert by_id['1']['source_match']['book_path'] == f'/books/{rc_2004["id"]}'
    assert by_id['2']['match_method'] == 'bibliographic'
    assert by_id['2']['status'] == 'matched_verified'
    assert by_id['2']['source_match']['work_title'] == 'Northern Letters'
    assert by_id['2']['source_match']['book_path'].startswith('/books/')

    # Straddling receipt between [^1] and [^2] must remain unassigned (not falsely pinning either)
    md_straddle = (
        f'Two adjacent notes[^1][{receipt_id}][^2].\n\n'
        '[^1]: Martin Brandt, *Northern Letters* (Harbor Press, 2019), 8.\n'
        '[^2]: Tessa Brooks, *Cedar Watch* (Harbor Press, 2022), 14.\n'
    )
    rep_straddle = lib.check_footnotes(text=md_straddle, fmt='md', filename='straddle.md', project_id=pid)
    assert all(it['match_method'] == 'bibliographic' and it['status'] == 'matched_verified' for it in rep_straddle['items'])

    # 3. Body-order Ibid. resolution ([^z] referenced before [^a]) and separate footnote vs endnote state
    md_order = (
        'First reference[^z]. Second reference[^a].\n\n'
        '[^a]: Ibid., 14.\n'
        '[^z]: Martin Brandt, *Northern Letters* (Harbor Press, 2019), 8.\n'
    )
    rep_order = lib.check_footnotes(text=md_order, fmt='md', filename='body-order.md', project_id=pid)
    order_by_id = {it['note_id']: it for it in rep_order['items']}
    assert order_by_id['z']['status'] == 'matched_verified'
    assert order_by_id['a']['match_method'] == 'ibid'
    assert order_by_id['a']['status'] == 'matched_verified'
    assert order_by_id['a']['source_match']['work_title'] == 'Northern Letters'

    # Endnote 1 "Ibid." must NEVER inherit Footnote 1's source!
    docx_sep = _make_docx_bytes(
        [
            [{'text': 'Body sentence one.'}, {'footnote_id': '1'}],
            [{'text': 'Body sentence two.'}, {'endnote_id': '1'}],
        ],
        footnotes={'1': 'Martin Brandt, Northern Letters (Harbor Press, 2019), 8.'},
        endnotes={'1': 'Ibid., 12.'},
    )
    rep_sep = lib.check_footnotes(raw_bytes=docx_sep, fmt='docx', filename='sep-ibid.docx', project_id=pid)
    sep_by_key = {(it['note_type'], it['note_id']): it for it in rep_sep['items']}
    assert sep_by_key[('footnote', '1')]['status'] == 'matched_verified'
    assert sep_by_key[('endnote', '1')]['status'] == 'uncertain_match'


def test_component_boundaries_withhold_credit_for_mixed_and_quoted_segments(tmp_path: Path) -> None:
    root = tmp_path / 'seg-lib'
    root.mkdir()
    doc_path = docx(
        root / 'Commentary' / 'commentary.docx',
        [
            ('Heading1', 'Psalm 1'),
            'Blessed are those who walk beside quiet harbor waters in peace.',
            'Miriam Hale observes that the psalmist opens with a vivid coastal metaphor of steadiness.',
            'An ancient traveler remarked that the lighthouse never sleeps during winter gales.',
        ],
    )
    (root / '.catalog').mkdir(parents=True, exist_ok=True)
    (root / '.catalog' / 'library.json').write_text(
        json.dumps({
            'books': [
                {
                    'title': 'Commentary on Harbor Psalms',
                    'author': 'Miriam Hale',
                    'folder': str(doc_path.parent),
                    'files': [{'path': str(doc_path), 'name': doc_path.name, 'format': 'docx'}],
                    'publication_year': '2020',
                },
            ]
        }),
        encoding='utf-8',
    )
    lib = Library(root)
    lib.sync(semantic=False)
    work = lib.books()[0]
    lib.annotate(
        work['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'Commentary on Harbor Psalms',
                'authors': [{'given': 'Miriam', 'family': 'Hale'}],
                'year': '2020',
            },
            'verified_fields': ['title', 'authors', 'year'],
            'evidence': 'Verified from title page.',
            'status': 'confirmed',
        },
    )

    from book_library import block_records

    with lib._db() as db:
        p_row = db.execute('SELECT id, first_ordinal, last_ordinal FROM passages WHERE work_id = ?', (work['id'],)).fetchone()
        p_id = p_row['id']
        u_row = db.execute('SELECT id FROM reading_units WHERE work_id = ? LIMIT 1', (work['id'],)).fetchone()
        unit_id = u_row['id']
        b_rows = block_records.blocks_in_range(db, work['id'], p_row['first_ordinal'], p_row['last_ordinal'])
    decoded_blocks = [block_records.decode_block_row(r) for r in b_rows]
    nonblank_blocks = [
        (b['id'], str(b.get('text') or ''))
        for b in decoded_blocks
        if str(b.get('text') or '').strip()
    ]
    # Segment 0: heading/scripture, Segment 1: commentary by Miriam Hale, Segment 2: quotation
    scripture_idx = next(i for i, (_, t) in enumerate(nonblank_blocks) if 'Blessed are those' in t)
    commentary_idx = next(i for i, (_, t) in enumerate(nonblank_blocks) if 'Miriam Hale observes' in t)
    quotation_idx = next(i for i, (_, t) in enumerate(nonblank_blocks) if 'ancient traveler' in t)

    lib.annotate(
        p_id,
        {
            'field': 'segments',
            'value': [
                {
                    'first_block_id': nonblank_blocks[0][0],
                    'last_block_id': nonblank_blocks[scripture_idx][0],
                    'text_type': 'scripture',
                    'attribution': 'Psalm 1 (Synthetic Translation)',
                    'bibliography': {'type': 'scripture', 'standard_reference': 'Psalm 1:1', 'bible_translation': 'Synthetic Translation'},
                },
                {
                    'first_block_id': nonblank_blocks[commentary_idx][0],
                    'last_block_id': nonblank_blocks[commentary_idx][0],
                    'text_type': 'commentary',
                    'attribution': 'Miriam Hale',
                    'bibliography': {
                        'type': 'chapter',
                        'title': 'Psalm 1 Commentary',
                        'authors': [{'given': 'Miriam', 'family': 'Hale'}],
                    },
                },
                {
                    'first_block_id': nonblank_blocks[quotation_idx][0],
                    'last_block_id': nonblank_blocks[-1][0],
                    'text_type': 'quotation',
                    'attribution': 'Ancient Traveler',
                    'bibliography': {'type': 'book'},
                },
            ],
            'evidence': 'Verified segment boundaries in source text.',
            'status': 'confirmed',
        },
    )

    project = lib.create_project(title='Segment Boundary Check')
    pid = project['id']

    # Selection A: mixed commentary + Scripture -> single author credit MUST be withheld
    sel_mixed = lib.create_selection(
        unit_id,
        [
            {'block_id': nonblank_blocks[scripture_idx][0], 'start': 0, 'end': len(nonblank_blocks[scripture_idx][1])},
            {'block_id': nonblank_blocks[commentary_idx][0], 'start': 0, 'end': len(nonblank_blocks[commentary_idx][1])},
        ],
        project_id=pid,
    )
    rcpt_mixed = sel_mixed['quotation_receipt']['receipt_id']

    # Selection B: purely inside excluded quotation segment -> enclosing credit MUST NOT leak through
    sel_quote = lib.create_selection(
        unit_id,
        [{'block_id': nonblank_blocks[quotation_idx][0], 'start': 0, 'end': len(nonblank_blocks[quotation_idx][1])}],
        project_id=pid,
    )
    rcpt_quote = sel_quote['quotation_receipt']['receipt_id']

    # Selection C: purely inside commentary segment -> credits Miriam Hale cleanly
    sel_comm = lib.create_selection(
        unit_id,
        [{'block_id': nonblank_blocks[commentary_idx][0], 'start': 0, 'end': len(nonblank_blocks[commentary_idx][1])}],
        project_id=pid,
    )
    rcpt_comm = sel_comm['quotation_receipt']['receipt_id']

    md = (
        f'Mixed[^1] Quotation[^2] Commentary[^3]\n\n'
        f'[^1]: Miriam Hale, *Commentary on Harbor Psalms* (Harbor Press, 2020), 10. [{rcpt_mixed}]\n'
        f'[^2]: Miriam Hale, *Commentary on Harbor Psalms* (Harbor Press, 2020), 10. [{rcpt_quote}]\n'
        f'[^3]: Miriam Hale, *Commentary on Harbor Psalms* (Harbor Press, 2020), 10. [{rcpt_comm}]\n'
    )
    rep = lib.check_footnotes(text=md, fmt='md', filename='seg.md', project_id=pid)
    by_id = {it['note_id']: it for it in rep['items']}

    for bad_id in ('1', '2'):
        assert by_id[bad_id]['status'] != 'matched_verified'
        auth_fc = next(fc for fc in by_id[bad_id]['field_comparisons'] if fc['field'] == 'author')
        assert auth_fc['status'] == 'unknown_in_library'
        assert 'withheld' in auth_fc['message'].lower()

    assert by_id['3']['status'] == 'matched_verified'


def test_multi_clause_fuzzy_title_zotero_display_unknown_fact_format_and_parser_regressions(
    tmp_path: Path,
) -> None:
    fx = _build_synthetic_library(tmp_path)
    lib: Library = fx['lib']  # type: ignore[assignment]
    project = fx['project']  # type: ignore[assignment]
    pid = project['id']

    # 1. Multi-clause mixed library + outside source NEVER reports matched_verified and blocks following Ibid.
    # 2. Multi-clause contradictory 2nd clause for same work catches the 2015 mismatch!
    # 3. Misspelled title ("Northern Letterz") matches candidate but fails title check as mismatch!
    # 4. Stated unrecorded edition ("Cedar Watch, 2nd ed.") must NOT report matched_verified!
    # 5. Plain comma prose ("If anything, my conclusion is tentative.") is skipped, NOT not_in_library!
    # 6. Leading inline quoted phrase preserves citation and catches 2019 mismatch!
    md_draft = (
        'Mixed semi[^1] Follow ibid[^2] Contradictory semi[^3] Misspelled title[^4] '
        'Unrecorded edition[^5] Comma prose[^6] Leading quote[^7]\n\n'
        '[^1]: Martin Brandt, *Northern Letters* (Harbor Press, 2019), 8; Dora Halstead, *Unowned Atlas* (Distant Press, 2020), 10.\n'
        '[^2]: Ibid., 12.\n'
        '[^3]: Martin Brandt, *Northern Letters* (Harbor Press, 2019), 8; Brandt, *Northern Letters* (Harbor Press, 2015), 14.\n'
        '[^4]: Martin Brandt, *Northern Letterz* (Harbor Press, 2019), 8.\n'
        '[^5]: Tessa Brooks, *Cedar Watch*, 2nd ed. (Harbor Press, 2022), 14.\n'
        '[^6]: If anything, my conclusion is tentative.\n'
        '[^7]: On "grace alone," see Elena Vance, *River Chronicles*, 2nd ed. (Harbor Press, 2019), 42.\n'
    )
    rep = lib.check_footnotes(text=md_draft, fmt='md', filename='regressions.md', project_id=pid)
    by_id = {it['note_id']: it for it in rep['items']}

    assert by_id['1']['status'] == 'uncertain_match'
    assert 'Not checked: not in your library' in by_id['1']['summary']
    assert by_id['2']['status'] == 'uncertain_match'
    assert by_id['3']['status'] == 'mismatch'
    assert 'year' in by_id['3']['mismatched_fields']
    assert by_id['4']['status'] == 'mismatch'
    assert 'title' in by_id['4']['mismatched_fields']
    assert by_id['5']['status'] == 'matched_unverified'
    assert by_id['5']['metadata_verification'] == 'mixed'
    assert '6' not in by_id
    assert rep['skipped_non_citation_count'] == 1
    assert by_id['7']['status'] == 'mismatch'
    assert 'year' in by_id['7']['mismatched_fields']
    assert '2019' in by_id['7']['summary'] and '2004' in by_id['7']['summary']

    # 7. Zotero displayed text vs hidden CSL itemData + bare numeric CSL edition "2"
    assert footnote_check._normalize_edition_value('2') == '2nd'
    assert footnote_check._normalize_edition_value('2nd edition') == '2nd'
    assert footnote_check._normalize_edition_value('2d ed.') == '2nd'

    docx_zot = _make_docx_bytes(
        [
            [{'text': 'Edited visible Zotero year.'}, {'footnote_id': '1'}],
            [{'text': 'Numeric CSL edition disambiguates cleanly.'}, {'footnote_id': '2'}],
            [{'text': 'Visible matches library but hidden CSL is stale.'}, {'footnote_id': '3'}],
        ],
        footnotes={
            '1': [
                {
                    'zotero_csl': {
                        'citationItems': [
                            {
                                'itemData': {
                                    'title': 'River Chronicles',
                                    'author': [{'given': 'Elena', 'family': 'Vance'}],
                                    'edition': '2',
                                    'issued': {'date-parts': [[2004]]},
                                }
                            }
                        ]
                    },
                    'display': 'Elena Vance, River Chronicles, 2nd ed. (Harbor Press, 2019), 42.',
                }
            ],
            '2': [
                {
                    'zotero_csl': {
                        'citationItems': [
                            {
                                'itemData': {
                                    'title': 'River Chronicles',
                                    'author': [{'given': 'Elena', 'family': 'Vance'}],
                                    'edition': '2',
                                    'issued': {'date-parts': [[2004]]},
                                }
                            }
                        ]
                    },
                    'display': 'Elena Vance, River Chronicles, 2nd ed. (Harbor Press, 2004), 42.',
                }
            ],
            '3': [
                {
                    'zotero_csl': {
                        'citationItems': [
                            {
                                'itemData': {
                                    'title': 'Northern Letters',
                                    'author': [{'given': 'Martin', 'family': 'Brandt'}],
                                    'issued': {'date-parts': [[2015]]},
                                }
                            }
                        ]
                    },
                    'display': 'Martin Brandt, Northern Letters (Harbor Press, 2019), 8.',
                }
            ],
        },
    )
    rep_zot = lib.check_footnotes(raw_bytes=docx_zot, fmt='docx', filename='zot-check.docx', project_id=pid)
    zot_by_id = {it['note_id']: it for it in rep_zot['items']}
    assert zot_by_id['1']['status'] == 'mismatch'
    assert 'year' in zot_by_id['1']['mismatched_fields']
    assert '2019' in zot_by_id['1']['summary'] and '2004' in zot_by_id['1']['summary']
    assert 'Zotero CSL' in zot_by_id['1']['summary']
    assert zot_by_id['2']['status'] == 'matched_verified'
    assert zot_by_id['3']['status'] == 'mismatch'
    assert 'year' in zot_by_id['3']['mismatched_fields']
    assert 'Zotero CSL' in zot_by_id['3']['summary']


def test_contributors_verification_explicit_null_coauthors_formats_nonlatin_and_candidate_ack_expiry(
    tmp_path: Path,
) -> None:
    root = tmp_path / 'extra-lib'
    root.mkdir()
    p_digital = docx(root / 'Digital' / 'digital.docx', [('Heading1', 'Ch 1'), 'Digital methods study.'])
    p_coauth = docx(root / 'Coauth' / 'coauth.docx', [('Heading1', 'Ch 1'), 'Two coauthors examine bridges.'])
    p_greek = docx(root / 'Greek' / 'greek.docx', [('Heading1', 'Ch 1'), 'Greek text note.'])
    p_hebrew = docx(root / 'Hebrew' / 'hebrew.docx', [('Heading1', 'Ch 1'), 'Hebrew text note.'])
    p_cjk = docx(root / 'CJK' / 'cjk.docx', [('Heading1', 'Ch 1'), 'Classical Chinese text note.'])
    p_contrib = docx(root / 'Contrib' / 'contrib_fix.docx', [('Heading1', 'Ch 1'), 'Archival text.'])
    p_null = docx(root / 'NullAuth' / 'null_auth.docx', [('Heading1', 'Ch 1'), 'Anonymous text.'])

    cat_dir = root / '.catalog'
    cat_dir.mkdir(parents=True, exist_ok=True)
    (cat_dir / 'library.json').write_text(
        json.dumps({
            'books': [
                {'title': 'Digital Humanities', 'authors': ['Paula Reed'], 'publication_year': '2020', 'folder': str(p_digital.parent), 'files': [{'path': str(p_digital), 'name': p_digital.name, 'format': 'docx'}]},
                {'title': 'Harbor Bridges', 'authors': ['Hannah Cole', 'David Patel'], 'publication_year': '2021', 'folder': str(p_coauth.parent), 'files': [{'path': str(p_coauth), 'name': p_coauth.name, 'format': 'docx'}]},
                {'title': 'Καινὴ Διαθήκη', 'authors': ['Eberhard Nestle'], 'publication_year': '2012', 'folder': str(p_greek.parent), 'files': [{'path': str(p_greek), 'name': p_greek.name, 'format': 'docx'}]},
                {'title': 'בראשית', 'authors': ['Rudolf Kittel'], 'publication_year': '1997', 'folder': str(p_hebrew.parent), 'files': [{'path': str(p_hebrew), 'name': p_hebrew.name, 'format': 'docx'}]},
                {'title': '論語', 'authors': ['Yang Bojun'], 'publication_year': '1980', 'folder': str(p_cjk.parent), 'files': [{'path': str(p_cjk), 'name': p_cjk.name, 'format': 'docx'}]},
                {'title': 'Archival Harbor Echoes', 'authors': ['Old Wrong Acquisition'], 'publication_year': '2018', 'folder': str(p_contrib.parent), 'files': [{'path': str(p_contrib), 'name': p_contrib.name, 'format': 'docx'}]},
                {'title': 'Anonymous Harbor Tract', 'authors': ['Mistaken Acquisition'], 'publication_year': '2017', 'folder': str(p_null.parent), 'files': [{'path': str(p_null), 'name': p_null.name, 'format': 'docx'}]},
            ]
        }),
        encoding='utf-8',
    )

    lib = Library(root)
    lib.sync(semantic=False)
    by_title = {w['title']: w for w in lib.books()}

    # Verify Digital Humanities, Harbor Bridges (2 coauthors), Greek/Hebrew/CJK
    lib.annotate(by_title['Digital Humanities']['id'], {
        'field': 'bibliography',
        'value': {'title': 'Digital Humanities', 'authors': [{'given': 'Paula', 'family': 'Reed'}], 'year': '2020'},
        'verified_fields': ['title', 'authors', 'year'],
        'evidence': 'Verified title page.',
        'status': 'confirmed',
    })
    lib.annotate(by_title['Harbor Bridges']['id'], {
        'field': 'bibliography',
        'value': {
            'title': 'Harbor Bridges',
            'authors': [{'given': 'Hannah', 'family': 'Cole'}, {'given': 'David', 'family': 'Patel'}],
            'year': '2021',
        },
        'verified_fields': ['title', 'authors', 'year'],
        'evidence': 'Verified title page.',
        'status': 'confirmed',
    })
    for t_key, g_name, f_name, yr in (
        ('Καινὴ Διαθήκη', 'Eberhard', 'Nestle', '2012'),
        ('בראשית', 'Rudolf', 'Kittel', '1997'),
        ('論語', 'Yang', 'Bojun', '1980'),
    ):
        lib.annotate(by_title[t_key]['id'], {
            'field': 'bibliography',
            'value': {'title': t_key, 'authors': [{'given': g_name, 'family': f_name}], 'year': yr},
            'verified_fields': ['title', 'authors', 'year'],
            'evidence': 'Verified title page.',
            'status': 'confirmed',
        })

    # Confirmed contributors edit supersedes stale acquisition metadata.authors
    lib.annotate(by_title['Archival Harbor Echoes']['id'], {
        'field': 'contributors',
        'value': [{'name': 'Corrected Author', 'role': 'author'}],
        'evidence': 'Confirmed from title page.',
        'status': 'confirmed',
    })
    lib.annotate(by_title['Archival Harbor Echoes']['id'], {
        'field': 'bibliography',
        'value': {'title': 'Archival Harbor Echoes', 'year': '2018'},
        'verified_fields': ['title', 'year'],
        'evidence': 'Confirmed from title page.',
        'status': 'confirmed',
    })

    # Explicit bibliography.authors = None must withhold author instead of resurrecting acquisition metadata
    lib.annotate(by_title['Anonymous Harbor Tract']['id'], {
        'field': 'bibliography',
        'value': {'title': 'Anonymous Harbor Tract', 'authors': None, 'year': '2017'},
        'verified_fields': ['title', 'year'],
        'evidence': 'Author explicitly marked unknown.',
        'status': 'confirmed',
    })

    # Direct verification of _resolve_work_contributors_by_role for curated contributors and explicit unknown
    eff_works, eff_edits = lib._effective(lib._catalog())
    roles_contrib = footnote_check._resolve_work_contributors_by_role(
        eff_works[by_title['Archival Harbor Echoes']['id']], eff_edits
    )
    assert roles_contrib['authors'] == ([{'literal': 'Corrected Author'}], 'verified')
    roles_null = footnote_check._resolve_work_contributors_by_role(
        eff_works[by_title['Anonymous Harbor Tract']['id']], eff_edits
    )
    assert roles_null['authors'] == ([], 'unknown')

    project = lib.create_project(title='Extra Regressions')
    pid = project['id']

    # Verify non-Latin normalization directly
    assert footnote_check._norm_title('Καινὴ Διαθήκη') == 'καινη διαθηκη'
    assert footnote_check._norm_title('בראשית') == 'בראשית'
    assert footnote_check._norm_title('論語') == '論語'

    md_all = (
        'Digital[^1] Coauth ok[^2] Coauth missing[^3] Coauth reversed[^4] Coauth short[^5] Coauth etal[^6] '
        'Greek[^7] Hebrew[^8] CJK[^9] Contrib fixed[^10] Contrib old[^11] Null auth[^12]\n\n'
        '[^1]: Paula Reed, *Digital Humanities* (Harbor Press, 2020), 12.\n'
        '[^2]: Hannah Cole and David Patel, *Harbor Bridges* (Harbor Press, 2021), 5.\n'
        '[^3]: Hannah Cole, *Harbor Bridges* (Harbor Press, 2021), 5.\n'
        '[^4]: David Patel and Hannah Cole, *Harbor Bridges* (Harbor Press, 2021), 5.\n'
        '[^5]: Cole, *Harbor Bridges*, 10.\n'
        '[^6]: Hannah Cole et al., *Harbor Bridges* (Harbor Press, 2021), 15.\n'
        '[^7]: Eberhard Nestle, *Καινὴ Διαθήκη* (Harbor Press, 2012), 1.\n'
        '[^8]: Rudolf Kittel, *בראשית* (Harbor Press, 1997), 1.\n'
        '[^9]: Yang Bojun, *論語* (Harbor Press, 1980), 1.\n'
        '[^10]: Corrected Author, *Archival Harbor Echoes* (Harbor Press, 2018), 3.\n'
        '[^11]: Old Wrong Acquisition, *Archival Harbor Echoes* (Harbor Press, 2018), 3.\n'
        '[^12]: Mistaken Acquisition, *Anonymous Harbor Tract* (Harbor Press, 2017), 3.\n'
    )
    rep = lib.check_footnotes(text=md_all, fmt='md', filename='extra.md', project_id=pid)
    by_id = {it['note_id']: it for it in rep['items']}

    # *Digital Humanities* keeps full title and zero spurious formats
    assert by_id['1']['status'] == 'matched_verified'
    assert by_id['1']['parsed_citation']['title'] == 'Digital Humanities'
    assert by_id['1']['parsed_citation']['formats'] == []

    # Coauthor completeness and order in full notes; short/et al. still accepted
    assert by_id['2']['status'] == 'matched_verified'
    assert by_id['3']['status'] == 'mismatch'
    assert 'author' in by_id['3']['mismatched_fields']
    assert by_id['4']['status'] == 'mismatch'
    assert 'author' in by_id['4']['mismatched_fields']
    assert by_id['5']['status'] == 'matched_verified'
    assert by_id['6']['status'] == 'matched_verified'

    # Non-Latin titles match cleanly
    assert by_id['7']['status'] == 'matched_verified'
    assert by_id['8']['status'] == 'matched_verified'
    assert by_id['9']['status'] == 'matched_verified'

    # Curated contributors supersede acquisition authors; explicit authors=None stays unknown
    assert by_id['10']['status'] == 'matched_verified'
    assert by_id['11']['status'] == 'mismatch'
    assert 'author' in by_id['11']['mismatched_fields']
    auth_12 = next(fc for fc in by_id['12']['field_comparisons'] if fc['field'] == 'author')
    assert auth_12['status'] == 'unknown_in_library'
    assert by_id['12']['status'] == 'matched_unverified'

    # Updating displayed candidate metadata expires uncertain_match acknowledgment
    md_unc = 'Author only.[^1]\n\n[^1]: Reed, 44.\n'
    rep_unc1 = lib.check_footnotes(text=md_unc, fmt='md', filename='unc.md', project_id=pid)
    unc1 = rep_unc1['items'][0]
    assert unc1['status'] == 'uncertain_match'
    sha_before = unc1['target_sha256']
    lib.acknowledge_pre_submission_finding(
        pid,
        finding_kind=unc1['finding_kind'],
        target_key=unc1['target_key'],
        target_sha256=sha_before,
        reason='Verified manually offline.',
        finding_label='Footnote 1 — Uncertain match',
    )
    # Correct displayed candidate year -> target_sha256 must change and expire the acknowledgment!
    lib.annotate(by_title['Digital Humanities']['id'], {
        'field': 'bibliography',
        'value': {'year': '2023'},
        'verified_fields': ['year'],
        'evidence': 'Corrected publication year from colophon.',
        'status': 'confirmed',
    })
    rep_unc2 = lib.check_footnotes(text=md_unc, fmt='md', filename='unc.md', project_id=pid)
    unc2 = rep_unc2['items'][0]
    assert unc2['status'] == 'uncertain_match'
    assert unc2['target_sha256'] != sha_before
    assert unc2['acknowledged'] is False
    assert unc2['expired_acknowledgment'] is not None


def test_agent_cli_mode_enforces_local_only_footnote_bounds_without_project_cap(
    tmp_path: Path,
) -> None:
    fx = _build_synthetic_library(tmp_path)
    lib: Library = fx['lib']  # type: ignore[assignment]
    project = fx['project']  # type: ignore[assignment]
    rc_2004 = fx['rc_2004']  # type: ignore[assignment]
    rc_1997 = fx['rc_1997']  # type: ignore[assignment]
    pid = project['id']

    lib.configure_agent_policy(local_only_max_excerpt_chars=100, local_only_max_blocks=1)
    lib.set_ai_permission(rc_2004['id'], 'local_only', reason='Synthetic local-only footnote test.')
    lib.set_ai_permission(rc_1997['id'], 'external_allowed', reason='Synthetic external-allowed footnote test.')
    _create_selection_for_work(lib, rc_2004['id'], pid)

    long_tail = (
        'Long verbatim paraphrase from the local-only book that must be bounded by the per-source '
        'excerpt character budget so this SENTINEL_TAIL_PHRASE_MUST_BE_CLIPPED never escapes.'
    )
    md_draft = (
        'Vance writes, "Revised river currents reshaped the harbor pier across two decades of storms."[^1] '
        'An earlier note also cites the 1997 copy.[^2]\n\n'
        f'[^1]: Elena Vance, *River Chronicles* (Harbor Press, 1997), 42. {long_tail}\n'
        '[^2]: Elena Vance, *River Chronicles*, 1st ed. (Harbor Press, 1997), 12.\n'
    )
    raw_report = lib.pre_submission_check(pid, text=md_draft, fmt='md', filename='agent-cli-fn.md')

    # Normal Agent CLI mode with NO project-wide cap: Local only footnote MUST STILL be bounded!
    cp = AgentCheckpoint(
        lib,
        actor=Actor(kind='agent', id='cli-agent', name='cli-agent'),
        project=project,
        dispatch_mode=DISPATCH_MODE_AGENT_CLI,
    )
    bounded = cp.apply_pre_submission_bounds(raw_report)
    assert bounded.get('pointer_only_mode') is not True
    assert bounded['bounded'] is True
    assert bounded.get('bound_reason')
    assert bounded['sections']['footnotes']['bounded'] is True
    assert bounded['sections']['footnotes'].get('bound_reason')

    fn_findings = [f for f in bounded['findings'] if f['section'] == 'footnotes']
    assert len(fn_findings) == 1
    assert fn_findings[0]['bounded'] is True
    assert fn_findings[0]['max_excerpt_chars'] == 100
    assert 'SENTINEL_TAIL_PHRASE_MUST_BE_CLIPPED' not in json.dumps(fn_findings)
    assert 'SENTINEL_TAIL_PHRASE_MUST_BE_CLIPPED' not in json.dumps(bounded['sections']['footnotes'])

    fn_items = bounded['sections']['footnotes']['items']
    by_nid = {it['note_id']: it for it in fn_items}
    assert by_nid['1']['bounded'] is True
    assert by_nid['1']['max_excerpt_chars'] == 100
    # External-allowed footnote with no project cap remains unbounded
    assert by_nid['2'].get('bounded') is not True

    # Footnote-only draft referencing a Local only work (no quotation findings at all) also bounds cleanly
    fn_only_draft = (
        'Paraphrase without direct quotes.[^1]\n\n'
        f'[^1]: Elena Vance, *River Chronicles*, 2nd ed. (Harbor Press, 1997), 42. {long_tail}\n'
    )
    raw_fn_only = lib.pre_submission_check(pid, text=fn_only_draft, fmt='md', filename='fn-only-cli.md')
    bounded_fn_only = cp.apply_pre_submission_bounds(raw_fn_only)
    assert bounded_fn_only['bounded'] is True
    assert bounded_fn_only['sections']['footnotes']['bounded'] is True
    assert 'SENTINEL_TAIL_PHRASE_MUST_BE_CLIPPED' not in json.dumps(bounded_fn_only['findings'])
    assert 'SENTINEL_TAIL_PHRASE_MUST_BE_CLIPPED' not in json.dumps(bounded_fn_only['sections']['footnotes'])

    # Unresolved work_id in a footnote item fails closed with zero-char allowlist scrubbing
    crafted = json.loads(json.dumps(raw_fn_only))
    crafted['sections']['footnotes']['items'][0]['source_match']['work_id'] = 'w_missing_from_catalog'
    scrubbed_missing = cp.apply_pre_submission_bounds(crafted)
    assert scrubbed_missing['bounded'] is True
    assert scrubbed_missing['sections']['footnotes']['items'][0]['note_text'] == ''
    assert scrubbed_missing['sections']['footnotes']['items'][0]['max_excerpt_chars'] == 0
    assert scrubbed_missing['sections']['footnotes']['items'][0]['pointer_only'] is True
    assert 'SENTINEL_TAIL_PHRASE_MUST_BE_CLIPPED' not in json.dumps(scrubbed_missing['sections']['footnotes'])


def test_multi_essay_anthology_note_compares_each_essay_against_its_own_section(
    tmp_path: Path,
) -> None:
    root = tmp_path / 'anth_multi'
    anth_doc = docx(
        root / 'Collected Harbor Essays' / 'Anthology.docx',
        [
            ('Heading1', 'Lanterns at Low Tide'),
            'Tidal lanterns guide the morning ferry past the northern shoals.',
            ('Heading1', 'Tide Tables'),
            'Spring tide tables align the harbor bell with the outer channel.',
            ('Heading1', 'Breakwater Notes'),
            'Granite blocks absorb the eastern swell along the outer jetty.',
            ('Heading1', 'Unattributed Harbor Notes'),
            'Timber pilings require annual inspection before winter storms arrive.',
        ],
    )
    (root / '.catalog').mkdir(parents=True, exist_ok=True)
    (root / '.catalog' / 'library.json').write_text(
        json.dumps(
            {
                'books': [
                    {
                        'title': 'Collected Harbor Essays',
                        'author': 'Arthur Finch',
                        'folder': str(anth_doc.parent),
                        'files': [{'path': str(anth_doc), 'name': anth_doc.name, 'format': 'docx'}],
                        'publication_year': '2021',
                    }
                ]
            }
        ),
        encoding='utf-8',
    )
    lib = Library(root)
    lib.sync(semantic=False)
    anth_work = lib.books()[0]
    lib.annotate(
        anth_work['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'Collected Harbor Essays',
                'authors': [],
                'editors': [{'given': 'Arthur', 'family': 'Finch'}],
                'year': '2021',
                'publisher': 'Harbor Press',
            },
            'verified_fields': ['title', 'authors', 'editors', 'year'],
            'evidence': 'Synthetic anthology title page.',
            'status': 'confirmed',
        },
    )
    with lib._db() as db:
        sec_rows = db.execute('SELECT id, data FROM sections WHERE work_id = ?', (anth_work['id'],)).fetchall()
        secs_by_title = {json.loads(r['data']).get('title'): json.loads(r['data']) for r in sec_rows}

    # Essay 1 & Essay 2 verified; Essay 3 recorded-unverified; Essay 4 has no contributor recorded
    lib.annotate(
        secs_by_title['Lanterns at Low Tide']['id'],
        {
            'field': 'bibliography',
            'value': {
                'type': 'chapter',
                'title': 'Lanterns at Low Tide',
                'authors': [{'given': 'Clara', 'family': 'Sato'}],
            },
            'verified_fields': ['title', 'authors'],
            'evidence': 'Essay 1 byline.',
            'status': 'confirmed',
        },
    )
    lib.annotate(
        secs_by_title['Tide Tables']['id'],
        {
            'field': 'bibliography',
            'value': {
                'type': 'chapter',
                'title': 'Tide Tables',
                'authors': [{'given': 'Jonah', 'family': 'Park'}],
            },
            'verified_fields': ['title', 'authors'],
            'evidence': 'Essay 2 byline.',
            'status': 'confirmed',
        },
    )
    lib.annotate(
        secs_by_title['Breakwater Notes']['id'],
        {
            'field': 'bibliography',
            'value': {
                'type': 'chapter',
                'title': 'Breakwater Notes',
                'authors': [{'given': 'Samira', 'family': 'Patel'}],
            },
            'verified_fields': [],
            'evidence': 'Unverified TOC capture.',
            'status': 'provisional',
        },
    )

    project = lib.create_project(title='Anthology Multi-Essay')
    pid = project['id']

    md_draft = (
        'Two verified essays[^1] followed by ibid[^2], wrong second author[^3], '
        'unverified second essay[^4], unrecorded second essay[^5], '
        'and pinned quote plus second essay: "Tidal lanterns guide the morning ferry past the northern shoals."[^6] '
        'And ibid after pinned multi-essay[^7].\n\n'
        '[^1]: Clara Sato, "Lanterns at Low Tide," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 15; '
        'Jonah Park, "Tide Tables," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 52.\n'
        '[^2]: Ibid., 54.\n'
        '[^3]: Clara Sato, "Lanterns at Low Tide," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 15; '
        'Wrong Author, "Tide Tables," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 52.\n'
        '[^4]: Clara Sato, "Lanterns at Low Tide," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 15; '
        'Samira Patel, "Breakwater Notes," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 80.\n'
        '[^5]: Clara Sato, "Lanterns at Low Tide," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 15; '
        'Devon Reed, "Unattributed Harbor Notes," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 95.\n'
        '[^6]: Clara Sato, "Lanterns at Low Tide," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 15; '
        'Jonah Park, "Tide Tables," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 52.\n'
        '[^7]: Ibid., 18.\n'
    )
    rep = lib.check_footnotes(text=md_draft, fmt='md', filename='multi-essay.md', project_id=pid)
    by_id = {it['note_id']: it for it in rep['items']}

    # 1: Two distinct verified essays in same anthology -> matched_verified, zero false mismatch!
    assert by_id['1']['status'] == 'matched_verified'
    assert by_id['1']['metadata_verification'] == 'verified'
    assert not by_id['1']['source_match']['section_id']

    # 2: Ibid. following a 2-essay note stays uncertain_match (never guesses Essay 1)
    assert by_id['2']['status'] == 'uncertain_match'

    # 3: Wrong author on the 2nd essay MUST still be caught as a mismatch!
    assert by_id['3']['status'] == 'mismatch'
    assert 'author' in by_id['3']['mismatched_fields']
    assert 'Jonah Park' in by_id['3']['summary']

    # 4: 2nd essay has recorded-but-unverified contributor -> matched_unverified (mixed), NEVER matched_verified
    assert by_id['4']['status'] == 'matched_unverified'
    assert by_id['4']['metadata_verification'] == 'mixed'

    # 5: 2nd essay has no recorded contributor -> matched_unverified (unknown_in_library), NEVER false mismatch or verified
    assert by_id['5']['status'] == 'matched_unverified'
    auth_5 = next(fc for fc in by_id['5']['field_comparisons'] if fc['field'] == 'author')
    assert auth_5['status'] == 'unknown_in_library'

    # 6 & 7: Quotation-check pinned note citing 2 essays passes cleanly and blocks subsequent Ibid.
    assert by_id['6']['status'] == 'matched_verified'
    assert by_id['7']['status'] == 'uncertain_match'


def test_pinned_quoted_essay_missing_from_multi_essay_note_flags_mismatch(
    tmp_path: Path,
) -> None:
    root = tmp_path / 'anth_pinned_missing'
    anth_doc = docx(
        root / 'Collected Harbor Essays' / 'Anthology.docx',
        [
            ('Heading1', 'Lanterns at Low Tide'),
            'Tidal lanterns guide the morning ferry past the northern shoals.',
            ('Heading1', 'Tide Tables'),
            'Spring tide tables align the harbor bell with the outer channel.',
            ('Heading1', 'Harbor Bells'),
            'Bronze fog bells ring across the narrow breakwater at dusk.',
        ],
    )
    (root / '.catalog').mkdir(parents=True, exist_ok=True)
    (root / '.catalog' / 'library.json').write_text(
        json.dumps(
            {
                'books': [
                    {
                        'title': 'Collected Harbor Essays',
                        'author': 'Arthur Finch',
                        'folder': str(anth_doc.parent),
                        'files': [{'path': str(anth_doc), 'name': anth_doc.name, 'format': 'docx'}],
                        'publication_year': '2021',
                    }
                ]
            }
        ),
        encoding='utf-8',
    )
    lib = Library(root)
    lib.sync(semantic=False)
    anth_work = lib.books()[0]
    lib.annotate(
        anth_work['id'],
        {
            'field': 'bibliography',
            'value': {
                'title': 'Collected Harbor Essays',
                'authors': [],
                'editors': [{'given': 'Arthur', 'family': 'Finch'}],
                'year': '2021',
                'publisher': 'Harbor Press',
            },
            'evidence': 'Synthetic anthology title page.',
            'status': 'confirmed',
        },
    )
    with lib._db() as db:
        sec_rows = db.execute('SELECT id, data FROM sections WHERE work_id = ?', (anth_work['id'],)).fetchall()
        secs_by_title = {json.loads(r['data']).get('title'): json.loads(r['data']) for r in sec_rows}

    for title, given, family in (
        ('Lanterns at Low Tide', 'Clara', 'Sato'),
        ('Tide Tables', 'Jonah', 'Park'),
        ('Harbor Bells', 'Tessa', 'Lin'),
    ):
        lib.annotate(
            secs_by_title[title]['id'],
            {
                'field': 'bibliography',
                'value': {
                    'type': 'chapter',
                    'title': title,
                    'authors': [{'given': given, 'family': family}],
                },
                'evidence': f'Byline for {given} {family}.',
                'status': 'confirmed',
            },
        )

    project = lib.create_project(title='Pinned Anthology Scope Check')
    pid = project['id']

    # Create a saved quotation receipt specifically for Essay A ("Lanterns at Low Tide")
    sel_a = _create_selection_for_work(lib, anth_work['id'], pid)
    sel_a_id = str(sel_a['id'])

    # Note 1: Quotation-check pins Essay A, but note cites ONLY Essay B + Essay C -> MUST flag mismatch!
    # Note 2: Receipt pins Essay A explicitly, but note cites ONLY Essay B + Essay C -> MUST flag mismatch!
    # Note 3: Quotes BOTH Essay A and Essay B, cites BOTH Essay A and Essay B -> matched_verified!
    # Note 4: Quotes BOTH Essay A and Essay B, cites Essay A and Essay C (omits Essay B!) -> MUST flag mismatch!
    md_draft = (
        'Essay A quoted alone: "Tidal lanterns guide the morning ferry past the northern shoals."[^1]\n\n'
        'Paraphrase with explicit Essay A receipt.[^2]\n\n'
        'Both quoted and cited: "Tidal lanterns guide the morning ferry past the northern shoals." '
        'and "Spring tide tables align the harbor bell with the outer channel."[^3]\n\n'
        'Both quoted, Essay B omitted: "Tidal lanterns guide the morning ferry past the northern shoals." '
        'and "Spring tide tables align the harbor bell with the outer channel."[^4]\n\n'
        '[^1]: Jonah Park, "Tide Tables," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 52; '
        'Tessa Lin, "Harbor Bells," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 66.\n'
        f'[^2]: Jonah Park, "Tide Tables," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 52; '
        f'Tessa Lin, "Harbor Bells," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 66 ({sel_a_id}).\n'
        '[^3]: Clara Sato, "Lanterns at Low Tide," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 15; '
        'Jonah Park, "Tide Tables," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 52.\n'
        '[^4]: Clara Sato, "Lanterns at Low Tide," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 15; '
        'Tessa Lin, "Harbor Bells," in *Collected Harbor Essays*, ed. Arthur Finch (Harbor Press, 2021), 66.\n'
    )
    rep = lib.check_footnotes(text=md_draft, fmt='md', filename='pinned-missing.md', project_id=pid)
    by_id = {it['note_id']: it for it in rep['items']}

    # 1: Quotation-check pinned Essay A missing from B+C note -> blocking mismatch naming Clara Sato & Lanterns at Low Tide
    assert by_id['1']['status'] == 'mismatch'
    assert 'author' in by_id['1']['mismatched_fields']
    assert 'title' in by_id['1']['mismatched_fields']
    assert by_id['1']['source_match']['contribution_title'] == 'Lanterns at Low Tide'
    assert 'Clara Sato' in by_id['1']['summary']
    assert 'Lanterns at Low Tide' in by_id['1']['summary']

    # 2: Explicit receipt pinned Essay A missing from B+C note -> blocking mismatch via quotation_receipt
    assert by_id['2']['match_method'] == 'quotation_receipt'
    assert by_id['2']['status'] == 'mismatch'
    assert 'author' in by_id['2']['mismatched_fields']
    assert 'title' in by_id['2']['mismatched_fields']
    assert by_id['2']['source_match']['contribution_title'] == 'Lanterns at Low Tide'

    # 3: Both quoted essays cited cleanly -> matched_verified
    assert by_id['3']['status'] == 'matched_verified'
    assert by_id['3']['metadata_verification'] == 'verified'

    # 4: Second quoted essay (Tide Tables / Jonah Park) missing -> blocking mismatch naming Jonah Park & Tide Tables
    assert by_id['4']['status'] == 'mismatch'
    assert 'author' in by_id['4']['mismatched_fields']
    assert 'title' in by_id['4']['mismatched_fields']
    assert by_id['4']['source_match']['contribution_title'] == 'Tide Tables'
    assert 'Jonah Park' in by_id['4']['summary']
    assert 'Tide Tables' in by_id['4']['summary']


def test_secondary_credits_never_report_matched_verified_when_unrecorded_or_unverified(
    tmp_path: Path,
) -> None:
    fx = _build_synthetic_library(tmp_path)
    lib: Library = fx['lib']  # type: ignore[assignment]
    project = fx['project']  # type: ignore[assignment]
    trans_work = fx['translated']  # type: ignore[assignment]
    pid = project['id']

    # Mark Northern Letters translator as provisional (recorded, not yet verified) while author/title/year stay verified
    lib.annotate(
        trans_work['id'],
        {
            'field': 'bibliography',
            'value': {
                'translators': [{'given': 'Nora', 'family': 'Klein'}],
            },
            'evidence': 'Provisional translator capture pending verification.',
            'status': 'provisional',
        },
    )

    md_draft = (
        'Unrecorded translator[^1], unrecorded editor[^2], matching unverified translator[^3], '
        'and unrecorded editor plus wrong translator[^4].\n\n'
        '[^1]: Elena Vance, *River Chronicles*, 1st ed., trans. Wrong Person (Harbor Press, 1997), 12.\n'
        '[^2]: Elena Vance, *River Chronicles*, 1st ed., ed. Unrecorded Editor (Harbor Press, 1997), 14.\n'
        '[^3]: Martin Brandt, *Northern Letters*, trans. Nora Klein (Harbor Press, 2019), 20.\n'
        '[^4]: Martin Brandt, *Northern Letters*, ed. Unrecorded Editor, trans. Wrong Translator (Harbor Press, 2019), 22.\n'
    )
    rep = lib.check_footnotes(text=md_draft, fmt='md', filename='secondary-credits.md', project_id=pid)
    by_id = {it['note_id']: it for it in rep['items']}

    # 1: Verified author + trans. Wrong Person when library has no translator -> unknown_in_library, NOT matched_verified
    assert by_id['1']['status'] == 'matched_unverified'
    assert by_id['1']['metadata_verification'] == 'mixed'
    auth_1 = next(fc for fc in by_id['1']['field_comparisons'] if fc['field'] == 'author')
    assert auth_1['status'] == 'unknown_in_library'

    # 2: Verified author + ed. Unrecorded Editor when library has no editor -> unknown_in_library, NOT matched_verified
    assert by_id['2']['status'] == 'matched_unverified'
    assert by_id['2']['metadata_verification'] == 'mixed'
    auth_2 = next(fc for fc in by_id['2']['field_comparisons'] if fc['field'] == 'author')
    assert auth_2['status'] == 'unknown_in_library'

    # 3: Verified author + matching unverified translator -> author field recorded_unverified, overall matched_unverified
    assert by_id['3']['status'] == 'matched_unverified'
    assert by_id['3']['metadata_verification'] == 'mixed'
    auth_3 = next(fc for fc in by_id['3']['field_comparisons'] if fc['field'] == 'author')
    assert auth_3['status'] == 'match'
    assert auth_3['library_metadata_status'] == 'recorded_unverified'

    # 4: Real translator mismatch still takes precedence over an unrecorded editor!
    assert by_id['4']['status'] == 'mismatch'
    assert 'author' in by_id['4']['mismatched_fields']
    assert 'Nora Klein' in by_id['4']['summary']


def test_modified_modules_resolve_type_hints_cleanly() -> None:
    for mod in (
        footnote_check,
        quotation_check,
        studio,
        pre_submission_check,
        wr_pre_sub,
        wr_models,
        ui_models,
        agent_checkpoint,
    ):
        for name, obj in vars(mod).items():
            if name.startswith('__'):
                continue
            if getattr(obj, '__module__', None) != mod.__name__:
                continue
            if isinstance(obj, type) or callable(obj):
                typing.get_type_hints(obj)
