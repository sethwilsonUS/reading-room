"""Tests for in-app welcome tour state, first-run detection, books-folder setup, and demo preview.

All tests use isolated temporary directories, synthetic fixtures, zero live
network calls, and zero macOS Keychain invocations.
"""
from __future__ import annotations

import errno
import importlib.util
import json
from pathlib import Path
import subprocess
import threading
import time

from fastapi.testclient import TestClient
import pytest

from book_library import onboarding, welcome as welcome_mod
from book_library.assistant.chat import PRIVATE_CHAT_DB_FILENAME, create_private_chat
from book_library.demo import create_demo, create_demo_app
from book_library.service import Library
from book_library.storage import open_sqlite
from book_library.web import create_app
from book_library.welcome import (
    WELCOME_FILENAME,
    WELCOME_STEPS,
    complete_welcome,
    confirm_or_change_books_folder,
    demo_cite,
    demo_overview,
    demo_read,
    demo_search,
    is_existing_configured_library,
    skip_welcome,
    update_welcome_progress,
    welcome_prompt,
    welcome_state,
)

CHECKOUT = Path(__file__).resolve().parents[1]
ORIGIN = {'Origin': 'http://127.0.0.1:8000'}


def _csrf_headers(client: TestClient) -> dict[str, str]:
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    token = boot.json()['csrf']
    return {**ORIGIN, 'X-CSRF-Token': token}


def _snapshot_tree(folder: Path) -> dict[str, bytes]:
    if not folder.exists():
        return {}
    return {
        str(p.relative_to(folder)): p.read_bytes()
        for p in sorted(folder.rglob('*'))
        if p.is_file() and not p.is_symlink()
    }


def test_fresh_library_detects_first_run_before_and_after_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('LIBRARY_ROOT', raising=False)
    monkeypatch.delenv('READING_ROOM_BINDING_PATH', raising=False)
    monkeypatch.delenv('READING_ROOM_ROOT_SOURCE', raising=False)

    raw_dir = tmp_path / 'brand-new'
    raw_dir.mkdir()
    lib_uninit = Library(raw_dir)
    before_uninit = _snapshot_tree(lib_uninit.state)
    state_uninit = welcome_state(lib_uninit)
    assert state_uninit['should_auto_open'] is True
    assert state_uninit['first_run_settled'] is False
    assert state_uninit['existing_library'] is False
    assert state_uninit['status'] == 'pending'
    assert state_uninit['current_step'] == 'books-folder'
    assert state_uninit['assistant']['all_paid_features_off'] is True
    assert _snapshot_tree(lib_uninit.state) == before_uninit

    init_dir = tmp_path / 'initialized-fresh'
    init_dir.mkdir()
    lib = Library(init_dir)
    onboarding.initialize(lib, timezone='UTC')
    before_init = _snapshot_tree(lib.state)

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://127.0.0.1:8000')
    res_search = client.get('/api/ui/')
    assert res_search.status_code == 200
    prompt = res_search.json()['data']['welcome_prompt']
    assert prompt['should_auto_open'] is True
    assert prompt['status'] == 'pending'
    assert prompt['current_step'] == 'books-folder'
    assert prompt['first_run_settled'] is False

    res_welcome = client.get('/api/ui/welcome')
    assert res_welcome.status_code == 200
    wdata = res_welcome.json()['data']
    assert wdata['should_auto_open'] is True
    assert wdata['total_steps'] == len(WELCOME_STEPS)

    res_help = client.get('/api/ui/help')
    assert res_help.status_code == 200
    assert res_help.json()['data']['welcome']['should_auto_open'] is True

    # Read-only GETs must never mutate `.library`.
    assert _snapshot_tree(lib.state) == before_init


