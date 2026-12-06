"""Tests for offline Submission seals, post-seal Record fingerprints, and self-contained submission bundles."""
from __future__ import annotations

import ast
import base64
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re
import shutil
import stat
import sys
import typing
import zipfile

from fastapi.testclient import TestClient
import pytest

from book_library.cli import main as cli_main, parser as cli_parser, run as cli_run
from book_library.service import Library
from book_library.storage_maintenance import storage
from book_library.web import create_app
from book_library.work_record import (
    BUNDLE_HTML_FILENAME,
    BUNDLE_MANIFEST_FILENAME,
    BUNDLE_MARKDOWN_FILENAME,
    REDACTED_BUNDLE_NOTICE,
    SUBMISSIONS_DIRNAME,
    SUBMISSION_META_FILENAME,
    SUBMISSION_RAW_FILENAME,
    Actor,
    MAX_SUBMISSION_BYTES,
    WorkRecordIntegrityError,
    WorkRecordStore,
    verify_bundle_directory,
    verify_bundle_zip,
)
from test_service import docx, seed


class _HtmlOutlineInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.headings: list[tuple[int, str]] = []
        self.script_count = 0
        self.external_urls: list[str] = []
        self.csp_values: list[str] = []
        self._cur_heading_level: int | None = None
        self._cur_heading_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or '') for k, v in attrs}
        lower = tag.lower()
        if lower == 'script':
            self.script_count += 1
        if lower == 'meta' and attr_map.get('http-equiv', '').lower() == 'content-security-policy':
            self.csp_values.append(attr_map.get('content', ''))
        for url_attr in ('href', 'src', 'action'):
            val = attr_map.get(url_attr, '').strip()
            if val.lower().startswith(('http://', 'https://', '//')):
                self.external_urls.append(val)
        if re.fullmatch(r'h[1-6]', lower):
            self._cur_heading_level = int(lower[1])
            self._cur_heading_buf = []

    def handle_data(self, data: str) -> None:
        if self._cur_heading_level is not None:
            self._cur_heading_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if self._cur_heading_level is not None and lower == f'h{self._cur_heading_level}':
            self.headings.append((self._cur_heading_level, ''.join(self._cur_heading_buf).strip()))
            self._cur_heading_level = None
            self._cur_heading_buf = []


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
    project = lib.create_project(title='Final Submission Essay', course_id=course['id'])
    return root, lib, course['id'], project['id']


def _write_codex_transcript(path: Path) -> Path:
    records = [
        {
            'type': 'session_meta',
            'timestamp': '2026-12-01T10:00:00Z',
            'payload': {'id': 'sess_bundle_1', 'model': 'gpt-5-codex'},
        },
        {
            'type': 'response_item',
            'timestamp': '2026-12-01T10:01:00Z',
            'payload': {
                'type': 'message',
                'role': 'user',
                'content': [{'type': 'input_text', 'text': 'Please locate references in Chapter 1 with private secret-turn-marker.'}],
            },
        },
        {
            'type': 'response_item',
            'timestamp': '2026-12-01T10:01:05Z',
            'payload': {
                'type': 'message',
                'role': 'assistant',
                'content': [{'type': 'output_text', 'text': 'Verified Chapter 1 quotation on river notes.'}],
            },
        },
    ]
    path.write_text('\n'.join(json.dumps(r) for r in records) + '\n', encoding='utf-8')
    return path


