"""Synthetic unit and HTTP integration tests for the Check & Proofread Studio shell."""
from __future__ import annotations

import base64
from io import BytesIO
import os
from pathlib import Path
import stat
import urllib.request
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from book_library import studio
from book_library.quotation_check import MAX_DOCX_BYTES, MAX_TEXT_DRAFT_BYTES
from book_library.service import Library
from book_library.web import create_app
from book_library.work_records import work_record_store
from test_service import docx


def _make_docx_draft_bytes(paragraphs: list[str], footnotes: dict[str, str] | None = None) -> bytes:
    """Create a valid synthetic .docx draft in memory with optional footnotes."""
    fn_xml_parts: list[str] = []
    body_paras: list[str] = []
    for idx, para in enumerate(paragraphs, start=1):
        escaped = para.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        note_ref = ''
        if footnotes and str(idx) in footnotes:
            note_ref = f'<w:r><w:footnoteReference w:id="{idx}"/></w:r>'
        body_paras.append(f'<w:p><w:r><w:t xml:space="preserve">{escaped}</w:t></w:r>{note_ref}</w:p>')

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{"".join(body_paras)}</w:body>'
        '</w:document>'
    )
    buf = BytesIO()
    with ZipFile(buf, 'w') as zf:
        zf.writestr(
            '[Content_Types].xml',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '</Types>',
        )
        zf.writestr('word/document.xml', doc_xml)
        if footnotes:
            for nid, note_text in footnotes.items():
                escaped = note_text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
                fn_xml_parts.append(
                    f'<w:footnote w:id="{nid}"><w:p><w:r>'
                    f'<w:t xml:space="preserve">{escaped}</w:t>'
                    '</w:r></w:p></w:footnote>'
                )
            zf.writestr(
                'word/footnotes.xml',
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                f'{"".join(fn_xml_parts)}'
                '</w:footnotes>',
            )
    return buf.getvalue()


def _build_studio_library(tmp_path: Path) -> tuple[Library, dict, Path]:
    """Build a synthetic library, an active project, and an isolated temp Downloads dir."""
    root = tmp_path / 'library'
    src = docx(
        root / 'River Study' / 'River.docx',
        [
            ('Heading1', 'Publication'),
            'The River and the Thread',
            'Jane Doe',
            'Example Press, 2024',
            ('Heading1', 'Chapter 1'),
            'Copper birds gather beside the river. A thread connects their stories.',
            ('Heading1', 'Chapter 2'),
            'Silver bells mark the morning.',
        ],
    )
    (root / '.catalog').mkdir(parents=True, exist_ok=True)
    import json

    (root / '.catalog' / 'library.json').write_text(
        json.dumps(
            {
                'books': [
                    {
                        'title': 'The River and the Thread',
                        'author': 'Jane Doe',
                        'folder': str(src.parent),
                        'files': [{'path': str(src), 'name': src.name, 'format': 'docx'}],
                    }
                ]
            }
        ),
        encoding='utf-8',
    )
    lib = Library(root)
    lib.sync(semantic=False)
    downloads_dir = tmp_path / 'downloads'
    downloads_dir.mkdir(parents=True, exist_ok=True)
    lib._downloads_dir = downloads_dir

    course = lib.create_course(term='Spring 2027', title='Studio Seminar')
    project = lib.create_project(title='Seminar Essay', course_id=course['id'])
    return lib, project, downloads_dir


def _studio_client(lib: Library) -> tuple[TestClient, dict[str, str]]:
    app = create_app(lib, enable_intake_worker=False)
    client = TestClient(app, base_url='http://127.0.0.1:18765')
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    csrf = boot.json()['csrf']
    headers = {
        'Origin': 'http://127.0.0.1:18765',
        'X-CSRF-Token': csrf,
        'Accept': 'application/json',
    }
    return client, headers


def test_latest_download_picks_newest_docx_or_md_and_skips_noise(tmp_path: Path) -> None:
    lib, project, downloads = _build_studio_library(tmp_path)

    older_md = downloads / 'draft-v1.md'
    older_md.write_text('Older draft.\n', encoding='utf-8')
    os.utime(older_md, (1_760_000_000, 1_760_000_000))

    newer_docx = downloads / 'draft-v2.docx'
    newer_docx.write_bytes(_make_docx_draft_bytes(['Newer draft paragraph.']))
    os.utime(newer_docx, (1_765_000_000, 1_765_000_000))

    # Newer non-draft files and special entries MUST be ignored
    txt_file = downloads / 'notes.txt'
    txt_file.write_text('Random text file.', encoding='utf-8')
    os.utime(txt_file, (1_770_000_000, 1_770_000_000))

    pdf_file = downloads / 'export.pdf'
    pdf_file.write_bytes(b'%PDF-1.4\n')
    os.utime(pdf_file, (1_770_000_001, 1_770_000_001))

    hidden_md = downloads / '.hidden-draft.md'
    hidden_md.write_text('Hidden draft.', encoding='utf-8')
    os.utime(hidden_md, (1_770_000_002, 1_770_000_002))

    office_lock = downloads / '~$draft-v2.docx'
    office_lock.write_bytes(b'lock')
    os.utime(office_lock, (1_770_000_003, 1_770_000_003))

    dir_as_docx = downloads / 'folder.docx'
    dir_as_docx.mkdir()
    os.utime(dir_as_docx, (1_770_000_004, 1_770_000_004))

    outside_target = tmp_path / 'outside.md'
    outside_target.write_text('Outside secret.', encoding='utf-8')
    symlink_md = downloads / 'symlink-newest.md'
    symlink_md.symlink_to(outside_target)

    client, _ = _studio_client(lib)
    res = client.get(f"/api/projects/{project['id']}/studio/latest-download")
    assert res.status_code == 200
    body = res.json()
    assert body['status'] == 'found'
    cand = body['candidate']
    assert cand['filename'] == 'draft-v2.docx'
    assert cand['draft_format'] == 'docx'
    assert cand['byte_size'] == newer_docx.stat().st_size
    assert cand['size_limit_bytes'] == MAX_DOCX_BYTES
    assert cand['oversized'] is False
    assert cand['mtime_ns'] == str(newer_docx.stat().st_mtime_ns)
    assert cand['modified_at'].endswith('Z')

    # Counter-ordered test: an even newer .md beats the .docx
    newest_md = downloads / 'draft-v3.md'
    newest_md.write_text('Newest markdown draft.\n', encoding='utf-8')
    os.utime(newest_md, (1_766_000_000, 1_766_000_000))
    res2 = client.get(f"/api/projects/{project['id']}/studio/latest-download")
    assert res2.status_code == 200
    assert res2.json()['candidate']['filename'] == 'draft-v3.md'
    assert res2.json()['candidate']['draft_format'] == 'md'
    assert res2.json()['candidate']['size_limit_bytes'] == MAX_TEXT_DRAFT_BYTES


