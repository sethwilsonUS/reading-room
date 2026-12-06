"""Tests for the quotation check engine (.docx, Markdown, plain text), locator checks,
embedded quotations, expiring acknowledgments, security guards, CLI, and web API.

All sources and drafts use 100% invented synthetic prose.
"""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import stat
from zipfile import ZipFile, ZipInfo

from fastapi.testclient import TestClient
import pytest

from book_library import cli, quotation_check, quotation_check_cli
from book_library.service import Library
from book_library.web import create_app
from test_service import docx as make_source_docx, seed

ORIGIN = 'http://127.0.0.1:8765'

_W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
_R_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'


def _xml_escape(text: str) -> str:
    return (
        text.replace('&', '&amp;')
        .replace('<', '&lt;')
        .replace('>', '&gt;')
        .replace('"', '&quot;')
    )


def _write_draft_docx(
    path: Path,
    *,
    body_paragraphs: list[dict],
    footnotes: list[tuple[str, str]] | None = None,
    endnotes: list[tuple[str, str]] | None = None,
    extra_members: dict[str, bytes | str] | None = None,
) -> Path:
    """Build a synthetic .docx draft supporting styles, footnote refs, Zotero fields, and notes."""
    styles_xml = (
        f'<w:styles xmlns:w="{_W_NS}">'
        '<w:style w:type="paragraph" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="Heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Quote"><w:name w:val="Quote"/></w:style>'
        '</w:styles>'
    )
    body_xml_parts: list[str] = []
    for para in body_paragraphs:
        style_id = para.get('style', 'Normal')
        p_inner = f'<w:pPr><w:pStyle w:val="{style_id}"/></w:pPr>'
        for run in para.get('runs', []):
            if 'footnote_id' in run:
                p_inner += f'<w:r><w:footnoteReference w:id="{_xml_escape(str(run["footnote_id"]))}"/></w:r>'
            elif 'endnote_id' in run:
                p_inner += f'<w:r><w:endnoteReference w:id="{_xml_escape(str(run["endnote_id"]))}"/></w:r>'
            elif 'zotero_csl' in run:
                csl_str = json.dumps(run['zotero_csl'])
                p_inner += (
                    '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                    f'<w:r><w:instrText xml:space="preserve"> ADDIN ZOTERO_ITEM CSL_CITATION {csl_str} </w:instrText></w:r>'
                    '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                    f'<w:r><w:t xml:space="preserve">{_xml_escape(run["text"])}</w:t></w:r>'
                    '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
                )
            else:
                p_inner += f'<w:r><w:t xml:space="preserve">{_xml_escape(run["text"])}</w:t></w:r>'
        body_xml_parts.append(f'<w:p>{p_inner}</w:p>')

    doc_xml = (
        f'<w:document xmlns:w="{_W_NS}" xmlns:r="{_R_NS}">'
        f'<w:body>{"".join(body_xml_parts)}</w:body>'
        '</w:document>'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, 'w') as zf:
        zf.writestr(
            '[Content_Types].xml',
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '</Types>',
        )
        zf.writestr('word/styles.xml', styles_xml)
        zf.writestr('word/document.xml', doc_xml)
        if footnotes is not None:
            fn_xml = [
                f'<w:footnotes xmlns:w="{_W_NS}">',
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:t>---</w:t></w:r></w:p></w:footnote>',
            ]
            for fid, ftext in footnotes:
                fn_xml.append(
                    f'<w:footnote w:type="normal" w:id="{_xml_escape(fid)}">'
                    f'<w:p><w:r><w:footnoteRef/></w:r><w:r><w:t xml:space="preserve">{_xml_escape(ftext)}</w:t></w:r></w:p>'
                    '</w:footnote>'
                )
            fn_xml.append('</w:footnotes>')
            zf.writestr('word/footnotes.xml', ''.join(fn_xml))
        if endnotes is not None:
            en_xml = [f'<w:endnotes xmlns:w="{_W_NS}">']
            for eid, etext in endnotes:
                en_xml.append(
                    f'<w:endnote w:type="normal" w:id="{_xml_escape(eid)}">'
                    f'<w:p><w:r><w:endnoteRef/></w:r><w:r><w:t xml:space="preserve">{_xml_escape(etext)}</w:t></w:r></w:p>'
                    '</w:endnote>'
                )
            en_xml.append('</w:endnotes>')
            zf.writestr('word/endnotes.xml', ''.join(en_xml))
        for member, payload in (extra_members or {}).items():
            zf.writestr(member, payload)
    return path


def _write_epub(path: Path, documents: dict[str, str], spine: list[str], *, title: str = 'Harbor Commentary', author: str = 'Jane Doe') -> Path:
    items = ''.join(
        f'<item id="d{i}" href="{name}" media-type="application/xhtml+xml"/>'
        for i, name in enumerate(documents)
    )
    name_ids = {name: f'd{i}' for i, name in enumerate(documents)}
    refs = ''.join(f'<itemref idref="{name_ids[name]}"/>' for name in spine)
    opf = (
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<dc:title>{_xml_escape(title)}</dc:title>'
        f'<dc:creator>{_xml_escape(author)}</dc:creator>'
        '<dc:publisher>Harbor Press</dc:publisher>'
        '<dc:date>2024</dc:date>'
        '</metadata>'
        f'<manifest>{items}</manifest>'
        f'<spine>{refs}</spine>'
        '</package>'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr(
            'META-INF/container.xml',
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="EPUB/package.opf" media-type="application/oebps-package+xml"/>'
            '</rootfiles></container>',
        )
        zf.writestr('EPUB/package.opf', opf)
        for name, body in documents.items():
            zf.writestr(
                'EPUB/' + name,
                '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
                '<head><title>Section</title></head>'
                f'<body>{body}</body></html>',
            )
    return path


def _csrf_post(client: TestClient, path: str, fields: dict[str, str], *, is_ui: bool = True):
    csrf = client.get('/api/ui/bootstrap').json()['csrf']
    url = ('/api/ui' + path) if is_ui else path
    return client.post(
        url,
        json={'fields': fields},
        headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf},
    )


def _setup_paged_epub_library(tmp_path: Path) -> tuple[Library, str, str]:
    epub_path = _write_epub(
        tmp_path / 'books' / 'Harbor.epub',
        {
            'nav.xhtml': (
                '<nav epub:type="page-list"><ol>'
                '<li><a href="ch1.xhtml#p42">42</a></li>'
                '<li><a href="ch1.xhtml#p43">43</a></li>'
                '</ol></nav>'
            ),
            'ch1.xhtml': (
                '<h1>A Gathering</h1>'
                '<p><span id="p42"/>Copper birds gather beside the wide river at dawn.</p>'
                '<p><span id="p43"/>Silver bells mark the quiet morning watch.</p>'
                '<p>As Jordan Scholar writes, "Lanterns guide every traveler across the shallow ford."</p>'
            ),
        },
        ['ch1.xhtml'],
        title='The River and the Thread',
        author='Jane Doe',
    )
    (tmp_path / '.catalog').mkdir(parents=True, exist_ok=True)
    (tmp_path / '.catalog' / 'library.json').write_text(
        json.dumps(
            {
                'books': [
                    {
                        'title': 'The River and the Thread',
                        'author': 'Jane Doe',
                        'folder': str(epub_path.parent),
                        'edition': '1st ed.',
                        'publication_year': '2024',
                        'publisher': 'Harbor Press',
                        'files': [{'path': str(epub_path), 'name': epub_path.name, 'format': 'epub'}],
                    }
                ]
            }
        ),
        encoding='utf-8',
    )
    lib = Library(tmp_path)
    lib.sync(semantic=False)
    work = lib.books()[0]
    hit = lib.search('Copper birds', engine='exact')['direct'][0]
    return lib, work['id'], hit['id']


