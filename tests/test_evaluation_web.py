"""Web UI API contract, CSRF/Origin boundary, and review-flow tests for retrieval evaluation."""
from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from book_library import evaluation as ev
from book_library import semantic as provider
from book_library.ui_models import PAGE_ADAPTER
from book_library.web import create_app
from test_evaluation import _snapshot_tree, _write_synthetic_pilot
from test_service import docx, seed

ORIGIN = 'http://127.0.0.1:18765'


@pytest.fixture
def eval_client(tmp_path, monkeypatch):
    root = tmp_path / 'synthetic-web-books'
    source = docx(root / 'River' / 'River.docx', [
        ('Heading1', 'A gathering'),
        'Copper birds gather beside the river in the morning.',
        ('Heading1', 'Another chapter'),
        'Silver bells mark the quiet hours.',
    ])
    lib = seed(root, [{'title': 'River Anthology', 'author': 'J. Example', 'paths': [source]}])
    monkeypatch.setattr(provider, 'embed_openai', lambda *a, **kw: pytest.fail('Web evaluation route called OpenAI'))
    with TestClient(create_app(lib, enable_intake_worker=False), base_url=ORIGIN) as client:
        yield client, lib


def _post(client: TestClient, path: str, fields: dict[str, str], **kwargs):
    csrf = client.get('/api/ui/bootstrap').json()['csrf']
    return client.post(
        '/api/ui' + path,
        json={'fields': fields},
        headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf},
        **kwargs,
    )


def _page_data(response, status=200):
    assert response.status_code == status, response.text
    payload = response.json()
    PAGE_ADAPTER.validate_python(payload)
    assert payload['page'] == 'evaluation'
    return payload['data']


def test_evaluation_get_is_readonly_and_validates_schema(eval_client):
    client, lib = eval_client
    view = _page_data(client.get('/api/ui/evaluation'))
    assert view['queue_total'] == 0
    assert view['current_query'] is None
    assert not (lib.state / 'evaluation' / 'golden-set.json').exists()
    # Unknown notice query parameters are never reflected into the page.
    untrusted = _page_data(client.get('/api/ui/evaluation?notice=<script>alert(1)</script>'))
    assert untrusted['message'] == ''
    assert client.get('/api/ui/evaluation?status=invalid').status_code == 400
    assert client.get('/api/ui/evaluation?query_type=invalid').status_code == 400
    assert client.get('/api/ui/evaluation?query_id=..').status_code == 400
    assert client.get('/api/ui/evaluation?query_id=.hidden').status_code == 400
    assert client.get('/api/ui/evaluation?query_id=evalq_nonexistent').status_code == 404


def test_evaluation_mutations_enforce_csrf_and_origin(eval_client):
    client, _ = eval_client
    csrf = client.get('/api/ui/bootstrap').json()['csrf']
    bad_origin = client.post(
        '/api/ui/evaluation/add',
        json={'fields': {'query': 'copper birds'}},
        headers={'Origin': 'https://evil.example', 'X-CSRF-Token': csrf},
    )
    assert bad_origin.status_code == 403
    missing_csrf = client.post(
        '/api/ui/evaluation/add',
        json={'fields': {'query': 'copper birds'}},
        headers={'Origin': ORIGIN},
    )
    assert missing_csrf.status_code == 403


