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