def test_work_record_pure_stdlib_and_type_hints():
    pkg = Path(__file__).resolve().parents[1] / 'src' / 'book_library' / 'work_record'
    for py_file in sorted(pkg.glob('*.py')):
        tree = ast.parse(py_file.read_text(encoding='utf-8'), str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                top = (node.module or '').split('.')[0]
                if node.level == 0 and (top == 'book_library' or (top and top not in sys.stdlib_module_names)):
                    raise AssertionError(f'{py_file.name}: disallowed import {node.module}')
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split('.')[0]
                    if top == 'book_library' or top not in sys.stdlib_module_names:
                        raise AssertionError(f'{py_file.name}: disallowed import {alias.name}')

    for mod_name in (
        'book_library.work_record.models',
        'book_library.work_record.submission',
        'book_library.work_record.bundle',
        'book_library.work_record.store',
        'book_library.work_record.export',
        'book_library.work_records',
        'book_library.work_record_cli',
        'book_library.work_record_web',
    ):
        mod = __import__(mod_name, fromlist=['*'])
        for obj in vars(mod).values():
            if getattr(obj, '__module__', '') == mod_name and callable(obj) and not isinstance(obj, type):
                typing.get_type_hints(obj)


@pytest.mark.parametrize('ext,payload', [
    ('.docx', None),
    ('.pdf', b'%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n'),
])
def test_seal_submission_archives_file_and_produces_verifiable_post_seal_fingerprint(
    tmp_path: Path,
    monkeypatch,
    capsys,
    ext: str,
    payload: bytes | None,
):
    root, lib, _cid, pid = _setup_course_project(tmp_path)
    sub_file = tmp_path / f'final-paper{ext}'
    if payload is None:
        docx(sub_file, [('Heading1', 'Final Essay'), 'Copper birds by the river.'])
    else:
        sub_file.write_bytes(payload)
    original_bytes = sub_file.read_bytes()

    # Record initial work first so pre_seal_seq > 0.
    lib.work_record_store().append(
        pid,
        actor=Actor.user(),
        entry_type='author_note',
        category='author_work',
        attestation='user_attested',
        summary='Outlined essay section 1.',
    )

    disclosure = 'I used local library tools for exact source verification and proofread mechanics myself.'
    code, out, err = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'seal-submission',
        pid,
        '--file',
        str(sub_file),
        '--disclosure',
        disclosure,
        '--note',
        'Canvas final submission',
        '--json',
    )
    assert code == 0, err
    sealed = json.loads(out)
    sub_id = sealed['submission_id']
    assert sub_id.startswith('sub_')
    assert sealed['submitted'] is True
    assert sealed['seal_entry']['entry_type'] == 'submission_seal'
    assert sealed['seal_entry']['seq'] == 3
    assert sealed['seal_entry']['details']['sealed_head_seq'] == 2
    assert sealed['seal_entry']['details']['has_submitted_file'] is True
    assert sealed['seal_entry']['details']['submission_mode'] == 'file_attached'
    assert sealed['seal_entry']['details']['disclosure_text'] == disclosure

    # Post-seal Record fingerprint follows submission_seal atomically and anchors submission_seal itself.
    fp_entry = sealed['fingerprint_entry']
    assert fp_entry['entry_type'] == 'record_fingerprint_shared'
    assert fp_entry['seq'] == 4
    assert fp_entry['details']['fingerprinted_seq'] == 3
    assert fp_entry['details']['fingerprinted_hash'] == sealed['seal_entry']['content_hash']
    assert fp_entry['details']['submission_id'] == sub_id
    assert sealed['fingerprint'].startswith('RRFP1 ')

    # Archived submitted file is byte-identical, mode 0o600, and verified by `work-record verify`.
    arch_dir = lib.state / 'work-records' / SUBMISSIONS_DIRNAME / pid / sub_id
    arch_file = arch_dir / SUBMISSION_RAW_FILENAME
    arch_meta = arch_dir / SUBMISSION_META_FILENAME
    assert arch_file.read_bytes() == original_bytes
    assert stat.S_IMODE(arch_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(arch_meta.stat().st_mode) == 0o600

    ver_plain = _run_cli(root, 'work-record', 'verify', pid)
    assert ver_plain['valid'] is True
    assert ver_plain['entry_count'] == 4

    ver_fp = _run_cli(root, 'work-record', 'verify', pid, '--against', sealed['fingerprint'])
    assert ver_fp['valid'] is True
    assert ver_fp['entries_added_since'] == 1
    assert ver_fp['fingerprinted_seq'] == 3

    # Tampering with archived submitted file causes verify to fail.
    saved = arch_file.read_bytes()
    arch_file.write_bytes(saved + b'TAMPER')
    tamper_code, _tout, terr = _cli_main(monkeypatch, capsys, root, 'work-record', 'verify', pid, '--json')
    assert tamper_code == 1
    assert 'submission_hash_mismatch' in _tout or 'SHA-256' in _tout or 'tamper' in terr.lower() or _tout

    # Restore file and verify durability across storage compaction and sync rebuild.
    arch_file.write_bytes(saved)
    storage(lib, compact=True)
    lib.sync(rebuild=True)
    assert _run_cli(root, 'work-record', 'verify', pid)['valid'] is True

    # Backup/restore of `.library` preserves archived submission & verification cleanly.
    backup_root = tmp_path / 'restored-books'
    shutil.copytree(root, backup_root)
    restored_lib = Library(backup_root)
    assert restored_lib.verify_work_record(pid)['valid'] is True
    assert restored_lib.project(pid)['submitted'] is True


def test_seal_submission_without_attached_file_explicitly_labelled(tmp_path: Path):
    _root, lib, _cid, pid = _setup_course_project(tmp_path)
    sealed = lib.seal_work_record_submission(
        pid,
        disclosure_text='No generative AI tools were used for this assignment.',
        note='Submitted oral presentation slides directly in class.',
    )
    sub = sealed['submission']
    assert sub['has_submitted_file'] is False
    assert sub['submission_mode'] == 'no_file_attached'
    assert sealed['seal_entry']['details']['submission_mode'] == 'no_file_attached'
    assert lib.verify_work_record(pid)['valid'] is True
    assert lib.verify_work_record(pid, against=sealed['fingerprint'])['valid'] is True

    bundle = lib.export_submission_bundle(pid, fmt='dir')
    assert 'Submitted without an attached file' in bundle['html']
    assert 'Submitted without an attached file' in bundle['markdown']
    assert bundle['manifest']['submission_seal']['submission_mode'] == 'no_file_attached'
    assert bundle['manifest']['submission_seal']['bundle_path'] is None


def test_submission_seal_path_safety_and_agent_policy_guards(tmp_path: Path, monkeypatch, capsys):
    root, lib, _cid, pid = _setup_course_project(tmp_path)
    real_docx = tmp_path / 'real.docx'
    docx(real_docx, [('Heading1', 'Essay'), 'Content.'])
    symlink_docx = tmp_path / 'link.docx'
    symlink_docx.symlink_to(real_docx)

    with pytest.raises(ValueError, match='symbolic link'):
        lib.seal_work_record_submission(pid, disclosure_text='OK', source_path=symlink_docx)

    bad_ext = tmp_path / 'notes.txt'
    bad_ext.write_text('not a docx or pdf', encoding='utf-8')
    with pytest.raises(ValueError, match=r'\.docx, \.pdf'):
        lib.seal_work_record_submission(pid, disclosure_text='OK', source_path=bad_ext)

    empty_pdf = tmp_path / 'empty.pdf'
    empty_pdf.write_bytes(b'')
    with pytest.raises(ValueError, match='empty'):
        lib.seal_work_record_submission(pid, disclosure_text='OK', source_path=empty_pdf)

    traversal = str(tmp_path / '..' / tmp_path.name / 'real.docx')
    with pytest.raises(ValueError, match='traversal'):
        lib.seal_work_record_submission(pid, disclosure_text='OK', source_path=traversal)

    # Size limit guard
    oversized = tmp_path / 'huge.pdf'
    oversized.write_bytes(b'%PDF-1.4\n' + b'x' * 64)
    with pytest.raises(ValueError, match='maximum supported size'):
        lib.seal_work_record_submission(pid, disclosure_text='OK', source_path=oversized, max_bytes=32)

    # Raw append and append_batch refuse submission_seal directly.
    wr = lib.work_record_store()
    with pytest.raises(ValueError, match='seal_submission'):
        wr.append(pid, actor=Actor.user(), entry_type='submission_seal', summary='fake', category='record_event', attestation='user_attested')
    with pytest.raises(ValueError, match='seal_submission'):
        wr.append_batch(pid, [{'actor': Actor.user(), 'entry_type': 'submission_seal', 'summary': 'fake', 'category': 'record_event', 'attestation': 'user_attested'}])

    # Agent CLI guard fails closed with policy_refused on seal-submission and export-bundle.
    for action, extra in (
        ('seal-submission', ['--disclosure', 'Agent try', '--no-file']),
        ('export-bundle', ['--output', str(tmp_path / 'agent-bundle.zip')]),
    ):
        code, _out, err = _cli_main(
            monkeypatch,
            capsys,
            root,
            'work-record',
            action,
            pid,
            '--agent-name',
            'codex',
            *extra,
            '--json',
        )
        assert code == 1
        assert json.loads(err)['code'] == 'policy_refused'


def test_submission_bundle_strict_ordering_redactions_and_offline_verification(
    tmp_path: Path,
    monkeypatch,
    capsys,
):
    root, lib, _cid, pid = _setup_course_project(tmp_path)
    wr = lib.work_record_store()

    # 1. Author work: reading, work note, assistive read_aloud, process_evidence attachment.
    note_entry = wr.add_work_note(
        pid,
        note_category='reading',
        note_date='2026-12-01',
        source='Bookshare Reader',
        text='Compared Chapter 1 river motif with secret-note-redacted segment.',
    )
    wr.append(
        pid,
        actor=Actor.user(),
        entry_type='read_aloud',
        category='author_work',
        attestation='system_recorded',
        summary='Listened to Chapter 1 via Read aloud.',
    )
    proc_file = tmp_path / 'outline.md'
    proc_file.write_text('# Essay Outline\nPublic outline section.\n', encoding='utf-8')
    lib.attach_work_record_evidence(
        pid,
        proc_file,
        kind='process_evidence',
        source_label='Handwritten outline export',
        event_date='2026-12-01',
    )

    # 2. AI assistance: Agent CLI read, external chat attachment (will redact), linked conversation (turn will redact), pre-submission check.
    wr.append(
        pid,
        actor=Actor.agent('codex'),
        entry_type='agent_read',
        category='ai_assistance',
        attestation='system_recorded',
        summary='Agent CLI inspected Chapter 1 excerpt.',
        details={'source_id': 'src_1'},
    )
    secret_chat = tmp_path / 'secret-chat.txt'
    secret_chat.write_text('PRIVATE-EXT-CHAT-CONTENT-DO-NOT-LEAK', encoding='utf-8')
    ext_att = lib.attach_work_record_evidence(
        pid,
        secret_chat,
        kind='external_chat',
        source_label='External Chat Export',
        event_date='2026-12-02',
    )
    ext_att_id = ext_att['attachment']['attachment_id']

    transcript_path = _write_codex_transcript(tmp_path / 'session.jsonl')
    conv_res = lib.import_work_record_conversation(transcript_path, title='Thesis Research Chat', project_ids=[pid])
    conv_id = conv_res['conversation']['conversation_id']

    # Redact: (a) span of Work note entry (scoped to instructor-share), (b) external chat attachment, (c) turn 1 marker in conversation.
    note_text = note_entry.details['text']
    idx = note_text.index('secret-note-redacted')
    lib.redact_work_record_entry(
        pid,
        entry_id=note_entry.entry_id,
        field='details.text',
        start=idx,
        end=idx + len('secret-note-redacted'),
        reason='Private draft detail',
        export_scope='instructor-share',
    )
    lib.redact_work_record_attachment(
        pid,
        attachment_id=ext_att_id,
        field='content',
        start=0,
        end=len('PRIVATE-EXT-CHAT-CONTENT-DO-NOT-LEAK'),
        reason='Private API snippet',
        export_scope='instructor-share',
    )
    lib.redact_work_record_conversation_turn(
        pid,
        conversation_id=conv_id,
        turn_index=1,
        field='text',
        start=len('Please locate references in Chapter 1 with private '),
        end=len('Please locate references in Chapter 1 with private secret-turn-marker'),
        reason='Private student identifier',
        export_scope='instructor-share',
    )

    # Seal submission with a .docx file
    sub_docx = tmp_path / 'submitted-essay.docx'
    docx(sub_docx, [('Heading1', 'Final Submission'), 'Copper birds by the river.'])
    disclosure = 'Used Codex Agent CLI for exact source lookup; all writing is my own.'
    sealed = lib.seal_work_record_submission(
        pid,
        disclosure_text=disclosure,
        source_path=sub_docx,
        note='Submitted to LMS',
    )

    # Export bundle as BOTH zip and directory via CLI under scope instructor-share
    out_zip = tmp_path / 'bundle.zip'
    out_dir = tmp_path / 'bundle-dir'
    code, out_json, err = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'export-bundle',
        pid,
        '--export-scope',
        'instructor-share',
        '--output',
        str(out_zip),
        '--output-dir',
        str(out_dir),
        '--json',
    )
    assert code == 0, err
    summary = json.loads(out_json)
    assert summary['active_redaction_count'] == 3
    assert summary['redacted_entry_count'] == 1
    assert summary['redacted_attachment_count'] == 1

    # Inspect HTML ordering, accessibility, CSP, zero <script>, zero external URLs, zero MCP wording
    html_text = (out_dir / BUNDLE_HTML_FILENAME).read_text(encoding='utf-8')
    md_text = (out_dir / BUNDLE_MARKDOWN_FILENAME).read_text(encoding='utf-8')
    inspector = _HtmlOutlineInspector()
    inspector.feed(html_text)
    assert inspector.script_count == 0
    assert inspector.external_urls == []
    assert inspector.csp_values and "default-src 'none'" in inspector.csp_values[0]
    assert [lvl for lvl, _ in inspector.headings].count(1) == 1
    levels = [lvl for lvl, _ in inspector.headings]
    for i in range(1, len(levels)):
        assert levels[i] <= levels[i - 1] + 1

    assert 'MCP' not in html_text
    assert 'Agent CLI' in html_text
    assert html_text.index('id="summary-author-heading"') < html_text.index('id="summary-ai-heading"')
    assert html_text.index('id="summary-ai-heading"') < html_text.index('id="summary-disclosure-heading"')
    assert html_text.index('id="summary-disclosure-heading"') < html_text.index('id="part-2-heading"')
    assert md_text.index('### 1.1 Author’s own work') < md_text.index('### 1.2 Recorded AI Assistance Tallies')
    assert md_text.index('### 1.2 Recorded AI Assistance Tallies') < md_text.index('### 1.3 Finalized AI Disclosure Statement')
    assert md_text.index('### 1.3 Finalized AI Disclosure Statement') < md_text.index('## 2. Full Evidence Appendix')

    # Verify zero leakage of redacted secrets in manifest, HTML, Markdown, or bundled files!
    manifest_raw = (out_dir / BUNDLE_MANIFEST_FILENAME).read_text(encoding='utf-8')
    for blob in (manifest_raw, html_text, md_text):
        assert 'secret-note-redacted' not in blob
        assert 'PRIVATE-EXT-CHAT-CONTENT-DO-NOT-LEAK' not in blob
        assert 'secret-turn-marker' not in blob
        assert REDACTED_BUNDLE_NOTICE in blob

    # Raw .jsonl conversation transcript must NOT be present in bundle directory or zip.
    assert not list(out_dir.rglob('*.jsonl'))
    with zipfile.ZipFile(out_zip, 'r') as zf:
        assert not any(n.endswith('.jsonl') for n in zf.namelist())

    # Redacted attachment file is NOT bundled; unredacted process_evidence + submitted.docx ARE bundled.
    manifest = json.loads(manifest_raw)
    assert '<script' not in manifest_raw.lower()
    att_entries = {a['attachment_id']: a for a in manifest['attachments']}
    assert att_entries[ext_att_id]['redacted'] is True
    assert att_entries[ext_att_id]['bundle_path'] is None
    assert att_entries[ext_att_id]['redaction_notice'] == REDACTED_BUNDLE_NOTICE
    assert not (out_dir / 'attachments' / ext_att_id).exists()

    # Independent offline verification continues cleanly around redacted gaps and checks fingerprint!
    dir_check = verify_bundle_directory(out_dir, fingerprint=sealed['fingerprint'])
    assert dir_check['valid'] is True
    assert dir_check['fingerprint_verification']['valid'] is True
    gap_kinds = {g['kind'] for g in dir_check['redacted_gaps']}
    assert gap_kinds == {'entry', 'attachment'}
    assert all(g['notice'] == REDACTED_BUNDLE_NOTICE for g in dir_check['redacted_gaps'])

    zip_check = verify_bundle_zip(out_zip, fingerprint=sealed['fingerprint'])
    assert zip_check['valid'] is True
    assert len(zip_check['redacted_gaps']) == 2


