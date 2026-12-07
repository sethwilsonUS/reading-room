"""CLI flows for `library course`, `library project`, standalone work-record prompts, and `library usage --project`."""
from __future__ import annotations

import json
import sys

import pytest

from book_library.cli import main, parser, run
from test_unit_reading import unit_book


def _cmd(root, *args):
    return run(parser().parse_args(['--root', str(root), *args]))


def test_cli_course_and_project_lifecycle_and_reading_list(tmp_path):
    root = tmp_path / 'books'
    root.mkdir()
    policy_file = tmp_path / 'syllabus-policy.txt'
    policy_file.write_text('AI assistance requires disclosure.\nKeep work records.', encoding='utf-8')
    readings_file = tmp_path / 'readings.json'
    readings_file.write_text(json.dumps([
        {'title': 'Foundations', 'author': 'A. Author', 'edition': '1st', 'isbn': '978-0-00-000100-0', 'requirement': 'required'},
    ]), encoding='utf-8')

    course = _cmd(
        root, 'course', 'create',
        '--term', 'Spring 2027',
        '--title', 'Systematic Theology',
        '--ai-policy-file', str(policy_file),
        '--reading-list-file', str(readings_file),
    )
    assert course['term'] == 'Spring 2027'
    assert 'AI assistance requires disclosure.' in course['ai_policy']
    assert len(course['reading_list']) == 1

    added = _cmd(
        root, 'course', 'reading-add', course['id'],
        '--title', 'Companion Reader',
        '--author', 'B. Editor',
        '--edition', '2nd ed.',
        '--isbn', '978-0-00-000101-7',
        '--requirement', 'recommended',
    )
    reading_id = added['reading']['id']
    assert added['course']['reading_count'] == 2

    updated = _cmd(
        root, 'course', 'reading-update', course['id'],
        '--reading-id', reading_id,
        '--requirement', 'required',
    )
    assert updated['reading']['requirement'] == 'required'

    _cmd(root, 'course', 'rename', course['id'], '--title', 'Systematic Theology I')
    assert _cmd(root, 'course', 'list')[0]['title'] == 'Systematic Theology I'

    removed = _cmd(root, 'course', 'reading-remove', course['id'], '--reading-id', reading_id)
    assert removed['course']['reading_count'] == 1

    p_course = _cmd(root, 'project', 'create', '--title', 'Paper One', '--course', course['id'])
    p_alone = _cmd(root, 'project', 'create', '--title', 'Standalone Note')
    assert p_course['work_record_enabled'] is True
    assert p_course['work_record_source'] == 'course_default'
    assert p_alone['work_record_enabled'] is False
    assert p_alone['work_record_source'] == 'default'

    assert [p['id'] for p in _cmd(root, 'project', 'list', '--course', course['id'])] == [p_course['id']]
    assert [p['id'] for p in _cmd(root, 'project', 'list', '--standalone')] == [p_alone['id']]

    _cmd(root, 'project', 'rename', p_course['id'], '--title', 'Paper One (Revised)')
    shown = _cmd(root, 'course', 'show', course['id'])
    assert shown['projects'][0]['title'] == 'Paper One (Revised)'

    # Archive and restore via CLI
    _cmd(root, 'project', 'archive', p_alone['id'])
    assert p_alone['id'] not in [p['id'] for p in _cmd(root, 'project', 'list')]
    assert p_alone['id'] in [p['id'] for p in _cmd(root, 'project', 'list', '--include-archived')]
    _cmd(root, 'project', 'unarchive', p_alone['id'])
    assert p_alone['id'] in [p['id'] for p in _cmd(root, 'project', 'list')]

    _cmd(root, 'course', 'archive', course['id'])
    assert _cmd(root, 'course', 'list') == []
    assert len(_cmd(root, 'course', 'list', '--include-archived')) == 1

    # Series command and --series flag no longer exist in the CLI.
    with pytest.raises(SystemExit) as series_exc:
        parser().parse_args(['--root', str(root), 'series', 'list'])
    assert series_exc.value.code != 0
    with pytest.raises(SystemExit) as flag_exc:
        parser().parse_args(['--root', str(root), 'project', 'create', '--title', 'Old', '--series', 'series_1'])
    assert flag_exc.value.code != 0


