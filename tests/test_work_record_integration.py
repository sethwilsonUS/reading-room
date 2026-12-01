"""Integration tests for Project work records across service, CLI, web, and backups."""
from __future__ import annotations

import json
import shutil
import sys

from fastapi.testclient import TestClient
import pytest

from book_library.cli import main as cli_main, parser as cli_parser, run as cli_run
from book_library.service import Library
from book_library.storage_maintenance import storage
from book_library.web import create_app
from book_library.work_record import Actor, LOG_FILENAME
from book_library.work_records import WORK_RECORDS_DIRNAME
from test_service import docx, seed


def _run_cli(root, *argv):
    return cli_run(cli_parser().parse_args(['--root', str(root), *argv, '--json']))


def _cli_main(monkeypatch, capsys, root, *argv):
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), *argv])
    code = cli_main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _csrf_headers(client: TestClient) -> dict[str, str]:
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    token = boot.json()['csrf']
    return {
        'Origin': 'http://localhost',
        'X-CSRF-Token': token,
        'Content-Type': 'application/json',
    }


def test_default_enablement_for_courses_series_and_standalone_projects(tmp_path):
    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Spring 2027', title='Moral Theology', ai_policy='Keep work records.')
    series_off = lib.create_series(title='Reading Group')
    series_on = lib.create_series(title='Published Essays', work_record_enabled=True)

    course_project = lib.create_project(title='Midterm Paper', course_id=course['id'])
    standalone = lib.create_project(title='Personal Reflection')
    series_project_off = lib.create_project(title='Session 1', series_id=series_off['id'])
    series_project_on = lib.create_project(title='Essay 1', series_id=series_on['id'])

    # Course project is ON by default and initialized with a valid genesis entry.
    assert course_project['work_record_enabled'] is True
    assert course_project['work_record_source'] == 'course_default'
    course_wr = lib.project_work_record(course_project['id'])
    assert course_wr['enabled'] is True
    assert course_wr['verification']['valid'] is True
    assert course_wr['verification']['entry_count'] == 1
    assert course_wr['entries'][0]['entry_type'] == 'work_record_enabled'

    # Standalone project is OFF by default and refuses entries until enabled.
    assert standalone['work_record_enabled'] is False
    assert standalone['work_record_source'] == 'default'
    with pytest.raises(ValueError, match='Enable the Project work record'):
        lib.add_manual_ai_entry(
            standalone['id'],
            event_date='2026-12-01',
            tool='Web Assistant',
            description='Should be blocked while disabled.',
        )

    # Series with work_record_enabled=False leaves projects OFF; turning Series ON enables them.
    assert series_project_off['work_record_enabled'] is False
    assert series_project_on['work_record_enabled'] is True
    assert series_project_on['work_record_source'] == 'series_default'

    lib.update_series(series_off['id'], work_record_enabled=True)
    refreshed = lib.project(series_project_off['id'])
    assert refreshed['work_record_enabled'] is True
    assert refreshed['work_record_source'] == 'series_default'

    # Explicit per-project toggle overrides Series default, and pausing retains entries.
    lib.set_project_work_record(standalone['id'], enabled=True)
    lib.add_manual_ai_entry(
        standalone['id'],
        event_date='2026-12-01',
        tool='Outline Helper',
        description='Checked paragraph transitions.',
    )
    paused = lib.set_project_work_record(standalone['id'], enabled=False)
    assert paused['project']['work_record_enabled'] is False
    assert paused['project']['work_record_override'] is False
    assert paused['work_record']['verification']['valid'] is True
    # Entry 1 (enabled), Entry 2 (manual AI), Entry 3 (disabled) all retained!
    assert paused['work_record']['verification']['entry_count'] == 3
    assert paused['work_record']['entries'][-1]['entry_type'] == 'work_record_disabled'

    # Resetting course project back to default restores course_default (ON).
    lib.set_project_work_record(course_project['id'], enabled=False)
    assert lib.project(course_project['id'])['work_record_enabled'] is False
    reset = lib.set_project_work_record(course_project['id'], enabled=None)
    assert reset['project']['work_record_enabled'] is True
    assert reset['project']['work_record_source'] == 'course_default'

    # Invalid producer must fail before mutating projects.json (no partial state update).
    untouched = lib.create_project(title='Untouched Standalone')
    assert untouched['work_record_enabled'] is False
    with pytest.raises(ValueError, match='Producer'):
        lib.set_project_work_record(untouched['id'], enabled=True, producer='invalid producer!')
    assert lib.project(untouched['id'])['work_record_enabled'] is False
    assert lib.project_work_record(untouched['id'])['verification']['entry_count'] == 0