def test_evaluation_web_review_flow_validation_conflict_and_baseline_import(eval_client):
    client, lib = eval_client
    pilot_dir = _write_synthetic_pilot(lib)
    pilot_before = _snapshot_tree(pilot_dir)

    # Add two questions via the protected UI endpoint (version=0 allowed for new set; missing version rejected).
    missing_v = _post(client, '/evaluation/add', {'query': 'copper birds beside the river', 'query_type': 'direct', 'notes': ''})
    assert missing_v.status_code == 400
    add1 = _post(client, '/evaluation/add', {'query': 'copper birds beside the river', 'query_type': 'direct', 'notes': '', 'version': '0'})
    assert add1.status_code == 200
    assert add1.json()['redirect'].startswith('/evaluation?')
    add2 = _post(client, '/evaluation/add', {'query': 'silver bells in the morning', 'query_type': 'direct', 'notes': '', 'version': '1'})
    assert add2.status_code == 200

    view = _page_data(client.get('/api/ui/evaluation'))
    assert view['queue_total'] == 2
    assert view['queue_index'] == 1
    q1 = view['current_query']
    assert q1['candidates']
    cand_id = q1['candidates'][0]['passage_id']
    version = str(view['version'])

    # Missing version on judgment POST must be rejected (cannot bypass optimistic concurrency).
    no_version_judge = _post(client, '/evaluation/judge', {
        'query_id': q1['id'],
        'version': '',
        'query_type': 'direct',
        'relevant_ids': cand_id,
        'not_relevant_ids': '',
        'manual_relevant_ids': '',
        'notes': 'No version',
        'action': 'save',
        'filter_status': 'pending',
        'filter_query_type': '',
    })
    assert no_version_judge.status_code == 400

    # Validation failure (approving with zero relevant passages) returns HTTP 400 without mutating state.
    invalid = _post(client, '/evaluation/judge', {
        'query_id': q1['id'],
        'version': version,
        'query_type': 'direct',
        'relevant_ids': '',
        'not_relevant_ids': '',
        'manual_relevant_ids': '',
        'notes': 'Forgot to pick a passage',
        'action': 'approve_next',
        'filter_status': 'pending',
        'filter_query_type': '',
    })
    err_data = _page_data(invalid, status=400)
    assert 'relevant passage' in err_data['error'].lower()
    assert ev.get_query(lib, q1['id'])['query']['status'] == 'pending'

    # Approve first question and advance automatically to the second pending question.
    approved = _post(client, '/evaluation/judge', {
        'query_id': q1['id'],
        'version': version,
        'query_type': 'direct',
        'relevant_ids': cand_id,
        'not_relevant_ids': '',
        'manual_relevant_ids': '',
        'notes': 'Verified in browser review.',
        'action': 'approve_next',
        'filter_status': 'pending',
        'filter_query_type': '',
    })
    assert approved.status_code == 200
    redirect = approved.json()['redirect']
    assert 'notice=approved' in redirect
    assert ev.get_query(lib, q1['id'])['query']['status'] == 'approved'

    # Stale version submission returns HTTP 409 without overwriting newer judgments.
    conflict = _post(client, '/evaluation/judge', {
        'query_id': q1['id'],
        'version': version,
        'query_type': 'direct',
        'relevant_ids': cand_id,
        'not_relevant_ids': '',
        'manual_relevant_ids': '',
        'notes': 'Stale overwrite attempt',
        'action': 'save',
        'filter_status': 'all',
        'filter_query_type': '',
    })
    conflict_data = _page_data(conflict, status=409)
    assert 'changed' in conflict_data['error'].lower()
    assert ev.get_query(lib, q1['id'])['query']['notes'] == 'Verified in browser review.'

    # Refresh local candidates without paid calls.
    next_view = _page_data(client.get('/api/ui' + redirect))
    q2 = next_view['current_query']
    refreshed = _post(client, '/evaluation/refresh-candidates', {
        'query_id': q2['id'],
        'version': str(next_view['version']),
        'filter_status': 'pending',
        'filter_query_type': '',
    })
    assert refreshed.status_code == 200
    assert 'notice=refreshed' in refreshed.json()['redirect']

    # Import frozen pilot baseline read-only from the UI.
    imp = _post(client, '/evaluation/baseline/import', {'filter_status': 'pending', 'filter_query_type': '', 'query_id': q2['id']})
    assert imp.status_code == 200
    assert 'notice=baseline_imported' in imp.json()['redirect']
    assert _snapshot_tree(pilot_dir) == pilot_before
    final_view = _page_data(client.get('/api/ui' + imp.json()['redirect']))
    assert final_view['baseline']['engines']['exact']['reported_metrics']['mrr_at_10'] == pytest.approx(0.73)