def test_latest_download_oversized_empty_missing_and_permission_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib, project, downloads = _build_studio_library(tmp_path)
    client, _ = _studio_client(lib)

    # Empty folder
    res_empty = client.get(f"/api/projects/{project['id']}/studio/latest-download")
    assert res_empty.status_code == 200
    assert res_empty.json()['status'] == 'empty'
    assert res_empty.json()['candidate'] is None

    # Oversized newest .md is surfaced honestly instead of hiding it behind an older file
    small_old = downloads / 'older.md'
    small_old.write_text('Small older draft.\n', encoding='utf-8')
    os.utime(small_old, (1_760_000_000, 1_760_000_000))

    huge_new = downloads / 'huge-draft.md'
    huge_new.write_bytes(b'a' * (MAX_TEXT_DRAFT_BYTES + 1))
    os.utime(huge_new, (1_765_000_000, 1_765_000_000))

    res_big = client.get(f"/api/projects/{project['id']}/studio/latest-download")
    assert res_big.status_code == 200
    big_body = res_big.json()
    assert big_body['status'] == 'found'
    assert big_body['candidate']['filename'] == 'huge-draft.md'
    assert big_body['candidate']['oversized'] is True

    # Missing folder
    lib._downloads_dir = tmp_path / 'does-not-exist-downloads'
    res_missing = client.get(f"/api/projects/{project['id']}/studio/latest-download")
    assert res_missing.status_code == 200
    assert res_missing.json()['status'] == 'folder_missing'

    # Permission denied (root-safe monkeypatch; verifies macOS explanation & zero path leak)
    lib._downloads_dir = downloads

    def _deny_scandir(_path: Path):
        raise PermissionError(13, 'Operation not permitted', '/Users/private-secret-user/Downloads')

    monkeypatch.setattr(studio.os, 'scandir', _deny_scandir)
    res_denied = client.get(f"/api/projects/{project['id']}/studio/latest-download")
    assert res_denied.status_code == 200
    denied_body = res_denied.json()
    assert denied_body['status'] == 'permission_denied'
    assert denied_body['candidate'] is None
    assert 'System Settings' in denied_body['explanation']
    assert 'Files and Folders' in denied_body['explanation']
    assert 'private-secret-user' not in denied_body['message']
    assert 'private-secret-user' not in denied_body['explanation']

    # Unknown project returns 404 before touching Downloads
    res_404 = client.get('/api/projects/proj_missing/studio/latest-download')
    assert res_404.status_code == 404