def test_cli_work_record_lifecycle_verify_exit_codes_and_exports(tmp_path, monkeypatch, capsys):
    root = tmp_path / 'books'
    course = _run_cli(root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Ethics Seminar')
    project = _run_cli(root, 'project', 'create', '--title', 'Term Essay', '--course', course['id'])
    assert project['work_record_enabled'] is True

    # Add author-work entry and agent entry via the shared recording path.
    author_entry = _run_cli(
        root,
        'work-record',
        'add-entry',
        project['id'],
        '--type',
        'author_note',
        '--category',
        'author_work',
        '--summary',
        'Drafted thesis statement from primary readings.',
    )
    assert author_entry['actor']['kind'] == 'user'
    assert author_entry['category'] == 'author_work'

    agent_entry = _run_cli(
        root,
        'work-record',
        'add-entry',
        project['id'],
        '--type',
        'agent_search',
        '--actor-kind',
        'agent',
        '--actor-name',
        'Research Agent',
        '--summary',
        'Searched synthetic catalog for virtue ethics.',
        '--details',
        '{"hits": 3}',
    )
    assert agent_entry['actor']['kind'] == 'agent'
    assert agent_entry['actor']['name'] == 'Research Agent'

    # Add Manual AI entry via CLI.
    desc_file = tmp_path / 'manual-desc.txt'
    desc_file.write_text('Checked grammar in section 3.\nKept my original argument.', encoding='utf-8')
    manual = _run_cli(
        root,
        'work-record',
        'add-manual',
        project['id'],
        '--date',
        '2026-12-01',
        '--tool',
        'Google Docs Gemini',
        '--description-file',
        str(desc_file),
    )
    assert manual['entry_type'] == 'manual_ai_entry'
    assert manual['attestation'] == 'user_attested'
    assert manual['details']['verified_by_library'] is False

    # Verify exits 0 when intact.
    code, out, err = _cli_main(monkeypatch, capsys, root, 'work-record', 'verify', project['id'], '--json')
    assert code == 0
    assert err == ''
    verified = json.loads(out)
    assert verified['valid'] is True
    assert verified['entry_count'] == 4

    # Export HTML to file and Markdown to stdout.
    html_out = tmp_path / 'timeline.html'
    code_html, out_html, _ = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'export',
        project['id'],
        '--format',
        'html',
        '--output',
        str(html_out),
        '--json',
    )
    assert code_html == 0
    html_meta = json.loads(out_html)
    assert html_meta['bytes_written'] > 0
    html_text = html_out.read_text(encoding='utf-8')
    assert html_text.index('id="authors-work"') < html_text.index('id="ai-assistance"')
    assert 'Google Docs Gemini' in html_text
    assert 'Drafted thesis statement from primary readings.' in html_text

    code_md, md_text, _ = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'export',
        project['id'],
        '--format',
        'markdown',
    )
    assert code_md == 0
    assert md_text.index("## Process summary: Author's work") < md_text.index('## AI assistance')

    # CLI refuses dangling symlinks for --output and non-object JSON for --details.
    dangling_target = tmp_path / 'never-created.html'
    dangling_link = tmp_path / 'dangling-export.html'
    dangling_link.symlink_to(dangling_target)
    with pytest.raises(ValueError, match='ordinary file path'):
        _run_cli(root, 'work-record', 'export', project['id'], '--output', str(dangling_link))
    assert not dangling_target.exists()
    with pytest.raises(ValueError, match='JSON object'):
        _run_cli(
            root,
            'work-record',
            'add-entry',
            project['id'],
            '--type',
            'author_note',
            '--summary',
            'Null details test',
            '--details',
            'null',
        )

    # Tamper with the log on disk and confirm CLI verify exits 1 with structured JSON.
    log_path = root / '.library' / WORK_RECORDS_DIRNAME / project['id'] / LOG_FILENAME
    lines = log_path.read_text(encoding='utf-8').splitlines()
    tampered_obj = json.loads(lines[2])
    tampered_obj['summary'] = 'Tampered agent search summary.'
    lines[2] = json.dumps(tampered_obj)
    log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    bad_code, bad_out, _ = _cli_main(monkeypatch, capsys, root, 'work-record', 'verify', project['id'], '--json')
    assert bad_code == 1
    bad_payload = json.loads(bad_out)
    assert bad_payload['valid'] is False
    assert any(i['code'] == 'content_hash_mismatch' for i in bad_payload['issues'])