@pytest.mark.parametrize(
    'indicator',
    [
        'catalog',
        'current',
        'projects',
        'curation',
        'usage',
        'costs',
        'assistant_costs',
        'ai_permissions',
        'ai_permissions_history',
        'private_chats',
        'page_witnesses',
        'selections_log',
        'passage_history',
        'passage_pointers',
        'intakes',
        'work_records',
        'defaults_existing_true',
        'accepted_budget',
        'semantic_enabled',
        'review_enabled',
        'assistant_enabled',
        'assistant_budget_accepted',
        'custom_local_base_url',
        'openai_env_file',
    ],
)
def test_existing_configured_libraries_never_auto_open_and_are_not_clobbered(
    tmp_path: Path, indicator: str
) -> None:
    root = tmp_path / f'existing-{indicator}'
    root.mkdir()
    lib = Library(root)
    onboarding.initialize(lib, timezone='UTC')

    if indicator == 'catalog':
        (lib.state / 'catalog.json').write_text(json.dumps({'works': {'w1': {'id': 'w1'}}, 'files': {}}))
    elif indicator == 'current':
        (lib.state / 'current.json').write_text(json.dumps({'generation': 'g1'}))
    elif indicator == 'projects':
        (lib.state / 'projects.json').write_text(json.dumps({'courses': {}, 'projects': {}}))
    elif indicator == 'curation':
        (lib.state / 'curation.jsonl').write_text('{"id":"c1"}\n')
    elif indicator == 'usage':
        (lib.state / 'usage.jsonl').write_text('{"id":"u1"}\n')
    elif indicator == 'costs':
        (lib.state / 'costs.jsonl').write_text('{"kind":"reserve"}\n')
    elif indicator == 'assistant_costs':
        (lib.state / 'assistant-costs.jsonl').write_text('{"kind":"reserve"}\n')
    elif indicator == 'ai_permissions':
        (lib.state / 'ai-permissions.json').write_text(json.dumps({'schema_version': 1, 'works': {'w_existing': {'permission': 'local_only'}}}))
    elif indicator == 'ai_permissions_history':
        (lib.state / 'ai-permissions-history.jsonl').write_text('{"event_id":"e1"}\n')
    elif indicator == 'private_chats':
        create_private_chat(lib, title='Existing study chat')
        assert (lib.state / PRIVATE_CHAT_DB_FILENAME).is_file()
    elif indicator == 'page_witnesses':
        (lib.state / 'page-witnesses.jsonl').write_text('{"id":"pw1","work_id":"w1"}\n')
    elif indicator == 'selections_log':
        (lib.state / 'selections.jsonl').write_text('{"id":"sel_1"}\n')
    elif indicator == 'passage_history':
        (lib.state / 'passage-history.sqlite3').write_bytes(b'')
    elif indicator == 'passage_pointers':
        (lib.state / 'passage-pointers.sqlite3').write_bytes(b'')
    elif indicator == 'intakes':
        (lib.state / 'intakes').mkdir(exist_ok=True)
        (lib.state / 'intakes' / 'job1.json').write_text(json.dumps({'id': 'job1'}))
    elif indicator == 'work_records':
        (lib.state / 'work-records' / 'proj_1').mkdir(parents=True, exist_ok=True)
    elif indicator == 'defaults_existing_true':
        (lib.state / 'defaults-initialized.json').write_text(json.dumps({'version': 1, 'existing_library': True}))
    elif indicator == 'accepted_budget':
        cfg = json.loads((lib.state / 'config.json').read_text())
        cfg['budget']['accepted_at'] = '2026-12-01T00:00:00Z'
        (lib.state / 'config.json').write_text(json.dumps(cfg))
    elif indicator == 'semantic_enabled':
        cfg = json.loads((lib.state / 'config.json').read_text())
        cfg['semantic'] = {'enabled': True, 'full_build_approved': True}
        (lib.state / 'config.json').write_text(json.dumps(cfg))
    elif indicator == 'review_enabled':
        cfg = json.loads((lib.state / 'config.json').read_text())
        cfg['metadata_review'] = {'enabled': True}
        (lib.state / 'config.json').write_text(json.dumps(cfg))
    elif indicator == 'assistant_enabled':
        cfg = json.loads((lib.state / 'config.json').read_text())
        cfg['assistant']['enabled'] = True
        (lib.state / 'config.json').write_text(json.dumps(cfg))
    elif indicator == 'assistant_budget_accepted':
        cfg = json.loads((lib.state / 'config.json').read_text())
        cfg['assistant_budget']['accepted_at'] = '2026-12-01T00:00:00Z'
        (lib.state / 'config.json').write_text(json.dumps(cfg))
    elif indicator == 'custom_local_base_url':
        cfg = json.loads((lib.state / 'config.json').read_text())
        cfg['local_base_url'] = 'http://127.0.0.1:18799'
        (lib.state / 'config.json').write_text(json.dumps(cfg))
    elif indicator == 'openai_env_file':
        cfg = json.loads((lib.state / 'config.json').read_text())
        cfg['openai_env_file'] = '/tmp/example.env'
        (lib.state / 'config.json').write_text(json.dumps(cfg))

    before = _snapshot_tree(lib.state)
    assert is_existing_configured_library(lib) is True
    state = welcome_state(lib)
    assert state['existing_library'] is True
    assert state['first_run_settled'] is True
    assert state['should_auto_open'] is False
    assert _snapshot_tree(lib.state) == before


def test_demo_library_never_auto_opens_welcome_and_blocks_mutations(tmp_path: Path) -> None:
    demo_lib = create_demo(tmp_path / 'demo')
    assert welcome_state(demo_lib)['should_auto_open'] is False
    assert welcome_state(demo_lib)['is_demo'] is True

    app = create_demo_app(demo_lib)
    client = TestClient(app, base_url='http://127.0.0.1:8000')
    search_resp = client.get('/api/ui/')
    assert search_resp.status_code == 200
    assert search_resp.json()['data']['welcome_prompt']['should_auto_open'] is False

    overview_resp = client.get('/api/welcome/demo')
    assert overview_resp.status_code == 200
    assert overview_resp.json()['read_only'] is True

    headers = _csrf_headers(client)
    skip_resp = client.post('/api/welcome/skip', json={'fields': {}}, headers=headers)
    assert skip_resp.status_code == 403


def test_zero_keychain_calls_and_zero_paid_features_enabled_across_all_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbid_subprocess(*args, **kwargs):
        raise AssertionError(f'Unexpected subprocess call during welcome: {args!r}')

    monkeypatch.setattr(subprocess, 'run', forbid_subprocess)

    root = tmp_path / 'fresh-zero-paid'
    root.mkdir()
    lib = Library(root)
    onboarding.initialize(lib, timezone='UTC')

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://127.0.0.1:8000')
    headers = _csrf_headers(client)

    assert client.get('/api/ui/').status_code == 200
    assert client.get('/api/ui/welcome').status_code == 200
    assert client.get('/api/ui/help').status_code == 200
    assert client.post('/api/welcome/books-folder', json={'fields': {'folder_path': str(root)}}, headers=headers).status_code == 200
    assert client.post('/api/welcome/progress', json={'fields': {'current_step': 'tour', 'completed_step': 'display'}}, headers=headers).status_code == 200
    assert client.get('/api/welcome/demo').status_code == 200
    search_res = client.get('/api/welcome/demo/search', params={'q': 'copper birds'})
    assert search_res.status_code == 200
    pid = search_res.json()['matches'][0]['id']
    assert client.get(f'/api/welcome/demo/read/{pid}').status_code == 200
    assert client.get(f'/api/welcome/demo/cite/{pid}').status_code == 200
    assert client.post('/api/welcome/complete', json={'fields': {}}, headers=headers).status_code == 200

    cfg = json.loads((lib.state / 'config.json').read_text())
    assert cfg['semantic']['enabled'] is False
    assert cfg['metadata_review']['enabled'] is False
    assert cfg['assistant']['enabled'] is False
    assert cfg['budget']['accepted_at'] is None
    assert cfg['assistant_budget']['accepted_at'] is None