def test_read_downloads_draft_security_symlink_toctou_bounded_read_and_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib, project, downloads = _build_studio_library(tmp_path)
    client, headers = _studio_client(lib)

    # 1. Symlink inside Downloads rejected via O_NOFOLLOW
    outside = tmp_path / 'secret.md'
    outside.write_text('Secret text outside Downloads.', encoding='utf-8')
    link = downloads / 'linked.md'
    link.symlink_to(outside)
    res_link = client.post(
        f"/api/projects/{project['id']}/studio/check-quotations",
        headers=headers,
        json={'fields': {'draft_source': 'downloads', 'download_filename': 'linked.md'}},
    )
    assert res_link.status_code == 400
    assert 'symlink' in res_link.json()['error'].lower()

    # 2. Traversal / non-draft / hidden filenames rejected
    for bad_name in ('../secret.md', 'sub/draft.md', '.hidden.md', '~$lock.docx', 'notes.txt'):
        res_bad = client.post(
            f"/api/projects/{project['id']}/studio/check-quotations",
            headers=headers,
            json={'fields': {'draft_source': 'downloads', 'download_filename': bad_name}},
        )
        assert res_bad.status_code == 400, bad_name

    # 3. TOCTOU detection (mtime_ns / byte_size changed after preview -> HTTP 409)
    draft_md = downloads / 'editable.md'
    draft_md.write_text('Verified: "Silver bells mark the morning." (Jane Doe, chap. 2).\n', encoding='utf-8')
    preview = client.get(f"/api/projects/{project['id']}/studio/latest-download").json()['candidate']
    assert preview['filename'] == 'editable.md'

    # Mutate file content & bump mtime
    draft_md.write_text('Updated wording after preview.\n', encoding='utf-8')
    os.utime(draft_md, (1_771_000_000, 1_771_000_000))
    res_toctou = client.post(
        f"/api/projects/{project['id']}/studio/check-quotations",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'downloads',
                'download_filename': 'editable.md',
                'expected_mtime_ns': preview['mtime_ns'],
                'expected_size': str(preview['byte_size']),
            }
        },
    )
    assert res_toctou.status_code == 409
    assert 'changed' in res_toctou.json()['error'].lower()

    # 4. Bounded read stops early when a file grows past the limit during reading
    huge = downloads / 'growing.md'
    huge.write_bytes(b'x' * (MAX_TEXT_DRAFT_BYTES + 200_000))
    bytes_read = [0]
    real_fstat = studio.os.fstat
    real_read = studio.os.read

    def _spoof_small_fstat(fd: int):
        st = real_fstat(fd)
        # Pretend st_size is small so the streaming os.read loop itself enforces the cap
        return os.stat_result(
            (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 1024, st.st_atime, st.st_mtime, st.st_ctime)
        )

    def _counting_read(fd: int, n: int) -> bytes:
        chunk = real_read(fd, n)
        bytes_read[0] += len(chunk)
        return chunk

    monkeypatch.setattr(studio.os, 'fstat', _spoof_small_fstat)
    monkeypatch.setattr(studio.os, 'read', _counting_read)
    with pytest.raises(studio.DraftSizeLimitError):
        studio.read_downloads_draft(lib, 'growing.md')
    assert bytes_read[0] < huge.stat().st_size
    monkeypatch.undo()

    # 5. Permission denied during read returns HTTP 403 without path leak
    real_open = studio.os.open

    def _deny_open(path, flags, *args, **kwargs):
        if Path(path) == downloads:
            raise PermissionError(13, 'Operation not permitted', '/Users/private-secret-user/Downloads')
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(studio.os, 'open', _deny_open)
    res_perm = client.post(
        f"/api/projects/{project['id']}/studio/check-quotations",
        headers=headers,
        json={'fields': {'draft_source': 'downloads', 'download_filename': 'editable.md'}},
    )
    assert res_perm.status_code == 403
    assert 'System Settings' in res_perm.json()['error']
    assert 'private-secret-user' not in res_perm.json()['error']


def test_studio_upload_validation_matches_quotation_rules(tmp_path: Path) -> None:
    lib, project, _ = _build_studio_library(tmp_path)
    client, headers = _studio_client(lib)
    url = f"/api/projects/{project['id']}/studio/check-quotations"

    # Unsupported extension
    res_pdf = client.post(
        url,
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'paper.pdf',
                'draft_base64': base64.b64encode(b'%PDF-1.4').decode('ascii'),
            }
        },
    )
    assert res_pdf.status_code == 400
    assert 'Unsupported file type' in res_pdf.json()['error']

    # Extension / declared format mismatch
    res_mismatch = client.post(
        url,
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'draft.md',
                'draft_format': 'docx',
                'draft_base64': base64.b64encode(b'Hello world').decode('ascii'),
            }
        },
    )
    assert res_mismatch.status_code == 400

    # Oversized .md rejected with 413 matching MAX_TEXT_DRAFT_BYTES
    oversized_md_b64 = base64.b64encode(b'a' * (MAX_TEXT_DRAFT_BYTES + 1)).decode('ascii')
    res_big_md = client.post(
        url,
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'huge.md',
                'draft_base64': oversized_md_b64,
            }
        },
    )
    assert res_big_md.status_code == 413

    # Corrupt .docx rejected cleanly with 400
    res_corrupt = client.post(
        url,
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'broken.docx',
                'draft_base64': base64.b64encode(b'not-a-zip-file').decode('ascii'),
            }
        },
    )
    assert res_corrupt.status_code == 400

    # NUL byte in .md snapshot rejected cleanly with 400
    res_nul = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'bad.md',
                'draft_base64': base64.b64encode(b'Hello\x00world').decode('ascii'),
            }
        },
    )
    assert res_nul.status_code == 400

    # Wrong Content-Type -> 415
    res_ct = client.post(url, headers={**headers, 'Content-Type': 'text/plain'}, content='hello')
    assert res_ct.status_code == 415

    # Missing CSRF -> 403
    res_csrf = client.post(
        url,
        headers={'Origin': 'http://127.0.0.1:18765'},
        json={'fields': {'draft_source': 'upload', 'draft_filename': 'a.md', 'draft_base64': 'YQ=='}},
    )
    assert res_csrf.status_code == 403