def test_web_work_record_routes_csrf_export_and_tamper_response(tmp_path):
    lib = Library(tmp_path / 'books')
    series = lib.create_series(title='Community Study')
    project = lib.create_project(title='Lesson 1', series_id=series['id'])
    app = create_app(lib, enable_intake_worker=False)

    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)

        # Reject missing/bad CSRF token and cross-origin requests with 403 on all work-record POST routes.
        post_cases = [
            (f'/api/ui/projects/{project["id"]}/work-record/toggle', {'enabled': 'true'}),
            (
                f'/api/ui/projects/{project["id"]}/work-record/manual-ai',
                {'event_date': '2026-12-01', 'tool': 'Web Chat', 'description': 'Test.'},
            ),
            (f'/api/ui/projects/{project["id"]}/work-record/verify', {}),
            (f'/api/ui/projects/{project["id"]}/work-record/export', {'format': 'html'}),
        ]
        for path, fields in post_cases:
            no_csrf = client.post(
                path,
                headers={'Origin': 'http://localhost', 'Content-Type': 'application/json'},
                json={'fields': fields},
            )
            assert no_csrf.status_code == 403, f'Missing CSRF should return 403 on {path}'
            bad_origin = client.post(
                path,
                headers={**headers, 'Origin': 'https://evil.example'},
                json={'fields': fields},
            )
            assert bad_origin.status_code == 403, f'Cross-origin should return 403 on {path}'

        # Series update enables work record by default for its projects.
        upd = client.post(
            f'/api/ui/series/{series["id"]}/update',
            headers=headers,
            json={'fields': {'title': 'Community Study', 'work_record_enabled': 'true', 'return_to': 'detail'}},
        )
        assert upd.status_code == 200
        assert upd.json()['data']['series']['work_record_enabled'] is True

        # Project page data reflects Series default ON.
        page_resp = client.get(f'/api/ui/projects/{project["id"]}')
        assert page_resp.status_code == 200
        page_data = page_resp.json()['data']
        assert page_data['work_record']['enabled'] is True
        assert page_data['work_record']['source'] == 'series_default'

        # Add a Manual AI entry over the protected UI action endpoint.
        add_resp = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/manual-ai',
            headers=headers,
            json={
                'fields': {
                    'event_date': '2026-12-01',
                    'tool': 'Web Chat',
                    'description': 'Brainstormed discussion questions.',
                },
            },
        )
        assert add_resp.status_code == 200
        wr_data = add_resp.json()['data']['work_record']
        assert wr_data['verification']['valid'] is True
        assert wr_data['summary']['manual_ai_count'] == 1

        # Reject invalid Manual AI date with 400.
        bad_date = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/manual-ai',
            headers=headers,
            json={
                'fields': {
                    'event_date': '2026-02-31',
                    'tool': 'Web Chat',
                    'description': 'Invalid date.',
                },
            },
        )
        assert bad_date.status_code == 400

        # Verify endpoint returns 200 when intact.
        verify_ok = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/verify',
            headers=headers,
            json={'fields': {}},
        )
        assert verify_ok.status_code == 200
        assert 'verified intact' in verify_ok.json()['data']['message'].lower()

        # Export HTML & Markdown via POST download and GET attachment routes.
        dl_html = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/export',
            headers=headers,
            json={'fields': {'format': 'html'}},
        )
        assert dl_html.status_code == 200
        assert dl_html.headers['content-type'].startswith('text/html')
        assert 'attachment; filename="work-record-lesson-1.html"' in dl_html.headers['content-disposition']
        assert 'Brainstormed discussion questions.' in dl_html.text

        dl_md = client.get(f'/projects/{project["id"]}/work-record/export?format=markdown')
        assert dl_md.status_code == 200
        assert dl_md.headers['content-type'].startswith('text/markdown')
        assert 'attachment; filename="work-record-lesson-1.md"' in dl_md.headers['content-disposition']

        # Read-only JSON APIs match.
        api_wr = client.get(f'/api/projects/{project["id"]}/work-record')
        assert api_wr.status_code == 200
        assert api_wr.json()['summary']['manual_ai_count'] == 1
        api_ver = client.get(f'/api/projects/{project["id"]}/work-record/verify')
        assert api_ver.status_code == 200
        assert api_ver.json()['valid'] is True

        # Tamper on disk: verify POST returns 409 with refreshed UI page & error alert.
        log_path = lib.state / WORK_RECORDS_DIRNAME / project['id'] / LOG_FILENAME
        log_path.write_text('{"corrupt": true}\n', encoding='utf-8')
        verify_bad = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/verify',
            headers=headers,
            json={'fields': {}},
        )
        assert verify_bad.status_code == 409
        payload = verify_bad.json()
        assert payload['data']['work_record']['verification']['valid'] is False
        assert 'verification failed' in payload['data']['error'].lower()


