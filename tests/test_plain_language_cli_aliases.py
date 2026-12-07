"""Synthetic tests for plain-language work-record CLI aliases, legacy compatibility, and help copy."""
from __future__ import annotations

import json
from pathlib import Path
import sys

from book_library import cli
from book_library.service import Library
from book_library.work_record.bundle import FIXED_BUNDLE_LIMITATIONS_STATEMENT


def _run_cli(
    monkeypatch,
    capsys,
    root: Path,
    *argv: str,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), *argv])
    for key in ('LIBRARY_PROJECT', 'LIBRARY_AGENT_NAME'):
        monkeypatch.delenv(key, raising=False)
    if env:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
    code = cli.main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_plain_language_cli_aliases_and_legacy_commands_parity(tmp_path: Path, monkeypatch, capsys) -> None:
    """Plain aliases match legacy commands identically, and all legacy commands still work."""
    root = tmp_path / 'books'
    lib = Library(root)
    lib._initialize()
    course = lib.create_course(term='Spring 2027', title='Plain Renames Seminar', ai_policy='Disclose AI.')
    proj = lib.create_project(title='Plain Alias Paper', course_id=course['id'])
    pid = proj['id']

    # Add a synthetic work note so the record has entries.
    lib.work_record_store().add_work_note(
        pid,
        note_category='reading',
        note_date='1999-05-01',
        source='Local notes',
        text='Synthetic outline note for alias parity check.',
    )

    # 1. Record stamp: both `stamp` and legacy `fingerprint` produce valid RRFP1 stamps.
    code_stamp, out_stamp, err_stamp = _run_cli(
        monkeypatch, capsys, root, 'work-record', 'stamp', pid, '--note', 'Alias stamp', '--json',
    )
    assert code_stamp == 0, err_stamp
    stamp_data = json.loads(out_stamp)
    assert stamp_data['fingerprint'].startswith('RRFP1 ')

    code_fp, out_fp, err_fp = _run_cli(
        monkeypatch, capsys, root, 'work-record', 'fingerprint', pid, '--note', 'Legacy stamp', '--json',
    )
    assert code_fp == 0, err_fp
    fp_data = json.loads(out_fp)
    assert fp_data['fingerprint'].startswith('RRFP1 ')

    # Plain-text mode for `stamp` prints the RRFP1 line and spoken summary.
    code_stamp_txt, out_stamp_txt, err_stamp_txt = _run_cli(
        monkeypatch, capsys, root, 'work-record', 'stamp', pid,
    )
    assert code_stamp_txt == 0, err_stamp_txt
    assert out_stamp_txt.splitlines()[0].startswith('RRFP1 ')
    assert 'Spoken summary:' in out_stamp_txt

    # 2. Ready-to-submit check: both `ready-to-submit-check` and legacy `pre-submission-check` work.
    draft_path = tmp_path / 'draft.md'
    draft_path.write_text('Synthetic essay prose without unverified quotes.\n', encoding='utf-8')

    code_rts, out_rts, err_rts = _run_cli(
        monkeypatch, capsys, root,
        'work-record', 'ready-to-submit-check', '--project', pid, '--draft', str(draft_path), '--json',
    )
    assert code_rts == 0, err_rts
    rts_data = json.loads(out_rts)
    assert 'ready' in rts_data

    code_rts_txt, out_rts_txt, err_rts_txt = _run_cli(
        monkeypatch, capsys, root,
        'work-record', 'ready-to-submit-check', '--project', pid, '--draft', str(draft_path),
    )
    assert code_rts_txt == 0, err_rts_txt
    assert 'Ready-to-submit check' in out_rts_txt

    code_ps, out_ps, err_ps = _run_cli(
        monkeypatch, capsys, root,
        'work-record', 'pre-submission-check', '--project', pid, '--draft', str(draft_path), '--json',
    )
    assert code_ps == 0, err_ps
    assert json.loads(out_ps)['ready'] == rts_data['ready']

    # 3. Acknowledge / unacknowledge aliases work identically to legacy names.
    code_ack, out_ack, err_ack = _run_cli(
        monkeypatch, capsys, root,
        'work-record', 'acknowledge-ready-to-submit', pid,
        '--finding-kind', 'missing_ai_chat_evidence',
        '--target-key', 'record:missing_ai_chat_evidence',
        '--target-sha256', 'a' * 64,
        '--reason', 'Reviewed locally via plain alias',
        '--json',
    )
    assert code_ack == 0, err_ack
    ack_id = json.loads(out_ack)['acknowledgment']['acknowledgment_id']

    code_unack, out_unack, err_unack = _run_cli(
        monkeypatch, capsys, root,
        'work-record', 'unacknowledge-ready-to-submit', pid,
        '--acknowledgment-id', ack_id,
        '--reason', 'Reopened via plain alias',
        '--json',
    )
    assert code_unack == 0, err_unack
    assert json.loads(out_unack)['acknowledgment']['active'] is False

    # 4. Record packet export & verify: `export-packet` / `verify-packet` / `--packet` + legacy names.
    code_seal, out_seal, err_seal = _run_cli(
        monkeypatch, capsys, root,
        'work-record', 'seal-submission', pid, '--no-file', '--disclosure', 'Final synthetic disclosure.', '--json',
    )
    assert code_seal == 0, err_seal
    post_seal_stamp = json.loads(out_seal)['fingerprint']

    packet_zip = tmp_path / 'record-packet.zip'
    packet_dir = tmp_path / 'record-packet-dir'
    code_ep, out_ep, err_ep = _run_cli(
        monkeypatch, capsys, root,
        'work-record', 'export-packet', pid, '--output', str(packet_zip), '--output-dir', str(packet_dir), '--json',
    )
    assert code_ep == 0, err_ep
    assert packet_zip.is_file()
    assert (packet_dir / 'manifest.json').is_file()

    legacy_zip = tmp_path / 'legacy-bundle.zip'
    code_eb, _out_eb, err_eb = _run_cli(
        monkeypatch, capsys, root,
        'work-record', 'export-bundle', pid, '--output', str(legacy_zip), '--json',
    )
    assert code_eb == 0, err_eb
    assert legacy_zip.is_file()

    # Verify with positional path and with --packet flag (JSON + plain text).
    code_vp, out_vp, err_vp = _run_cli(
        monkeypatch, capsys, root,
        'work-record', 'verify-packet', '--packet', str(packet_zip), '--against', stamp_data['fingerprint'], '--json',
    )
    assert code_vp == 0, err_vp
    vp_data = json.loads(out_vp)
    assert vp_data['valid'] is True
    assert vp_data['fingerprint_verification']['valid'] is True

    code_vp_txt, out_vp_txt, err_vp_txt = _run_cli(
        monkeypatch, capsys, root,
        'work-record', 'verify-packet', str(packet_dir), '--against', post_seal_stamp,
    )
    assert code_vp_txt == 0, err_vp_txt
    for heading in (
        '1. Overall result',
        '2. Record integrity',
        '3. Seal and submitted file',
        '4. Each attachment',
        '5. Optional pasted Record stamp',
        '6. What could not be checked',
        '7. What this Record packet cannot prove',
        FIXED_BUNDLE_LIMITATIONS_STATEMENT,
    ):
        assert heading in out_vp_txt

    # Tampered packet exits non-zero via `verify-packet`.
    m_path = packet_dir / 'manifest.json'
    m_obj = json.loads(m_path.read_text(encoding='utf-8'))
    m_obj['chain']['entries'][0]['entry']['summary'] = 'Tampered summary.'
    m_path.write_text(json.dumps(m_obj), encoding='utf-8')
    code_fail, out_fail, _err_fail = _run_cli(
        monkeypatch, capsys, root, 'work-record', 'verify-packet', str(packet_dir), '--json',
    )
    assert code_fail == 1
    assert json.loads(out_fail)['valid'] is False

    # Legacy verify-bundle still works on the intact zip.
    code_vb, out_vb, err_vb = _run_cli(
        monkeypatch, capsys, root, 'work-record', 'verify-bundle', '--bundle', str(legacy_zip), '--json',
    )
    assert code_vb == 0, err_vb
    assert json.loads(out_vb)['valid'] is True


