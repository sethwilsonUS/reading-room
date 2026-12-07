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
from book_library.agent_checkpoint import AgentCheckpoint, DISPATCH_MODE_IN_APP_POINTER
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

    # Local only footnote finding and section item must scrub note_text and private UI paths
    fn_findings = [f for f in bounded['findings'] if f['section'] == 'footnotes']
    assert len(fn_findings) == 1
    assert fn_findings[0]['target']['note_text'] == ''
    assert fn_findings[0]['pointer_only'] is True

    fn_items = bounded['sections']['footnotes']['items']
    assert len(fn_items) == 1
    assert fn_items[0]['note_text'] == ''
    assert fn_items[0]['pointer_only'] is True
    assert 'book_path' not in fn_items[0]['source_match']
    assert 'read_path' not in fn_items[0]['source_match']
    assert 'cite_path' not in fn_items[0]['source_match']
    assert 'Revised river currents' not in json.dumps(fn_items[0])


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
