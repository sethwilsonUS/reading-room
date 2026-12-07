"""Web and typed UI API contracts for Courses, Projects, Series removal, and project-linked usage."""
from __future__ import annotations

import json

from fastapi.testclient import TestClient
import pytest

from book_library.storage import append_jsonl
from book_library.ui_models import PAGE_ADAPTER
from book_library.web import create_app
from test_service import docx, seed
from test_unit_reading import unit_book

ORIGIN = 'http://127.0.0.1:18765'


def action(client, path, fields):
    csrf = client.get('/api/ui/bootstrap').json()['csrf']
    return client.post(
        '/api/ui' + path,
        json={'fields': fields},
        headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf},
    )


def page_data(response, expected_page, status=200):
    assert response.status_code == status, response.text
    payload = response.json()
    PAGE_ADAPTER.validate_python(payload)
    assert payload['page'] == expected_page
    return payload['data']


@pytest.fixture
def project_client(tmp_path):
    lib, work_id, units = unit_book(tmp_path)
    unit_id = next(u['id'] for u in units if u['title'] == 'Chapter 1')
    hit = lib.search('goldfinch', engine='exact')['direct'][0]
    with TestClient(create_app(lib, enable_intake_worker=False), base_url=ORIGIN) as client:
        yield client, lib, work_id, unit_id, hit