def test_work_records_live_in_private_state_survive_rebuild_compaction_and_backup_restore(tmp_path):
    root = tmp_path / 'books'
    source = docx(root / 'Fixture' / 'Source.docx', [('Heading1', 'Chapter 1'), 'Copper birds by the river.'])
    lib = seed(root, [{'title': 'River Notes', 'author': 'J. Author', 'paths': [source]}])

    course = lib.create_course(term='Spring 2027', title='Seminar')
    project = lib.create_project(title='Final Paper', course_id=course['id'])
    lib.record_work_entry(
        project['id'],
        actor=Actor.user('J. Author'),
        entry_type='author_note',
        category='author_work',
        summary='Compared primary chapters.',
    )
    lib.add_manual_ai_entry(
        project['id'],
        event_date='2026-12-01',
        tool='Web Editor',
        description='Checked transitions.',
    )

    before = lib.verify_work_record(project['id'])
    assert before['valid'] is True
    assert before['entry_count'] == 3
    record_dir = lib.state / WORK_RECORDS_DIRNAME / project['id']
    assert record_dir.is_dir()

    # Full rebuild, storage compaction, archiving, and pausing must NEVER auto-delete records.
    lib.sync(rebuild=True, semantic=False)
    report = storage(lib, compact=True)
    assert report['components']['work-records']['files'] >= 2
    lib.archive_project(project['id'])
    lib.unarchive_project(project['id'])
    lib.set_project_work_record(project['id'], enabled=False)

    after = lib.verify_work_record(project['id'])
    assert after['valid'] is True
    assert after['entry_count'] == 4  # Includes work_record_disabled entry; nothing deleted.

    # Simulating a full `.library` backup and restore at a new path keeps hashes valid!
    restored_root = tmp_path / 'restored-books'
    shutil.copytree(root, restored_root)
    restored = Library(restored_root)
    restored_verify = restored.verify_work_record(project['id'])
    assert restored_verify['valid'] is True
    assert restored_verify['entry_count'] == 4
    assert restored_verify['head_hash'] == after['head_hash']