def test_format_parity_docx_markdown_and_plaintext_with_unlinked_zotero(tmp_path: Path):
    lib, _work_id, _passage_id = _setup_paged_epub_library(tmp_path)

    # Same synthetic draft across .docx (unlinked rendered Zotero footnotes + body + blockquote + footnote quote),
    # .md, and .txt:
    # 1) Body inline quote + unlinked Zotero footnote with quoted chapter title ("A Gathering")
    # 2) Body blockquote + footnote quote
    # 3) Footnote containing ONLY an unlinked Zotero citation (must NOT be flagged as quotation!)
    docx_draft = _write_draft_docx(
        tmp_path / 'draft.docx',
        body_paragraphs=[
            {'style': 'Heading1', 'runs': [{'text': 'Draft Paper'}]},
            {
                'style': 'Normal',
                'runs': [
                    {'text': 'Doe notes that “Copper birds gather beside the wide river at dawn.”'},
                    {'footnote_id': '1'},
                ],
            },
            {
                'style': 'Quote',
                'runs': [
                    {'text': 'Silver bells mark the quiet morning watch.'},
                    {'footnote_id': '2'},
                ],
            },
            {
                'style': 'Normal',
                'runs': [
                    {'text': 'Her opening background summarizes the harbor.'},
                    {'footnote_id': '3'},
                ],
            },
        ],
        footnotes=[
            ('1', 'Jane Doe, “A Gathering,” in The River and the Thread (Harbor Press, 2024), 42.'),
            (
                '2',
                'Jane Doe, “A Gathering,” in The River and the Thread (Harbor Press, 2024), 43: '
                '“Silver bells mark the quiet morning watch.”',
            ),
            ('3', 'See Jane Doe, “A Gathering,” in The River and the Thread (Harbor Press, 2024), 42.'),
        ],
    )

    md_text = (
        '# Draft Paper\n\n'
        'Doe notes that “Copper birds gather beside the wide river at dawn.”[^1]\n\n'
        '> Silver bells mark the quiet morning watch.[^2]\n\n'
        'Her opening background summarizes the harbor.[^3]\n\n'
        '[^1]: Jane Doe, “A Gathering,” in *The River and the Thread* (Harbor Press, 2024), 42.\n'
        '[^2]: Jane Doe, “A Gathering,” in *The River and the Thread* (Harbor Press, 2024), 43: '
        '“Silver bells mark the quiet morning watch.”\n'
        '[^3]: See Jane Doe, “A Gathering,” in *The River and the Thread* (Harbor Press, 2024), 42.\n'
    )
    txt_text = (
        'Draft Paper\n\n'
        'Doe notes that “Copper birds gather beside the wide river at dawn.”[1]\n\n'
        '    Silver bells mark the quiet morning watch.[2]\n\n'
        'Her opening background summarizes the harbor.[3]\n\n'
        'Footnotes:\n'
        '[1] Jane Doe, “A Gathering,” in The River and the Thread (Harbor Press, 2024), 42.\n'
        '[2] Jane Doe, “A Gathering,” in The River and the Thread (Harbor Press, 2024), 43: '
        '“Silver bells mark the quiet morning watch.”\n'
        '[3] See Jane Doe, “A Gathering,” in The River and the Thread (Harbor Press, 2024), 42.\n'
    )
    md_path = tmp_path / 'draft.md'
    md_path.write_text(md_text, encoding='utf-8')
    txt_path = tmp_path / 'draft.txt'
    txt_path.write_text(txt_text, encoding='utf-8')

    r_docx = lib.check_quotations(file_path=docx_draft)
    r_md = lib.check_quotations(file_path=md_path)
    r_txt = lib.check_quotations(file_path=txt_path)

    for report in (r_docx, r_md, r_txt):
        # Footnote 3's quoted title "A Gathering" must be recognized as a citation, NOT a quotation!
        assert report['total_quotations'] == 3
        assert report['by_status']['verified'] == 3
        assert report['open_discrepancies_count'] == 0
        assert [it['quote_text'] for it in report['items']] == [
            'Copper birds gather beside the wide river at dawn.',
            'Silver bells mark the quiet morning watch.',
            'Silver bells mark the quiet morning watch.',
        ]
        assert [it['cited_locator']['value'] for it in report['items']] == ['42', '43', '43']
        assert all(it['zotero_detected'] is True for it in report['items'])
        assert report['items'][2]['draft_area'] == 'footnote'


def test_docx_live_zotero_csl_fields_and_endnotes_recognized(tmp_path: Path):
    lib, _wid, _pid = _setup_paged_epub_library(tmp_path)
    draft = _write_draft_docx(
        tmp_path / 'zotero_fields.docx',
        body_paragraphs=[
            {
                'style': 'Normal',
                'runs': [
                    {'text': 'As stated, "Copper birds gather beside the wide river at dawn."'},
                    {
                        'zotero_csl': {
                            'citationItems': [
                                {
                                    'locator': '42',
                                    'label': 'page',
                                    'itemData': {
                                        'title': 'A Gathering',
                                        'author': [{'given': 'Jane', 'family': 'Doe'}],
                                    },
                                }
                            ]
                        },
                        'text': ' (Jane Doe, "A Gathering," 42)',
                    },
                ],
            },
            {
                'style': 'Normal',
                'runs': [
                    {'text': 'Also noted in endnote.'},
                    {'endnote_id': '1'},
                ],
            },
        ],
        endnotes=[
            (
                '1',
                'Jane Doe, "A Gathering," in The River and the Thread (Harbor Press, 2024), 43: '
                '"Silver bells mark the quiet morning watch."',
            ),
        ],
    )
    report = lib.check_quotations(file_path=draft)
    assert report['total_quotations'] == 2
    assert report['by_status']['verified'] == 2
    assert report['items'][0]['zotero_detected'] is True
    assert report['items'][1]['draft_area'] == 'endnote'


def test_scholarly_alterations_and_precise_wording_drift(tmp_path: Path):
    lib, _wid, _pid = _setup_paged_epub_library(tmp_path)
    draft = (
        'Valid alterations: “[C]opper birds … beside the [very] wide river at dawn” (Doe 2024, 42).\n\n'
        'Substantive drift: “Copper eagles gather beside the river at dawn” (Doe 2024, 42).\n'
    )
    report = lib.check_quotations(text=draft, fmt='markdown')
    assert report['total_quotations'] == 2
    # Worst-first: wording_drift comes before verified
    assert [it['status'] for it in report['items']] == ['wording_drift', 'verified']

    drift_item = report['items'][0]
    diffs = drift_item['wording_check']['differences']
    assert any(d['kind'] == 'replace' and d['source'] == 'birds' and d['draft'] == 'eagles' for d in diffs)
    assert any(d['kind'] == 'delete' and d['source'] == 'wide' for d in diffs)
    assert 'eagles' in drift_item['wording_check']['diff_summary']
    assert 'wide' in drift_item['wording_check']['diff_summary']

    ok_item = report['items'][1]
    assert ok_item['wording_check']['exact'] is True
    assert set(ok_item['wording_check']['alterations_tolerated']) >= {
        'smart_quotes',
        'ellipses',
        'bracketed_insertions',
    }


def test_locator_ladder_page_witness_and_forbidden_ordinals(tmp_path: Path):
    # Create an unpaged DOCX source in the library, then test:
    # 1. Chapter/section rung when no page or witness exists
    # 2. Recording a same-edition page witness upgrades rung to printed_page, labelled distinctly
    # 3. Extraction ordinals / PDF page indices ALWAYS fail as locator_mismatch
    src_docx = make_source_docx(
        tmp_path / 'books' / 'Unpaged.docx',
        [
            ('Heading1', 'Harbor Reflections'),
            'Timber bridges cross the quiet stream in winter.',
        ],
    )
    lib = seed(
        tmp_path,
        [
            {
                'title': 'Harbor Reflections',
                'author': 'Alex Writer',
                'paths': [src_docx],
                'metadata': {'edition': '2nd ed.', 'publication_year': '2024', 'publisher': 'North Press'},
            }
        ],
    )
    lib.sync(semantic=False)
    hit = lib.search('Timber bridges', engine='exact')['direct'][0]
    passage_id = hit['id']

    # Before witness: chapter/section rung matches sec. "Harbor Reflections", rejects invented page 18, rejects block 1
    draft_before = (
        'Section match: "Timber bridges cross the quiet stream in winter" (Alex Writer, sec. "Harbor Reflections").\n\n'
        'Invented page: "Timber bridges cross the quiet stream in winter" (Alex Writer, p. 18).\n\n'
        'Forbidden ordinal: "Timber bridges cross the quiet stream in winter" (Alex Writer, block 2).\n'
    )
    res_before = lib.check_quotations(text=draft_before, fmt='txt')
    assert [it['status'] for it in res_before['items']] == [
        'locator_mismatch',
        'locator_mismatch',
        'verified',
    ]
    assert res_before['items'][2]['locator_check']['ladder_rung'] == 'chapter_or_section'

    # Record a same-edition page witness for page 18
    lib.record_page_witness(
        {
            'target_scope': 'passage',
            'target_id': passage_id,
            'page': '18',
            'witness_identity': 'Logos Bible Software',
            'witness_kind': 'logos',
            'edition_evidence': 'Confirmed identical 2nd ed. 2024 North Press imprint.',
            'witness_edition': '2nd ed.',
            'witness_year': '2024',
            'same_edition': True,
            'checked_by': 'Seth Wilson',
            'checked_at': '2026-12-05',
        }
    )

    draft_after = (
        'Witness match: "Timber bridges cross the quiet stream in winter" (Alex Writer, p. 18).\n\n'
        'Forbidden PDF page: "Timber bridges cross the quiet stream in winter" (Alex Writer, PDF page 1).\n'
    )
    res_after = lib.check_quotations(text=draft_after, fmt='txt')
    assert [it['status'] for it in res_after['items']] == ['locator_mismatch', 'verified']
    ok_loc = res_after['items'][1]['locator_check']
    assert ok_loc['uses_page_witness'] is True
    assert ok_loc['locator_source'] == 'page_witness'
    assert ok_loc['locator_source_label'] == 'Page witness'
    assert ok_loc['source_locator']['witness']['witness_identity'] == 'Logos Bible Software'