def test_courses_and_projects_web_ui_lifecycle_and_csrf(project_client):
    client, lib, _, _, _ = project_client

    # Initial read-only index returns empty lists without writing private state.
    index = page_data(client.get('/api/ui/projects'), 'projects')
    assert index['courses'] == [] and index['projects'] == []
    assert 'series' not in index and 'active_series' not in index

    # Series routes are removed.
    assert client.get('/api/series').status_code == 404
    assert client.get('/api/series/series_1').status_code == 404
    assert client.get('/api/ui/series/series_1').status_code == 404
    assert action(client, '/series', {'title': 'Removed'}).status_code == 404

    # Missing CSRF token is rejected with 403.
    unauth = client.post('/api/ui/courses', json={'fields': {'term': 'Spring 2027', 'title': 'No Token'}}, headers={'Origin': ORIGIN})
    assert unauth.status_code == 403

    # Create Course with pasted syllabus AI policy.
    created_index = page_data(
        action(client, '/courses', {
            'term': 'Spring 2027',
            'title': 'Theology & <script>safe</script>',
            'ai_policy': 'Keep a full project work record.\nDisclose all AI proofreading.',
        }),
        'projects',
    )
    assert 'Created course' in created_index['message']
    course = created_index['courses'][0]
    course_id = course['id']
    assert course['title'] == 'Theology & <script>safe</script>'

    # Open Course page, add/edit/remove reading list entry, rename, update AI policy.
    course_view = page_data(client.get(f'/api/ui/courses/{course_id}'), 'course')
    assert course_view['course']['ai_policy'].startswith('Keep a full project work record.')

    after_add = page_data(
        action(client, f'/courses/{course_id}/readings', {
            'title': 'Reading One',
            'author': 'A. Scholar',
            'edition': '2nd ed.',
            'isbn': '978-0-00-000200-0',
            'requirement': 'required',
        }),
        'course',
    )
    assert 'Added “Reading One”' in after_add['message']
    reading_id = after_add['course']['reading_list'][0]['id']

    after_edit = page_data(
        action(client, f'/courses/{course_id}/readings/{reading_id}/update', {
            'title': 'Reading One (Revised)',
            'author': 'A. Scholar',
            'edition': '3rd ed.',
            'isbn': '978-0-00-000200-0',
            'requirement': 'recommended',
        }),
        'course',
    )
    assert after_edit['course']['reading_list'][0]['requirement'] == 'recommended'
    assert after_edit['course']['reading_list'][0]['edition'] == '3rd ed.'

    # Create Projects (course default-on, standalone default-off, standalone explicitly on).
    proj_index = page_data(
        action(client, '/projects', {'title': 'Midterm Essay', 'parent': f'course:{course_id}'}),
        'projects',
    )
    course_project = next(p for p in proj_index['projects'] if p['title'] == 'Midterm Essay')
    assert course_project['parent_type'] == 'course' and course_project['parent_id'] == course_id
    assert course_project['work_record_enabled'] is True

    standalone_off_index = page_data(
        action(client, '/projects', {'title': 'Standalone Draft', 'parent': 'standalone'}),
        'projects',
    )
    standalone_off = next(p for p in standalone_off_index['projects'] if p['title'] == 'Standalone Draft')
    assert standalone_off['parent_type'] is None
    assert standalone_off['work_record_enabled'] is False

    standalone_on_index = page_data(
        action(client, '/projects', {
            'title': 'Workshop Recorded',
            'parent': 'standalone',
            'work_record_enabled': 'true',
        }),
        'projects',
    )
    standalone_on = next(p for p in standalone_on_index['projects'] if p['title'] == 'Workshop Recorded')
    assert standalone_on['parent_type'] is None
    assert standalone_on['work_record_enabled'] is True

    # Series parent assignment and retired series_id API filter fail closed with 400.
    bad_series_parent = action(client, '/projects', {'title': 'Legacy Attempt', 'parent': 'series:series_1'})
    assert bad_series_parent.status_code == 400
    bad_series_field = action(client, '/projects', {'title': 'Legacy Attempt 2', 'series_id': 'series_1'})
    assert bad_series_field.status_code == 400
    bad_series_query = client.get('/api/projects?series_id=series_1')
    assert bad_series_query.status_code == 400
    assert 'series filtering has been removed' in bad_series_query.json()['error'].lower()
    bad_empty_series_query = client.get('/api/projects?series_id=')
    assert bad_empty_series_query.status_code == 400

    # Inline rename from index returns projects page with announcement.
    renamed_index = page_data(
        action(client, f'/courses/{course_id}/update', {'title': 'Systematic Theology', 'return_to': 'index'}),
        'projects',
    )
    assert 'Renamed course' in renamed_index['message']
    assert renamed_index['courses'][0]['title'] == 'Systematic Theology'

    # Invalid return_to target is rejected (no open redirect / arbitrary page).
    bad_return = action(client, f'/courses/{course_id}/archive', {'return_to': 'https://evil.example'})
    assert bad_return.status_code == 400

    # Archive and restore a project from index and detail pages.
    archived_index = page_data(
        action(client, f"/projects/{standalone_off['id']}/archive", {'return_to': 'index', 'show_archived': 'false'}),
        'projects',
    )
    assert 'Archived project' in archived_index['message']
    assert standalone_off['id'] not in [p['id'] for p in archived_index['projects']]
    with_archived = page_data(client.get('/api/ui/projects?archived=true'), 'projects')
    archived_item = next(p for p in with_archived['projects'] if p['id'] == standalone_off['id'])
    assert archived_item['archived'] is True

    restored_proj = page_data(action(client, f"/projects/{standalone_off['id']}/unarchive", {}), 'project')
    assert restored_proj['project']['archived'] is False

    # Remove reading entry.
    after_remove = page_data(action(client, f'/courses/{course_id}/readings/{reading_id}/remove', {}), 'course')
    assert after_remove['course']['reading_list'] == []

    # Read-only JSON APIs match.
    assert client.get('/api/courses').json()[0]['title'] == 'Systematic Theology'
    assert client.get(f'/api/courses/{course_id}').json()['projects'][0]['id'] == course_project['id']
    assert 'holdings' not in client.get(f'/api/courses/{course_id}').json()
    with_holdings_resp = client.get(f'/api/courses/{course_id}?with_holdings=true')
    assert with_holdings_resp.status_code == 200
    assert with_holdings_resp.json()['holdings']['read_only'] is True
    assert len(client.get('/api/projects').json()) == 3
    assert client.get('/api/courses/course_missing').status_code == 404