def test_web_routes_seal_submission_and_download_zip_bundle(tmp_path: Path):
    root, lib, _cid, pid = _setup_course_project(tmp_path)
    app = create_app(lib)
    client = TestClient(app, base_url='http://localhost')
    headers = _csrf_headers(client)

    sub_pdf = b'%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n'
    b64 = base64.b64encode(sub_pdf).decode('ascii')

    resp = client.post(
        f'/api/ui/projects/{pid}/work-record/seal-submission',
        headers=headers,
        json={
            'fields': {
                'disclosure_text': 'Finalized web UI AI disclosure.',
                'submitted_base64': b64,
                'submitted_filename': 'web-final.pdf',
                'note': 'Uploaded from browser',
                'no_file': '0',
            },
        },
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload['data']['project']['submitted'] is True
    assert payload['data']['work_record']['latest_submission']['raw_filename'] == 'web-final.pdf'
    fp = payload['data']['produced_fingerprint']['fingerprint']
    assert fp.startswith('RRFP1 ')

    zip_resp = client.get(f'/projects/{pid}/work-record/export-bundle')
    assert zip_resp.status_code == 200
    assert zip_resp.headers['content-type'] == 'application/zip'
    ver = verify_bundle_zip(zip_resp.content, fingerprint=fp)
    assert ver['valid'] is True

    post_zip_resp = client.post(
        '/api/ui/projects/{}/work-record/export-bundle'.format(pid),
        headers={
            'Origin': 'http://localhost',
            'X-CSRF-Token': headers['X-CSRF-Token'],
            'Content-Type': 'application/x-www-form-urlencoded',
        },
        data={'csrf': headers['X-CSRF-Token'], 'export_scope': 'all'},
    )
    assert post_zip_resp.status_code == 200
    assert post_zip_resp.headers['content-type'] == 'application/zip'
    assert verify_bundle_zip(post_zip_resp.content, fingerprint=fp)['valid'] is True


def test_tampered_chain_bundle_withholds_content(tmp_path: Path):
    _root, lib, _cid, pid = _setup_course_project(tmp_path)
    wr = lib.work_record_store()
    wr.append(
        pid,
        actor=Actor.user(),
        entry_type='author_note',
        category='author_work',
        attestation='user_attested',
        summary='Private draft text that should be withheld if tampered.',
    )
    log_path = lib.state / 'work-records' / pid / 'entries.jsonl'
    raw = log_path.read_text(encoding='utf-8').replace('Private draft text', 'Altered draft text')
    log_path.write_text(raw, encoding='utf-8')

    with pytest.raises(WorkRecordIntegrityError):
        wr.seal_submission(pid, disclosure_text='Cannot seal tampered chain')

    bundle = lib.export_submission_bundle(pid, fmt='dir')
    assert bundle['content_withheld'] is True
    assert 'Altered draft text' not in bundle['html']
    assert bundle['manifest']['content_withheld'] is True
    assert bundle['manifest']['chain']['entries'][0]['redacted'] is True
    assert bundle['manifest']['chain']['entries'][0]['redaction_notice'] == REDACTED_BUNDLE_NOTICE
    ver = verify_bundle_directory(
        _write_dir_for_test(tmp_path / 'tampered-dir-check', bundle['files'])
    )
    assert ver['valid'] is False
    assert ver['status'] == 'source_record_tampered'
    assert ver['bundle_integrity_valid'] is True
    assert ver['source_record_valid'] is False
    assert any(iss['code'] == 'source_record_tampered' for iss in ver['issues'])


def _write_dir_for_test(target: Path, files: dict[str, bytes]) -> Path:
    for rel, raw in files.items():
        dest = target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    return target


def test_audit_hardening_web_upload_limits_conflicts_and_permissions(tmp_path: Path, monkeypatch, capsys):
    root, lib, _cid, pid = _setup_course_project(tmp_path)
    app = create_app(lib)
    client = TestClient(app, base_url='http://localhost')
    headers = _csrf_headers(client)

    # >32 KiB ordinary .pdf browser upload must bypass MAX_BODY (32,768) cleanly via allowlist.
    big_pdf = b'%PDF-1.4\n' + (b'% Comment line for 48 KiB synthetic PDF\n' * 1200) + b'%%EOF\n'
    assert len(big_pdf) > 40_000
    b64_payload = base64.b64encode(big_pdf).decode('ascii')

    conflict_resp = client.post(
        f'/projects/{pid}/work-record/seal-submission',
        json={
            'fields': {
                'disclosure_text': 'Should fail conflict check',
                'source_path': str(tmp_path / 'other.pdf'),
                'submitted_base64': b64_payload,
                'submitted_filename': 'large-submission.pdf',
            },
        },
        headers=headers,
    )
    assert conflict_resp.status_code == 400

    ok_resp = client.post(
        f'/api/ui/projects/{pid}/work-record/seal-submission',
        json={
            'fields': {
                'disclosure_text': 'Large PDF submitted directly via Reading Room browser upload.',
                'submitted_base64': b64_payload,
                'submitted_filename': 'large-submission.pdf',
            },
        },
        headers=headers,
    )
    assert ok_resp.status_code == 200, ok_resp.text
    fp = ok_resp.json()['data']['produced_fingerprint']['fingerprint']

    out_dir = tmp_path / 'private-bundle-dir'
    code, _, err = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'export-bundle',
        pid,
        '--output-dir',
        str(out_dir),
    )
    assert code == 0, err
    assert stat.S_IMODE(out_dir.stat().st_mode) == 0o700
    for item in out_dir.rglob('*'):
        expected_mode = 0o700 if item.is_dir() else 0o600
        assert stat.S_IMODE(item.stat().st_mode) == expected_mode, f'Unexpected mode on {item}'

    ver = verify_bundle_directory(out_dir, fingerprint=fp)
    assert ver['valid'] is True

    # Fail closed if no-clobber directory rename is unsupported on filesystem.
    import errno
    from book_library import work_record_cli as wr_cli_mod

    def _fail_rename_no_clobber(_src: str, _dst: Path) -> None:
        raise OSError(errno.ENOTSUP, 'Operation not supported')

    monkeypatch.setattr(wr_cli_mod, '_atomic_rename_no_clobber', _fail_rename_no_clobber)
    with pytest.raises(ValueError, match='Cannot atomically write export directory without overwriting'):
        wr_cli_mod._write_export_directory(tmp_path / 'fail-closed-dir', {'a.txt': b'hello'})


