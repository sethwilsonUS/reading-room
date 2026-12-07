"""Durable private Courses, Projects, Series migration safety net, and project-linked research use."""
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


def test_course_and_project_hierarchy_rename_and_archive(tmp_path):
    lib = Library(tmp_path / 'books')
    course = lib.create_course(
        term='Spring 2027',
        title='Scripture and Interpretation',
        ai_policy='Course AI policy text.',
    )

    course_project = lib.create_project(title='Midterm Paper', course_id=course['id'])
    standalone_project = lib.create_project(title='Independent Essay', description='Standalone work')

    assert course_project['parent_type'] == 'course'
    assert course_project['parent_id'] == course['id']
    assert course_project['parent_title'] == 'Scripture and Interpretation'
    assert course_project['parent_term'] == 'Spring 2027'
    assert course_project['course_ai_policy'] == 'Course AI policy text.'

    assert standalone_project['parent_type'] is None
    assert standalone_project['parent_id'] is None
    assert 'series_id' not in standalone_project

    assert [p['id'] for p in lib.list_projects(course_id=course['id'])] == [course_project['id']]
    assert [p['id'] for p in lib.list_projects(standalone=True)] == [standalone_project['id']]

    # Archiving parent preserves existing child projects while blocking new attachments.
    lib.archive_course(course['id'])
    fetched = lib.project(course_project['id'])
    assert fetched['parent_archived'] is True
    assert fetched['archived'] is False
    with pytest.raises(ValueError, match='archived course'):
        lib.create_project(title='Late Paper', course_id=course['id'])

    lib.rename_project(standalone_project['id'], 'Revised Essay')
    assert lib.project(standalone_project['id'])['title'] == 'Revised Essay'
    lib.archive_project(standalone_project['id'])
    assert standalone_project['id'] not in [p['id'] for p in lib.list_projects()]
    assert standalone_project['id'] in [p['id'] for p in lib.list_projects(include_archived=True)]

    raw_store = json.loads((lib.state / STORE_FILENAME).read_text(encoding='utf-8'))
    assert 'series' not in raw_store
    for proj in raw_store['projects'].values():
        assert 'series_id' not in proj


def test_validation_and_corrupt_store_guards(tmp_path):
    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Spring 2027', title='Ethics')

    with pytest.raises(ValueError, match='Course term is required'):
        lib.create_course(term='   ', title='Valid')
    with pytest.raises(ValueError, match='control characters'):
        lib.create_course(term='Spring\n2027', title='Valid')
    with pytest.raises(ValueError, match='required.*recommended'):
        lib.add_course_reading(course['id'], title='Book', requirement='optional')
    with pytest.raises(ValueError, match='existing course'):
        lib.create_project(title='Orphan', course_id='course_missing')
    with pytest.raises(ValueError, match='at most one'):
        lib.list_projects(course_id=course['id'], standalone=True)
    with pytest.raises(ProjectNotFoundError):
        lib.course('course_missing')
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
    project = lib.create_project(title='Seminar Paper', course_id=course['id'])
    hit = lib.search('copper birds', engine='exact')['direct'][0]
    lib.record_usage({'kind': 'selected', 'passage_id': hit['id'], 'work_id': hit['work_id'], 'project_id': project['id'], 'evidence': 'Selected for seminar.'})

    # Full rebuild and storage compaction must preserve projects.json and usage.jsonl.
    lib.sync(rebuild=True, semantic=False)
    storage(lib, compact=True)

    assert lib.course(course['id'])['ai_policy'] == 'Keep timestamped work records.'
    assert len(lib.course(course['id'])['reading_list']) == 1
    assert lib.project(project['id'])['title'] == 'Seminar Paper'
    assert lib.usage(project_id=project['id'])[0]['project_id'] == project['id']

    # Simulating a `.library` backup and restore preserves every private record.
    backup_root = tmp_path / 'restored-books'
    shutil.copytree(root, backup_root)
    restored = Library(backup_root)
    assert restored.course(course['id'])['title'] == 'Theology Seminar'
    assert restored.course(course['id'])['reading_list'][0]['isbn'] == '978-0-00-000010-2'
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