def test_first_run_resume_complete_skip_and_reopen_never_retriggers(tmp_path: Path) -> None:
    # Flow A: first run -> progress (resume) -> complete -> reopen progress stays settled.
    root_a = tmp_path / 'flow-a'
    root_a.mkdir()
    lib_a = Library(root_a)
    onboarding.initialize(lib_a, timezone='UTC')

    assert welcome_state(lib_a)['should_auto_open'] is True

    prog = update_welcome_progress(lib_a, current_step='tour', completed_step='display')
    assert prog['welcome']['status'] == 'in_progress'
    assert prog['welcome']['current_step'] == 'tour'
    assert 'display' in prog['welcome']['completed_steps']
    assert prog['welcome']['should_auto_open'] is True
    assert welcome_prompt(lib_a)['current_step'] == 'tour'

    done = complete_welcome(lib_a)
    assert done['welcome']['status'] == 'completed'
    assert done['welcome']['first_run_settled'] is True
    assert done['welcome']['should_auto_open'] is False
    assert done['welcome']['completed_at'] is not None

    # Reopening and stepping through must never flip first_run_settled back to False.
    reopened = update_welcome_progress(lib_a, current_step='display')
    assert reopened['welcome']['status'] == 'completed'
    assert reopened['welcome']['first_run_settled'] is True
    assert reopened['welcome']['should_auto_open'] is False

    # Flow B: first run -> skip mid-tour -> never reappears unprompted.
    root_b = tmp_path / 'flow-b'
    root_b.mkdir()
    lib_b = Library(root_b)
    onboarding.initialize(lib_b, timezone='UTC')
    update_welcome_progress(lib_b, current_step='display', completed_step='books-folder')
    skipped = skip_welcome(lib_b)
    assert skipped['welcome']['status'] == 'skipped'
    assert skipped['welcome']['first_run_settled'] is True
    assert skipped['welcome']['should_auto_open'] is False
    assert skipped['welcome']['skipped_at'] is not None

    after_reopen = update_welcome_progress(lib_b, current_step='tour')
    assert after_reopen['welcome']['status'] == 'skipped'
    assert after_reopen['welcome']['first_run_settled'] is True
    assert after_reopen['welcome']['should_auto_open'] is False


def test_books_folder_confirm_and_switch_updates_binding_and_propagates_settlement(tmp_path: Path) -> None:
    fake_checkout = tmp_path / 'app-checkout'
    (fake_checkout / '.reading-room').mkdir(parents=True)
    binding = fake_checkout / '.reading-room' / 'local.json'
    folder_a = tmp_path / 'books-a'
    folder_a.mkdir()
    binding.write_text(json.dumps({'schema_version': 1, 'library_root': str(folder_a), 'frontend_source': 'prebuilt'}))

    lib_a = Library(folder_a)
    lib_a._binding_path = binding
    lib_a._checkout_path = fake_checkout
    onboarding.initialize(lib_a, timezone='UTC')

    # Confirm current folder first.
    confirmed = confirm_or_change_books_folder(lib_a, folder_path=str(folder_a))
    assert confirmed['ok'] is True
    assert confirmed['welcome']['books_folder']['confirmed'] is True
    assert confirmed['welcome']['books_folder']['pending_switch'] is False
    assert confirmed['welcome']['current_step'] == 'display'

    # Switch to a brand-new folder B.
    folder_b = tmp_path / 'books-b'
    switched = confirm_or_change_books_folder(lib_a, folder_path=str(folder_b))
    assert switched['ok'] is True
    assert switched['welcome']['books_folder']['chosen_path'] == str(folder_b.resolve())
    assert switched['welcome']['books_folder']['pending_switch'] is True
    assert (folder_b / '.library' / 'config.json').is_file()

    # Checkout binding updated and unrelated keys preserved.
    saved_binding = json.loads(binding.read_text())
    assert saved_binding['library_root'] == str(folder_b.resolve())
    assert saved_binding['frontend_source'] == 'prebuilt'

    # New folder has paid features strictly off.
    cfg_b = json.loads((folder_b / '.library' / 'config.json').read_text())
    assert cfg_b['semantic']['enabled'] is False
    assert cfg_b['assistant']['enabled'] is False
    assert cfg_b['metadata_review']['enabled'] is False

    # Switching back from B to A restores checkout binding to A and clears pending_switch.
    reverted = confirm_or_change_books_folder(lib_a, folder_path=f'{folder_a}/')
    assert reverted['welcome']['books_folder']['pending_switch'] is False
    assert json.loads(binding.read_text())['library_root'] == str(folder_a.resolve())

    # Switch to B again and verify completion propagates settlement to folder B.
    confirm_or_change_books_folder(lib_a, folder_path=str(folder_b))
    complete_welcome(lib_a)
    lib_b = Library(folder_b)
    state_b = welcome_state(lib_b)
    assert state_b['first_run_settled'] is True
    assert state_b['should_auto_open'] is False
    assert state_b['status'] == 'completed'