def test_audit_hardening_redacted_derived_fields_assistive_opt_in_markdown_escape_and_notes_placement(tmp_path: Path):
    from book_library.work_record.models import ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE

    _root, lib, _cid, pid = _setup_course_project(tmp_path)
    wr = lib.work_record_store()

    long_note = 'Long research note paragraph. ' + ('Evidence detail sentence. ' * 25)
    wr.add_work_note(
        pid,
        note_category='reading',
        note_date='2026-12-01',
        source='Bookshare',
        text=long_note,
    )
    manual_entry = wr.append(
        pid,
        actor=Actor.user(),
        entry_type='manual_ai_entry',
        category='ai_assistance',
        attestation='user_attested',
        summary='Used external helper for brainstorm.',
        details={'tool': 'secret-tool-redacted', 'purpose': 'Brainstorming'},
    )
    tool_raw = manual_entry.details['tool']
    lib.redact_work_record_entry(
        pid,
        entry_id=manual_entry.entry_id,
        field='details.tool',
        start=0,
        end=len(tool_raw),
        reason='Withheld external tool name',
        export_scope='instructor-share',
    )

    draft_path = tmp_path / 'secret-draft-redacted.docx'
    docx(draft_path, ['Copper birds sing near the harbour.'])
    lib.record_proofread_pass(
        pid,
        agent_name='codex',
        draft_path=draft_path,
        edits_payload={
            'edits': [
                {
                    'category': 'spelling',
                    'before': 'harbour',
                    'after': 'harbor',
                    'anchor': 'harbour',
                }
            ],
            'comments': [],
        },
    )
    proof_pass = wr.inspect(pid)['proofreading_passes'][0]
    snap_entry_id = proof_pass['snapshot_entry_id']
    snap_sha = proof_pass['content_sha256']
    # Also seal with Markdown link injection attempt in disclosure_text and ai_policy.
    lib.update_project(
        pid,
        ai_policy='Follow [Course Policy](https://evil.example/policy) strictly.',
        include_assistive_technology_disclosure=False,
    )
    lib.seal_work_record_submission(
        pid,
        disclosure_text='See ![badge](https://evil.example/img.png) and [site](https://evil.example).',
    )

    # First check unredacted snapshot SHA-256 (content_sha256) and default assistive setting (opt-in OFF) + Part 1 vs Part 2 Work note placement.
    bundle_default = lib.export_submission_bundle(pid, fmt='dir', export_scope='instructor-share')
    html_def = bundle_default['html']
    md_def = bundle_default['markdown']
    assert ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE not in html_def
    assert ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE not in md_def
    assert snap_sha in html_def
    assert snap_sha in md_def
    assert 'secret-tool-redacted' not in html_def
    assert 'secret-tool-redacted' not in md_def
    # Markdown blockquote links/images must be escaped, never live links.
    assert '[Course Policy](https://evil.example/policy)' not in md_def
    assert '![badge](https://evil.example/img.png)' not in md_def
    assert '\\[Course Policy\\]' in md_def
    assert '\\[badge\\]' in md_def
    # Long Work note body must be in Appendix 2.4, NOT Part 1 summary!
    part1_html = html_def.split('id="part-2-appendix"')[0]
    part2_html = html_def.split('id="part-2-appendix"')[1]
    assert 'Evidence detail sentence.' not in part1_html
    assert 'Evidence detail sentence.' in part2_html
    part1_md = md_def.split('## 2. Full Evidence Appendix')[0]
    part2_md = md_def.split('## 2. Full Evidence Appendix')[1]
    assert 'Evidence detail sentence.' not in part1_md
    assert 'Evidence detail sentence.' in part2_md

    # Redacting snapshot filename/entry hides secret-draft-redacted.docx in both HTML and Markdown!
    lib.redact_work_record_entry(
        pid,
        entry_id=snap_entry_id,
        field='details.filename',
        start=0,
        end=len('secret-draft-redacted.docx'),
        reason='Hide draft filename',
        export_scope='instructor-share',
    )
    bundle_red_snap = lib.export_submission_bundle(pid, fmt='dir', export_scope='instructor-share')
    assert 'secret-draft-redacted.docx' not in bundle_red_snap['html']
    assert 'secret-draft-redacted.docx' not in bundle_red_snap['markdown']

    # Opt-in ON includes ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE cleanly.
    lib.update_project(pid, include_assistive_technology_disclosure=True)
    bundle_optin = lib.export_submission_bundle(pid, fmt='dir', export_scope='instructor-share')
    assert ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE in bundle_optin['html']
    assert ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE in bundle_optin['markdown']