def test_cli_standalone_project_create_prompts_for_work_record_default_off(tmp_path, monkeypatch, capsys):
    root = tmp_path / 'books'
    root.mkdir()

    class _FakeTTY:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, 'stdin', _FakeTTY())

    # Default Enter keeps work record off and prints the prompt + one-line jargon-free explanation on stderr (never stdout).
    monkeypatch.setattr('builtins.input', lambda _p='': '')
    default_off = _cmd(root, 'project', 'create', '--title', 'Workshop Default')
    captured = capsys.readouterr()
    assert captured.out == ''
    assert 'Keep a work record for this project? [y/N]: ' in captured.err
    assert 'dated record of your reading, notes, and AI assistance' in captured.err
    assert default_off['work_record_enabled'] is False
    assert default_off['work_record_source'] == 'default'
    assert not (root / '.library' / 'work-records' / default_off['id']).exists()

    # Answering yes turns the work record on explicitly.
    monkeypatch.setattr('builtins.input', lambda _p='': 'y')
    enabled = _cmd(root, 'project', 'create', '--title', 'Workshop Recorded')
    captured_yes = capsys.readouterr()
    assert captured_yes.out == ''
    assert 'Keep a work record for this project? [y/N]: ' in captured_yes.err
    assert enabled['work_record_enabled'] is True
    assert enabled['work_record_source'] == 'project'
    assert (root / '.library' / 'work-records' / enabled['id'] / 'entries.jsonl').is_file()

    # Explicit flags (--work-record / --no-work-record) and --course or --json skip the prompt.
    def _fail_if_prompted(_prompt: str) -> str:
        raise AssertionError('Should not prompt when flag, --course, or --json is provided')

    monkeypatch.setattr('builtins.input', _fail_if_prompted)
    flagged_on = _cmd(root, 'project', 'create', '--title', 'Flagged On', '--work-record')
    assert flagged_on['work_record_enabled'] is True
    flagged_off = _cmd(root, 'project', 'create', '--title', 'Flagged Off', '--no-work-record')
    assert flagged_off['work_record_enabled'] is False
    json_standalone = _cmd(root, 'project', 'create', '--title', 'JSON Standalone', '--json')
    assert json_standalone['work_record_enabled'] is False

    course = _cmd(root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Seminary Ethics')
    course_proj = _cmd(root, 'project', 'create', '--title', 'Course Paper', '--course', course['id'])
    assert course_proj['work_record_enabled'] is True
    assert course_proj['work_record_source'] == 'course_default'

    # Invalid interactive answer fails cleanly without creating a project.
    monkeypatch.setattr('builtins.input', lambda _p: 'maybe')
    with pytest.raises(ValueError, match='Answer yes or no'):
        _cmd(root, 'project', 'create', '--title', 'Invalid Answer')
    assert all(p['title'] != 'Invalid Answer' for p in _cmd(root, 'project', 'list'))


def test_cli_usage_records_and_filters_by_project_id(tmp_path):
    lib, work_id, units = unit_book(tmp_path)
    root = tmp_path / 'books'
    unit_id = next(u['id'] for u in units if u['title'] == 'Chapter 1')
    project = _cmd(root, 'project', 'create', '--title', 'Unit Study')

    recorded = _cmd(
        root, 'usage', 'record',
        '--project', project['id'],
        '--event', json.dumps({'target_scope': 'unit', 'target_id': unit_id, 'kind': 'selected', 'purpose': 'class-prep'}),
    )
    assert recorded['project_id'] == project['id']
    assert recorded['project_summary']['title'] == 'Unit Study'

    listed = _cmd(root, 'usage', 'list', '--project', project['id'])
    assert len(listed) == 1
    assert listed[0]['project_id'] == project['id']

    shown = _cmd(root, 'project', 'show', project['id'])
    assert len(shown['usage_entries']) == 1

    # Conflicting --project and event.project_id fails cleanly.
    with pytest.raises(ValueError, match='Conflicting project_id'):
        _cmd(
            root, 'usage', 'record',
            '--project', project['id'],
            '--event', json.dumps({'kind': 'inspected', 'project_id': 'project_other', 'evidence': 'Conflict'}),
        )


def test_cli_course_show_with_holdings_matches_isbn_and_title_author_read_only(tmp_path):
    lib, work_id, _ = unit_book(tmp_path)
    root = tmp_path / 'books'
    lib.set_work_provenance(work_id, provider='bookshare', provider_id='246810')
    lib.set_ai_permission(work_id, 'local_only', reason='Institutional reserve', origin='institutional_license')
    lib.annotate(
        work_id,
        {
            'field': 'bibliography',
            'value': {'title': 'River Syntax: A Study', 'authors': [{'literal': 'Jordan Vale'}]},
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Synthetic copyright page',
        },
    )
    # Seed catalog ISBN metadata as supplied during intake.
    cat_path = lib.state / 'catalog.json'
    cat_data = json.loads(cat_path.read_text(encoding='utf-8'))
    cat_data['works'][work_id].setdefault('metadata', {})['isbn'] = '9780306406157'
    cat_path.write_text(json.dumps(cat_data), encoding='utf-8')

    course = _cmd(
        root, 'course', 'create',
        '--term', 'Spring 2027',
        '--title', 'Holdings Seminar',
    )
    _cmd(
        root, 'course', 'reading-add', course['id'],
        '--title', 'River Syntax',
        '--author', 'Vale, J.',
        '--isbn', '0-306-40615-2',
        '--requirement', 'required',
    )
    _cmd(
        root, 'course', 'reading-add', course['id'],
        '--title', 'River Syntax',
        '--author', 'Jordan Vale',
        '--requirement', 'recommended',
    )
    _cmd(
        root, 'course', 'reading-add', course['id'],
        '--title', 'River Syntax',
        '--author', 'Different Author',
        '--requirement', 'recommended',
    )

    shown = _cmd(root, 'course', 'show', course['id'], '--with-holdings')
    holdings = shown['holdings']
    assert holdings['read_only'] is True
    assert holdings['summary']['total_readings'] == 3
    assert holdings['summary']['matched_readings'] == 2
    assert holdings['summary']['unmatched_readings'] == 1
    assert holdings['summary']['local_only_matches'] == 2

    isbn_match, title_match, non_match = holdings['readings']
    assert isbn_match['match_basis'] == 'isbn'
    assert isbn_match['matches'][0]['work_id'] == work_id
    assert isbn_match['matches'][0]['bookshare_id'] == '246810'
    assert isbn_match['matches'][0]['ai_processing_permission'] == 'local_only'
    assert title_match['match_basis'] == 'title_author'
    assert title_match['matches'][0]['work_id'] == work_id
    assert non_match['matched'] is False

    # --with-holdings is rejected on non-show actions.
    with pytest.raises(ValueError, match='--with-holdings'):
        _cmd(root, 'course', 'list', '--with-holdings')


def test_cli_course_show_with_holdings_unindexed_library_is_strictly_read_only(tmp_path):
    root = tmp_path / 'fresh-books'
    root.mkdir()
    course = _cmd(
        root, 'course', 'create',
        '--term', 'Spring 2027',
        '--title', 'Fresh Course',
    )
    _cmd(
        root, 'course', 'reading-add', course['id'],
        '--title', 'Missing Volume',
        '--author', 'Elena Vance',
        '--isbn', '978-0-306-40615-7',
    )
    before = {str(p): p.read_bytes() for p in (root / '.library').rglob('*') if p.is_file()}
    shown = _cmd(root, 'course', 'show', course['id'], '--with-holdings')
    after = {str(p): p.read_bytes() for p in (root / '.library').rglob('*') if p.is_file()}
    assert before == after
    assert shown['holdings']['summary']['total_readings'] == 1
    assert shown['holdings']['summary']['matched_readings'] == 0
    assert shown['holdings']['summary']['unmatched_readings'] == 1


def test_cli_course_show_with_holdings_filters_missing_uses_opf_isbn_and_enforces_editions_roles(
    tmp_path,
    monkeypatch,
):
    from zipfile import ZipFile
    from book_library import ai_permissions, intake_provenance, projects as projects_mod
    from book_library.service import Library
    from test_service import docx

    root = tmp_path / 'books'
    book_dir = root / 'Vance, Elena - Harbor Signals'
    book_dir.mkdir(parents=True)
    epub_path = book_dir / 'Harbor Signals.epub'
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:title>Harbor Signals</dc:title>'
        '<dc:creator>Elena Vance</dc:creator>'
        '<dc:identifier id="uid">urn:isbn:978-0-13-110362-7</dc:identifier>'
        '</metadata>'
        '<manifest><item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="ch1"/></spine>'
        '</package>'
    )
    ch1 = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Ch1</title></head><body><p>Bell buoy signals across the inlet.</p></body></html>'
    with ZipFile(epub_path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr('META-INF/container.xml', '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr('OEBPS/content.opf', opf)
        zf.writestr('OEBPS/ch1.xhtml', ch1)

    lib = Library(root)
    lib.sync(semantic=False)
    listed = lib.books()
    assert len(listed) == 1
    epub_work_id = listed[0]['id']

    # Add a second work whose sole file is marked missing/unavailable.
    missing_dir = root / 'Vale, Jordan - Vanished Edition'
    missing_file = docx(
        missing_dir / 'Vanished Edition.docx',
        [('Heading1', 'Chapter 1'), 'Temporary holding before removal.'],
    )
    lib.sync(semantic=False)
    missing_work_id = next(w['id'] for w in lib.books() if w['id'] != epub_work_id)
    missing_file.unlink()
    lib.sync(semantic=False)
    cat_check = json.loads((lib.state / 'catalog.json').read_text(encoding='utf-8'))
    assert missing_work_id in cat_check['works']
    missing_files = [f for f in cat_check.get('files', {}).values() if f.get('work_id') == missing_work_id]
    assert len(missing_files) == 1
    assert all(f.get('available') is False or f.get('state') == 'missing' for f in missing_files)

    # Set effective bibliography with distinct editor and translator, plus an edition and stale base title.
    cat_path = lib.state / 'catalog.json'
    cat_data = json.loads(cat_path.read_text(encoding='utf-8'))
    cat_data['works'][epub_work_id]['title'] = 'Stale Base Catalog Title'
    cat_data['works'][epub_work_id]['catalog_title'] = 'Stale Base Catalog Title'
    cat_path.write_text(json.dumps(cat_data), encoding='utf-8')
    lib.annotate(
        epub_work_id,
        {
            'field': 'bibliography',
            'value': {
                'title': 'Harbor Signals',
                'authors': [{'literal': 'Elena Vance'}],
                'editors': [{'literal': 'Marcus Holt'}],
                'translators': [{'literal': 'Clara Reed'}],
                'edition': '1st ed.',
            },
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Synthetic title page',
        },
    )

    course = _cmd(root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Harbor Survey')
    # Empty reading list skips DB block scans and permission loads.
    scan_calls: list[set[str] | None] = []
    orig_scan = intake_provenance._printed_page_status_by_work

    def _spy_scan(library, catalog, *, work_ids=None):
        scan_calls.append(set(work_ids) if work_ids is not None else None)
        return orig_scan(library, catalog, work_ids=work_ids)

    monkeypatch.setattr(intake_provenance, '_printed_page_status_by_work', _spy_scan)
    monkeypatch.setattr(
        ai_permissions,
        'list_work_permissions',
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('should not load permissions for empty reading list')),
    )
    empty_shown = _cmd(root, 'course', 'show', course['id'], '--with-holdings')
    assert empty_shown['holdings']['summary']['total_readings'] == 0
    assert scan_calls == []

    # Restore permission loader while keeping the block-scan spy, and verify
    # newly indexed EPUBs do not decompress full extraction caches during holdings lookup.
    monkeypatch.undo()
    monkeypatch.setattr(intake_provenance, '_printed_page_status_by_work', _spy_scan)
    monkeypatch.setattr(
        projects_mod.gzip,
        'open',
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('should not decompress extraction caches for indexed books')),
    )

    cat_indexed = json.loads(cat_path.read_text(encoding='utf-8'))
    epub_files = [f for f in cat_indexed['files'].values() if f.get('work_id') == epub_work_id]
    assert cat_indexed['extracted_isbns'][epub_files[0]['id']]['isbns'] == ['9780131103627']

    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Completely Other', '--author', 'Nobody', '--isbn', '978-0-13-110362-7')
    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Harbor Signals', '--author', 'Marcus Holt')
    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Harbor Signals', '--author', 'Clara Reed')
    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Stale Base Catalog Title', '--author', 'Elena Vance')
    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Harbor Signals', '--author', 'Elena Vance', '--edition', '2nd ed.')
    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Harbor Signals', '--author', 'Elena Vance', '--isbn', '978-0-201-63361-0')
    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Vanished Edition', '--author', 'Jordan Vale')

    shown = _cmd(root, 'course', 'show', course['id'], '--with-holdings')
    readings = shown['holdings']['readings']
    opf_isbn_match, editor_match, translator_nonmatch, stale_nonmatch, edition_mismatch, isbn_mismatch, missing_nonmatch = readings

    # OPF extraction ISBN matched without catalog isbn field.
    assert opf_isbn_match['matched'] is True
    assert opf_isbn_match['match_basis'] == 'isbn'
    assert opf_isbn_match['matches'][0]['work_id'] == epub_work_id

    # Editor matches under title_editor; translator never counts as author.
    assert editor_match['matched'] is True
    assert editor_match['match_basis'] == 'title_editor'
    assert translator_nonmatch['matched'] is False

    # Stale superseded base catalog title does not match.
    assert stale_nonmatch['matched'] is False

    # Conflicting edition or conflicting ISBN stays unmatched and surfaces related_candidates.
    assert edition_mismatch['matched'] is False
    assert edition_mismatch['matches'] == []
    assert edition_mismatch['related_candidates'][0]['mismatch_reason'] == 'edition_mismatch'
    assert isbn_mismatch['matched'] is False
    assert isbn_mismatch['matches'] == []
    assert isbn_mismatch['related_candidates'][0]['mismatch_reason'] == 'isbn_mismatch'
    assert '9780131103627' in isbn_mismatch['related_candidates'][0]['held_isbns']

    # Work with zero available files is excluded.
    assert missing_nonmatch['matched'] is False
    assert missing_nonmatch['matches'] == []

    # Block scan was scoped strictly to candidate matched/related works.
    assert scan_calls == [{epub_work_id}]


def test_cli_course_show_with_holdings_respects_cleared_credits_and_legacy_extraction_fallback(
    tmp_path,
    monkeypatch,
):
    from zipfile import ZipFile
    from book_library import projects as projects_mod
    from book_library.service import Library
    from test_service import docx

    root = tmp_path / 'books'
    # 1. Book with superseded catalog author/editor metadata cleared by bibliography curation.
    cleared_path = docx(
        root / 'Author, Old - Cleared Credits' / 'Cleared Credits.docx',
        [('Heading1', 'Chapter 1'), 'Opening prose for cleared credits.'],
    )
    assert cleared_path.is_file()

    # 2. Legacy EPUB whose catalog file record omits extracted_isbns.
    epub_dir = root / 'Vance, Elena - Legacy Harbor'
    epub_dir.mkdir(parents=True)
    epub_path = epub_dir / 'Legacy Harbor.epub'
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:title>Legacy Harbor</dc:title>'
        '<dc:creator>Elena Vance</dc:creator>'
        '<dc:identifier id="uid">urn:isbn:978-0-13-110362-7</dc:identifier>'
        '</metadata>'
        '<manifest><item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="ch1"/></spine>'
        '</package>'
    )
    ch1 = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Ch1</title></head><body><p>Legacy harbor bells.</p></body></html>'
    with ZipFile(epub_path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr('META-INF/container.xml', '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr('OEBPS/content.opf', opf)
        zf.writestr('OEBPS/ch1.xhtml', ch1)

    lib = Library(root)
    lib.sync(semantic=False)
    cleared_wid = next(w['id'] for w in lib.books() if 'Cleared Credits' in w['title'])
    legacy_wid = next(w['id'] for w in lib.books() if w['id'] != cleared_wid)

    cat_path = lib.state / 'catalog.json'
    cat_data = json.loads(cat_path.read_text(encoding='utf-8'))
    cat_data['works'][cleared_wid]['author'] = 'Old Catalog Author'
    cat_data['works'][cleared_wid]['contributors'] = [
        {'name': 'Old Catalog Author', 'role': 'author'},
        {'name': 'Old Catalog Editor', 'role': 'editor'},
    ]
    cat_data['works'][cleared_wid].setdefault('metadata', {}).update({
        'authors': ['Old Metadata Author'],
        'editors': ['Old Metadata Editor'],
    })
    cat_data['works'][legacy_wid].setdefault('metadata', {}).update({'editors': ['Superseded Editor']})
    for file_rec in cat_data['files'].values():
        if file_rec.get('work_id') == legacy_wid:
            (cat_data.get('extracted_isbns') or {}).pop(file_rec['id'], None)
    cat_path.write_text(json.dumps(cat_data), encoding='utf-8')

    # Explicitly clear authors and editors on cleared_wid; replace editors on legacy_wid.
    lib.annotate(
        cleared_wid,
        {
            'field': 'bibliography',
            'value': {'title': 'Cleared Credits', 'authors': [], 'editors': None},
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Anonymous work confirmed.',
        },
    )
    lib.annotate(
        legacy_wid,
        {
            'field': 'bibliography',
            'value': {'title': 'Legacy Harbor', 'authors': [{'literal': 'Elena Vance'}], 'editors': [{'literal': 'Marcus Holt'}]},
            'origin': 'user',
            'status': 'confirmed',
            'evidence': 'Verified title page.',
        },
    )

    course = _cmd(root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Credit & Legacy Check')
    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Cleared Credits', '--author', 'Old Catalog Author')
    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Cleared Credits', '--author', 'Old Catalog Editor')
    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Cleared Credits', '--author', 'Old Metadata Author')
    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Legacy Harbor', '--author', 'Superseded Editor')
    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Legacy Harbor', '--author', 'Marcus Holt')
    _cmd(root, 'course', 'reading-add', course['id'], '--title', 'Other Title', '--author', 'Nobody', '--isbn', '978-0-13-110362-7')

    opened_caches: list[str] = []
    orig_gzip_open = projects_mod.gzip.open

    def _spy_gzip_open(path, *args, **kwargs):
        opened_caches.append(str(path))
        return orig_gzip_open(path, *args, **kwargs)

    monkeypatch.setattr(projects_mod.gzip, 'open', _spy_gzip_open)
    shown = _cmd(root, 'course', 'show', course['id'], '--with-holdings')
    readings = shown['holdings']['readings']
    old_auth, old_ed, old_meta_auth, superseded_ed, current_ed, legacy_isbn = readings

    assert old_auth['matched'] is False
    assert old_ed['matched'] is False
    assert old_meta_auth['matched'] is False
    assert superseded_ed['matched'] is False
    assert current_ed['matched'] is True
    assert current_ed['match_basis'] == 'title_editor'
    assert legacy_isbn['matched'] is True
    assert legacy_isbn['match_basis'] == 'isbn'
    assert legacy_isbn['matches'][0]['work_id'] == legacy_wid
    # Only the legacy file lacking extracted_isbns fell back to reading its extraction cache.
    assert len(opened_caches) == 1


def test_cli_main_json_outputs_and_clean_errors(tmp_path, monkeypatch, capsys):
    root = tmp_path / 'books'
    root.mkdir()
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), 'project', 'create', '--title', 'Reading Group', '--json'])
    assert main() == 0
    created = json.loads(capsys.readouterr().out)
    assert created['title'] == 'Reading Group'
    assert created['work_record_enabled'] is False

    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), 'course', 'show', 'course_missing', '--json'])
    assert main() == 1
    err = json.loads(capsys.readouterr().err)
    assert 'course' in err['error'].lower()