def test_books_folder_switch_preserves_existing_configured_target(tmp_path: Path) -> None:
    folder_a = tmp_path / 'fresh-a'
    folder_a.mkdir()
    lib_a = Library(folder_a)
    onboarding.initialize(lib_a, timezone='UTC')

    folder_existing = tmp_path / 'existing-books'
    folder_existing.mkdir()
    book_file = folder_existing / 'sample.txt'
    book_file.write_text('original untouched book content', encoding='utf-8')
    lib_existing = Library(folder_existing)
    onboarding.initialize(lib_existing, timezone='UTC')
    cfg = json.loads((lib_existing.state / 'config.json').read_text())
    cfg['personal_marker'] = 'keep-me'
    (lib_existing.state / 'config.json').write_text(json.dumps(cfg))
    (lib_existing.state / 'projects.json').write_text(json.dumps({'courses': {}, 'projects': {}}))

    confirm_or_change_books_folder(lib_a, folder_path=str(folder_existing))
    complete_welcome(lib_a)

    assert book_file.read_text(encoding='utf-8') == 'original untouched book content'
    assert json.loads((lib_existing.state / 'config.json').read_text())['personal_marker'] == 'keep-me'
    assert not (lib_existing.state / WELCOME_FILENAME).exists()


def test_books_folder_validation_rejects_unsafe_paths_and_symlinks(tmp_path: Path) -> None:
    fake_checkout = tmp_path / 'app-folder'
    fake_checkout.mkdir()
    root = tmp_path / 'books'
    root.mkdir()
    lib = Library(root)
    lib._checkout_path = fake_checkout
    onboarding.initialize(lib, timezone='UTC')

    for bad in [
        '',
        '   ',
        'relative/path',
        '/bad\x00path',
        '/bad\npath',
        '/',
        '/System',
        '/Applications',
        str(Path.home()),
        str(fake_checkout),
        str(fake_checkout / 'nested-books'),
    ]:
        with pytest.raises(ValueError):
            confirm_or_change_books_folder(lib, folder_path=bad)

    # Regular file instead of directory.
    regular_file = tmp_path / 'not-a-dir'
    regular_file.write_text('x')
    with pytest.raises(ValueError, match='folder'):
        confirm_or_change_books_folder(lib, folder_path=str(regular_file))

    # Symlinked target folder and symlinked ancestor.
    real_target = tmp_path / 'real-target'
    real_target.mkdir()
    sym_target = tmp_path / 'sym-target'
    sym_target.symlink_to(real_target)
    with pytest.raises(ValueError, match='symbolic link'):
        confirm_or_change_books_folder(lib, folder_path=str(sym_target))
    with pytest.raises(ValueError, match='symbolic link'):
        confirm_or_change_books_folder(lib, folder_path=str(sym_target / 'child'))

    # Symlinked binding file fails before creating the candidate target directory.
    (fake_checkout / '.reading-room').mkdir()
    decoy = tmp_path / 'decoy.json'
    decoy.write_text('{}')
    sym_binding = fake_checkout / '.reading-room' / 'local.json'
    sym_binding.symlink_to(decoy)
    lib._binding_path = sym_binding
    uncreated = tmp_path / 'should-not-be-created'
    with pytest.raises(ValueError, match='symbolic link'):
        confirm_or_change_books_folder(lib, folder_path=str(uncreated))
    assert not uncreated.exists()


@pytest.mark.parametrize(
    'bad_payload',
    [
        '{not json',
        '{"schema_version": 1, "status": "pending", "nan": NaN}',
        json.dumps({'schema_version': 99, 'status': 'pending', 'current_step': 'books-folder', 'completed_steps': [], 'first_run_settled': False, 'books_folder_confirmed': False}),
        json.dumps({'schema_version': 1, 'status': 'pending', 'current_step': 'books-folder', 'completed_steps': [], 'first_run_settled': 'yes', 'books_folder_confirmed': False}),
        json.dumps([1, 2, 3]),
    ],
)
def test_corrupt_welcome_state_never_breaks_search_and_can_recover(tmp_path: Path, bad_payload: str) -> None:
    root = tmp_path / 'corrupt'
    root.mkdir()
    lib = Library(root)
    onboarding.initialize(lib, timezone='UTC')
    (lib.state / WELCOME_FILENAME).write_text(bad_payload, encoding='utf-8')

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://127.0.0.1:8000')

    res_search = client.get('/api/ui/')
    assert res_search.status_code == 200
    prompt = res_search.json()['data']['welcome_prompt']
    assert prompt['should_auto_open'] is False
    assert prompt['unavailable'] is True

    res_welcome = client.get('/api/ui/welcome')
    assert res_welcome.status_code == 200
    assert res_welcome.json()['data']['state_unavailable'] is True

    # Recover cleanly by skipping.
    headers = _csrf_headers(client)
    res_skip = client.post('/api/welcome/skip', json={'fields': {}}, headers=headers)
    assert res_skip.status_code == 200
    assert res_skip.json()['welcome']['state_unavailable'] is False
    assert res_skip.json()['welcome']['status'] == 'skipped'


def test_symlink_welcome_file_is_isolated_on_read_and_rejected_on_write(tmp_path: Path) -> None:
    root = tmp_path / 'sym-welcome'
    root.mkdir()
    lib = Library(root)
    onboarding.initialize(lib, timezone='UTC')
    decoy = tmp_path / 'decoy-welcome.json'
    decoy.write_text('{}', encoding='utf-8')
    (lib.state / WELCOME_FILENAME).symlink_to(decoy)

    assert welcome_prompt(lib)['unavailable'] is True
    assert welcome_state(lib)['state_unavailable'] is True
    with pytest.raises(ValueError, match='symbolic link'):
        skip_welcome(lib)


