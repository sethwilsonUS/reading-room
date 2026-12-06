"""CLI flows for `library course`, `library series`, `library project`, and `library usage --project`."""
from __future__ import annotations

import json
import sys

import pytest

from book_library.cli import main, parser, run
from test_unit_reading import unit_book


def _cmd(root, *args):
    return run(parser().parse_args(['--root', str(root), *args]))


def test_cli_course_series_project_lifecycle_and_reading_list(tmp_path):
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

    series = _cmd(root, 'series', 'create', '--title', 'Parish Study', '--description', 'Weekly sessions')
    _cmd(root, 'series', 'rename', series['id'], '--title', 'Parish Study Series')
    assert _cmd(root, 'series', 'list')[0]['title'] == 'Parish Study Series'

    p_course = _cmd(root, 'project', 'create', '--title', 'Paper One', '--course', course['id'])
    p_series = _cmd(root, 'project', 'create', '--title', 'Lesson One', '--series', series['id'])
    p_alone = _cmd(root, 'project', 'create', '--title', 'Standalone Note')

    assert [p['id'] for p in _cmd(root, 'project', 'list', '--course', course['id'])] == [p_course['id']]
    assert [p['id'] for p in _cmd(root, 'project', 'list', '--series', series['id'])] == [p_series['id']]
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

    _cmd(root, 'series', 'archive', series['id'])
    assert _cmd(root, 'series', 'list') == []
    assert len(_cmd(root, 'series', 'list', '--include-archived')) == 1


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


def test_cli_main_json_outputs_and_clean_errors(tmp_path, monkeypatch, capsys):
    root = tmp_path / 'books'
    root.mkdir()
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), 'series', 'create', '--title', 'Reading Group', '--json'])
    assert main() == 0
    created = json.loads(capsys.readouterr().out)
    assert created['title'] == 'Reading Group'

    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), 'course', 'show', 'course_missing', '--json'])
    assert main() == 1
    err = json.loads(capsys.readouterr().err)
    assert 'course' in err['error'].lower()