def test_standard_reference_rung_and_embedded_quotations_severity_order(tmp_path: Path):
    lib, work_id, _pid = _setup_paged_epub_library(tmp_path)

    # Also seed a second unpaged source in its own folder with a standard_reference annotation
    classic_docx = make_source_docx(
        tmp_path / 'books' / 'classic' / 'Classic.docx',
        [
            ('Heading1', 'Book One'),
            'Early morning stillness prepares the heart for study.',
        ],
    )
    with open(tmp_path / '.catalog' / 'library.json', 'r+', encoding='utf-8') as f:
        cat = json.load(f)
        cat['books'].append(
            {
                'title': 'Classic Treatise',
                'author': 'Ancient Thinker',
                'folder': str(classic_docx.parent),
                'files': [{'path': str(classic_docx), 'name': classic_docx.name, 'format': 'docx'}],
            }
        )
        f.seek(0)
        json.dump(cat, f)
        f.truncate()
    lib.sync(semantic=False)
    classic_hit = lib.search('Early morning stillness', engine='exact')['direct'][0]
    lib.annotate(
        classic_hit['section_id'],
        {
            'field': 'bibliography',
            'value': {'standard_reference': '1.2.3'},
            'evidence': 'Printed standard division 1.2.3.',
            'origin': 'user',
            'status': 'confirmed',
        },
    )

    # Draft exercises ALL 5 severities in scrambled draft order so severity sort is proven!
    draft = (
        '1. Verified standard ref: "Early morning stillness prepares the heart for study" (Ancient Thinker, 1.2.3).\n\n'
        '2. Wording drift: "Copper birds soar beside the wide river at dawn" (Jane Doe, 42).\n\n'
        '3. Locator mismatch: "Silver bells mark the quiet morning watch" (Jane Doe, 99).\n\n'
        '4. Embedded quotation: "Lanterns guide every traveler across the shallow ford" (Jane Doe, 42).\n\n'
        '5. Not in library: "Completely invented prose absent from every volume" (Unknown, 12).\n'
    )
    report = lib.check_quotations(text=draft, fmt='txt')
    assert [it['status'] for it in report['items']] == [
        'not_in_library',
        'embedded_quotation',
        'locator_mismatch',
        'wording_drift',
        'verified',
    ]
    embedded_item = report['items'][1]
    assert embedded_item['quoted_in']['is_embedded'] is True
    assert 'Jordan Scholar' in embedded_item['quoted_in']['original_source']
    assert 'quoted in' in embedded_item['quoted_in']['recommended_citation'].lower()


def test_project_acknowledgments_work_record_and_auto_expiry(tmp_path: Path):
    lib, _wid, _pid = _setup_paged_epub_library(tmp_path)
    course = lib.create_course(term='Spring 2027', title='Ethics Seminar')
    proj = lib.create_project(title='Midterm Essay', course_id=course['id'])
    pid = proj['id']

    draft_v1 = 'Draft quote: "Copper birds fly beside the wide river at dawn" (Jane Doe, 42).\n'
    r1 = lib.check_quotations(text=draft_v1, fmt='txt', project_id=pid)
    item1 = r1['items'][0]
    assert item1['status'] == 'wording_drift'
    assert item1['acknowledged'] is False

    # Acknowledge discrepancy with a reason + idempotent replay
    ack_res = lib.acknowledge_quotation_discrepancy(
        pid,
        quote_text=item1['quote_text'],
        cited_locator=item1['cited_locator_display'],
        issue_status=item1['status'],
        reason='Deliberate paraphrase retained for comparison.',
        draft_label=item1['draft_location'],
        source_work_id=item1['source_match']['work_id'],
        source_passage_id=item1['source_match']['passage_id'],
        request_id='req_ack_1',
    )
    assert ack_res['recorded'] is True
    assert ack_res['work_record_entry']['entry_type'] == 'quotation_check_acknowledged'
    assert ack_res['work_record_entry']['category'] == 'author_work'

    # Idempotent replay with same request_id
    replay = lib.acknowledge_quotation_discrepancy(
        pid,
        quote_text=item1['quote_text'],
        cited_locator=item1['cited_locator_display'],
        issue_status=item1['status'],
        reason='Deliberate paraphrase retained for comparison.',
        draft_label=item1['draft_location'],
        source_work_id=item1['source_match']['work_id'],
        source_passage_id=item1['source_match']['passage_id'],
        request_id='req_ack_1',
    )
    assert replay['idempotent_replay'] is True

    # Re-checking unchanged draft keeps discrepancy closed WITHOUT verifying it
    r2 = lib.check_quotations(text=draft_v1, fmt='txt', project_id=pid)
    assert r2['items'][0]['status'] == 'wording_drift'
    assert r2['items'][0]['acknowledged'] is True
    assert r2['items'][0]['effective_status'] == 'acknowledged'
    assert r2['acknowledged_count'] == 1
    assert r2['open_discrepancies_count'] == 0

    # Changing the cited locator expires the acknowledgment automatically
    draft_changed_loc = 'Draft quote: "Copper birds fly beside the wide river at dawn" (Jane Doe, 43).\n'
    r3 = lib.check_quotations(text=draft_changed_loc, fmt='txt', project_id=pid)
    assert r3['items'][0]['acknowledged'] is False
    assert r3['items'][0]['expired_acknowledgment']['expired_reason'] == 'cited_locator_changed'

    # Changing the quoted text expires the acknowledgment automatically
    draft_changed_quote = 'Draft quote: "Copper birds glide beside the wide river at dawn" (Jane Doe, 42).\n'
    r4 = lib.check_quotations(text=draft_changed_quote, fmt='txt', project_id=pid)
    assert r4['items'][0]['acknowledged'] is False
    assert r4['items'][0]['expired_acknowledgment']['expired_reason'] == 'quoted_text_changed'

    # Revoking / reopening acknowledgment works cleanly
    ack_id = ack_res['acknowledgment']['acknowledgment_id']
    rev = lib.revoke_quotation_acknowledgment(pid, ack_id, reason='Re-checking before final draft')
    assert rev['revoked'] is True
    r5 = lib.check_quotations(text=draft_v1, fmt='txt', project_id=pid)
    assert r5['items'][0]['acknowledged'] is False