def test_evaluation_web_add_conflict_preserves_query_id_and_clears_explicit_sections(eval_client):
    client, lib = eval_client
    p_first = lib.search('copper birds', engine='exact')['direct'][0]
    sec_id = p_first['section_id']
    q1 = ev.add_query(lib, 'copper birds beside the river', query_type='direct', populate_candidates=False)['query']
    q2 = ev.add_query(
        lib,
        'section only question from pilot',
        query_type='conceptual',
        relevant_section_ids=[sec_id],
        populate_candidates=False,
    )['query']
    current_version = ev.load_golden_set(lib)['version']

    # Viewing Q2 and submitting Add Question with a stale version must return 409 anchored to Q2 (not Q1).
    add_conflict = _post(client, '/evaluation/add', {
        'query': 'a third question',
        'query_type': 'direct',
        'notes': '',
        'query_id': q2['id'],
        'version': str(current_version - 1),
        'filter_status': 'pending',
        'filter_query_type': '',
    })
    conflict_data = _page_data(add_conflict, status=409)
    assert conflict_data['current_query']['id'] == q2['id']
    assert conflict_data['version'] == current_version

    # Validation error (empty query) on Add Question while viewing Q2 also keeps Q2 anchored.
    add_invalid = _post(client, '/evaluation/add', {
        'query': '   ',
        'query_type': 'direct',
        'notes': '',
        'query_id': q2['id'],
        'version': str(current_version),
        'filter_status': 'pending',
        'filter_query_type': '',
    })
    invalid_data = _page_data(add_invalid, status=400)
    assert invalid_data['current_query']['id'] == q2['id']

    # Switching Q2 to no_support fails while explicit_section_ids still contains sec_id...
    still_has_sec = _post(client, '/evaluation/judge', {
        'query_id': q2['id'],
        'version': str(current_version),
        'query_type': 'no_support',
        'relevant_ids': '',
        'not_relevant_ids': '',
        'manual_relevant_ids': '',
        'explicit_section_ids': sec_id,
        'notes': '',
        'action': 'approve_next',
        'filter_status': 'pending',
        'filter_query_type': '',
    })
    sec_err = _page_data(still_has_sec, status=400)
    assert 'clear them first' in sec_err['error'].lower()

    # ...and clearing explicit_section_ids lets the reviewer switch Q2 to no_support and approve it cleanly.
    cleared = _post(client, '/evaluation/judge', {
        'query_id': q2['id'],
        'version': str(current_version),
        'query_type': 'no_support',
        'relevant_ids': '',
        'not_relevant_ids': '',
        'manual_relevant_ids': '',
        'explicit_section_ids': '',
        'notes': 'Confirmed unanswerable after clearing pilot section.',
        'action': 'approve_next',
        'filter_status': 'pending',
        'filter_query_type': '',
    })
    assert cleared.status_code == 200
    assert 'notice=approved' in cleared.json()['redirect']
    saved_q2 = ev.get_query(lib, q2['id'])['query']
    assert saved_q2['explicit_relevant_section_ids'] == []
    assert saved_q2['relevant_section_ids'] == []
    assert saved_q2['query_type'] == 'no_support'
    assert saved_q2['status'] == 'approved'
    # Q1 remains untouched.
    assert ev.get_query(lib, q1['id'])['query']['status'] == 'pending'