def test_in_app_demo_sandbox_is_read_only_and_isolated(tmp_path: Path) -> None:
    root = tmp_path / 'empty-user-lib'
    root.mkdir()
    lib = Library(root)
    onboarding.initialize(lib, timezone='UTC')
    before = _snapshot_tree(root)

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://127.0.0.1:8000')

    ov = client.get('/api/welcome/demo')
    assert ov.status_code == 200
    ov_data = ov.json()
    assert ov_data['read_only'] is True
    assert ov_data['paid_features_off'] is True
    assert ov_data['book']['title'] == 'The River and the Thread'
    assert 'copper birds' in ov_data['sample_queries']

    sr = client.get('/api/welcome/demo/search', params={'q': 'copper birds'})
    assert sr.status_code == 200
    sr_data = sr.json()
    assert sr_data['engine'] == 'exact'
    assert sr_data['read_only'] is True
    assert len(sr_data['matches']) >= 1
    passage_id = sr_data['matches'][0]['id']
    assert 'Copper birds' in sr_data['matches'][0]['text']

    rd = client.get(f'/api/welcome/demo/read/{passage_id}')
    assert rd.status_code == 200
    rd_data = rd.json()
    assert any(b['selected'] for b in rd_data['blocks'])
    assert any('Copper birds' in b['text'] for b in rd_data['blocks'])

    ct = client.get(f'/api/welcome/demo/cite/{passage_id}')
    assert ct.status_code == 200
    ct_data = ct.json()
    assert 'The River and the Thread' in ct_data['full_note']
    assert len(ct_data['warnings']) >= 1

    # Invalid queries and IDs map to 400/404, never 422 or 500.
    assert client.get('/api/welcome/demo/search', params={'q': '   '}).status_code == 400
    assert client.get('/api/welcome/demo/read/passage_nonexistent_123').status_code == 404
    assert client.get('/api/welcome/demo/cite/passage_nonexistent_123').status_code == 404
    assert client.get('/api/welcome/demo/read/bad!id').status_code == 400

    # Pure unit helpers match HTTP behavior.
    assert demo_overview()['book']['title'] == 'The River and the Thread'
    assert len(demo_search('silver bells')['matches']) >= 1
    assert demo_read(passage_id)['passage_id'] == passage_id
    assert demo_cite(passage_id)['passage_id'] == passage_id

    # User's real books folder and `.library` were never touched by demo calls.
    assert _snapshot_tree(root) == before


def test_welcome_http_csrf_origin_and_validation_boundaries(tmp_path: Path) -> None:
    root = tmp_path / 'http-sec'
    root.mkdir()
    lib = Library(root)
    onboarding.initialize(lib, timezone='UTC')

    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://127.0.0.1:8000')
    headers = _csrf_headers(client)

    # Missing Origin -> 403
    assert client.post('/api/welcome/skip', json={'fields': {}}).status_code == 403
    # Missing CSRF token -> 403
    assert client.post('/api/welcome/skip', json={'fields': {}}, headers=ORIGIN).status_code == 403
    # Unsupported Content-Type -> 415
    assert client.post('/api/welcome/skip', content='plain', headers={**headers, 'Content-Type': 'text/plain'}).status_code == 415
    # Unknown step -> 400
    bad_step = client.post('/api/welcome/progress', json={'fields': {'current_step': 'nonexistent'}}, headers=headers)
    assert bad_step.status_code == 400
    assert 'error' in bad_step.json()
    # Explicit empty folder_path -> 400
    bad_folder = client.post('/api/welcome/books-folder', json={'fields': {'folder_path': '   '}}, headers=headers)
    assert bad_folder.status_code == 400


def test_run_library_exports_binding_path_only_for_checkout_binding(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location('run_library', CHECKOUT / 'scripts' / 'run_library.py')
    assert spec is not None and spec.loader is not None
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)

    (tmp_path / '.reading-room').mkdir()
    books = tmp_path / 'books'
    books.mkdir()
    binding = tmp_path / '.reading-room' / 'local.json'
    binding.write_text(json.dumps({'library_root': str(books)}))

    env_bound = launcher.environment(tmp_path, ['app'], {})
    assert env_bound['LIBRARY_ROOT'] == str(books)
    assert env_bound['READING_ROOM_BINDING_PATH'] == str(binding)

    env_explicit_env = launcher.environment(
        tmp_path,
        ['app'],
        {
            'LIBRARY_ROOT': str(books),
            'READING_ROOM_BINDING_PATH': str(binding),
            'READING_ROOM_ROOT_SOURCE': 'checkout binding',
        },
    )
    assert 'READING_ROOM_BINDING_PATH' not in env_explicit_env
    assert 'READING_ROOM_ROOT_SOURCE' not in env_explicit_env

    env_explicit_flag = launcher.environment(
        tmp_path,
        ['--root', str(books), 'app'],
        {
            'READING_ROOM_BINDING_PATH': str(binding),
            'READING_ROOM_ROOT_SOURCE': 'checkout binding',
        },
    )
    assert 'READING_ROOM_BINDING_PATH' not in env_explicit_flag
    assert 'READING_ROOM_ROOT_SOURCE' not in env_explicit_flag