def _seed_legacy_series_store(lib: Library) -> dict[str, str]:
    """Write a synthetic older projects.json containing Series records and seed valid work-record chains."""
    from book_library.work_record import Actor
    from book_library.work_records import work_record_store

    lib.state.mkdir(parents=True, exist_ok=True)
    legacy_store = {
        'schema_version': 1,
        'courses': {
            'course_01': {
                'id': 'course_01',
                'term': 'Spring 2027',
                'title': 'Ethics Seminar',
                'ai_policy': 'Keep a work record.',
                'reading_list': [],
                'archived': False,
                'archived_at': None,
                'created_at': '2026-09-01T00:00:00+00:00',
                'updated_at': '2026-09-01T00:00:00+00:00',
            },
        },
        'series': {
            'series_on': {
                'id': 'series_on',
                'title': 'Weekly Study',
                'description': 'Recurring community notes.',
                'work_record_enabled': True,
                'archived': False,
                'archived_at': None,
                'created_at': '2026-09-01T00:00:00+00:00',
                'updated_at': '2026-09-01T00:00:00+00:00',
            },
            'series_off': {
                'id': 'series_off',
                'title': 'Reading Circle',
                'description': 'Casual reading.',
                'work_record_enabled': False,
                'archived': False,
                'archived_at': None,
                'created_at': '2026-09-01T00:00:00+00:00',
                'updated_at': '2026-09-01T00:00:00+00:00',
            },
            'series_empty': {
                'id': 'series_empty',
                'title': 'Unused Group',
                'description': '',
                'work_record_enabled': False,
                'archived': True,
                'archived_at': '2026-09-05T00:00:00+00:00',
                'created_at': '2026-09-01T00:00:00+00:00',
                'updated_at': '2026-09-05T00:00:00+00:00',
            },
        },
        'projects': {
            'proj_inherited_on': {
                'id': 'proj_inherited_on',
                'title': 'Lesson Four',
                'description': 'Prepared outline for workshop.',
                'course_id': None,
                'series_id': 'series_on',
                'ai_policy': '',
                'work_record_enabled': None,
                'archived': False,
                'archived_at': None,
                'created_at': '2026-09-02T00:00:00+00:00',
                'updated_at': '2026-09-02T00:00:00+00:00',
            },
            'proj_explicit_off': {
                'id': 'proj_explicit_off',
                'title': 'Lesson Five',
                'description': '',
                'course_id': None,
                'series_id': 'series_on',
                'ai_policy': '',
                'work_record_enabled': False,
                'archived': False,
                'archived_at': None,
                'created_at': '2026-09-03T00:00:00+00:00',
                'updated_at': '2026-09-03T00:00:00+00:00',
            },
            'proj_inherited_off': {
                'id': 'proj_inherited_off',
                'title': 'Circle Notes',
                'description': '',
                'course_id': None,
                'series_id': 'series_off',
                'ai_policy': '',
                'work_record_enabled': None,
                'archived': False,
                'archived_at': None,
                'created_at': '2026-09-04T00:00:00+00:00',
                'updated_at': '2026-09-04T00:00:00+00:00',
            },
            'proj_explicit_on': {
                'id': 'proj_explicit_on',
                'title': 'Circle Deep Dive',
                'description': 'Existing details.',
                'course_id': None,
                'series_id': 'series_off',
                'ai_policy': '',
                'work_record_enabled': True,
                'archived': False,
                'archived_at': None,
                'created_at': '2026-09-04T00:00:00+00:00',
                'updated_at': '2026-09-04T00:00:00+00:00',
            },
            'proj_course': {
                'id': 'proj_course',
                'title': 'Midterm Essay',
                'description': 'Course paper.',
                'course_id': 'course_01',
                'series_id': None,
                'ai_policy': '',
                'work_record_enabled': None,
                'archived': False,
                'archived_at': None,
                'created_at': '2026-09-04T00:00:00+00:00',
                'updated_at': '2026-09-04T00:00:00+00:00',
            },
        },
        'updated_at': '2026-09-05T00:00:00+00:00',
    }
    (lib.state / STORE_FILENAME).write_text(json.dumps(legacy_store, indent=2), encoding='utf-8')

    wr_store = work_record_store(lib)
    for pid, note in (
        ('proj_inherited_on', 'Checked synthetic notes for Lesson Four.'),
        ('proj_explicit_on', 'Checked synthetic notes for Circle Deep Dive.'),
    ):
        wr_store.append(
            pid,
            actor=Actor.user(),
            entry_type='work_record_enabled',
            category='record_event',
            producer='reading_room',
            summary='Enabled Project work record.',
            details={'enabled': True, 'source': 'series_default'},
        )
        wr_store.append(
            pid,
            actor=Actor.user(),
            entry_type='note',
            category='author_work',
            producer='reading_room',
            summary=note,
            details={'note': note},
        )
    return {
        'inherited_on': 'proj_inherited_on',
        'explicit_off': 'proj_explicit_off',
        'inherited_off': 'proj_inherited_off',
        'explicit_on': 'proj_explicit_on',
        'course': 'proj_course',
    }