def test_evaluation_web_corrupt_sidecars_extra_not_relevant_and_concurrent_edge_cases(eval_client, monkeypatch):
    client, lib = eval_client
    p_first = lib.search('copper birds', engine='exact')['direct'][0]['id']
    p_second = lib.search('silver bells', engine='exact')['direct'][0]['id']
    q1 = ev.add_query(lib, 'copper birds beside the river', query_type='direct', populate_candidates=False)['query']
    # Set a non-candidate not_relevant_passage_id via backend/CLI.
    ev.update_judgment(lib, q1['id'], add_not_relevant=[p_second])
    version = ev.load_golden_set(lib)['version']

    # Corrupt optional sidecars must NOT crash GET /api/ui/evaluation (surface warnings instead).
    (lib.state / 'evaluation' / 'baseline-pilot.json').write_text('{broken', encoding='utf-8')
    (lib.state / 'evaluation' / 'latest-report.json').write_text('{"config": null}', encoding='utf-8')
    view = _page_data(client.get('/api/ui/evaluation'))
    assert view['baseline'] is None
    assert view['latest_report'] is None
    assert view['status']['baseline_error']
    assert view['status']['latest_report_error']
    assert view['current_query']['extra_not_relevant_ids'] == [p_second]

    # Round-tripping manual_not_relevant_ids preserves non-candidate not-relevant judgments on web save.
    saved = _post(client, '/evaluation/judge', {
        'query_id': q1['id'],
        'version': str(version),
        'query_type': 'direct',
        'relevant_ids': '',
        'not_relevant_ids': '',
        'manual_relevant_ids': p_first,
        'manual_not_relevant_ids': p_second,
        'explicit_section_ids': '',
        'notes': 'Preserved extra not-relevant ID',
        'action': 'save',
        'filter_status': 'pending',
        'filter_query_type': '',
    })
    assert saved.status_code == 200
    assert ev.get_query(lib, q1['id'])['query']['not_relevant_passage_ids'] == [p_second]

    # Concurrent removal of viewed query_id during a 409 conflict must still return HTTP 409 (not HTTP 404).
    stale_version = version
    ev.extract_candidates(lib, merge=False, populate_candidates=False)
    missing_conflict = _post(client, '/evaluation/judge', {
        'query_id': q1['id'],
        'version': str(stale_version),
        'query_type': 'direct',
        'relevant_ids': '',
        'not_relevant_ids': '',
        'manual_relevant_ids': p_first,
        'manual_not_relevant_ids': '',
        'explicit_section_ids': '',
        'notes': 'Stale edit after concurrent replace',
        'action': 'save',
        'filter_status': 'pending',
        'filter_query_type': '',
    })
    conflict_view = _page_data(missing_conflict, status=409)
    assert conflict_view['current_query'] is None
    assert 'changed' in conflict_view['error'].lower()

    # Post-commit read failure after update_judgment succeeds must still return a 303/redirect (never 400/500).
    q_new = ev.add_query(lib, 'silver bells in the morning', query_type='direct', populate_candidates=False)['query']
    v_new = ev.load_golden_set(lib)['version']
    real_load = ev.load_golden_set
    load_calls = 0
    post_commit_fault_hit = False

    def fail_on_post_commit_load(library):
        nonlocal load_calls, post_commit_fault_hit
        load_calls += 1
        # Call 1 = before_ids in evaluation_judge, Call 2 = inside update_judgment, Call 3 = post-commit after_ids.
        if load_calls == 3:
            post_commit_fault_hit = True
            raise OSError('Simulated transient post-commit read failure')
        return real_load(library)

    monkeypatch.setattr(ev, 'load_golden_set', fail_on_post_commit_load)
    committed = _post(client, '/evaluation/judge', {
        'query_id': q_new['id'],
        'version': str(v_new),
        'query_type': 'direct',
        'relevant_ids': '',
        'not_relevant_ids': '',
        'manual_relevant_ids': p_second,
        'manual_not_relevant_ids': '',
        'explicit_section_ids': '',
        'notes': 'Committed cleanly',
        'action': 'approve_next',
        'filter_status': 'pending',
        'filter_query_type': '',
    })
    assert committed.status_code == 200
    assert 'notice=approved' in committed.json()['redirect']
    assert post_commit_fault_hit is True
    assert load_calls >= 3
    monkeypatch.setattr(ev, 'load_golden_set', real_load)
    assert ev.get_query(lib, q_new['id'])['query']['status'] == 'approved'

    # OSError while reading pilot baseline during import returns HTTP 400 with a safe message (no OS path leaked).
    def raise_oserror(*_a, **_kw):
        raise PermissionError('/private/secret/pilot/evaluation.json')

    monkeypatch.setattr(ev, 'import_pilot_baseline', raise_oserror)
    failed_imp = _post(client, '/evaluation/baseline/import', {'filter_status': 'pending', 'filter_query_type': '', 'query_id': ''})
    imp_err = _page_data(failed_imp, status=400)
    assert 'could not read the frozen pilot' in imp_err['error'].lower()
    assert '/private/secret' not in imp_err['error']


