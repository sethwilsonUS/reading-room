"""CSL-JSON export and local Zotero Connector integration using synthetic fixtures only."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import zipfile

from fastapi.testclient import TestClient
import httpx
import pytest

from book_library.service import Library
from book_library.storage import append_jsonl, atomic_json, open_sqlite
from book_library.unit_citations import create_selection
from book_library.web import create_app
from book_library.zotero_export import (
    DEFAULT_ZOTERO_URL,
    ZOTERO_API_VERSION,
    check_zotero_local,
    export_csl_json,
    send_to_zotero,
    validate_zotero_url,
)
from test_citations import bib, page, verified_book
import test_extract
from test_scripture_citations import segmented_source
from test_service import docx, seed
from test_unit_citations import install_unit, source_range

ORIGIN = 'http://127.0.0.1:18765'


def synthetic_book(tmp_path, *, title='The Harbor Almanac', author='Jane Doe', metadata=None):
    root = tmp_path / 'books'
    source = docx(
        root / 'Almanac' / 'almanac.docx',
        [
            ('Heading1', 'Water and Civic Belonging'),
            'Copper birds gather beside the harbor wall at dawn.',
            ('Heading1', 'Second Essay'),
            'Lanterns line the breakwater before sunrise.',
        ],
    )
    entry = {'title': title, 'author': author, 'paths': [source]}
    if metadata:
        entry['metadata'] = metadata
    lib = seed(root, [entry])
    hit = lib.search('copper birds', engine='exact')['direct'][0]
    return lib, hit, source


def synthetic_epub(tmp_path):
    root = tmp_path / 'books'
    root.mkdir()
    package = test_extract.ExtractTests()
    package.root = root
    package.epub(
        {
            'chapter.xhtml': (
                '<h1>Water and Civic Belonging</h1>'
                '<span epub:type="pagebreak" id="p42" title="42"/>'
                '<p>Copper birds gather beside the harbor wall.</p>'
                '<span epub:type="pagebreak" id="p43" title="43"/>'
                '<p>The choir gathers near the bridge.</p>'
                '<span epub:type="pagebreak" id="p44" title="44"/>'
            )
        },
        ['chapter.xhtml'],
    )
    lib = Library(root)
    lib.sync(semantic=False)
    hit = lib.search('copper birds', engine='exact')['direct'][0]
    return lib, hit


def test_verified_book_csl_json_and_zotero_item_preserve_all_roles_and_format(tmp_path, monkeypatch):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(
        lib,
        hit,
        title='Collected Studies on Civic Memory',
        short_title='Civic Memory',
        authors=[{'given': 'Elena', 'family': 'North', 'suffix': 'Jr.', 'short': 'North'}],
        editors=[{'given': 'Avery', 'family': 'Editor'}],
        translators=[{'given': 'Tessa', 'family': 'Translator'}],
        publisher='Harbor Academic Press',
        year='2024',
        edition='2nd ed.',
        volume='2',
        volume_title='Public Ritual',
        doi='https://doi.org/10.5555/example.2024.02',
        url='https://example.invalid/books/civic-memory',
        format='EPUB',
    )
    monkeypatch.setattr(zipfile, 'ZipFile', lambda *a, **k: pytest.fail('Export opened original archive'))
    exported = export_csl_json(lib, hit['work_id'])
    assert exported['ready'] is True
    assert exported['needs_review'] is False
    assert exported['verification_state'] == 'verified'
    assert exported['target_scope'] == 'work'
    assert exported['missing_fields'] == []
    assert exported['unverified_fields'] == []
    assert len(exported['items']) == 1

    csl = exported['items'][0]
    assert csl['type'] == 'book'
    assert csl['title'] == 'Collected Studies on Civic Memory'
    assert csl['title-short'] == 'Civic Memory'
    assert csl['author'] == [{'given': 'Elena', 'family': 'North', 'suffix': 'Jr.'}]
    assert csl['editor'] == [{'given': 'Avery', 'family': 'Editor'}]
    assert csl['translator'] == [{'given': 'Tessa', 'family': 'Translator'}]
    assert 'short' not in csl['author'][0]
    assert csl['publisher'] == 'Harbor Academic Press'
    assert csl['issued'] == {'date-parts': [[2024]]}
    assert csl['edition'] == '2nd ed.'
    assert csl['volume'] == '2'
    assert csl['volume-title'] == 'Public Ritual'
    assert csl['DOI'] == '10.5555/example.2024.02'
    assert csl['URL'] == 'https://example.invalid/books/civic-memory'
    assert csl['medium'] == 'EPUB'
    assert 'Reading Room verification: verified' in csl['note']
    assert 'Reading Room format read: EPUB (verified)' in csl['note']
    assert 'Reading Room edition: 2nd ed. (verified)' in csl['note']
    assert '[unverified]' not in json.dumps(csl)
    assert '[provisional]' not in json.dumps(csl)

    zitem = exported['zotero_items'][0]
    assert zitem['itemType'] == 'book'
    assert zitem['title'] == 'Collected Studies on Civic Memory'
    assert zitem['shortTitle'] == 'Civic Memory'
    assert zitem['creators'] == [
        {'firstName': 'Elena, Jr.', 'lastName': 'North', 'creatorType': 'author'},
        {'firstName': 'Avery', 'lastName': 'Editor', 'creatorType': 'editor'},
        {'firstName': 'Tessa', 'lastName': 'Translator', 'creatorType': 'translator'},
    ]
    assert 'DOI: 10.5555/example.2024.02' in zitem['extra']
    assert 'volume-title: Public Ritual' in zitem['extra']
    assert 'medium: EPUB' in zitem['extra']
    assert {'tag': 'reading-room:verified'} in zitem['tags']


def test_verified_anthology_chapter_keeps_chapter_author_distinct_from_volume_editors(tmp_path):
    lib, hit = synthetic_epub(tmp_path)
    verified_book(
        lib,
        hit,
        title='An Edited Anthology of Civic Essays',
        authors=[],
        editors=[{'given': 'Avery', 'family': 'Editor'}, {'given': 'Morgan', 'family': 'Coeditor'}],
        translators=[{'given': 'Tessa', 'family': 'Translator'}],
        publisher='Harbor Academic Press',
        year='2025',
        format='EPUB',
    )
    bib(
        lib,
        hit['section_id'],
        {
            'type': 'chapter',
            'title': 'Water and Civic Belonging',
            'short_title': 'Water and Belonging',
            'authors': [{'given': 'Ruth', 'family': 'Writer'}],
        },
    )

    exported = export_csl_json(lib, hit['section_id'])
    assert exported['ready'] is True
    assert exported['verification_state'] == 'verified'
    csl = exported['items'][0]
    assert csl['type'] == 'chapter'
    assert csl['title'] == 'Water and Civic Belonging'
    assert csl['title-short'] == 'Water and Belonging'
    assert csl['container-title'] == 'An Edited Anthology of Civic Essays'
    assert csl['author'] == [{'given': 'Ruth', 'family': 'Writer'}]
    assert csl['editor'] == [
        {'given': 'Avery', 'family': 'Editor'},
        {'given': 'Morgan', 'family': 'Coeditor'},
    ]
    assert csl['translator'] == [{'given': 'Tessa', 'family': 'Translator'}]
    assert 'container-author' not in csl
    assert csl['page'] == '42–43'

    zitem = exported['zotero_items'][0]
    assert zitem['itemType'] == 'bookSection'
    assert zitem['bookTitle'] == 'An Edited Anthology of Civic Essays'
    assert zitem['pages'] == '42–43'
    assert zitem['creators'] == [
        {'firstName': 'Ruth', 'lastName': 'Writer', 'creatorType': 'author'},
        {'firstName': 'Avery', 'lastName': 'Editor', 'creatorType': 'editor'},
        {'firstName': 'Morgan', 'lastName': 'Coeditor', 'creatorType': 'editor'},
        {'firstName': 'Tessa', 'lastName': 'Translator', 'creatorType': 'translator'},
    ]

    # Explicit section translator override replaces volume translator cleanly; empty override removes it.
    bib(lib, hit['section_id'], {'translators': [{'given': 'Riley', 'family': 'SectionTrans'}]})
    overridden = export_csl_json(lib, hit['section_id'])
    assert overridden['ready'] is True
    assert overridden['items'][0]['translator'] == [{'given': 'Riley', 'family': 'SectionTrans'}]

    bib(lib, hit['section_id'], {'translators': []})
    no_trans = export_csl_json(lib, hit['section_id'])
    assert no_trans['ready'] is True
    assert 'translator' not in no_trans['items'][0]


def test_foreword_in_authored_book_preserves_container_author_and_book_author_role(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(
        lib,
        hit,
        title='Monograph on River Ecology',
        authors=[{'given': 'Primary', 'family': 'Scholar'}],
        publisher='Harbor Academic Press',
        year='2023',
        format='EPUB',
    )
    bib(
        lib,
        hit['section_id'],
        {
            'type': 'chapter',
            'title': 'Foreword to the Second Printing',
            'authors': [{'given': 'Guest', 'family': 'Introducer'}],
        },
    )
    exported = export_csl_json(lib, hit['section_id'])
    assert exported['ready'] is True
    csl = exported['items'][0]
    assert csl['author'] == [{'given': 'Guest', 'family': 'Introducer'}]
    assert csl['container-author'] == [{'given': 'Primary', 'family': 'Scholar'}]
    zitem = exported['zotero_items'][0]
    assert zitem['creators'] == [
        {'firstName': 'Guest', 'lastName': 'Introducer', 'creatorType': 'author'},
        {'firstName': 'Primary', 'lastName': 'Scholar', 'creatorType': 'bookAuthor'},
    ]

    # When chapter author matches monograph author, omit redundant container-author.
    bib(lib, hit['section_id'], {'authors': [{'given': 'Primary', 'family': 'Scholar'}]})
    same = export_csl_json(lib, hit['section_id'])
    assert same['ready'] is True
    assert same['items'][0]['author'] == [{'given': 'Primary', 'family': 'Scholar'}]
    assert 'container-author' not in same['items'][0]


def test_poem_entry_and_eastern_literal_name_order_preserved(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(
        lib,
        hit,
        title='Reference Companion to World Verse',
        authors=[],
        editors=[{'given': 'Avery', 'family': 'Editor'}],
        publisher='Harbor Press',
        year='2020–2024',
        format='EPUB',
    )
    bib(
        lib,
        hit['section_id'],
        {
            'type': 'poem',
            'title': 'Harbor Song',
            'authors': [{'literal': 'Lin Mei', 'short': 'Lin'}],
        },
    )
    poem = export_csl_json(lib, hit['section_id'])
    assert poem['ready'] is True
    csl = poem['items'][0]
    assert csl['type'] == 'chapter'
    assert csl['genre'] == 'poem'
    assert csl['author'] == [{'literal': 'Lin Mei'}]
    assert csl['issued'] == {'date-parts': [[2020], [2024]]}
    assert poem['zotero_items'][0]['creators'][0] == {
        'lastName': 'Lin Mei',
        'fieldMode': 1,
        'creatorType': 'author',
    }
    assert poem['zotero_items'][0]['date'] == '2020–2024'

    bib(lib, hit['section_id'], {'type': 'entry', 'title': 'Harbor Liturgy'})
    entry = export_csl_json(lib, hit['section_id'])
    assert entry['ready'] is True
    assert entry['items'][0]['type'] == 'entry-encyclopedia'
    assert entry['zotero_items'][0]['itemType'] == 'encyclopediaArticle'
    assert entry['zotero_items'][0]['encyclopediaTitle'] == 'Reference Companion to World Verse'


def test_unstructured_section_in_edited_anthology_never_attributes_chapter_to_editors(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path, title='Anthology of Essays', author='Volume Editor')
    verified_book(
        lib,
        hit,
        title='Anthology of Essays',
        authors=[],
        editors=[{'given': 'Volume', 'family': 'Editor'}],
        publisher='Harbor Press',
        year='2022',
        format='Microsoft Word document',
    )
    exported = export_csl_json(lib, hit['section_id'])
    assert exported['needs_review'] is True
    assert 'section.authorship' in exported['review_fields']
    csl = exported['items'][0]
    assert csl['type'] == 'book'
    assert 'author' not in csl
    assert csl['editor'] == [{'given': 'Volume', 'family': 'Editor'}]
    assert 'containing_work' in csl['note']
    assert 'Do not attribute the section to the volume editors.' in csl['note']


def test_unverified_provisional_disputed_and_catalog_fields_are_marked_not_exported_as_fact(tmp_path):
    lib, hit, _ = synthetic_book(
        tmp_path,
        title='Unchecked Catalog Volume',
        author='Catalog Name',
        metadata={'isbn': '978-0-00-000001-0', 'publisher': 'Catalog Press', 'publication_year': '2019'},
    )
    # Mix verified, provisional, disputed, and catalog-candidate fields.
    bib(lib, hit['work_id'], {'title': 'Checked Title'}, status='confirmed', origin='user')
    bib(
        lib,
        hit['work_id'],
        {
            'publisher': 'Draft Press',
            'authors': [{'given': 'Provisional', 'family': 'Writer'}],
            'doi': '10.5555/provisional.1',
            'url': 'https://example.invalid/provisional',
        },
        status='provisional',
        origin='codex',
    )
    bib(lib, hit['work_id'], {'edition': '3rd ed.'}, status='disputed', origin='codex')

    exported = export_csl_json(lib, hit['work_id'], locator={'type': 'page', 'value': '19', 'verified': False})
    assert exported['ready'] is False
    assert exported['needs_review'] is True
    assert exported['verification_state'] == 'disputed'
    csl = exported['items'][0]

    # Verified field stays clean.
    assert csl['title'] == 'Checked Title'
    # Provisional, disputed, and catalog-candidate fields are explicitly marked.
    assert csl['publisher'] == 'Draft Press [provisional]'
    assert csl['author'] == [{'literal': 'Provisional Writer [provisional]'}]
    assert csl['edition'] == '3rd ed. [disputed]'
    assert csl['issued'] == {'literal': '2019 [unverified]'}
    # Unverified DOI, URL, catalog ISBN, and unverified page locator are withheld from structured slots.
    assert 'DOI' not in csl
    assert 'URL' not in csl
    assert 'ISBN' not in csl
    assert 'page' not in csl
    assert 'Reading Room verification: needs review (disputed)' in csl['note']
    assert 'Reading Room catalog ISBN (unverified): 978-0-00-000001-0' in csl['note']
    assert 'Reading Room unverified DOI (provisional): 10.5555/provisional.1' in csl['note']
    assert 'Reading Room unverified URL (provisional): https://example.invalid/provisional' in csl['note']
    assert 'Reading Room unverified page locator: 19' in csl['note']

    zitem = exported['zotero_items'][0]
    tags = {t['tag'] for t in zitem['tags']}
    assert {'reading-room', 'reading-room:needs-review', 'reading-room:provisional', 'reading-room:disputed', 'reading-room:unverified'} <= tags
    assert 'reading-room:verified' not in tags


def test_source_byline_literal_author_preserves_name_order_review_flag(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(lib, hit, authors=[], editors=[{'given': 'Volume', 'family': 'Editor'}])
    event = {
        'origin': 'source_byline',
        'status': 'confirmed',
        'evidence': 'Closing byline matches the contributor list.',
        'value': {'type': 'chapter', 'title': 'Water and Civic Belonging', 'authors': [{'literal': 'Ronald J. Allen'}]},
    }
    from book_library.exact_index import work_shard_path
    with open_sqlite(work_shard_path(lib, hit['work_id'])) as db:
        data = json.loads(db.execute('SELECT data FROM sections WHERE id=?', (hit['section_id'],)).fetchone()[0])
        data['source_bibliography'] = event
        db.execute('UPDATE sections SET data=? WHERE id=?', (json.dumps(data), hit['section_id']))
        db.commit()
    exported = export_csl_json(lib, hit['section_id'])
    assert exported['needs_review'] is True
    assert 'section.name_order' in exported['review_fields']
    assert exported['items'][0]['author'] == [{'literal': 'Ronald J. Allen'}]
    assert 'section.name_order' in exported['items'][0]['note']


def test_edition_discrepancy_and_missing_fields_stay_visible(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    cat = lib._catalog()
    cat['works'][hit['work_id']]['metadata']['edition_note'] = '2026 preface with older copyright date.'
    atomic_json(lib.state / 'catalog.json', cat)
    exported = export_csl_json(lib, hit['work_id'])
    assert exported['needs_review'] is True
    assert 'publisher' in exported['missing_fields']
    assert 'year' in exported['missing_fields']
    assert 'edition_context' in exported['review_fields']
    csl = exported['items'][0]
    assert 'publisher' not in csl
    assert 'issued' not in csl
    assert 'Reading Room missing fields: publisher, year' in csl['note']
    assert '2026 preface with older copyright date.' in csl['note']


def test_unit_selection_and_mixed_scripture_commentary_export_separate_records(tmp_path):
    lib, hit, segments = segmented_source(tmp_path)
    unit_id, blocks = install_unit(lib, hit['work_id'], [hit['section_id']])
    saved = create_selection(lib, unit_id, [source_range(blocks[1], 8), source_range(blocks[2], end=25)])

    exported = export_csl_json(lib, saved['id'])
    assert exported['target_scope'] == 'selection'
    assert len(exported['items']) == 2
    assert any('separately credited components' in w for w in exported['warnings'])
    scripture_item, commentary_item = exported['items']
    assert 'author' not in scripture_item
    assert 'Scripture' in scripture_item['note']
    assert commentary_item['author'] == [{'given': 'Aaron M.', 'family': 'Gale'}]

    # Single passage segment exports only that component cleanly.
    seg_id = segments[1]['first_block_id']
    single = export_csl_json(lib, hit['id'], scope='passage', segment_id=seg_id)
    assert single['target_scope'] == 'segment'
    assert len(single['items']) == 1
    assert single['items'][0]['author'] == [{'given': 'Aaron M.', 'family': 'Gale'}]

    # Mixed passage without segment_id exports both components separately, never merging credits.
    mixed_passage = export_csl_json(lib, hit['id'], scope='passage')
    assert len(mixed_passage['items']) == 2
    assert 'author' not in mixed_passage['items'][0]
    assert mixed_passage['items'][1]['author'] == [{'given': 'Aaron M.', 'family': 'Gale'}]

    # Unit export also separates credited components rather than collapsing to root section.
    unit_export = export_csl_json(lib, unit_id)
    assert unit_export['target_scope'] == 'unit'
    assert len(unit_export['items']) == 2
    assert 'author' not in unit_export['items'][0]
    assert unit_export['items'][1]['author'] == [{'given': 'Aaron M.', 'family': 'Gale'}]
    with pytest.raises(ValueError, match='separately credited'):
        export_csl_json(lib, unit_id, locator=page('10'))


def test_verified_anonymous_book_is_ready_without_invented_author(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path, title='Cloud of Anonymous Witness', author='')
    verified_book(lib, hit, title='Cloud of Anonymous Witness', authors=[])
    exported = export_csl_json(lib, hit['work_id'])
    assert exported['ready'] is True
    assert 'author' not in exported['items'][0]
    assert exported['missing_fields'] == []


def test_changed_source_file_blocks_passage_export(tmp_path):
    lib, hit, source = synthetic_book(tmp_path)
    verified_book(lib, hit)
    docx(source, [('Heading1', 'Changed'), 'Completely replaced text.'])
    with pytest.raises(ValueError, match='changed or disappeared'):
        export_csl_json(lib, hit['id'])


def test_provisional_scripture_annotation_cannot_promote_embedded_locator(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(lib, hit)
    bib(
        lib,
        hit['section_id'],
        {
            'type': 'scripture',
            'scripture_scope': 'text_only',
            'bible_translation': 'New Revised Standard Version Updated Edition',
            'locator': {'type': 'verse', 'value': 'Matthew 5:1–12', 'verified': True, 'evidence': 'Fixture verse marker.'},
        },
        status='provisional',
        origin='codex',
    )
    exported = export_csl_json(lib, hit['section_id'])
    assert exported['ready'] is False
    assert exported['needs_review'] is True
    assert 'locator' in exported['review_fields']
    assert '[unverified]' in exported['items'][0]['title']
    assert '[provisional]' in exported['items'][0]['title']


def test_multi_section_selection_exports_distinct_csl_item_ids(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(lib, hit, authors=[], editors=[{'given': 'Avery', 'family': 'Editor'}])
    second_hit = lib.search('Lanterns', engine='exact')['direct'][0]
    bib(
        lib,
        hit['section_id'],
        {'type': 'chapter', 'title': 'Water and Civic Belonging', 'authors': [{'given': 'Ruth', 'family': 'Writer'}]},
    )
    bib(
        lib,
        second_hit['section_id'],
        {'type': 'chapter', 'title': 'Second Essay', 'authors': [{'given': 'Sam', 'family': 'Essayist'}]},
    )
    unit_id, blocks = install_unit(lib, hit['work_id'], [hit['section_id'], second_hit['section_id']])
    first_body = next(b for b in blocks if 'Copper birds' in b['text'])
    second_body = next(b for b in blocks if 'Lanterns' in b['text'])
    first_idx = blocks.index(first_body)
    second_idx = blocks.index(second_body)
    ranges = [source_range(b) for b in blocks[first_idx : second_idx + 1]]
    saved = create_selection(lib, unit_id, ranges)
    exported = export_csl_json(lib, saved['id'])
    assert len(exported['items']) == 2
    ids = [item['id'] for item in exported['items']]
    assert len(set(ids)) == 2
    assert exported['items'][0]['author'] == [{'given': 'Ruth', 'family': 'Writer'}]
    assert exported['items'][1]['author'] == [{'given': 'Sam', 'family': 'Essayist'}]


def test_provisional_chapter_locator_demoted_across_scopes_and_caller_override_preserved(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(lib, hit, authors=[], editors=[{'given': 'Avery', 'family': 'Editor'}])
    bib(
        lib,
        hit['section_id'],
        {
            'type': 'chapter',
            'title': 'Water and Civic Belonging',
            'authors': [{'given': 'Ruth', 'family': 'Writer'}],
            'locator': {'type': 'page', 'value': '101–120', 'verified': True, 'evidence': 'Draft page range.'},
        },
        status='provisional',
        origin='codex',
    )
    unit_id, blocks = install_unit(lib, hit['work_id'], [hit['section_id']])
    saved = create_selection(lib, unit_id, [source_range(blocks[1], 0, 12)])

    for target_id in (hit['section_id'], hit['id'], unit_id, saved['id']):
        exported = export_csl_json(lib, target_id)
        assert exported['ready'] is False
        assert 'page' not in exported['items'][0]
        assert 'pages' not in exported['zotero_items'][0]
        assert 'locator' not in exported['verified_fields']
        assert 'locator' in exported['review_fields']
        assert any(u['field'] == 'locator' and u['status'] == 'provisional' for u in exported['unverified_fields'])
        assert 'Reading Room unverified page locator (provisional): 101–120' in exported['items'][0]['note']

    # An explicit caller-supplied verified locator on a passage is NOT demoted (goes to note),
    # while chapter-level verified section locators populate CSL page / Zotero pages.
    explicit = export_csl_json(
        lib,
        hit['id'],
        locator={'type': 'page', 'value': '101–120', 'verified': True, 'evidence': 'Verified directly by reader.'},
    )
    assert 'page' not in explicit['items'][0]
    assert 'pages' not in explicit['zotero_items'][0]
    assert 'Reading Room cited page: 101–120 (verified)' in explicit['items'][0]['note']
    assert 'locator' in explicit['verified_fields']

    bib(
        lib,
        hit['section_id'],
        {
            'type': 'chapter',
            'title': 'Water and Civic Belonging',
            'authors': [{'given': 'Ruth', 'family': 'Writer'}],
            'locator': {'type': 'page', 'value': '101–120', 'verified': True, 'evidence': 'Verified chapter span.'},
        },
        status='confirmed',
        origin='user',
    )
    chapter_verified = export_csl_json(lib, hit['section_id'])
    assert chapter_verified['items'][0]['page'] == '101–120'
    assert chapter_verified['zotero_items'][0]['pages'] == '101–120'


def test_passage_attribution_override_and_segment_conflict_preserved_on_export(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(lib, hit, authors=[{'given': 'Main', 'family': 'Author'}])
    lib.annotate(
        hit['id'],
        {
            'field': 'attribution',
            'value': 'Contributor unverified — embedded letter by Guest',
            'status': 'confirmed',
            'origin': 'user',
            'evidence': 'Passage contains an embedded letter attributed to another writer.',
        },
    )
    exported = export_csl_json(lib, hit['id'], locator=page('42'))
    assert exported['ready'] is False
    assert exported['needs_review'] is True
    assert 'section.authorship' in exported['review_fields']
    assert 'containing_work' in exported['items'][0]['note']
    assert any('Passage contributor requires verification' in w for w in exported['warnings'])

    # Sibling: segment_conflict warning is retained for both passage and selection exports.
    seg_lib, seg_hit, _ = segmented_source(tmp_path / 'seg')
    unit_id, blocks = install_unit(seg_lib, seg_hit['work_id'], [seg_hit['section_id']])
    seg_lib.annotate(
        seg_hit['id'],
        {
            'field': 'attribution',
            'value': 'User checked credit',
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'User reviewed this passage.',
        },
    )
    saved = create_selection(seg_lib, unit_id, [source_range(blocks[1], 0, 10)])
    for target_id in (seg_hit['id'], saved['id']):
        res = export_csl_json(seg_lib, target_id, locator=page('15'))
        assert res['ready'] is False
        assert 'component.user_correction' in res['review_fields']
        assert any('Automatic component credits are withheld' in w for w in res['warnings'])


def test_newline_injection_and_filename_sanitization_are_neutralized(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(
        lib,
        hit,
        title='../../Evil "Quote"\r\n<script>alert(1)</script>',
        publisher='Press\nDOI: 10.9999/spoofed',
        year='2024',
        format='EPUB',
    )
    exported = export_csl_json(lib, hit['work_id'])
    assert exported['filename'].endswith('.csl.json')
    assert all(ch in 'abcdefghijklmnopqrstuvwxyz0123456789.-' for ch in exported['filename'])
    assert '..' not in exported['filename']
    extra = exported['zotero_items'][0]['extra']
    assert not any(line.startswith('DOI: 10.9999/spoofed') for line in extra.splitlines())


@pytest.mark.parametrize(
    'bad_url',
    [
        '',
        'https://127.0.0.1:23119',
        'http://example.com:23119',
        'http://192.168.1.5:23119',
        'http://127.0.0.1.evil.test:23119',
        'http://user:pass@127.0.0.1:23119',
        'http://127.0.0.1:23119/connector/saveItems',
        'http://127.0.0.1:23119?next=evil',
        'http://127.0.0.1:99999',
        'http://127.0.0.1:23119 ',
    ],
)
def test_validate_zotero_url_rejects_non_loopback_and_malformed_urls(bad_url):
    with pytest.raises(ValueError):
        validate_zotero_url(bad_url)


def test_validate_zotero_url_accepts_loopback_addresses():
    assert validate_zotero_url(None) == DEFAULT_ZOTERO_URL
    assert validate_zotero_url('http://127.0.0.1:23119/') == 'http://127.0.0.1:23119'
    assert validate_zotero_url('http://localhost:23119') == 'http://localhost:23119'
    assert validate_zotero_url('http://[::1]:23119') == 'http://[::1]:23119'


def test_send_to_zotero_mock_transport_success_and_graceful_failures(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(lib, hit)
    seen: list[tuple[str, str, dict, dict | None]] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8')) if request.content else None
        seen.append((request.method, request.url.path, dict(request.headers), body))
        if request.url.path == '/connector/ping':
            return httpx.Response(200, text='Zotero is running', headers={'X-Zotero-Version': '7.0.15'})
        if request.url.path == '/connector/saveItems':
            return httpx.Response(201)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as client:
        status = check_zotero_local(DEFAULT_ZOTERO_URL, client=client)
        assert status['running'] is True
        assert status['version'] == '7.0.15'

        result = send_to_zotero(lib, hit['work_id'], client=client)
        assert result['sent'] is True
        assert result['zotero_running'] is True
        assert result['status'] == 'sent'
        assert result['items_sent'] == 1
        assert 'verified record' in result['message']
        save_call = [call for call in seen if call[1] == '/connector/saveItems'][-1]
        assert save_call[0] == 'POST'
        assert save_call[2]['x-zotero-connector-api-version'] == ZOTERO_API_VERSION
        assert save_call[3]['sessionID'].startswith('reading-room-')
        assert save_call[3]['items'][0]['itemType'] == 'book'

    # Connection refused -> graceful message without traceback.
    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('Connection refused', request=request)

    with httpx.Client(transport=httpx.MockTransport(refused)) as client:
        down = send_to_zotero(lib, hit['work_id'], client=client)
        assert down['sent'] is False
        assert down['zotero_running'] is False
        assert down['status'] == 'zotero_unavailable'
        assert 'does not appear to be running' in down['message']
        assert 'CSL-JSON' in down['message']

    # Non-Zotero service on loopback port -> graceful message.
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text='Hello World'))) as client:
        wrong = check_zotero_local(DEFAULT_ZOTERO_URL, client=client)
        assert wrong['running'] is False
        assert wrong['status'] == 'unexpected_response'

    # Zotero 500 rejection -> graceful message preserving export.
    def reject_save(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/connector/ping':
            return httpx.Response(200, text='Zotero is running')
        return httpx.Response(500, text='Library locked')

    with httpx.Client(transport=httpx.MockTransport(reject_save)) as client:
        rejected = send_to_zotero(lib, hit['work_id'], client=client)
        assert rejected['sent'] is False
        assert rejected['zotero_running'] is True
        assert rejected['status'] == 'zotero_rejected'
        assert 'HTTP 500' in rejected['message']
        assert rejected['export']['items']


def test_real_loopback_http_server_round_trip(tmp_path):
    """Exercise full httpx -> loopback TCP stack against an ephemeral local fake Zotero."""
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(
        lib,
        hit,
        authors=[],
        editors=[{'given': 'Avery', 'family': 'Editor'}],
        translators=[{'given': 'Tessa', 'family': 'Translator'}],
    )
    bib(
        lib,
        hit['section_id'],
        {'type': 'chapter', 'title': 'Water and Civic Belonging', 'authors': [{'given': 'Ruth', 'family': 'Writer'}]},
    )
    received: list[dict] = []

    class FakeZotero(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/connector/ping':
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain')
                self.send_header('X-Zotero-Version', '7.0.test')
                self.end_headers()
                self.wfile.write(b'Zotero is running')
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            if self.path == '/connector/saveItems':
                length = int(self.headers.get('Content-Length', '0'))
                payload = json.loads(self.rfile.read(length).decode('utf-8'))
                received.append({'headers': dict(self.headers), 'payload': payload})
                self.send_response(201)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), FakeZotero)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        zotero_url = f'http://127.0.0.1:{port}'
        sent = send_to_zotero(lib, hit['section_id'], zotero_url=zotero_url)
        assert sent['sent'] is True
        assert sent['items_sent'] == 1
        assert len(received) == 1
        item = received[0]['payload']['items'][0]
        assert item['itemType'] == 'bookSection'
        assert item['title'] == 'Water and Civic Belonging'
        assert item['creators'] == [
            {'firstName': 'Ruth', 'lastName': 'Writer', 'creatorType': 'author'},
            {'firstName': 'Avery', 'lastName': 'Editor', 'creatorType': 'editor'},
            {'firstName': 'Tessa', 'lastName': 'Translator', 'creatorType': 'translator'},
        ]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    # After server stops, the same address returns a graceful unavailable message.
    after_stop = send_to_zotero(lib, hit['section_id'], zotero_url=f'http://127.0.0.1:{port}')
    assert after_stop['sent'] is False
    assert after_stop['zotero_running'] is False
    assert after_stop['status'] == 'zotero_unavailable'


def test_cli_zotero_export_output_status_and_send(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(lib, hit)
    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')}
    base = [sys.executable, '-m', 'book_library.cli', '--root', str(lib.root), 'zotero']

    # Default export emits pure top-level CSL-JSON array to stdout.
    raw = subprocess.run([*base, 'export', hit['work_id']], capture_output=True, text=True, env=env, timeout=20)
    assert raw.returncode == 0, raw.stderr
    items = json.loads(raw.stdout)
    assert isinstance(items, list) and len(items) == 1
    assert items[0]['type'] == 'book'

    # --output writes pure CSL-JSON array to disk.
    out_file = tmp_path / 'out' / 'record.csl.json'
    written = subprocess.run(
        [*base, 'export', hit['work_id'], '--output', str(out_file), '--json'],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert written.returncode == 0, written.stderr
    envelope = json.loads(written.stdout)
    assert envelope['ready'] is True
    assert json.loads(out_file.read_text(encoding='utf-8')) == items

    # External Zotero URL is rejected cleanly.
    bad = subprocess.run(
        [*base, 'status', '--zotero-url', 'http://example.invalid:23119', '--json'],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert bad.returncode == 1
    assert 'loopback' in json.loads(bad.stderr)['error'].lower()

    # Sending to an unused loopback port returns a graceful message and exit code 1.
    server = HTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler)
    unused_port = server.server_address[1]
    server.server_close()
    down = subprocess.run(
        [*base, 'send', hit['work_id'], '--zotero-url', f'http://127.0.0.1:{unused_port}', '--json'],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert down.returncode == 1
    payload = json.loads(down.stdout)
    assert payload['sent'] is False
    assert payload['status'] == 'zotero_unavailable'


def test_web_api_zotero_routes_enforce_csrf_and_never_accept_client_url(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(lib, hit)

    # Point library._zotero_url at a closed loopback port so test is deterministic and offline.
    probe = HTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler)
    closed_port = probe.server_address[1]
    probe.server_close()
    lib._zotero_url = f'http://127.0.0.1:{closed_port}'

    with TestClient(create_app(lib, enable_intake_worker=False), base_url=ORIGIN) as client:
        # GET /api/zotero/export/{id} returns full envelope; format=csl returns raw CSL-JSON array attachment.
        env_resp = client.get(f"/api/zotero/export/{hit['work_id']}")
        assert env_resp.status_code == 200
        assert env_resp.json()['ready'] is True

        csl_resp = client.get(f"/api/zotero/export/{hit['work_id']}", params={'format': 'csl'})
        assert csl_resp.status_code == 200
        assert 'attachment;' in csl_resp.headers['content-disposition']
        assert csl_resp.headers['content-disposition'].endswith('.csl.json"')
        assert isinstance(csl_resp.json(), list) and csl_resp.json()[0]['type'] == 'book'

        # Passage citation /cite/{id}/export?format=csl also returns pure CSL-JSON array.
        cite_csl = client.get(f"/cite/{hit['id']}/export", params={'format': 'csl'})
        assert cite_csl.status_code == 200
        assert isinstance(cite_csl.json(), list)

        # POST routes require CSRF and same-origin.
        assert client.post(
            f"/api/zotero/send/{hit['work_id']}",
            json={'fields': {'scope': 'work'}},
            headers={'Origin': ORIGIN},
        ).status_code == 403
        csrf = client.get('/api/ui/bootstrap').json()['csrf']
        assert client.post(
            f"/api/zotero/send/{hit['work_id']}",
            json={'fields': {'scope': 'work'}},
            headers={'Origin': 'https://example.invalid', 'X-CSRF-Token': csrf},
        ).status_code == 403

        # Valid POST export downloads pure CSL-JSON array preserving verified locator.
        dl = client.post(
            f"/api/zotero/export/{hit['id']}",
            json={
                'fields': {
                    'scope': 'passage',
                    'locator_type': 'page',
                    'locator_value': '42–43',
                    'locator_verified': 'yes',
                    'locator_evidence': 'Printed page numbers in fixture.',
                }
            },
            headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf},
        )
        assert dl.status_code == 200
        assert 'Reading Room cited page: 42–43 (verified)' in dl.json()[0]['note']

        # Valid POST send ignores any client-supplied zotero_url (SSRF protection) and uses loopback config.
        sent = client.post(
            f"/api/zotero/send/{hit['work_id']}",
            json={'fields': {'scope': 'work', 'zotero_url': 'http://evil.invalid:9999'}},
            headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf},
        )
        assert sent.status_code == 200
        body = sent.json()
        assert body['sent'] is False
        assert body['status'] == 'zotero_unavailable'
        assert body['endpoint'] == f'http://127.0.0.1:{closed_port}'
        assert not (lib.state / 'costs.jsonl').exists()


def test_scanned_pdf_low_confidence_ocr_and_pdf_page_evidence_stay_unverified_in_zotero(tmp_path):
    from test_pdf_ocr import (
        FakeLocalOcrBackend,
        OcrObservation,
        _drain_intake,
        make_synthetic_scanned_pdf,
    )

    root = tmp_path / 'books'
    scan_pdf = make_synthetic_scanned_pdf(
        root / 'Cedar Scan' / 'CedarScan.pdf',
        pages=[{'blank_image': True}, {'blank_image': True}],
    )
    fake_backend = FakeLocalOcrBackend(
        {
            1: [
                OcrObservation('Chapter One: Cedar Lanterns', 0.96, 0.12, 0.87, 0.56, 0.028),
                OcrObservation('Quiet lanterns illuminate the orchard bridge beside the creek.', 0.95, 0.12, 0.81, 0.68, 0.016),
                OcrObservation('41', 0.94, 0.48, 0.05, 0.03, 0.015),
            ],
            2: [
                OcrObservation('Faded archival marginalia notes timber bracing.', 0.41, 0.12, 0.818, 0.60, 0.016),
                OcrObservation('42', 0.92, 0.48, 0.05, 0.03, 0.015),
            ],
        },
        duration_ms=120,
    )
    lib = Library(root, ocr_backend=fake_backend)
    lib.intake(
        scan_pdf.parent,
        context={'provider': 'local', 'metadata': {'title': 'Cedar Lanterns'}},
        ai_permission='local-only',
        ai_permission_reason='Synthetic scan kept local.',
        local_only=True,
    )
    _drain_intake(lib)
    hit = lib.search('orchard bridge', engine='exact')['direct'][0]
    verified_book(
        lib,
        hit,
        title='Cedar Lanterns',
        authors=[{'given': 'Clara', 'family': 'Archivist'}],
        publisher='Harbor Press',
        year='2024',
        format='PDF',
    )
    bib(
        lib,
        hit['section_id'],
        {
            'type': 'chapter',
            'title': 'Chapter One: Cedar Lanterns',
            'authors': [{'given': 'Clara', 'family': 'Archivist'}],
        },
    )

    for target_id in (hit['id'], hit['section_id']):
        exported = export_csl_json(lib, target_id)
        assert exported['ready'] is False
        assert exported['needs_review'] is True
        assert 'ocr.low_confidence' in exported['review_fields']
        assert 'locator' in exported['review_fields']
        assert 'page' not in exported['items'][0]
        assert 'pages' not in exported['zotero_items'][0]
        assert 'Reading Room unverified page locator: 41–42' in exported['items'][0]['note']
        assert any('low-confidence OCR' in w for w in exported['warnings'])
        tags = {t['tag'] for t in exported['zotero_items'][0]['tags']}
        assert 'reading-room:needs-review' in tags
        assert 'reading-room:verified' not in tags


def test_personal_bookshare_urls_and_null_config_are_handled_safely(tmp_path):
    from book_library.zotero_export import zotero_base_url

    lib, hit, _ = synthetic_book(
        tmp_path,
        metadata={
            'bookshare_id': '1234567',
            'source_url': 'https://www.bookshare.org/browse/book/1234567',
        },
    )
    (lib.state / 'config.json').write_text('null\n', encoding='utf-8')
    assert zotero_base_url(lib) == DEFAULT_ZOTERO_URL
    (lib.state / 'config.json').unlink()

    verified_book(
        lib,
        hit,
        format='Bookshare Word edition',
    )
    with pytest.raises(ValueError, match='Bookshare'):
        lib.annotate(
            hit['work_id'],
            {
                'field': 'bibliography',
                'value': {'url': 'https://read.bookshare.org/?bookshareId=1234567&href=ch01.xhtml'},
                'origin': 'user',
                'status': 'confirmed',
                'evidence': 'Must reject saving Bookshare URL into bibliography.url.',
            },
        )
    # Historical annotation containing a legacy Bookshare URL still exports safely while omitting URL.
    append_jsonl(
        lib.state / 'curation.jsonl',
        {
            'id': 'edit_legacy_zotero_bs_url',
            'target_id': hit['work_id'],
            'field': 'bibliography',
            'value': {'url': 'https://read.bookshare.org/?bookshareId=1234567&href=ch01.xhtml'},
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Historical legacy bibliography record fixture.',
        },
    )
    exported = export_csl_json(lib, hit['work_id'])
    csl = exported['items'][0]
    assert 'URL' not in csl
    assert 'url' not in exported['zotero_items'][0]
    assert 'read.bookshare.org' not in json.dumps(csl)
    assert 'read.bookshare.org' not in json.dumps(exported['zotero_items'][0])
    assert any('Personal Bookshare Web Reader URLs are omitted' in w for w in exported['warnings'])


def test_cli_zotero_no_clobber_max_json_depth_agent_policy_and_work_record(tmp_path):
    from book_library.ai_policy import MAX_JSON_DEPTH

    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(lib, hit)
    long_evidence = 'Synthetic archival title-page evidence ' + ('word ' * 180)
    lib.annotate(
        hit['work_id'],
        {
            'field': 'bibliography',
            'value': {'edition': '2nd ed.'},
            'status': 'provisional',
            'origin': 'codex',
            'evidence': long_evidence,
        },
    )

    lib.set_ai_permission(
        hit['work_id'],
        'local_only',
        reason='Synthetic license keeps source excerpts local.',
        origin='institutional_license',
    )
    course = lib.create_course(title='Research Seminar', term='Spring 2027')
    project = lib.create_project(title='Zotero Export Paper', course_id=course['id'])
    lib.set_project_work_record(project['id'], enabled=True)

    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')}
    base = [sys.executable, '-m', 'book_library.cli', '--root', str(lib.root), 'zotero']

    # 1. --output refuses to overwrite an existing file (preserves original content).
    existing = tmp_path / 'existing.csl.json'
    existing.write_text('original-protected-content\n', encoding='utf-8')
    clobber = subprocess.run(
        [*base, 'export', hit['work_id'], '--output', str(existing), '--json'],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert clobber.returncode == 1
    assert 'already exists' in json.loads(clobber.stderr)['error'].lower()
    assert existing.read_text(encoding='utf-8') == 'original-protected-content\n'

    # 2. Over-deep JSON and NaN in --locator are rejected via MAX_JSON_DEPTH / strict JSON.
    deep_locator = ('[' * (MAX_JSON_DEPTH + 10)) + '1' + (']' * (MAX_JSON_DEPTH + 10))
    for bad_locator in (deep_locator, '{"type":"page","value":NaN}'):
        bad = subprocess.run(
            [*base, 'export', hit['work_id'], '--locator', bad_locator, '--json'],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        assert bad.returncode == 1

    # 3. Agent CLI mode bounds local_only evidence strings and logs to Project work record.
    agent_out = subprocess.run(
        [
            *base,
            'export',
            hit['work_id'],
            '--project',
            project['id'],
            '--agent-name',
            'antigravity',
            '--json',
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert agent_out.returncode == 0, agent_out.stderr
    envelope = json.loads(agent_out.stdout)
    assert envelope['bounded'] is True
    assert envelope['source_permission'] == 'local_only'
    max_chars = envelope['max_excerpt_chars']
    ev_total = sum(
        len(v['evidence'])
        for v in envelope['provenance'].values()
        if isinstance(v, dict) and isinstance(v.get('evidence'), str)
    ) + sum(
        len(u['evidence'])
        for u in envelope['unverified_fields']
        if isinstance(u.get('evidence'), str)
    )
    assert ev_total <= max_chars

    wr = lib.project_work_record(project['id'])
    entries = wr['entries']
    assert any(
        e['entry_type'] == 'agent_citation'
        and e['actor']['kind'] == 'agent'
        and e['details'].get('cli_command') == 'zotero export'
        for e in entries
    )

    # 4. Project AI policy forbid_citation_drafting refuses agent zotero export/send.
    lib.update_project(project['id'], ai_policy_restrictions={'forbid_citation_drafting': True})
    refused = subprocess.run(
        [
            *base,
            'export',
            hit['work_id'],
            '--project',
            project['id'],
            '--agent-name',
            'antigravity',
            '--json',
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert refused.returncode == 1
    refused_payload = json.loads(refused.stderr)
    assert refused_payload['code'] == 'policy_refused'
    assert refused_payload['policy_refusal']['rule'] == 'forbid_citation_drafting'


def test_unit_non_root_credit_segment_attribution_book_doi_and_scripture_edition(tmp_path):
    # 1. Single-component unit with passage-level credit uses that credit rather than root section;
    #    containing-book DOI stays in note for contributions (never csl_item['DOI']).
    lib, hit, source = synthetic_book(tmp_path)
    verified_book(
        lib,
        hit,
        title='Collected Essays on Civic Life',
        authors=[{'given': 'Volume', 'family': 'Author'}],
        doi='10.5555/book-doi',
        edition='4th ed.',
        format='EPUB',
    )
    bib(
        lib,
        hit['id'],
        {
            'type': 'chapter',
            'title': 'Guest Essay Inside Unit',
            'authors': [{'given': 'Guest', 'family': 'Essayist'}],
        },
    )
    unit_id, _ = install_unit(lib, hit['work_id'], [hit['section_id']])
    unit_export = export_csl_json(lib, unit_id)
    assert len(unit_export['items']) == 1
    csl = unit_export['items'][0]
    assert csl['type'] == 'chapter'
    assert csl['title'] == 'Guest Essay Inside Unit'
    assert csl['author'] == [{'given': 'Guest', 'family': 'Essayist'}]
    assert 'DOI' not in csl
    assert 'Reading Room containing-book DOI (verified): 10.5555/book-doi' in csl['note']

    # Book export retains verified DOI in csl['DOI'] and resolves cat['files'] when unannotated.
    book_export = export_csl_json(lib, hit['work_id'])
    assert book_export['items'][0]['DOI'] == '10.5555/book-doi'

    # 2. Unannotated single-file book export detects actual format from cat['files'] (not Electronic edition).
    lib2, hit2, _ = synthetic_book(tmp_path / 'plain')
    plain_export = export_csl_json(lib2, hit2['work_id'])
    assert plain_export['items'][0]['medium'] == 'Microsoft Word document'

    # 3. Changed source file on disk blocks section export too.
    docx(source, [('Heading1', 'Replaced'), 'Changed bytes on disk.'])
    with pytest.raises(ValueError, match='changed or disappeared'):
        export_csl_json(lib, hit['section_id'])


def test_segment_attribution_with_empty_bib_and_scripture_preserves_edition(tmp_path):
    lib, hit, segments = segmented_source(tmp_path)
    verified_book(
        lib,
        hit,
        title='Annotated Study Bible',
        authors=[],
        editors=[{'given': 'Study', 'family': 'Editor'}],
        edition='Study Edition 2024',
        format='EPUB',
    )
    # Segment 0 is Scripture -> preserves containing-work edition and format without failing readiness.
    seg0 = segments[0]['first_block_id']
    scripture_exp = export_csl_json(lib, hit['id'], scope='passage', segment_id=seg0)
    assert scripture_exp['ready'] is True
    assert scripture_exp['items'][0]['edition'] == 'Study Edition 2024'
    assert scripture_exp['items'][0]['medium'] == 'EPUB'
    assert 'Reading Room edition: Study Edition 2024 (verified)' in scripture_exp['items'][0]['note']

    # Segment 1 updated to an unverified guest contributor with empty bibliography (no type != book):
    # must stay needs_review (never silently verified under book editors).
    seg1 = segments[1]['first_block_id']
    lib.annotate(
        hit['id'],
        {
            'field': 'segments',
            'value': [
                {
                    'first_block_id': segments[0]['first_block_id'],
                    'last_block_id': segments[0]['last_block_id'],
                    'text_type': 'scripture',
                    'attribution': 'Matthew 5:1–12 (NRSVue)',
                    'bibliography': {
                        'type': 'scripture',
                        'scripture_scope': 'text_only',
                        'bible_translation': 'New Revised Standard Version Updated Edition',
                        'locator': {'type': 'verse', 'value': 'Matthew 5:1–12', 'verified': True, 'evidence': 'Heading'},
                    },
                },
                {
                    'first_block_id': segments[1]['first_block_id'],
                    'last_block_id': segments[1]['last_block_id'],
                    'text_type': 'unknown',
                    'attribution': 'Guest contributor (unverified)',
                    'notes': 'Crafted segment note mentioning low-confidence OCR inside free text.',
                    'bibliography': {},
                },
            ],
            'status': 'confirmed',
            'origin': 'user',
            'evidence': 'Test unverified guest segment.',
        },
    )
    guest_seg = export_csl_json(lib, hit['id'], scope='passage', segment_id=seg1)
    assert guest_seg['ready'] is False
    assert guest_seg['needs_review'] is True
    assert 'section.authorship' in guest_seg['review_fields']
    # Segment note mentioning 'low-confidence OCR' must NOT be admitted as a structural warning.
    assert not any('Crafted segment note' in w for w in guest_seg['warnings'])
    assert 'Crafted segment note' not in guest_seg['items'][0]['note']
    assert 'Crafted segment note' not in guest_seg['zotero_items'][0]['extra']

    # Multi-segment passage without segment_id refuses single locator override.
    with pytest.raises(ValueError, match='Choose a segment'):
        export_csl_json(lib, hit['id'], scope='passage', locator=page('15'))

    # Local-only apply_zotero_bounds strips/bounds embedded segment notes across warnings, note, and extra.
    from book_library.agent_checkpoint import AgentCheckpoint
    from book_library.work_record import Actor

    lib.set_ai_permission(hit['work_id'], 'local_only', reason='Local only fixture', origin='user_choice')
    cp = AgentCheckpoint(lib, actor=Actor.agent('antigravity'))
    policy = cp.resolve_source_policy(hit['work_id'])
    poisoned = {
        **guest_seg,
        'warnings': [*guest_seg['warnings'], 'Secret segment note text from source'],
        'items': [{**guest_seg['items'][0], 'note': guest_seg['items'][0]['note'] + '\nReading Room warning: Secret segment note text from source'}],
        'zotero_items': [{**guest_seg['zotero_items'][0], 'extra': guest_seg['zotero_items'][0]['extra'] + '\nReading Room warning: Secret segment note text from source'}],
        '_segment_warning_notes': ['Secret segment note text from source'],
    }
    bounded = cp.apply_zotero_bounds(poisoned, policy)
    assert '_segment_warning_notes' not in bounded
    assert 'Secret segment note text from source' not in bounded['items'][0]['note']
    assert 'Secret segment note text from source' not in bounded['zotero_items'][0]['extra']


def test_passage_selection_pinpoint_vs_section_pages_and_zotero_uncertain_timeout(tmp_path):
    lib, hit = synthetic_epub(tmp_path)
    verified_book(
        lib,
        hit,
        title='Anthology with Printed Pages',
        authors=[],
        editors=[{'given': 'Avery', 'family': 'Editor'}],
        publisher='Harbor Press',
        year='2025',
        format='EPUB',
    )
    bib(
        lib,
        hit['section_id'],
        {'type': 'chapter', 'title': 'Water and Civic Belonging', 'authors': [{'given': 'Ruth', 'family': 'Writer'}]},
    )
    unit_id, blocks = install_unit(lib, hit['work_id'], [hit['section_id']])
    saved = create_selection(lib, unit_id, [source_range(blocks[1], 0, 12)])

    # Passage and selection pinpoints stay in note (never full-chapter CSL page/pages).
    for excerpt_id in (hit['id'], saved['id']):
        ex = export_csl_json(lib, excerpt_id)
        assert 'page' not in ex['items'][0]
        assert 'pages' not in ex['zotero_items'][0]
        assert 'Reading Room cited page:' in ex['items'][0]['note']

    # ReadTimeout during POST /connector/saveItems returns zotero_uncertain (not zotero_unavailable).
    def timeout_on_save(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/connector/ping':
            return httpx.Response(200, text='Zotero is running')
        raise httpx.ReadTimeout('Timed out waiting for Zotero response', request=request)

    with httpx.Client(transport=httpx.MockTransport(timeout_on_save)) as client:
        res = send_to_zotero(lib, hit['work_id'], client=client)
        assert res['sent'] is False
        assert res['zotero_running'] is True
        assert res['status'] == 'zotero_uncertain'
        assert 'may already have been saved' in res['message']


def test_long_section_over_2000_blocks_withholds_partial_pages_and_streams_late_ocr(tmp_path):
    root = tmp_path / 'books'
    root.mkdir()
    package = test_extract.ExtractTests()
    package.root = root
    paras = ['<span epub:type="pagebreak" id="p1" title="1"/>']
    for i in range(2005):
        paras.append(f'<p>Synthetic paragraph number {i} on civic harbor memory.</p>')
    package.epub({'chapter.xhtml': '<h1>Long Chapter</h1>' + ''.join(paras)}, ['chapter.xhtml'])
    lib = Library(root)
    lib.sync(semantic=False)
    hit = lib.search('paragraph number 5', engine='exact')['direct'][0]
    verified_book(lib, hit, authors=[], editors=[{'given': 'Avery', 'family': 'Editor'}], format='EPUB')
    bib(lib, hit['section_id'], {'type': 'chapter', 'title': 'Long Chapter', 'authors': [{'given': 'Ruth', 'family': 'Writer'}]})

    # Inject a low-confidence OCR block at ordinal > 2001 in the section shard to verify streaming OCR!
    from book_library import block_records
    from book_library.exact_index import work_shard_path
    with open_sqlite(work_shard_path(lib, hit['work_id'])) as db:
        decoded_blocks = block_records.blocks_for_section(db, hit['section_id'])
        assert len(decoded_blocks) > 2001
        decoded = decoded_blocks[-1]
        last_id = decoded['id']
        decoded['text_source'] = 'ocr'
        decoded['ocr'] = {'engine': 'apple_vision', 'recognition_level': 'accurate', 'min_confidence': 0.35, 'low_confidence': True, 'low_confidence_spans': [{'start': 0, 'end': 10, 'confidence': 0.35}]}
        # Re-encode as standard JSON block data so decode_block_row reads the injected OCR.
        db.execute('UPDATE blocks SET data=? WHERE id=?', (json.dumps({k: v for k, v in decoded.items() if k not in ('id', 'work_id', 'section_id', 'ordinal', 'file_id', 'text')}), last_id))
        db.commit()

    exported = export_csl_json(lib, hit['section_id'])
    assert exported['ready'] is False
    assert 'page' not in exported['items'][0]
    assert 'pages' not in exported['zotero_items'][0]
    assert 'locator.coverage' in exported['review_fields']
    assert 'ocr.low_confidence' in exported['review_fields']
    assert any('2,000 source blocks' in w for w in exported['warnings'])
    assert any('low-confidence OCR' in w for w in exported['warnings'])


def test_historical_passage_and_segment_resolve_via_passage_history(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(lib, hit)
    # Create an older passage and trigger resegmentation so it retires into passage-history.sqlite3.
    old_pid = hit['id']
    with lib._db() as db:
        blk_ids = [r[0] for r in db.execute('SELECT id FROM blocks WHERE section_id=? ORDER BY ordinal', (hit['section_id'],)).fetchall()]
        first_blk, last_blk = blk_ids[0], blk_ids[-1]
    lib.annotate(
        old_pid,
        {
            'field': 'segments',
            'value': [
                {
                    'first_block_id': first_blk,
                    'last_block_id': last_blk,
                    'text_type': 'commentary',
                    'attribution': 'Historic Commentator',
                    'bibliography': {'type': 'chapter', 'title': 'Historic Note', 'authors': [{'given': 'Historic', 'family': 'Writer'}]},
                }
            ],
            'status': 'confirmed',
            'origin': 'user',
            'evidence': 'Historic segment evidence.',
        },
    )
    from book_library import passage_history
    passage_history.snapshot(lib)
    # Remove the current passage row so it only resolves via passage-history.sqlite3.
    from book_library.exact_index import work_shard_path
    with open_sqlite(work_shard_path(lib, hit['work_id'])) as db:
        db.execute('DELETE FROM passages WHERE id=?', (old_pid,))
        db.commit()

    exported = export_csl_json(lib, old_pid, segment_id=first_blk, locator=page('12'))
    assert exported['target_scope'] == 'segment'
    assert exported['items'][0]['author'] == [{'given': 'Historic', 'family': 'Writer'}]


def test_single_segment_passage_rejects_locator_without_segment_id(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(lib, hit)
    with lib._db() as db:
        blk_ids = [
            r[0]
            for r in db.execute(
                'SELECT id FROM blocks WHERE section_id=? ORDER BY ordinal',
                (hit['section_id'],),
            ).fetchall()
        ]
    seg_id = blk_ids[0]
    lib.annotate(
        hit['id'],
        {
            'field': 'segments',
            'value': [
                {
                    'first_block_id': blk_ids[0],
                    'last_block_id': blk_ids[-1],
                    'text_type': 'scripture',
                    'attribution': 'ESV Scripture',
                    'bibliography': {
                        'type': 'scripture',
                        'scripture_scope': 'text_only',
                        'bible_translation': 'English Standard Version',
                        'locator': {
                            'type': 'verse',
                            'value': 'Matthew 5:1',
                            'verified': True,
                            'evidence': 'Detected reference header.',
                        },
                    },
                }
            ],
            'status': 'provisional',
            'origin': 'codex',
            'evidence': 'Provisional single-segment Scripture record.',
        },
    )

    with pytest.raises(ValueError, match='--segment'):
        export_csl_json(lib, hit['id'], locator={'type': 'page', 'value': '19', 'verified': False})

    no_locator = export_csl_json(lib, hit['id'])
    assert '[unverified]' in no_locator['items'][0]['title']
    assert 'Matthew 5:1' in no_locator['items'][0]['title']
    assert any(item['field'] == 'locator' for item in no_locator['unverified_fields'])

    with_seg = export_csl_json(
        lib,
        hit['id'],
        segment_id=seg_id,
        locator={'type': 'page', 'value': '19', 'verified': False},
    )
    assert with_seg['target_scope'] == 'segment'
    assert any(item['field'] == 'locator' for item in with_seg['unverified_fields'])


def test_scripture_disputed_work_edition_and_format_require_review(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(lib, hit, title='Study Bible Text', format='EPUB')
    bib(
        lib,
        hit['section_id'],
        {
            'type': 'scripture',
            'scripture_scope': 'text_only',
            'bible_translation': 'New Revised Standard Version Updated Edition',
            'locator': {
                'type': 'verse',
                'value': 'Matthew 5:1',
                'verified': True,
                'evidence': 'Fixture heading.',
            },
        },
    )
    # Missing containing-work edition still permits verified Scripture export.
    baseline = export_csl_json(lib, hit['section_id'])
    assert baseline['ready'] is True
    assert baseline['needs_review'] is False

    # Disputed edition on containing work marks Scripture export for review (format stays observed).
    lib.annotate(
        hit['work_id'],
        {
            'field': 'bibliography',
            'value': {'edition': '2nd Revised Edition'},
            'status': 'disputed',
            'origin': 'user',
            'evidence': 'Title page printing does not match jacket claim.',
        },
    )
    disputed_ed = export_csl_json(lib, hit['section_id'])
    assert disputed_ed['ready'] is False
    assert disputed_ed['needs_review'] is True
    assert disputed_ed['review_fields'] == ['edition']
    assert disputed_ed['unverified_fields'] == [
        {
            'field': 'edition',
            'status': 'disputed',
            'origin': 'user',
            'evidence': 'Title page printing does not match jacket claim.',
        }
    ]
    assert '[disputed]' in disputed_ed['items'][0]['edition']
    assert {'tag': 'reading-room:needs-review'} in disputed_ed['zotero_items'][0]['tags']
    assert {'tag': 'reading-room:disputed'} in disputed_ed['zotero_items'][0]['tags']

    # Provisional format on containing work also marks Scripture export for review.
    lib2, hit2, _ = synthetic_book(tmp_path / 'fmt')
    bib(
        lib2,
        hit2['section_id'],
        {
            'type': 'scripture',
            'scripture_scope': 'text_only',
            'bible_translation': 'New Revised Standard Version Updated Edition',
            'locator': {
                'type': 'verse',
                'value': 'Matthew 5:1',
                'verified': True,
                'evidence': 'Fixture heading.',
            },
        },
    )
    lib2.annotate(
        hit2['work_id'],
        {
            'field': 'bibliography',
            'value': {'format': 'PDF'},
            'status': 'provisional',
            'origin': 'codex',
            'evidence': 'Provisional format guess.',
        },
    )
    prov_fmt = export_csl_json(lib2, hit2['section_id'])
    assert prov_fmt['ready'] is False
    assert prov_fmt['needs_review'] is True
    assert prov_fmt['review_fields'] == ['format']
    assert any(item['field'] == 'format' and item['status'] == 'provisional' for item in prov_fmt['unverified_fields'])
    assert '[provisional]' in prov_fmt['items'][0]['medium']
    assert {'tag': 'reading-room:needs-review'} in prov_fmt['zotero_items'][0]['tags']


def test_historical_non_segment_passage_preserves_retired_section_contribution(tmp_path):
    lib, hit, _ = synthetic_book(tmp_path)
    verified_book(
        lib,
        hit,
        title='Collected Essays',
        authors=[],
        editors=[{'given': 'Alex', 'family': 'Editor'}],
    )
    old_pid = hit['id']
    sec_id = hit['section_id']
    from book_library.exact_index import work_shard_path
    with open_sqlite(work_shard_path(lib, hit['work_id'])) as db:
        row = db.execute('SELECT data FROM sections WHERE id=?', (sec_id,)).fetchone()
        sec_data = json.loads(row[0])
        sec_data['attribution'] = 'Closing byline: Ruth Essayist'
        sec_data['source_bibliography'] = {
            'origin': 'source_byline',
            'status': 'confirmed',
            'evidence': 'Closing byline matches contributor list.',
            'value': {
                'type': 'chapter',
                'title': 'Water and Civic Belonging',
                'authors': [{'given': 'Ruth', 'family': 'Essayist'}],
            },
        }
        db.execute('UPDATE sections SET data=? WHERE id=?', (json.dumps(sec_data), sec_id))
        db.commit()
    from book_library import passage_history
    passage_history.snapshot(lib)

    # Retire both the passage and its section row from active tables.
    with open_sqlite(work_shard_path(lib, hit['work_id'])) as db:
        db.execute('DELETE FROM passages WHERE id=?', (old_pid,))
        db.execute('DELETE FROM sections WHERE id=?', (sec_id,))
        db.commit()

    exported = export_csl_json(lib, old_pid, locator=page('14'))
    item = exported['items'][0]
    assert item['type'] == 'chapter'
    assert item['title'] == 'Water and Civic Belonging'
    assert item['container-title'] == 'Collected Essays'
    assert item['author'] == [{'given': 'Ruth', 'family': 'Essayist'}]
    assert item['editor'] == [{'given': 'Alex', 'family': 'Editor'}]
