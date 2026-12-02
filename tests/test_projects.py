"""Durable private Courses, Series, Projects, and project-linked research use."""
from __future__ import annotations

import json
import shutil

import pytest

from book_library.projects import (
    MAX_READINGS_PER_COURSE,
    ProjectNotFoundError,
    STORE_FILENAME,
)
from book_library.service import Library
from book_library.storage import append_jsonl
from book_library.storage_maintenance import storage
from book_library.unit_citations import create_selection, record_target_usage
from test_service import docx, seed
from test_unit_reading import unit_book


def test_course_lifecycle_ai_policy_and_reading_list(tmp_path):
    lib = Library(tmp_path / 'books')
    assert lib.list_courses() == []
    # Read-only listing does not create private files prematurely.
    assert not (lib.state / STORE_FILENAME).exists()

    course = lib.create_course(
        term='Spring 2027',
        title='Introduction to Christian Ethics',
        ai_policy='No generative drafting.\nProofreading must be disclosed in the work record.',
        reading_list=[
            {
                'title': 'Moral Vision',
                'author': 'A. Scholar',
                'edition': '2nd ed.',
                'isbn': '978-0-00-000001-0',
                'requirement': 'required',
            },
        ],
    )
    assert course['id'].startswith('course_')
    assert course['term'] == 'Spring 2027'
    assert course['title'] == 'Introduction to Christian Ethics'
    assert 'No generative drafting.' in course['ai_policy']
    assert course['reading_count'] == 1
    assert course['reading_list'][0]['requirement'] == 'required'
    assert (lib.state / STORE_FILENAME).is_file()

    added = lib.add_course_reading(
        course['id'],
        title='Neighborly Justice',
        author='B. Writer',
        edition='Rev. ed.',
        isbn='978-0-00-000002-7',
        requirement='recommended',
    )
    reading_id = added['reading']['id']
    assert reading_id.startswith('reading_')
    assert added['course']['reading_count'] == 2

    updated = lib.update_course_reading(
        course['id'],
        reading_id,
        edition='3rd ed.',
        requirement='required',
    )
    assert updated['reading']['edition'] == '3rd ed.'
    assert updated['reading']['requirement'] == 'required'
    assert updated['reading']['title'] == 'Neighborly Justice'

    renamed = lib.rename_course(course['id'], 'Christian Social Ethics')
    assert renamed['id'] == course['id']
    assert renamed['title'] == 'Christian Social Ethics'
    assert renamed['term'] == 'Spring 2027'
    assert len(renamed['reading_list']) == 2

    policy_updated = lib.update_course(
        course['id'],
        term='Fall 2027',
        ai_policy='Updated syllabus policy with accommodation note.',
    )
    assert policy_updated['term'] == 'Fall 2027'
    assert policy_updated['ai_policy'] == 'Updated syllabus policy with accommodation note.'

    removed = lib.remove_course_reading(course['id'], reading_id)
    assert removed['removed_reading']['id'] == reading_id
    assert removed['course']['reading_count'] == 1

    archived = lib.archive_course(course['id'])
    assert archived['archived'] is True
    assert archived['archived_at'] is not None
    # Archiving again is idempotent and keeps original timestamp.
    archived_again = lib.archive_course(course['id'])
    assert archived_again['archived_at'] == archived['archived_at']
    assert lib.list_courses() == []
    assert [c['id'] for c in lib.list_courses(include_archived=True)] == [course['id']]

    restored = lib.unarchive_course(course['id'])
    assert restored['archived'] is False
    assert restored['archived_at'] is None
    assert [c['id'] for c in lib.list_courses()] == [course['id']]