def test_folder_switch_preserves_unfinished_progress_and_never_overwrites_target_record(tmp_path: Path) -> None:
    fake_checkout = tmp_path / 'checkout'
    (fake_checkout / '.reading-room').mkdir(parents=True)
    binding = fake_checkout / '.reading-room' / 'local.json'
    folder_a = tmp_path / 'books-a'
    folder_a.mkdir()
    binding.write_text(json.dumps({'schema_version': 1, 'library_root': str(folder_a)}))

    lib_a = Library(folder_a)
    lib_a._binding_path = binding
    lib_a._checkout_path = fake_checkout
    onboarding.initialize(lib_a, timezone='UTC')

    folder_b = tmp_path / 'books-b'
    confirm_or_change_books_folder(lib_a, folder_path=str(folder_b))
    update_welcome_progress(lib_a, current_step='tour', completed_step='display')

    # Reopening in folder B before finishing welcome resumes at Step 3 with Steps 1-2 done.
    lib_b = Library(folder_b)
    state_b = welcome_state(lib_b)
    assert state_b['status'] == 'in_progress'
    assert state_b['first_run_settled'] is False
    assert state_b['should_auto_open'] is True
    assert state_b['current_step'] == 'tour'
    assert state_b['step_number'] == 3
    assert state_b['completed_steps'] == ['books-folder', 'display']
    assert state_b['books_folder']['confirmed'] is True
    assert state_b['books_folder']['pending_switch'] is False

    # Switching to a folder C that already has its own independent welcome progress never overwrites C.
    folder_c = tmp_path / 'books-c'
    folder_c.mkdir()
    lib_c = Library(folder_c)
    onboarding.initialize(lib_c, timezone='UTC')
    (lib_c.state / WELCOME_FILENAME).write_text(
        json.dumps({
            'schema_version': 1,
            'status': 'in_progress',
            'current_step': 'demo',
            'completed_steps': ['books-folder', 'display', 'tour'],
            'first_run_settled': False,
            'books_folder_confirmed': True,
            'chosen_books_folder': str(folder_c.resolve()),
            'started_at': '2026-01-01T00:00:00Z',
            'updated_at': '2026-01-01T00:00:00Z',
            'completed_at': None,
            'skipped_at': None,
        })
    )
    confirm_or_change_books_folder(lib_a, folder_path=str(folder_c))
    update_welcome_progress(lib_a, current_step='display')
    state_c = welcome_state(lib_c)
    assert state_c['current_step'] == 'demo'
    assert state_c['completed_steps'] == ['books-folder', 'display', 'tour']


def test_checkout_binding_commits_last_and_stays_intact_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_checkout = tmp_path / 'checkout'
    (fake_checkout / '.reading-room').mkdir(parents=True)
    binding = fake_checkout / '.reading-room' / 'local.json'
    folder_a = tmp_path / 'books-a'
    folder_a.mkdir()
    binding.write_text(json.dumps({'schema_version': 1, 'library_root': str(folder_a)}))

    lib_a = Library(folder_a)
    lib_a._binding_path = binding
    lib_a._checkout_path = fake_checkout
    onboarding.initialize(lib_a, timezone='UTC')

    # Case 1: writing A's welcome.json fails -> binding must still point to folder A.
    decoy = tmp_path / 'decoy-welcome.json'
    decoy.write_text('{}')
    (lib_a.state / WELCOME_FILENAME).symlink_to(decoy)
    folder_b = tmp_path / 'books-b'
    with pytest.raises(ValueError, match='symbolic link'):
        confirm_or_change_books_folder(lib_a, folder_path=str(folder_b))
    assert json.loads(binding.read_text())['library_root'] == str(folder_a)
    assert not (folder_b / '.library' / WELCOME_FILENAME).exists()

    # Case 2: committing the binding fails at the end -> A and newly mirrored B roll back.
    (lib_a.state / WELCOME_FILENAME).unlink()

    def fail_binding(path: Path, target_root: Path) -> None:
        raise OSError(errno.EACCES, 'Permission denied')

    monkeypatch.setattr(welcome_mod, '_save_checkout_binding', fail_binding)
    folder_c = tmp_path / 'books-c'
    with pytest.raises(ValueError, match='Permission denied'):
        confirm_or_change_books_folder(lib_a, folder_path=str(folder_c))
    assert json.loads(binding.read_text())['library_root'] == str(folder_a)
    assert not (lib_a.state / WELCOME_FILENAME).exists()
    assert not (folder_c / '.library' / WELCOME_FILENAME).exists()


def test_welcome_prompt_is_o1_on_settled_and_in_progress_libraries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'settled-fast'
    root.mkdir()
    lib = Library(root)
    onboarding.initialize(lib, timezone='UTC')
    complete_welcome(lib)

    def forbid(*args, **kwargs):
        raise AssertionError('welcome_prompt must not parse catalog, index, or assistant cost ledger')

    monkeypatch.setattr(welcome_mod, 'assistant_config_summary', forbid)
    monkeypatch.setattr(welcome_mod, '_read_indexed_book_count', forbid)
    monkeypatch.setattr(welcome_mod, '_catalog_has_content', forbid)
    monkeypatch.setattr(welcome_mod, 'is_existing_configured_library', forbid)

    prompt = welcome_prompt(lib)
    assert prompt['should_auto_open'] is False
    assert prompt['first_run_settled'] is True
    assert prompt['status'] == 'completed'
    assert prompt['unavailable'] is False

    # In-progress welcome.json also resolves without reading catalog/index/cost ledger.
    root_prog = tmp_path / 'progress-fast'
    root_prog.mkdir()
    lib_prog = Library(root_prog)
    onboarding.initialize(lib_prog, timezone='UTC')
    (lib_prog.state / WELCOME_FILENAME).write_text(
        json.dumps({
            'schema_version': 1,
            'status': 'in_progress',
            'current_step': 'tour',
            'completed_steps': ['books-folder', 'display'],
            'first_run_settled': False,
            'books_folder_confirmed': True,
            'chosen_books_folder': str(root_prog.resolve()),
            'started_at': '2026-12-07T00:00:00Z',
            'updated_at': '2026-12-07T00:00:00Z',
            'completed_at': None,
            'skipped_at': None,
        })
    )
    prompt_prog = welcome_prompt(lib_prog)
    assert prompt_prog['should_auto_open'] is True
    assert prompt_prog['current_step'] == 'tour'
    assert prompt_prog['step_number'] == 3