def test_studio_quotation_check_across_intake_paths_and_acknowledgments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib, project, downloads = _build_studio_library(tmp_path)
    client, headers = _studio_client(lib)

    # Guard against any outbound network calls
    def _forbid_network(*_args, **_kwargs):
        raise AssertionError('Studio must never make external network calls.')

    monkeypatch.setattr(urllib.request, 'urlopen', _forbid_network)

    # 1. Uploaded .docx with body + footnote quotations
    docx_bytes = _make_docx_draft_bytes(
        [
            'Opening quote: "Silver bells mark the morning."',
            'Wording drift: "Copper eagles gather beside the river."',
            'Missing quote: "An invented passage absent from the library."',
        ],
        footnotes={
            '1': 'Jane Doe, The River and the Thread, chap. 2.',
            '2': 'Jane Doe, The River and the Thread, chap. 1.',
            '3': 'Unknown Author, 12.',
        },
    )
    res_docx = client.post(
        f"/api/projects/{project['id']}/studio/check-quotations",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'seminar-paper.docx',
                'draft_format': 'docx',
                'draft_base64': base64.b64encode(docx_bytes).decode('ascii'),
            }
        },
    )
    assert res_docx.status_code == 200
    body_docx = res_docx.json()
    assert body_docx['ok'] is True
    report = body_docx['report']
    assert report['draft_name'] == 'seminar-paper.docx'
    assert report['total_quotations'] == 3
    assert report['open_discrepancies_count'] == 2
    assert [it['status'] for it in report['items']] == ['not_in_library', 'wording_drift', 'verified']
    fn_report = body_docx['footnote_report']
    assert fn_report['total_notes'] == 3
    assert fn_report['not_in_library_count'] == 1
    assert body_docx['footnote_acknowledgments'] == []
    assert body_docx['footnote_acknowledgments_unavailable'] is False

    # 2. Acknowledge the wording_drift discrepancy via existing endpoint & verify recording
    drift_item = next(it for it in report['items'] if it['status'] == 'wording_drift')
    ack_res = client.post(
        f"/api/projects/{project['id']}/quotation-check/acknowledge",
        headers=headers,
        json={
            'fields': {
                'quote_text': drift_item['quote_text'],
                'quote_sha256': drift_item['quote_sha256'],
                'cited_locator': drift_item['cited_locator_display'],
                'locator_sha256': drift_item['locator_sha256'],
                'issue_status': drift_item['status'],
                'reason': 'Intentional paraphrase kept for workshop discussion.',
                'draft_label': drift_item['draft_location'],
                'request_id': 'qca_studio_test_1',
            }
        },
    )
    assert ack_res.status_code == 200
    assert ack_res.json()['work_record_entry']['entry_type'] == 'quotation_check_acknowledged'

    # 3. Run quotation check via "latest draft in Downloads" matching the same quote -> acknowledged!
    dl_file = downloads / 'seminar-draft.md'
    dl_file.write_text(
        'Drift quote: "Copper eagles gather beside the river." (Jane Doe, chap. 1).\n',
        encoding='utf-8',
    )
    cand = client.get(f"/api/projects/{project['id']}/studio/latest-download").json()['candidate']
    res_dl = client.post(
        f"/api/projects/{project['id']}/studio/check-quotations",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'downloads',
                'download_filename': cand['filename'],
                'expected_mtime_ns': cand['mtime_ns'],
                'expected_size': str(cand['byte_size']),
            }
        },
    )
    assert res_dl.status_code == 200
    dl_report = res_dl.json()['report']
    assert dl_report['total_quotations'] == 1
    assert dl_report['acknowledged_count'] == 1
    assert dl_report['open_discrepancies_count'] == 0
    assert dl_report['items'][0]['acknowledged'] is True


def test_studio_save_draft_snapshot_upload_downloads_idempotency_and_verification(
    tmp_path: Path,
) -> None:
    lib, project, downloads = _build_studio_library(tmp_path)
    client, headers = _studio_client(lib)
    wr_store = work_record_store(lib)

    # 1. Save uploaded .docx draft snapshot
    docx_bytes = _make_docx_draft_bytes(
        ['First body paragraph.', 'Second body paragraph.'],
        footnotes={'1': 'Footnote one text.'},
    )
    snap_fields = {
        'draft_source': 'upload',
        'draft_filename': 'midterm-v1.docx',
        'draft_format': 'docx',
        'draft_base64': base64.b64encode(docx_bytes).decode('ascii'),
        'note': 'Before first proofreading pass',
        'request_id': 'stdsnap_upload_001',
    }
    res1 = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={'fields': snap_fields},
    )
    assert res1.status_code == 200
    body1 = res1.json()
    assert body1['ok'] is True
    assert body1['replayed'] is False
    assert body1['filename'] == 'midterm-v1.docx'
    assert body1['draft_format'] == 'docx'
    assert body1['byte_size'] == len(docx_bytes)
    assert body1['body_paragraph_count'] == 2
    assert body1['footnote_count'] == 1
    snap_id = body1['snapshot_id']
    assert snap_id.startswith('snap_')
    assert body1['entry']['entry_type'] == 'draft_snapshot'
    assert body1['entry']['category'] == 'author_work'
    assert body1['entry']['actor']['kind'] == 'user'
    assert body1['entry']['details']['note'] == 'Before first proofreading pass'
    assert len(body1['draft_snapshots']) == 1

    # Private archive file exists, is byte-identical, and is 0o600
    archived_blob = lib.state / 'work-records' / '_snapshots' / snap_id / 'draft.bin'
    assert archived_blob.is_file()
    assert archived_blob.read_bytes() == docx_bytes
    assert stat.S_IMODE(archived_blob.stat().st_mode) == 0o600

    # Baseline capture descriptor is usable by subsequent proofreading machinery
    capture = wr_store.get_draft_capture(project['id'], snap_id)
    assert capture['snapshot_id'] == snap_id
    assert capture['raw_filename'] == 'midterm-v1.docx'

    # Work record verification passes & standalone snapshot creates NO fake proofreading pass
    verification = wr_store.verify(project['id'])
    assert verification.valid is True
    inspected = wr_store.inspect(project['id'])
    assert inspected['proofreading_passes'] == []
    assert inspected['summary']['draft_snapshot_count'] == 1
    assert inspected['summary']['proofread_pass_count'] == 0

    # 2. Idempotent retry with same request_id returns committed entry without duplicating
    # Even if work record is paused before the retry!
    lib.update_project(project['id'], work_record_enabled=False)
    res_replay = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={'fields': snap_fields},
    )
    assert res_replay.status_code == 200
    assert res_replay.json()['replayed'] is True
    assert res_replay.json()['entry']['entry_id'] == body1['entry']['entry_id']

    # Conflicting payload with same request_id fails with 400
    res_conflict = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={'fields': {**snap_fields, 'note': 'Different note'}},
    )
    assert res_conflict.status_code == 400

    # Re-enable work record and save a snapshot from Downloads
    lib.update_project(project['id'], work_record_enabled=True)
    dl_md = downloads / 'paper-export.md'
    dl_md.write_text('# Essay\n\nBody paragraph in Markdown.\n', encoding='utf-8')
    cand = client.get(f"/api/projects/{project['id']}/studio/latest-download").json()['candidate']
    dl_snap_fields = {
        'draft_source': 'downloads',
        'download_filename': cand['filename'],
        'expected_mtime_ns': cand['mtime_ns'],
        'expected_size': str(cand['byte_size']),
        'request_id': 'stdsnap_dl_001',
    }
    res_dl = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={'fields': dl_snap_fields},
    )
    assert res_dl.status_code == 200
    dl_body = res_dl.json()
    assert dl_body['filename'] == 'paper-export.md'
    assert dl_body['draft_format'] == 'md'
    assert dl_body['entry']['details']['source_origin'] == 'downloads'
    # Never leaks raw local home/temp folder path into durable work-record details
    assert str(downloads) not in str(dl_body['entry']['details'])

    # Deleting the Downloads file and replaying the exact same request_id recovers idempotently
    dl_md.unlink()
    res_dl_replay = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={'fields': dl_snap_fields},
    )
    assert res_dl_replay.status_code == 200
    assert res_dl_replay.json()['replayed'] is True
    assert res_dl_replay.json()['entry']['entry_id'] == dl_body['entry']['entry_id']

    # Full work record still verifies cleanly
    assert wr_store.verify(project['id']).valid is True