def test_series_and_project_hierarchy_rename_and_archive(tmp_path):
    lib = Library(tmp_path / 'books')
    course = lib.create_course(
        term='Spring 2027',
        title='Scripture and Interpretation',
        ai_policy='Course AI policy text.',
    )
    series = lib.create_series(title='Weekly Study Notes', description='Recurring community lessons')
    assert series['id'].startswith('series_')
    assert 'reading_list' not in series and 'term' not in series

    course_project = lib.create_project(title='Midterm Paper', course_id=course['id'])
    series_project = lib.create_project(title='Session 4 Notes', series_id=series['id'])
    standalone_project = lib.create_project(title='Independent Essay', description='Standalone work')

    assert course_project['parent_type'] == 'course'
    assert course_project['parent_id'] == course['id']
    assert course_project['parent_title'] == 'Scripture and Interpretation'
    assert course_project['parent_term'] == 'Spring 2027'
    assert course_project['course_ai_policy'] == 'Course AI policy text.'

    assert series_project['parent_type'] == 'series'
    assert series_project['parent_id'] == series['id']
    assert series_project['parent_title'] == 'Weekly Study Notes'

    assert standalone_project['parent_type'] is None
    assert standalone_project['parent_id'] is None

    assert [p['id'] for p in lib.list_projects(course_id=course['id'])] == [course_project['id']]
    assert [p['id'] for p in lib.list_projects(series_id=series['id'])] == [series_project['id']]
    assert [p['id'] for p in lib.list_projects(standalone=True)] == [standalone_project['id']]

    # Archiving parent preserves existing child projects while blocking new attachments.
    lib.archive_course(course['id'])
    fetched = lib.project(course_project['id'])
    assert fetched['parent_archived'] is True
    assert fetched['archived'] is False
    with pytest.raises(ValueError, match='archived course'):
        lib.create_project(title='Late Paper', course_id=course['id'])

    lib.rename_series(series['id'], 'Sunday Study Notes')
    assert lib.project(series_project['id'])['parent_title'] == 'Sunday Study Notes'
    lib.archive_series(series['id'])
    assert lib.list_series() == []
    assert lib.project(series_project['id'])['parent_archived'] is True

    lib.rename_project(standalone_project['id'], 'Revised Essay')
    assert lib.project(standalone_project['id'])['title'] == 'Revised Essay'
    lib.archive_project(standalone_project['id'])
    assert standalone_project['id'] not in [p['id'] for p in lib.list_projects()]
    assert standalone_project['id'] in [p['id'] for p in lib.list_projects(include_archived=True)]


def test_validation_and_corrupt_store_guards(tmp_path):
    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Spring 2027', title='Ethics')
    series = lib.create_series(title='Study')

    with pytest.raises(ValueError, match='Course term is required'):
        lib.create_course(term='   ', title='Valid')
    with pytest.raises(ValueError, match='control characters'):
        lib.create_course(term='Spring\n2027', title='Valid')
    with pytest.raises(ValueError, match='required.*recommended'):
        lib.add_course_reading(course['id'], title='Book', requirement='optional')
    with pytest.raises(ValueError, match='not both'):
        lib.create_project(title='Ambiguous', course_id=course['id'], series_id=series['id'])
    with pytest.raises(ValueError, match='existing course'):
        lib.create_project(title='Orphan', course_id='course_missing')
    with pytest.raises(ValueError, match='at most one'):
        lib.list_projects(course_id=course['id'], standalone=True)
    with pytest.raises(ProjectNotFoundError):
        lib.course('course_missing')
    with pytest.raises(ProjectNotFoundError):
        lib.series('series_missing')
    with pytest.raises(ProjectNotFoundError):
        lib.project('project_missing')
    with pytest.raises(ProjectNotFoundError):
        lib.remove_course_reading(course['id'], 'reading_missing')
    with pytest.raises(ValueError, match=str(MAX_READINGS_PER_COURSE)):
        lib.create_course(
            term='Spring 2027',
            title='Too Many',
            reading_list=[{'title': f'Book {i}'} for i in range(MAX_READINGS_PER_COURSE + 1)],
        )

    # Negative boundary tests: corrupted store shapes fail explicitly.
    (lib.state / STORE_FILENAME).write_text(json.dumps({'courses': ['not-a-dict']}), encoding='utf-8')
    with pytest.raises(ValueError, match='JSON object'):
        lib.list_courses()

    (lib.state / STORE_FILENAME).write_text(
        json.dumps({'courses': {'course_broken': {'title': 'Missing id and term'}}}),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='missing required fields'):
        lib.list_courses()

    (lib.state / STORE_FILENAME).write_text(
        json.dumps({
            'courses': {
                'course_bad_reading': {
                    'id': 'course_bad_reading',
                    'term': 'Spring 2027',
                    'title': 'Bad Reading',
                    'reading_list': [{'id': 'reading_1'}],
                },
            },
        }),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='valid reading objects'):
        lib.list_courses()

    (lib.state / STORE_FILENAME).write_text(
        json.dumps({
            'projects': {
                'project_bad_parent': {
                    'id': 'project_bad_parent',
                    'title': 'Corrupt Parent',
                    'course_id': ['bad'],
                },
            },
        }),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='must be text'):
        lib.list_projects()

    (lib.state / STORE_FILENAME).write_text(
        json.dumps({
            'projects': {
                'project_dual_parent': {
                    'id': 'project_dual_parent',
                    'title': 'Dual Parent',
                    'course_id': 'course_1',
                    'series_id': 'series_1',
                },
            },
        }),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='both a course and a series'):
        lib.list_projects()

    (lib.state / STORE_FILENAME).write_text(
        json.dumps({
            'courses': {
                'course_bad_opt': {
                    'id': 'course_bad_opt',
                    'term': 'Spring 2027',
                    'title': 'Bad Optional Field',
                    'ai_policy': 123,
                },
            },
        }),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='must be text'):
        lib.list_courses()

    (lib.state / STORE_FILENAME).write_text(
        json.dumps({
            'courses': {
                'course_bad_reading_req': {
                    'id': 'course_bad_reading_req',
                    'term': 'Spring 2027',
                    'title': 'Bad Requirement',
                    'reading_list': [{'id': 'reading_1', 'title': 'Book', 'author': ['not-str']}],
                },
            },
        }),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='must be text'):
        lib.list_courses()