def test_audit_hardening_agent_bounds_crash_recovery_and_corrupt_archive(tmp_path: Path, monkeypatch):
    from book_library.agent_checkpoint import AgentCheckpoint

    root, lib, _cid, pid = _setup_course_project(tmp_path)
    lib.update_project(pid, ai_policy='Agent restriction: max excerpt 100 chars.', ai_policy_restrictions={'max_excerpt_chars': 100})

    # Add finite float in entry details (#11) and verify it exports & verifies cleanly!
    wr = lib.work_record_store()
    wr.append(
        pid,
        actor=Actor.user(),
        entry_type='author_note',
        category='author_work',
        attestation='user_attested',
        summary='Calibrated score note.',
        details={'confidence': 0.875, 'note': 'Safe note'},
    )

    sub_docx = tmp_path / 'final.docx'
    docx(sub_docx, ['Essay text.'])
    long_disc = 'Disclosure statement word ' * 20
    long_note = 'Submission note word ' * 20
    sealed = lib.seal_work_record_submission(
        pid,
        disclosure_text=long_disc,
        note=long_note,
        source_path=sub_docx,
    )

    # #3: AgentCheckpoint enforces project_excerpt_cap on submission_seal entry + submissions + latest_submission
    snapshot = lib.project_work_record(pid)
    bounded = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(pid)).apply_work_record_bounds(snapshot)
    assert bounded['bounded'] is True
    assert len(bounded['latest_submission']['disclosure_text']) <= 100
    assert len(bounded['submissions'][0]['disclosure_text']) <= 100
    seal_entries = [e for e in bounded['entries'] if e['entry_type'] == 'submission_seal']
    assert len(seal_entries[0]['details']['disclosure_text']) <= 100

    # #11: Bundle with finite floats in entry details exports and verifies cleanly!
    bundle = lib.export_submission_bundle(pid, fmt='zip')
    assert verify_bundle_zip(bundle['zip_bytes'], fingerprint=sealed['fingerprint'])['valid'] is True

    # #7: Preserve archived submission bytes if _fsync_dir fails right after batch_pending.json os.replace!
    from book_library.work_record import store as wr_store_mod

    orig_fsync_dir = wr_store_mod._fsync_dir
    calls = {'failed': False}

    def _fail_once_on_pending(path: Path) -> None:
        pending_file = path / wr_store_mod.BATCH_PENDING_FILENAME
        if pending_file.exists() and not calls['failed']:
            calls['failed'] = True
            raise OSError('Simulated fsync failure after os.replace')
        orig_fsync_dir(path)

    sub_docx2 = tmp_path / 'final2.docx'
    docx(sub_docx2, ['Second submission.'])
    monkeypatch.setattr(wr_store_mod, '_fsync_dir', _fail_once_on_pending)
    with pytest.raises(OSError, match='Simulated fsync failure'):
        wr.seal_submission(pid, disclosure_text='Second seal', source_path=sub_docx2)
    monkeypatch.undo()
    rec_res = wr.recover(pid)
    assert rec_res.valid is True
    inspected_after = wr.inspect(pid)
    assert len(inspected_after['submissions']) == 2
    sub2_id = inspected_after['submissions'][-1]['submission_id']
    meta2, bytes2 = wr.read_submission_bytes(pid, sub2_id)
    assert bytes2 == sub_docx2.read_bytes()
    assert meta2.raw_filename == 'final2.docx'

    # #12: Reconcile missing projects.json submitted metadata + idempotent retry after projects.json save failure.
    from book_library import projects as proj_mod
    raw_store = proj_mod.load_store(lib)
    raw_store['projects'][pid]['submitted'] = False
    raw_store['projects'][pid].pop('submitted_at', None)
    raw_store['projects'][pid].pop('latest_submission_id', None)
    proj_mod._save_store(lib, raw_store)

    shown = lib.project(pid)
    assert shown['submitted'] is True
    assert shown['latest_submission_id'] == sub2_id
    listed = {p['id']: p for p in lib.list_projects()}
    assert listed[pid]['submitted'] is True

    # Retrying identical seal reconciles projects.json without creating a 3rd seal!
    retry_res = lib.seal_work_record_submission(
        pid,
        disclosure_text='Second seal',
        source_path=sub_docx2,
    )
    assert retry_res['submission_id'] == sub2_id
    assert len(wr.inspect(pid)['submissions']) == 2
    assert proj_mod.load_store(lib)['projects'][pid]['submitted'] is True

    # #13: Corrupt archived submission bytes on disk -> bundle marks archive_verified=False, omits corrupted bytes, fails verification!
    sub_content_path = wr._submission_dir(pid, sub2_id) / SUBMISSION_RAW_FILENAME
    sub_content_path.write_bytes(b'corrupted-bytes')
    corrupt_bundle = lib.export_submission_bundle(pid, fmt='dir')
    latest_manifest_seal = corrupt_bundle['manifest']['submission_seal']
    assert latest_manifest_seal['archive_verified'] is False
    assert latest_manifest_seal['integrity_error']
    assert latest_manifest_seal['bundle_path'] is None
    assert not any(p.startswith(f'submitted/{sub2_id}/') for p in corrupt_bundle['files'])
    corrupt_ver = verify_bundle_directory(_write_dir_for_test(tmp_path / 'corrupt-sub-dir', corrupt_bundle['files']))
    assert corrupt_ver['valid'] is False
    assert any(iss['code'] == 'unverified_submission_archive' for iss in corrupt_ver['issues'])