def test_indexed_book_count_reads_active_exact_index_and_marks_unavailable_distinct_from_zero(
    tmp_path: Path,
) -> None:
    # 1. Fresh library (no current.json) -> confirmed 0.
    fresh = tmp_path / 'fresh-count'
    fresh.mkdir()
    lib_fresh = Library(fresh)
    onboarding.initialize(lib_fresh, timezone='UTC')
    assert welcome_state(lib_fresh)['books_folder']['book_count'] == 0

    # 2. Unindexed catalog.json records without current.json -> still 0 indexed books.
    (lib_fresh.state / 'catalog.json').write_text(
        json.dumps({'schema_version': 1, 'works': {'w1': {'id': 'w1'}}, 'files': {}})
    )
    assert welcome_state(lib_fresh)['books_folder']['book_count'] == 0

    # 3. Active sharded exact index (real synced synthetic book) -> 1 indexed book.
    demo_lib = create_demo(tmp_path / 'synced-sharded')
    assert welcome_state(demo_lib)['books_folder']['book_count'] == 1

    # 4. Active legacy monolithic SQLite exact index -> exact COUNT(*) from works table.
    legacy = tmp_path / 'legacy-sqlite'
    legacy.mkdir()
    lib_legacy = Library(legacy)
    onboarding.initialize(lib_legacy, timezone='UTC')
    gen_dir = lib_legacy.state / 'generations'
    gen_dir.mkdir(parents=True, exist_ok=True)
    db_file = gen_dir / 'gen_legacy.sqlite3'
    with open_sqlite(db_file) as conn:
        conn.execute('CREATE TABLE works (id TEXT PRIMARY KEY, title TEXT, data TEXT)')
        conn.execute("INSERT INTO works VALUES ('w1', 'Book One', '{}'), ('w2', 'Book Two', '{}')")
        conn.commit()
    (lib_legacy.state / 'current.json').write_text(
        json.dumps({'generation': 'gen_legacy', 'database': 'gen_legacy.sqlite3'})
    )
    assert welcome_state(lib_legacy)['books_folder']['book_count'] == 2

    # 5. Corrupt or unreadable current.json / missing active DB -> None (distinct from 0).
    (lib_legacy.state / 'current.json').write_text('{corrupt json')
    assert welcome_state(lib_legacy)['books_folder']['book_count'] is None

    (lib_legacy.state / 'current.json').write_text(
        json.dumps({'generation': 'gen_missing', 'database': 'missing.sqlite3'})
    )
    assert welcome_state(lib_legacy)['books_folder']['book_count'] is None


def test_books_folder_messages_describe_paid_ai_accurately(tmp_path: Path) -> None:
    # Existing library with semantic enabled: confirming current folder must NOT claim paid AI stays off.
    existing_paid = tmp_path / 'existing-paid'
    existing_paid.mkdir()
    lib_paid = Library(existing_paid)
    onboarding.initialize(lib_paid, timezone='UTC')
    cfg = json.loads((lib_paid.state / 'config.json').read_text())
    cfg['semantic'] = {'enabled': True, 'full_build_approved': True}
    (lib_paid.state / 'config.json').write_text(json.dumps(cfg))

    confirm_res = confirm_or_change_books_folder(lib_paid, folder_path=str(existing_paid))
    assert 'kept unchanged' in confirm_res['message']
    assert 'stay off' not in confirm_res['message'].lower()
    assert 'remain off' not in confirm_res['message'].lower()

    # Switching from a fresh library to an existing library with assistant enabled must NOT claim paid AI is off.
    fresh = tmp_path / 'fresh-src'
    fresh.mkdir()
    lib_fresh = Library(fresh)
    onboarding.initialize(lib_fresh, timezone='UTC')

    target_paid = tmp_path / 'target-paid'
    target_paid.mkdir()
    lib_target = Library(target_paid)
    onboarding.initialize(lib_target, timezone='UTC')
    tcfg = json.loads((lib_target.state / 'config.json').read_text())
    tcfg['assistant']['enabled'] = True
    tcfg['assistant']['consent_recorded_at'] = '2026-12-01T00:00:00Z'
    tcfg['assistant']['consent_evidence'] = 'User explicitly consented in AI assistant settings.'
    (lib_target.state / 'config.json').write_text(json.dumps(tcfg))

    switch_res = confirm_or_change_books_folder(lib_fresh, folder_path=str(target_paid))
    assert 'kept unchanged' in switch_res['message']
    assert 'remain off' not in switch_res['message'].lower()
    assert 'paid ai features off' not in switch_res['message'].lower()

    # Unreadable config.json must never report all_paid_features_off=True or claim paid AI is off.
    (lib_target.state / 'config.json').write_text('{bad json')
    bad_state = welcome_state(lib_target)
    assert bad_state['assistant']['unavailable'] is True
    assert bad_state['assistant']['all_paid_features_off'] is False
    bad_confirm = confirm_or_change_books_folder(lib_target, folder_path=str(target_paid))
    assert 'not changed' in bad_confirm['message']
    assert 'stay off' not in bad_confirm['message'].lower()