def test_studio_snapshot_refuses_paused_archived_and_tampered(tmp_path: Path) -> None:
    lib, project, _ = _build_studio_library(tmp_path)
    client, headers = _studio_client(lib)
    md_b64 = base64.b64encode(b'Draft paragraph.\n').decode('ascii')

    # Paused work record -> 400 and no snapshot archived
    lib.update_project(project['id'], work_record_enabled=False)
    res_paused = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'paused.md',
                'draft_base64': md_b64,
            }
        },
    )
    assert res_paused.status_code == 400
    snap_dir = lib.state / 'work-records' / '_snapshots'
    if snap_dir.exists():
        assert not [p for p in snap_dir.iterdir() if p.name.startswith('snap_')]

    # Archived project -> 400
    lib.update_project(project['id'], work_record_enabled=True)
    lib.archive_project(project['id'])
    res_archived = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'archived.md',
                'draft_base64': md_b64,
            }
        },
    )
    assert res_archived.status_code == 400
    lib.unarchive_project(project['id'])

    # Tampered work record -> 409
    first = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'first.md',
                'draft_base64': md_b64,
            }
        },
    )
    assert first.status_code == 200
    log_path = lib.state / 'work-records' / project['id'] / 'entries.jsonl'
    log_path.write_text(log_path.read_text(encoding='utf-8').replace('first.md', 'tampered.md'), encoding='utf-8')

    res_tampered = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'second.md',
                'draft_base64': base64.b64encode(b'Another draft.\n').decode('ascii'),
            }
        },
    )
    assert res_tampered.status_code == 409

    # Studio GET honestly reports tampered state (work_record_valid == False)
    page_res = client.get(f"/api/ui/projects/{project['id']}/studio")
    assert page_res.status_code == 200
    page_data = page_res.json()['data']
    assert page_data['work_record_valid'] is False
    assert page_data['work_record_error']