def test_series_migration_safety_net_preserves_settings_notes_and_work_records_idempotently(tmp_path):
    from book_library.agent_checkpoint import build_agent_context
    from book_library.projects import validate_store_data

    lib = Library(tmp_path / 'books')
    ids = _seed_legacy_series_store(lib)
    store_path = lib.state / STORE_FILENAME
    raw_before = store_path.read_bytes()

    # Store validator reads older Series stores cleanly.
    validated = validate_store_data(json.loads(raw_before.decode('utf-8')))
    assert 'series' in validated and 'series_on' in validated['series']

    # Verify work-record files & hash chains BEFORE migration.
    wr_before_files: dict[str, dict[str, bytes]] = {}
    verifications_before: dict[str, dict[str, object]] = {}
    for key in ('inherited_on', 'explicit_on'):
        pid = ids[key]
        ver = lib.verify_work_record(pid)
        assert ver['valid'] is True
        assert ver['entry_count'] == 2
        verifications_before[pid] = ver
        rec_dir = lib.state / 'work-records' / pid
        wr_before_files[pid] = {
            p.name: p.read_bytes()
            for p in sorted(rec_dir.iterdir())
            if p.is_file()
        }

    # Read-only open BEFORE migration does not mutate disk, projects legacy Series items cleanly as standalone,
    # preserves inherited work-record state, and emits zero Series metadata in Agent CLI context.
    pre_list = {p['id']: p for p in lib.list_projects(include_archived=True)}
    assert store_path.read_bytes() == raw_before
    assert pre_list[ids['inherited_on']]['parent_type'] is None
    assert pre_list[ids['inherited_on']]['work_record_enabled'] is True
    assert pre_list[ids['inherited_on']]['work_record_source'] == 'project'
    assert 'Formerly in series: Weekly Study' in pre_list[ids['inherited_on']]['description']
    assert 'Prepared outline for workshop.' in pre_list[ids['inherited_on']]['description']
    assert 'series_id' not in pre_list[ids['inherited_on']]
    assert ids['inherited_on'] in [p['id'] for p in lib.list_projects(standalone=True)]

    agent_ctx = build_agent_context(lib, project_id=ids['inherited_on'], agent_name='codex')
    assert agent_ctx['project']['parent_type'] is None
    assert agent_ctx['project']['work_record_enabled'] is True
    assert agent_ctx['project']['work_record_source'] == 'project'
    assert 'Formerly in series: Weekly Study' in agent_ctx['project']['description']
    assert 'series' not in json.dumps({k: v for k, v in agent_ctx['project'].items() if k != 'description'}).lower()

    # Run explicit migration safety net.
    result = lib.migrate_series()
    assert result['migrated'] is True
    assert result['store_existed'] is True
    assert result['series_removed'] == 3
    assert result['projects_migrated'] == 4

    # Disk store no longer contains any Series section or series_id fields.
    migrated_raw = json.loads(store_path.read_text(encoding='utf-8'))
    assert 'series' not in migrated_raw
    for proj_rec in migrated_raw['projects'].values():
        assert 'series_id' not in proj_rec

    # Every formerly-in-series project is now standalone with explicit effective work_record_enabled
    # and an append-only "Formerly in series: <title>" note.
    assert migrated_raw['projects'][ids['inherited_on']]['course_id'] is None
    assert migrated_raw['projects'][ids['inherited_on']]['work_record_enabled'] is True
    assert migrated_raw['projects'][ids['inherited_on']]['description'] == (
        'Prepared outline for workshop.\n\nFormerly in series: Weekly Study'
    )

    assert migrated_raw['projects'][ids['explicit_off']]['work_record_enabled'] is False
    assert migrated_raw['projects'][ids['explicit_off']]['description'] == 'Formerly in series: Weekly Study'

    assert migrated_raw['projects'][ids['inherited_off']]['work_record_enabled'] is False
    assert migrated_raw['projects'][ids['inherited_off']]['description'] == 'Formerly in series: Reading Circle'

    assert migrated_raw['projects'][ids['explicit_on']]['work_record_enabled'] is True
    assert migrated_raw['projects'][ids['explicit_on']]['description'] == (
        'Existing details.\n\nFormerly in series: Reading Circle'
    )

    # Course project stays attached to its course with unchanged description and course default.
    assert migrated_raw['projects'][ids['course']]['course_id'] == 'course_01'
    assert migrated_raw['projects'][ids['course']]['description'] == 'Course paper.'
    assert migrated_raw['projects'][ids['course']]['work_record_enabled'] is None

    # Work-record files are byte-for-byte untouched and hash chains verify identically after migration.
    for key in ('inherited_on', 'explicit_on'):
        pid = ids[key]
        ver_after = lib.verify_work_record(pid)
        assert ver_after['valid'] is True
        assert ver_after['head_seq'] == verifications_before[pid]['head_seq']
        assert ver_after['head_hash'] == verifications_before[pid]['head_hash']
        rec_dir = lib.state / 'work-records' / pid
        wr_after_files = {
            p.name: p.read_bytes()
            for p in sorted(rec_dir.iterdir())
            if p.is_file()
        }
        assert wr_after_files == wr_before_files[pid]

    # Re-running migration is strictly idempotent (byte-for-byte no-op, no duplicate notes).
    migrated_bytes = store_path.read_bytes()
    second = lib.migrate_series()
    assert second == {
        'migrated': False,
        'store_existed': True,
        'series_removed': 0,
        'projects_migrated': 0,
        'migrated_projects': [],
        'archive_filename': None,
    }
    assert store_path.read_bytes() == migrated_bytes
    assert lib.project(ids['inherited_on'])['description'].count('Formerly in series:') == 1


def test_series_migration_empty_library_and_write_path_never_writes_series(tmp_path):
    # Empty library: no projects.json created, clean no-op.
    empty_lib = Library(tmp_path / 'empty-books')
    empty_result = empty_lib.migrate_series()
    assert empty_result == {
        'migrated': False,
        'store_existed': False,
        'series_removed': 0,
        'projects_migrated': 0,
        'migrated_projects': [],
        'archive_filename': None,
    }
    assert not (empty_lib.state / STORE_FILENAME).exists()

    # Mutating an unmigrated older store migrates Series safely and never writes Series back.
    legacy_lib = Library(tmp_path / 'legacy-write-books')
    ids = _seed_legacy_series_store(legacy_lib)
    updated = legacy_lib.update_project(ids['inherited_on'], title='Lesson Four (Updated)')
    assert updated['title'] == 'Lesson Four (Updated)'
    assert updated['work_record_enabled'] is True
    assert 'Formerly in series: Weekly Study' in updated['description']
    # Work record chain stays intact with zero spurious enable/disable entries added by the rename.
    assert legacy_lib.verify_work_record(ids['inherited_on'])['entry_count'] == 2
    saved = json.loads((legacy_lib.state / STORE_FILENAME).read_text(encoding='utf-8'))
    assert 'series' not in saved
    assert all('series_id' not in p for p in saved['projects'].values())

    # Toggling assistive-tech disclosure on an unmigrated Series store also preserves inherited settings.
    disclosure_lib = Library(tmp_path / 'legacy-disclosure-books')
    d_ids = _seed_legacy_series_store(disclosure_lib)
    toggled = disclosure_lib.set_project_assistive_technology_disclosure(d_ids['inherited_on'], enabled=True)
    assert toggled['work_record_enabled'] is True
    assert 'Formerly in series: Weekly Study' in toggled['description']
    saved_d = json.loads((disclosure_lib.state / STORE_FILENAME).read_text(encoding='utf-8'))
    assert 'series' not in saved_d
    assert saved_d['projects'][d_ids['inherited_on']]['work_record_enabled'] is True