def test_cli_agent_policy_local_only_bounds_and_author_only_ack(tmp_path: Path, capsys, monkeypatch):
    lib, work_id, _pid = _setup_paged_epub_library(tmp_path)
    lib.set_ai_permission(work_id, 'local_only', reason='Institutional license', origin='institutional_license')
    course = lib.create_course(term='Spring 2027', title='Seminar')
    proj = lib.create_project(title='Paper', course_id=course['id'])
    draft_path = tmp_path / 'draft.md'
    draft_path.write_text(
        'As Doe notes, "Copper birds gather beside the wide river at dawn."[^1]\n\n'
        '[^1]: Jane Doe, *The River and the Thread* (Harbor Press, 2024), 42.\n',
        encoding='utf-8',
    )

    # Author CLI run works
    monkeypatch.setattr(
        'sys.argv',
        ['library', '--root', str(tmp_path), 'quotation-check', 'check', '--file', str(draft_path), '--project', proj['id'], '--json'],
    )
    assert cli.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out['total_quotations'] == 1
    assert out['items'][0]['status'] == 'verified'

    # Agent CLI enforces local_only excerpt bounds and refuses author-only acknowledge
    monkeypatch.setattr(
        'sys.argv',
        ['library', '--root', str(tmp_path), 'quotation-check', 'check', '--file', str(draft_path), '--project', proj['id'], '--agent-name', 'codex', '--json'],
    )
    assert cli.main() == 0
    agent_out = json.loads(capsys.readouterr().out)
    assert agent_out['bounded'] is True
    assert agent_out['items'][0]['bounded'] is True

    monkeypatch.setattr(
        'sys.argv',
        [
            'library', '--root', str(tmp_path), 'quotation-check', 'acknowledge',
            '--project', proj['id'], '--quote', 'Some quote', '--status', 'wording_drift',
            '--reason', 'Agent attempt', '--agent-name', 'codex', '--json',
        ],
    )
    assert cli.main() == 1
    err = json.loads(capsys.readouterr().err)
    assert err['code'] == 'policy_refused'
    assert err['policy_refusal']['rule'] == 'author_only_governance'

    # Project AI policy forbid_reading blocks agent quotation-check
    lib.update_project(proj['id'], ai_policy_restrictions={'forbid_reading': True})
    monkeypatch.setattr(
        'sys.argv',
        ['library', '--root', str(tmp_path), 'quotation-check', 'check', '--file', str(draft_path), '--project', proj['id'], '--agent-name', 'codex', '--json'],
    )
    assert cli.main() == 1
    err2 = json.loads(capsys.readouterr().err)
    assert err2['code'] == 'policy_refused'
    assert err2['policy_refusal']['rule'] == 'forbid_reading'


def test_security_guards_symlinks_xml_entities_path_traversal_and_json_depth(tmp_path: Path):
    lib, _wid, _pid = _setup_paged_epub_library(tmp_path)

    # 1. Symlink draft refused
    real_md = tmp_path / 'real.md'
    real_md.write_text('"Copper birds gather beside the wide river at dawn."', encoding='utf-8')
    sym_md = tmp_path / 'link.md'
    sym_md.symlink_to(real_md)
    with pytest.raises(quotation_check.QuotationCheckError, match='symlink'):
        lib.check_quotations(file_path=sym_md)

    # 2. Oversized draft refused
    huge_txt = tmp_path / 'huge.txt'
    huge_txt.write_bytes(b'a' * (quotation_check.MAX_TEXT_DRAFT_BYTES + 1))
    with pytest.raises(quotation_check.QuotationCheckError, match='safety limit'):
        lib.check_quotations(file_path=huge_txt)

    # 3. DOCX with <!ENTITY XML bomb declaration refused
    entity_docx = tmp_path / 'entity.docx'
    with ZipFile(entity_docx, 'w') as zf:
        zf.writestr(
            'word/document.xml',
            '<!DOCTYPE doc [<!ENTITY xxe "boom">]><w:document xmlns:w="' + _W_NS + '"><w:body/></w:document>',
        )
    with pytest.raises(quotation_check.QuotationCheckError, match='DOCTYPE|ENTITY'):
        lib.check_quotations(file_path=entity_docx)

    # 4. DOCX with path traversal member refused
    trav_docx = tmp_path / 'trav.docx'
    with ZipFile(trav_docx, 'w') as zf:
        zf.writestr('../evil.txt', 'bad')
        zf.writestr('word/document.xml', f'<w:document xmlns:w="{_W_NS}"><w:body/></w:document>')
    with pytest.raises(quotation_check.QuotationCheckError, match='traversal|Unsafe'):
        lib.check_quotations(file_path=trav_docx)

    # 5. DOCX with symlink ZIP member refused
    symzip_docx = tmp_path / 'symzip.docx'
    with ZipFile(symzip_docx, 'w') as zf:
        info = ZipInfo('word/document.xml')
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, '/etc/passwd')
    with pytest.raises(quotation_check.QuotationCheckError, match='symlink'):
        lib.check_quotations(file_path=symzip_docx)

    # 6. Symlink acknowledgments store & NaN/deep JSON refused
    proj = lib.create_project(title='Security Project')
    ack_path = quotation_check.acknowledgments_path(lib)
    other = tmp_path / 'other.jsonl'
    other.write_text('', encoding='utf-8')
    ack_path.symlink_to(other)
    with pytest.raises(Exception, match='symlink'):
        lib.quotation_acknowledgments(proj['id'])
    ack_path.unlink()
    ack_path.write_text('{"event": "acknowledge", "val": NaN}\n', encoding='utf-8')
    with pytest.raises(Exception, match='Non-standard JSON|NaN'):
        lib.quotation_acknowledgments(proj['id'])


def test_web_routes_csrf_origin_403_and_acknowledgment_roundtrip(tmp_path: Path):
    lib, _wid, _pid = _setup_paged_epub_library(tmp_path)
    proj = lib.create_project(title='Web Essay')
    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url=ORIGIN)

    # GET page
    page_res = client.get(f'/api/ui/projects/{proj["id"]}/quotation-check')
    assert page_res.status_code == 200
    assert page_res.json()['page'] == 'quotation_check'

    # Origin / CSRF 403 rejection
    bad_origin = client.post(
        f'/api/ui/projects/{proj["id"]}/quotation-check',
        json={'fields': {'draft_text': '"test"'}},
        headers={'Origin': 'https://evil.example', 'X-CSRF-Token': 'bad'},
    )
    assert bad_origin.status_code == 403

    bad_csrf = client.post(
        f'/api/ui/projects/{proj["id"]}/quotation-check',
        json={'fields': {'draft_text': '"test"'}},
        headers={'Origin': ORIGIN, 'X-CSRF-Token': 'wrong'},
    )
    assert bad_csrf.status_code == 403

    # Upload a real synthetic .docx via base64
    docx_path = _write_draft_docx(
        tmp_path / 'web_draft.docx',
        body_paragraphs=[
            {
                'style': 'Normal',
                'runs': [
                    {'text': 'As Doe writes, “Copper birds fly beside the wide river at dawn.”'},
                    {'footnote_id': '1'},
                ],
            }
        ],
        footnotes=[('1', 'Jane Doe, “A Gathering,” in The River and the Thread (Harbor Press, 2024), 42.')],
    )
    b64 = base64.b64encode(docx_path.read_bytes()).decode('ascii')
    check_res = _csrf_post(
        client,
        f'/projects/{proj["id"]}/quotation-check',
        {'draft_format': 'docx', 'draft_filename': 'web_draft.docx', 'draft_base64': b64},
    )
    assert check_res.status_code == 200
    report = check_res.json()['data']['report']
    assert report['total_quotations'] == 1
    item = report['items'][0]
    assert item['status'] == 'wording_drift'

    # Acknowledge via /api/projects/{id}/quotation-check/acknowledge
    ack_res = _csrf_post(
        client,
        f'/api/projects/{proj["id"]}/quotation-check/acknowledge',
        {
            'quote_text': item['quote_text'],
            'quote_sha256': item['quote_sha256'],
            'cited_locator': item['cited_locator_display'],
            'locator_sha256': item['locator_sha256'],
            'issue_status': item['status'],
            'reason': 'Intentional wording check note',
            'draft_label': item['draft_location'],
            'request_id': 'req_web_1',
        },
        is_ui=False,
    )
    assert ack_res.status_code == 200
    assert ack_res.json()['ok'] is True
    ack_id = ack_res.json()['acknowledgment']['acknowledgment_id']

    # Revoke via /api/projects/{id}/quotation-check/revoke
    rev_res = _csrf_post(
        client,
        f'/api/projects/{proj["id"]}/quotation-check/revoke',
        {'acknowledgment_id': ack_id, 'request_id': 'req_web_rev_1'},
        is_ui=False,
    )
    assert rev_res.status_code == 200
    assert rev_res.json()['acknowledgment']['active'] is False

    # Unsupported content-type returns 415
    csrf = client.get('/api/ui/bootstrap').json()['csrf']
    bad_ct = client.post(
        f'/api/ui/projects/{proj["id"]}/quotation-check',
        content=b'not json',
        headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf, 'Content-Type': 'text/plain'},
    )
    assert bad_ct.status_code == 415