def test_studio_page_lists_earlier_byo_agent_proofreading_passes_and_reconciliations(
    tmp_path: Path,
) -> None:
    lib, project, _ = _build_studio_library(tmp_path)
    client, headers = _studio_client(lib)

    before_path = tmp_path / 'byo-draft-v1.md'
    before_path.write_text('Teh river flows beside cedar banks.\n', encoding='utf-8')
    after_path = tmp_path / 'byo-draft-v2.md'
    after_path.write_text('The river flows beside cedar banks.\n', encoding='utf-8')

    recorded = lib.record_proofread_pass(
        project['id'],
        agent_name='codex-proofreader',
        draft_path=before_path,
        edits_payload={
            'edits': [
                {'edit_id': 'edit_001', 'category': 'spelling', 'before': 'Teh', 'after': 'The'},
            ],
            'comments': [
                {'comment_id': 'comment_001', 'topic': 'clarity', 'comment': 'Consider a short transition.'},
            ],
        },
        producer='agent_cli',
    )
    lib.reconcile_proofread_pass(
        project['id'],
        draft_path=after_path,
        pass_id=recorded['pass_id'],
        agent_name='codex-proofreader',
        producer='agent_cli',
    )
    lib.confirm_proofread_decisions(
        project['id'],
        pass_id=recorded['pass_id'],
        decisions={'edit_001': 'adopted'},
        note='Confirmed spelling fix.',
    )

    # Also save a standalone Studio snapshot
    snap_res = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'studio-standalone.md',
                'draft_base64': base64.b64encode(b'Standalone snapshot text.\n').decode('ascii'),
            }
        },
    )
    assert snap_res.status_code == 200

    # Fetch Studio UI page
    page_res = client.get(f"/api/ui/projects/{project['id']}/studio")
    assert page_res.status_code == 200
    payload = page_res.json()
    assert payload['page'] == 'studio'
    data = payload['data']
    assert data['project']['id'] == project['id']
    assert data['work_record_enabled'] is True
    assert data['work_record_valid'] is True
    assert data['upload_limits'] == {
        'docx_bytes': MAX_DOCX_BYTES,
        'text_bytes': MAX_TEXT_DRAFT_BYTES,
    }

    # Proofreading passes list includes the BYO-agent pass + reconciliations (NOT the standalone snapshot)
    passes = data['proofreading_passes']
    assert len(passes) == 1
    p = passes[0]
    assert p['pass_id'] == recorded['pass_id']
    assert p['agent_name'] == 'codex-proofreader'
    assert p['actor']['kind'] == 'agent'
    assert len(p['edits']) == 1
    assert p['edits'][0]['confirmed'] is True
    assert len(p['reconciliations']) == 2
    assert p['latest_reconciliation']['decision_kind'] == 'proofread_confirmation'

    # Draft snapshots list includes BOTH the standalone Studio snapshot AND the pass-linked snapshot (newest first)
    snaps = data['draft_snapshots']
    assert len(snaps) == 2
    assert snaps[0]['filename'] == 'studio-standalone.md'
    assert snaps[0]['pass_id'] == ''
    assert snaps[0]['managed_snapshot_archive'] is True
    assert snaps[1]['filename'] == 'byo-draft-v1.md'
    assert snaps[1]['pass_id'] == recorded['pass_id']
    assert snaps[1]['managed_snapshot_archive'] is True

    # Unknown project returns 404
    assert client.get('/api/ui/projects/proj_unknown/studio').status_code == 404


def test_studio_snapshot_redacted_filename_does_not_leak_in_exports(tmp_path: Path) -> None:
    lib, project, _ = _build_studio_library(tmp_path)
    client, headers = _studio_client(lib)
    wr_store = work_record_store(lib)

    secret_name = 'confidential-client-memo.md'
    res = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': secret_name,
                'draft_base64': base64.b64encode(b'Private seminar draft.\n').decode('ascii'),
                'request_id': 'stdsnap_redact_1',
            }
        },
    )
    assert res.status_code == 200
    entry = res.json()['entry']
    assert secret_name not in entry['summary']

    lib.redact_work_record_entry(
        project['id'],
        entry_id=entry['entry_id'],
        field='details.filename',
        start=0,
        end=len(secret_name),
        reason='Hide private draft filename from exported record.',
    )

    # Also verify legacy/historical summary template containing a filename is projected on redaction
    legacy_name = 'legacy-secret-title.md'
    legacy_entry = wr_store.append(
        project['id'],
        actor=studio.Actor.user(),
        entry_type='draft_snapshot',
        category='author_work',
        attestation='system_recorded',
        producer='reading_room_ui',
        summary=f'Saved .md draft snapshot “{legacy_name}” (120 bytes) in Check & Proofread Studio.',
        details={
            'draft_format': 'md',
            'filename': legacy_name,
            'byte_size': 120,
        },
    )
    lib.redact_work_record_entry(
        project['id'],
        entry_id=legacy_entry.entry_id,
        field='details.filename',
        start=0,
        end=len(legacy_name),
        reason='Hide legacy filename from exported summary and details.',
    )

    exported_md = wr_store.export_markdown(project['id'])
    exported_html = wr_store.export_html(project['id'])
    assert secret_name not in exported_md
    assert secret_name not in exported_html
    assert legacy_name not in exported_md
    assert legacy_name not in exported_html


def test_studio_passes_carry_recorded_producer_for_cli_vs_ui(tmp_path: Path) -> None:
    lib, project, _ = _build_studio_library(tmp_path)
    client, _ = _studio_client(lib)

    draft_path = tmp_path / 'producer-check.md'
    draft_path.write_text('Teh quiet harbor awaits morning.\n', encoding='utf-8')
    edits = {'edits': [{'edit_id': 'edit_001', 'category': 'spelling', 'before': 'Teh', 'after': 'The'}]}

    ui_pass = lib.record_proofread_pass(
        project['id'],
        agent_name='local-helper',
        draft_path=draft_path,
        edits_payload=edits,
        producer='reading_room_ui',
    )
    cli_pass = lib.record_proofread_pass(
        project['id'],
        agent_name='codex-proofreader',
        draft_path=draft_path,
        edits_payload=edits,
        producer='reading_room_cli',
    )

    page_res = client.get(f"/api/ui/projects/{project['id']}/studio")
    assert page_res.status_code == 200
    passes = {item['pass_id']: item for item in page_res.json()['data']['proofreading_passes']}
    assert passes[ui_pass['pass_id']]['producer'] == 'reading_room_ui'
    assert passes[cli_pass['pass_id']]['producer'] == 'reading_room_cli'