def test_usage_events_link_project_identity_and_keep_legacy_labels_readable(tmp_path):
    lib, work_id, units = unit_book(tmp_path)
    unit_id = next(u['id'] for u in units if u['title'] == 'Chapter 1')
    reading = lib.read_unit(unit_id)
    block = next(b for b in reading['blocks'] if 'naïve café' in b['text'])
    start = block['text'].index('naïve')
    saved_selection = create_selection(lib, unit_id, [{'block_id': block['id'], 'start': start, 'end': start + 10}])

    # Seed a legacy free-text event directly in usage.jsonl (legacy free-text format).
    append_jsonl(lib.state / 'usage.jsonl', {
        'id': 'use_legacy_001',
        'kind': 'used',
        'work_id': work_id,
        'project': 'legacy-series:2026-10-01',
        'evidence': 'Legacy structured import note',
        'created_at': '2026-10-01T12:00:00+00:00',
    })

    course = lib.create_course(term='Spring 2027', title='Hermeneutics')
    project = lib.create_project(title='Exegesis Draft', course_id=course['id'])

    # New research-use events carry project_id and reject spoofed/unknown/archived IDs.
    recorded = record_target_usage(lib, 'selection', saved_selection['id'], {
        'kind': 'used',
        'purpose': 'class-prep',
        'project_id': project['id'],
        'notes': 'Quoted exact phrase.',
    })
    assert recorded['project_id'] == project['id']
    assert recorded['project_summary']['title'] == 'Exegesis Draft'
    assert recorded['project_summary']['parent_title'] == 'Hermeneutics'
    assert 'project' not in recorded

    # On disk, usage.jsonl stores stable project_id without denormalized summary fields.
    raw_lines = [json.loads(line) for line in (lib.state / 'usage.jsonl').read_text().splitlines()]
    raw_new = next(line for line in raw_lines if line['id'] == recorded['id'])
    assert raw_new['project_id'] == project['id']
    assert 'project_summary' not in raw_new
    assert 'legacy_project_label' not in raw_new

    # Renaming the project and course updates resolved summaries automatically via stable project_id.
    lib.rename_course(course['id'], 'Biblical Hermeneutics')
    lib.rename_project(project['id'], 'Final Exegesis Paper')

    all_events = lib.usage(limit=50)
    by_id = {event['id']: event for event in all_events}
    assert by_id[recorded['id']]['project_id'] == project['id']
    assert by_id[recorded['id']]['project_summary']['title'] == 'Final Exegesis Paper'
    assert by_id[recorded['id']]['project_summary']['parent_title'] == 'Biblical Hermeneutics'

    # Legacy event remains readable with its original label untouched.
    legacy = by_id['use_legacy_001']
    assert 'project_id' not in legacy
    assert legacy['project'] == 'legacy-series:2026-10-01'
    assert legacy['legacy_project_label'] == 'legacy-series:2026-10-01'

    # Project-filtered listing returns only events for that project.
    filtered = lib.usage(limit=50, project_id=project['id'])
    assert [e['id'] for e in filtered] == [recorded['id']]

    # Unknown or archived project IDs are rejected for new events.
    with pytest.raises(ValueError, match='Unknown project'):
        lib.record_usage({'kind': 'inspected', 'project_id': 'project_unknown', 'evidence': 'Checked.'})

    lib.archive_project(project['id'])
    with pytest.raises(ValueError, match='archived project'):
        lib.record_usage({'kind': 'inspected', 'project_id': project['id'], 'evidence': 'Checked.'})

    # Idempotent replay of an existing event ID still returns duplicate after archiving.
    replay = lib.record_usage({'id': recorded['id'], 'kind': 'used', 'project_id': project['id'], 'evidence': 'Replay.'})
    assert replay['duplicate'] is True
    assert replay['project_summary']['archived'] is True