def test_curated_segment_embedded_quotation_and_disabled_work_record_acks(tmp_path: Path):
    src_docx = make_source_docx(
        tmp_path / 'books' / 'Commentary.docx',
        [
            ('Heading1', 'Chapter One'),
            'The surrounding author opens the section here.',
            'An embedded reflection on quiet persistence appears here.',
        ],
    )
    lib = seed(
        tmp_path,
        [{'title': 'Modern Commentary', 'author': 'Main Author', 'paths': [src_docx]}],
    )
    lib.sync(semantic=False)
    hit = lib.search('embedded reflection', engine='exact')['direct'][0]
    read = lib.read(hit['id'], context=0)
    blocks = read['blocks']
    # Mark second block as a curated quotation segment attributed to another writer
    lib.annotate(
        hit['id'],
        {
            'field': 'segments',
            'value': [
                {
                    'first_block_id': blocks[0]['id'],
                    'last_block_id': blocks[1]['id'],
                    'text_type': 'commentary',
                    'attribution': 'Main Author',
                    'bibliography': {'type': 'book'},
                },
                {
                    'first_block_id': blocks[2]['id'],
                    'last_block_id': blocks[2]['id'],
                    'text_type': 'quotation',
                    'attribution': 'Earlier Philosopher',
                    'bibliography': {'type': 'book'},
                },
            ],
            'evidence': 'Source segment attributed to Earlier Philosopher.',
            'origin': 'user',
            'status': 'confirmed',
        },
    )

    draft = 'Draft: "An embedded reflection on quiet persistence appears here." (Main Author, sec. "Chapter One").\n'
    report = lib.check_quotations(text=draft, fmt='txt')
    assert report['items'][0]['status'] == 'embedded_quotation'
    assert report['items'][0]['quoted_in']['original_source'] == 'Earlier Philosopher'
    assert 'quoted in' in report['items'][0]['quoted_in']['recommended_citation'].lower()

    # Standalone project with work_record_enabled=False: durable ack without creating work-records dir
    standalone = lib.create_project(title='Standalone Essay')
    ack = lib.acknowledge_quotation_discrepancy(
        standalone['id'],
        quote_text=report['items'][0]['quote_text'],
        cited_locator=report['items'][0]['cited_locator_display'],
        issue_status='embedded_quotation',
        reason='Will verify original philosopher edition.',
        request_id='req_standalone_1',
    )
    assert ack['recorded'] is True
    assert ack['work_record_entry'] is None
    assert not (lib.state / 'work-records' / standalone['id']).exists()

    # Reusing request_id with a different reason must raise ValueError
    with pytest.raises(ValueError, match='request_id'):
        lib.acknowledge_quotation_discrepancy(
            standalone['id'],
            quote_text=report['items'][0]['quote_text'],
            cited_locator=report['items'][0]['cited_locator_display'],
            issue_status='embedded_quotation',
            reason='Different reason',
            request_id='req_standalone_1',
        )


def test_json_depth_and_fifo_security_guards(tmp_path: Path):
    lib, _wid, _pid = _setup_paged_epub_library(tmp_path)
    proj = lib.create_project(title='Depth Test')

    # JSON depth > MAX_JSON_DEPTH rejected in acknowledgments store
    deep: object = 'leaf'
    for _ in range(135):
        deep = [deep]
    ack_path = quotation_check.acknowledgments_path(lib)
    ack_path.write_text(json.dumps({'event': 'acknowledge', 'nested': deep}) + '\n', encoding='utf-8')
    with pytest.raises(Exception, match='nesting depth'):
        lib.quotation_acknowledgments(proj['id'])

    # Non-regular FIFO refused on draft read (S_ISREG)
    fifo_path = tmp_path / 'draft.txt'
    os.mkfifo(fifo_path)
    with pytest.raises(quotation_check.QuotationCheckError, match='ordinary file'):
        lib.check_quotations(file_path=fifo_path)


def test_scholarly_suffix_bracket_pronoun_and_spaced_ellipsis(tmp_path: Path):
    src_docx = make_source_docx(
        tmp_path / 'books' / 'Pronoun.docx',
        [
            ('Heading1', 'Section One'),
            'They walk quietly beside the stone wall in autumn.',
        ],
    )
    lib = seed(tmp_path, [{'title': 'Autumn Notes', 'author': 'Pat Author', 'paths': [src_docx]}])
    lib.sync(semantic=False)
    draft = 'Notes: “[The travelers] walk[ing] . . . beside the stone wall” (Pat Author, sec. "Section One").\n'
    report = lib.check_quotations(text=draft, fmt='txt')
    assert report['total_quotations'] == 1
    assert report['items'][0]['status'] == 'verified'
    assert set(report['items'][0]['wording_check']['alterations_tolerated']) >= {
        'smart_quotes',
        'ellipses',
        'bracketed_insertions',
    }


def test_agent_policy_bounds_diff_summary_blocks_acks_and_work_record_excerpt(tmp_path: Path, capsys, monkeypatch):
    long_epub = _write_epub(
        tmp_path / 'books' / 'LongPolicy.epub',
        {
            'nav.xhtml': (
                '<nav epub:type="page-list"><ol>'
                '<li><a href="ch1.xhtml#p42">42</a></li>'
                '</ol></nav>'
            ),
            'ch1.xhtml': (
                '<h1>Chapter One</h1>'
                '<p><span id="p42"/>Copper birds gather beside the wide river at dawn while silver lanterns shimmer quietly across the mist and willow branches sway in the breeze.</p>'
            ),
        },
        ['ch1.xhtml'],
        title='Long River Study',
        author='Jane Doe',
    )
    lib = seed(tmp_path, [{'title': 'Long River Study', 'author': 'Jane Doe', 'paths': [long_epub]}])
    lib.sync(semantic=False)
    hit = lib.search('Copper birds gather', engine='exact')['direct'][0]
    work_id = hit['work_id']
    passage_id = hit['id']

    course = lib.create_course(term='Spring 2027', title='Policy Bounds')
    proj = lib.create_project(
        title='Bounded Paper',
        course_id=course['id'],
        ai_policy='Max 100 characters and 1 block per call.',
        ai_policy_restrictions={'max_excerpt_chars': 100, 'max_excerpt_blocks': 1},
    )
    pid = proj['id']

    # 1) Wording drift under 100-char cap: matched_source_text consumes 100 chars, so differences[*].source and diff_summary omit "birds"
    draft_drift = (
        'Quote: "Copper birds gather beside the wide river at dawn while silver lanterns shimmer '
        'quietly across the mist and willow twigs sway in the breeze" (Jane Doe, 42).\n'
    )
    monkeypatch.setattr(
        'sys.argv',
        ['library', '--root', str(tmp_path), 'quotation-check', 'check', '--text', draft_drift, '--project', pid, '--agent-name', 'codex', '--json'],
    )
    assert cli.main() == 0
    out_json = json.loads(capsys.readouterr().out)
    wcheck = out_json['items'][0]['wording_check']
    assert len(wcheck['matched_source_text']) <= 100
    assert wcheck['differences'][0]['source'] == ''
    assert 'branches' not in wcheck['diff_summary']

    # Plain-text CLI agent output must also omit leaked source words
    monkeypatch.setattr(
        'sys.argv',
        ['library', '--root', str(tmp_path), 'quotation-check', 'check', '--text', draft_drift, '--project', pid, '--agent-name', 'codex'],
    )
    assert cli.main() == 0
    out_txt = capsys.readouterr().out
    assert 'branches' not in out_txt

    # 2) Block-only cap (max_excerpt_chars=None, max_excerpt_blocks=1) allows full chars (>100) on 1st item (1 block)
    #    and exhausts block budget so the 2nd item from the same work withholds all source wording.
    proj_blocks = lib.create_project(
        title='Block Only Paper',
        course_id=course['id'],
        ai_policy='Allow at most 1 block per call.',
        ai_policy_restrictions={'max_excerpt_blocks': 1},
    )
    two_item_draft = (
        draft_drift
        + '\n'
        + 'Second quote: "Copper birds gather beside the wide river at dawn while silver lanterns shimmer quietly across the mist and willow twigs sway in the breeze" (Jane Doe, 42).\n'
    )
    monkeypatch.setattr(
        'sys.argv',
        ['library', '--root', str(tmp_path), 'quotation-check', 'check', '--text', two_item_draft, '--project', proj_blocks['id'], '--agent-name', 'codex', '--json'],
    )
    assert cli.main() == 0
    block_out = json.loads(capsys.readouterr().out)
    assert len(block_out['items'][0]['wording_check']['matched_source_text']) > 100
    assert block_out['items'][1]['wording_check']['matched_source_text'] == ''
    assert 'branches' not in block_out['items'][1]['wording_check']['diff_summary']

    # 3) Acknowledgment list shares 100-char budget across items AND applies fallback when source_work_id is absent/unresolvable
    lib.acknowledge_quotation_discrepancy(
        pid,
        quote_text='First acknowledged quotation exceeding seventy characters in length for shared budget test.',
        cited_locator='42',
        issue_status='wording_drift',
        reason='First note.',
        source_work_id=work_id,
        source_passage_id=passage_id,
    )
    lib.acknowledge_quotation_discrepancy(
        pid,
        quote_text='Second acknowledged quotation from the exact same work exceeding seventy characters here.',
        cited_locator='43',
        issue_status='wording_drift',
        reason='Second note.',
        source_work_id=work_id,
        source_passage_id=passage_id,
    )
    lib.acknowledge_quotation_discrepancy(
        pid,
        quote_text='Quote with missing work reference exceeding one hundred characters in total length so truncation is visibly verified.',
        cited_locator='99',
        issue_status='not_in_library',
        reason='Third note.',
        source_work_id=None,
    )
    monkeypatch.setattr(
        'sys.argv',
        ['library', '--root', str(tmp_path), 'quotation-check', 'acknowledgments', '--project', pid, '--agent-name', 'codex', '--json'],
    )
    assert cli.main() == 0
    acks_out = json.loads(capsys.readouterr().out)
    assert acks_out['bounded'] is True
    assert all(a['bounded'] is True for a in acks_out['acknowledgments'])
    same_work_acks = [a for a in acks_out['acknowledgments'] if a.get('source_work_id') == work_id]
    no_work_acks = [a for a in acks_out['acknowledgments'] if not a.get('source_work_id')]
    assert len(same_work_acks) == 2
    assert sum(len(a['quote_excerpt']) for a in same_work_acks) <= 100
    assert len(no_work_acks) == 1
    assert len(no_work_acks[0]['quote_excerpt']) <= 100

    # 4) Agent work-record show resolves details.source_work_id and bounds details.quote_excerpt
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'codex')
    monkeypatch.setenv('LIBRARY_PROJECT', pid)
    monkeypatch.setattr(
        'sys.argv',
        ['library', '--root', str(tmp_path), 'work-record', 'show', pid, '--json'],
    )
    assert cli.main() == 0
    wr_out = json.loads(capsys.readouterr().out)
    assert wr_out['bounded'] is True
    ack_entries = [e for e in wr_out['entries'] if e['entry_type'] == 'quotation_check_acknowledged']
    assert ack_entries
    assert all(len(str(e['details'].get('quote_excerpt') or '')) <= 100 for e in ack_entries)