def test_legacy_series_store_opens_cleanly_over_http_without_mutating_on_get(project_client):
    from test_projects import _seed_legacy_series_store

    client, lib, _, _, _ = project_client
    ids = _seed_legacy_series_store(lib)
    store_path = lib.state / 'projects.json'
    raw_before = store_path.read_bytes()

    index = page_data(client.get('/api/ui/projects'), 'projects')
    assert store_path.read_bytes() == raw_before
    assert 'series' not in index
    proj = next(p for p in index['projects'] if p['id'] == ids['inherited_on'])
    assert proj['parent_type'] is None
    assert proj['work_record_enabled'] is True
    assert 'Formerly in series: Weekly Study' in proj['description']

    detail = page_data(client.get(f"/api/ui/projects/{ids['inherited_on']}"), 'project')
    assert store_path.read_bytes() == raw_before
    assert detail['project']['parent_type'] is None
    assert detail['project']['work_record_enabled'] is True
    assert detail['work_record']['verification']['valid'] is True
    assert 'Formerly in series: Weekly Study' in detail['project']['description']


def test_usage_routes_record_project_identity_and_preserve_legacy_history(project_client):
    client, lib, work_id, unit_id, hit = project_client
    course = lib.create_course(term='Spring 2027', title='Ethics')
    project = lib.create_project(title='Final Paper', course_id=course['id'])
    archived_project = lib.create_project(title='Old Paper')
    lib.archive_project(archived_project['id'])

    # Seed legacy free-text event.
    append_jsonl(lib.state / 'usage.jsonl', {
        'id': 'use_legacy_web',
        'kind': 'inspected',
        'work_id': work_id,
        'title': 'Legacy Book',
        'destination': 'Legacy destination label',
        'evidence': 'Historical note',
        'created_at': '2026-09-01T00:00:00+00:00',
    })

    # Reading routes include only active projects for selection.
    read_view = page_data(client.get(f"/api/ui/read/{hit['id']}"), 'read')
    assert [p['id'] for p in read_view['projects']] == [project['id']]
    unit_view = page_data(client.get(f'/api/ui/units/{unit_id}'), 'unit')
    assert [p['id'] for p in unit_view['projects']] == [project['id']]

    # Passage usage with project_id succeeds.
    resp = action(client, '/usage', {
        'passage_id': hit['id'],
        'purpose': 'class-prep',
        'kind': 'selected',
        'project_id': project['id'],
        'notes': 'Useful paragraph.',
    })
    assert resp.status_code == 200
    assert resp.json()['redirect'].startswith(f"/read/{hit['id']}?saved=true")

    # Unit usage with project_id succeeds.
    resp_unit = action(client, '/usage/target', {
        'scope': 'unit',
        'target_id': unit_id,
        'purpose': 'research',
        'kind': 'used',
        'project_id': project['id'],
        'notes': 'Used whole chapter.',
    })
    assert resp_unit.status_code == 200
    assert resp_unit.json()['redirect'].startswith(f'/units/{unit_id}?saved=true')

    # Archived or unknown project_id fails with clear 400.
    bad_archived = action(client, '/usage', {
        'passage_id': hit['id'],
        'purpose': 'research',
        'kind': 'inspected',
        'project_id': archived_project['id'],
        'notes': 'Should fail.',
    })
    assert bad_archived.status_code == 400
    assert 'archived project' in bad_archived.json()['error'].lower()

    bad_unknown = action(client, '/usage/target', {
        'scope': 'unit',
        'target_id': unit_id,
        'purpose': 'research',
        'kind': 'inspected',
        'project_id': 'project_unknown',
    })
    assert bad_unknown.status_code == 400
    assert 'unknown project' in bad_unknown.json()['error'].lower()

    # History page shows both project-linked and legacy entries; project page filters cleanly.
    history = page_data(client.get('/api/ui/history'), 'history')
    assert len(history['entries']) == 3
    linked = [e for e in history['entries'] if e.get('project_id') == project['id']]
    assert len(linked) == 2
    assert all(e['project_summary']['title'] == 'Final Paper' for e in linked)
    legacy = next(e for e in history['entries'] if e['id'] == 'use_legacy_web')
    assert legacy['legacy_project_label'] == 'Legacy destination label'

    project_view = page_data(client.get(f"/api/ui/projects/{project['id']}"), 'project')
    assert len(project_view['usage_entries']) == 2
    assert len(client.get(f"/api/history?project_id={project['id']}").json()) == 2