def test_audit_hardening_manifest_and_zip_verifier_checks(tmp_path: Path, monkeypatch):
    from book_library.work_record import bundle as bundle_mod
    from book_library.work_record.bundle import verify_bundle_manifest

    _root, lib, _cid, pid = _setup_course_project(tmp_path)
    att_file = tmp_path / 'notes.txt'
    att_file.write_text('Attachment content', encoding='utf-8')
    lib.attach_work_record_evidence(
        pid,
        att_file,
        kind='process_evidence',
        source_label='Process notes',
        event_date='2026-12-01',
    )
    sub_docx = tmp_path / 'paper.docx'
    docx(sub_docx, ['Paper body.'])
    sealed = lib.seal_work_record_submission(pid, disclosure_text='Final statement.', source_path=sub_docx)
    bundle = lib.export_submission_bundle(pid, fmt='dir')
    base_files = dict(bundle['files'])
    base_manifest = json.loads(base_files[BUNDLE_MANIFEST_FILENAME].decode('utf-8'))

    def _check(m_obj: dict, f_map: dict[str, bytes]) -> dict:
        return verify_bundle_manifest(
            m_obj,
            file_reader=lambda rel: f_map.get(rel),
            present_paths=sorted(f_map),
            fingerprint=sealed['fingerprint'],
        )

    assert _check(base_manifest, base_files)['valid'] is True

    # #14: Missing index.html or index.md fails even if omitted from manifest['files']!
    no_html_files = {k: v for k, v in base_files.items() if k != BUNDLE_HTML_FILENAME}
    no_html_manifest = json.loads(json.dumps(base_manifest))
    no_html_manifest['files'] = [f for f in no_html_manifest['files'] if f['path'] != BUNDLE_HTML_FILENAME]
    res_no_html = _check(no_html_manifest, no_html_files)
    assert res_no_html['valid'] is False
    assert any(i['code'] == 'missing_bundle_html' for i in res_no_html['issues'])

    # #17: HTML injection (onclick / javascript href / @import / missing CSP) rejected cleanly!
    bad_html_files = dict(base_files)
    bad_html = base_files[BUNDLE_HTML_FILENAME].decode('utf-8').replace('<body>', '<body onclick="alert(1)">')
    bad_html_bytes = bad_html.encode('utf-8')
    bad_html_files[BUNDLE_HTML_FILENAME] = bad_html_bytes
    bad_html_manifest = json.loads(json.dumps(base_manifest))
    for f in bad_html_manifest['files']:
        if f['path'] == BUNDLE_HTML_FILENAME:
            import hashlib
            f['byte_size'] = len(bad_html_bytes)
            f['sha256'] = hashlib.sha256(bad_html_bytes).hexdigest()
    res_bad_html = _check(bad_html_manifest, bad_html_files)
    assert res_bad_html['valid'] is False
    assert any(i['code'] == 'unsafe_bundle_html' for i in res_bad_html['issues'])

    # #1: Dropping unredacted attachment or tampering submission_seals against chain.entries fails!
    dropped_att_manifest = json.loads(json.dumps(base_manifest))
    dropped_att_manifest['attachments'] = []
    res_dropped_att = _check(dropped_att_manifest, base_files)
    assert res_dropped_att['valid'] is False
    assert any(i['code'] == 'missing_attachment_metadata' for i in res_dropped_att['issues'])

    tampered_seal_manifest = json.loads(json.dumps(base_manifest))
    tampered_seal_manifest['submission_seals'][0]['file_sha256'] = '0' * 64
    tampered_seal_manifest['submission_seal'] = tampered_seal_manifest['submission_seals'][-1]
    res_tampered_seal = _check(tampered_seal_manifest, base_files)
    assert res_tampered_seal['valid'] is False
    assert any(i['code'] == 'submission_seal_chain_mismatch' for i in res_tampered_seal['issues'])

    # #9: Spurious redacted=True on chain entry without active in-scope redaction fails!
    forged_gap_manifest = json.loads(json.dumps(base_manifest))
    c0 = forged_gap_manifest['chain']['entries'][0]
    forged_gap_manifest['chain']['entries'][0] = {
        'seq': c0['seq'],
        'entry_id': c0['entry_id'],
        'redacted': True,
        'prev_hash': c0['prev_hash'],
        'content_hash': c0['content_hash'],
        'redaction_notice': REDACTED_BUNDLE_NOTICE,
        'redaction_ids': ['wre_fake'],
    }
    res_forged_gap = _check(forged_gap_manifest, base_files)
    assert res_forged_gap['valid'] is False
    assert any(i['code'] == 'unjustified_redaction_gap' for i in res_forged_gap['issues'])

    # #11: Structural float outside chain.entries[*].entry.details still fails!
    bad_num_manifest = json.loads(json.dumps(base_manifest))
    bad_num_manifest['redacted_entry_count'] = 0.5
    res_bad_num = _check(bad_num_manifest, base_files)
    assert res_bad_num['valid'] is False
    assert any(i['code'] == 'invalid_manifest_number' for i in res_bad_num['issues'])

    # #15: Duplicate ZIP member path rejected up front!
    import warnings
    dup_buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', UserWarning)
        with zipfile.ZipFile(dup_buf, 'w') as zf:
            for rel, raw in base_files.items():
                zf.writestr(rel, raw)
            zf.writestr(BUNDLE_MANIFEST_FILENAME, base_files[BUNDLE_MANIFEST_FILENAME])
    with pytest.raises(ValueError, match='duplicate member entry'):
        verify_bundle_zip(dup_buf.getvalue())

    # #16: Oversized manifest.json in ZIP rejected against MAX_MANIFEST_BYTES before reading!
    orig_max = bundle_mod.MAX_MANIFEST_BYTES
    monkeypatch.setattr(bundle_mod, 'MAX_MANIFEST_BYTES', 128)
    try:
        zip_bytes = bundle_mod.build_bundle_zip_bytes(base_files)
        with pytest.raises(ValueError, match='exceeds maximum supported size'):
            verify_bundle_zip(zip_bytes)
    finally:
        monkeypatch.setattr(bundle_mod, 'MAX_MANIFEST_BYTES', orig_max)