def test_draft_parsing_attribution_locator_precision_and_work_record_recovery(tmp_path: Path, monkeypatch):
    lib, work_id, passage_id = _setup_paged_epub_library(tmp_path)

    # #5 & #6 & #11: Body quote with immediate parenthetical citation is preserved, does NOT lose to a later footnote,
    # and rejects an author mismatch even when that author is absent from the catalog!
    draft_body = (
        'In the essay, "Copper birds gather beside the wide river at dawn" (Jane Doe, 42). '
        'Another sentence here mentions something unrelated.[^1]\n\n'
        'And another quote: "Copper birds gather beside the wide river at dawn" (Fictitious Person, 42).\n\n'
        '[^1]: Wrong Author, Unrelated Volume (Press, 2024), 99.\n'
    )
    rep = lib.check_quotations(text=draft_body, fmt='txt')
    assert rep['total_quotations'] == 2
    by_idx = {it['index']: it for it in rep['items']}
    assert by_idx[1]['status'] == 'verified'
    assert by_idx[2]['status'] == 'locator_mismatch'
    assert 'Fictitious Person' in by_idx[2]['locator_check']['reason']

    # #15 & #16: Internal punctuation drift caught; bracketed pronoun opcode never swallows unbracketed extra words
    draft_punct_and_pron = (
        'Punct: "Copper birds, gather beside the wide river at dawn" (Jane Doe, 42).\n\n'
        'Extra: "Copper [eagles] soar beside the wide river at dawn" (Jane Doe, 42).\n'
    )
    rep_p = lib.check_quotations(text=draft_punct_and_pron, fmt='txt')
    assert rep_p['items'][0]['wording_check']['exact'] is False
    assert any(d['draft'] == 'birds,' for d in rep_p['items'][0]['wording_check']['differences'])
    assert rep_p['items'][1]['status'] == 'wording_drift'
    assert any('soar' in d.get('draft', '') for d in rep_p['items'][1]['wording_check']['differences'])

    # #17: CLI --locator "42" canonicalizes to page:42 matching draft report's locator_sha256
    assert quotation_check.normalize_locator_key('42') == 'page:42'
    assert quotation_check.compute_locator_sha256('42') == by_idx[1]['locator_sha256']

    # #8: Structured ref & chapter boundary comparisons (no substring false positives)
    assert quotation_check._std_ref_matches('John 3:1', 'John 3:1') is True
    assert quotation_check._std_ref_matches('John 3:1', 'John 3:16') is False
    assert quotation_check._std_ref_matches('1.2.3', '1.2.30') is False
    assert quotation_check._section_locator_matches('1', 'Chapter 1: Dawn') is True
    assert quotation_check._section_locator_matches('1', 'Chapter 10: Dusk') is False

    # #7 & #13: Pending-verification locator candidate never returns verified; single-page cite fails for 42-43 span
    pending_resolved = {
        'type': 'page',
        'value': '42',
        'display': '42',
        'verified': False,
        'status': 'pending_verification',
        'origin': 'pdf_page_labels',
        'origin_label': 'PDF page labels (pending verification)',
        'rung': 'printed_page',
        'ladder_reason': 'Locator rung 1 (printed page, pending verification): PDF page labels.',
        'evidence': 'Unverified printed page evidence.',
        'partial_coverage': True,
        'has_conflict': True,
    }
    monkeypatch.setattr(quotation_check.citations, 'resolve_locator_ladder', lambda *a, **kw: pending_resolved)
    rep_pending = lib.check_quotations(
        text='"Copper birds gather beside the wide river at dawn" (Jane Doe, 42).\n',
        fmt='txt',
    )
    assert rep_pending['items'][0]['status'] == 'locator_mismatch'
    assert rep_pending['items'][0]['locator_check']['pending_verification'] is True
    assert rep_pending['items'][0]['locator_check']['has_conflict'] is True

    # Range coverage check (#13): source spans 42–43, citing 42 fails while citing 42–43 verifies
    range_resolved = {
        'type': 'page',
        'value': '42–43',
        'display': '42–43',
        'verified': True,
        'origin': 'source_page_markers',
        'origin_label': 'Source page markers',
        'rung': 'printed_page',
        'ladder_reason': 'Source page markers 42–43.',
        'evidence': 'Explicit EPUB page labels.',
    }
    monkeypatch.setattr(quotation_check.citations, 'resolve_locator_ladder', lambda *a, **kw: range_resolved)
    rep_partial_cite = lib.check_quotations(
        text='"Copper birds gather beside the wide river at dawn" (Jane Doe, 42).\n',
        fmt='txt',
    )
    assert rep_partial_cite['items'][0]['status'] == 'locator_mismatch'
    rep_full_cite = lib.check_quotations(
        text='"Copper birds gather beside the wide river at dawn" (Jane Doe, pp. 42–43).\n',
        fmt='txt',
    )
    assert rep_full_cite['items'][0]['status'] == 'verified'

    # #18: Truncation / partial-coverage reporting when items > MAX_DRAFT_ITEMS
    monkeypatch.setattr(quotation_check, 'MAX_DRAFT_ITEMS', 1)
    rep_trunc = lib.check_quotations(
        text='"Copper birds gather beside the wide river at dawn" (Jane Doe, 42–43).\n\n"Silver bells mark the quiet morning watch" (Jane Doe, 42–43).\n',
        fmt='txt',
    )
    assert rep_trunc['truncated'] is True
    assert rep_trunc['total_quotations'] == 1
    assert rep_trunc['total_quotations_found'] == 2
    assert 'partial coverage' in quotation_check_cli.format_report_text(rep_trunc).lower()