def test_studio_downloads_snapshot_replay_binds_expected_mtime_ns(tmp_path: Path) -> None:
    lib, project, downloads = _build_studio_library(tmp_path)
    client, headers = _studio_client(lib)

    dl_md = downloads / 'revision.md'
    dl_md.write_text('Revision AAA text!\n', encoding='utf-8')
    os.utime(dl_md, (1_765_000_000, 1_765_000_000))
    cand1 = client.get(f"/api/projects/{project['id']}/studio/latest-download").json()['candidate']

    first_fields = {
        'draft_source': 'downloads',
        'download_filename': cand1['filename'],
        'expected_mtime_ns': cand1['mtime_ns'],
        'expected_size': str(cand1['byte_size']),
        'request_id': 'stdsnap_mtime_bind_1',
    }
    res1 = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={'fields': first_fields},
    )
    assert res1.status_code == 200
    assert res1.json()['entry']['details']['source_mtime_ns'] == cand1['mtime_ns']

    # Overwrite with a same-size newer revision, preview it, then remove it (deferred error path)
    dl_md.write_text('Revision BBB text!\n', encoding='utf-8')
    os.utime(dl_md, (1_766_000_000, 1_766_000_000))
    cand2 = client.get(f"/api/projects/{project['id']}/studio/latest-download").json()['candidate']
    assert cand2['byte_size'] == cand1['byte_size']
    assert cand2['mtime_ns'] != cand1['mtime_ns']
    dl_md.unlink()

    # Reusing request_id with newer preview's expected_mtime_ns MUST fail as conflict (400)
    res_conflict = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={
            'fields': {
                **first_fields,
                'expected_mtime_ns': cand2['mtime_ns'],
                'expected_size': str(cand2['byte_size']),
            }
        },
    )
    assert res_conflict.status_code == 400
    assert 'different draft snapshot' in res_conflict.json()['error']

    # Retrying with original preview's expected_mtime_ns still replays cleanly
    res_replay = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={'fields': first_fields},
    )
    assert res_replay.status_code == 200
    assert res_replay.json()['replayed'] is True
    assert res_replay.json()['entry']['entry_id'] == res1.json()['entry']['entry_id']


def test_studio_downloads_preserves_leading_whitespace_basename(tmp_path: Path) -> None:
    lib, project, downloads = _build_studio_library(tmp_path)
    client, headers = _studio_client(lib)

    spaced_name = ' paper.md'
    spaced_file = downloads / spaced_name
    spaced_file.write_text(
        'Verified quote: "Silver bells mark the morning." (Jane Doe, chap. 2).\n',
        encoding='utf-8',
    )

    res_latest = client.get(f"/api/projects/{project['id']}/studio/latest-download")
    assert res_latest.status_code == 200
    cand = res_latest.json()['candidate']
    assert cand['filename'] == spaced_name

    res_check = client.post(
        f"/api/projects/{project['id']}/studio/check-quotations",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'downloads',
                'download_filename': cand['filename'],
                'expected_mtime_ns': cand['mtime_ns'],
                'expected_size': str(cand['byte_size']),
            }
        },
    )
    assert res_check.status_code == 200
    assert res_check.json()['report']['draft_name'] == spaced_name
    assert res_check.json()['report']['total_quotations'] == 1

    res_snap = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'downloads',
                'download_filename': cand['filename'],
                'expected_mtime_ns': cand['mtime_ns'],
                'expected_size': str(cand['byte_size']),
                'request_id': 'stdsnap_spaced_1',
            }
        },
    )
    assert res_snap.status_code == 200
    assert res_snap.json()['filename'] == spaced_name
    assert res_snap.json()['entry']['details']['filename'] == spaced_name