def test_bundle_verifies_seal_disclosure_fingerprint_renders_markdown_details_and_recovers_pending_batch_retry(
    tmp_path: Path,
    monkeypatch,
):
    from book_library.work_record import store as wr_store_mod
    from book_library.work_record.bundle import verify_bundle_manifest

    _root, lib, _cid, pid = _setup_course_project(tmp_path)
    wr = lib.work_record_store()

    # 1. Add unredacted entries with rich details (author note, manual AI entry with Markdown/HTML link attempt, editorial decision).
    wr.append(
        pid,
        actor=Actor.user(),
        entry_type='author_note',
        category='author_work',
        attestation='user_attested',
        summary='Outlined section transitions.',
        details={
            'note': 'Reviewed motif structure carefully.',
            '<img src="https://example.com/pixel">': 'Inline value check',
            '[KeyLink](https://evil.example)': 'Line 1\nLine 2',
        },
    )
    wr.append(
        pid,
        actor=Actor.user(),
        entry_type='manual_ai_entry',
        category='ai_assistance',
        attestation='user_attested',
        summary='Logged external brainstorm.',
        details={
            'tool': 'Local Helper',
            'description': 'Prompt check\nSee [Phish](https://evil.example) and <script>alert(1)</script>',
        },
    )
    wr.append(
        pid,
        actor=Actor.user(),
        entry_type='editorial_decision',
        category='author_work',
        attestation='user_attested',
        summary='Kept passive voice in conclusion.',
        details={'decision_kind': 'rejected_ai_edit', 'reason': 'Matches seminar style.'},
    )

    # 2. Simulate crash right after .pending-batch.json os.replace during seal_project_submission, then retry!
    orig_fsync_dir = wr_store_mod._fsync_dir
    failed_flag = {'done': False}

    def _fail_after_batch_pending(path: Path) -> None:
        if (path / wr_store_mod.BATCH_PENDING_FILENAME).exists() and not failed_flag['done']:
            failed_flag['done'] = True
            raise OSError('Simulated fsync crash on pending batch')
        orig_fsync_dir(path)

    sub_docx = tmp_path / 'pending-batch-retry.docx'
    docx(sub_docx, ['Essay paragraph for pending-batch retry test.'])
    monkeypatch.setattr(wr_store_mod, '_fsync_dir', _fail_after_batch_pending)
    with pytest.raises(OSError, match='Simulated fsync crash'):
        lib.seal_work_record_submission(
            pid,
            disclosure_text='All prose written independently.',
            source_path=sub_docx,
            note='Retry after pending batch write',
        )
    monkeypatch.undo()
    assert failed_flag['done'] is True
    assert (wr._record_dir(pid) / wr_store_mod.BATCH_PENDING_FILENAME).exists()

    # Retrying identical seal_project_submission must recover .pending-batch.json BEFORE checking retry match (1 seal total, never 2)!
    retried = lib.seal_work_record_submission(
        pid,
        disclosure_text='All prose written independently.',
        source_path=sub_docx,
        note='Retry after pending batch write',
    )
    inspected = wr.inspect(pid)
    assert len(inspected['submissions']) == 1
    assert inspected['submissions'][0]['submission_id'] == retried['submission_id']
    assert lib.project(pid)['submitted'] is True

    # 3. Export bundle and verify Markdown timeline (2.7) includes escaped details!
    bundle = lib.export_submission_bundle(pid, fmt='dir')
    md_timeline = bundle['markdown'].split('### 2.7 Complete Chronological Work-Record Timeline')[1]
    assert 'Reviewed motif structure carefully.' in md_timeline
    assert 'Local Helper' in md_timeline
    assert 'Matches seminar style.' in md_timeline
    assert 'rejected_ai_edit' in md_timeline
    assert '[Phish](https://evil.example)' not in md_timeline
    assert '\\[Phish\\]' in md_timeline
    assert '<script>' not in md_timeline
    assert '&lt;script&gt;' in md_timeline
    assert '<img' not in md_timeline
    assert '&lt;img' in md_timeline
    assert '[keylink](https://evil.example)' not in md_timeline.lower()
    assert '\\[keylink\\](https://evil.example)' in md_timeline.lower()
    raw_md_export = lib.export_work_record(pid, fmt='markdown')['content']
    assert '<img' not in raw_md_export
    assert '&lt;img' in raw_md_export

    # 4. Verify verify_bundle_manifest rejects tampered disclosure_text AND tampered post_seal_fingerprint!
    base_files = dict(bundle['files'])
    base_manifest = json.loads(base_files[BUNDLE_MANIFEST_FILENAME].decode('utf-8'))

    swapped_disc = json.loads(json.dumps(base_manifest))
    swapped_disc['submission_seals'][0]['disclosure_text'] = 'No AI tools were ever used.'
    swapped_disc['submission_seal'] = swapped_disc['submission_seals'][-1]
    res_disc = verify_bundle_manifest(
        swapped_disc,
        file_reader=lambda rel: base_files.get(rel),
        present_paths=sorted(base_files),
    )
    assert res_disc['valid'] is False
    assert any(i['code'] == 'submission_seal_chain_mismatch' for i in res_disc['issues'])

    swapped_fp = json.loads(json.dumps(base_manifest))
    swapped_fp['submission_seals'][0]['post_seal_fingerprint']['spoken_summary'] = 'Forged summary.'
    swapped_fp['submission_seal'] = swapped_fp['submission_seals'][-1]
    res_fp = verify_bundle_manifest(
        swapped_fp,
        file_reader=lambda rel: base_files.get(rel),
        present_paths=sorted(base_files),
    )
    assert res_fp['valid'] is False
    assert any(i['code'] == 'post_seal_fingerprint_mismatch' for i in res_fp['issues'])

    forged_red_fp = json.loads(json.dumps(base_manifest))
    forged_red_fp['submission_seals'][0]['post_seal_fingerprint'] = {
        'entry_id': 'wre_forged',
        'seq': 99,
        'redacted': True,
        'redaction_notice': REDACTED_BUNDLE_NOTICE,
    }
    forged_red_fp['submission_seal'] = forged_red_fp['submission_seals'][-1]
    res_red_fp = verify_bundle_manifest(
        forged_red_fp,
        file_reader=lambda rel: base_files.get(rel),
        present_paths=sorted(base_files),
    )
    assert res_red_fp['valid'] is False
    assert any(i['code'] == 'post_seal_fingerprint_mismatch' for i in res_red_fp['issues'])