def test_anthology_credit_note_collision_pagebreak_tiebreak_and_ack_durability(tmp_path: Path, monkeypatch):
    # Anthology EPUB with:
    # - pagebreak block between two spans of a quote (must NOT become wording drift, must keep page 42-43)
    # - two chapters reusing note id "1" (must NOT collide across chapters!)
    # - duplicate wording at p. 42 and p. 90 (tie-breaker picks cited p. 42)
    epub_path = _write_epub(
        tmp_path / 'books' / 'Anthology.epub',
        {
            'nav.xhtml': (
                '<nav epub:type="page-list"><ol>'
                '<li><a href="ch1.xhtml#p42">42</a></li>'
                '<li><a href="ch1.xhtml#p43">43</a></li>'
                '<li><a href="ch2.xhtml#p90">90</a></li>'
                '</ol></nav>'
            ),
            'ch1.xhtml': (
                '<h1>Chapter One</h1>'
                '<p><span id="p42"/>Lanterns warm the winter cabin before dusk.</p>'
                '<p><span id="p43"/>And chimneys lift blue smoke into frost.</p>'
                '<p>Repeated line echoes across quiet valleys.</p>'
                '<p><a id="n1ref" href="ch1.xhtml#fn1">1</a> "<span id="q1">Shadows lengthen across the courtyard stones.</span>"</p>'
                '<aside epub:type="footnote" id="fn1"><p>Quoted from Chapter One Scholar.</p></aside>'
            ),
            'ch2.xhtml': (
                '<h1>Chapter Two</h1>'
                '<p><span id="p90"/>Repeated line echoes across quiet valleys.</p>'
                '<aside epub:type="footnote" id="fn1"><p>Different Chapter Two Note.</p></aside>'
            ),
        },
        ['ch1.xhtml', 'ch2.xhtml'],
        title='Collected Essays',
        author='Volume Editor',
    )
    lib = seed(tmp_path, [{'title': 'Collected Essays', 'author': 'Volume Editor', 'paths': [epub_path]}])
    lib.sync(semantic=False)

    # Curate ch1 passage as ordinary prose contributed by Chapter Author (NOT an embedded quotation!)
    hits = lib.search('Lanterns warm the winter cabin', engine='exact')['direct']
    assert hits
    p_id = hits[0]['id']
    lib.annotate(
        p_id,
        {
            'field': 'text_type',
            'value': 'prose',
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Anthology prose chapter.',
        },
    )
    lib.annotate(
        p_id,
        {
            'field': 'attribution',
            'value': 'Chapter Author',
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Chapter byline.',
        },
    )

    # #9 & #12: Anthology prose segment attributed to Chapter Author is NOT flagged as "quoted in",
    # pagebreak "43" between blocks is skipped in wording alignment while covering 42-43,
    # and Volume Editor CANNOT pass for prose credited to Chapter Author!
    draft_anth = (
        'Span: "Lanterns warm the winter cabin before dusk. And chimneys lift blue smoke into frost." (Chapter Author, pp. 42–43).\n\n'
        'Tie: "Repeated line echoes across quiet valleys." (Volume Editor, 90).\n'
    )
    rep = lib.check_quotations(text=draft_anth, fmt='txt')
    assert rep['items'][0]['status'] == 'verified'
    assert rep['items'][0]['quoted_in'] is None
    assert rep['items'][1]['status'] == 'verified'

    # Citing Volume Editor for the Chapter Author passage must fail as locator_mismatch!
    rep_wrong_editor = lib.check_quotations(
        text='Wrong attr: "Lanterns warm the winter cabin before dusk. And chimneys lift blue smoke into frost." (Volume Editor, pp. 42–43).\n',
        fmt='txt',
    )
    assert rep_wrong_editor['items'][0]['status'] == 'locator_mismatch'
    assert 'Chapter Author' in rep_wrong_editor['items'][0]['locator_check']['reason']

    # #10: Source note collision across ch1.xhtml vs ch2.xhtml resolves strictly by (file_id, member, anchor)
    with lib._db() as db:
        from book_library import block_records
        all_blks = list(block_records.iter_blocks_for_work(db, hits[0]['work_id']))
        blk_ch1 = {
            'id': 'b_q1',
            'file_id': all_blks[0]['file_id'],
            'text': '“Shadows lengthen across the courtyard stones.”',
            'locator': {'member': 'EPUB/ch1.xhtml'},
            'note_refs': [{'id': '1', 'target': {'member': 'EPUB/ch1.xhtml', 'note_id': '1'}}],
        }
        note_ch1 = {
            'id': 'b_fn1',
            'file_id': all_blks[0]['file_id'],
            'kind': 'note',
            'text': 'Quoted from Chapter One Scholar.',
            'locator': {'member': 'EPUB/ch1.xhtml', 'note_id': '1'},
        }
        note_ch2 = {
            'id': 'b_fn2',
            'file_id': all_blks[0]['file_id'],
            'kind': 'note',
            'text': 'Different Chapter Two Note.',
            'locator': {'member': 'EPUB/ch2.xhtml', 'note_id': '1'},
        }
        monkeypatch.setattr(block_records, 'iter_blocks_for_work', lambda _db, _wid: [blk_ch1, note_ch1, note_ch2])
        attr = quotation_check._extract_attribution_name_from_blocks(db, hits[0]['work_id'], [blk_ch1], blk_ch1)
        assert 'Chapter One Scholar' in attr
        assert 'Chapter Two' not in attr

    # #20, #21, #22: Work-record eligibility persisted on ack/revoke + conflicting revoke request_id rejected
    proj_disabled = lib.create_project(title='Disabled WR', work_record_enabled=False)
    ack_off = lib.acknowledge_quotation_discrepancy(
        proj_disabled['id'],
        quote_text='Lanterns warm the winter cabin before dusk.',
        cited_locator='42',
        issue_status='wording_drift',
        reason='Off at record time.',
        request_id='req_wr_off',
    )
    assert ack_off['work_record_entry'] is None
    lib.update_project(proj_disabled['id'], work_record_enabled=True)
    replay_later = lib.acknowledge_quotation_discrepancy(
        proj_disabled['id'],
        quote_text='Lanterns warm the winter cabin before dusk.',
        cited_locator='42',
        issue_status='wording_drift',
        reason='Off at record time.',
        request_id='req_wr_off',
    )
    assert replay_later['work_record_entry'] is None

    # Now create an enabled project, acknowledge, simulate interrupted revoke WR write -> recovery works,
    # and conflicting revoke request_id is rejected!
    proj_on = lib.create_project(title='Enabled WR', work_record_enabled=True)
    ack_on = lib.acknowledge_quotation_discrepancy(
        proj_on['id'],
        quote_text='Lanterns warm the winter cabin before dusk.',
        cited_locator='42',
        issue_status='wording_drift',
        reason='Needs follow-up.',
        request_id='req_wr_on',
    )
    aid = ack_on['acknowledgment']['acknowledgment_id']

    # First append succeeds, simulate failed revoke WR append by appending revoke event directly then calling revoke with same req_id
    rev_id = quotation_check.stable('qcr', proj_on['id'], 'req_rev_1')
    rev_fp = quotation_check._revoke_request_fingerprint(
        actor=quotation_check.Actor.user(),
        project_id=proj_on['id'],
        acknowledgment_id=aid,
        reason='Recover me',
    )
    quotation_check._append_acknowledgment_event_locked(
        lib,
        {
            'event': 'revoke',
            'acknowledgment_id': rev_id,
            'target_acknowledgment_id': aid,
            'project_id': proj_on['id'],
            'reason': 'Recover me',
            'actor': quotation_check.Actor.user().to_dict(),
            'producer': 'reading_room',
            'created_at': quotation_check.now(),
            'request_id': 'req_rev_1',
            'request_fingerprint': rev_fp,
            'work_record_enabled_at_event': True,
            'work_record_generation': 0,
        },
    )
    recovered_rev = lib.revoke_quotation_acknowledgment(
        proj_on['id'],
        aid,
        reason='Recover me',
        request_id='req_rev_1',
    )
    assert recovered_rev['revoked'] is True
    assert recovered_rev['work_record_entry'] is not None
    assert recovered_rev['work_record_entry']['entry_type'] == 'quotation_check_acknowledgment_revoked'

    # Conflicting reuse of req_rev_1 for a different acknowledgment/reason raises ValueError
    with pytest.raises(ValueError, match='request_id'):
        lib.revoke_quotation_acknowledgment(
            proj_on['id'],
            'qca_other_id',
            reason='Different',
            request_id='req_rev_1',
        )

    # #19: Post-append size limit enforcement refuses write that would push store > MAX_ACK_STORE_BYTES
    cur_size = quotation_check.acknowledgments_path(lib).stat().st_size
    monkeypatch.setattr(quotation_check, 'MAX_ACK_STORE_BYTES', cur_size + 50)
    with pytest.raises(quotation_check.PolicyConfigurationError, match='maximum size'):
        lib.acknowledge_quotation_discrepancy(
            proj_on['id'],
            quote_text='Oversize append rejected before mutating store.',
            cited_locator='42',
            issue_status='wording_drift',
            reason='Too big for store.',
        )