def test_plain_language_cli_aliases_enforce_agent_policy_and_help_text(tmp_path: Path, monkeypatch, capsys) -> None:
    """Author-only plain aliases fail closed in agent mode; CLI help text uses plain names."""
    root = tmp_path / 'books'
    lib = Library(root)
    lib._initialize()
    course = lib.create_course(term='Spring 2027', title='Policy Alias Seminar', ai_policy='Disclose AI.')
    proj = lib.create_project(
        title='Policy Alias Paper',
        course_id=course['id'],
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    pid = proj['id']
    lib.work_record_store().add_work_note(
        pid,
        note_category='reading',
        note_date='1999-05-01',
        source='Local notes',
        text='Synthetic note for agent policy check.',
    )

    agent_env = {'LIBRARY_PROJECT': pid, 'LIBRARY_AGENT_NAME': 'codex-agent'}
    for action_argv in (
        ('work-record', 'export-packet', pid, '--output', str(tmp_path / 'nope.zip'), '--json'),
        (
            'work-record',
            'acknowledge-ready-to-submit',
            pid,
            '--finding-kind',
            'missing_ai_chat_evidence',
            '--target-key',
            'record:missing_ai_chat_evidence',
            '--reason',
            'Should fail closed',
            '--json',
        ),
        (
            'work-record',
            'unacknowledge-ready-to-submit',
            pid,
            '--acknowledgment-id',
            'psack_000000000000000000000001',
            '--json',
        ),
        ('work-record', 'stamp', pid, '--json'),
    ):
        code, _out, err = _run_cli(monkeypatch, capsys, root, *action_argv, env=agent_env)
        assert code == 1
        assert json.loads(err)['code'] == 'policy_refused'

    # CLI help text uses plain-language names.
    help_text = cli.parser().format_help()
    subparsers_action = next(
        a for a in cli.parser()._actions if getattr(a, 'choices', None) and 'work-record' in a.choices
    )
    wr_help = subparsers_action.choices['work-record'].format_help()
    assert 'Record stamp' in wr_help
    assert 'Record packet' in wr_help
    assert 'Ready-to-submit check' in wr_help
    assert 'work-record' in help_text