def test_concurrent_books_folder_saves_serialize_welcome_and_binding_and_prevent_stale_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_checkout = tmp_path / 'checkout'
    (fake_checkout / '.reading-room').mkdir(parents=True)
    binding = fake_checkout / '.reading-room' / 'local.json'
    folder_a = tmp_path / 'books-a'
    folder_a.mkdir()
    binding.write_text(json.dumps({'schema_version': 1, 'library_root': str(folder_a)}))

    lib_a = Library(folder_a)
    lib_a._binding_path = binding
    lib_a._checkout_path = fake_checkout
    onboarding.initialize(lib_a, timezone='UTC')

    folder_b = tmp_path / 'books-b'
    folder_c = tmp_path / 'books-c'

    # Case 1: two concurrent folder saves serialize welcome.json + local.json under one lock.
    orig_save = welcome_mod._save_checkout_binding
    events: list[str] = []
    events_lock = threading.Lock()
    first_entered = threading.Event()

    def slow_save(path: Path, target_root: Path) -> None:
        with events_lock:
            events.append('enter')
        first_entered.set()
        time.sleep(0.05)
        orig_save(path, target_root)
        with events_lock:
            events.append('exit')

    monkeypatch.setattr(welcome_mod, '_save_checkout_binding', slow_save)
    errors: list[Exception] = []

    def run_switch(target: Path) -> None:
        try:
            confirm_or_change_books_folder(lib_a, folder_path=str(target))
        except Exception as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    t1 = threading.Thread(target=run_switch, args=(folder_b,))
    t2 = threading.Thread(target=run_switch, args=(folder_c,))
    t1.start()
    assert first_entered.wait(timeout=5.0)
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert not errors
    assert events == ['enter', 'exit', 'enter', 'exit']
    assert welcome_state(lib_a)['books_folder']['chosen_path'] == json.loads(binding.read_text())['library_root']

    # Case 2: a failing binding write rolls back inside the shared lock without clobbering a concurrent save.
    folder_d = tmp_path / 'books-d'
    folder_e = tmp_path / 'books-e'
    fail_entered = threading.Event()
    t_fail_errors: list[Exception] = []
    t_ok_errors: list[Exception] = []

    def fail_for_d_only(path: Path, target_root: Path) -> None:
        if target_root == folder_d.resolve():
            fail_entered.set()
            time.sleep(0.05)
            raise OSError(errno.EIO, 'transient binding error')
        orig_save(path, target_root)

    monkeypatch.setattr(welcome_mod, '_save_checkout_binding', fail_for_d_only)

    def run_fail() -> None:
        try:
            confirm_or_change_books_folder(lib_a, folder_path=str(folder_d))
        except Exception as exc:
            t_fail_errors.append(exc)

    def run_ok() -> None:
        try:
            confirm_or_change_books_folder(lib_a, folder_path=str(folder_e))
        except Exception as exc:  # pragma: no cover - asserted empty below
            t_ok_errors.append(exc)

    tf = threading.Thread(target=run_fail)
    tok = threading.Thread(target=run_ok)
    tf.start()
    assert fail_entered.wait(timeout=5.0)
    tok.start()
    tf.join(timeout=10.0)
    tok.join(timeout=10.0)

    assert len(t_fail_errors) == 1
    assert isinstance(t_fail_errors[0], ValueError)
    assert not t_ok_errors
    assert welcome_state(lib_a)['books_folder']['chosen_path'] == str(folder_e.resolve())
    assert json.loads(binding.read_text())['library_root'] == str(folder_e.resolve())


def test_settlement_mirroring_preserves_independent_target_tour_and_settles_reopened_fresh_switch(
    tmp_path: Path,
) -> None:
    # Case 1: independent unfinished welcome.json in target folder C must NOT be overwritten on complete or skip.
    folder_a = tmp_path / 'src-a'
    folder_a.mkdir()
    lib_a = Library(folder_a)
    onboarding.initialize(lib_a, timezone='UTC')

    folder_c = tmp_path / 'independent-c'
    folder_c.mkdir()
    lib_c = Library(folder_c)
    onboarding.initialize(lib_c, timezone='UTC')
    independent_record = {
        'schema_version': 1,
        'status': 'in_progress',
        'current_step': 'demo',
        'completed_steps': ['books-folder', 'display', 'tour'],
        'first_run_settled': False,
        'books_folder_confirmed': True,
        'chosen_books_folder': str(folder_c.resolve()),
        'started_at': '2026-01-01T00:00:00Z',
        'updated_at': '2026-01-01T00:05:00Z',
        'completed_at': None,
        'skipped_at': None,
    }
    (lib_c.state / WELCOME_FILENAME).write_text(json.dumps(independent_record))

    confirm_or_change_books_folder(lib_a, folder_path=str(folder_c))
    skip_welcome(lib_a)
    state_c_after_skip = welcome_state(lib_c)
    assert state_c_after_skip['status'] == 'in_progress'
    assert state_c_after_skip['first_run_settled'] is False
    assert state_c_after_skip['should_auto_open'] is True
    assert state_c_after_skip['current_step'] == 'demo'
    assert state_c_after_skip['completed_steps'] == ['books-folder', 'display', 'tour']

    complete_welcome(lib_a)
    state_c_after_complete = welcome_state(lib_c)
    assert state_c_after_complete['status'] == 'in_progress'
    assert state_c_after_complete['first_run_settled'] is False
    assert state_c_after_complete['current_step'] == 'demo'

    # Case 2: reopening Welcome on an already-settled library, switching to a brand-new fresh folder B,
    # and completing Welcome settles folder B so relaunching in B does not reopen the finished tour.
    settled_a = tmp_path / 'settled-a'
    settled_a.mkdir()
    lib_settled = Library(settled_a)
    onboarding.initialize(lib_settled, timezone='UTC')
    complete_welcome(lib_settled)

    fresh_b = tmp_path / 'fresh-b'
    switched = confirm_or_change_books_folder(lib_settled, folder_path=str(fresh_b))
    assert switched['welcome']['first_run_settled'] is True
    assert switched['welcome']['books_folder']['pending_switch'] is True
    assert not (fresh_b / '.library' / WELCOME_FILENAME).exists()

    complete_welcome(lib_settled)
    state_b = welcome_state(Library(fresh_b))
    assert state_b['status'] == 'completed'
    assert state_b['first_run_settled'] is True
    assert state_b['should_auto_open'] is False