def test_studio_downloads_surfaces_entry_stat_fstat_and_read_oserrors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno as _errno

    lib, project, downloads = _build_studio_library(tmp_path)
    client, headers = _studio_client(lib)

    draft = downloads / 'draft.md'
    draft.write_text('Ordinary draft paragraph.\n', encoding='utf-8')
    os.utime(draft, (1_760_000_000, 1_760_000_000))

    class _FakeDirEntry:
        def __init__(self, name: str, err: OSError | None, st_res: os.stat_result | None = None) -> None:
            self.name = name
            self._err = err
            self._st = st_res

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            assert follow_symlinks is False
            if self._err is not None:
                raise self._err
            assert self._st is not None
            return self._st

    class _FakeScanCtx:
        def __init__(self, items: list[_FakeDirEntry]) -> None:
            self._items = items

        def __enter__(self):
            return iter(self._items)

        def __exit__(self, *_exc):
            return False

    # 1. entry.stat() raising PermissionError surfaces permission_denied (never empty/older draft)
    monkeypatch.setattr(
        studio.os,
        'scandir',
        lambda _p: _FakeScanCtx([_FakeDirEntry('draft.md', PermissionError(_errno.EACCES, 'Permission denied'))]),
    )
    res_stat_perm = client.get(f"/api/projects/{project['id']}/studio/latest-download")
    assert res_stat_perm.status_code == 200
    assert res_stat_perm.json()['status'] == 'permission_denied'

    # 2. entry.stat() raising EIO surfaces unreadable
    monkeypatch.setattr(
        studio.os,
        'scandir',
        lambda _p: _FakeScanCtx([_FakeDirEntry('draft.md', OSError(_errno.EIO, 'Input/output error'))]),
    )
    res_stat_eio = client.get(f"/api/projects/{project['id']}/studio/latest-download")
    assert res_stat_eio.status_code == 200
    assert res_stat_eio.json()['status'] == 'unreadable'

    # 3. entry.stat() raising FileNotFoundError (ENOENT) skips vanished file and still finds valid draft
    valid_stat = draft.stat()
    monkeypatch.setattr(
        studio.os,
        'scandir',
        lambda _p: _FakeScanCtx(
            [
                _FakeDirEntry('vanished.md', FileNotFoundError(_errno.ENOENT, 'No such file')),
                _FakeDirEntry('draft.md', None, valid_stat),
            ]
        ),
    )
    res_stat_enoent = client.get(f"/api/projects/{project['id']}/studio/latest-download")
    assert res_stat_enoent.status_code == 200
    assert res_stat_enoent.json()['status'] == 'found'
    assert res_stat_enoent.json()['candidate']['filename'] == 'draft.md'
    monkeypatch.undo()

    # 4. os.fstat() EIO during read_downloads_draft maps to HTTP 400 (never HTTP 500)
    draft_ino = draft.stat().st_ino
    real_fstat = studio.os.fstat
    real_read = studio.os.read

    def _fail_fstat(fd: int):
        st = real_fstat(fd)
        if st.st_ino == draft_ino:
            raise OSError(_errno.EIO, 'Input/output error')
        return st

    monkeypatch.setattr(studio.os, 'fstat', _fail_fstat)
    res_fstat = client.post(
        f"/api/projects/{project['id']}/studio/check-quotations",
        headers=headers,
        json={'fields': {'draft_source': 'downloads', 'download_filename': 'draft.md'}},
    )
    assert res_fstat.status_code == 400
    assert 'Input/output error' in res_fstat.json()['error']
    monkeypatch.undo()

    # 5. os.read() PermissionError maps to HTTP 403 and EIO maps to HTTP 400
    def _fail_read_perm(fd: int, n: int) -> bytes:
        if real_fstat(fd).st_ino == draft_ino:
            raise PermissionError(_errno.EACCES, 'Operation not permitted')
        return real_read(fd, n)

    monkeypatch.setattr(studio.os, 'read', _fail_read_perm)
    res_read_perm = client.post(
        f"/api/projects/{project['id']}/studio/check-quotations",
        headers=headers,
        json={'fields': {'draft_source': 'downloads', 'download_filename': 'draft.md'}},
    )
    assert res_read_perm.status_code == 403
    assert 'System Settings' in res_read_perm.json()['error']
    monkeypatch.undo()

    def _fail_read_eio(fd: int, n: int) -> bytes:
        if real_fstat(fd).st_ino == draft_ino:
            raise OSError(_errno.EIO, 'Input/output error')
        return real_read(fd, n)

    monkeypatch.setattr(studio.os, 'read', _fail_read_eio)
    res_read_eio = client.post(
        f"/api/projects/{project['id']}/studio/check-quotations",
        headers=headers,
        json={'fields': {'draft_source': 'downloads', 'download_filename': 'draft.md'}},
    )
    assert res_read_eio.status_code == 400
    assert 'Input/output error' in res_read_eio.json()['error']


def test_studio_external_draft_snapshot_preserves_none_scope_and_extracts_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from book_library.work_record import store as wr_store_mod

    lib, project, downloads = _build_studio_library(tmp_path)
    client, headers = _studio_client(lib)
    wr_store = work_record_store(lib)

    # 1. External/manual draft_snapshot without byte/paragraph/footnote metrics preserves None
    wr_store.append(
        project['id'],
        actor=studio.Actor.user(),
        entry_type='draft_snapshot',
        category='author_work',
        attestation='user_attested',
        producer='external_tool',
        summary='Saved external seminar draft milestone in Word.',
        details={},
    )
    page_data = client.get(f"/api/ui/projects/{project['id']}/studio").json()['data']
    assert len(page_data['draft_snapshots']) == 1
    ext_snap = page_data['draft_snapshots'][0]
    assert ext_snap['managed_snapshot_archive'] is False
    assert ext_snap['filename'] == ''
    assert ext_snap['summary'] == 'Saved external seminar draft milestone in Word.'
    assert ext_snap['byte_size'] is None
    assert ext_snap['body_paragraph_count'] is None
    assert ext_snap['footnote_count'] is None
    assert ext_snap['char_count'] is None

    # 2. save_studio_draft_snapshot extracts draft text ONCE outside the writer lock
    real_extract = studio.extract_draft_text
    calls = [0]

    def _counting_extract(raw_bytes: bytes, draft_format: str):
        calls[0] += 1
        return real_extract(raw_bytes, draft_format)

    monkeypatch.setattr(studio, 'extract_draft_text', _counting_extract)
    monkeypatch.setattr(wr_store_mod, 'extract_draft_text', _counting_extract)

    res_up = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'upload',
                'draft_filename': 'single-parse.md',
                'draft_base64': base64.b64encode(b'Single extraction test.\n').decode('ascii'),
                'request_id': 'stdsnap_once_upload',
            }
        },
    )
    assert res_up.status_code == 200
    assert calls[0] == 1

    dl_file = downloads / 'single-parse-dl.md'
    dl_file.write_text('Downloads single extraction test.\n', encoding='utf-8')
    cand = client.get(f"/api/projects/{project['id']}/studio/latest-download").json()['candidate']
    calls[0] = 0
    res_dl = client.post(
        f"/api/projects/{project['id']}/studio/snapshot",
        headers=headers,
        json={
            'fields': {
                'draft_source': 'downloads',
                'download_filename': cand['filename'],
                'expected_mtime_ns': cand['mtime_ns'],
                'expected_size': str(cand['byte_size']),
                'request_id': 'stdsnap_once_dl',
            }
        },
    )
    assert res_dl.status_code == 200
    assert calls[0] == 1
