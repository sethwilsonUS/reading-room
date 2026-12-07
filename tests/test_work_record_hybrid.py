"""Tests for hybrid Work notes, Evidence attachments, exports, security, and durability."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import stat
import sys

from fastapi.testclient import TestClient
import pytest

from book_library import work_records
from book_library.cli import main as cli_main, parser as cli_parser, run as cli_run
from book_library.service import Library
from book_library.storage_maintenance import storage
from book_library.web import create_app
from book_library.work_record import (
    ATTACHMENTS_DIRNAME,
    ATTACHMENT_RAW_FILENAME,
    Actor,
    MAX_ATTACHMENT_BYTES,
)
from test_service import docx, seed


def _run_cli(root: Path, *argv: str):
    return cli_run(cli_parser().parse_args(['--root', str(root), *argv, '--json']))


def _cli_main(monkeypatch, capsys, root: Path, *argv: str):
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


def _setup_course_project(tmp_path: Path) -> tuple[Path, Library, str, str]:
    root = tmp_path / 'books'
    source = docx(root / 'Fixture' / 'Source.docx', [('Heading1', 'Chapter 1'), 'Copper birds by the river.'])
    lib = seed(root, [{'title': 'River Notes', 'author': 'J. Author', 'paths': [source]}])
    course = lib.create_course(term='Spring 2027', title='Ethics Seminar', ai_policy='Disclose AI assistance.')
    project = lib.create_project(title='Essay One', course_id=course['id'])
    return root, lib, course['id'], project['id']


def test_work_note_author_and_agent_confirmation_lifecycle(tmp_path: Path, monkeypatch, capsys):
    root, lib, _course_id, pid = _setup_course_project(tmp_path)

    # 1. Direct author Work note -> attested by author, appears in Author's work on export.
    direct_code, direct_out, _ = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'add-note',
        pid,
        '--category',
        'reading',
        '--date',
        '2026-12-01',
        '--source',
        'Bookshare Web Reader',
        '--text',
        'Read chapter 1 & compared notes <section> `one`.',
        '--json',
    )
    assert direct_code == 0
    direct_payload = json.loads(direct_out)
    assert direct_payload['category'] == 'author_work'
    assert direct_payload['attestation'] == 'user_attested'
    assert direct_payload['details']['source'] == 'Bookshare Web Reader'

    # 2. Agent-dictated Work note via --agent-name -> recorded by agent, pending author confirmation.
    agent_code, agent_out, _ = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'add-note',
        pid,
        '--agent-name',
        'codex',
        '--category',
        'research',
        '--date',
        '2026-12-02',
        '--source',
        'Logos',
        '--text',
        'Captured lexical note during session.',
        '--json',
    )
    assert agent_code == 0
    agent_payload = json.loads(agent_out)
    assert agent_payload['category'] == 'ai_assistance'
    assert agent_payload['attestation'] == 'system_recorded'
    pending_id = agent_payload['details']['note_id']

    # Second agent-dictated note via LIBRARY_AGENT_NAME for dismiss flow.
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'antigravity')
    agent2_code, agent2_out, _ = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'add-note',
        pid,
        '--category',
        'discussion',
        '--date',
        '2026-12-03',
        '--text',
        'Mistakenly dictated duplicate note.',
        '--json',
    )
    assert agent2_code == 0
    dismiss_id = json.loads(agent2_out)['details']['note_id']

    # 3. Inspect state before confirmation: pending note MUST NOT appear as attested author work.
    shown = lib.project_work_record(pid)
    assert len(shown['work_notes']) == 3
    assert len(shown['pending_work_notes']) == 2
    by_nid = {n['note_id']: n for n in shown['work_notes']}
    assert by_nid[pending_id]['status'] == 'pending_confirmation'
    assert by_nid[pending_id]['attribution'] == 'recorded by agent, pending author confirmation'

    md_before = lib.export_work_record(pid, fmt='markdown')['content']
    assert "Author's work" in md_before
    author_section_before, ai_section_before = md_before.split('## AI assistance', 1)
    assert 'Read chapter 1' in author_section_before
    assert 'Captured lexical note during session.' not in author_section_before
    assert 'Captured lexical note during session.' in ai_section_before
    assert 'recorded by agent, pending author confirmation' in ai_section_before

    # 4. Agent spoofing refusal: author-only confirm/edit/dismiss must fail closed when LIBRARY_AGENT_NAME or --agent-name is set!
    for spoof_argv in (
        ('confirm-note', pid, '--note-id', pending_id),
        ('edit-note', pid, '--note-id', pending_id, '--text', 'Spoofed'),
        ('dismiss-note', pid, '--note-id', dismiss_id),
    ):
        rc, _out, err = _cli_main(monkeypatch, capsys, root, 'work-record', *spoof_argv, '--json')
        assert rc == 1
        assert json.loads(err)['policy_refusal']['rule'] == 'author_only_governance'

    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)
    rc_flag, _out, err_flag = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'confirm-note',
        pid,
        '--agent-name',
        'codex',
        '--note-id',
        pending_id,
        '--json',
    )
    assert rc_flag == 1
    assert json.loads(err_flag)['policy_refusal']['rule'] == 'author_only_governance'

    # 5. Author confirms pending note #1, then edits it (appending revision entry, keeping original!).
    confirm_res = _run_cli(root, 'work-record', 'confirm-note', pid, '--note-id', pending_id)
    assert confirm_res['entry_type'] == 'work_note_confirmed'
    assert confirm_res['attestation'] == 'user_attested'

    edit_res = _run_cli(
        root,
        'work-record',
        'edit-note',
        pid,
        '--note-id',
        pending_id,
        '--text',
        'Confirmed and refined lexical note.',
        '--clear-source',
        '--note',
        'Clarified scope',
    )
    assert edit_res['entry_type'] == 'work_note_edited'
    assert edit_res['details']['source'] == ''

    # Author dismisses pending note #2.
    dismiss_res = _run_cli(
        root,
        'work-record',
        'dismiss-note',
        pid,
        '--note-id',
        dismiss_id,
        '--reason',
        'Duplicate dictation',
    )
    assert dismiss_res['entry_type'] == 'work_note_dismissed'

    # Original dictated entry text remains preserved in timeline revisions; export moves confirmed note to Author's work.
    after = lib.project_work_record(pid)
    assert after['verification']['valid'] is True
    assert len(after['pending_work_notes']) == 0
    by_nid_after = {n['note_id']: n for n in after['work_notes']}
    assert by_nid_after[pending_id]['status'] == 'confirmed'
    assert by_nid_after[pending_id]['text'] == 'Confirmed and refined lexical note.'
    assert by_nid_after[pending_id]['source'] == ''
    assert len(by_nid_after[pending_id]['revisions']) == 3
    assert by_nid_after[pending_id]['revisions'][0]['text'] == 'Captured lexical note during session.'
    assert by_nid_after[dismiss_id]['status'] == 'dismissed'

    html_after = lib.export_work_record(pid, fmt='html')['content']
    assert 'Confirmed and refined lexical note.' in html_after
    assert 'Duplicate dictation' in html_after
    assert 'Work note dismissed' in html_after
    # HTML escaping of direct note text (`&`, `<section>`, backticks).
    assert '&lt;section&gt;' in html_after
    assert '&amp;' in html_after


def test_evidence_attachment_archival_verification_redaction_and_exports(tmp_path: Path, monkeypatch, capsys):
    root, lib, _course_id, pid = _setup_course_project(tmp_path)
    ext_dir = tmp_path / 'external'
    ext_dir.mkdir()

    # Create sample .md, .txt (with bad surrogates / HTML / Markdown chars), and binary .pdf files.
    md_path = ext_dir / 'outline.md'
    md_bytes = b'# Draft Heading <script>alert(1)</script>\nContact secret-token-99 & partners.\n'
    md_path.write_bytes(md_bytes)

    pdf_path = ext_dir / 'scan.pdf'
    pdf_bytes = b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n'
    pdf_path.write_bytes(pdf_bytes)

    # 1. Attach process_evidence (.md) and external_chat (.pdf).
    att_md = lib.attach_work_record_evidence(
        pid,
        str(md_path),
        kind='process_evidence',
        source_label='Google Docs outline export',
        event_date='2026-12-01',
        note='Exported before revision pass',
    )
    aid_md = att_md['attachment']['attachment_id']
    assert att_md['attachment']['byte_size'] == len(md_bytes)

    att_pdf = _run_cli(
        root,
        'work-record',
        'attach-evidence',
        pid,
        '--file',
        str(pdf_path),
        '--kind',
        'external_chat',
        '--source',
        'External AI receipt PDF',
        '--date',
        '2026-12-02',
    )
    aid_pdf = att_pdf['attachment']['attachment_id']

    # Verify byte-identical private archive and 0o600 permissions.
    archived_raw = (
        root / '.library' / 'work-records' / ATTACHMENTS_DIRNAME / pid / aid_md / ATTACHMENT_RAW_FILENAME
    )
    assert archived_raw.read_bytes() == md_bytes
    assert stat.S_IMODE(archived_raw.stat().st_mode) == 0o600

    # Agent CLI fails closed on attach-evidence / unlink-evidence, allows list-evidence.
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'codex')
    rc_list, out_list, _ = _cli_main(monkeypatch, capsys, root, 'work-record', 'list-evidence', pid, '--json')
    assert rc_list == 0
    assert len(json.loads(out_list)['linked_attachments']) == 2
    rc_att_spoof, _, err_att_spoof = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'attach-evidence',
        pid,
        '--file',
        str(md_path),
        '--kind',
        'process_evidence',
        '--source',
        'Spoof',
        '--json',
    )
    assert rc_att_spoof == 1
    assert json.loads(err_att_spoof)['policy_refusal']['rule'] == 'author_only_governance'
    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)

    # 2. Visible export redaction on inline .md attachment (`content`), honoring spans and escaping.
    text_info = lib.work_record_attachment_text(pid, aid_md)
    start = text_info['text'].index('secret-token-99')
    end = start + len('secret-token-99')
    lib.redact_work_record_attachment(
        pid,
        attachment_id=aid_md,
        field='content',
        start=start,
        end=end,
        reason='Private identifier',
        export_scope='instructor-share',
    )

    md_export = lib.export_work_record(pid, fmt='markdown', export_scope='instructor-share')['content']
    html_export = lib.export_work_record(pid, fmt='html', export_scope='instructor-share')['content']

    # process_evidence (.md) sits in Author's work; external_chat (.pdf) sits in AI assistance.
    author_part, ai_part = md_export.split('## AI assistance', 1)
    assert 'Google Docs outline export' in author_part
    assert '\\[Redacted by Author: Private identifier\\]' in author_part
    assert 'secret-token-99' not in author_part
    assert 'External AI receipt PDF' in ai_part
    assert att_pdf['attachment']['content_sha256'] in ai_part
    # HTML escaping of inline attachment text
    assert '<script>alert(1)</script>' not in html_export
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html_export

    # 3. Unlinking appends entry without deleting archived bytes.
    lib.unlink_work_record_evidence(pid, aid_pdf, reason='Superseded upload')
    listed_after_unlink = lib.list_work_record_attachments(pid)
    assert len(listed_after_unlink['linked_attachments']) == 1
    assert len(listed_after_unlink['unlinked_attachments']) == 1
    archived_pdf = (
        root / '.library' / 'work-records' / ATTACHMENTS_DIRNAME / pid / aid_pdf / ATTACHMENT_RAW_FILENAME
    )
    assert archived_pdf.read_bytes() == pdf_bytes
    assert lib.verify_work_record(pid)['valid'] is True

    # 4. Tampering detection on archived attachment bytes (`verify` fails, `delete` / chain distinct).
    archived_raw.write_bytes(b'corrupted!')
    tampered = lib.verify_work_record(pid)
    assert tampered['valid'] is False
    assert tampered['status'] == 'tampered'
    assert any(issue['code'] == 'attachment_hash_mismatch' for issue in tampered['issues'])


def test_attachment_security_rejects_symlinks_traversal_empty_oversize_and_unsupported(tmp_path: Path):
    root, lib, _course_id, pid = _setup_course_project(tmp_path)
    ext_dir = tmp_path / 'external'
    ext_dir.mkdir()

    # Unsupported extension
    exe_file = ext_dir / 'script.exe'
    exe_file.write_bytes(b'MZ')
    with pytest.raises(ValueError, match='Unsupported evidence'):
        lib.attach_work_record_evidence(pid, str(exe_file), kind='process_evidence', source_label='Bad')

    # Empty file
    empty_file = ext_dir / 'empty.txt'
    empty_file.write_bytes(b'')
    with pytest.raises(ValueError, match='empty'):
        lib.attach_work_record_evidence(pid, str(empty_file), kind='process_evidence', source_label='Empty')

    # Traversal `..` segment
    with pytest.raises(ValueError, match='\\.\\.'):
        lib.attach_work_record_evidence(
            pid,
            str(ext_dir / '..' / 'external' / 'empty.txt'),
            kind='process_evidence',
            source_label='Traversal',
        )

    # Symlink rejection
    real_txt = ext_dir / 'real.txt'
    real_txt.write_text('hello', encoding='utf-8')
    link_txt = ext_dir / 'sym.txt'
    link_txt.symlink_to(real_txt)
    with pytest.raises(ValueError, match='symbolic link'):
        lib.attach_work_record_evidence(pid, str(link_txt), kind='process_evidence', source_label='Symlink')

    # Oversized rejection via store helper cap
    store = work_records.work_record_store(lib)
    big_txt = ext_dir / 'big.txt'
    big_txt.write_bytes(b'x' * 200)
    with pytest.raises(ValueError, match='exceeds maximum supported size'):
        store.attach_evidence(
            pid,
            big_txt,
            kind='process_evidence',
            source_label='Too big',
            actor=Actor.user(),
            max_bytes=100,
        )
    assert MAX_ATTACHMENT_BYTES == 50 * 1024 * 1024

    # Surrogate-escaped .txt, Markdown punctuation escaping, and .json/.html hash-only exports.
    txt_file = ext_dir / 'notes.txt'
    txt_file.write_bytes(b'Line *with* [markdown] & \xff invalid byte.')
    json_file = ext_dir / 'trace.json'
    json_file.write_text('{"step": 1}', encoding='utf-8')
    html_file = ext_dir / 'receipt.html'
    html_file.write_text('<html><body><p>Saved</p></body></html>', encoding='utf-8')

    att_txt = lib.attach_work_record_evidence(
        pid, str(txt_file), kind='process_evidence', source_label='Surrogate txt'
    )
    att_json = lib.attach_work_record_evidence(
        pid, str(json_file), kind='external_chat', source_label='Trace JSON'
    )
    att_html = lib.attach_work_record_evidence(
        pid, str(html_file), kind='process_evidence', source_label='Receipt HTML'
    )
    md_out = lib.export_work_record(pid, fmt='markdown')['content']
    html_out = lib.export_work_record(pid, fmt='html')['content']
    assert 'Surrogate txt' in md_out
    assert '\\*with\\*' in md_out
    assert att_json['attachment']['content_sha256'] in md_out
    assert att_html['attachment']['content_sha256'] in html_out
    assert 'Saved</p>' not in html_out
    # Agent-readable attachment text preserves escaped surrogates notice cleanly.
    txt_loaded = lib.work_record_attachment_text(pid, att_txt['attachment']['attachment_id'])
    assert txt_loaded['has_escaped_surrogates'] is True


def test_disabled_project_creates_nothing_and_backup_restore_preserves_hybrid_data(tmp_path: Path):
    root, lib, _course_id, course_pid = _setup_course_project(tmp_path)
    standalone = lib.create_project(title='Standalone Off')
    off_pid = standalone['id']

    # Disabled project refuses add-note / attach-evidence and creates zero work-record files!
    with pytest.raises(ValueError, match='Enable the Project work record'):
        lib.add_work_note(off_pid, note_category='reading', text='Should not write')
    assert not (root / '.library' / 'work-records' / off_pid).exists()
    assert not (root / '.library' / 'work-records' / ATTACHMENTS_DIRNAME / off_pid).exists()

    # Enabled course project with notes + attachment survives rebuild, compaction, and backup/restore.
    src_txt = tmp_path / 'notes.txt'
    src_txt.write_text('Survives backup & compaction.', encoding='utf-8')
    lib.add_work_note(course_pid, note_category='drafting', text='Durable drafting note.')
    lib.attach_work_record_evidence(
        course_pid,
        str(src_txt),
        kind='process_evidence',
        source_label='Durable text',
    )

    lib.sync(rebuild=True, semantic=False)
    report = storage(lib, compact=True)
    assert report['components']['work-records']['files'] >= 2
    assert lib.verify_work_record(course_pid)['valid'] is True

    restored_root = tmp_path / 'restored-books'
    shutil.copytree(root, restored_root)
    restored_lib = Library(restored_root)
    assert restored_lib.verify_work_record(course_pid)['valid'] is True
    shown = restored_lib.project_work_record(course_pid)
    assert len(shown['work_notes']) == 1
    assert len(shown['evidence_attachments']) == 1


def test_hybrid_http_routes_csrf_and_openapi_parity(tmp_path: Path):
    root, lib, _course_id, pid = _setup_course_project(tmp_path)
    att_file = tmp_path / 'notes.md'
    att_file.write_text('Hello attachment text.', encoding='utf-8')

    app = create_app(lib)
    client = TestClient(app, base_url='http://localhost')

    # Cross-origin fails closed with 403.
    bad_resp = client.post(
        f'/projects/{pid}/work-record/notes',
        json={'fields': {'note_category': 'reading', 'text': 'Blocked'}},
        headers={'Origin': 'https://evil.example', 'Content-Type': 'application/json'},
    )
    assert bad_resp.status_code == 403

    headers = _csrf_headers(client)

    # Missing CSRF token on localhost fails closed with 403.
    no_csrf = client.post(
        f'/projects/{pid}/work-record/notes',
        json={'fields': {'note_category': 'reading', 'text': 'Blocked'}},
        headers={'Origin': 'http://localhost', 'Content-Type': 'application/json'},
    )
    assert no_csrf.status_code == 403

    # Create note via UI JSON API
    add_resp = client.post(
        f'/projects/{pid}/work-record/notes',
        json={
            'fields': {
                'note_date': '2026-12-01',
                'note_category': 'reading',
                'source': 'Bookshare Web Reader',
                'text': 'Read section 1.',
            }
        },
        headers=headers,
    )
    assert add_resp.status_code == 200
    wr_data = add_resp.json()['data']['work_record']
    nid = wr_data['work_notes'][0]['note_id']

    # Edit note revision
    edit_resp = client.post(
        f'/projects/{pid}/work-record/notes/edit',
        json={
            'fields': {
                'note_id': nid,
                'text': 'Read sections 1 and 2.',
                'revision_note': 'Expanded note',
            }
        },
        headers=headers,
    )
    assert edit_resp.status_code == 200
    assert edit_resp.json()['data']['work_record']['work_notes'][0]['revision_count'] == 1

    # Attach evidence, read attachment text JSON API, redact attachment, unlink
    att_resp = client.post(
        f'/projects/{pid}/work-record/attachments/attach',
        json={
            'fields': {
                'source_path': str(att_file),
                'kind': 'process_evidence',
                'source_label': 'Notes MD',
            }
        },
        headers=headers,
    )
    assert att_resp.status_code == 200
    aid = att_resp.json()['data']['work_record']['evidence_attachments'][0]['attachment_id']

    text_resp = client.get(f'/api/projects/{pid}/work-record/attachments/{aid}/text')
    assert text_resp.status_code == 200
    assert text_resp.json()['text'] == 'Hello attachment text.'

    bad_id_text = client.get(f'/api/projects/{pid}/work-record/attachments/wra_missing01/text')
    assert bad_id_text.status_code == 400

    missing_text = client.get(
        f'/api/projects/{pid}/work-record/attachments/att_000000000000000000000000/text'
    )
    assert missing_text.status_code == 404

    redact_resp = client.post(
        f'/projects/{pid}/work-record/redactions',
        json={
            'fields': {
                'target_kind': 'attachment',
                'attachment_id': aid,
                'field': 'content',
                'start': '0',
                'end': '5',
                'reason': 'Test redaction',
                'export_scope': 'all',
            }
        },
        headers=headers,
    )
    assert redact_resp.status_code == 200
    assert len(redact_resp.json()['data']['work_record']['redactions']) == 1

    unlink_resp = client.post(
        f'/projects/{pid}/work-record/attachments/unlink',
        json={'fields': {'attachment_id': aid, 'reason': 'Done'}},
        headers=headers,
    )
    assert unlink_resp.status_code == 200
    assert len(unlink_resp.json()['data']['work_record']['evidence_attachments']) == 0

    # Verify OpenAPI schema exposes the new routes without phantom 422s.
    schema = app.openapi()
    for route_path in (
        '/projects/{project_id}/work-record/notes',
        '/projects/{project_id}/work-record/notes/confirm',
        '/projects/{project_id}/work-record/notes/edit',
        '/projects/{project_id}/work-record/notes/dismiss',
        '/projects/{project_id}/work-record/attachments/attach',
        '/projects/{project_id}/work-record/attachments/unlink',
    ):
        post_op = schema['paths'][route_path]['post']
        assert '422' not in post_op['responses']
        assert '400' in post_op['responses']
        assert '413' in post_op['responses']
        assert '415' in post_op['responses']


def test_work_record_package_pure_stdlib_and_agent_show_bounding(tmp_path: Path, monkeypatch, capsys):
    # Pure stdlib invariant: book_library.work_record imports zero other book_library submodules.
    import ast
    import book_library.work_record as wr_pkg
    for py_file in Path(wr_pkg.__file__).parent.glob('*.py'):
        tree = ast.parse(py_file.read_text(encoding='utf-8'), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith('book_library'), py_file.name
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                assert not node.module.startswith('book_library'), py_file.name

    # Agent CLI work-record show bounds long work_notes & pending_work_notes when restricted.
    root, lib, _course_id, pid = _setup_course_project(tmp_path)
    lib.update_project(pid, ai_policy_restrictions={'max_excerpt_chars': 150, 'max_excerpt_blocks': 1})
    long_text = 'A' * 300
    lib.add_work_note(pid, note_category='reading', text=long_text)
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'codex')
    rc, out, _ = _cli_main(monkeypatch, capsys, root, 'work-record', 'show', pid, '--json')
    assert rc == 0
    payload = json.loads(out)
    assert payload.get('bounded') is True
    assert len(payload['work_notes'][0]['text']) < len(long_text)


def test_audit_regressions_summary_date_redactions_legacy_rollback_budget_whitespace_and_provenance(
    tmp_path: Path,
    monkeypatch,
    capsys,
):
    from book_library.work_record import store as store_mod
    from book_library.work_record.hybrid import ATTACHMENT_META_FILENAME, read_attachment_source_file

    root, lib, _course_id, pid = _setup_course_project(tmp_path)
    store = work_records.work_record_store(lib)
    ext_dir = tmp_path / 'external'
    ext_dir.mkdir()

    # #10: max_bytes > MAX_ATTACHMENT_BYTES rejected
    ok_file = ext_dir / 'ok.txt'
    ok_file.write_text('normal text', encoding='utf-8')
    with pytest.raises(ValueError, match='between 1 and'):
        read_attachment_source_file(ok_file, max_bytes=MAX_ATTACHMENT_BYTES + 1)

    # #7: filename with leading whitespace archives and verifies cleanly
    ws_file = ext_dir / ' leading.txt'
    ws_file.write_text('Leading space filename content.', encoding='utf-8')
    att_ws = lib.attach_work_record_evidence(
        pid,
        str(ws_file),
        kind='external_chat',
        source_label='SecretChatLabel99',
        event_date='1999-04-09',
        note='SecretAttachmentNote88 ' + ('N' * 120),
    )
    aid_ws = att_ws['attachment']['attachment_id']
    assert att_ws['attachment']['raw_filename'] == ' leading.txt'
    assert lib.verify_work_record(pid)['valid'] is True

    # #12: external_chat attachment & agent-dictated pending work note MUST NOT inflate agent_action_count
    agent_note = store.add_work_note(
        pid,
        note_category='research',
        text='OriginalSecretText77 before revision.',
        note_date='1999-04-08',
        source='OriginalSource66',
        actor=Actor.agent('codex'),
    )
    nid_edited = agent_note.details['note_id']
    shown_pre = lib.project_work_record(pid)
    assert shown_pre['summary']['agent_action_count'] == 0

    # #8: redact original agent note text BEFORE editing it, then edit text & verify old offsets do NOT corrupt revised text!
    orig_off = agent_note.details['text'].index('OriginalSecretText77')
    lib.redact_work_record_entry(
        pid,
        entry_id=agent_note.entry_id,
        field='details.text',
        start=orig_off,
        end=orig_off + len('OriginalSecretText77'),
        reason='Hide draft token',
    )
    edited_entry = lib.edit_work_note(
        pid,
        nid_edited,
        text='CleanRevisedText44 with SensitiveNew55.',
        note_date='1999-04-07',
        revision_note='SensitiveRevNote33',
    )

    # #1 & #2: Redact note_date, edited text, attachment event_date, and attachment source_label ->
    # verify BOTH cards (including <time>!) and generated timeline summaries redact every span!
    lib.redact_work_record_entry(
        pid,
        entry_id=edited_entry['entry_id'],
        field='details.text',
        start=edited_entry['details']['text'].index('SensitiveNew55'),
        end=edited_entry['details']['text'].index('SensitiveNew55') + len('SensitiveNew55'),
        reason='Hide revised secret',
    )
    lib.redact_work_record_entry(
        pid,
        entry_id=edited_entry['entry_id'],
        field='details.note_date',
        start=0,
        end=len('1999-04-07'),
        reason='Hide note date',
    )
    att_entry_id = att_ws['entry']['entry_id']
    lib.redact_work_record_entry(
        pid,
        entry_id=att_entry_id,
        field='details.event_date',
        start=0,
        end=len('1999-04-09'),
        reason='Hide att date',
    )
    lib.redact_work_record_entry(
        pid,
        entry_id=att_entry_id,
        field='details.source_label',
        start=0,
        end=len('SecretChatLabel99'),
        reason='Hide label',
    )

    md_out = lib.export_work_record(pid, fmt='markdown')['content']
    html_out = lib.export_work_record(pid, fmt='html')['content']
    for secret in ('OriginalSecretText77', 'SensitiveNew55', 'SecretChatLabel99', '1999-04-07', '1999-04-09'):
        assert secret not in md_out, f'{secret} leaked in Markdown export'
        assert secret not in html_out, f'{secret} leaked in HTML export'
    assert 'CleanRevisedText44' in md_out
    assert 'CleanRevisedText44' in html_out

    # Redacting details.note_category redacts both Work-note cards (confirmed & pending)
    # and generated timeline summaries across Markdown and HTML exports.
    pending_cat_note = store.add_work_note(
        pid,
        note_category='discussion',
        text='Pending note with redacted category.',
        note_date='1999-04-10',
        actor=Actor.agent('codex'),
    )
    lib.redact_work_record_entry(
        pid,
        entry_id=edited_entry['entry_id'],
        field='details.note_category',
        start=0,
        end=len('research'),
        reason='Hide confirmed category',
    )
    lib.redact_work_record_entry(
        pid,
        entry_id=pending_cat_note.entry_id,
        field='details.note_category',
        start=0,
        end=len('discussion'),
        reason='Hide pending category',
    )
    md_cat = lib.export_work_record(pid, fmt='markdown')['content']
    html_cat = lib.export_work_record(pid, fmt='html')['content']
    assert '#### Work note (\\[Redacted by Author: Hide confirmed category\\]' in md_cat
    assert '#### Pending Work note (\\[Redacted by Author: Hide pending category\\]' in md_cat
    assert '[Redacted by Author: Hide confirmed category]' in html_cat
    assert '[Redacted by Author: Hide pending category]' in html_cat
    assert 'Revised Work note [research]' not in md_cat
    assert 'Revised Work note [research]' not in html_cat
    assert '[pending discussion]' not in md_cat
    assert '[pending discussion]' not in html_cat
    assert '#### Work note (Research' not in md_cat
    assert '#### Pending Work note (Discussion' not in md_cat
    assert 'Work note (Research' not in html_cat
    assert 'Pending Work note (Discussion' not in html_cat

    # #11: multiline dismiss_work_note reason preserves newlines in details while collapsing in summary
    agent_note2 = store.add_work_note(
        pid,
        note_category='discussion',
        text='Pending note to dismiss.',
        actor=Actor.agent('codex'),
    )
    dismissed = lib.dismiss_work_note(
        pid,
        agent_note2.details['note_id'],
        reason='Line one\n\tLine two secret',
    )
    assert '\n' in dismissed['details']['reason']
    assert '\n' not in dismissed['summary']
    assert 'Line one Line two secret' in dismissed['summary']

    # #5 & #6: Agent CLI list-evidence & work-record show enforce ONE cumulative budget
    # and include revision_note / reason / source_label / attachment notes.
    lib.update_project(pid, ai_policy_restrictions={'max_excerpt_chars': 100, 'max_excerpt_blocks': 1})
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'codex')
    rc_list, out_list, _ = _cli_main(monkeypatch, capsys, root, 'work-record', 'list-evidence', pid, '--json')
    assert rc_list == 0
    list_payload = json.loads(out_list)
    assert list_payload['bounded'] is True
    att_row = list_payload['linked_attachments'][0]
    total_att_chars = len(att_row.get('source_label', '')) + len(att_row.get('note', ''))
    assert total_att_chars <= 100

    rc_show, out_show, _ = _cli_main(monkeypatch, capsys, root, 'work-record', 'show', pid, '--json')
    assert rc_show == 0
    show_payload = json.loads(out_show)
    assert show_payload['bounded'] is True
    # Entry prose consumed the shared 100-char unresolved budget before evidence_attachments!
    assert show_payload['evidence_attachments'][0]['source_label'] == ''
    assert show_payload['evidence_attachments'][0]['note'] == ''
    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)

    # #9: source_path / archived_at tampering in meta.json fails verify()
    meta_path = root / '.library' / 'work-records' / ATTACHMENTS_DIRNAME / pid / aid_ws / ATTACHMENT_META_FILENAME
    orig_meta_text = meta_path.read_text(encoding='utf-8')
    bad_meta = json.loads(orig_meta_text)
    bad_meta['source_path'] = '/tampered/elsewhere.txt'
    meta_path.write_text(json.dumps(bad_meta), encoding='utf-8')
    tampered_prov = lib.verify_work_record(pid)
    assert tampered_prov['valid'] is False
    assert any(i['code'] == 'attachment_meta_mismatch' for i in tampered_prov['issues'])
    meta_path.write_text(orig_meta_text, encoding='utf-8')
    assert lib.verify_work_record(pid)['valid'] is True

    # #3: Uncertain chain failure after writing log retains archived bytes so recovery & verify succeed
    uncertain_file = ext_dir / 'uncertain.txt'
    uncertain_file.write_text('Uncertain commit attachment.', encoding='utf-8')
    orig_atomic = store_mod._atomic_write_json

    def _fail_on_head_json(target_path: Path, payload: dict):
        if target_path.name == 'head.json':
            raise OSError('simulated head write failure after log append')
        return orig_atomic(target_path, payload)

    monkeypatch.setattr(store_mod, '_atomic_write_json', _fail_on_head_json)
    with pytest.raises(OSError, match='simulated head write failure'):
        store.attach_evidence(
            pid,
            uncertain_file,
            kind='process_evidence',
            source_label='Uncertain commit file',
        )
    monkeypatch.undo()
    # Recover pending/head -> attachment archive MUST still exist and pass verify!
    lib.recover_work_record(pid)
    rec_verify = lib.verify_work_record(pid)
    assert rec_verify['valid'] is True
    assert any(a['source_label'] == 'Uncertain commit file' for a in lib.list_work_record_attachments(pid)['linked_attachments'])

    # #4: Legacy custom entry with entry_type='work_note' and empty details={} verifies cleanly
    from book_library.work_record.chain import build_head, canonical_json, compute_content_hash
    from book_library.work_record import GENESIS_HASH, HEAD_FILENAME, LOG_FILENAME, SCHEMA_VERSION
    hist_dir = store.base_dir / 'legacy_rec_01'
    hist_dir.mkdir(parents=True, exist_ok=True)
    hist_payload = {
        'schema_version': SCHEMA_VERSION,
        'record_id': 'legacy_rec_01',
        'seq': 1,
        'entry_id': 'wre_legacy0001',
        'timestamp': '2026-12-01T10:00:00+00:00',
        'actor': Actor.user().to_dict(),
        'producer': 'work_record',
        'category': 'author_work',
        'entry_type': 'work_note',
        'attestation': 'user_attested',
        'summary': 'Legacy unstructured note',
        'details': {},
        'prev_hash': GENESIS_HASH,
    }
    hist_payload['content_hash'] = compute_content_hash(hist_payload)
    (hist_dir / LOG_FILENAME).write_text(canonical_json(hist_payload) + '\n', encoding='utf-8')
    (hist_dir / HEAD_FILENAME).write_text(
        canonical_json(
            build_head(
                record_id='legacy_rec_01',
                entry_count=1,
                head_seq=1,
                head_hash=hist_payload['content_hash'],
                updated_at=hist_payload['timestamp'],
            )
        )
        + '\n',
        encoding='utf-8',
    )
    assert store.verify('legacy_rec_01').valid is True

    # Legacy work_note entries lacking note_id still export cleanly in Author's work.
    from book_library.work_record import ExportContext
    legacy_ctx = ExportContext(project_id='legacy_rec_01', project_title='Legacy Project')
    legacy_md = store.export_markdown('legacy_rec_01', context=legacy_ctx)
    legacy_html = store.export_html('legacy_rec_01', context=legacy_ctx)
    assert 'Legacy unstructured note' in legacy_md.split('## AI assistance')[0]
    assert 'Legacy unstructured note' in legacy_html.split('id="ai-assistance-heading"')[0]