def test_pr36_both_limits_diff_nested_acks_and_scoped_anthology_attribution(tmp_path: Path, capsys, monkeypatch):
    # Multi-block anthology EPUB with distinct chapter/section contributors and a work-level editor
    anth_epub = _write_epub(
        tmp_path / 'books' / 'AnthologyScoped.epub',
        {
            'nav.xhtml': (
                '<nav epub:type="page-list"><ol>'
                '<li><a href="ch1.xhtml#p42">42</a></li>'
                '<li><a href="ch1.xhtml#p43">43</a></li>'
                '<li><a href="ch2.xhtml#p70">70</a></li>'
                '</ol></nav>'
            ),
            'ch1.xhtml': (
                '<h1>Essay One</h1>'
                '<p><span id="p42"/>First block discusses winter harbors with calm precision.</p>'
                '<p><span id="p43"/>Second block introduces secretlanterns beyond the frozen pier.</p>'
            ),
            'ch2.xhtml': (
                '<h1>Essay Two</h1>'
                '<p><span id="p70"/>Distinct chapter prose about autumn orchards in Vermont.</p>'
            ),
        },
        ['ch1.xhtml', 'ch2.xhtml'],
        title='Critical Anthology',
        author='Volume Editor',
    )
    lib = seed(tmp_path, [{'title': 'Critical Anthology', 'author': 'Volume Editor', 'paths': [anth_epub]}])
    lib.sync(semantic=False)

    # Mark Volume Editor as role='editor' alongside chapter contributors in catalog, and curate Essay One section as Alice Writer
    hits_ch1 = lib.search('First block discusses winter harbors', engine='exact')['direct']
    hits_ch2 = lib.search('Distinct chapter prose', engine='exact')['direct']
    assert hits_ch1 and hits_ch2
    wid = hits_ch1[0]['work_id']
    sec1_id = hits_ch1[0]['section_id']
    sec2_id = hits_ch2[0]['section_id']

    lib.annotate(
        sec1_id,
        {
            'field': 'bibliography',
            'value': {
                'type': 'chapter',
                'title': 'Essay One',
                'authors': [{'given': 'Alice', 'family': 'Writer'}],
            },
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Chapter One byline.',
        },
    )
    lib.annotate(
        sec2_id,
        {
            'field': 'bibliography',
            'value': {
                'type': 'chapter',
                'title': 'Essay Two',
                'authors': [{'given': 'Bob', 'family': 'Contributor'}],
            },
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Chapter Two byline.',
        },
    )

    # 3) Scoped anthology attribution:
    # - Alice Writer for Essay One -> verified
    # - Volume Editor or Bob Contributor for Essay One -> locator_mismatch!
    rep_alice = lib.check_quotations(
        text='"First block discusses winter harbors with calm precision." (Alice Writer, 42).\n',
        fmt='txt',
    )
    assert rep_alice['items'][0]['status'] == 'verified'
    rep_vol = lib.check_quotations(
        text='"First block discusses winter harbors with calm precision." (Volume Editor, 42).\n',
        fmt='txt',
    )
    assert rep_vol['items'][0]['status'] == 'locator_mismatch'
    rep_bob = lib.check_quotations(
        text='"First block discusses winter harbors with calm precision." (Bob Contributor, 42).\n',
        fmt='txt',
    )
    assert rep_bob['items'][0]['status'] == 'locator_mismatch'

    # 1) & 2) Both max_excerpt_blocks=1 AND max_excerpt_chars=250 active:
    # A 2-block quote with drifted word in block 2 ("secretlanterns" -> "brightbeacons"):
    # block 2 is excluded by block cap, so diff['source'] and diff_summary MUST NOT leak "secretlanterns"!
    # AND nested acknowledgment / expired_acknowledgment quote_excerpt MUST obey shared char & block limits!
    course = lib.create_course(term='Spring 2027', title='Bounds Course')
    proj = lib.create_project(
        title='Combined Limits',
        course_id=course['id'],
        ai_policy='Max 1 block and 250 chars per call.',
        ai_policy_restrictions={'max_excerpt_blocks': 1, 'max_excerpt_chars': 250},
    )
    pid = proj['id']

    # Record an active acknowledgment on exact quote+locator AND an expired prior acknowledgment
    drifted_quote = 'First block discusses winter harbors with calm precision. Second block introduces brightbeacons beyond the frozen pier.'
    lib.acknowledge_quotation_discrepancy(
        pid,
        quote_text=drifted_quote,
        cited_locator='pp. 42–43',
        issue_status='wording_drift',
        reason='Kept for comparison.',
        source_work_id=wid,
        source_passage_id=hits_ch1[0]['id'],
    )
    # Also verify expired_acknowledgment is bounded when quote_excerpt comes from an earlier locator
    lib.acknowledge_quotation_discrepancy(
        pid,
        quote_text='First block discusses winter harbors with calm precision.',
        cited_locator='999',
        issue_status='wording_drift',
        reason='Old locator ack.',
        source_work_id=wid,
        source_passage_id=hits_ch1[0]['id'],
    )

    draft_both = (
        f'1. "{drifted_quote}" (Alice Writer, pp. 42–43).\n\n'
        '2. "First block discusses winter harbors with calm precision." (Alice Writer, 42).\n'
    )
    monkeypatch.setattr(
        'sys.argv',
        ['library', '--root', str(tmp_path), 'quotation-check', 'check', '--text', draft_both, '--project', pid, '--agent-name', 'codex', '--json'],
    )
    assert cli.main() == 0
    out = json.loads(capsys.readouterr().out)
    item0 = out['items'][0]
    w0 = item0['wording_check']
    assert 'secretlanterns' not in w0['matched_source_text']
    assert all('secretlanterns' not in d.get('source', '') for d in w0['differences'])
    assert 'secretlanterns' not in w0['diff_summary']
    # Block cap (1) was exhausted by matched_source_text on item0, so nested acknowledgment quote_excerpt MUST be cleared!
    assert item0['acknowledgment']['quote_excerpt'] == ''
    assert item0['acknowledgment']['bounded'] is True

    # Also verify expired_acknowledgment is bounded when block budget is exhausted by matched_source_text
    draft_expired = '2. "First block discusses winter harbors with calm precision." (Alice Writer, 42).\n'
    # Temporarily attach wording drift on second check by altering one word so status is wording_drift while locator changed
    draft_expired_drift = '2. "First block examines winter harbors with calm precision." (Alice Writer, 42).\n'
    # Acknowledge exact draft_expired_drift text on locator 888, then check on locator 42 -> triggers expired_acknowledgment
    lib.acknowledge_quotation_discrepancy(
        pid,
        quote_text='First block examines winter harbors with calm precision.',
        cited_locator='888',
        issue_status='wording_drift',
        reason='Old expired locator.',
        source_work_id=wid,
        source_passage_id=hits_ch1[0]['id'],
    )
    monkeypatch.setattr(
        'sys.argv',
        ['library', '--root', str(tmp_path), 'quotation-check', 'check', '--text', draft_expired_drift, '--project', pid, '--agent-name', 'codex', '--json'],
    )
    assert cli.main() == 0
    out_exp = json.loads(capsys.readouterr().out)
    exp_item = out_exp['items'][0]
    assert exp_item['expired_acknowledgment'] is not None
    assert exp_item['expired_acknowledgment']['quote_excerpt'] == ''
    assert exp_item['expired_acknowledgment']['bounded'] is True