def test_direct_browser_loads_of_project_routes_serve_spa_shell(tmp_path):
    from book_library.service import Library

    bundle = tmp_path / 'dist'
    (bundle / 'assets').mkdir(parents=True)
    (bundle / 'index.html').write_text(
        '<!doctype html><html lang="en"><head><script type="module" src="/assets/app.js" nonce="__READING_ROOM_NONCE__"></script></head><body><div id="root"></div></body></html>',
        encoding='utf-8',
    )
    (bundle / 'assets' / 'app.js').write_text('export const ok = true;', encoding='utf-8')
    lib = Library(tmp_path / 'books')
    with TestClient(create_app(lib, enable_intake_worker=False, frontend_dir=bundle), base_url=ORIGIN) as client:
        for path in ['/projects', '/courses/course_1', '/projects/project_1']:
            response = client.get(path)
            assert response.status_code == 200, path
            assert '<div id="root"></div>' in response.text
            assert '__READING_ROOM_NONCE__' not in response.text
            assert "'nonce-" in response.headers['content-security-policy']


@pytest.mark.parametrize('bad_payload', [
    '[]',
    json.dumps({
        'schema_version': 1,
        'courses': {'course_bad': {'id': 'course_bad', 'term': 'Fall 2026', 'title': 'Broken', 'reading_list': 'bad'}},
        'series': {},
        'projects': {},
    }),
])
def test_malformed_projects_store_keeps_reading_selection_and_search_available(project_client, bad_payload):
    client, lib, _, unit_id, hit = project_client
    unit_data = lib.read_unit(unit_id)
    block = next(b for b in unit_data['blocks'] if b['kind'] == 'paragraph')
    sel = lib.create_selection(unit_id, [{'block_id': block['id'], 'start': 0, 'end': min(12, len(block['text']))}])

    (lib.state / 'projects.json').write_text(bad_payload, encoding='utf-8')

    # Exact search and reading/selection pages still render with explicit project-choices errors.
    search_resp = client.get('/api/search', params={'q': 'goldfinch'})
    assert search_resp.status_code == 200
    assert search_resp.json()['direct']

    read_data = page_data(client.get(f"/api/ui/read/{hit['id']}"), 'read')
    assert read_data['reading']['passage']['id'] == hit['id']
    assert read_data['projects'] == []
    assert 'could not be loaded' in read_data['projects_error'].lower()

    unit_page_data = page_data(client.get(f'/api/ui/units/{unit_id}'), 'unit')
    assert unit_page_data['reading']['unit']['id'] == unit_id
    assert unit_page_data['projects'] == []
    assert 'could not be loaded' in unit_page_data['projects_error'].lower()

    for action_mode in ('cite', 'record'):
        sel_data = page_data(client.get(f"/api/ui/selections/{sel['id']}?action={action_mode}"), 'selection')
        assert sel_data['selection']['id'] == sel['id']
        assert sel_data['projects'] == []
        assert 'could not be loaded' in sel_data['projects_error'].lower()

    # Unlinked usage writes still succeed; linked writes and project management stay strict.
    unlinked_passage = action(client, '/usage', {
        'passage_id': hit['id'],
        'purpose': 'research',
        'kind': 'inspected',
        'notes': 'Unlinked note while store is damaged.',
    })
    assert unlinked_passage.status_code == 200
    assert unlinked_passage.json()['redirect'].startswith(f"/read/{hit['id']}?saved=true")

    unlinked_unit = action(client, '/usage/target', {
        'scope': 'unit',
        'target_id': unit_id,
        'purpose': 'research',
        'kind': 'inspected',
        'notes': 'Unlinked unit note.',
    })
    assert unlinked_unit.status_code == 200
    assert unlinked_unit.json()['redirect'].startswith(f'/units/{unit_id}?saved=true')

    linked_passage = action(client, '/usage', {
        'passage_id': hit['id'],
        'purpose': 'research',
        'kind': 'used',
        'project_id': 'project_1',
        'notes': 'Should fail strictly.',
    })
    assert linked_passage.status_code == 400

    linked_unit = action(client, '/usage/target', {
        'scope': 'unit',
        'target_id': unit_id,
        'purpose': 'research',
        'kind': 'used',
        'project_id': 'project_1',
        'notes': 'Should fail strictly.',
    })
    assert linked_unit.status_code == 400

    assert client.get('/api/ui/projects').status_code == 400