def test_private_records_survive_rebuild_compaction_and_backup_restore(tmp_path):
    root = tmp_path / 'books'
    path = docx(root / 'Fixture' / 'Source.docx', [('Heading1', 'Chapter 1'), 'Copper birds by the river.'])
    lib = seed(root, [{'title': 'River Notes', 'author': 'J. Author', 'paths': [path]}])

    course = lib.create_course(
        term='Spring 2027',
        title='Theology Seminar',
        ai_policy='Keep timestamped work records.',
        reading_list=[{'title': 'River Notes', 'author': 'J. Author', 'edition': '1st', 'isbn': '978-0-00-000010-2', 'requirement': 'required'}],
    )
    series = lib.create_series(title='Study Circle')
    project = lib.create_project(title='Seminar Paper', course_id=course['id'])
    hit = lib.search('copper birds', engine='exact')['direct'][0]
    lib.record_usage({'kind': 'selected', 'passage_id': hit['id'], 'work_id': hit['work_id'], 'project_id': project['id'], 'evidence': 'Selected for seminar.'})

    # Full rebuild and storage compaction must preserve projects.json and usage.jsonl.
    lib.sync(rebuild=True, semantic=False)
    storage(lib, compact=True)

    assert lib.course(course['id'])['ai_policy'] == 'Keep timestamped work records.'
    assert len(lib.course(course['id'])['reading_list']) == 1
    assert lib.series(series['id'])['title'] == 'Study Circle'
    assert lib.project(project['id'])['title'] == 'Seminar Paper'
    assert lib.usage(project_id=project['id'])[0]['project_id'] == project['id']

    # Simulating a `.library` backup and restore preserves every private record.
    backup_root = tmp_path / 'restored-books'
    shutil.copytree(root, backup_root)
    restored = Library(backup_root)
    assert restored.course(course['id'])['title'] == 'Theology Seminar'
    assert restored.course(course['id'])['reading_list'][0]['isbn'] == '978-0-00-000010-2'
    assert restored.series(series['id'])['title'] == 'Study Circle'
    assert restored.project(project['id'])['parent_id'] == course['id']
    assert restored.usage(project_id=project['id'])[0]['project_summary']['title'] == 'Seminar Paper'