def test_store_validator_still_rejects_corrupt_legacy_series_records(tmp_path):
    lib = Library(tmp_path / 'books')
    lib.state.mkdir(parents=True, exist_ok=True)
    # Missing referenced series fails closed.
    (lib.state / STORE_FILENAME).write_text(
        json.dumps({
            'schema_version': 1,
            'courses': {},
            'series': {},
            'projects': {
                'proj_orphan': {
                    'id': 'proj_orphan',
                    'title': 'Orphan',
                    'series_id': 'series_missing',
                },
            },
        }),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='missing series'):
        lib.list_projects()

    # Non-boolean Series work_record_enabled fails closed.
    (lib.state / STORE_FILENAME).write_text(
        json.dumps({
            'schema_version': 1,
            'courses': {},
            'series': {
                'series_bad': {
                    'id': 'series_bad',
                    'title': 'Bad Series',
                    'work_record_enabled': 'yes',
                },
            },
            'projects': {},
        }),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='non-boolean work_record_enabled'):
        lib.list_projects()


def test_series_migration_preserves_near_max_description_and_pending_course_move(tmp_path):
    """Near-MAX_DESCRIPTION notes remain editable on other fields after migration, and crashed Series->Course moves preserve course_default."""
    from book_library.projects import MAX_DESCRIPTION, migrate_series_store

    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Spring 2027', title='Destination Seminar')
    store_path = lib.state / STORE_FILENAME
    store = json.loads(store_path.read_text(encoding='utf-8'))
    long_note = 'A' * (MAX_DESCRIPTION - 5)
    store['series'] = {
        'series_legacy': {
            'id': 'series_legacy',
            'title': 'Long Note Study',
            'description': '',
            'work_record_enabled': False,
            'archived': False,
            'created_at': '2026-10-01T12:00:00+00:00',
            'updated_at': '2026-10-01T12:00:00+00:00',
        },
    }
    store['projects']['proj_long'] = {
        'id': 'proj_long',
        'title': 'Long Note Project',
        'description': long_note,
        'course_id': None,
        'series_id': 'series_legacy',
        'ai_policy': '',
        'work_record_enabled': None,
        'archived': False,
        'created_at': '2026-10-01T12:05:00+00:00',
        'updated_at': '2026-10-01T12:05:00+00:00',
    }
    store['projects']['proj_moving'] = {
        'id': 'proj_moving',
        'title': 'Moving To Course',
        'description': '',
        'course_id': None,
        'series_id': 'series_legacy',
        'ai_policy': '',
        'work_record_enabled': None,
        'work_record_pending_event': {
            'entry_id': 'wre_move_to_course_1',
            'entry_type': 'work_record_enabled',
            'producer': 'reading_room',
            'summary': 'Enabled Project work record (Course default).',
            'details': {'enabled': True, 'source': 'course_default'},
            'target_updates': {
                'course_id': course['id'],
                'series_id': None,
            },
        },
        'archived': False,
        'created_at': '2026-10-01T12:06:00+00:00',
        'updated_at': '2026-10-01T12:06:00+00:00',
    }
    store_path.write_text(json.dumps(store, indent=2) + '\n', encoding='utf-8')

    # Trigger migration via a sibling write so _migrate_series_store_in_memory runs while proj_moving still has its pending move.
    lib.create_project(title='Unrelated Sibling')
    migrated_long = lib.project('proj_long')
    assert migrated_long['description'].startswith(long_note)
    assert 'Formerly in series: Long Note Study' in migrated_long['description']
    # Saving another field while passing back the unchanged migrated description succeeds without truncating.
    renamed = lib.update_project('proj_long', title='Long Note Renamed', description=migrated_long['description'])
    assert renamed['title'] == 'Long Note Renamed'
    assert renamed['description'] == migrated_long['description']
    # Editing the description to a new over-limit string still enforces MAX_DESCRIPTION.
    with pytest.raises(ValueError, match='at most 4,000'):
        lib.update_project('proj_long', description=migrated_long['description'] + ' extra')

    # Flushing proj_moving's pending Course move keeps course_default (ON) matching its recorded work_record_enabled entry!
    flushed = lib.update_project('proj_moving', title='Moved To Course')
    assert flushed['parent_type'] == 'course'
    assert flushed['course_id'] == course['id']
    assert flushed['work_record_enabled'] is True
    assert flushed['work_record_source'] == 'course_default'
    assert lib.verify_work_record('proj_moving')['valid'] is True
    assert migrate_series_store(lib)['migrated'] is False