def test_cli_activity_rules_citation_style_syllabus_statement_and_agent_guard(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    root.mkdir()
    stmt_file = tmp_path / 'syllabus-statement.txt'
    stmt_file.write_text('No AI outlining or drafting.\nBrainstorming allowed with disclosure.', encoding='utf-8')
    rules_file = tmp_path / 'rules.json'
    rules_file.write_text(json.dumps({'outlining': True, 'writing_paper_text': False}), encoding='utf-8')

    # Course create with syllabus statement file, citation style, and activity rules file.
    course = _cmd(
        root, 'course', 'create',
        '--term', 'Spring 2027',
        '--title', 'Scripture & Ethics',
        '--syllabus-ai-statement-file', str(stmt_file),
        '--citation-style', 'chicago_18',
        '--activity-rules-file', str(rules_file),
    )
    assert course['syllabus_ai_statement'].startswith('No AI outlining or drafting.')
    assert course['citation_style'] == 'chicago_18'
    assert course['ai_activity_rules'] == {
        'brainstorming_and_qa': True,
        'outlining': True,
        'draft_feedback': True,
        'writing_paper_text': False,
    }

    # Partial individual flag update preserves sibling choices.
    updated_course = _cmd(root, 'course', 'update', course['id'], '--outlining', 'disallow')
    assert updated_course['ai_activity_rules'] == {
        'brainstorming_and_qa': True,
        'outlining': False,
        'draft_feedback': True,
        'writing_paper_text': False,
    }

    # Course project narrows draft_feedback via individual flag; standalone project sets citation style.
    course_proj = _cmd(
        root, 'project', 'create',
        '--title', 'Exegetical Essay',
        '--course', course['id'],
        '--draft-feedback', 'disallow',
    )
    assert course_proj['effective_ai_activity_rules'] == {
        'brainstorming_and_qa': True,
        'outlining': False,
        'draft_feedback': False,
        'writing_paper_text': False,
    }
    assert course_proj['ai_activity_rule_sources']['draft_feedback'] == 'project'
    assert course_proj['ai_activity_rule_sources']['outlining'] == 'course'
    assert course_proj['citation_style_source'] == 'course'

    standalone = _cmd(
        root, 'project', 'create',
        '--title', 'Independent Essay',
        '--citation-style', 'chicago_18',
        '--writing-paper-text', 'disallow',
    )
    assert standalone['effective_citation_style'] == 'chicago_18'
    assert standalone['citation_style_source'] == 'project'
    assert standalone['effective_ai_activity_rules'] == {
        'brainstorming_and_qa': True,
        'outlining': True,
        'draft_feedback': True,
        'writing_paper_text': False,
    }

    # project ai-policy shows full activity rules, sources, enforcement label, citation style, and syllabus statement.
    policy_view = _cmd(root, 'project', 'ai-policy', course_proj['id'])
    assert policy_view['effective_activity_rules']['outlining'] is False
    assert policy_view['activity_rule_enforcement_label'] == 'Instruction the assistant follows'
    assert policy_view['effective_citation_style'] == 'chicago_18'
    assert policy_view['syllabus_ai_statement'] == course['syllabus_ai_statement']

    # Author override on an activity rule works via CLI and revokes cleanly.
    ov = _cmd(
        root, 'project', 'override-add', course_proj['id'],
        '--rule', 'outlining',
        '--reason', 'Instructor approved outline check.',
    )
    assert ov['project']['effective_ai_activity_rules']['outlining'] is True
    assert ov['project']['ai_activity_rule_sources']['outlining'] == 'overridden'
    rev = _cmd(
        root, 'project', 'override-revoke', course_proj['id'],
        '--override-id', ov['override']['id'],
        '--reason', 'Done outlining.',
    )
    assert rev['project']['effective_ai_activity_rules']['outlining'] is False
    assert rev['project']['ai_activity_rule_sources']['outlining'] == 'course'

    # Validation errors on CLI flags.
    with pytest.raises(ValueError, match='Unsupported citation style'):
        _cmd(root, 'course', 'update', course['id'], '--citation-style', 'apa_7')
    with pytest.raises(ValueError, match='parent Course required citation style'):
        _cmd(root, 'project', 'update', course_proj['id'], '--citation-style', 'chicago_18')
    with pytest.raises(ValueError, match='Unsupported AI activity rule key'):
        _cmd(root, 'course', 'update', course['id'], '--activity-rules', '{"extra": true}')
    with pytest.raises(ValueError, match='not both'):
        _cmd(root, 'course', 'update', course['id'], '--activity-rules', '{"outlining": true}', '--outlining', 'disallow')
    with pytest.raises(ValueError, match='Use only one of'):
        _cmd(root, 'course', 'update', course['id'], '--ai-policy', 'A', '--syllabus-ai-statement', 'B')
    with pytest.raises(ValueError, match='can only be used with create or update'):
        _cmd(root, 'course', 'list', '--citation-style', 'chicago_18')
    with pytest.raises(ValueError, match='can only be used with create or update'):
        _cmd(root, 'project', 'list', '--outlining', 'allow')

    # Agent session cannot mutate activity rules, citation style, syllabus statement, or record overrides.
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'codex')
    from book_library.agent_checkpoint import PolicyRefusalError
    for bad_args in (
        ('course', 'update', course['id'], '--outlining', 'allow'),
        ('course', 'update', course['id'], '--syllabus-ai-statement', 'Agent rewrite'),
        ('project', 'update', standalone['id'], '--writing-paper-text', 'allow'),
        ('project', 'override-add', course_proj['id'], '--rule', 'outlining', '--reason', 'Self override'),
    ):
        with pytest.raises(PolicyRefusalError):
            _cmd(root, *bad_args)

    # CLI help explicitly distinguishes JSON replacement from partial individual flags on both course and project.
    subparsers_action = next(a for a in parser()._actions if hasattr(a, 'choices') and isinstance(a.choices, dict) and 'project' in a.choices)
    for cmd_name in ('course', 'project'):
        help_text = ' '.join(subparsers_action.choices[cmd_name].format_help().split())
        assert 'replaces stored' in help_text
        assert 'reverts omitted keys to defaults' in help_text
