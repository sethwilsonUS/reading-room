"""Synthetic tests for offline Record fingerprints (core, service, CLI, web, and OpenAPI)."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import shutil
import sys

from fastapi.testclient import TestClient
import pytest

from book_library import cli
from book_library.service import Library
from book_library.web import create_app
from book_library.work_record import (
    Actor,
    FINGERPRINT_FORMAT_VERSION,
    WorkRecordIntegrityError,
    WorkRecordStore,
    build_entry,
    compute_record_tag,
    parse_record_fingerprint,
)
from book_library.work_record.store import HEAD_FILENAME, LOG_FILENAME
from book_library.work_records import WORK_RECORDS_DIRNAME


def _run_cli(monkeypatch, capsys, root: Path, *argv: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), *argv])
    for key in ('LIBRARY_PROJECT', 'LIBRARY_AGENT_NAME'):
        monkeypatch.delenv(key, raising=False)
    if env:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
    code = cli.main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _csrf_client(lib: Library) -> tuple[TestClient, dict[str, str]]:
    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://127.0.0.1')
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    token = boot.json()['csrf']
    headers = {
        'Origin': 'http://127.0.0.1',
        'X-CSRF-Token': token,
    }
    return client, headers


def test_work_record_package_stays_pure_stdlib() -> None:
    """work_record modules never import other book_library internals or third-party packages."""
    pkg_dir = Path(__file__).resolve().parents[1] / 'src' / 'book_library' / 'work_record'
    stdlib_names = sys.stdlib_module_names
    for py_file in sorted(pkg_dir.glob('*.py')):
        tree = ast.parse(py_file.read_text(encoding='utf-8'), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split('.')[0]
                    assert top in stdlib_names, f'{py_file.name} imports non-stdlib module {alias.name!r}'
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    assert node.level == 1, f'{py_file.name} escapes work_record with relative import level {node.level}'
                    continue
                assert node.module is not None
                top = node.module.split('.')[0]
                assert top in stdlib_names, f'{py_file.name} imports non-stdlib module {node.module!r}'


def test_fingerprint_format_is_ascii_paste_safe_and_private(tmp_path: Path) -> None:
    """Produced fingerprints are single-line ASCII, free of personal data, and offer a spoken summary."""
    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Spring 2027', title='Confidential Seminar Name')
    project = lib.create_project(title='Private Student Draft Title', course_id=course['id'])

    produced = lib.produce_work_record_fingerprint(
        project['id'],
        note='Canvas comment, Paper 1 outline',
        timestamp='2026-12-06T03:04:05+00:00',
    )
    fp = produced['fingerprint']
    assert fp.startswith(f'{FINGERPRINT_FORMAT_VERSION} ')
    assert fp.isascii()
    assert '\n' not in fp and '\r' not in fp and '\t' not in fp
    for bad_char in ('_', '*', '~', '`', '<', '>', '&', '"', "'", '/', '+', '[', ']', '(', ')'):
        assert bad_char not in fp

    # Zero project title, course name, note text, or raw project ID leaks into the fingerprint.
    for private_text in ('Private', 'Student', 'Draft', 'Confidential', 'Seminar', 'Canvas', project['id']):
        assert private_text not in fp

    parsed = parse_record_fingerprint(fp)
    assert parsed.format_version == FINGERPRINT_FORMAT_VERSION
    assert parsed.record_tag == compute_record_tag(project['id'])
    assert parsed.head_seq == 1
    assert parsed.utc_time == '2026-12-06T03:04:05Z'
    assert parsed.spoken_summary == 'Sequence 1, December 6, 2026 at 03:04:05 UTC'
    assert produced['spoken_summary'] == parsed.spoken_summary

    # The recorded entry lands AFTER the head it fingerprints so the fingerprint remains valid.
    entry = produced['entry']
    assert entry['entry_type'] == 'record_fingerprint_shared'
    assert entry['actor']['kind'] == 'user'
    assert entry['seq'] == 2
    assert entry['details']['fingerprinted_seq'] == 1
    assert entry['details']['fingerprint'] == fp
    assert entry['details']['note'] == 'Canvas comment, Paper 1 outline'
    assert entry['details']['delivery_claimed'] is False

    # Verifying immediately reports 1 entry added since (the record_fingerprint_shared entry itself).
    verified_now = lib.verify_work_record(project['id'], against=fp)
    assert verified_now['valid'] is True
    assert verified_now['status'] == 'valid'
    assert verified_now['failure_code'] is None
    assert verified_now['chain_valid'] is True
    assert verified_now['fingerprinted_seq'] == 1
    assert verified_now['entries_added_since'] == 1
    assert '1 entry added' in verified_now['message']

    # Appending subsequent entries keeps the fingerprint valid and increments entries_added_since.
    lib.add_manual_ai_entry(
        project['id'],
        event_date='2026-12-06',
        tool='Synthetic Assistant',
        description='Checked outline transitions.',
    )
    lib.record_work_entry(
        project['id'],
        actor=Actor.user(),
        entry_type='author_note',
        summary='Drafted section 2 notes.',
    )
    verified_later = lib.verify_work_record(project['id'], against=fp)
    assert verified_later['valid'] is True
    assert verified_later['entries_added_since'] == 3
    assert '3 entries added' in verified_later['message']


def test_fingerprint_detects_rebuild_truncation_foreign_malformed_and_tampering(tmp_path: Path) -> None:
    """Verify detects full rebuilds (different timestamps), truncation, foreign, malformed, and tampering."""
    store = WorkRecordStore(tmp_path / 'records')
    rec_a = 'proj_alpha'
    rec_b = 'proj_beta'

    store.append(
        rec_a,
        actor=Actor.user(),
        entry_type='work_record_enabled',
        category='record_event',
        summary='Enabled Project work record.',
        details={'enabled': True, 'source': 'project'},
        timestamp='2026-12-01T10:00:00+00:00',
    )
    e2 = store.append(
        rec_a,
        actor=Actor.user(),
        entry_type='author_note',
        category='author_work',
        summary='Outlined main argument.',
        timestamp='2026-12-01T11:00:00+00:00',
    )
    produced = store.produce_fingerprint(
        rec_a,
        note='Email to self',
        timestamp='2026-12-01T12:00:00+00:00',
    )
    fp = produced['fingerprint']
    assert produced['fingerprinted_seq'] == 2
    assert produced['fingerprinted_hash'] == e2.content_hash

    # 1. Foreign / other record.
    store.append(
        rec_b,
        actor=Actor.user(),
        entry_type='work_record_enabled',
        category='record_event',
        summary='Enabled Project work record.',
        timestamp='2026-12-01T10:00:00+00:00',
    )
    foreign_res = store.verify_fingerprint(rec_b, fp)
    assert foreign_res.valid is False
    assert foreign_res.failure_code == 'unknown_or_other_record'

    # Unknown rec tag even with matching seq and hash.
    bogus_tag_fp = fp.replace(f"rec={compute_record_tag(rec_a)}", 'rec=ffffffffffffffff')
    unknown_res = store.verify_fingerprint(rec_a, bogus_tag_fp)
    assert unknown_res.valid is False
    assert unknown_res.failure_code == 'unknown_or_other_record'

    # 2. Malformed fingerprints.
    for bad_fp in (
        '',
        '   ',
        'RRFP2 rec=0123456789abcdef seq=1 sha256=' + 'a' * 64 + ' utc=2026-12-01T12:00:00Z',
        fp + '\nextra',
        fp.replace('utc=2026-12-01T12:00:00Z', 'utc=2026-02-30T12:00:00Z'),
        fp.replace('seq=2', 'seq=0'),
        fp.replace(e2.content_hash, e2.content_hash[:63]),
        'not a fingerprint',
        'RRFP1 rec=0123456789abcdef seq=2 sha256=' + 'a' * 64 + ' utc=2026-12-01T12:00:00Z \u2014',
    ):
        malformed_res = store.verify_fingerprint(rec_a, bad_fp)
        assert malformed_res.valid is False
        assert malformed_res.failure_code == 'malformed_fingerprint'

    # 3. Full-rebuild detection: identical content, different timestamps -> chain valid, hash_mismatch!
    rebuilt_dir = tmp_path / 'rebuilt-records'
    rebuilt_store = WorkRecordStore(rebuilt_dir)
    rebuilt_store.append(
        rec_a,
        actor=Actor.user(),
        entry_type='work_record_enabled',
        category='record_event',
        summary='Enabled Project work record.',
        details={'enabled': True, 'source': 'project'},
        timestamp='2026-12-02T10:00:00+00:00',
    )
    rebuilt_store.append(
        rec_a,
        actor=Actor.user(),
        entry_type='author_note',
        category='author_work',
        summary='Outlined main argument.',
        timestamp='2026-12-02T11:00:00+00:00',
    )
    rebuilt_res = rebuilt_store.verify_fingerprint(rec_a, fp)
    assert rebuilt_res.valid is False
    assert rebuilt_res.chain_valid is True
    assert rebuilt_res.failure_code == 'hash_mismatch'

    # 4. Truncation below fingerprinted sequence -> sequence_beyond_head!
    trunc_dir = tmp_path / 'truncated-records'
    trunc_store = WorkRecordStore(trunc_dir)
    trunc_store.append(
        rec_a,
        actor=Actor.user(),
        entry_type='work_record_enabled',
        category='record_event',
        summary='Enabled Project work record.',
        details={'enabled': True, 'source': 'project'},
        timestamp='2026-12-01T10:00:00+00:00',
    )
    trunc_res = trunc_store.verify_fingerprint(rec_a, fp)
    assert trunc_res.valid is False
    assert trunc_res.chain_valid is True
    assert trunc_res.failure_code == 'sequence_beyond_head'

    # 5. Chain tampering -> produce refuses & verify fails with chain_tampering!
    log_path = tmp_path / 'records' / rec_a / LOG_FILENAME
    raw_lines = log_path.read_text(encoding='utf-8').splitlines()
    obj = json.loads(raw_lines[1])
    obj['summary'] = 'Tampered summary.'
    raw_lines[1] = json.dumps(obj)
    log_path.write_text('\n'.join(raw_lines) + '\n', encoding='utf-8')

    with pytest.raises(WorkRecordIntegrityError):
        store.produce_fingerprint(rec_a)
    tampered_res = store.verify_fingerprint(rec_a, fp)
    assert tampered_res.valid is False
    assert tampered_res.chain_valid is False
    assert tampered_res.failure_code == 'chain_tampering'


def test_fingerprint_fails_closed_for_archived_disabled_invalid_and_empty_records(tmp_path: Path) -> None:
    """Archived, invalid, disabled, and empty projects refuse to produce and fail verification cleanly."""
    lib = Library(tmp_path / 'books')
    disabled_proj = lib.create_project(title='Standalone Disabled', work_record_enabled=False)
    course = lib.create_course(term='Spring 2027', title='Ethics Course')
    active_proj = lib.create_project(title='Course Essay', course_id=course['id'])

    # Disabled project produces nothing and creates no directory.
    disabled_dir = lib.state / WORK_RECORDS_DIRNAME / disabled_proj['id']
    assert not disabled_dir.exists()
    with pytest.raises(ValueError, match='Enable the Project work record'):
        lib.produce_work_record_fingerprint(disabled_proj['id'])
    assert not disabled_dir.exists()

    # Valid fingerprint from active_proj fails cleanly against disabled_proj and creates no directory.
    fp = lib.produce_work_record_fingerprint(active_proj['id'])['fingerprint']
    disabled_verify = lib.verify_work_record(disabled_proj['id'], against=fp)
    assert disabled_verify['valid'] is False
    assert not disabled_dir.exists()

    # Self-tag on disabled_proj (if simulated or deleted) fails with sequence_beyond_head and mentions off/0 entries.
    self_tag_fp = (
        f'{FINGERPRINT_FORMAT_VERSION} rec={compute_record_tag(disabled_proj["id"])} '
        f'seq=1 sha256={"b" * 64} utc=2026-12-06T03:00:00Z'
    )
    disabled_self_verify = lib.verify_work_record(disabled_proj['id'], against=self_tag_fp)
    assert disabled_self_verify['valid'] is False
    assert disabled_self_verify['failure_code'] == 'sequence_beyond_head'
    assert 'off' in disabled_self_verify['message'].lower()
    assert not disabled_dir.exists()

    # Archived project refuses to produce a fingerprint.
    lib.archive_project(active_proj['id'])
    with pytest.raises(ValueError, match='archived project'):
        lib.produce_work_record_fingerprint(active_proj['id'])
    # Existing entries on archived project still verify cleanly!
    archived_verify = lib.verify_work_record(active_proj['id'], against=fp)
    assert archived_verify['valid'] is True

    # Deleted/empty enabled project refuses to produce and creates no directory.
    lib.unarchive_project(active_proj['id'])
    lib.delete_work_record(
        active_proj['id'],
        confirm=True,
        confirm_project_id=active_proj['id'],
        acknowledge_retention_risk=True,
    )
    active_dir = lib.state / WORK_RECORDS_DIRNAME / active_proj['id']
    assert not (active_dir / HEAD_FILENAME).exists()
    with pytest.raises(ValueError, match='at least one work-record entry'):
        lib.produce_work_record_fingerprint(active_proj['id'])
    assert not (active_dir / LOG_FILENAME).exists()

    # Invalid / unknown project fails cleanly.
    with pytest.raises(ValueError):
        lib.produce_work_record_fingerprint('bad project id!')
    with pytest.raises(LookupError):
        lib.produce_work_record_fingerprint('proj_nonexistent')
    with pytest.raises(LookupError):
        lib.verify_work_record('proj_nonexistent', against=fp)


def test_agent_fingerprint_attribution_blocks_delivery_claims_and_enforces_policy(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Agent CLI fingerprint requests attribute honestly to the agent, never claim delivery, and honor policy."""
    root = tmp_path / 'books'
    lib = Library(root)
    course = lib.create_course(term='Spring 2027', title='Course')
    proj = lib.create_project(title='Paper 1', course_id=course['id'])

    # 1. Agent CLI call with --agent-name attributes to the agent and sets delivery_claimed=False.
    code, out, err = _run_cli(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'fingerprint',
        proj['id'],
        '--agent-name',
        'codex',
        '--note',
        'Requested draft fingerprint',
        '--json',
    )
    assert code == 0, err
    payload = json.loads(out)
    assert payload['actor']['kind'] == 'agent'
    assert payload['actor']['name'] == 'codex'
    assert payload['delivery_claimed'] is False
    assert payload['entry']['entry_type'] == 'record_fingerprint_shared'
    assert payload['entry']['category'] == 'ai_assistance'
    assert 'not delivered by agent' in payload['entry']['summary'].lower()

    # 2. Verify CLI round-trip works in agent mode too (and fails with exit code 1 on mismatch).
    v_code, v_out, v_err = _run_cli(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'verify',
        proj['id'],
        '--against',
        payload['fingerprint'],
        '--agent-name',
        'antigravity',
        '--json',
    )
    assert v_code == 0, v_err
    v_payload = json.loads(v_out)
    assert v_payload['valid'] is True
    assert v_payload['entries_added_since'] == 1

    bad_code, bad_out, _ = _run_cli(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'verify',
        proj['id'],
        '--against',
        'malformed',
        '--json',
    )
    assert bad_code == 1
    assert json.loads(bad_out)['failure_code'] == 'malformed_fingerprint'

    # Non-JSON plain-text CLI output prints fingerprint + spoken summary.
    plain_code, plain_out, plain_err = _run_cli(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'fingerprint',
        proj['id'],
        '--note',
        'Plain text check',
    )
    assert plain_code == 0, plain_err
    plain_lines = [line for line in plain_out.strip().splitlines() if line.strip()]
    assert len(plain_lines) == 2
    assert plain_lines[0].startswith(f'{FINGERPRINT_FORMAT_VERSION} ')
    assert plain_lines[1].startswith('Spoken summary: Sequence ')

    pv_code, pv_out, pv_err = _run_cli(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'verify',
        proj['id'],
        '--against',
        plain_lines[0],
    )
    assert pv_code == 0, pv_err
    assert 'Full chain verified' in pv_out
    assert '1 entry added' in pv_out

    # 3. Direct build_entry forbids agent delivery claims on record_fingerprint_shared,
    #    and record_work_entry forbids manual spoofing of record_fingerprint_shared.
    with pytest.raises(ValueError, match='cannot claim delivery'):
        build_entry(
            record_id=proj['id'],
            seq=1,
            prev_hash='0' * 64,
            actor=Actor.agent('codex'),
            entry_type='record_fingerprint_shared',
            category='ai_assistance',
            summary='Spoofed delivery.',
            details={'delivered_to': 'Canvas'},
        )
    with pytest.raises(ValueError, match='work-record fingerprint'):
        lib.record_work_entry(
            proj['id'],
            actor=Actor.user(),
            entry_type='record_fingerprint_shared',
            summary='Manual spoof',
        )

    # 4. --against is rejected on non-verify actions.
    err_code, _, err_msg = _run_cli(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'show',
        proj['id'],
        '--against',
        payload['fingerprint'],
        '--json',
    )
    assert err_code == 1
    assert '--against' in err_msg

    # 5. Project AI policy forbid_all_ai blocks agent fingerprint requests and logs a refusal.
    banned = lib.create_project(
        title='No AI Paper',
        course_id=course['id'],
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    refused_code, _, refused_err = _run_cli(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'fingerprint',
        banned['id'],
        '--json',
        env={'LIBRARY_AGENT_NAME': 'claude-code'},
    )
    assert refused_code == 1
    assert json.loads(refused_err)['code'] == 'policy_refused'
    entries = lib.project_work_record(banned['id'])['entries']
    assert any(e['entry_type'] == 'agent_policy_refusal' for e in entries)


def test_fingerprint_web_routes_csrf_and_openapi_parity(tmp_path: Path) -> None:
    """HTTP produce/verify endpoints enforce CSRF/Origin, return typed results, and keep OpenAPI clean."""
    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Spring 2027', title='Web Course')
    proj = lib.create_project(title='Web Project', course_id=course['id'])
    client, headers = _csrf_client(lib)

    # 1. CSRF / Origin 403 checks.
    no_csrf = client.post(
        f'/api/ui/projects/{proj["id"]}/work-record/fingerprint',
        json={'fields': {'note': 'Canvas'}},
        headers={'Origin': 'http://127.0.0.1'},
    )
    assert no_csrf.status_code == 403
    bad_origin = client.post(
        f'/api/ui/projects/{proj["id"]}/work-record/fingerprint',
        json={'fields': {'note': 'Canvas'}},
        headers={'Origin': 'https://evil.example', 'X-CSRF-Token': headers['X-CSRF-Token']},
    )
    assert bad_origin.status_code == 403

    # 2. Produce via UI API route.
    prod_resp = client.post(
        f'/api/ui/projects/{proj["id"]}/work-record/fingerprint',
        json={'fields': {'note': 'Canvas submission comment'}},
        headers=headers,
    )
    assert prod_resp.status_code == 200
    page_data = prod_resp.json()['data']
    latest_fp = page_data['work_record']['latest_fingerprint']
    assert latest_fp is not None
    fp = latest_fp['fingerprint']
    assert latest_fp['note'] == 'Canvas submission comment'

    # 3. Verify via UI API route (valid 200, malformed 400 with ProjectPage, tampered 409 with ProjectPage).
    ok_verify = client.post(
        f'/api/ui/projects/{proj["id"]}/work-record/verify-fingerprint',
        json={'fields': {'against': fp}},
        headers=headers,
    )
    assert ok_verify.status_code == 200
    ok_ver_data = ok_verify.json()['data']['fingerprint_verification']
    assert ok_ver_data['valid'] is True
    assert ok_ver_data['entries_added_since'] == 1

    bad_verify = client.post(
        f'/api/ui/projects/{proj["id"]}/work-record/verify-fingerprint',
        json={'fields': {'against': 'bad-fp'}},
        headers=headers,
    )
    assert bad_verify.status_code == 400
    bad_ver_data = bad_verify.json()['data']['fingerprint_verification']
    assert bad_ver_data['valid'] is False
    assert bad_ver_data['failure_code'] == 'malformed_fingerprint'

    # GET API endpoint with ?against=...
    get_ok = client.get(f'/api/projects/{proj["id"]}/work-record/verify', params={'against': fp})
    assert get_ok.status_code == 200
    assert get_ok.json()['valid'] is True

    # OpenAPI schema parity: zero phantom 422s and complete error codes.
    schema = client.app.openapi()
    paths = schema['paths']
    for suffix in ('fingerprint', 'verify-fingerprint'):
        primary_op = paths[f'/projects/{{project_id}}/work-record/{suffix}']['post']
        ui_op = paths[f'/api/ui/projects/{{project_id}}/work-record/{suffix}']['post']
        assert '422' not in primary_op['responses']
        assert '422' not in ui_op['responses']
        for code in ('400', '403', '404', '409', '413', '415'):
            assert code in primary_op['responses']
            assert code in ui_op['responses']
    verify_api_op = paths['/api/projects/{project_id}/work-record/verify']['get']
    assert '422' not in verify_api_op['responses']
    assert {'200', '400', '404'}.issubset(verify_api_op['responses'].keys())

    # Exports render record_fingerprint_shared entries cleanly.
    html_export = lib.export_work_record(proj['id'], fmt='html')['content']
    md_export = lib.export_work_record(proj['id'], fmt='markdown')['content']
    assert fp in html_export
    assert fp in md_export
    assert 'Canvas submission comment' in html_export
    assert 'Canvas submission comment' in md_export

    # Tampered chain returns HTTP 409 on verify-fingerprint and refuses produce with 409.
    log_path = lib.state / WORK_RECORDS_DIRNAME / proj['id'] / LOG_FILENAME
    shutil.copyfile(log_path, tmp_path / 'backup.jsonl')
    log_path.write_text('corrupt\n', encoding='utf-8')
    tamper_prod = client.post(
        f'/api/ui/projects/{proj["id"]}/work-record/fingerprint',
        json={'fields': {'note': 'After tamper'}},
        headers=headers,
    )
    assert tamper_prod.status_code == 409
    tamper_verify = client.post(
        f'/api/ui/projects/{proj["id"]}/work-record/verify-fingerprint',
        json={'fields': {'against': fp}},
        headers=headers,
    )
    assert tamper_verify.status_code == 409
    assert tamper_verify.json()['data']['fingerprint_verification']['failure_code'] == 'chain_tampering'