def test_unrelated_list_projects_errors_propagate_on_reading_routes(tmp_path, monkeypatch):
    lib, _, units = unit_book(tmp_path)
    unit_id = next(u['id'] for u in units if u['title'] == 'Chapter 1')
    hit = lib.search('goldfinch', engine='exact')['direct'][0]
    unit_data = lib.read_unit(unit_id)
    block = next(b for b in unit_data['blocks'] if b['kind'] == 'paragraph')
    sel = lib.create_selection(unit_id, [{'block_id': block['id'], 'start': 0, 'end': min(12, len(block['text']))}])

    def explode(*args, **kwargs):
        raise RuntimeError('unexpected internal failure')

    monkeypatch.setattr(lib, 'list_projects', explode)

    # Use raise_server_exceptions=False to assert unrelated errors still produce 500.
    with TestClient(create_app(lib, enable_intake_worker=False), base_url=ORIGIN, raise_server_exceptions=False) as err_client:
        assert err_client.get(f"/api/ui/read/{hit['id']}").status_code == 500
        assert err_client.get(f'/api/ui/units/{unit_id}').status_code == 500
        assert err_client.get(f"/api/ui/selections/{sel['id']}?action=record").status_code == 500


def test_web_routes_for_activity_rules_citation_style_syllabus_and_overrides(project_client):
    client, lib, _, _, _ = project_client

    # Create Course with syllabus_ai_statement, citation_style, and individual activity_* fields.
    created_index = page_data(
        action(client, '/courses', {
            'term': 'Spring 2027',
            'title': 'Patristic Studies',
            'syllabus_ai_statement': 'Brainstorming allowed. Outlining and drafting not allowed.',
            'citation_style': 'chicago_18',
            'activity_brainstorming_and_qa': 'allow',
            'activity_outlining': 'disallow',
            'activity_draft_feedback': 'allow',
            'activity_writing_paper_text': 'disallow',
        }),
        'projects',
    )
    course = created_index['courses'][0]
    cid = course['id']
    assert course['syllabus_ai_statement'] == 'Brainstorming allowed. Outlining and drafting not allowed.'
    assert course['citation_style'] == 'chicago_18'
    assert course['ai_activity_rules'] == {
        'brainstorming_and_qa': True,
        'outlining': False,
        'draft_feedback': True,
        'writing_paper_text': False,
    }

    # Inline rename preserves syllabus statement, citation style, and activity rules.
    page_data(
        action(client, f'/courses/{cid}/update', {'title': 'Patristic Studies I', 'return_to': 'index'}),
        'projects',
    )
    after_rename = page_data(client.get(f'/api/ui/courses/{cid}'), 'course')['course']
    assert after_rename['syllabus_ai_statement'] == 'Brainstorming allowed. Outlining and drafting not allowed.'
    assert after_rename['ai_activity_rules']['outlining'] is False

    # Create Course project and standalone project.
    page_data(
        action(client, '/projects', {'title': 'Seminar Paper', 'parent': f'course:{cid}'}),
        'projects',
    )
    page_data(
        action(client, '/projects', {
            'title': 'Standalone Notes',
            'parent': 'standalone',
            'citation_style': 'chicago_18',
        }),
        'projects',
    )
    all_projects = client.get('/api/projects').json()
    cproj = next(p for p in all_projects if p['title'] == 'Seminar Paper')
    sproj = next(p for p in all_projects if p['title'] == 'Standalone Notes')
    assert cproj['effective_ai_activity_rules']['outlining'] is False
    assert cproj['citation_style_source'] == 'course'
    assert sproj['effective_ai_activity_rules']['writing_paper_text'] is True
    assert sproj['citation_style_source'] == 'project'

    # Narrow draft_feedback on Course project (cannot broaden outlining).
    updated_proj = page_data(
        action(client, f"/projects/{cproj['id']}/update", {
            'activity_outlining': 'allow',
            'activity_draft_feedback': 'disallow',
            'return_to': 'detail',
        }),
        'project',
    )['project']
    assert updated_proj['effective_ai_activity_rules']['outlining'] is False
    assert updated_proj['ai_activity_rule_sources']['outlining'] == 'course'
    assert updated_proj['effective_ai_activity_rules']['draft_feedback'] is False
    assert updated_proj['ai_activity_rule_sources']['draft_feedback'] == 'project'

    # Record and revoke an author override on an activity rule over HTTP.
    overridden = page_data(
        action(client, f"/projects/{cproj['id']}/ai-policy/overrides", {
            'rule': 'outlining',
            'reason': 'Instructor permitted outlining for thesis draft.',
        }),
        'project',
    )['project']
    assert overridden['effective_ai_activity_rules']['outlining'] is True
    assert overridden['ai_activity_rule_sources']['outlining'] == 'overridden'
    override_id = overridden['active_ai_policy_overrides'][0]['id']

    revoked = page_data(
        action(client, f"/projects/{cproj['id']}/ai-policy/overrides/revoke", {
            'override_id': override_id,
            'reason': 'Outline completed.',
        }),
        'project',
    )['project']
    assert revoked['effective_ai_activity_rules']['outlining'] is False
    assert revoked['ai_activity_rule_sources']['outlining'] == 'course'

    # Strict HTTP 400 validation checks.
    assert action(client, f'/courses/{cid}/update', {'citation_style': 'apa_7'}).status_code == 400
    assert action(client, f'/courses/{cid}/update', {'citation_style': 'chicago_18\n'}).status_code == 400
    assert action(client, f"/projects/{cproj['id']}/update", {'citation_style': 'chicago_18'}).status_code == 400
    assert action(client, f'/courses/{cid}/update', {'ai_activity_rules': '{"unknown": true}'}).status_code == 400
    assert action(client, f'/courses/{cid}/update', {'ai_activity_rules': ''}).status_code == 400
    assert action(client, f'/courses/{cid}/update', {'activity_outlining': 'maybe'}).status_code == 400
    assert action(client, f'/courses/{cid}/update', {'activity_outlining': 'allow\n'}).status_code == 400
    # Unknown individual activity_* field typos must fail closed with HTTP 400 (never silently ignored).
    bad_course_typo = action(client, f'/courses/{cid}/update', {'activity_writing_paper_txt': 'disallow'})
    assert bad_course_typo.status_code == 400
    assert 'Unsupported activity rule field' in bad_course_typo.text
    bad_proj_typo = action(client, f"/projects/{cproj['id']}/update", {'activity_writing_paper_txt': 'disallow'})
    assert bad_proj_typo.status_code == 400
    assert 'Unsupported activity rule field' in bad_proj_typo.text
    assert action(client, '/courses', {
        'term': 'Fall 2027',
        'title': 'Typo Course',
        'activity_unknown_rule': 'disallow',
    }).status_code == 400
    assert action(client, '/projects', {
        'title': 'Typo Project',
        'parent': 'standalone',
        'activity_unknown_rule': 'disallow',
    }).status_code == 400
    # Partial update without activity_* fields preserves existing activity rules.
    renamed_course = page_data(
        action(client, f'/courses/{cid}/update', {'title': 'Ethics Seminar Renamed'}),
        'course',
    )['course']
    assert renamed_course['ai_activity_rules'] == {
        'brainstorming_and_qa': True,
        'outlining': False,
        'draft_feedback': True,
        'writing_paper_text': False,
    }
    assert action(client, f'/courses/{cid}/update', {
        'ai_activity_rules': '{"outlining": true}',
        'activity_outlining': 'disallow',
    }).status_code == 400
    assert action(client, f'/courses/{cid}/update', {
        'ai_policy': 'One',
        'syllabus_ai_statement': 'Two',
    }).status_code == 400
    assert action(client, f'/courses/{cid}/update', {'syllabus_ai_statement': 'Bad\x07bell'}).status_code == 400
    assert action(client, f'/courses/{cid}/update', {'syllabus_ai_statement': '\x0bVertical tab'}).status_code == 400
    assert action(client, f'/courses/{cid}/update', {'syllabus_ai_statement': 'x' * 16001}).status_code == 400