def test_malformed_projects_store_does_not_block_exact_search_or_unlinked_usage(tmp_path, monkeypatch):
    root = tmp_path / 'books'
    path = docx(root / 'Fixture' / 'Searchable.docx', [('Heading1', 'Chapter 1'), 'Lantern light across the harbor water.'])
    lib = seed(root, [{'title': 'Harbor Text', 'author': 'R. Writer', 'paths': [path]}])

    project = lib.create_project(title='Active Study')
    hit = lib.search('lantern light', engine='exact')['direct'][0]
    linked = lib.record_usage({
        'id': 'use_linked_ok',
        'kind': 'used',
        'passage_id': hit['id'],
        'work_id': hit['work_id'],
        'project_id': project['id'],
        'evidence': 'Recorded while store was valid.',
    })
    legacy = lib.record_usage({
        'id': 'use_legacy_ok',
        'kind': 'inspected',
        'passage_id': hit['id'],
        'work_id': hit['work_id'],
        'destination': 'Legacy seminar note',
        'evidence': 'Recorded without project_id.',
    })

    # Corrupt projects.json with an invalid course reading_list.
    (lib.state / 'projects.json').write_text(
        json.dumps({
            'schema_version': 1,
            'courses': {'course_bad': {'id': 'course_bad', 'term': 'Fall 2026', 'title': 'Broken', 'reading_list': 'not-a-list'}},
            'series': {},
            'projects': {},
        }),
        encoding='utf-8',
    )

    # Exact search still succeeds even though usage.jsonl has a linked row and projects.json is malformed.
    result = lib.search('lantern light', engine='exact')
    assert len(result['direct']) == 1

    # usage() preserves stored project_id without fabricating a missing summary.
    events = {e['id']: e for e in lib.usage(limit=50)}
    assert events[linked['id']]['project_id'] == project['id']
    assert 'project_summary' not in events[linked['id']]
    assert events[legacy['id']]['legacy_project_label'] == 'Legacy seminar note'

    # Unlinked appends and duplicate acknowledgements (both legacy and linked) succeed.
    unlinked_new = lib.record_usage({
        'kind': 'selected',
        'passage_id': hit['id'],
        'work_id': hit['work_id'],
        'destination': 'Fresh legacy import label',
        'evidence': 'Recorded while projects store is malformed.',
    })
    assert 'project_id' not in unlinked_new
    assert unlinked_new['legacy_project_label'] == 'Fresh legacy import label'

    dup_legacy = lib.record_usage({'id': legacy['id'], 'kind': 'inspected', 'evidence': 'Replay legacy.'})
    assert dup_legacy['duplicate'] is True
    assert dup_legacy['legacy_project_label'] == 'Legacy seminar note'

    dup_linked = lib.record_usage({'id': linked['id'], 'kind': 'used', 'project_id': project['id'], 'evidence': 'Replay linked.'})
    assert dup_linked['duplicate'] is True
    assert dup_linked['project_id'] == project['id']
    assert 'project_summary' not in dup_linked

    # New linked writes and project management remain strictly validated.
    with pytest.raises(ValueError, match='reading_list'):
        lib.record_usage({
            'kind': 'used',
            'passage_id': hit['id'],
            'work_id': hit['work_id'],
            'project_id': project['id'],
            'evidence': 'Should fail strictly.',
        })
    with pytest.raises(ValueError, match='reading_list'):
        lib.list_projects()

    # Empty or legacy-only usage logs must not even attempt to load projects.json.
    import book_library.projects as projects_mod
    (lib.state / 'usage.jsonl').write_text(
        json.dumps({'id': 'use_only_legacy', 'kind': 'inspected', 'destination': 'Old note', 'evidence': 'Legacy only.'}) + '\n',
        encoding='utf-8',
    )
    called = False

    def fail_if_called(_lib):
        nonlocal called
        called = True
        raise AssertionError('load_store should not be called when no row has project_id')

    monkeypatch.setattr(projects_mod, 'load_store', fail_if_called)
    assert lib.usage(limit=50)[0]['legacy_project_label'] == 'Old note'
    assert lib.search('lantern light', engine='exact')['direct']
    assert lib.record_usage({'id': 'use_only_legacy', 'kind': 'inspected', 'evidence': 'Dup.'})['duplicate'] is True
    assert lib.record_usage({'kind': 'inspected', 'destination': 'Another legacy', 'evidence': 'No project.'})['legacy_project_label'] == 'Another legacy'
    assert called is False