def test_series_migration_archives_authored_series_and_handles_pending_governance_without_touching_work_records(tmp_path):
    """Series migration archives authored descriptions/childless Series at 0o600, translates pending governance accurately, and never touches work-record files."""
    import os
    import stat
    from book_library.projects import LEGACY_SERIES_ARCHIVE_FILENAME, migrate_series_store

    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Spring 2027', title='Ethics Seminar')
    # Create a Course project with an intact work record AND a staged work_record_pending_delete.
    course_pending_del = lib.create_project(title='Pending Delete Course Paper', course_id=course['id'])
    wr_log_path = lib.state / 'work-records' / course_pending_del['id'] / 'entries.jsonl'
    wr_bytes_before = wr_log_path.read_bytes()
    course_to_series = lib.create_project(title='Moving Into Legacy Series', course_id=course['id'])

    store_path = lib.state / STORE_FILENAME
    store = json.loads(store_path.read_text(encoding='utf-8'))
    store['series'] = {
        'series_on': {
            'id': 'series_on',
            'title': 'Tracked Study',
            'description': 'Authored study overview that must not be lost.',
            'work_record_enabled': True,
            'archived': False,
            'created_at': '2026-10-01T12:00:00+00:00',
            'updated_at': '2026-10-01T12:00:00+00:00',
        },
        'series_off': {
            'id': 'series_off',
            'title': 'Quiet Workshop',
            'description': 'Informal workshop notes.',
            'work_record_enabled': False,
            'archived': False,
            'created_at': '2026-10-01T12:01:00+00:00',
            'updated_at': '2026-10-01T12:01:00+00:00',
        },
        'series_childless': {
            'id': 'series_childless',
            'title': 'Planned Essay Series',
            'description': 'Outline for future essays with no projects yet.',
            'work_record_enabled': False,
            'archived': False,
            'created_at': '2026-10-01T12:02:00+00:00',
            'updated_at': '2026-10-01T12:02:00+00:00',
        },
    }
    # Course project with unrelated pending delete — migrate_series_store must NEVER touch its work-record files!
    store['projects'][course_pending_del['id']]['work_record_pending_delete'] = {
        'requested_at': '2026-10-02T12:00:00+00:00',
        'target_generation': 1,
    }
    # Course project with crashed move into series_off (Finding #5 & #6: reported accurately, stays untouched on disk).
    store['projects'][course_to_series['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_course_to_series_1',
        'entry_type': 'work_record_disabled',
        'producer': 'reading_room',
        'summary': 'Paused Project work record.',
        'details': {'enabled': False, 'source': 'series_default'},
        'target_updates': {
            'course_id': None,
            'series_id': 'series_off',
        },
    }
    # Finding #1a: Series ON child inheriting True, crashed move to standalone (work_record_disabled staged).
    store['projects']['proj_series_to_standalone'] = {
        'id': 'proj_series_to_standalone',
        'title': 'Leaving Series ON',
        'description': 'Draft notes.',
        'course_id': None,
        'series_id': 'series_on',
        'ai_policy': '',
        'work_record_enabled': None,
        'work_record_pending_event': {
            'entry_id': 'wre_leave_series_on_1',
            'entry_type': 'work_record_disabled',
            'producer': 'reading_room',
            'summary': 'Paused Project work record.',
            'details': {'enabled': False, 'source': 'default'},
            'target_updates': {
                'course_id': None,
                'series_id': None,
            },
        },
        'archived': False,
        'created_at': '2026-10-01T12:05:00+00:00',
        'updated_at': '2026-10-01T12:05:00+00:00',
    }
    # Finding #1b: Series ON child with explicit opt-out (False), crashed reset back to Series default (work_record_enabled staged).
    store['projects']['proj_reset_to_series_on'] = {
        'id': 'proj_reset_to_series_on',
        'title': 'Rejoining Series Default',
        'description': '',
        'course_id': None,
        'series_id': 'series_on',
        'ai_policy': '',
        'work_record_enabled': False,
        'work_record_pending_event': {
            'entry_id': 'wre_reset_series_on_1',
            'entry_type': 'work_record_enabled',
            'producer': 'reading_room',
            'summary': 'Enabled Project work record.',
            'details': {'enabled': True, 'source': 'series_default'},
            'target_updates': {
                'work_record_enabled': None,
            },
        },
        'archived': False,
        'created_at': '2026-10-01T12:06:00+00:00',
        'updated_at': '2026-10-01T12:06:00+00:00',
    }
    # Finding #4: Legacy Series project with staged description edit (without series_id in target_updates).
    store['projects']['proj_staged_desc'] = {
        'id': 'proj_staged_desc',
        'title': 'Staged Description Edit',
        'description': 'Original notes.',
        'course_id': None,
        'series_id': 'series_on',
        'ai_policy': '',
        'work_record_enabled': None,
        'work_record_pending_event': {
            'entry_id': 'wre_staged_desc_1',
            'entry_type': 'work_record_disabled',
            'producer': 'reading_room',
            'summary': 'Paused Project work record.',
            'details': {'enabled': False, 'source': 'project'},
            'target_updates': {
                'work_record_enabled': False,
                'description': 'Edited notes before crash.',
            },
        },
        'archived': False,
        'created_at': '2026-10-01T12:07:00+00:00',
        'updated_at': '2026-10-01T12:07:00+00:00',
    }
    store_path.write_text(json.dumps(store, indent=2) + '\n', encoding='utf-8')

    result = migrate_series_store(lib)
    assert result['migrated'] is True
    assert result['series_removed'] == 3
    assert result['projects_migrated'] == 4  # 3 direct Series projects + 1 pending Course->Series move
    assert result['archive_filename'] == LEGACY_SERIES_ARCHIVE_FILENAME

    # Finding #3: Private append-only archive at 0o600 preserves authored Series descriptions & childless Series titles.
    archive_path = lib.state / LEGACY_SERIES_ARCHIVE_FILENAME
    assert archive_path.is_file()
    assert stat.S_IMODE(os.stat(archive_path).st_mode) == 0o600
    archive_data = json.loads(archive_path.read_text(encoding='utf-8'))
    assert len(archive_data['snapshots']) == 1
    archived_series = archive_data['snapshots'][0]['series']
    assert archived_series['series_on']['description'] == 'Authored study overview that must not be lost.'
    assert archived_series['series_childless']['title'] == 'Planned Essay Series'
    assert archived_series['series_childless']['description'] == 'Outline for future essays with no projects yet.'

    # Finding #5: migrate_series_store did NOT touch ANY work-record files or flush unrelated pending delete/events!
    assert wr_log_path.read_bytes() == wr_bytes_before
    persisted = json.loads(store_path.read_text(encoding='utf-8'))
    assert 'series' not in persisted
    assert persisted['projects'][course_pending_del['id']]['work_record_pending_delete'] is not None
    assert not (lib.state / 'work-records' / 'proj_series_to_standalone').exists()
    assert not (lib.state / 'work-records' / 'proj_reset_to_series_on').exists()
    assert not (lib.state / 'work-records' / 'proj_staged_desc').exists()

    # Finding #1a recovery: flushing proj_series_to_standalone appends work_record_disabled AND sets work_record_enabled=False.
    flushed_leave = lib.update_project('proj_series_to_standalone', title='Left Series Cleanly')
    assert flushed_leave['work_record_enabled'] is False
    assert 'Formerly in series: Tracked Study' in flushed_leave['description']
    assert lib.project_work_record('proj_series_to_standalone')['entries'][-1]['entry_type'] == 'work_record_disabled'

    # Finding #1b recovery: flushing proj_reset_to_series_on appends work_record_enabled AND sets work_record_enabled=True.
    flushed_rejoin = lib.update_project('proj_reset_to_series_on', title='Rejoined Default Cleanly')
    assert flushed_rejoin['work_record_enabled'] is True
    assert 'Formerly in series: Tracked Study' in flushed_rejoin['description']
    assert lib.project_work_record('proj_reset_to_series_on')['entries'][-1]['entry_type'] == 'work_record_enabled'

    # Finding #4 recovery: staged description edit keeps BOTH edited text AND "Formerly in series: Tracked Study"!
    flushed_desc = lib.update_project('proj_staged_desc', title='Staged Desc Flushed')
    assert flushed_desc['work_record_enabled'] is False
    assert 'Edited notes before crash.' in flushed_desc['description']
    assert 'Formerly in series: Tracked Study' in flushed_desc['description']

    # Finding #6 recovery: pending Course->Series move finishes as standalone OFF with "Formerly in series: Quiet Workshop".
    flushed_c2s = lib.update_project(course_to_series['id'], title='Course Moved Cleanly')
    assert flushed_c2s['parent_type'] is None
    assert flushed_c2s['work_record_enabled'] is False
    assert 'Formerly in series: Quiet Workshop' in flushed_c2s['description']

    # Finding #3 append-only/no-clobber check: re-migrating a second distinct legacy Series snapshot appends without clobbering snapshot #1.
    restored = json.loads(store_path.read_text(encoding='utf-8'))
    restored['series'] = {
        'series_second': {
            'id': 'series_second',
            'title': 'Second Restored Series',
            'description': 'Restored from older backup.',
            'work_record_enabled': False,
            'archived': False,
        },
    }
    store_path.write_text(json.dumps(restored, indent=2) + '\n', encoding='utf-8')
    res2 = migrate_series_store(lib)
    assert res2['migrated'] is True
    archive_after = json.loads(archive_path.read_text(encoding='utf-8'))
    assert len(archive_after['snapshots']) == 2
    assert 'series_childless' in archive_after['snapshots'][0]['series']
    assert 'series_second' in archive_after['snapshots'][1]['series']


def test_ordinary_project_writes_archive_legacy_series_before_removing_series_section(tmp_path):
    """Metadata-only update_project, projects.create_project, and disclosure toggle all archive legacy Series at 0o600 before removing series."""
    import os
    import stat
    from book_library import projects as projects_mod
    from book_library.projects import LEGACY_SERIES_ARCHIVE_FILENAME

    def _seed_store(subdir: str) -> Library:
        lib = Library(tmp_path / subdir)
        lib.state.mkdir(parents=True, exist_ok=True)
        (lib.state / STORE_FILENAME).write_text(
            json.dumps({
                'schema_version': 1,
                'courses': {},
                'series': {
                    'series_main': {
                        'id': 'series_main',
                        'title': 'Authored Series',
                        'description': 'Important authored series description.',
                        'work_record_enabled': True,
                        'archived': False,
                    },
                    'series_empty': {
                        'id': 'series_empty',
                        'title': 'Childless Series',
                        'description': 'No child projects yet.',
                        'work_record_enabled': False,
                        'archived': False,
                    },
                },
                'projects': {
                    'proj_1': {
                        'id': 'proj_1',
                        'title': 'Session One',
                        'description': 'Initial notes.',
                        'course_id': None,
                        'series_id': 'series_main',
                        'ai_policy': '',
                        'work_record_enabled': None,
                        'archived': False,
                    },
                },
            }, indent=2) + '\n',
            encoding='utf-8',
        )
        return lib

    # 1. Metadata-only update_project
    lib_upd = _seed_store('meta_update')
    updated = lib_upd.update_project('proj_1', title='Session One Renamed')
    assert updated['work_record_enabled'] is True
    assert 'Formerly in series: Authored Series' in updated['description']
    arch_upd = lib_upd.state / LEGACY_SERIES_ARCHIVE_FILENAME
    assert arch_upd.is_file()
    assert stat.S_IMODE(os.stat(arch_upd).st_mode) == 0o600
    assert json.loads(arch_upd.read_text(encoding='utf-8'))['snapshots'][0]['series']['series_empty']['description'] == 'No child projects yet.'
    assert 'series' not in json.loads((lib_upd.state / STORE_FILENAME).read_text(encoding='utf-8'))

    # 2. Direct projects.create_project
    lib_create = _seed_store('direct_create')
    projects_mod.create_project(lib_create, title='Brand New Project')
    arch_create = lib_create.state / LEGACY_SERIES_ARCHIVE_FILENAME
    assert arch_create.is_file()
    assert stat.S_IMODE(os.stat(arch_create).st_mode) == 0o600
    assert json.loads(arch_create.read_text(encoding='utf-8'))['snapshots'][0]['series']['series_main']['description'] == 'Important authored series description.'
    assert 'series' not in json.loads((lib_create.state / STORE_FILENAME).read_text(encoding='utf-8'))

    # 3. set_project_assistive_technology_disclosure
    lib_at = _seed_store('at_toggle')
    toggled = projects_mod.set_project_assistive_technology_disclosure(lib_at, 'proj_1', enabled=True)
    assert toggled['include_assistive_technology_disclosure'] is True
    arch_at = lib_at.state / LEGACY_SERIES_ARCHIVE_FILENAME
    assert arch_at.is_file()
    assert stat.S_IMODE(os.stat(arch_at).st_mode) == 0o600
    assert json.loads(arch_at.read_text(encoding='utf-8'))['snapshots'][0]['series']['series_empty']['title'] == 'Childless Series'
    assert 'series' not in json.loads((lib_at.state / STORE_FILENAME).read_text(encoding='utf-8'))


def test_resetting_legacy_series_work_record_to_default_disables_recording_cleanly(tmp_path):
    """Resetting work_record_enabled=None on an unmigrated Series ON project with entries disables recording cleanly."""
    import os
    import stat
    from book_library.projects import (
        LEGACY_SERIES_ARCHIVE_FILENAME,
        _migrate_series_store_in_memory,
    )
    from book_library.work_record import Actor
    from book_library.work_records import work_record_store

    lib = Library(tmp_path / 'legacy_series_reset_default')
    lib.state.mkdir(parents=True, exist_ok=True)
    store_path = lib.state / STORE_FILENAME
    store_path.write_text(
        json.dumps({
            'schema_version': 1,
            'courses': {},
            'series': {
                'series_on': {
                    'id': 'series_on',
                    'title': 'Tracked Study',
                    'description': 'Series with recording enabled.',
                    'work_record_enabled': True,
                    'archived': False,
                },
            },
            'projects': {
                'proj_1': {
                    'id': 'proj_1',
                    'title': 'Inherited Session',
                    'description': 'Initial notes.',
                    'course_id': None,
                    'series_id': 'series_on',
                    'ai_policy': '',
                    'work_record_enabled': None,
                    'archived': False,
                    'created_at': '2026-10-01T12:00:00+00:00',
                    'updated_at': '2026-10-01T12:00:00+00:00',
                },
            },
        }, indent=2) + '\n',
        encoding='utf-8',
    )
    work_record_store(lib).append(
        'proj_1',
        actor=Actor.user(),
        entry_type='work_record_enabled',
        category='record_event',
        producer='reading_room',
        summary='Enabled Project work record.',
        details={'enabled': True, 'source': 'series_default'},
    )

    updated = lib.set_project_work_record('proj_1', enabled=None)
    updated_project = updated['project']
    assert updated_project['work_record_enabled'] is False
    assert updated_project['work_record_source'] == 'default'
    assert 'Formerly in series: Tracked Study' in updated_project['description']

    reloaded = lib.project('proj_1')
    assert reloaded['work_record_enabled'] is False
    assert reloaded['work_record_source'] == 'default'
    assert 'Formerly in series: Tracked Study' in reloaded['description']

    wr = lib.project_work_record('proj_1')
    assert [entry['entry_type'] for entry in wr['entries']] == [
        'work_record_enabled',
        'work_record_disabled',
    ]
    assert wr['verification']['valid'] is True
    assert work_record_store(lib).verify('proj_1').valid is True

    persisted = json.loads(store_path.read_text(encoding='utf-8'))
    assert 'series' not in persisted
    assert 'series_id' not in persisted['projects']['proj_1']
    assert persisted['projects']['proj_1']['work_record_enabled'] is None

    archive_path = lib.state / LEGACY_SERIES_ARCHIVE_FILENAME
    assert archive_path.is_file()
    assert stat.S_IMODE(os.stat(archive_path).st_mode) == 0o600
    archive_doc = json.loads(archive_path.read_text(encoding='utf-8'))
    assert archive_doc['snapshots'][0]['series']['series_on']['title'] == 'Tracked Study'
    assert archive_doc['snapshots'][0]['project_series'] == {'proj_1': 'series_on'}

    # Defense-in-depth: in-memory migration of a staged work_record_disabled event with
    # work_record_enabled=None resolves to False, while a crashed work_record_enabled reset
    # to a Series ON default still resolves to True.
    synthetic_store = {
        'schema_version': 1,
        'courses': {},
        'series': {
            'series_on': {
                'id': 'series_on',
                'title': 'Tracked Study',
                'work_record_enabled': True,
                'archived': False,
            },
        },
        'projects': {
            'proj_pause': {
                'id': 'proj_pause',
                'title': 'Paused Reset',
                'description': '',
                'course_id': None,
                'series_id': 'series_on',
                'work_record_enabled': None,
                'work_record_pending_event': {
                    'entry_id': 'wre_pause_1',
                    'entry_type': 'work_record_disabled',
                    'producer': 'reading_room',
                    'summary': 'Paused Project work record. Existing entries remain intact.',
                    'details': {'enabled': False, 'retained': True},
                    'target_updates': {'work_record_enabled': None},
                },
            },
            'proj_rejoin': {
                'id': 'proj_rejoin',
                'title': 'Rejoin Series Default',
                'description': '',
                'course_id': None,
                'series_id': 'series_on',
                'work_record_enabled': False,
                'work_record_pending_event': {
                    'entry_id': 'wre_rejoin_1',
                    'entry_type': 'work_record_enabled',
                    'producer': 'reading_room',
                    'summary': 'Enabled Project work record.',
                    'details': {'enabled': True, 'source': 'series_default'},
                    'target_updates': {'work_record_enabled': None},
                },
            },
        },
    }
    _migrate_series_store_in_memory(synthetic_store, stamp='2026-10-02T00:00:00+00:00')
    assert synthetic_store['projects']['proj_pause']['work_record_pending_event']['target_updates']['work_record_enabled'] is False
    assert synthetic_store['projects']['proj_rejoin']['work_record_pending_event']['target_updates']['work_record_enabled'] is True


def test_updating_description_on_unmigrated_legacy_series_project_preserves_former_series_note(tmp_path):
    """Editing description during the first write on an unmigrated Series project preserves the former-Series note without duplicating it."""
    import os
    import stat
    from book_library.projects import LEGACY_SERIES_ARCHIVE_FILENAME
    from book_library.work_record import Actor
    from book_library.work_records import work_record_store

    def _seed_legacy(subdir: str) -> Library:
        lib = Library(tmp_path / subdir)
        lib.state.mkdir(parents=True, exist_ok=True)
        (lib.state / STORE_FILENAME).write_text(
            json.dumps({
                'schema_version': 1,
                'courses': {},
                'series': {
                    'series_main': {
                        'id': 'series_main',
                        'title': 'Authored Series',
                        'description': 'Series summary.',
                        'work_record_enabled': True,
                        'archived': False,
                    },
                },
                'projects': {
                    'proj_1': {
                        'id': 'proj_1',
                        'title': 'Session One',
                        'description': 'Original notes.',
                        'course_id': None,
                        'series_id': 'series_main',
                        'ai_policy': '',
                        'work_record_enabled': None,
                        'archived': False,
                    },
                },
            }, indent=2) + '\n',
            encoding='utf-8',
        )
        return lib

    # 1. Plain description replacement during first migration still appends the note.
    lib_plain = _seed_legacy('plain_desc_edit')
    updated = lib_plain.update_project('proj_1', description='Revised outline.')
    assert updated['description'] == 'Revised outline.\n\nFormerly in series: Authored Series'
    assert updated['work_record_enabled'] is True
    persisted = json.loads((lib_plain.state / STORE_FILENAME).read_text(encoding='utf-8'))
    assert 'series' not in persisted
    assert persisted['projects']['proj_1']['description'] == 'Revised outline.\n\nFormerly in series: Authored Series'
    archive_path = lib_plain.state / LEGACY_SERIES_ARCHIVE_FILENAME
    assert archive_path.is_file()
    assert stat.S_IMODE(os.stat(archive_path).st_mode) == 0o600
    assert json.loads(archive_path.read_text(encoding='utf-8'))['snapshots'][0]['project_series'] == {'proj_1': 'series_main'}

    # Subsequent edits after migration allow the user to edit or remove the note normally.
    edited_again = lib_plain.update_project('proj_1', description='Clean standalone notes.')
    assert edited_again['description'] == 'Clean standalone notes.'

    # 2. Submitting a description that already includes the note does not duplicate it.
    lib_dedup = _seed_legacy('dedup_desc_edit')
    deduped = lib_dedup.update_project(
        'proj_1',
        description='Updated outline.\n\nFormerly in series: Authored Series',
    )
    assert deduped['description'].count('Formerly in series: Authored Series') == 1
    assert deduped['description'] == 'Updated outline.\n\nFormerly in series: Authored Series'

    # 3. Combined description + work_record_enabled toggle on unmigrated Series project with entries.
    lib_toggle = _seed_legacy('toggle_desc_edit')
    work_record_store(lib_toggle).append(
        'proj_1',
        actor=Actor.user(),
        entry_type='work_record_enabled',
        category='record_event',
        producer='reading_room',
        summary='Enabled Project work record.',
        details={'enabled': True, 'source': 'series_default'},
    )
    paused = lib_toggle.update_project('proj_1', description='Paused outline.', work_record_enabled=False)
    assert paused['work_record_enabled'] is False
    assert paused['description'] == 'Paused outline.\n\nFormerly in series: Authored Series'
    assert lib_toggle.project_work_record('proj_1')['entries'][-1]['entry_type'] == 'work_record_disabled'