def test_evaluation_openapi_error_schemas_and_validation_status(eval_client):
    client, _lib = eval_client
    schema = client.app.openapi()
    paths = schema['paths']

    # 1. GET /api/ui/evaluation documents 400/403/404 UiError, omits inapplicable 409 and 422,
    #    and runtime query validation errors return HTTP 400 UiError (never 422).
    get_resps = paths['/api/ui/evaluation']['get']['responses']
    assert '422' not in get_resps
    assert '409' not in get_resps
    for code in ('400', '403', '404'):
        assert get_resps[code]['content']['application/json']['schema']['$ref'] == '#/components/schemas/UiError'

    too_long = client.get('/api/ui/evaluation?status=' + ('x' * 40))
    assert too_long.status_code == 400
    assert isinstance(too_long.json().get('error'), str)

    # 2. Evaluation POST routes (both /api/ui/evaluation/* and raw /evaluation/*) accurately declare
    #    EvaluationPage | UiError for HTTP 400/409 and omit inapplicable statuses.
    def _union_refs(resp_obj):
        sch = resp_obj['content']['application/json']['schema']
        return {entry['$ref'] for entry in sch['anyOf']}

    expected_page_or_error = {'#/components/schemas/EvaluationPage', '#/components/schemas/UiError'}
    for path, has_404, has_409 in (
        ('/api/ui/evaluation/judge', True, True),
        ('/api/ui/evaluation/refresh-candidates', True, True),
        ('/api/ui/evaluation/add', False, True),
        ('/api/ui/evaluation/baseline/import', False, False),
    ):
        resps = paths[path]['post']['responses']
        assert _union_refs(resps['400']) == expected_page_or_error
        assert resps['403']['content']['application/json']['schema']['$ref'] == '#/components/schemas/UiError'
        assert ('404' in resps) is has_404
        assert ('409' in resps) is has_409
        if has_409:
            assert _union_refs(resps['409']) == expected_page_or_error

    for path, has_404, has_409 in (
        ('/evaluation/judge', True, True),
        ('/evaluation/refresh-candidates', True, True),
        ('/evaluation/add', False, True),
        ('/evaluation/baseline/import', False, False),
    ):
        resps = paths[path]['post']['responses']
        assert '303' in resps and 'content' not in resps['303']
        assert '200' not in resps
        assert _union_refs(resps['400']) == expected_page_or_error
        assert resps['403']['content']['application/json']['schema']['$ref'] == '#/components/schemas/UiError'
        assert ('404' in resps) is has_404
        assert ('409' in resps) is has_409
        if has_409:
            assert _union_refs(resps['409']) == expected_page_or_error


def test_evaluation_web_read_offset_url_and_no_cache_scan_on_view(eval_client, monkeypatch):
    client, lib = eval_client
    p1 = lib.search('copper birds', engine='exact')['direct'][0]['id']
    p2 = lib.search('silver bells', engine='exact')['direct'][0]['id']

    added = ev.add_query(lib, 'copper birds beside the river', populate_candidates=False)['query']
    golden = ev.load_golden_set(lib)
    golden['queries'][0]['candidates'] = [
        ev._normalize_candidate({
            'passage_id': p1,
            'title': 'River Anthology',
            'excerpt': '…Copper birds gather beside the river.',
            'read_offset': 18,
            'candidate_engines': ['semantic_cached'],
            'candidate_rank': 1,
        }),
        ev._normalize_candidate({
            'passage_id': p2,
            'title': 'River Anthology',
            'excerpt': 'Silver bells mark the quiet hours.',
            'read_offset': 0,
            'candidate_engines': ['exact'],
            'candidate_rank': 2,
        }),
    ]
    ev._save_golden_set_locked(lib, golden)

    # Rendering /evaluation must NOT run a full query-cache scan.
    def fail_cache_scan(*_args, **_kwargs):
        raise AssertionError('inspect_query_cache must not run on GET /api/ui/evaluation')

    monkeypatch.setattr(ev, 'inspect_query_cache', fail_cache_scan)

    view = _page_data(client.get(f'/api/ui/evaluation?query_id={added["id"]}'))
    assert view['status']['cache']['pilot_baseline_available'] is False
    cands = view['current_query']['candidates']
    assert cands[0]['read_url'] == f'/read/{p1}?offset=18'
    assert cands[1]['read_url'] == f'/read/{p2}'

    # Verify the offset query param works on the reading endpoint.
    read_resp = client.get(f'/api/ui/read/{p1}?offset=18')
    assert read_resp.status_code == 200

    # Once a frozen pilot evaluation file exists, pilot_baseline_available flips True without scanning query cache.
    _write_synthetic_pilot(lib)
    view_with_pilot = _page_data(client.get(f'/api/ui/evaluation?query_id={added["id"]}'))
    assert view_with_pilot['status']['cache']['pilot_baseline_available'] is True
