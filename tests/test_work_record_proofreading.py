"""Tests for local snapshot diff proofreading, policy gates, reconciliation, and web/CLI parity."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import stat
import sys
from xml.sax.saxutils import escape
import zipfile

from fastapi.testclient import TestClient
import pytest

from book_library import work_records
from book_library.agent_checkpoint import PolicyRefusalError
from book_library.cli import main as cli_main, parser as cli_parser, run as cli_run
from book_library.service import Library
from book_library.web import create_app
from book_library.work_record import (
    LOG_FILENAME,
    SNAPSHOTS_DIRNAME,
    WorkRecordIntegrityError,
    extract_draft_text,
    parse_proofread_payload_json,
    read_draft_source_file,
    reconcile_proofread_edits,
    validate_proofread_payload,
)
from book_library.work_record.models import MAX_JSON_DEPTH
from book_library.work_records import WORK_RECORDS_DIRNAME


W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
ORIGIN = 'http://127.0.0.1:18765'


def _run_cli(root: Path, *argv: str):
    return cli_run(cli_parser().parse_args(['--root', str(root), *argv, '--json']))


def _cli_main(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], root: Path, *argv: str):
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), *argv])
    code = cli_main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _csrf_headers(client: TestClient) -> dict[str, str]:
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    token = boot.json()['csrf']
    return {
        'Origin': ORIGIN,
        'X-CSRF-Token': token,
        'Content-Type': 'application/json',
    }


def _make_docx(
    path: Path,
    paragraphs: list[str],
    *,
    footnotes: list[str] | None = None,
    endnotes: list[str] | None = None,
    table_rows: list[list[str]] | None = None,
    doctype: str = '',
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body_parts = [
        f'<w:p><w:r><w:t xml:space="preserve">{escape(p)}</w:t></w:r></w:p>'
        for p in paragraphs
    ]
    if table_rows:
        rows_xml = ''.join(
            '<w:tr>'
            + ''.join(
                f'<w:tc><w:p><w:r><w:t xml:space="preserve">{escape(cell)}</w:t></w:r></w:p></w:tc>'
                for cell in row
            )
            + '</w:tr>'
            for row in table_rows
        )
        body_parts.append(f'<w:tbl>{rows_xml}</w:tbl>')

    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr(
            '[Content_Types].xml',
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '</Types>',
        )
        zf.writestr(
            'word/document.xml',
            f'<?xml version="1.0" encoding="UTF-8"?>{doctype}'
            f'<w:document xmlns:w="{W_NS}"><w:body>{"".join(body_parts)}</w:body></w:document>',
        )
        if footnotes:
            notes = ''.join(
                f'<w:footnote w:id="{idx + 1}"><w:p><w:r><w:t xml:space="preserve">{escape(note)}</w:t></w:r></w:p></w:footnote>'
                for idx, note in enumerate(footnotes)
            )
            zf.writestr(
                'word/footnotes.xml',
                f'<?xml version="1.0" encoding="UTF-8"?><w:footnotes xmlns:w="{W_NS}">{notes}</w:footnotes>',
            )
        if endnotes:
            notes = ''.join(
                f'<w:endnote w:id="{idx + 1}"><w:p><w:r><w:t xml:space="preserve">{escape(note)}</w:t></w:r></w:p></w:endnote>'
                for idx, note in enumerate(endnotes)
            )
            zf.writestr(
                'word/endnotes.xml',
                f'<?xml version="1.0" encoding="UTF-8"?><w:endnotes xmlns:w="{W_NS}">{notes}</w:endnotes>',
            )
    return path


def _setup_course_project(
    root: Path,
    *,
    course_restrictions: dict[str, bool] | None = None,
    project_restrictions: dict[str, bool] | None = None,
) -> tuple[Library, dict, dict]:
    root.mkdir(parents=True, exist_ok=True)
    lib = Library(root)
    course = lib.create_course(
        term='Spring 2027',
        title='Moral Theology Seminar',
        ai_policy='Course policy statement.',
        ai_policy_restrictions=course_restrictions,
    )
    project = lib.create_project(
        title='Midterm Essay',
        course_id=course['id'],
        ai_policy_restrictions=project_restrictions,
    )
    return lib, course, project


def test_proofreading_policy_gate_runs_before_file_reads_and_blocks_agent_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'library'
    lib, _, project = _setup_course_project(
        root,
        course_restrictions={'forbid_proofreading': True},
    )
    project_id = project['id']
    missing_draft = tmp_path / 'does_not_exist.docx'
    missing_edits = tmp_path / 'missing_edits.json'

    # 1. Policy gate refuses BEFORE opening/statting --draft or --edits-file.
    code, _, err = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'record-proofread',
        '--project',
        project_id,
        '--agent-name',
        'codex-proofreader',
        '--draft',
        str(missing_draft),
        '--edits-file',
        str(missing_edits),
        '--json',
    )
    assert code == 1
    payload = json.loads(err)
    assert payload['code'] == 'policy_refused'
    assert payload['policy_refusal']['rule'] == 'forbid_proofreading'

    # Checkpoint refusal was appended cleanly, with zero draft_snapshot or ai_revision entries.
    inspected = lib.project_work_record(project_id)
    assert any(e['entry_type'] == 'agent_policy_refusal' for e in inspected['entries'])
    assert not any(e['entry_type'] in ('draft_snapshot', 'ai_revision') for e in inspected['entries'])

    # 2. Agent call CANNOT record an author override or confirm-proofread on Seth's behalf.
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'codex-proofreader')
    code_ov, _, err_ov = _cli_main(
        monkeypatch,
        capsys,
        root,
        'project',
        'override-add',
        project_id,
        '--rule',
        'forbid_proofreading',
        '--reason',
        'Agent self-approval attempt',
        '--json',
    )
    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)
    assert code_ov == 1
    assert json.loads(err_ov)['policy_refusal']['rule'] == 'author_only_governance'

    code_conf, _, err_conf = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'confirm-proofread',
        '--project',
        project_id,
        '--agent-name',
        'codex-proofreader',
        '--pass',
        'prp_001',
        '--decisions',
        '{"ed_01":"adopted"}',
        '--json',
    )
    assert code_conf == 1
    assert json.loads(err_conf)['policy_refusal']['rule'] == 'author_only_governance'

    # 3. Direct service call with forbid_proofreading also raises typed PolicyRefusalError before reading draft.
    with pytest.raises(PolicyRefusalError) as exc_info:
        lib.record_proofread_pass(
            project_id,
            agent_name='codex-proofreader',
            draft_path=missing_draft,
            edits_payload={'edits': [], 'comments': []},
        )
    assert exc_info.value.to_error_payload()['policy_refusal']['rule'] == 'forbid_proofreading'

    # 4. Author records explicit override with reason -> unblocks record-proofread!
    override = _run_cli(
        root,
        'project',
        'override-add',
        project_id,
        '--rule',
        'forbid_proofreading',
        '--reason',
        'Instructor approved local Turabian copyedit check.',
    )
    override_id = override['override']['id']

    draft = tmp_path / 'drafts' / 'essay.md'
    draft.parent.mkdir(parents=True, exist_ok=True)
    draft.write_text('The argumnt rests on Augustine.\n', encoding='utf-8')
    edits_arg = json.dumps(
        {
            'edits': [
                {'category': 'spelling', 'before': 'argumnt', 'after': 'argument'},
            ],
            'comments': [
                {'comment': 'Clarify the transition in paragraph two.', 'topic': 'organization'},
            ],
        }
    )
    recorded = _run_cli(
        root,
        'work-record',
        'record-proofread',
        '--project',
        project_id,
        '--agent-name',
        'codex-proofreader',
        '--draft',
        str(draft),
        '--edits',
        edits_arg,
    )
    assert recorded['pass_id'].startswith('prpass_')
    assert recorded['snapshot']['draft_format'] == 'md'
    assert recorded['edit_count'] == 1
    assert recorded['comment_count'] == 1

    # 5. Revoking the override restores the forbid_proofreading refusal.
    _run_cli(
        root,
        'project',
        'override-revoke',
        project_id,
        '--override-id',
        override_id,
        '--reason',
        'Proofreading pass finished.',
    )
    code_after, _, err_after = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'record-proofread',
        '--project',
        project_id,
        '--agent-name',
        'codex-proofreader',
        '--draft',
        str(draft),
        '--edits',
        edits_arg,
        '--json',
    )
    assert code_after == 1
    assert json.loads(err_after)['policy_refusal']['rule'] == 'forbid_proofreading'

    # 6. Course forbid_all_ai blocks both record-proofread AND reconcile-proofread in agent mode.
    root2 = tmp_path / 'library_all_ai'
    _, _, proj2 = _setup_course_project(root2, course_restrictions={'forbid_all_ai': True})
    code_rec, _, err_rec = _cli_main(
        monkeypatch,
        capsys,
        root2,
        'work-record',
        'reconcile-proofread',
        '--project',
        proj2['id'],
        '--agent-name',
        'codex-proofreader',
        '--draft',
        str(missing_draft),
        '--json',
    )
    assert code_rec == 1
    assert json.loads(err_rec)['policy_refusal']['rule'] == 'forbid_all_ai'


def test_docx_md_txt_snapshot_archival_permissions_and_tamper_verification(tmp_path: Path) -> None:
    root = tmp_path / 'library'
    lib, _, project = _setup_course_project(root)
    project_id = project['id']

    docx_path = _make_docx(
        tmp_path / 'drafts' / 'seminar.docx',
        ['First paragraph with teh typo.', 'Second paragraph cites Watson, 1999'],
        table_rows=[['Column A', 'Column B']],
        footnotes=['See primary edition, p. 14.'],
        endnotes=['Compare archival variant in appendix.'],
    )
    expected_bytes = docx_path.read_bytes()
    expected_sha = hashlib.sha256(expected_bytes).hexdigest()

    recorded = lib.record_proofread_pass(
        project_id,
        agent_name='claude-proofreader',
        draft_path=docx_path,
        edits_payload={
            'edits': [
                {'category': 'spelling', 'before': 'teh', 'after': 'the', 'anchor': 'Paragraph 1'},
                {
                    'category': 'turabian',
                    'before': 'Watson, 1999',
                    'after': 'Watson 1999.',
                    'anchor': 'Paragraph 2',
                },
            ],
            'comments': [
                {'comment': 'Expand footnote context on primary edition.', 'anchor': 'Footnote 1'},
            ],
        },
    )
    snapshot = recorded['snapshot']
    assert snapshot['draft_format'] == 'docx'
    assert snapshot['content_sha256'] == expected_sha
    assert snapshot['byte_size'] == len(expected_bytes)
    assert snapshot['body_paragraph_count'] == 3  # 2 paragraphs + 1 table row
    assert snapshot['footnote_count'] == 2  # 1 footnote + 1 endnote

    # Byte-identical archive stored at 0o600 under .library/work-records/_snapshots/
    archived_file = lib.state / WORK_RECORDS_DIRNAME / SNAPSHOTS_DIRNAME / snapshot['snapshot_id'] / snapshot['archive_filename']
    assert archived_file.parent.parent.name == SNAPSHOTS_DIRNAME
    assert archived_file.read_bytes() == expected_bytes
    assert stat.S_IMODE(archived_file.stat().st_mode) == 0o600

    # Clean pass in .txt also succeeds without edits or comments.
    txt_path = tmp_path / 'drafts' / 'notes.txt'
    txt_path.write_text('Clean sentence with proper punctuation.\n', encoding='utf-8')
    clean = lib.record_proofread_pass(
        project_id,
        agent_name='codex-proofreader',
        draft_path=txt_path,
        edits_payload={'edits': [], 'comments': []},
    )
    assert clean['edit_count'] == 0
    assert clean['comment_count'] == 0
    inspected_after_clean = lib.project_work_record(project_id)
    clean_pass_summary = next(p for p in inspected_after_clean['proofreading_passes'] if p['pass_id'] == clean['pass_id'])
    assert clean_pass_summary['clean_pass'] is True
    assert clean_pass_summary['edits'] == []
    assert clean_pass_summary['comments'] == []

    # Verification passes while intact.
    verified = lib.verify_work_record(project_id)
    assert verified['valid'] is True

    # Tampering archived snapshot size/bytes breaks WorkRecordStore.verify().
    archived_file.write_bytes(b'corrupted bytes')
    tampered_size = lib.verify_work_record(project_id)
    assert tampered_size['valid'] is False
    assert any(issue['code'] == 'snapshot_size_mismatch' for issue in tampered_size['issues'])

    # Equal-length corruption triggers snapshot_hash_mismatch specifically.
    archived_file.write_bytes(b'X' * len(expected_bytes))
    tampered = lib.verify_work_record(project_id)
    assert tampered['valid'] is False
    assert any(issue['code'] == 'snapshot_hash_mismatch' for issue in tampered['issues'])
    with pytest.raises(WorkRecordIntegrityError):
        lib.record_proofread_pass(
            project_id,
            agent_name='claude-proofreader',
            draft_path=txt_path,
            edits_payload={'edits': [], 'comments': []},
        )

    # Restore exact snapshot bytes so delete_record can cleanly verify archive retention.
    archived_file.write_bytes(expected_bytes)
    os.chmod(archived_file, 0o600)
    assert lib.verify_work_record(project_id)['valid'] is True

    # Deleting the work record removes only that project's chain files while keeping _snapshots/.
    lib.delete_work_record(
        project_id,
        confirm=True,
        confirm_project_id=project_id,
        acknowledge_retention_risk=True,
    )
    assert archived_file.exists()


def test_draft_security_guards_and_strict_json_validation(tmp_path: Path) -> None:
    # Symlink rejection
    target = tmp_path / 'real.md'
    target.write_text('Hello world.', encoding='utf-8')
    link = tmp_path / 'link.md'
    link.symlink_to(target)
    with pytest.raises(ValueError, match='symlink'):
        read_draft_source_file(link)

    # Parent symlink rejection
    real_dir = tmp_path / 'real_dir'
    real_dir.mkdir()
    (real_dir / 'inside.txt').write_text('Hello', encoding='utf-8')
    sym_dir = tmp_path / 'sym_dir'
    sym_dir.symlink_to(real_dir)
    with pytest.raises(ValueError, match='symbolic link|symlink'):
        read_draft_source_file(sym_dir / 'inside.txt')

    # Path traversal '..' rejection
    with pytest.raises(ValueError, match='\\.\\.'):
        read_draft_source_file(tmp_path / 'real_dir' / '..' / 'real.md')

    # Non-regular file (directory / FIFO) rejection
    dir_as_draft = tmp_path / 'fake.txt'
    dir_as_draft.mkdir()
    with pytest.raises(ValueError, match='regular file'):
        read_draft_source_file(dir_as_draft)

    if hasattr(os, 'mkfifo'):
        fifo_path = tmp_path / 'pipe.md'
        os.mkfifo(fifo_path)
        with pytest.raises(ValueError, match='regular file'):
            read_draft_source_file(fifo_path)

    # Unsupported extension rejection
    bad_ext = tmp_path / 'draft.pdf'
    bad_ext.write_bytes(b'%PDF-1.4')
    with pytest.raises(ValueError, match='\\.docx, \\.md, or \\.txt'):
        read_draft_source_file(bad_ext)

    # XXE rejection inside .docx XML
    xxe_docx = _make_docx(
        tmp_path / 'xxe.docx',
        ['Body text'],
        doctype='<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>',
    )
    with pytest.raises(ValueError, match='doctype|entity'):
        extract_draft_text(xxe_docx.read_bytes(), 'docx')

    # Deep JSON rejection (> MAX_JSON_DEPTH) iteratively without RecursionError
    deep = '{"edits":[]}'
    for _ in range(MAX_JSON_DEPTH + 4):
        deep = '{"a":' + deep + '}'
    with pytest.raises(ValueError, match='depth'):
        parse_proofread_payload_json(deep)

    # Non-finite constants, duplicate keys, and lone surrogates rejected
    with pytest.raises(ValueError, match='NaN|Infinity|JSON'):
        parse_proofread_payload_json('{"edits":[{"category":"spelling","before":"a","after":NaN}]}')
    with pytest.raises(ValueError, match='Duplicate'):
        parse_proofread_payload_json('{"edits":[],"edits":[]}')
    with pytest.raises(ValueError, match='surrogate'):
        parse_proofread_payload_json('{"edits":[{"category":"spelling","before":"\\ud800","after":"a"}]}')

    # Mechanics edits must not allow invalid/substantive categories, and whitespace is significant
    with pytest.raises(ValueError, match='category'):
        validate_proofread_payload(
            {'edits': [{'category': 'substantive', 'before': 'a', 'after': 'b'}], 'comments': []}
        )
    validated = validate_proofread_payload(
        {
            'edits': [
                {'category': 'punctuation', 'before': 'word , ', 'after': 'word, '},
            ],
            'comments': ['Tighten thesis statement.'],
        }
    )
    assert validated['edits'][0]['before'] == 'word , '
    assert validated['edits'][0]['after'] == 'word, '
    assert validated['comments'][0]['comment'] == 'Tighten thesis statement.'


def test_reconciliation_classifications_and_adr_0015_provisionality(tmp_path: Path) -> None:
    snapshot_text = (
        'Paragraph one has teh spelling error and a comma , problem. '
        'Paragraph two has old wording that stays unchanged. '
        'Paragraph three cites Smith, 2001 in full. '
        'Repeated phrase appears here and Repeated phrase appears there.'
    )
    current_text = (
        'Paragraph one has the spelling error and a comma , problem. '
        'Paragraph two has old wording that stays unchanged. '
        'Paragraph three cites Smith (2001, p. 12) in full. '
        'Repeated phrase appears here and revised second phrase appears there.'
    )
    edits = [
        {'edit_id': 'ed_adopted', 'category': 'spelling', 'before': 'teh', 'after': 'the'},
        {'edit_id': 'ed_rejected', 'category': 'punctuation', 'before': 'comma ,', 'after': 'comma,'},
        {
            'edit_id': 'ed_rewritten',
            'category': 'turabian',
            'before': 'Smith, 2001',
            'after': 'Smith 2001.',
            'anchor': 'Paragraph three',
        },
        {
            'edit_id': 'ed_ambiguous_multi',
            'category': 'grammar',
            'before': 'Repeated phrase',
            'after': 'Revised phrase',
        },
        {
            'edit_id': 'ed_missing',
            'category': 'spelling',
            'before': 'nonexistent token',
            'after': 'existing token',
        },
    ]
    rec = reconcile_proofread_edits(
        snapshot_extracted=extract_draft_text(snapshot_text.encode('utf-8'), 'txt'),
        current_extracted=extract_draft_text(current_text.encode('utf-8'), 'txt'),
        edits=edits,
    )
    by_id = {o['edit_id']: o for o in rec['outcomes']}
    assert by_id['ed_adopted']['classification'] == 'adopted'
    assert by_id['ed_rejected']['classification'] == 'rejected'
    assert by_id['ed_rewritten']['classification'] == 'rewritten'
    assert by_id['ed_ambiguous_multi']['classification'] == 'ambiguous'
    assert by_id['ed_missing']['classification'] == 'ambiguous'

    # Overlapping edits inside the snapshot must be marked ambiguous instead of guessing.
    overlap_rec = reconcile_proofread_edits(
        snapshot_extracted=extract_draft_text(b'Alpha beta gamma delta.', 'txt'),
        current_extracted=extract_draft_text(b'Alpha theta gamma delta.', 'txt'),
        edits=[
            {'edit_id': 'e1', 'category': 'grammar', 'before': 'Alpha beta', 'after': 'Alpha theta'},
            {'edit_id': 'e2', 'category': 'grammar', 'before': 'beta gamma', 'after': 'theta gamma'},
        ],
    )
    assert all(o['classification'] == 'ambiguous' for o in overlap_rec['outcomes'])
    assert rec['ambiguous_count'] == 2
    assert overlap_rec['ambiguous_count'] == 2


def test_reconcile_confirm_export_redaction_and_cli_stdin_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'library'
    lib, _, project = _setup_course_project(root)
    project_id = project['id']

    draft1 = tmp_path / 'drafts' / 'chapter1.docx'
    _make_docx(
        draft1,
        ['The author wrote teh opening claim.', 'Footnote evidence remains uncertain.'],
        footnotes=['Compare archival note 1.'],
    )
    draft2 = tmp_path / 'drafts' / 'chapter1_v2.docx'
    _make_docx(
        draft2,
        ['The author wrote the opening claim.', 'Footnote evidence remains uncertain.'],
        footnotes=['Compare archival note 1.'],
    )

    edits_json = json.dumps(
        {
            'edits': [
                {'category': 'spelling', 'before': 'teh', 'after': 'the', 'anchor': 'Opening'},
                {'category': 'grammar', 'before': 'uncertain', 'after': 'established', 'anchor': 'Line 2'},
            ],
            'comments': [
                {'comment': 'Consider adding a transition paragraph before Section 2.', 'topic': 'structure'},
            ],
        }
    )
    # Record via CLI --edits - (stdin)
    monkeypatch.setattr(sys, 'stdin', io.StringIO(edits_json))
    code, out, err = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'record-proofread',
        '--project',
        project_id,
        '--agent-name',
        'codex-proofreader',
        '--draft',
        str(draft1),
        '--edits',
        '-',
        '--json',
    )
    assert code == 0, err
    rec_cli = json.loads(out)
    pass_id = rec_cli['pass_id']

    # Reconcile via agent mode first -> appends provisional ai_revision observation (ADR 0015).
    rec_agent = _run_cli(
        root,
        'work-record',
        'reconcile-proofread',
        '--project',
        project_id,
        '--agent-name',
        'codex-proofreader',
        '--draft',
        str(draft2),
        '--pass',
        pass_id,
    )
    assert rec_agent['provisional'] is True
    assert rec_agent['entry']['entry_type'] == 'ai_revision'
    assert rec_agent['adopted_count'] == 1
    assert rec_agent['rejected_count'] == 1

    # Author confirms decisions explicitly -> appends editorial_decision.
    inspected_pre = lib.project_work_record(project_id)
    edit_ids = [e['edit_id'] for e in inspected_pre['proofreading_passes'][0]['edits']]
    confirmed = _run_cli(
        root,
        'work-record',
        'confirm-proofread',
        '--project',
        project_id,
        '--pass',
        pass_id,
        '--decisions',
        json.dumps(
            {
                edit_ids[0]: 'adopted',
                edit_ids[1]: 'rejected',
            }
        ),
        '--note',
        'Confirmed section 1 copyedits.',
    )
    assert confirmed['entry']['entry_type'] == 'editorial_decision'
    assert confirmed['confirmed_count'] == 2

    # Redact substantive comment summary/details and check HTML + Markdown exports.
    inspected = lib.project_work_record(project_id)
    comment_entry = next(
        e
        for e in inspected['entries']
        if e['entry_type'] == 'ai_revision' and e['details'].get('revision_kind') == 'substantive_comment'
    )
    comment_val = comment_entry['details']['comment']
    lib.redact_work_record_entry(
        project_id,
        entry_id=comment_entry['entry_id'],
        field='details.comment',
        start=0,
        end=len(comment_val),
        reason='Private structural note',
        export_scope='instructor-share',
    )

    html_export = lib.export_work_record(project_id, fmt='html', export_scope='instructor-share')
    md_export = lib.export_work_record(project_id, fmt='markdown', export_scope='instructor-share')
    assert '[Redacted by Author: Private structural note]' in html_export['content']
    assert 'Consider adding a transition paragraph' not in html_export['content']
    assert 'AI revision' in html_export['content']
    assert 'Draft snapshot' in md_export['content']
    assert 'Editorial decision' in md_export['content']


def test_proofreading_and_override_web_routes_csrf_403_409_and_openapi(tmp_path: Path) -> None:
    root = tmp_path / 'library'
    lib, _, project = _setup_course_project(
        root,
        course_restrictions={'forbid_proofreading': True},
    )
    project_id = project['id']
    draft = tmp_path / 'drafts' / 'web_draft.md'
    draft.parent.mkdir(parents=True, exist_ok=True)
    draft.write_text('Initial draft with teh typo.\n', encoding='utf-8')
    draft_v2 = tmp_path / 'drafts' / 'web_draft_v2.md'
    draft_v2.write_text('Initial draft with the typo.\n', encoding='utf-8')

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url=ORIGIN) as client:
        headers = _csrf_headers(client)

        # 1. Missing CSRF / bad Origin rejected with 403 across all new POST routes.
        for path, body in [
            (f'/api/ui/projects/{project_id}/ai-policy/overrides', {'fields': {'rule': 'forbid_proofreading', 'reason': 'ok'}}),
            (f'/api/ui/projects/{project_id}/work-record/proofread/record', {'fields': {'agent_name': 'codex', 'draft_path': str(draft), 'edits_json': '{}'}}),
            (f'/api/ui/projects/{project_id}/work-record/proofread/reconcile', {'fields': {'draft_path': str(draft_v2)}}),
            (f'/api/ui/projects/{project_id}/work-record/proofread/confirm', {'fields': {'pass_id': 'prp_001', 'decisions_json': '{}'}}),
        ]:
            no_csrf = client.post(path, json=body, headers={'Origin': ORIGIN})
            assert no_csrf.status_code == 403
            bad_origin = client.post(path, json=body, headers={**headers, 'Origin': 'https://evil.example'})
            assert bad_origin.status_code == 403

        # 2. Policy refusal returns HTTP 403 typed policy_refused JSON on UI API.
        blocked = client.post(
            f'/api/ui/projects/{project_id}/work-record/proofread/record',
            json={
                'fields': {
                    'agent_name': 'codex-proofreader',
                    'draft_path': str(draft),
                    'edits_json': '{"edits":[{"category":"spelling","before":"teh","after":"the"}],"comments":[]}',
                }
            },
            headers=headers,
        )
        assert blocked.status_code == 403
        assert blocked.json()['code'] == 'policy_refused'
        assert blocked.json()['policy_refusal']['rule'] == 'forbid_proofreading'

        # 3. Record author override via web API -> 200 and now record-proofread succeeds!
        override_resp = client.post(
            f'/api/ui/projects/{project_id}/ai-policy/overrides',
            json={'fields': {'rule': 'forbid_proofreading', 'reason': 'Author enabled local grammar check.'}},
            headers=headers,
        )
        assert override_resp.status_code == 200
        assert len(override_resp.json()['data']['project']['active_ai_policy_overrides']) == 1

        rec_resp = client.post(
            f'/api/ui/projects/{project_id}/work-record/proofread/record',
            json={
                'fields': {
                    'agent_name': 'codex-proofreader',
                    'draft_path': str(draft),
                    'edits_json': json.dumps(
                        {
                            'edits': [{'category': 'spelling', 'before': 'teh', 'after': 'the'}],
                            'comments': ['Tighten intro.'],
                        }
                    ),
                }
            },
            headers=headers,
        )
        assert rec_resp.status_code == 200
        passes = rec_resp.json()['data']['work_record']['proofreading_passes']
        assert len(passes) == 1
        pass_id = passes[0]['pass_id']
        edit_id = passes[0]['edits'][0]['edit_id']
        assert len(passes[0]['edits']) == 1
        assert len(passes[0]['comments']) == 1

        # 4. Reconcile & Confirm via web API.
        reconcile_resp = client.post(
            f'/api/ui/projects/{project_id}/work-record/proofread/reconcile',
            json={'fields': {'pass_id': pass_id, 'draft_path': str(draft_v2)}},
            headers=headers,
        )
        assert reconcile_resp.status_code == 200
        latest_rec = reconcile_resp.json()['data']['work_record']['proofreading_passes'][0]['latest_reconciliation']
        assert latest_rec['adopted_count'] == 1

        confirm_resp = client.post(
            f'/api/ui/projects/{project_id}/work-record/proofread/confirm',
            json={
                'fields': {
                    'pass_id': pass_id,
                    'decisions_json': json.dumps({edit_id: 'adopted'}),
                    'note': 'Confirmed typo fix.',
                }
            },
            headers=headers,
        )
        assert confirm_resp.status_code == 200
        assert confirm_resp.json()['data']['work_record']['proofreading_passes'][0]['edits'][0]['confirmed'] is True

        # 5. Tampered chain triggers HTTP 409 on proofread endpoints.
        log_path = lib.state / WORK_RECORDS_DIRNAME / project_id / LOG_FILENAME
        log_path.write_text('{"corrupt": true}\n', encoding='utf-8')
        tampered = client.post(
            f'/api/ui/projects/{project_id}/work-record/proofread/reconcile',
            json={'fields': {'pass_id': pass_id, 'draft_path': str(draft_v2)}},
            headers=headers,
        )
        assert tampered.status_code == 409

        # 6. OpenAPI schema correctness for new routes (no phantom 422s).
        openapi = app.openapi()
        for api_path in (
            '/api/ui/projects/{project_id}/ai-policy/overrides',
            '/api/ui/projects/{project_id}/ai-policy/overrides/revoke',
            '/api/ui/projects/{project_id}/work-record/proofread/record',
            '/api/ui/projects/{project_id}/work-record/proofread/reconcile',
            '/api/ui/projects/{project_id}/work-record/proofread/confirm',
        ):
            op = openapi['paths'][api_path]['post']
            assert '422' not in op['responses']
            assert '403' in op['responses']
            assert '400' in op['responses']


def test_docx_zip_guards_invalid_utf8_and_conversation_attachment_linking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'library'
    lib, _, project = _setup_course_project(root)
    project_id = project['id']

    # Invalid UTF-8 in Markdown draft rejected cleanly
    bad_md = tmp_path / 'bad.md'
    bad_md.write_bytes(b'\xff\xfeinvalid utf8')
    with pytest.raises(ValueError, match='UTF-8'):
        extract_draft_text(bad_md.read_bytes(), 'md')

    # Missing word/document.xml rejected cleanly
    empty_docx = tmp_path / 'empty.docx'
    with zipfile.ZipFile(empty_docx, 'w') as zf:
        zf.writestr('[Content_Types].xml', '<Types/>')
    with pytest.raises(ValueError, match='document\\.xml'):
        extract_draft_text(empty_docx.read_bytes(), 'docx')

    # Decompression size limit rejected cleanly (tight cap via monkeypatch)
    monkeypatch.setattr('book_library.work_record.proofreading._MAX_DOCX_EXPANDED_BYTES', 20)
    small_docx = _make_docx(tmp_path / 'tiny_cap.docx', ['More than twenty characters of XML text.'])
    with pytest.raises(ValueError, match='size|limit|uncompressed|exceed'):
        extract_draft_text(small_docx.read_bytes(), 'docx')
    monkeypatch.undo()

    # Link a conversation and verify conversation_id + attachment_id attribution on a proofreading pass
    conv_log = tmp_path / 'session.jsonl'
    conv_log.write_text(
        json.dumps({'type': 'session_meta', 'payload': {'id': 'sess_1'}})
        + '\n'
        + json.dumps({'type': 'response_item', 'payload': {'role': 'user', 'content': 'Proofread draft'}})
        + '\n',
        encoding='utf-8',
    )
    imported = lib.import_work_record_conversation(
        conv_log,
        project_ids=[project_id],
        fmt='codex',
        title='Proofread Session',
    )
    conv_id = imported['conversation']['conversation_id']

    draft = tmp_path / 'linked_draft.txt'
    draft.write_text('Final draft line.\n', encoding='utf-8')
    edits_file = tmp_path / 'edits.json'
    edits_file.write_text(
        json.dumps(
            {
                'edits': [
                    {
                        'category': 'punctuation',
                        'before': 'line.',
                        'after': 'line!',
                        'context': 'Final draft line.',
                        'note': 'Emphasis check.',
                    }
                ],
                'comments': [],
            }
        ),
        encoding='utf-8',
    )
    recorded = _run_cli(
        root,
        'work-record',
        'record-proofread',
        '--project',
        project_id,
        '--agent-name',
        'antigravity-proofreader',
        '--draft',
        str(draft),
        '--edits-file',
        str(edits_file),
        '--conversation-id',
        conv_id,
        '--attachment-id',
        'att_review_01',
    )
    assert recorded['conversation_id'] == conv_id
    assert recorded['attachment_id'] == 'att_review_01'
    inspected = lib.project_work_record(project_id)
    assert inspected['proofreading_passes'][0]['conversation_id'] == conv_id
    assert inspected['proofreading_passes'][0]['attachment_id'] == 'att_review_01'


def test_audit_regressions_boundary_hunks_anchors_snapshot_dedup_bounds_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / 'library'
    lib, _, proj_a = _setup_course_project(root)
    proj_b = lib.create_project(
        title='Bounded Paper',
        ai_policy_restrictions={'max_excerpt_chars': 100, 'require_local_only': True},
    )
    lib.set_project_work_record(proj_b['id'], enabled=True)

    # #3 & #8: Boundary insertion ("End" -> "End.") and adjacent hunk edits ("cat,dog" -> "bat;dog")
    rec_boundary = reconcile_proofread_edits(
        snapshot_extracted=extract_draft_text(b'Wait End and cat,dog.', 'txt'),
        current_extracted=extract_draft_text(b'Wait End. and bat;dog.', 'txt'),
        edits=[
            {'edit_id': 'e_end', 'category': 'punctuation', 'before': 'End', 'after': 'End.'},
            {'edit_id': 'e_cat', 'category': 'spelling', 'before': 'cat', 'after': 'bat'},
            {'edit_id': 'e_sep', 'category': 'punctuation', 'before': ',', 'after': ';'},
        ],
    )
    by_id = {o['edit_id']: o for o in rec_boundary['outcomes']}
    assert by_id['e_end']['classification'] == 'adopted'
    assert by_id['e_cat']['classification'] == 'adopted'
    assert by_id['e_sep']['classification'] == 'adopted'

    # #9: Footnote 1 vs Endnote 1 anchor disambiguation
    docx_notes = _make_docx(
        tmp_path / 'notes_disambig.docx',
        ['Body paragraph.'],
        footnotes=['Repeated phrase in footnote.'],
        endnotes=['Repeated phrase in endnote.'],
    )
    docx_notes_v2 = _make_docx(
        tmp_path / 'notes_disambig_v2.docx',
        ['Body paragraph.'],
        footnotes=['Corrected phrase in footnote.'],
        endnotes=['Repeated phrase in endnote.'],
    )
    rec_notes = reconcile_proofread_edits(
        snapshot_extracted=extract_draft_text(docx_notes.read_bytes(), 'docx'),
        current_extracted=extract_draft_text(docx_notes_v2.read_bytes(), 'docx'),
        edits=[
            {
                'edit_id': 'e_fn',
                'category': 'grammar',
                'before': 'Repeated phrase',
                'after': 'Corrected phrase',
                'anchor': 'Footnote 1',
            }
        ],
    )
    assert rec_notes['outcomes'][0]['classification'] == 'adopted'

    # #14: Corrupt compressed DOCX member raises ValueError instead of BadZipFile/zlib.error
    bad_member_docx = tmp_path / 'corrupt_member.docx'
    _make_docx(bad_member_docx, ['Valid text'])
    raw_zip = bytearray(bad_member_docx.read_bytes())
    # Re-create with deflated member and corrupt payload bytes inside the compressed data stream
    corrupt_zip = tmp_path / 'corrupt_stream.docx'
    with zipfile.ZipFile(corrupt_zip, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body></w:document>')
    zip_bytes = bytearray(corrupt_zip.read_bytes())
    idx = zip_bytes.find(b'word/document.xml')
    assert idx != -1
    # Corrupt byte immediately following local header filename + extra bytes
    corrupt_offset = idx + len(b'word/document.xml') + 2
    zip_bytes[corrupt_offset] ^= 0xFF
    corrupt_zip.write_bytes(bytes(zip_bytes))
    with pytest.raises(ValueError, match='Corrupt DOCX member'):
        extract_draft_text(corrupt_zip.read_bytes(), 'docx')

    # #4: Baseline snapshot-draft captured BEFORE file edits, then --snapshot used on record-proofread
    baseline_file = tmp_path / 'a_dir' / 'alpha.md'
    baseline_file.parent.mkdir(parents=True, exist_ok=True)
    baseline_bytes = b'Identical shared draft bytes with teh typo.\n'
    baseline_file.write_bytes(baseline_bytes)
    snap_res = _run_cli(root, 'work-record', 'snapshot-draft', proj_a['id'], '--draft', str(baseline_file))
    snap_id = snap_res['snapshot_id']
    # Author edits the file BEFORE record-proofread runs
    baseline_file.write_bytes(b'Modified newer file bytes!\n')
    rec_from_snap = _run_cli(
        root,
        'work-record',
        'record-proofread',
        proj_a['id'],
        '--agent-name',
        'codex-proofreader',
        '--snapshot',
        snap_id,
        '--edits',
        json.dumps(
            {
                'edits': [
                    {'edit_id': 'ed_1', 'category': 'spelling', 'before': 'teh', 'after': 'the'},
                    {'edit_id': 'ed_2', 'category': 'grammar', 'before': 'shared', 'after': 'common'},
                ],
                'comments': ['Needs clearer intro.'],
            }
        ),
    )
    assert rec_from_snap['snapshot']['content_sha256'] == hashlib.sha256(baseline_bytes).hexdigest()

    # #5: Identical-byte .txt draft in proj_b keeps its own format & filename without cross-project leak
    other_file = tmp_path / 'b_dir' / 'beta.txt'
    other_file.parent.mkdir(parents=True, exist_ok=True)
    other_file.write_bytes(baseline_bytes)
    rec_b = lib.record_proofread_pass(
        proj_b['id'],
        agent_name='codex-proofreader',
        draft_path=other_file,
        edits_payload={
            'edits': [
                {'edit_id': 'b1', 'category': 'spelling', 'before': 'Identical shared draft bytes with teh typo.', 'after': 'Cleaned draft bytes with a very long proposed replacement phrase exceeding one hundred chars in total.'},
            ],
            'comments': ['Long secret author comment that must be bounded by project policy to at most one hundred total characters across the record.'],
        },
    )
    assert rec_b['snapshot']['draft_format'] == 'txt'
    assert rec_b['snapshot']['raw_filename'] == 'beta.txt'
    assert rec_b['snapshot']['source_path'].endswith('beta.txt')
    assert lib.verify_work_record(proj_a['id'])['valid'] is True
    assert lib.verify_work_record(proj_b['id'])['valid'] is True

    # #2: Agent excerpt bounds across work-record show and reconcile-proofread
    bounded_show = _run_cli(root, 'work-record', 'show', proj_b['id'], '--agent-name', 'codex-proofreader')
    assert bounded_show['bounded'] is True
    pass_b = bounded_show['proofreading_passes'][0]
    total_returned_chars = (
        len(pass_b['edits'][0]['before'])
        + len(pass_b['edits'][0]['after'])
        + len(pass_b['comments'][0]['comment'])
    )
    assert total_returned_chars <= 100

    other_v2 = tmp_path / 'b_dir' / 'beta_v2.txt'
    other_v2.write_text('Cleaned draft bytes with extra words that stay bounded well past one hundred and twenty characters in total so clipping occurs.\n', encoding='utf-8')
    bounded_rec = _run_cli(
        root,
        'work-record',
        'reconcile-proofread',
        proj_b['id'],
        '--agent-name',
        'codex-proofreader',
        '--draft',
        str(other_v2),
        '--pass',
        rec_b['pass_id'],
    )
    assert bounded_rec['bounded'] is True
    assert len(bounded_rec['outcomes'][0].get('observed_text') or '') <= 100

    # #1 & #7 & #16: Partial confirmation keeps pass provisional & carries compared draft ref
    v2_a = tmp_path / 'a_dir' / 'alpha_v2.md'
    v2_a.write_text('Identical shared draft bytes with the typo.\n', encoding='utf-8')
    rec_a = lib.reconcile_proofread_pass(proj_a['id'], draft_path=v2_a, pass_id=rec_from_snap['pass_id'])
    assert rec_a['adopted_count'] == 1
    assert rec_a['rejected_count'] == 1
    partial_conf = lib.confirm_proofread_decisions(
        proj_a['id'],
        pass_id=rec_from_snap['pass_id'],
        decisions={'ed_1': 'adopted'},
    )
    assert partial_conf['unresolved_count'] == 1
    assert partial_conf['entry']['details']['provisional'] is True
    assert partial_conf['entry']['details']['confirmed'] is False
    assert partial_conf['entry']['details']['current_filename'] == 'alpha_v2.md'
    assert partial_conf['entry']['details']['current_sha256'] == rec_a['current_sha256']
    inspected_a = lib.project_work_record(proj_a['id'])
    edits_a = {e['edit_id']: e for e in inspected_a['proofreading_passes'][0]['edits']}
    assert edits_a['ed_1']['confirmed'] is True
    assert edits_a['ed_2']['confirmed'] is False
    assert edits_a['ed_2']['needs_author_confirmation'] is True

    # #6: Legacy manual draft_snapshot entry with snapshot_id does not break verify()
    _run_cli(
        root,
        'work-record',
        'add-entry',
        proj_a['id'],
        '--type',
        'draft_snapshot',
        '--category',
        'author_work',
        '--summary',
        'Legacy manual draft snapshot record.',
        '--details',
        json.dumps({'snapshot_id': 'snap_' + 'a' * 24}),
    )
    assert lib.verify_work_record(proj_a['id'])['valid'] is True

    # #13: Bounded archived draft read maps oversize blob to snapshot_size_mismatch
    monkeypatch.setattr('book_library.work_record.store.MAX_DRAFT_BYTES', 10)
    oversized_check = lib.verify_work_record(proj_a['id'])
    assert oversized_check['valid'] is False
    assert any(i['code'] == 'snapshot_size_mismatch' for i in oversized_check['issues'])
    monkeypatch.undo()
    assert lib.verify_work_record(proj_a['id'])['valid'] is True

    # #12: Pending batch journal recovery + incomplete_batch rejection
    wr_store = work_records.work_record_store(lib)
    from book_library.work_record import Actor
    from book_library.work_record.chain import build_entry
    from book_library.work_record.store import BATCH_PENDING_FILENAME, _atomic_write_json

    cur_v = wr_store.verify(proj_a['id'])
    rec_dir = wr_store._record_dir(proj_a['id'])
    sim_e = build_entry(
        record_id=proj_a['id'],
        seq=cur_v.entry_count + 1,
        prev_hash=cur_v.head_hash,
        actor=Actor.user(),
        entry_type='author_action',
        category='author_work',
        summary='Recovered pending batch entry.',
        details={'recovered': True},
    )
    _atomic_write_json(rec_dir / BATCH_PENDING_FILENAME, {'schema_version': 1, 'entries': [sim_e.to_dict()]})
    recovered_v = wr_store.recover(proj_a['id'])
    assert recovered_v.valid is True
    assert any(e['summary'] == 'Recovered pending batch entry.' for e in lib.project_work_record(proj_a['id'])['entries'])

    # Incomplete pass missing expected_revision_count entries refuses reconcile/confirm
    wr_store.append(
        proj_a['id'],
        actor=Actor.user(),
        entry_type='draft_snapshot',
        category='author_work',
        summary='Interrupted pass snapshot.',
        details={'pass_id': 'prpass_incomplete', 'snapshot_id': snap_id, 'expected_revision_count': 2},
    )
    with pytest.raises(ValueError, match='incomplete'):
        lib.reconcile_proofread_pass(proj_a['id'], draft_path=v2_a, pass_id='prpass_incomplete')

    # #10: 100 edits pass reconciles and confirms cleanly within MAX_DETAILS_BYTES
    proj_100 = lib.create_project(title='Hundred Edits Paper')
    lib.set_project_work_record(proj_100['id'], enabled=True)
    draft_100 = tmp_path / 'hundred.txt'
    draft_100.write_text(' '.join(f'typow{i:03d}' for i in range(100)) + '\n', encoding='utf-8')
    draft_100_v2 = tmp_path / 'hundred_v2.txt'
    draft_100_v2.write_text(' '.join(f'fixedw{i:03d}' for i in range(100)) + '\n', encoding='utf-8')
    rec_100 = lib.record_proofread_pass(
        proj_100['id'],
        agent_name='codex-proofreader',
        draft_path=draft_100,
        edits_payload={
            'edits': [
                {'edit_id': f'e_{i:03d}', 'category': 'spelling', 'before': f'typow{i:03d}', 'after': f'fixedw{i:03d}'}
                for i in range(100)
            ],
            'comments': [],
        },
    )
    reconciled_100 = lib.reconcile_proofread_pass(proj_100['id'], draft_path=draft_100_v2, pass_id=rec_100['pass_id'])
    assert reconciled_100['adopted_count'] == 100
    confirmed_100 = lib.confirm_proofread_decisions(
        proj_100['id'],
        pass_id=rec_100['pass_id'],
        decisions={f'e_{i:03d}': 'adopted' for i in range(100)},
    )
    assert confirmed_100['confirmed_count'] == 100


def test_proofreading_review_regressions_recovery_toctou_diff_depth_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from book_library.agent_checkpoint import PolicyRefusalError
    from book_library.cli import main as cli_main
    from book_library.work_record import Actor
    from book_library.work_record.chain import build_entry
    from book_library.work_record.proofreading import extract_draft_text, reconcile_proofread_edits
    from book_library.work_record.store import (
        BATCH_PENDING_FILENAME,
        MAX_BATCH_PENDING_BYTES,
        _atomic_write_json,
        _lstat_optional,
    )

    root = tmp_path / 'books'
    root.mkdir()
    lib = Library(root)
    proj = lib.create_project(title='Proofreading Regression Seminar')
    lib.set_project_work_record(proj['id'], enabled=True)
    wr_store = work_records.work_record_store(lib)

    # P1 #1: Large accepted batch journal (> 2 MiB edits JSON limit, <= MAX_BATCH_PENDING_BYTES) recovers cleanly.
    cur_v = wr_store.verify(proj['id'])
    rec_dir = wr_store._record_dir(proj['id'])
    sim_entries = []
    prev_hash = cur_v.head_hash
    seq = cur_v.entry_count
    big_chunk = 'x' * 28_000
    for idx in range(90):
        seq += 1
        entry = build_entry(
            record_id=proj['id'],
            seq=seq,
            prev_hash=prev_hash,
            actor=Actor.agent('codex-proofreader'),
            entry_type='ai_revision',
            category='ai_assistance',
            summary=f'Large batch revision {idx}',
            details={'note': big_chunk, 'edit_id': f'e_{idx:03d}'},
        )
        prev_hash = entry.content_hash
        sim_entries.append(entry)
    journal_payload = {'schema_version': 1, 'entries': [e.to_dict() for e in sim_entries]}
    journal_bytes = (json.dumps(journal_payload, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
    assert 2 * 1024 * 1024 < len(journal_bytes) < MAX_BATCH_PENDING_BYTES
    _atomic_write_json(rec_dir / BATCH_PENDING_FILENAME, journal_payload)
    recovered_large = wr_store.recover(proj['id'])
    assert recovered_large.valid is True
    assert recovered_large.entry_count == seq
    assert _lstat_optional(rec_dir / BATCH_PENDING_FILENAME) is None

    # append_batch refuses before writing if serialized journal would exceed MAX_BATCH_PENDING_BYTES.
    monkeypatch.setattr('book_library.work_record.store.MAX_BATCH_PENDING_BYTES', 512)
    with pytest.raises(ValueError, match='exceeds maximum'):
        wr_store.append_batch(
            proj['id'],
            [
                {
                    'actor': Actor.user(),
                    'entry_type': 'author_action',
                    'category': 'author_work',
                    'summary': 'A' * 600,
                }
            ],
        )
    assert _lstat_optional(rec_dir / BATCH_PENDING_FILENAME) is None
    monkeypatch.undo()

    # P1 #2: capture_proofread_draft_snapshot rechecks policy/state inside _work_records_writer.
    snap_draft = tmp_path / 'snapshot_toctou.md'
    snap_draft.write_text('Opening paragraph text.\n', encoding='utf-8')
    orig_read_draft = work_records.read_draft_source_file
    flipped = {'done': False}

    def _flip_policy_during_read(*args: Any, **kwargs: Any) -> Any:
        result = orig_read_draft(*args, **kwargs)
        if not flipped['done']:
            flipped['done'] = True
            lib.update_project(proj['id'], ai_policy_restrictions={'forbid_proofreading': True})
        return result

    monkeypatch.setattr(work_records, 'read_draft_source_file', _flip_policy_during_read)
    with pytest.raises(PolicyRefusalError) as exc_toctou:
        lib.snapshot_proofread_draft(proj['id'], draft_path=snap_draft, agent_name='codex-proofreader')
    assert exc_toctou.value.to_error_payload()['policy_refusal']['rule'] == 'forbid_proofreading'
    monkeypatch.undo()
    lib.update_project(proj['id'], ai_policy_restrictions={'forbid_proofreading': False})

    # Mid-flight work-record disable during snapshot-draft refuses before archival.
    orig_read_draft2 = work_records.read_draft_source_file
    flipped_disable = {'done': False}

    def _disable_during_read(*args: Any, **kwargs: Any) -> Any:
        result = orig_read_draft2(*args, **kwargs)
        if not flipped_disable['done']:
            flipped_disable['done'] = True
            lib.set_project_work_record(proj['id'], enabled=False)
        return result

    monkeypatch.setattr(work_records, 'read_draft_source_file', _disable_during_read)
    with pytest.raises(ValueError, match='Enable the Project work record'):
        lib.snapshot_proofread_draft(proj['id'], draft_path=snap_draft)
    monkeypatch.undo()
    lib.set_project_work_record(proj['id'], enabled=True)

    # P2 #3: Large manuscript diff stays fast and bounded oversized hunks classify conservatively as ambiguous.
    many_lines = [f'Paragraph {i}: scholarly prose line {i} remains intact.' for i in range(4_000)]
    many_lines[10] = 'Paragraph 10: isolated teh typo here.'
    many_lines[3990] = 'Paragraph 3990: keep original phrasing.'
    big_v1 = extract_draft_text(('\n'.join(many_lines) + '\n').encode('utf-8'), 'md')
    many_lines_v2 = list(many_lines)
    many_lines_v2[10] = 'Paragraph 10: isolated the typo here.'
    big_v2 = extract_draft_text(('\n'.join(many_lines_v2) + '\n').encode('utf-8'), 'md')
    t0 = time.monotonic()
    big_rec = reconcile_proofread_edits(
        snapshot_extracted=big_v1,
        current_extracted=big_v2,
        edits=[
            {'edit_id': 'ed_fast_1', 'category': 'spelling', 'before': 'teh', 'after': 'the', 'anchor': 'isolated teh typo'},
            {'edit_id': 'ed_fast_2', 'category': 'grammar', 'before': 'original phrasing', 'after': 'revised phrasing', 'anchor': 'Paragraph 3990'},
        ],
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0
    assert [o['classification'] for o in big_rec['outcomes']] == ['adopted', 'rejected']

    monkeypatch.setattr('book_library.work_record.proofreading._MAX_DIFF_TOKEN_PRODUCT', 4)
    huge_rec = reconcile_proofread_edits(
        snapshot_extracted=extract_draft_text(b'Alpha beta gamma delta epsilon zeta.\n', 'txt'),
        current_extracted=extract_draft_text(b'One two three four five six.\n', 'txt'),
        edits=[{'edit_id': 'ed_oversized', 'category': 'grammar', 'before': 'beta gamma', 'after': 'two three'}],
    )
    assert huge_rec['outcomes'][0]['classification'] == 'ambiguous'
    assert huge_rec['outcomes'][0]['reason'] == 'diff_complexity_limit_exceeded'
    monkeypatch.undo()

    # P2 #4: Deeply nested valid DOCX XML (> sys.getrecursionlimit()) works iteratively; > depth limit raises ValueError.
    def _nested_docx_bytes(depth: int) -> bytes:
        open_tags = ''.join('<w:sdt><w:sdtContent>' for _ in range(depth))
        close_tags = ''.join('</w:sdtContent></w:sdt>' for _ in range(depth))
        doc_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f'<w:body>{open_tags}<w:p><w:r><w:t>Deeply nested body text.</w:t></w:r></w:p>{close_tags}</w:body>'
            '</w:document>'
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr(
                '[Content_Types].xml',
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Override PartName="/word/document.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                '</Types>',
            )
            zf.writestr('word/document.xml', doc_xml)
        return buf.getvalue()

    deep_valid = extract_draft_text(_nested_docx_bytes(1_100), 'docx')
    assert 'Deeply nested body text.' in deep_valid.body_text
    monkeypatch.setattr('book_library.work_record.proofreading._MAX_DOCX_XML_DEPTH', 50)
    with pytest.raises(ValueError, match='nesting depth limit exceeded'):
        extract_draft_text(_nested_docx_bytes(60), 'docx')
    monkeypatch.undo()

    # P2 #5: Unified CLI _resolve_single_project_id handles duplicate identical, conflicting, and blank --project consistently.
    snap_ok = _run_cli(root, 'work-record', 'snapshot-draft', proj['id'], '--project', proj['id'], '--draft', str(snap_draft))
    assert snap_ok['project_id'] == proj['id']
    with pytest.raises(ValueError, match='Conflicting project IDs'):
        _run_cli(root, 'work-record', 'record-proofread', proj['id'], '--project', 'proj_other', '--agent-name', 'codex', '--draft', str(snap_draft), '--edits', '{}')
    with pytest.raises(ValueError, match='valid project ID'):
        _run_cli(root, 'work-record', 'reconcile-proofread', '--project', '', '--draft', str(snap_draft))
    monkeypatch.setenv('LIBRARY_PROJECT', proj['id'])
    snap_env = _run_cli(root, 'work-record', 'snapshot-draft', '--draft', str(snap_draft))
    assert snap_env['project_id'] == proj['id']

    # P1 #7: Moved passage pasted into an oversized fallback replacement still triggers ambiguous move detection.
    moved_sentence = 'An early paragraph contains teh target wording that moves cleanly into revision.'
    unchanged_anchor = 'Middle section remains completely unchanged between opening and closing.'
    filler_before = ' '.join(f'origword{i}' for i in range(1_600))
    filler_after = ' '.join(f'newword{i}' for i in range(1_600))
    snap_moved = extract_draft_text(
        f'{moved_sentence}\n\n{unchanged_anchor}\n\n{filler_before}\n'.encode('utf-8'),
        'md',
    )
    curr_moved = extract_draft_text(
        f'{unchanged_anchor}\n\n{filler_after} {moved_sentence}\n'.encode('utf-8'),
        'md',
    )
    moved_rec = reconcile_proofread_edits(
        snapshot_extracted=snap_moved,
        current_extracted=curr_moved,
        edits=[
            {
                'edit_id': 'ed_moved_oversized',
                'category': 'spelling',
                'before': 'teh',
                'after': 'the',
                'anchor': moved_sentence,
            }
        ],
    )
    assert moved_rec['outcomes'][0]['classification'] == 'ambiguous'
    assert moved_rec['outcomes'][0]['reason'] == 'passage_moved_or_recast_elsewhere'
