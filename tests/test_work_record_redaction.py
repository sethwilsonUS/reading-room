"""Comprehensive tests for visible export redactions and work-record retention/deletion rules."""
from __future__ import annotations

import ast
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from book_library import work_records as wr_mod
from book_library.cli import main as cli_main, parser as cli_parser, run as cli_run
from book_library.service import Library
from book_library.storage_maintenance import storage
from book_library.web import create_app
from book_library.work_record import (
    Actor,
    CONVERSATIONS_DIRNAME,
    CONVERSATION_META_FILENAME,
    CONVERSATION_RAW_FILENAME,
    HEAD_FILENAME,
    LOCK_FILENAME,
    LOG_FILENAME,
    PENDING_FILENAME,
    WorkRecordIntegrityError,
    WorkRecordStore,
    build_entry,
    build_pending,
    canonical_json,
    compute_checkpoint_hash,
    compute_content_hash,
    derive_redactions,
    span_sha256,
    validate_char_range,
    validate_entry_field_name,
    validate_export_scope,
    validate_turn_field_name,
)
from book_library.work_records import WORK_RECORDS_DIRNAME, evaluate_work_record_retention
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


def _write_synthetic_antigravity(path: Path) -> bytes:
    records = [
        {
            'step_index': 0,
            'type': 'USER_INPUT',
            'source': 'USER_EXPLICIT',
            'status': 'DONE',
            'created_at': '2026-12-01T09:00:00Z',
            'content': 'Help me compare lantern motifs. Private callback: 555-0142 for later.',
        },
        {
            'step_index': 1,
            'type': 'PLANNER_RESPONSE',
            'source': 'MODEL',
            'status': 'DONE',
            'created_at': '2026-12-01T09:00:05Z',
            'model': 'synthetic-model-v1',
            'thinking': 'Internal note mentioning TokenAlpha99 before drafting reply.',
            'content': 'Look at how the brass lantern frames the river scene. Code sample:\n```text\nkeep this fence safe\n```',
            'tool_calls': [
                {
                    'name': 'library_search',
                    'call_id': 'call_01',
                    'args': {'query': 'lantern motif PrivateArg77'},
                }
            ],
        },
    ]
    raw = ('\n'.join(json.dumps(item) for item in records) + '\n').encode('utf-8')
    path.write_bytes(raw)
    return raw


def _write_synthetic_codex(path: Path) -> bytes:
    records = [
        {
            'timestamp': '2026-12-01T10:00:00Z',
            'type': 'session_meta',
            'payload': {'id': 'codex-synth-13', 'model_provider': 'synthetic'},
        },
        {
            'timestamp': '2026-12-01T10:00:02Z',
            'type': 'event_msg',
            'payload': {
                'type': 'user_message',
                'message': 'Check outline clarity and ignore RoomCode404 on my whiteboard.',
            },
        },
        {
            'timestamp': '2026-12-01T10:00:06Z',
            'type': 'event_msg',
            'payload': {
                'type': 'agent_message',
                'message': 'The transition between sections two and three is direct and well ordered.',
            },
        },
    ]
    raw = ('\n'.join(json.dumps(item) for item in records) + '\n').encode('utf-8')
    path.write_bytes(raw)
    return raw


# ---------------------------------------------------------------------------
# 1. Standalone package purity & core redaction invariants
# ---------------------------------------------------------------------------


def test_work_record_redactions_module_keeps_standalone_package_stdlib_only():
    pkg_dir = Path(__file__).resolve().parents[1] / 'src' / 'book_library' / 'work_record'
    redactions_file = pkg_dir / 'redactions.py'
    assert redactions_file.is_file()
    stdlib_names = sys.stdlib_module_names
    for path in sorted(pkg_dir.glob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split('.')[0]
                    assert top in stdlib_names, f'Non-stdlib import in {path.name}: {alias.name}'
            elif isinstance(node, ast.ImportFrom):
                assert node.level <= 1, f'Parent-relative escape import in {path.name}: level={node.level}'
                if node.level == 0:
                    assert node.module, f'Empty absolute import in {path.name}'
                    top = node.module.split('.')[0]
                    assert top in stdlib_names, f'Non-stdlib from-import in {path.name}: {node.module}'


def test_redactions_cover_library_actions_manual_entries_and_transcripts_without_editing_originals(tmp_path):
    store = WorkRecordStore(tmp_path / 'work-records')
    rec_id = 'proj_redact_all'

    # 1) Author library action (reading session) and agent library action (search).
    author_entry = store.append(
        rec_id,
        actor=Actor.user('J. Author'),
        entry_type='reading_opened',
        category='author_work',
        summary='Opened River Notes chapter 2 (personal reminder: CallClinic88).',
        details={'notes': 'Checked margin note with SecretTag11 before drafting.'},
        producer='reading_room',
    )
    agent_entry = store.append(
        rec_id,
        actor=Actor.agent('Catalog Helper'),
        entry_type='agent_search',
        category='ai_assistance',
        summary='Searched synthetic catalog for lantern imagery.',
        details={'query': 'lantern imagery exclude ClientName22'},
        producer='mcp_server',
    )

    # 2) Manual AI entry (auto-derived summary includes first line of description + tool).
    manual_entry = store.add_manual_ai_entry(
        rec_id,
        event_date='2026-12-01',
        tool='DraftHelper Pro',
        description='Reviewed paragraph flow for PrivateTopic33.\nKept my original outline intact.',
        actor=Actor.user('J. Author'),
        producer='reading_room',
    )

    # 3) Linked Antigravity and Codex transcripts.
    ag_path = tmp_path / 'ag_transcript_full.jsonl'
    ag_bytes = _write_synthetic_antigravity(ag_path)
    ag_imported = store.import_conversation(ag_path, title='Lantern Chat')
    ag_cid = ag_imported['conversation']['conversation_id']
    ag_link_res = store.link_conversation(
        ag_cid,
        [rec_id],
        actor=Actor.user('J. Author'),
        note='Brainstorm linked with PrivateNote55 for context.',
    )
    ag_link_entry_id = ag_link_res['entries'][0]['entry_id']

    codex_path = tmp_path / 'codex_session.jsonl'
    codex_bytes = _write_synthetic_codex(codex_path)
    codex_imported = store.import_conversation(codex_path, title='Outline Session')
    codex_cid = codex_imported['conversation']['conversation_id']
    store.link_conversation(codex_cid, [rec_id], actor=Actor.user('J. Author'))

    # Snapshot original chain prefix bytes and archived conversation bytes before redacting.
    log_path = tmp_path / 'work-records' / rec_id / LOG_FILENAME
    original_log_prefix = log_path.read_bytes()
    ag_archive_path = tmp_path / 'work-records' / CONVERSATIONS_DIRNAME / ag_cid / CONVERSATION_RAW_FILENAME
    codex_archive_path = tmp_path / 'work-records' / CONVERSATIONS_DIRNAME / codex_cid / CONVERSATION_RAW_FILENAME
    assert ag_archive_path.read_bytes() == ag_bytes
    assert codex_archive_path.read_bytes() == codex_bytes

    # Record redactions across all target categories:
    # - Author library action summary + detail
    s1 = author_entry.summary.index('CallClinic88')
    red_author_sum = store.redact_entry(
        rec_id,
        entry_id=author_entry.entry_id,
        field='summary',
        start=s1,
        end=s1 + len('CallClinic88'),
        reason='Unrelated personal reminder',
        actor=Actor.user('J. Author'),
    )
    s2 = author_entry.details['notes'].index('SecretTag11')
    store.redact_entry(
        rec_id,
        entry_id=author_entry.entry_id,
        field='details.notes',
        start=s2,
        end=s2 + len('SecretTag11'),
        reason='Private scratch tag',
        actor=Actor.user('J. Author'),
    )
    # - Agent library action detail
    s3 = agent_entry.details['query'].index('ClientName22')
    store.redact_entry(
        rec_id,
        entry_id=agent_entry.entry_id,
        field='details.query',
        start=s3,
        end=s3 + len('ClientName22'),
        reason='Unrelated third-party name',
        actor=Actor.user('J. Author'),
    )
    # - Manual AI entry description (must also mask auto-derived summary in Section 2 & 4!)
    s4 = manual_entry.details['description'].index('PrivateTopic33')
    store.redact_entry(
        rec_id,
        entry_id=manual_entry.entry_id,
        field='details.description',
        start=s4,
        end=s4 + len('PrivateTopic33'),
        reason='Unrelated personal project',
        actor=Actor.user('J. Author'),
    )
    # - Conversation link note
    s_note = 'Brainstorm linked with PrivateNote55 for context.'.index('PrivateNote55')
    store.redact_entry(
        rec_id,
        entry_id=ag_link_entry_id,
        field='details.note',
        start=s_note,
        end=s_note + len('PrivateNote55'),
        reason='Private link comment',
        actor=Actor.user('J. Author'),
    )
    # - Antigravity transcript turn text, thinking, and tool call args
    ag_turns = store.get_conversation_turns(rec_id, ag_cid)['turns']
    t1_text = ag_turns[0]['text']
    st1 = t1_text.index('555-0142')
    red_ag_text = store.redact_conversation_turn(
        rec_id,
        conversation_id=ag_cid,
        turn_index=1,
        field='text',
        start=st1,
        end=st1 + len('555-0142'),
        reason='Personal phone number',
        actor=Actor.user('J. Author'),
    )
    t2_thinking = ag_turns[1]['thinking']
    st2 = t2_thinking.index('TokenAlpha99')
    store.redact_conversation_turn(
        rec_id,
        conversation_id=ag_cid,
        turn_index=2,
        field='thinking',
        start=st2,
        end=st2 + len('TokenAlpha99'),
        reason='Internal token',
        actor=Actor.user('J. Author'),
    )
    t2_args = ag_turns[1]['tool_calls'][0]['args_text']
    st3 = t2_args.index('PrivateArg77')
    store.redact_conversation_turn(
        rec_id,
        conversation_id=ag_cid,
        turn_index=2,
        field='tool_call.0.args',
        start=st3,
        end=st3 + len('PrivateArg77'),
        reason='Private query arg',
        actor=Actor.user('J. Author'),
    )
    # - Codex transcript turn text
    codex_turns = store.get_conversation_turns(rec_id, codex_cid)['turns']
    ct1_text = codex_turns[0]['text']
    sc1 = ct1_text.index('RoomCode404')
    store.redact_conversation_turn(
        rec_id,
        conversation_id=codex_cid,
        turn_index=1,
        field='text',
        start=sc1,
        end=sc1 + len('RoomCode404'),
        reason='Unrelated room code',
        actor=Actor.user('J. Author'),
    )

    # Original chain prefix bytes and archived transcripts remain byte-for-byte untouched.
    assert log_path.read_bytes().startswith(original_log_prefix)
    assert ag_archive_path.read_bytes() == ag_bytes
    assert codex_archive_path.read_bytes() == codex_bytes

    # Redaction entries NEVER copy redacted plaintext; they record exact span SHA-256 instead.
    assert 'CallClinic88' not in json.dumps(red_author_sum.to_dict())
    assert red_author_sum.details['span_sha256'] == hashlib.sha256(b'CallClinic88').hexdigest()
    assert '555-0142' not in json.dumps(red_ag_text.to_dict())
    assert red_ag_text.details['span_sha256'] == hashlib.sha256(b'555-0142').hexdigest()

    # Hash-chain + archive verification still passes!
    verified = store.verify(rec_id)
    assert verified.valid is True
    assert verified.status == 'valid'

    # Export HTML and Markdown: NONE of the redacted spans appear anywhere, and visible markers DO appear!
    html = store.export_html(rec_id)
    md = store.export_markdown(rec_id)
    for forbidden in (
        'CallClinic88',
        'SecretTag11',
        'ClientName22',
        'PrivateTopic33',
        'PrivateNote55',
        '555-0142',
        'TokenAlpha99',
        'PrivateArg77',
        'RoomCode404',
    ):
        assert forbidden not in html, f'Leaked redacted span {forbidden!r} in HTML export'
        assert forbidden not in md, f'Leaked redacted span {forbidden!r} in Markdown export'

    inline_markers = (
        '[Redacted by J. Author: Unrelated personal reminder]',
        '[Redacted by J. Author: Private scratch tag]',
        '[Redacted by J. Author: Unrelated third-party name]',
        '[Redacted by J. Author: Unrelated personal project]',
    )
    verbatim_markers = (
        '[Redacted by J. Author: Private link comment]',
        '[Redacted by J. Author: Personal phone number]',
        '[Redacted by J. Author: Internal token]',
        '[Redacted by J. Author: Private query arg]',
        '[Redacted by J. Author: Unrelated room code]',
    )
    for expected_marker in inline_markers:
        assert expected_marker in html
        escaped_md = expected_marker.replace('[', r'\[').replace(']', r'\]')
        assert escaped_md in md
    for expected_marker in verbatim_markers:
        assert expected_marker in html
        assert expected_marker in md

    # Unredacted context remains intact.
    assert 'Opened River Notes chapter 2' in html
    assert 'Kept my original outline intact.' in html
    assert 'Look at how the brass lantern frames the river scene.' in html
    assert 'The transition between sections two and three is direct and well ordered.' in md

    # HTML uses accessible real text inside .redaction-marker and dark/print contrast rules.
    assert '<span class="redaction-marker"' in html
    assert '--redact-bg:' in html
    assert html.index('@media (prefers-color-scheme: dark)') < html.index('@media print')

    # Removing a redaction appends a chained redaction_removed entry and restores that span on export!
    removed = store.remove_redaction(
        rec_id,
        red_author_sum.entry_id,
        reason='Clarified it is safe to share',
        actor=Actor.user('J. Author'),
    )
    assert removed.entry_type == 'redaction_removed'
    assert store.verify(rec_id).valid is True
    derived = derive_redactions(store.entries(rec_id))
    assert red_author_sum.entry_id not in derived['active_ids']
    assert len(derived['removed']) == 1
    assert 'CallClinic88' in store.export_html(rec_id)
    assert 'SecretTag11' not in store.export_html(rec_id)


def test_export_scoped_vs_global_redactions_overlapping_spans_xss_and_markdown_fences(tmp_path):
    store = WorkRecordStore(tmp_path / 'work-records')
    rec_id = 'proj_scope_xss'
    entry = store.append(
        rec_id,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Alpha GlobalSecret Beta ScopeSecret Gamma OverlapOneTwo Delta <script>bad()</script>',
    )
    ag_path = tmp_path / 'fence_transcript.jsonl'
    raw = (
        json.dumps({
            'step_index': 0,
            'type': 'USER_INPUT',
            'source': 'USER_EXPLICIT',
            'status': 'DONE',
            'created_at': '2026-12-01T11:00:00Z',
            'content': 'Prefix ```fence``` HiddenToken Suffix',
        })
        + '\n'
    ).encode('utf-8')
    ag_path.write_bytes(raw)
    cid = store.import_conversation(ag_path, title='Fence Chat')['conversation']['conversation_id']
    store.link_conversation(cid, [rec_id])

    # Global redaction
    g_start = entry.summary.index('GlobalSecret')
    store.redact_entry(
        rec_id,
        entry_id=entry.entry_id,
        field='summary',
        start=g_start,
        end=g_start + len('GlobalSecret'),
        reason='Global <script>window.xss=1</script> reason',
        export_scope='all',
    )
    # Scoped redaction for instructor-share only
    s_start = entry.summary.index('ScopeSecret')
    store.redact_entry(
        rec_id,
        entry_id=entry.entry_id,
        field='summary',
        start=s_start,
        end=s_start + len('ScopeSecret'),
        reason='Only hidden for instructor copy',
        export_scope='instructor-share',
    )
    # Overlapping spans on OverlapOneTwo: [o_start, o_start+10) and [o_start+7, o_start+13)
    o_start = entry.summary.index('OverlapOneTwo')
    store.redact_entry(
        rec_id,
        entry_id=entry.entry_id,
        field='summary',
        start=o_start,
        end=o_start + len('OverlapOne'),
        reason='First overlap',
        export_scope='all',
    )
    store.redact_entry(
        rec_id,
        entry_id=entry.entry_id,
        field='summary',
        start=o_start + len('Overlap'),
        end=o_start + len('OverlapOneTwo'),
        reason='Second overlap',
        export_scope='instructor-share',
    )
    # Transcript redaction whose reason contains 4 backticks (````) to test dynamic CommonMark fence!
    t_text = 'Prefix ```fence``` HiddenToken Suffix'
    t_start = t_text.index('HiddenToken')
    store.redact_conversation_turn(
        rec_id,
        conversation_id=cid,
        turn_index=1,
        field='text',
        start=t_start,
        end=t_start + len('HiddenToken'),
        reason='Contains ```` four backticks and <img onerror=alert(1)>',
        export_scope='all',
    )

    # 1) Default unscoped export: global applies, instructor-share does NOT!
    default_html = store.export_html(rec_id)
    default_md = store.export_markdown(rec_id)
    assert 'GlobalSecret' not in default_html
    assert 'ScopeSecret' in default_html
    assert 'ScopeSecret' in default_md
    assert 'OverlapOne' not in default_html
    assert 'Two' in default_html  # Only [o_start, o_start+10) applied in default scope
    assert 'HiddenToken' not in default_md
    assert '`````text\n' in default_md  # Fence length >= 5 because reason had 4 backticks!

    # 2) Instructor-share export: BOTH global and instructor-share apply, overlapping spans merge!
    scoped_html = store.export_html(rec_id, export_scope='instructor-share')
    scoped_md = store.export_markdown(rec_id, export_scope='instructor-share')
    assert 'GlobalSecret' not in scoped_html
    assert 'ScopeSecret' not in scoped_html
    assert 'ScopeSecret' not in scoped_md
    assert 'OverlapOneTwo' not in scoped_html
    assert '[Redacted by Author: First overlap; Second overlap]' in scoped_html
    assert r'\[Redacted by Author: First overlap; Second overlap\]' in scoped_md

    # 3) Unrelated export scope ('advisor-copy'): global applies, instructor-share does NOT!
    other_html = store.export_html(rec_id, export_scope='advisor-copy')
    assert 'GlobalSecret' not in other_html
    assert 'ScopeSecret' in other_html

    # 4) XSS escaping through _TrustedHtml: no unescaped <script> or <img tags!
    assert '<script>' not in scoped_html
    assert '<img ' not in scoped_html
    assert '&lt;script&gt;window.xss=1&lt;/script&gt;' in scoped_html
    assert '&lt;img onerror=alert(1)&gt;' in scoped_html


def test_out_of_range_unknown_span_and_tampered_chain_fail_closed_with_zero_partial_writes(tmp_path):
    store = WorkRecordStore(tmp_path / 'work-records')
    rec_id = 'proj_fail_closed'

    # Rejecting on an empty/missing record must NOT even create the record directory!
    with pytest.raises(ValueError, match='no entries yet'):
        store.redact_entry(rec_id, entry_id='wre_missing', field='summary', start=0, end=2)
    assert not (tmp_path / 'work-records' / rec_id).exists()

    entry = store.append(
        rec_id,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Cafe\u0301 note.',
        details={'count': 5, 'text_note': 'Short note'},
    )
    ag_path = tmp_path / 'ag_fail.jsonl'
    _write_synthetic_antigravity(ag_path)
    cid = store.import_conversation(ag_path)['conversation']['conversation_id']
    store.link_conversation(cid, [rec_id])

    log_path = tmp_path / 'work-records' / rec_id / LOG_FILENAME
    head_path = tmp_path / 'work-records' / rec_id / HEAD_FILENAME
    before_log = log_path.read_bytes()
    before_head = head_path.read_bytes()

    bad_calls = [
        # Out-of-range offsets, inverted, empty, negative, bools, combining mark split
        lambda: store.redact_entry(rec_id, entry_id=entry.entry_id, field='summary', start=-1, end=2),
        lambda: store.redact_entry(rec_id, entry_id=entry.entry_id, field='summary', start=3, end=3),
        lambda: store.redact_entry(rec_id, entry_id=entry.entry_id, field='summary', start=5, end=2),
        lambda: store.redact_entry(rec_id, entry_id=entry.entry_id, field='summary', start=0, end=999),
        lambda: store.redact_entry(rec_id, entry_id=entry.entry_id, field='summary', start=True, end=3),  # type: ignore[arg-type]
        lambda: store.redact_entry(rec_id, entry_id=entry.entry_id, field='summary', start=0, end=4),  # splits e + \u0301
        # Unknown entry, unknown field, non-text detail field, invalid scope
        lambda: store.redact_entry(rec_id, entry_id='wre_unknown', field='summary', start=0, end=2),
        lambda: store.redact_entry(rec_id, entry_id=entry.entry_id, field='details.nonexistent', start=0, end=2),
        lambda: store.redact_entry(rec_id, entry_id=entry.entry_id, field='details.count', start=0, end=1),
        lambda: store.redact_entry(rec_id, entry_id=entry.entry_id, field='bad_field', start=0, end=2),
        lambda: store.redact_entry(rec_id, entry_id=entry.entry_id, field='summary', start=0, end=2, export_scope='bad scope!'),
        # Conversation turn invalid IDs / out-of-range turn / out-of-range offsets / bad field
        lambda: store.redact_conversation_turn(rec_id, conversation_id='conv_' + 'f' * 24, turn_index=1, start=0, end=2),
        lambda: store.redact_conversation_turn(rec_id, conversation_id=cid, turn_index=99, start=0, end=2),
        lambda: store.redact_conversation_turn(rec_id, conversation_id=cid, turn_index=1, start=0, end=9999),
        lambda: store.redact_conversation_turn(rec_id, conversation_id=cid, turn_index=1, field='thinking', start=0, end=2),
        lambda: store.redact_conversation_turn(rec_id, conversation_id=cid, turn_index=1, field='tool_call.0.args', start=0, end=2),
        # Removing unknown redaction
        lambda: store.remove_redaction(rec_id, 'wre_not_a_redaction'),
    ]
    for fn in bad_calls:
        with pytest.raises(ValueError):
            fn()
        assert log_path.read_bytes() == before_log
        assert head_path.read_bytes() == before_head

    # Cannot redact a redaction audit entry itself, and cannot remove an already-removed redaction.
    valid_red = store.redact_entry(rec_id, entry_id=entry.entry_id, field='details.text_note', start=0, end=5)
    after_red_log = log_path.read_bytes()
    with pytest.raises(ValueError, match='cannot themselves be redacted'):
        store.redact_entry(rec_id, entry_id=valid_red.entry_id, field='summary', start=0, end=5)
    assert log_path.read_bytes() == after_red_log

    store.remove_redaction(rec_id, valid_red.entry_id)
    after_rem_log = log_path.read_bytes()
    with pytest.raises(ValueError, match='not currently active'):
        store.remove_redaction(rec_id, valid_red.entry_id)
    assert log_path.read_bytes() == after_rem_log

    # Tamper the archived transcript: conversation-turn redaction and turn inspection must fail closed!
    conv_raw = tmp_path / 'work-records' / CONVERSATIONS_DIRNAME / cid / CONVERSATION_RAW_FILENAME
    orig_conv_bytes = conv_raw.read_bytes()
    conv_raw.write_bytes(orig_conv_bytes + b' ')
    with pytest.raises(WorkRecordIntegrityError):
        store.redact_conversation_turn(rec_id, conversation_id=cid, turn_index=1, start=0, end=4)
    with pytest.raises(WorkRecordIntegrityError):
        store.get_conversation_turns(rec_id, cid)
    assert log_path.read_bytes() == after_rem_log
    conv_raw.write_bytes(orig_conv_bytes)  # restore archive to test chain tamper next

    # Tamper the hash chain directly: redact & remove_redaction fail closed with zero writes!
    lines = log_path.read_text(encoding='utf-8').splitlines()
    tampered = json.loads(lines[0])
    tampered['summary'] = 'Tampered summary.'
    lines[0] = json.dumps(tampered)
    log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    tampered_bytes = log_path.read_bytes()

    with pytest.raises(WorkRecordIntegrityError):
        store.redact_entry(rec_id, entry_id=entry.entry_id, field='details.text_note', start=0, end=5)
    assert log_path.read_bytes() == tampered_bytes

    # Even when tampered, explicit confirmed deletion STILL works (and leaves archived transcripts + .lock intact!).
    with pytest.raises(ValueError, match='explicit confirmation'):
        store.delete_record(rec_id, confirm=False)
    lock_before_stat = (tmp_path / 'work-records' / rec_id / LOCK_FILENAME).stat()
    deleted = store.delete_record(rec_id, confirm=True)
    assert deleted['deleted'] is True
    assert deleted['archived_conversations_retained'] is True
    assert not (tmp_path / 'work-records' / rec_id / LOG_FILENAME).exists()
    assert not (tmp_path / 'work-records' / rec_id / HEAD_FILENAME).exists()
    lock_after_stat = (tmp_path / 'work-records' / rec_id / LOCK_FILENAME).stat()
    assert (lock_after_stat.st_dev, lock_after_stat.st_ino) == (lock_before_stat.st_dev, lock_before_stat.st_ino)
    assert store.list_record_ids() == []
    assert store.verify(rec_id).status == 'empty'
    assert conv_raw.read_bytes() == orig_conv_bytes


# ---------------------------------------------------------------------------
# 2. Retention rules, disabled records, rebuild/compaction safety, CLI & HTTP
# ---------------------------------------------------------------------------


def test_configurable_retention_window_warnings_and_no_auto_deletion(tmp_path):
    root = tmp_path / 'books'
    source = docx(root / 'Fixture' / 'Source.docx', [('Heading1', 'Chapter 1'), 'Lanterns by the dock.'])
    lib = seed(root, [{'title': 'Dock Notes', 'author': 'A. Writer', 'paths': [source]}])

    # Course with unset retain_until: honest warning that window may still be open.
    course_unset = lib.create_course(term='Term A', title='Course Without Date')
    proj_unset = lib.create_project(title='Unset Essay', course_id=course_unset['id'])
    ret_unset = evaluate_work_record_retention(proj_unset, today=dt.date(2027, 3, 15))
    assert ret_unset['is_course_project'] is True
    assert ret_unset['window_state'] == 'unset'
    assert ret_unset['warn_on_delete'] is True
    assert ret_unset['auto_delete'] is False
    assert 'no retention end date is set' in ret_unset['warning_message'].lower()
    assert 'course credit' in ret_unset['warning_message'].lower()

    # Course with configured retain_until: active before/on date, elapsed after date, inherited by project!
    course_dated = lib.create_course(
        term='Term B',
        title='Dated Seminar',
        retain_until='2027-06-30',
    )
    proj_dated = lib.create_project(title='Final Paper', course_id=course_dated['id'])
    assert proj_dated['effective_retain_until'] == '2027-06-30'
    assert proj_dated['retain_until_source'] == 'course'

    ret_active = evaluate_work_record_retention(proj_dated, today=dt.date(2027, 6, 30))
    assert ret_active['window_state'] == 'active'
    assert ret_active['warn_on_delete'] is True
    assert '2027-06-30' in ret_active['warning_message']
    assert 'course credit' in ret_active['warning_message'].lower()

    ret_elapsed = evaluate_work_record_retention(proj_dated, today=dt.date(2027, 7, 1))
    assert ret_elapsed['window_state'] == 'elapsed'
    assert ret_elapsed['warn_on_delete'] is False
    assert ret_elapsed['auto_delete'] is False

    # Project override supersedes course date; clearing restores course inheritance.
    proj_override = lib.update_project(proj_dated['id'], retain_until='2027-08-15')
    assert proj_override['effective_retain_until'] == '2027-08-15'
    assert proj_override['retain_until_source'] == 'project'
    proj_cleared = lib.update_project(proj_dated['id'], retain_until=None)
    assert proj_cleared['effective_retain_until'] == '2027-06-30'
    assert proj_cleared['retain_until_source'] == 'course'

    # Invalid calendar dates are rejected cleanly.
    with pytest.raises(ValueError, match='YYYY-MM-DD'):
        lib.update_course(course_dated['id'], retain_until='2027-02-30')

    # Standalone project with work record disabled rejects redactions cleanly!
    standalone = lib.create_project(title='Standalone Disabled')
    assert standalone['work_record_enabled'] is False
    with pytest.raises(ValueError, match='Enable the Project work record'):
        lib.redact_work_record_entry(
            standalone['id'],
            entry_id='wre_any',
            field='summary',
            start=0,
            end=2,
        )

    # Even after a configured retain_until date has elapsed, rebuild/compaction/backup/archive NEVER auto-delete!
    course_past = lib.create_course(term='Past Term', title='Completed Course', retain_until='2020-01-01')
    proj_past = lib.create_project(title='Old Essay', course_id=course_past['id'])
    lib.add_manual_ai_entry(
        proj_past['id'],
        event_date='2026-12-01',
        tool='Notes Helper',
        description='Checked citation punctuation.',
    )
    before = lib.verify_work_record(proj_past['id'])
    assert before['valid'] is True
    assert before['entry_count'] == 2

    lib.sync(rebuild=True, semantic=False)
    storage(lib, compact=True)
    lib.archive_project(proj_past['id'])
    lib.unarchive_project(proj_past['id'])
    restored_root = tmp_path / 'backup-restore'
    shutil.copytree(root, restored_root)
    restored_verify = Library(restored_root).verify_work_record(proj_past['id'])
    assert restored_verify['valid'] is True
    assert restored_verify['entry_count'] == 2
    assert restored_verify['head_hash'] == before['head_hash']

    # Deletion requires explicit confirm, matching project ID, AND retention-risk acknowledgment when active/unset.
    with pytest.raises(ValueError, match='Explicit confirmation'):
        lib.delete_work_record(proj_dated['id'], confirm=False, confirm_project_id=proj_dated['id'])
    with pytest.raises(ValueError, match='exact project ID'):
        lib.delete_work_record(proj_dated['id'], confirm=True, confirm_project_id='wrong_id')
    with pytest.raises(ValueError, match='course credit'):
        lib.delete_work_record(
            proj_dated['id'],
            confirm=True,
            confirm_project_id=proj_dated['id'],
            acknowledge_retention_risk=False,
            today=dt.date(2027, 5, 1),
        )
    # Record still intact after all refusals!
    assert lib.verify_work_record(proj_dated['id'])['entry_count'] == 1

    # Succeeds once explicitly acknowledged!
    deleted = lib.delete_work_record(
        proj_dated['id'],
        confirm=True,
        confirm_project_id=proj_dated['id'],
        acknowledge_retention_risk=True,
        today=dt.date(2027, 5, 1),
    )
    assert deleted['deleted'] is True
    assert lib.project_work_record(proj_dated['id'])['verification']['status'] == 'empty'
    assert lib.project(proj_dated['id'])['id'] == proj_dated['id']  # Project itself stays intact!


def test_cli_redaction_and_deletion_confirm_and_refuse_paths(tmp_path, monkeypatch, capsys):
    root = tmp_path / 'books'
    course = _run_cli(
        root,
        'course',
        'create',
        '--term',
        'Synthetic Term',
        '--title',
        'Ethics Seminar',
        '--retain-until',
        '2099-12-31',
    )
    assert course['retain_until'] == '2099-12-31'
    project = _run_cli(root, 'project', 'create', '--title', 'Seminar Paper', '--course', course['id'])
    manual = _run_cli(
        root,
        'work-record',
        'add-manual',
        project['id'],
        '--date',
        '2026-12-01',
        '--tool',
        'Grammar Checker',
        '--description',
        'Edited draft without PersonalID99 included.',
    )

    ag_path = tmp_path / 'cli_ag.jsonl'
    _write_synthetic_antigravity(ag_path)
    imported = _run_cli(root, 'work-record', 'import-conversation', project['id'], '--file', str(ag_path))
    cid = imported['conversation']['conversation_id']

    # Redact manual entry (global) and transcript turn (scoped) via CLI.
    desc = manual['details']['description']
    start = desc.index('PersonalID99')
    red1 = _run_cli(
        root,
        'work-record',
        'redact',
        project['id'],
        '--entry',
        manual['entry_id'],
        '--field',
        'details.description',
        '--start',
        str(start),
        '--end',
        str(start + len('PersonalID99')),
        '--reason',
        'Private identifier',
    )
    assert red1['entry_type'] == 'redaction'

    t_start = 'Help me compare lantern motifs. Private callback: 555-0142 for later.'.index('555-0142')
    red2 = _run_cli(
        root,
        'work-record',
        'redact',
        project['id'],
        '--conversation',
        cid,
        '--turn',
        '1',
        '--field',
        'text',
        '--start',
        str(t_start),
        '--end',
        str(t_start + len('555-0142')),
        '--export-scope',
        'instructor-share',
        '--reason',
        'Phone number',
    )
    assert red2['details']['export_scope'] == 'instructor-share'

    # Export default vs scoped via CLI.
    code_def, out_def, _ = _cli_main(monkeypatch, capsys, root, 'work-record', 'export', project['id'], '--format', 'markdown')
    assert code_def == 0
    assert 'PersonalID99' not in out_def
    assert '555-0142' in out_def

    code_scoped, out_scoped, _ = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'export',
        project['id'],
        '--format',
        'markdown',
        '--export-scope',
        'instructor-share',
    )
    assert code_scoped == 0
    assert 'PersonalID99' not in out_scoped
    assert '555-0142' not in out_scoped
    assert '[Redacted by Author: Phone number]' in out_scoped

    # Unredact via CLI.
    unred = _run_cli(root, 'work-record', 'unredact', project['id'], '--redaction', red1['entry_id'], '--reason', 'No longer private')
    assert unred['entry_type'] == 'redaction_removed'
    code_ver, _, _ = _cli_main(monkeypatch, capsys, root, 'work-record', 'verify', project['id'], '--json')
    assert code_ver == 0

    # Non-interactive CLI delete refuses without --confirm-delete AND without --acknowledge-retention-risk!
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: False)
    code_no_flag, _, err_no_flag = _cli_main(monkeypatch, capsys, root, 'work-record', 'delete', project['id'])
    assert code_no_flag == 1
    assert '--confirm-delete' in err_no_flag
    assert '2099-12-31' in err_no_flag

    code_no_ack, _, err_no_ack = _cli_main(
        monkeypatch,
        capsys,
        root,
        'work-record',
        'delete',
        project['id'],
        '--confirm-delete',
        project['id'],
    )
    assert code_no_ack == 1
    assert 'course credit' in err_no_ack.lower()

    # Interactive TTY delete: refuses mismatched input, then succeeds with exact project ID + ACKNOWLEDGE!
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
    answers_bad = iter(['wrong-id'])
    monkeypatch.setattr('builtins.input', lambda _prompt='': next(answers_bad))
    code_bad_tty, _, err_bad_tty = _cli_main(monkeypatch, capsys, root, 'work-record', 'delete', project['id'])
    assert code_bad_tty == 1
    assert 'did not match' in err_bad_tty.lower()

    answers_no_ack = iter([project['id'], 'no'])
    monkeypatch.setattr('builtins.input', lambda _prompt='': next(answers_no_ack))
    code_tty_no_ack, _, _ = _cli_main(monkeypatch, capsys, root, 'work-record', 'delete', project['id'])
    assert code_tty_no_ack == 1

    answers_ok = iter([project['id'], 'ACKNOWLEDGE'])
    monkeypatch.setattr('builtins.input', lambda _prompt='': next(answers_ok))
    code_tty_ok, out_tty_ok, err_tty_ok = _cli_main(
        monkeypatch, capsys, root, 'work-record', 'delete', project['id'], '--json'
    )
    assert code_tty_ok == 0
    assert '2099-12-31' in err_tty_ok
    payload = json.loads(out_tty_ok)
    assert payload['deleted'] is True
    assert payload['archived_conversations_retained'] is True


def test_http_redaction_and_deletion_csrf_origin_validation_and_end_to_end(tmp_path):
    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Synthetic Term', title='History Seminar', retain_until='2099-12-31')
    project = lib.create_project(title='Term Paper', course_id=course['id'])
    manual = lib.add_manual_ai_entry(
        project['id'],
        event_date='2026-12-01',
        tool='Outline Helper',
        description='Checked heading structure near SecretPhrase88 in draft.',
    )
    ag_path = tmp_path / 'http_ag.jsonl'
    _write_synthetic_antigravity(ag_path)
    imported = lib.import_work_record_conversation(ag_path, project_ids=[project['id']])
    cid = imported['conversation']['conversation_id']

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)

        # CSRF & cross-origin 403 negatives on ALL new POST endpoints!
        post_cases = [
            (
                f'/api/ui/projects/{project["id"]}/work-record/redactions',
                {
                    'target_kind': 'entry',
                    'entry_id': manual['entry_id'],
                    'field': 'details.description',
                    'start': '0',
                    'end': '5',
                },
            ),
            (
                f'/api/ui/projects/{project["id"]}/work-record/redactions/remove',
                {'redaction_id': 'wre_fake'},
            ),
            (
                f'/api/ui/projects/{project["id"]}/work-record/delete',
                {
                    'confirm': 'true',
                    'confirm_project_id': project['id'],
                    'acknowledge_retention_risk': 'true',
                },
            ),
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

        # Read-only turns endpoint returns verified turns for the UI redaction picker.
        turns_resp = client.get(f'/api/projects/{project["id"]}/work-record/conversations/{cid}/turns')
        assert turns_resp.status_code == 200
        assert turns_resp.json()['turn_count'] == 2

        # Reject invalid offset & out-of-range span with HTTP 400 (zero writes).
        bad_int = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/redactions',
            headers=headers,
            json={
                'fields': {
                    'target_kind': 'entry',
                    'entry_id': manual['entry_id'],
                    'field': 'details.description',
                    'start': 'not-an-int',
                    'end': '5',
                }
            },
        )
        assert bad_int.status_code == 400

        out_of_range = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/redactions',
            headers=headers,
            json={
                'fields': {
                    'target_kind': 'entry',
                    'entry_id': manual['entry_id'],
                    'field': 'details.description',
                    'start': '0',
                    'end': '9999',
                }
            },
        )
        assert out_of_range.status_code == 400

        # Add entry redaction (global) and transcript redaction (scoped).
        idx = manual['details']['description'].index('SecretPhrase88')
        add_entry_red = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/redactions',
            headers=headers,
            json={
                'fields': {
                    'target_kind': 'entry',
                    'entry_id': manual['entry_id'],
                    'field': 'details.description',
                    'start': str(idx),
                    'end': str(idx + len('SecretPhrase88')),
                    'export_scope': 'all',
                    'reason': 'Unrelated note',
                }
            },
        )
        assert add_entry_red.status_code == 200
        wr_after = add_entry_red.json()['data']['work_record']
        assert len(wr_after['redactions']) == 1
        red_id = wr_after['redactions'][0]['redaction_id']

        t1_text = turns_resp.json()['turns'][0]['text']
        t_idx = t1_text.index('555-0142')
        add_turn_red = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/redactions',
            headers=headers,
            json={
                'fields': {
                    'target_kind': 'conversation_turn',
                    'conversation_id': cid,
                    'turn_index': '1',
                    'field': 'text',
                    'start': str(t_idx),
                    'end': str(t_idx + len('555-0142')),
                    'export_scope': 'committee-copy',
                    'reason': 'Phone number',
                }
            },
        )
        assert add_turn_red.status_code == 200
        assert 'committee-copy' in add_turn_red.json()['data']['work_record']['export_scopes']

        # Export via GET & POST with and without export_scope.
        exp_default = client.get(f'/projects/{project["id"]}/work-record/export?format=html')
        assert exp_default.status_code == 200
        assert 'SecretPhrase88' not in exp_default.text
        assert '555-0142' in exp_default.text

        exp_scoped = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/export',
            headers=headers,
            json={'fields': {'format': 'html', 'export_scope': 'committee-copy'}},
        )
        assert exp_scoped.status_code == 200
        assert 'SecretPhrase88' not in exp_scoped.text
        assert '555-0142' not in exp_scoped.text
        assert '[Redacted by Author: Phone number]' in exp_scoped.text

        # Remove redaction via POST.
        rem = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/redactions/remove',
            headers=headers,
            json={'fields': {'redaction_id': red_id, 'reason': 'Restored for export'}},
        )
        assert rem.status_code == 200
        assert len(rem.json()['data']['work_record']['redactions']) == 1  # only transcript redaction remains

        # Delete refuses without confirm, wrong project ID, or missing retention risk acknowledgment (HTTP 400).
        del_no_confirm = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/delete',
            headers=headers,
            json={'fields': {'confirm': 'false', 'confirm_project_id': project['id']}},
        )
        assert del_no_confirm.status_code == 400

        del_no_ack = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/delete',
            headers=headers,
            json={
                'fields': {
                    'confirm': 'true',
                    'confirm_project_id': project['id'],
                    'acknowledge_retention_risk': 'false',
                }
            },
        )
        assert del_no_ack.status_code == 400
        assert 'course credit' in del_no_ack.json()['error'].lower()

        # Confirmed deletion succeeds with HTTP 200, empties record, and preserves archived conversation!
        del_ok = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/delete',
            headers=headers,
            json={
                'fields': {
                    'confirm': 'true',
                    'confirm_project_id': project['id'],
                    'acknowledge_retention_risk': 'true',
                }
            },
        )
        assert del_ok.status_code == 200
        assert del_ok.json()['data']['work_record']['verification']['status'] == 'empty'
        assert del_ok.json()['data']['work_record']['has_record_files'] is False
        # Archived conversation remains intact in shared archive!
        conv_list = client.get('/api/work-record/conversations')
        assert conv_list.status_code == 200
        assert any(c['conversation_id'] == cid for c in conv_list.json()['conversations'])


def test_redaction_without_reason_tool_redaction_and_corrupt_retention_store(tmp_path):
    store = WorkRecordStore(tmp_path / 'work-records')
    rec_id = 'proj_tool_noreason'
    manual = store.add_manual_ai_entry(
        rec_id,
        event_date='2026-12-01',
        tool='SecretToolName',
        description='Checked wording for section one.',
    )
    store.redact_entry(
        rec_id,
        entry_id=manual.entry_id,
        field='details.tool',
        start=0,
        end=len('SecretToolName'),
        reason='',
    )
    html = store.export_html(rec_id)
    md = store.export_markdown(rec_id)
    assert 'SecretToolName' not in html
    assert 'SecretToolName' not in md
    assert '[Redacted by Author]' in html
    assert r'\[Redacted by Author\]' in md
    assert '[Redacted by Author:]' not in html

    # Corrupt retain_until in projects.json fails closed on load.
    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Synthetic Term', title='Audit Course', retain_until='2027-06-01')
    projects_path = lib.state / 'projects.json'
    raw_store = json.loads(projects_path.read_text(encoding='utf-8'))
    raw_store['courses'][course['id']]['retain_until'] = ['2027-06-01']
    projects_path.write_text(json.dumps(raw_store), encoding='utf-8')
    with pytest.raises(ValueError, match='YYYY-MM-DD'):
        lib.course(course['id'])


def test_http_tampered_and_disabled_redaction_status_codes(tmp_path):
    lib = Library(tmp_path / 'books')
    disabled_proj = lib.create_project(title='Disabled Project')
    course = lib.create_course(term='Synthetic Term', title='Seminar')
    active_proj = lib.create_project(title='Active Project', course_id=course['id'])
    ag_path = tmp_path / 'tamper_ag.jsonl'
    _write_synthetic_antigravity(ag_path)
    cid = lib.import_work_record_conversation(ag_path, project_ids=[active_proj['id']])['conversation']['conversation_id']

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)

        # Disabled work record rejects redaction with HTTP 400.
        dis_resp = client.post(
            f'/api/ui/projects/{disabled_proj["id"]}/work-record/redactions',
            headers=headers,
            json={
                'fields': {
                    'target_kind': 'entry',
                    'entry_id': 'wre_any',
                    'field': 'summary',
                    'start': '0',
                    'end': '2',
                }
            },
        )
        assert dis_resp.status_code == 400

        # Unlinked conversation turns request returns HTTP 400.
        unlinked = client.get(f'/api/projects/{disabled_proj["id"]}/work-record/conversations/{cid}/turns')
        assert unlinked.status_code == 400

        # Tampered chain returns HTTP 409 on redaction and turns endpoint.
        log_path = lib.state / WORK_RECORDS_DIRNAME / active_proj['id'] / LOG_FILENAME
        log_path.write_text('{"corrupt": true}\n', encoding='utf-8')
        tampered_red = client.post(
            f'/api/ui/projects/{active_proj["id"]}/work-record/redactions',
            headers=headers,
            json={
                'fields': {
                    'target_kind': 'entry',
                    'entry_id': 'wre_any',
                    'field': 'summary',
                    'start': '0',
                    'end': '2',
                }
            },
        )
        assert tampered_red.status_code == 409
        tampered_turns = client.get(f'/api/projects/{active_proj["id"]}/work-record/conversations/{cid}/turns')
        assert tampered_turns.status_code == 409


def _strip_markdown_fenced_blocks(markdown_text: str) -> str:
    """Return all Markdown text outside CommonMark backtick fenced code blocks."""
    out_lines: list[str] = []
    open_fence_len = 0
    for line in markdown_text.splitlines():
        stripped = line.lstrip()
        if open_fence_len == 0:
            m = re.match(r'^(`{3,})', stripped)
            if m:
                open_fence_len = len(m.group(1))
                continue
            out_lines.append(line)
        else:
            if re.match(rf'^`{{{open_fence_len},}}\s*$', stripped):
                open_fence_len = 0
    return '\n'.join(out_lines)


def test_export_conversation_metadata_summary_projection_markdown_xss_and_hygiene(tmp_path):
    store = WorkRecordStore(tmp_path / 'work-records')
    rec_id = 'proj_verify_regressions'

    # 1. Section 3 linked conversation metadata redaction (source_path, source_session_id)
    secret_dir = tmp_path / 'SecretUserFolder'
    secret_dir.mkdir()
    codex_path = secret_dir / 'rollout.jsonl'
    _write_synthetic_codex(codex_path)
    codex_cid = store.import_conversation(codex_path, title='Codex Check')['conversation']['conversation_id']
    link_res = store.link_conversation(codex_cid, [rec_id])
    codex_link_entry = link_res['entries'][0]

    sp = codex_link_entry['details']['source_path']
    sp_start = sp.index('SecretUserFolder')
    store.redact_entry(
        rec_id,
        entry_id=codex_link_entry['entry_id'],
        field='details.source_path',
        start=sp_start,
        end=sp_start + len('SecretUserFolder'),
        reason='Private folder name',
    )
    sess_id = codex_link_entry['details']['source_session_id']
    store.redact_entry(
        rec_id,
        entry_id=codex_link_entry['entry_id'],
        field='details.source_session_id',
        start=0,
        end=len(sess_id),
        reason='Private session id',
    )

    # 2. Combined direct summary + projected details.description redaction on manual_ai_entry,
    #    plus raw HTML tags in redaction reason inside Markdown blockquotes.
    manual = store.add_manual_ai_entry(
        rec_id,
        event_date='2026-12-01',
        tool='SecretToolX',
        description='Worked on PrivateTopicY in draft.',
    )
    desc = manual.details['description']
    d_start = desc.index('PrivateTopicY')
    store.redact_entry(
        rec_id,
        entry_id=manual.entry_id,
        field='details.description',
        start=d_start,
        end=d_start + len('PrivateTopicY'),
        reason='Bad <script>alert(1)</script><img src=x onerror=1> reason',
    )
    sum_start = manual.summary.index('SecretToolX')
    store.redact_entry(
        rec_id,
        entry_id=manual.entry_id,
        field='summary',
        start=sum_start,
        end=sum_start + len('SecretToolX'),
        reason='Hide tool in summary',
    )

    # 3. Linked conversation titled 'Antigravity' (collides with format prefix in summary).
    ag_path = tmp_path / 'ag_title_collision.jsonl'
    _write_synthetic_antigravity(ag_path)
    ag_cid = store.import_conversation(ag_path, title='Antigravity')['conversation']['conversation_id']
    ag_link_entry = store.link_conversation(ag_cid, [rec_id])['entries'][0]
    store.redact_entry(
        rec_id,
        entry_id=ag_link_entry['entry_id'],
        field='details.title',
        start=0,
        end=len('Antigravity'),
        reason='Hide',
    )

    assert store.verify(rec_id).valid is True
    html = store.export_html(rec_id)
    md = store.export_markdown(rec_id)

    # Zero leak of redacted conversation metadata in Sections 2, 3, or 4.
    assert 'SecretUserFolder' not in html
    assert 'SecretUserFolder' not in md
    assert sess_id not in html
    assert sess_id not in md

    # Zero leak of EITHER direct summary span OR projected details.description span in Summary!
    assert 'PrivateTopicY' not in html
    assert 'PrivateTopicY' not in md
    assert 'SecretToolX (2026-12-01):' not in html
    assert 'SecretToolX (2026-12-01):' not in md
    assert (
        r'\[Redacted by Author: Hide tool in summary\] (2026-12-01): Worked on \[Redacted by Author: Bad '
        in md
    )

    # Format prefix stays intact while title 'Antigravity' is redacted (no prefix mis-redaction!).
    assert f'Linked Antigravity transcript: \\[Redacted by Author: Hide\\] ({ag_cid})' in md
    assert f'Antigravity ({ag_cid})' not in html
    assert f'Antigravity ({ag_cid})' not in md

    # No raw HTML tags emitted in Markdown outside fenced code blocks (including in blockquotes!).
    outside_fences = _strip_markdown_fenced_blocks(md)
    assert '<script>' not in outside_fences
    assert '<img ' not in outside_fences
    assert '&lt;script&gt;' in outside_fences
    assert '<script>' not in html
    assert '<img ' not in html

    # 4. Combining/extending mark boundary check catches Mn variation selector (\ufe0f, combining==0).
    with pytest.raises(ValueError, match='combining'):
        validate_char_range(0, 1, '\u26a0\ufe0f alert')
    with pytest.raises(ValueError, match='combining'):
        validate_char_range(1, 3, '\u26a0\ufe0f alert')
    assert validate_char_range(0, 2, '\u26a0\ufe0f alert') == (0, 2)

    # 5. Whitespace-only project retain_until on disk normalizes to None and preserves Course inheritance.
    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Synthetic Term', title='Retention Course', retain_until='2027-06-30')
    proj = lib.create_project(title='Inherited Essay', course_id=course['id'])
    projects_path = lib.state / 'projects.json'
    raw_store = json.loads(projects_path.read_text(encoding='utf-8'))
    raw_store['projects'][proj['id']]['retain_until'] = '   '
    projects_path.write_text(json.dumps(raw_store), encoding='utf-8')
    reloaded = lib.project(proj['id'])
    assert reloaded['retain_until'] is None
    assert reloaded['effective_retain_until'] == '2027-06-30'
    assert reloaded['retain_until_source'] == 'course'

    # 6. delete_record validates all children BEFORE unlinking any file (zero partial deletion).
    rec_dir = tmp_path / 'work-records' / rec_id
    log_path = rec_dir / LOG_FILENAME
    head_path = rec_dir / HEAD_FILENAME
    before_log = log_path.read_bytes()
    before_head = head_path.read_bytes()
    unexpected_sub = rec_dir / 'unexpected_subdir'
    unexpected_sub.mkdir()
    with pytest.raises(ValueError, match='unexpected non-file entries'):
        store.delete_record(rec_id, confirm=True)
    assert log_path.read_bytes() == before_log
    assert head_path.read_bytes() == before_head
    unexpected_sub.rmdir()
    assert store.verify(rec_id).valid is True


def test_unicode_separators_unlinked_turn_export_surrogates_and_semantics(tmp_path):
    store = WorkRecordStore(tmp_path / 'work-records')
    rec_id = 'proj_edge_core'

    # 1. Unicode line separator (\u2028) inside Manual AI description must not leak in derived Summary.
    manual = store.add_manual_ai_entry(
        rec_id,
        event_date='2026-12-01',
        tool='DraftTool',
        description='First clause.\u2028SecretToken99\nSecond line.',
    )
    desc = manual.details['description']
    tok_start = desc.index('SecretToken99')
    store.redact_entry(
        rec_id,
        entry_id=manual.entry_id,
        field='details.description',
        start=tok_start,
        end=tok_start + len('SecretToken99'),
        reason='Hide unicode-sep token',
    )
    html_1 = store.export_html(rec_id)
    md_1 = store.export_markdown(rec_id)
    assert 'SecretToken99' not in html_1
    assert 'SecretToken99' not in md_1
    assert '[Redacted by Author: Hide unicode-sep token]' in html_1
    assert '[Redacted by Author: Hide unicode-sep token]' in md_1

    # 2. Unlinked conversation turn redaction must NOT be reported as applied on export.
    rec_unlink = 'proj_edge_unlink'
    ag_path = tmp_path / 'ag_unlink_export.jsonl'
    _write_synthetic_antigravity(ag_path)
    cid = store.import_conversation(ag_path, title='Temporary Chat')['conversation']['conversation_id']
    store.link_conversation(cid, [rec_unlink])
    t_text = 'Help me compare lantern motifs. Private callback: 555-0142 for later.'
    p_start = t_text.index('555-0142')
    store.redact_conversation_turn(
        rec_unlink,
        conversation_id=cid,
        turn_index=1,
        field='text',
        start=p_start,
        end=p_start + len('555-0142'),
        reason='Phone hidden',
    )
    exp_linked_html = store.export(rec_unlink, fmt='html')
    exp_linked_md = store.export(rec_unlink, fmt='markdown')
    assert exp_linked_html['active_redaction_count'] == 1
    assert exp_linked_md['active_redaction_count'] == 1
    assert 'Visible export redactions applied' in exp_linked_html['content']
    assert 'Visible export redactions applied' in exp_linked_md['content']

    store.unlink_conversation(cid, [rec_unlink], reason='Moved to another draft')
    exp_unlinked_html = store.export(rec_unlink, fmt='html')
    exp_unlinked_md = store.export(rec_unlink, fmt='markdown')
    assert exp_unlinked_html['active_redaction_count'] == 0
    assert exp_unlinked_md['active_redaction_count'] == 0
    assert 'Visible export redactions applied' not in exp_unlinked_html['content']
    assert 'Visible export redactions applied' not in exp_unlinked_md['content']

    # Re-linking makes the turn redaction active on export again!
    store.link_conversation(cid, [rec_unlink])
    exp_relinked = store.export(rec_unlink, fmt='markdown')
    assert exp_relinked['active_redaction_count'] == 1
    assert '555-0142' not in exp_relinked['content']

    # 3. Direct lone UTF-16 surrogates hash deterministically via span_sha256, and archived JSONL
    #    turns with JSON-escaped lone surrogates preserve raw bytes while redacting and exporting cleanly.
    surr_digest = span_sha256('\ud800')
    assert len(surr_digest) == 64
    assert surr_digest == hashlib.sha256('\ud800'.encode('utf-8', errors='surrogatepass')).hexdigest()

    rec_surr = 'proj_edge_surrogate'
    surr_path = tmp_path / 'ag_surrogate.jsonl'
    raw_surr_line = (
        '{"step_index":0,"type":"USER_INPUT","source":"USER_EXPLICIT","status":"DONE",'
        '"created_at":"2026-12-01T10:00:00Z","content":"prefix \\ud800 SecretSurrogate end"}\n'
    )
    raw_surr_bytes = raw_surr_line.encode('utf-8')
    surr_path.write_bytes(raw_surr_bytes)
    surr_cid = store.import_conversation(surr_path, fmt='antigravity', title='Surrogate Chat')['conversation']['conversation_id']
    assert store.read_conversation_bytes(surr_cid) == raw_surr_bytes
    store.link_conversation(surr_cid, [rec_surr])
    surr_turn_text = store.get_conversation_turns(rec_surr, surr_cid)['turns'][0]['text']
    assert surr_turn_text == '[non-UTF-8 escaped: prefix \\ud800 SecretSurrogate end]'
    sec_idx = surr_turn_text.index('\\ud800 SecretSurrogate')
    sec_len = len('\\ud800 SecretSurrogate')
    red_surr = store.redact_conversation_turn(
        rec_surr,
        conversation_id=surr_cid,
        turn_index=1,
        field='text',
        start=sec_idx,
        end=sec_idx + sec_len,
        reason='Sanitized surrogate span',
    )
    assert red_surr.details['span_sha256'] == span_sha256('\\ud800 SecretSurrogate')
    assert store.verify(rec_surr).valid is True
    exp_surr_html = store.export_html(rec_surr)
    exp_surr_md = store.export_markdown(rec_surr)
    exp_surr_html.encode('utf-8')
    exp_surr_md.encode('utf-8')
    assert 'SecretSurrogate' not in exp_surr_html
    assert 'SecretSurrogate' not in exp_surr_md

    # Validators reject unpaired surrogates cleanly with ValueError (never UnicodeEncodeError).
    with pytest.raises(ValueError, match='surrogate'):
        validate_entry_field_name('details.bad\ud800')
    with pytest.raises(ValueError, match='surrogate'):
        validate_turn_field_name('text\ud800')
    with pytest.raises(ValueError, match='surrogate'):
        validate_export_scope('scope\ud800')

    # Leading stray combining mark at start == 0 is redactable; mid-cluster start > 0 still rejected.
    assert validate_char_range(0, 1, '\u0301secret') == (0, 1)
    assert validate_char_range(0, 7, '\u0301secret') == (0, 7)
    with pytest.raises(ValueError, match='combining'):
        validate_char_range(1, 2, 'e\u0301x')

    # Fail-closed export_scope (bad string, explicit JSON null, empty string) and mismatched span_length
    # in _parse_active_redaction (never promotes corrupt scope to 'all').
    for bad_details in (
        {'export_scope': 'bad scope!'},
        {'export_scope': None},
        {'export_scope': ''},
        {'span_length': 999},
    ):
        fake_bad = SimpleNamespace(
            entry_id='wre_fake_bad_scope',
            seq=1,
            timestamp='2026-12-01T10:00:00+00:00',
            actor=Actor.user('Author'),
            category='record_event',
            entry_type='redaction',
            details={
                'target_kind': 'entry',
                'entry_id': manual.entry_id,
                'field': 'summary',
                'start': 0,
                'end': 3,
                'span_sha256': 'a' * 64,
                **bad_details,
            },
        )
        assert derive_redactions([fake_bad])['active'] == []  # type: ignore[list-item]

    # Direct store.append for redaction/redaction_removed is rejected up front;
    # build_entry still enforces strict redaction semantics directly.
    with pytest.raises(ValueError, match='cannot be recorded via append'):
        store.append(
            rec_id,
            actor=Actor.user('Author'),
            entry_type='redaction',
            summary='Bogus redaction without details.',
            details={},
        )
    with pytest.raises(ValueError, match='cannot be recorded via append'):
        store.append(
            rec_id,
            actor=Actor.user('Author'),
            entry_type='redaction_removed',
            summary='Bogus removal.',
            details={},
        )
    with pytest.raises(ValueError, match='target_kind'):
        build_entry(
            record_id=rec_id,
            seq=1,
            prev_hash='0' * 64,
            actor=Actor.user('Author'),
            entry_type='redaction',
            category='record_event',
            summary='Bogus redaction without details.',
            details={},
            producer='test',
        )
    valid_red_details = {
        'target_kind': 'entry',
        'entry_id': manual.entry_id,
        'field': 'summary',
        'start': 0,
        'end': 3,
        'span_length': 3,
        'span_sha256': 'b' * 64,
        'export_scope': 'all',
    }
    with pytest.raises(ValueError, match='record_event'):
        build_entry(
            record_id=rec_id,
            seq=1,
            prev_hash='0' * 64,
            actor=Actor.user('Author'),
            entry_type='redaction',
            category='author_work',
            summary='Wrong category redaction.',
            details=valid_red_details,
            producer='test',
        )
    with pytest.raises(ValueError, match='Invalid redaction identifier'):
        build_entry(
            record_id=rec_id,
            seq=1,
            prev_hash='0' * 64,
            actor=Actor.user('Author'),
            entry_type='redaction_removed',
            category='record_event',
            summary='Bogus removal.',
            details={},
            producer='test',
        )

    # Re-hashed tampered entry on disk with corrupt export_scope fails verify() closed.
    rec_tamper_sem = 'proj_edge_tamper_sem'
    e0 = store.append(
        rec_tamper_sem,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Valid note.',
    )
    log_file = tmp_path / 'work-records' / rec_tamper_sem / LOG_FILENAME
    head_file = tmp_path / 'work-records' / rec_tamper_sem / HEAD_FILENAME
    forged_body = {
        'schema_version': 1,
        'record_id': rec_tamper_sem,
        'seq': 2,
        'entry_id': 'wre_forged_bad_scope',
        'timestamp': '2026-12-01T11:00:00+00:00',
        'actor': {'kind': 'user', 'id': 'author', 'name': 'Author'},
        'producer': 'test',
        'category': 'record_event',
        'entry_type': 'redaction',
        'attestation': 'user_attested',
        'summary': 'Forged redaction.',
        'details': {**valid_red_details, 'entry_id': e0.entry_id, 'export_scope': 'bad scope!'},
        'prev_hash': e0.content_hash,
    }
    forged_hash = compute_content_hash(forged_body)
    forged_entry = {**forged_body, 'content_hash': forged_hash}
    with log_file.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(forged_entry, sort_keys=True, separators=(',', ':')) + '\n')
    head_body = {
        'schema_version': 1,
        'record_id': rec_tamper_sem,
        'entry_count': 2,
        'head_seq': 2,
        'head_hash': forged_hash,
        'updated_at': '2026-12-01T11:00:00+00:00',
    }
    head_file.write_text(json.dumps({**head_body, 'checkpoint_hash': compute_checkpoint_hash(head_body)}), encoding='utf-8')
    ver_forged = store.verify(rec_tamper_sem)
    assert ver_forged.valid is False
    assert ver_forged.status == 'tampered'


def test_delete_locking_fsync_writer_order_web_refresh_and_cli_corrupt_archive(tmp_path, monkeypatch, capsys):
    # 1. delete_record: allowlist rejection, O_NOFOLLOW read, directory fsync inside LOCK_EX,
    #    inode-pinned .lock retention, re-checked presence under lock, and pending.json-only support.
    store = WorkRecordStore(tmp_path / 'work-records')
    rec_id = 'proj_edge_delete_lock'
    store.append(
        rec_id,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Entry before safe deletion.',
    )
    rec_dir = tmp_path / 'work-records' / rec_id
    dir_stat = rec_dir.stat()
    lock_stat_before = (rec_dir / LOCK_FILENAME).stat()

    # Unexpected regular file in record_dir blocks deletion cleanly with zero unlinks!
    stray = rec_dir / 'stray_user_file.txt'
    stray.write_text('keep me', encoding='utf-8')
    with pytest.raises(ValueError, match='unexpected entry'):
        store.delete_record(rec_id, confirm=True)
    assert (rec_dir / LOG_FILENAME).exists()
    assert (rec_dir / HEAD_FILENAME).exists()
    assert stray.exists()
    stray.unlink()

    # Spy on fcntl.flock, os.fsync (inode-verified via os.fstat), and os.open (O_NOFOLLOW check).
    lock_held = False
    fsync_dir_inodes_under_lock: list[tuple[int, int]] = []
    nofollow_opened: list[Path] = []
    real_flock = fcntl.flock
    real_fsync = os.fsync
    real_open = os.open

    def spy_flock(fd: int, op: int) -> None:
        nonlocal lock_held
        real_flock(fd, op)
        if op == fcntl.LOCK_EX:
            lock_held = True
        elif op == fcntl.LOCK_UN:
            lock_held = False

    def spy_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if lock_held:
            fsync_dir_inodes_under_lock.append((st.st_dev, st.st_ino))
        real_fsync(fd)

    def spy_open(path, flags, *args, **kwargs):
        dir_fd = kwargs.get('dir_fd')
        is_log_open = Path(path) == rec_dir / LOG_FILENAME
        if not is_log_open and str(path) == LOG_FILENAME and dir_fd is not None:
            parent_st = os.fstat(dir_fd)
            is_log_open = (parent_st.st_dev, parent_st.st_ino) == (dir_stat.st_dev, dir_stat.st_ino)
        if is_log_open and getattr(os, 'O_NOFOLLOW', 0):
            assert (flags & os.O_NOFOLLOW) == os.O_NOFOLLOW
            nofollow_opened.append(rec_dir / LOG_FILENAME)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(fcntl, 'flock', spy_flock)
    monkeypatch.setattr(os, 'fsync', spy_fsync)
    monkeypatch.setattr(os, 'open', spy_open)

    deleted = store.delete_record(rec_id, confirm=True)
    assert deleted['deleted'] is True
    assert deleted['deleted_entry_count'] == 1
    assert (dir_stat.st_dev, dir_stat.st_ino) in fsync_dir_inodes_under_lock
    assert rec_dir / LOG_FILENAME in nofollow_opened
    assert not (rec_dir / LOG_FILENAME).exists()
    assert not (rec_dir / HEAD_FILENAME).exists()
    # .lock stays pinned to the exact same inode (never unlinked unlocked!).
    lock_stat_after = (rec_dir / LOCK_FILENAME).stat()
    assert (lock_stat_after.st_dev, lock_stat_after.st_ino) == (lock_stat_before.st_dev, lock_stat_before.st_ino)

    # Second deletion fails cleanly inside lock (never returns deleted=True with 0 entries).
    with pytest.raises(ValueError, match='no stored files to delete'):
        store.delete_record(rec_id, confirm=True)

    # pending.json-only dir is detected in inspect/list_record_ids and cleanly deletable!
    (rec_dir / PENDING_FILENAME).write_text('{"staged": true}\n', encoding='utf-8')
    assert store.inspect(rec_id)['has_record_files'] is True
    assert rec_id in store.list_record_ids()
    del_pending = store.delete_record(rec_id, confirm=True)
    assert del_pending['deleted'] is True
    assert not (rec_dir / PENDING_FILENAME).exists()
    assert store.inspect(rec_id)['has_record_files'] is False

    # Restore os/fcntl spies before running service/web/CLI tests.
    monkeypatch.undo()

    # 2. writer(lib.state) lock ordering in work_records.py: active INSIDE __enter__/__exit__
    #    before WorkRecordStore mutations execute.
    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Synthetic Term', title='Lock Order Course', retain_until='2099-12-31')
    project = lib.create_project(title='Lock Order Paper', course_id=course['id'])
    manual = lib.add_manual_ai_entry(
        project['id'],
        event_date='2026-12-01',
        tool='Notes Tool',
        description='Draft note with SecretLock12 inside.',
    )
    ag_path = tmp_path / 'lock_ag.jsonl'
    _write_synthetic_antigravity(ag_path)
    cid = lib.import_work_record_conversation(ag_path, project_ids=[project['id']])['conversation']['conversation_id']

    writer_active = False
    observed_locks: dict[str, bool] = {}
    real_writer = wr_mod.writer

    @contextlib.contextmanager
    def spy_writer(state):
        nonlocal writer_active
        with real_writer(state):
            writer_active = True
            try:
                yield
            finally:
                writer_active = False

    monkeypatch.setattr(wr_mod, 'writer', spy_writer)
    for method_name in ('redact_entry', 'redact_conversation_turn', 'remove_redaction', 'delete_record'):
        orig = getattr(WorkRecordStore, method_name)

        def make_wrapper(name, fn):
            def wrapped(self, *args, **kwargs):
                observed_locks[name] = writer_active
                return fn(self, *args, **kwargs)

            return wrapped

        monkeypatch.setattr(WorkRecordStore, method_name, make_wrapper(method_name, orig))

    idx = manual['details']['description'].index('SecretLock12')
    red = lib.redact_work_record_entry(
        project['id'],
        entry_id=manual['entry_id'],
        field='details.description',
        start=idx,
        end=idx + len('SecretLock12'),
    )
    lib.redact_work_record_conversation_turn(
        project['id'],
        conversation_id=cid,
        turn_index=1,
        field='text',
        start=0,
        end=4,
    )
    lib.remove_work_record_redaction(project['id'], red['entry_id'])
    lib.delete_work_record(
        project['id'],
        confirm=True,
        confirm_project_id=project['id'],
        acknowledge_retention_risk=True,
    )
    assert observed_locks == {
        'redact_entry': True,
        'redact_conversation_turn': True,
        'remove_redaction': True,
        'delete_record': True,
    }
    monkeypatch.undo()

    # 3. Post-commit web refresh error returns HTTP 200 with saved message + error warning + unavailable verification.
    web_lib = Library(tmp_path / 'books_web_refresh')
    web_course = web_lib.create_course(term='Synthetic Term', title='Refresh Course', retain_until='2099-12-31')
    web_proj = web_lib.create_project(title='Refresh Paper', course_id=web_course['id'])
    web_manual = web_lib.add_manual_ai_entry(
        web_proj['id'],
        event_date='2026-12-01',
        tool='Refresh Tool',
        description='Refresh check SecretRefresh99 here.',
    )
    app = create_app(web_lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        real_pwr = web_lib.project_work_record

        def fail_refresh(_pid):
            raise OSError('simulated post-commit refresh failure')

        monkeypatch.setattr(web_lib, 'project_work_record', fail_refresh)

        r_idx = web_manual['details']['description'].index('SecretRefresh99')
        resp_add = client.post(
            f'/api/ui/projects/{web_proj["id"]}/work-record/redactions',
            headers=headers,
            json={
                'fields': {
                    'target_kind': 'entry',
                    'entry_id': web_manual['entry_id'],
                    'field': 'details.description',
                    'start': str(r_idx),
                    'end': str(r_idx + len('SecretRefresh99')),
                    'reason': 'Refresh test',
                }
            },
        )
        assert resp_add.status_code == 200
        add_data = resp_add.json()['data']
        assert 'Recorded visible export redaction' in add_data['message']
        assert 'could not refresh' in add_data['error']
        assert add_data['work_record']['verification']['status'] == 'unavailable'
        assert add_data['work_record']['verification']['valid'] is None
        saved_rid = add_data['work_record']['entries'][0]['entry_id']

        resp_rem = client.post(
            f'/api/ui/projects/{web_proj["id"]}/work-record/redactions/remove',
            headers=headers,
            json={'fields': {'redaction_id': saved_rid}},
        )
        assert resp_rem.status_code == 200
        rem_data = resp_rem.json()['data']
        assert f'Removed export redaction {saved_rid}' in rem_data['message']
        assert 'could not refresh' in rem_data['error']
        assert rem_data['work_record']['verification']['status'] == 'unavailable'

        resp_del = client.post(
            f'/api/ui/projects/{web_proj["id"]}/work-record/delete',
            headers=headers,
            json={
                'fields': {
                    'confirm': 'true',
                    'confirm_project_id': web_proj['id'],
                    'acknowledge_retention_risk': 'true',
                }
            },
        )
        assert resp_del.status_code == 200
        del_data = resp_del.json()['data']
        assert 'Deleted Project work record' in del_data['message']
        assert 'could not refresh' in del_data['error']
        assert del_data['work_record']['verification']['status'] == 'unavailable'

        # Verify underlying writes + deletion actually committed durably!
        monkeypatch.setattr(web_lib, 'project_work_record', real_pwr)
        assert web_lib.project_work_record(web_proj['id'])['has_record_files'] is False

    # 4. CLI `delete --confirm-delete` succeeds even when `_conversations/` metadata is corrupt!
    cli_root = tmp_path / 'books_cli_corrupt'
    cli_course = _run_cli(
        cli_root,
        'course',
        'create',
        '--term',
        'Synthetic Term',
        '--title',
        'Corrupt Archive Seminar',
        '--retain-until',
        '2099-12-31',
    )
    cli_proj = _run_cli(cli_root, 'project', 'create', '--title', 'Resilient Paper', '--course', cli_course['id'])
    cli_ag = tmp_path / 'cli_corrupt_ag.jsonl'
    _write_synthetic_antigravity(cli_ag)
    cli_imp = _run_cli(cli_root, 'work-record', 'import-conversation', cli_proj['id'], '--file', str(cli_ag))
    cli_cid = cli_imp['conversation']['conversation_id']
    meta_path = (
        cli_root / '.library' / WORK_RECORDS_DIRNAME / CONVERSATIONS_DIRNAME / cli_cid / CONVERSATION_META_FILENAME
    )
    meta_path.write_bytes(b'{corrupt json')

    monkeypatch.setattr(sys.stdin, 'isatty', lambda: False)
    code_del, out_del, _ = _cli_main(
        monkeypatch,
        capsys,
        cli_root,
        'work-record',
        'delete',
        cli_proj['id'],
        '--confirm-delete',
        cli_proj['id'],
        '--acknowledge-retention-risk',
        '--json',
    )
    assert code_del == 0
    del_payload = json.loads(out_del)
    assert del_payload['deleted'] is True
    assert del_payload['archived_conversations_retained'] is True


def test_pending_recovery_on_redactions_governance_retain_until_fifo_and_corrupt_export_parity(tmp_path):
    store = WorkRecordStore(tmp_path / 'work-records')

    # 1. Staged pending.json short-write recovers cleanly before redact_entry,
    #    redact_conversation_turn, and remove_redaction.
    rec_id = 'proj_pending_redaction_recovery'
    first = store.add_manual_ai_entry(
        rec_id,
        event_date='2026-12-01',
        tool='NotesTool',
        description='Initial entry before crash.',
    )
    rec_dir = tmp_path / 'work-records' / rec_id
    staged_entry = build_entry(
        record_id=rec_id,
        seq=2,
        prev_hash=first.content_hash,
        actor=Actor.user('Author'),
        entry_type='manual_ai_entry',
        category='ai_assistance',
        attestation='user_attested',
        producer='test',
        summary='NotesTool (2026-12-02): Second entry SecretPending77.',
        details={
            'event_date': '2026-12-02',
            'tool': 'NotesTool',
            'description': 'Second entry SecretPending77.',
            'attested_by': 'Author',
            'verified_by_library': False,
        },
    )
    pending_payload = build_pending(
        record_id=rec_id,
        expected_entry_count=1,
        expected_head_seq=1,
        expected_head_hash=first.content_hash,
        entry=staged_entry,
    )
    (rec_dir / PENDING_FILENAME).write_text(json.dumps(pending_payload), encoding='utf-8')
    staged_line = (canonical_json(staged_entry.to_dict()) + '\n').encode('utf-8')
    with (rec_dir / LOG_FILENAME).open('ab') as log_stream:
        log_stream.write(staged_line[:18])

    idx = staged_entry.details['description'].index('SecretPending77')
    red = store.redact_entry(
        rec_id,
        entry_id=staged_entry.entry_id,
        field='details.description',
        start=idx,
        end=idx + len('SecretPending77'),
        reason='Recovered pending target',
    )
    assert red.seq == 3
    assert not (rec_dir / PENDING_FILENAME).exists()
    ver_after_red = store.verify(rec_id)
    assert ver_after_red.valid is True
    assert ver_after_red.entry_count == 3
    assert 'SecretPending77' not in store.export_html(rec_id)

    # Simulate another staged pending entry before remove_redaction.
    staged_note = build_entry(
        record_id=rec_id,
        seq=4,
        prev_hash=red.content_hash,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        producer='test',
        summary='Recovered before removal.',
    )
    pending_note = build_pending(
        record_id=rec_id,
        expected_entry_count=3,
        expected_head_seq=3,
        expected_head_hash=red.content_hash,
        entry=staged_note,
    )
    (rec_dir / PENDING_FILENAME).write_text(json.dumps(pending_note), encoding='utf-8')
    with (rec_dir / LOG_FILENAME).open('ab') as log_stream:
        log_stream.write((canonical_json(staged_note.to_dict()) + '\n').encode('utf-8'))

    removed = store.remove_redaction(rec_id, red.entry_id, reason='Recovered removal')
    assert removed.seq == 5
    assert not (rec_dir / PENDING_FILENAME).exists()
    assert store.verify(rec_id).valid is True
    assert store.verify(rec_id).entry_count == 5

    # 2. FIFO inside a record directory is rejected immediately without blocking.
    if hasattr(os, 'mkfifo'):
        rec_fifo = 'proj_fifo_guard'
        store.append(
            rec_fifo,
            actor=Actor.user('Author'),
            entry_type='author_note',
            category='author_work',
            summary='Before FIFO check.',
        )
        fifo_dir = tmp_path / 'work-records' / rec_fifo
        fifo_path = fifo_dir / LOG_FILENAME
        fifo_path.unlink()
        os.mkfifo(fifo_path)
        with pytest.raises(ValueError, match='unexpected non-file|ordinary file'):
            store.delete_record(rec_fifo, confirm=True)
        fifo_path.unlink()

    # 3. Export with an active entry redaction AND an unparseable/corrupt linked conversation archive
    #    reconciles verification to valid=False (tampered) while excluding the unrendered turn redaction.
    rec_corrupt_conv = 'proj_export_corrupt_conv'
    ag_path = tmp_path / 'corrupt_parity_ag.jsonl'
    _write_synthetic_antigravity(ag_path)
    conv_id = store.import_conversation(ag_path, title='Integrity Parity Chat')['conversation']['conversation_id']
    store.link_conversation(conv_id, [rec_corrupt_conv])
    m_entry = store.add_manual_ai_entry(
        rec_corrupt_conv,
        event_date='2026-12-01',
        tool='ParityTool',
        description='Keep EntrySecret44 hidden even if archive fails.',
    )
    e_idx = m_entry.details['description'].index('EntrySecret44')
    store.redact_entry(
        rec_corrupt_conv,
        entry_id=m_entry.entry_id,
        field='details.description',
        start=e_idx,
        end=e_idx + len('EntrySecret44'),
        reason='Entry hidden',
    )
    t_text = 'Help me compare lantern motifs. Private callback: 555-0142 for later.'
    t_idx = t_text.index('555-0142')
    store.redact_conversation_turn(
        rec_corrupt_conv,
        conversation_id=conv_id,
        turn_index=1,
        field='text',
        start=t_idx,
        end=t_idx + len('555-0142'),
        reason='Turn hidden',
    )
    # Tamper with archived raw bytes so archive verification fails.
    raw_conv_path = (
        tmp_path / 'work-records' / CONVERSATIONS_DIRNAME / conv_id / CONVERSATION_RAW_FILENAME
    )
    raw_conv_path.write_bytes(b'corrupted transcript bytes\n')

    exp_corrupt = store.export(rec_corrupt_conv, fmt='html')
    assert exp_corrupt['verification']['valid'] is False
    assert exp_corrupt['verification']['status'] == 'tampered'
    assert exp_corrupt['active_redaction_count'] == 1
    assert 'EntrySecret44' not in exp_corrupt['content']
    assert 'Integrity warning' in exp_corrupt['content']
    with pytest.raises(WorkRecordIntegrityError):
        store.get_conversation_turns(rec_corrupt_conv, conv_id)

    # 4. Atomic retain_until update alongside governed work-record toggle, set_project_work_record
    #    retention snapshot parity, and stale work_record_pending_event cleanup on delete_project_work_record.
    lib = Library(tmp_path / 'books_gov')
    course = lib.create_course(term='Synthetic Term', title='Governance Course', retain_until='2099-06-30')
    proj = lib.create_project(title='Gov Paper', course_id=course['id'])
    toggled = lib.set_project_work_record(proj['id'], enabled=False)
    assert toggled['work_record']['retention']['window_state'] == 'active'
    assert toggled['work_record']['retention']['retain_until'] == '2099-06-30'

    updated = lib.update_project(
        proj['id'],
        work_record_enabled=True,
        retain_until='2099-12-15',
    )
    assert updated['work_record_enabled'] is True
    assert updated['retain_until'] == '2099-12-15'
    assert updated['effective_retain_until'] == '2099-12-15'
    assert updated['retain_until_source'] == 'project'

    # Inject a stale work_record_pending_event in projects.json, then explicitly delete the work record:
    # delete_project_work_record must clear the stale pending event so subsequent updates NEVER resurrect it!
    projects_path = lib.state / 'projects.json'
    raw_projects = json.loads(projects_path.read_text(encoding='utf-8'))
    raw_projects['projects'][proj['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_stale_pending_evt',
        'entry_type': 'work_record_disabled',
        'producer': 'test',
        'summary': 'Stale pending pause.',
        'details': {'enabled': False, 'retained': True},
        'target_updates': {'work_record_enabled': False},
    }
    projects_path.write_text(json.dumps(raw_projects, indent=2), encoding='utf-8')

    lib.delete_work_record(
        proj['id'],
        confirm=True,
        confirm_project_id=proj['id'],
        acknowledge_retention_risk=True,
    )
    after_del_projects = json.loads(projects_path.read_text(encoding='utf-8'))
    assert after_del_projects['projects'][proj['id']].get('work_record_pending_event') is None

    # Subsequent metadata update must NOT recreate the deleted work record!
    lib.update_project(proj['id'], title='Gov Paper Renamed')
    after_rename_wr = lib.project_work_record(proj['id'])
    assert after_rename_wr['has_record_files'] is False
    assert after_rename_wr['verification']['entry_count'] == 0

    # 5. Strict ASCII YYYY-MM-DD date validation (rejects basic ISO, non-ASCII digits, and lone surrogates).
    for bad_date in ('20261201', '2026-W01-1', '٢٠٢٦-١٢-٠١', '2026-12-01\ud800'):
        with pytest.raises(ValueError, match='YYYY-MM-DD|surrogate'):
            lib.create_course(term='Synthetic Term', title='Bad Date Course', retain_until=bad_date)
        with pytest.raises(ValueError, match='YYYY-MM-DD|surrogate'):
            evaluate_work_record_retention({
                'parent_type': 'course',
                'effective_retain_until': bad_date,
                'retain_until_source': 'course',
            })


def test_post_save_refresh_fallback_shape_and_markdown_blockquote_entity_escaping(tmp_path, monkeypatch):
    # 1. Multiline Manual AI description and author detail escape '&' before '<' and '>' in Markdown blockquotes
    #    so literal HTML character references stay literal under CommonMark renderers.
    store = WorkRecordStore(tmp_path / 'work-records-md')
    rec_id = 'proj_md_entity_escape'
    multiline_payload = 'Line 1: A & B &amp; &lt;script&gt; &#60;b&#62; <script>\nLine 2: <img src=x> &quot;quote&quot;'
    store.add_manual_ai_entry(
        rec_id,
        event_date='2026-12-01',
        tool='NotesTool',
        description=multiline_payload,
    )
    store.append(
        rec_id,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Author multiline entity note',
        details={'notes': 'Row 1: &lt;em&gt; & <tag>\nRow 2: &amp; plain'},
    )
    md = store.export_markdown(rec_id)
    assert '> Line 1: A &amp; B &amp;amp; &amp;lt;script&amp;gt; &amp;#60;b&amp;#62; &lt;script&gt;' in md
    assert '> Line 2: &lt;img src=x&gt; &amp;quot;quote&amp;quot;' in md
    assert '> Row 1: &amp;lt;em&amp;gt; &amp; &lt;tag&gt;' in md
    assert '> Row 2: &amp;amp; plain' in md
    assert '<script>' not in md
    assert '<img src=x>' not in md

    # 2. Post-commit refresh failure in render_after_saved returns HTTP 200 with empty export_scopes
    #    (never duplicating the built-in global 'all' scope) and explicit unavailable fallback fields.
    lib = Library(tmp_path / 'books_refresh_fallback')
    project = lib.create_project(title='Refresh Fallback Project', work_record_enabled=True)
    manual = lib.add_manual_ai_entry(
        project['id'],
        event_date='2026-12-01',
        tool='NotesTool',
        description='Hide FallbackSecret12 cleanly on refresh failure.',
    )

    def _boom(_project_id: str):
        raise RuntimeError('Simulated post-commit refresh failure')

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        monkeypatch.setattr(lib, 'project_work_record', _boom)
        idx = manual['details']['description'].index('FallbackSecret12')
        resp = client.post(
            f'/api/ui/projects/{project["id"]}/work-record/redactions',
            headers=headers,
            json={
                'fields': {
                    'target_kind': 'entry',
                    'entry_id': manual['entry_id'],
                    'field': 'details.description',
                    'start': str(idx),
                    'end': str(idx + len('FallbackSecret12')),
                    'export_scope': 'all',
                    'reason': 'Fallback test',
                }
            },
        )
        assert resp.status_code == 200
        body = resp.json()['data']
        assert 'could not refresh work record entries' in body['error']
        wr = body['work_record']
        assert wr['verification'] == {'valid': None, 'status': 'unavailable', 'issues': []}
        assert wr['export_scopes'] == []
        assert wr['has_record_files'] is False
        assert wr['retention'] == {}
        assert wr['redactions'] == []
        assert len(wr['entries']) == 1
        assert wr['entries'][0]['entry_type'] == 'redaction'


def test_reserved_redaction_entry_types_pending_activities_cleanup_dir_ready_tool_surrogate_and_openapi(tmp_path):
    from book_library.work_record.store import DIR_READY_FILENAME
    from book_library.work_records import pending_activities_path, record_project_activity

    # 1. Reserved redaction entry types are rejected in generic activity/entry APIs.
    lib = Library(tmp_path / 'books_hardening')
    course = lib.create_course(term='Synthetic Term', title='Hardening Seminar', retain_until='2099-12-31')
    project = lib.create_project(title='Hardening Essay', course_id=course['id'])
    for reserved_type in ('redaction', 'redaction_removed'):
        with pytest.raises(ValueError, match='redact or unredact'):
            lib.record_work_entry(
                project['id'],
                actor=Actor.user('Author'),
                entry_type=reserved_type,
                summary='Forged redaction',
                category='record_event',
            )
        with pytest.raises(ValueError, match='redact or unredact'):
            record_project_activity(
                lib,
                project['id'],
                actor=Actor.user('Author'),
                entry_type=reserved_type,
                summary='Forged activity redaction',
                category='record_event',
            )

    # 2. Deleting a work record removes .dir-ready-backed records cleanly while retaining
    #    .lock and .dir-ready AND clearing stale .pending-activities.<project_id>.json so
    #    later operations never resurrect the deleted record!
    lib.add_manual_ai_entry(
        project['id'],
        event_date='2026-12-01',
        tool='NotesTool',
        description='Entry before deletion with pending activity journal.',
    )
    rec_dir = lib.state / 'work-records' / project['id']
    assert (rec_dir / DIR_READY_FILENAME).is_file()
    pending_act = pending_activities_path(lib, project['id'])
    pending_act.write_text(
        json.dumps({
            'schema_version': 1,
            'items': [{
                'kind': 'usage',
                'project_id': project['id'],
                'entry_id': 'wre_stale_pending_act_1',
                'entry_type': 'author_action',
                'summary': 'Stale pending usage entry.',
                'category': 'author_work',
                'details': {},
                'actor': Actor.user('Author').to_dict(),
                'producer': 'reading_room',
                'attestation': 'system_recorded',
                'timestamp': '2026-12-01T12:00:00+00:00',
            }],
        }),
        encoding='utf-8',
    )
    assert pending_act.is_file()

    # Symlinked .dir-ready must fail closed with zero partial deletion!
    orig_ready_bytes = (rec_dir / DIR_READY_FILENAME).read_bytes()
    (rec_dir / DIR_READY_FILENAME).unlink()
    outside = tmp_path / 'outside_ready.json'
    outside.write_bytes(orig_ready_bytes)
    (rec_dir / DIR_READY_FILENAME).symlink_to(outside)
    with pytest.raises(ValueError, match='unexpected non-file|ordinary file'):
        lib.delete_work_record(
            project['id'],
            confirm=True,
            confirm_project_id=project['id'],
            acknowledge_retention_risk=True,
        )
    assert (rec_dir / LOG_FILENAME).is_file()
    (rec_dir / DIR_READY_FILENAME).unlink()
    (rec_dir / DIR_READY_FILENAME).write_bytes(orig_ready_bytes)

    deleted = lib.delete_work_record(
        project['id'],
        confirm=True,
        confirm_project_id=project['id'],
        acknowledge_retention_risk=True,
    )
    assert deleted['deleted'] is True
    assert not (rec_dir / LOG_FILENAME).exists()
    assert not (rec_dir / HEAD_FILENAME).exists()
    assert (rec_dir / LOCK_FILENAME).is_file()
    assert (rec_dir / DIR_READY_FILENAME).is_file()
    assert not pending_act.exists()

    # Subsequent metadata update must NOT resurrect any entry from the cleared pending-activities file!
    lib.update_project(project['id'], title='Hardening Essay Renamed')
    wr_after = lib.project_work_record(project['id'])
    assert wr_after['has_record_files'] is False
    assert wr_after['verification']['entry_count'] == 0

    # 3. Conversation tool-call arguments containing a lone UTF-16 surrogate redact and export
    #    cleanly using canonical dumps_export_json formatting across validation and export.
    store = WorkRecordStore(tmp_path / 'work-records-tool-surr')
    rec_tool = 'proj_tool_surr'
    tool_surr_path = tmp_path / 'ag_tool_surr.jsonl'
    tool_surr_line = (
        '{"step_index":0,"type":"PLANNER_RESPONSE","source":"MODEL","status":"DONE",'
        '"created_at":"2026-12-01T10:00:00Z","content":"Tool step.",'
        '"tool_calls":[{"name":"search","call_id":"tc_1","args":{"query":"bad \\ud800 SecretToolArg99"}}]}\n'
    )
    tool_surr_path.write_bytes(tool_surr_line.encode('utf-8'))
    tc_cid = store.import_conversation(tool_surr_path, fmt='antigravity', title='Tool Surr')['conversation']['conversation_id']
    store.link_conversation(tc_cid, [rec_tool])
    args_text = store.get_conversation_turns(rec_tool, tc_cid)['turns'][0]['tool_calls'][0]['args_text']
    assert 'SecretToolArg99' in args_text
    assert '\\ud800' in args_text
    a_idx = args_text.index('SecretToolArg99')
    store.redact_conversation_turn(
        rec_tool,
        conversation_id=tc_cid,
        turn_index=1,
        field='tool_call.0.args',
        start=a_idx,
        end=a_idx + len('SecretToolArg99'),
        reason='Hide surrogate tool arg',
    )
    html_tool = store.export_html(rec_tool)
    md_tool = store.export_markdown(rec_tool)
    html_tool.encode('utf-8')
    md_tool.encode('utf-8')
    assert 'SecretToolArg99' not in html_tool
    assert 'SecretToolArg99' not in md_tool
    assert '[Redacted by Author: Hide surrogate tool arg]' in html_tool
    assert '[Redacted by Author: Hide surrogate tool arg]' in md_tool

    # 4. OpenAPI schema symmetry: zero phantom 422s and complete error status codes on primary & UI alias routes.
    app = create_app(lib, enable_intake_worker=False)
    schema = app.openapi()
    paths = schema['paths']
    turns_op = paths['/api/projects/{project_id}/work-record/conversations/{conversation_id}/turns']['get']
    assert '422' not in turns_op['responses']
    assert {'200', '400', '404', '409'}.issubset(turns_op['responses'].keys())
    for suffix in ('redactions', 'redactions/remove', 'delete'):
        primary_op = paths[f'/projects/{{project_id}}/work-record/{suffix}']['post']
        ui_op = paths[f'/api/ui/projects/{{project_id}}/work-record/{suffix}']['post']
        assert '422' not in primary_op['responses']
        assert '422' not in ui_op['responses']
        for code in ('400', '403', '404', '409', '413', '415'):
            assert code in primary_op['responses'], f'Missing {code} on primary {suffix}'
            assert code in ui_op['responses'], f'Missing {code} on UI alias {suffix}'


def test_deletion_generation_blocks_retry_resurrection_and_preserves_curation(tmp_path):
    """Deleting a work record advances its generation so historical retries never resurrect entries."""
    root = tmp_path / 'books_gen_guard'
    source = docx(root / 'Fixture' / 'GenSource.docx', [('Heading1', 'Chapter 1'), 'Lantern notes.'])
    lib = seed(root, [{'title': 'Generation Source', 'author': 'A. Writer', 'paths': [source]}])
    work = lib.books()[0]
    unit_id = next(n['unit_id'] for n in lib.contents(work['id'])['nodes'] if n.get('unit_id'))
    proj = lib.create_project(title='Generation Guard Essay', work_record_enabled=True)

    # 1. Commit usage, annotation, and guided-review operations with durable request_ids.
    usage_payload = {
        'unit_id': unit_id,
        'target_scope': 'unit',
        'target_id': unit_id,
        'kind': 'used',
        'project_id': proj['id'],
        'notes': 'Primary usage note',
        'evidence': 'Explicit author usage note',
        'request_id': 'req_gen_use_1',
    }
    usage_res = lib.record_usage(usage_payload)
    assert usage_res['work_record_entry']['entry_type'] == 'author_note'

    ann_data = {
        'field': 'bibliography',
        'value': {'publisher': 'Synthetic Press'},
        'status': 'confirmed',
        'evidence': 'Title page',
    }
    ann_res = lib.annotate(
        work['id'],
        ann_data,
        request_id='req_gen_ann_1',
        project_id=proj['id'],
    )
    assert ann_res['work_record_entry']['entry_type'] == 'citation_verified'

    draft = lib.review_draft(work['id'])
    ctx = lib.review_context(work['id'])
    lib.save_review_draft(
        work['id'],
        {
            'bibliography.year': {
                'value': '2026',
                'evidence': 'Colophon check',
                'verified': True,
            }
        },
        revision=ctx['revision'],
        expected_version=draft['version'],
    )
    rev_res = lib.apply_review(
        work['id'],
        ['bibliography.year'],
        revision=ctx['revision'],
        expected_version=draft['version'] + 1,
        request_id='req_gen_rev_1',
        project_id=proj['id'],
        producer='reading_room_ui',
    )
    assert rev_res['work_record_entry']['entry_type'] == 'citation_verified'

    # 2. Explicitly delete the project's work record (keeping the review draft receipt intact first).
    deleted = lib.delete_work_record(
        proj['id'],
        confirm=True,
        confirm_project_id=proj['id'],
    )
    assert deleted['deleted'] is True

    projects_raw = json.loads((lib.state / 'projects.json').read_text(encoding='utf-8'))
    assert projects_raw['projects'][proj['id']]['work_record_generation'] == 1
    assert 'work_record_generation' not in lib.project(proj['id'])

    # 3a. Replaying apply_review while the cached draft receipt is STILL intact must return duplicate
    #     WITHOUT the deleted work_record_entry.
    rev_cached_replay = lib.apply_review(
        work['id'],
        ['bibliography.year'],
        revision=ctx['revision'],
        expected_version=draft['version'] + 1,
        request_id='req_gen_rev_1',
        project_id=proj['id'],
        producer='reading_room_ui',
    )
    assert rev_cached_replay['duplicate'] is True
    assert 'work_record_entry' not in rev_cached_replay

    # Strip the review draft receipt so the next replay also exercises the curation recovery (prior) branch.
    draft_path = lib.state / 'reviews' / f"{work['id']}.json"
    raw_draft = json.loads(draft_path.read_text(encoding='utf-8'))
    raw_draft['applications'] = []
    draft_path.write_text(json.dumps(raw_draft, indent=2), encoding='utf-8')

    # 3b. Replaying all three historical request_ids returns duplicates WITHOUT resurrecting entries.
    use_replay = lib.record_usage(usage_payload)
    assert use_replay['duplicate'] is True
    assert 'work_record_entry' not in use_replay

    use_recover = lib.recover_target_usage_request(
        'unit',
        unit_id,
        {
            'kind': 'used',
            'purpose': '',
            'project': '',
            'notes': 'Primary usage note',
            'evidence': 'Explicit author usage note',
            'destination': '',
            'locator': None,
            'request_id': 'req_gen_use_1',
        },
    )
    assert use_recover is not None and use_recover['duplicate'] is True
    assert 'work_record_entry' not in use_recover

    ann_replay = lib.annotate(
        work['id'],
        ann_data,
        request_id='req_gen_ann_1',
        project_id=proj['id'],
    )
    assert ann_replay['duplicate'] is True
    assert 'work_record_entry' not in ann_replay

    ann_recover = lib.recover_annotation_request(
        work['id'],
        'req_gen_ann_1',
        field='bibliography',
        submitted_patch={'publisher': 'Synthetic Press'},
        evidence='Title page',
    )
    assert ann_recover is not None and ann_recover['duplicate'] is True
    assert 'work_record_entry' not in ann_recover

    rev_replay = lib.apply_review(
        work['id'],
        ['bibliography.year'],
        revision=ctx['revision'],
        expected_version=draft['version'] + 1,
        request_id='req_gen_rev_1',
        project_id=proj['id'],
        producer='reading_room_ui',
    )
    assert rev_replay['duplicate'] is True
    assert 'work_record_entry' not in rev_replay

    # Work record remains completely empty while durable curation/usage records stay intact.
    wr_after = lib.project_work_record(proj['id'])
    assert wr_after['has_record_files'] is False
    assert wr_after['verification']['entry_count'] == 0
    assert len(lib.usage(project_id=proj['id'])) == 1
    assert any(e.get('request_id') == 'req_gen_ann_1' for e in lib._curation())

    # 4. New generation-1 activity records cleanly, recovers within generation 1,
    #    and is blocked after a second deletion advances generation to 2.
    gen1_payload = {
        'unit_id': unit_id,
        'target_scope': 'unit',
        'target_id': unit_id,
        'kind': 'used',
        'project_id': proj['id'],
        'notes': 'Second-generation note',
        'evidence': 'Second-generation evidence',
        'request_id': 'req_gen_use_2',
    }
    gen1_use = lib.record_usage(gen1_payload)
    assert gen1_use['work_record_entry']['entry_type'] == 'author_note'
    usage_rows = [json.loads(line) for line in (lib.state / 'usage.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
    gen1_row = next(r for r in usage_rows if r.get('request_id') == 'req_gen_use_2')
    assert gen1_row['work_record_decision']['work_record_generation'] == 1

    lib.delete_work_record(proj['id'], confirm=True, confirm_project_id=proj['id'])
    projects_raw_2 = json.loads((lib.state / 'projects.json').read_text(encoding='utf-8'))
    assert projects_raw_2['projects'][proj['id']]['work_record_generation'] == 2
    gen1_replay = lib.record_usage(gen1_payload)
    assert gen1_replay['duplicate'] is True
    assert 'work_record_entry' not in gen1_replay
    assert lib.project_work_record(proj['id'])['has_record_files'] is False


def test_tampered_chain_withholds_export_content_and_hides_span_sha256(tmp_path):
    """Exports exclude unsalted span digests and withhold all bodies when the entry chain is tampered."""
    store = WorkRecordStore(tmp_path / 'work-records-tamper-export')
    rec_id = 'proj_tamper_withhold'
    manual = store.add_manual_ai_entry(
        rec_id,
        event_date='2026-12-01',
        tool='SecretToolName42',
        description='Checked outline. Private token TopSecretNote42 inside.',
    )
    author_entry = store.append(
        rec_id,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Author reflection containing AuthorSecret88.',
        details={'notes': 'Detailed private AuthorSecret88.'},
    )
    ag_path = tmp_path / 'ag_withhold.jsonl'
    _write_synthetic_antigravity(ag_path)
    cid = store.import_conversation(ag_path, title='Secret Chat Title')['conversation']['conversation_id']
    store.link_conversation(cid, [rec_id])

    desc = manual.details['description']
    sec_start = desc.index('TopSecretNote42')
    red_entry = store.redact_entry(
        rec_id,
        entry_id=manual.entry_id,
        field='details.description',
        start=sec_start,
        end=sec_start + len('TopSecretNote42'),
        reason='Hide private token',
    )
    turn_text = 'Help me compare lantern motifs. Private callback: 555-0142 for later.'
    p_start = turn_text.index('555-0142')
    red_turn = store.redact_conversation_turn(
        rec_id,
        conversation_id=cid,
        turn_index=1,
        field='text',
        start=p_start,
        end=p_start + len('555-0142'),
        reason='Hide callback',
    )

    # Valid export: span_sha256 remains in private inspect/chain, but NEVER appears in shared exports.
    entry_digest = red_entry.details['span_sha256']
    turn_digest = red_turn.details['span_sha256']
    inspected = store.inspect(rec_id)
    assert {r['span_sha256'] for r in inspected['redactions']} == {entry_digest, turn_digest}

    valid_html = store.export(rec_id, fmt='html')
    valid_md = store.export(rec_id, fmt='markdown')
    assert valid_html['active_redaction_count'] == 2
    assert valid_md['active_redaction_count'] == 2
    for rendered in (valid_html['content'], valid_md['content']):
        assert entry_digest not in rendered
        assert turn_digest not in rendered
        assert 'span_sha256' not in rendered
        assert 'TopSecretNote42' not in rendered
        assert '555-0142' not in rendered
        assert 'AuthorSecret88' in rendered

    # Archive-only corruption keeps intact entry chain redacted and suppresses only the corrupt archive.
    raw_conv_path = tmp_path / 'work-records-tamper-export' / CONVERSATIONS_DIRNAME / cid / CONVERSATION_RAW_FILENAME
    orig_conv_bytes = raw_conv_path.read_bytes()
    raw_conv_path.write_bytes(orig_conv_bytes + b'corrupt')
    arch_html = store.export(rec_id, fmt='html')
    arch_md = store.export(rec_id, fmt='markdown')
    assert 'Integrity warning:' in arch_html['content']
    assert 'Integrity warning:' in arch_md['content']
    assert 'TopSecretNote42' not in arch_html['content']
    assert 'TopSecretNote42' not in arch_md['content']
    assert '555-0142' not in arch_html['content']
    assert '555-0142' not in arch_md['content']
    assert 'AuthorSecret88' in arch_html['content']
    raw_conv_path.write_bytes(orig_conv_bytes)

    # Entry-chain truncation attack dropping the redaction entries must withhold ALL entry & transcript bodies.
    log_path = tmp_path / 'work-records-tamper-export' / rec_id / LOG_FILENAME
    lines = log_path.read_text(encoding='utf-8').splitlines(keepends=True)
    # Keep entries before the redactions (manual, author_entry, link_conversation), dropping the 2 redactions.
    log_path.write_text(''.join(lines[:-2]), encoding='utf-8')
    verification = store.verify(rec_id)
    assert verification.valid is False
    assert verification.status == 'tampered'

    tampered_html = store.export(rec_id, fmt='html')
    tampered_md = store.export(rec_id, fmt='markdown')
    assert tampered_html['active_redaction_count'] == 0
    assert tampered_md['active_redaction_count'] == 0
    for rendered in (tampered_html['content'], tampered_md['content']):
        assert 'Integrity warning:' in rendered
        assert 'withheld' in rendered.lower()
        assert 'TopSecretNote42' not in rendered
        assert 'SecretToolName42' not in rendered
        assert 'AuthorSecret88' not in rendered
        assert '555-0142' not in rendered
        assert 'Help me compare lantern motifs' not in rendered
    assert 'id="entry-1"' in tampered_html['content']
    assert 'id="entry-2"' in tampered_html['content']
    assert author_entry.entry_id in tampered_html['content']


def test_detail_redactions_project_into_library_activity_summaries(tmp_path):
    """Redacting detail fields also masks derived text in real library-generated activity summaries."""
    root = tmp_path / 'books_summary_proj'
    source = docx(
        root / 'Fixture' / 'ProjSource.docx',
        [('Heading1', 'HiddenUnitHeading88'), 'Passage text about copper lanterns.'],
    )
    lib = seed(
        root,
        [{'title': 'HiddenWorkTitle77', 'author': 'A. Writer', 'paths': [source]}],
    )
    work = lib.books()[0]
    unit_id = next(n['unit_id'] for n in lib.contents(work['id'])['nodes'] if n.get('unit_id'))
    passage_id = lib.search('copper lanterns', engine='exact')['direct'][0]['id']
    proj = lib.create_project(title='Summary Projection Essay', work_record_enabled=True)
    wr_store = wr_mod.work_record_store(lib)

    # 1. Generate real library activity entries across reading, quotation, usage, annotation, review, and manual AI.
    read_entry = lib.mark_read(proj['id'], unit_id=unit_id, note='Finished chapter')['entry']
    quote_entry = lib.record_quotation_verification(
        proj['id'],
        passage_id=passage_id,
        locator={'type': 'page', 'value': 'SecretLoc42', 'verified': True, 'evidence': 'Checked print copy.'},
        note='Checked wording',
    )['entry']
    usage_entry = lib.record_usage(
        {
            'unit_id': unit_id,
            'target_scope': 'unit',
            'target_id': unit_id,
            'kind': 'used',
            'project_id': proj['id'],
            'locator': {'type': 'page', 'value': 'UseLoc99', 'verified': True, 'evidence': 'Checked print copy.'},
            'notes': 'Draft use note',
            'evidence': 'Draft evidence',
        }
    )['work_record_entry']
    ann_entry = lib.annotate(
        work['id'],
        {
            'field': 'title',
            'value': 'HiddenConfirmedTitle66',
            'status': 'confirmed',
            'evidence': 'Checked cover',
        },
        project_id=proj['id'],
    )['work_record_entry']
    manual_entry = lib.add_manual_ai_entry(
        proj['id'],
        event_date='2026-12-01',
        tool='HiddenManualTool55',
        description='Draft check using tool.',
    )

    # 2. Also test MAX_SUMMARY truncation across a redacted detail span on a reading_marked template.
    long_title = 'Prefix ' + ('X' * 980) + ' TruncSecretTail'
    trunc_summary = wr_mod._clip_line(f'Marked reading unit as read: “Unit” in {long_title}.')
    assert trunc_summary.endswith('…')
    trunc_entry = wr_store.append(
        proj['id'],
        actor=Actor.user('Author'),
        entry_type='reading_marked',
        category='author_work',
        summary=trunc_summary,
        details={'scope': 'unit', 'unit_title': 'Unit', 'work_title': long_title},
    )

    # Redact ONLY the detail fields (never the summary field directly) for every entry!
    targets = [
        (read_entry['entry_id'], read_entry['details'], 'work_title', 'HiddenWorkTitle77'),
        (read_entry['entry_id'], read_entry['details'], 'unit_title', 'HiddenUnitHeading88'),
        (read_entry['entry_id'], read_entry['details'], 'locator', 'HiddenUnitHeading88'),
        (quote_entry['entry_id'], quote_entry['details'], 'work_title', 'HiddenWorkTitle77'),
        (quote_entry['entry_id'], quote_entry['details'], 'section_title', 'HiddenUnitHeading88'),
        (quote_entry['entry_id'], quote_entry['details'], 'locator', 'SecretLoc42'),
        (usage_entry['entry_id'], usage_entry['details'], 'work_title', 'HiddenWorkTitle77'),
        (usage_entry['entry_id'], usage_entry['details'], 'unit_title', 'HiddenUnitHeading88'),
        (usage_entry['entry_id'], usage_entry['details'], 'locator', 'UseLoc99'),
        (ann_entry['entry_id'], ann_entry['details'], 'work_title', 'HiddenWorkTitle77'),
        (ann_entry['entry_id'], ann_entry['details'], 'target_title', 'HiddenWorkTitle77'),
        (ann_entry['entry_id'], ann_entry['details'], 'confirmed_title', 'HiddenConfirmedTitle66'),
        (manual_entry['entry_id'], manual_entry['details'], 'tool', 'HiddenManualTool55'),
    ]
    for entry_id, details, key, token in targets:
        if key not in details or token not in str(details[key]):
            continue
        val = str(details[key])
        start = val.index(token)
        wr_store.redact_entry(
            proj['id'],
            entry_id=entry_id,
            field=f'details.{key}',
            start=start,
            end=start + len(token),
            reason=f'Hide {key}',
        )

    tail_idx = long_title.index('X' * 20)
    wr_store.redact_entry(
        proj['id'],
        entry_id=trunc_entry.entry_id,
        field='details.work_title',
        start=tail_idx,
        end=len(long_title),
        reason='Hide truncated detail tail',
    )

    html_out = wr_store.export_html(proj['id'])
    md_out = wr_store.export_markdown(proj['id'])
    html_summaries = re.findall(r'<dt>Summary</dt><dd>(.*?)</dd>', html_out)
    md_summaries = [line for line in md_out.splitlines() if line.startswith('- **Summary:** ')]
    assert len(html_summaries) >= 6
    assert len(md_summaries) >= 6
    for secret in (
        'HiddenWorkTitle77',
        'HiddenUnitHeading88',
        'SecretLoc42',
        'UseLoc99',
        'HiddenConfirmedTitle66',
        'HiddenManualTool55',
        'X' * 20,
    ):
        assert all(secret not in s for s in html_summaries), f'{secret} leaked in HTML summary'
        assert all(secret not in s for s in md_summaries), f'{secret} leaked in Markdown summary'
    assert 'HiddenManualTool55' not in html_out
    assert 'HiddenManualTool55' not in md_out
    assert ('X' * 20) not in html_out
    assert ('X' * 20) not in md_out
    assert 'HiddenConfirmedTitle66' not in html_out
    assert 'HiddenConfirmedTitle66' not in md_out

    # Boilerplate outside redacted detail spans remains unmasked and readable.
    assert 'Marked reading unit as read:' in html_out
    assert 'Verified quotation and citation for passage in' in md_out
    assert '(2026-12-01): Draft check using tool.' in md_out


def test_legacy_pre_redaction_schema_entries_and_verbatim_detail_keys(tmp_path):
    """Legacy entry_type='redaction' rows remain readable, and detail keys preserve whitespace verbatim."""
    store = WorkRecordStore(tmp_path / 'work-records-legacy-and-keys')
    rec_id = 'proj_legacy_red'
    rec_dir = tmp_path / 'work-records-legacy-and-keys' / rec_id
    rec_dir.mkdir(parents=True)

    # 1. Build a valid hash-chained log containing legacy pre-structured redaction entries.
    legacy_rows: list[dict] = []
    prev_hash = '0' * 64
    for seq, (cat, eid, summary, details) in enumerate(
        [
            ('author_work', 'wre_leg_1', 'Removed draft paragraph.', {'note': 'author cut'}),
            ('record_event', 'wre_leg_2', 'Historical audit redaction note.', {'note': 'manual audit'}),
        ],
        start=1,
    ):
        body = {
            'schema_version': 1,
            'record_id': rec_id,
            'seq': seq,
            'entry_id': eid,
            'timestamp': f'2026-12-01T10:0{seq}:00+00:00',
            'actor': {'kind': 'user', 'id': 'author', 'name': 'Author'},
            'producer': 'test',
            'category': cat,
            'entry_type': 'redaction',
            'attestation': 'user_attested',
            'summary': summary,
            'details': details,
            'prev_hash': prev_hash,
        }
        content_hash = compute_content_hash(body)
        body['content_hash'] = content_hash
        prev_hash = content_hash
        legacy_rows.append(body)

    (rec_dir / LOG_FILENAME).write_text(
        ''.join(canonical_json(row) + '\n' for row in legacy_rows),
        encoding='utf-8',
    )
    head_body = {
        'schema_version': 1,
        'record_id': rec_id,
        'entry_count': 2,
        'head_seq': 2,
        'head_hash': prev_hash,
        'updated_at': '2026-12-01T10:02:00+00:00',
    }
    head_body['checkpoint_hash'] = compute_checkpoint_hash(head_body)
    (rec_dir / HEAD_FILENAME).write_text(canonical_json(head_body) + '\n', encoding='utf-8')

    verification = store.verify(rec_id)
    assert verification.valid is True
    assert verification.entry_count == 2
    assert len(store.entries(rec_id)) == 2
    assert store.inspect(rec_id)['redactions'] == []
    assert 'Removed draft paragraph.' in store.export_markdown(rec_id)

    # A record_event redaction carrying a malformed structured key still fails verification closed.
    bad_body = {
        'schema_version': 1,
        'record_id': rec_id,
        'seq': 3,
        'entry_id': 'wre_leg_bad_struct',
        'timestamp': '2026-12-01T10:03:00+00:00',
        'actor': {'kind': 'user', 'id': 'author', 'name': 'Author'},
        'producer': 'test',
        'category': 'record_event',
        'entry_type': 'redaction',
        'attestation': 'user_attested',
        'summary': 'Malformed structured redaction.',
        'details': {'target_kind': 'entry', 'start': 'bad'},
        'prev_hash': prev_hash,
    }
    bad_body['content_hash'] = compute_content_hash(bad_body)
    with (rec_dir / LOG_FILENAME).open('a', encoding='utf-8') as handle:
        handle.write(canonical_json(bad_body) + '\n')
    head_body.update(entry_count=3, head_seq=3, head_hash=bad_body['content_hash'])
    head_body['checkpoint_hash'] = compute_checkpoint_hash(head_body)
    (rec_dir / HEAD_FILENAME).write_text(canonical_json(head_body) + '\n', encoding='utf-8')
    assert store.verify(rec_id).valid is False

    # 2. Trailing-whitespace detail keys are preserved verbatim across validation, store, and web API.
    assert validate_entry_field_name('details.note ') == 'details.note '
    assert validate_entry_field_name(' summary ') == 'summary'

    lib = Library(tmp_path / 'books_detail_ws')
    proj = lib.create_project(title='Whitespace Key Project', work_record_enabled=True)
    ws_store = wr_mod.work_record_store(lib)
    note_entry = ws_store.append(
        proj['id'],
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Whitespace detail key entry.',
        details={
            'note': 'PlainUnredactedNote',
            'note ': 'TrailingSpaceSecret55',
            'memo': 'PlainUnredactedMemo',
            'memo ': 'WebTrailingSecret66',
        },
    )
    red_direct = ws_store.redact_entry(
        proj['id'],
        entry_id=note_entry.entry_id,
        field='details.note ',
        start=0,
        end=len('TrailingSpaceSecret55'),
        reason='Hide trailing-space note',
    )
    assert red_direct.details['field'] == 'details.note '

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        resp = client.post(
            f'/api/ui/projects/{proj["id"]}/work-record/redactions',
            headers=headers,
            json={
                'fields': {
                    'target_kind': 'entry',
                    'entry_id': note_entry.entry_id,
                    'field': 'details.memo ',
                    'start': '0',
                    'end': str(len('WebTrailingSecret66')),
                    'export_scope': 'all',
                    'reason': 'Hide web trailing-space memo',
                }
            },
        )
        assert resp.status_code == 200
        active_fields = {r['field'] for r in resp.json()['data']['work_record']['redactions']}
        assert active_fields == {'details.note ', 'details.memo '}

    ws_html = ws_store.export_html(proj['id'])
    ws_md = ws_store.export_markdown(proj['id'])
    for rendered in (ws_html, ws_md):
        assert 'TrailingSpaceSecret55' not in rendered
        assert 'WebTrailingSecret66' not in rendered
        assert 'PlainUnredactedNote' in rendered
        assert 'PlainUnredactedMemo' in rendered


def test_forged_redaction_target_and_hash_fail_verification_closed(tmp_path):
    """Forged redactions with invalid targets, out-of-bounds spans, or wrong hashes fail verify()."""
    base_dir = tmp_path / 'work-records-forged-red'

    def _append_forged_redaction(store: WorkRecordStore, rec_id: str, details: dict) -> None:
        rec_dir = base_dir / rec_id
        log_path = rec_dir / LOG_FILENAME
        head_path = rec_dir / HEAD_FILENAME
        rows = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()]
        prev = rows[-1]
        forged = {
            'schema_version': 1,
            'record_id': rec_id,
            'seq': prev['seq'] + 1,
            'entry_id': f'wre_forged_{prev["seq"] + 1}',
            'timestamp': '2026-12-01T12:00:00+00:00',
            'actor': {'kind': 'user', 'id': 'author', 'name': 'Author'},
            'producer': 'test',
            'category': 'record_event',
            'entry_type': 'redaction',
            'attestation': 'user_attested',
            'summary': 'Forged redaction.',
            'details': details,
            'prev_hash': prev['content_hash'],
        }
        forged['content_hash'] = compute_content_hash(forged)
        with log_path.open('a', encoding='utf-8') as handle:
            handle.write(canonical_json(forged) + '\n')
        head = json.loads(head_path.read_text(encoding='utf-8'))
        head.update(
            entry_count=forged['seq'],
            head_seq=forged['seq'],
            head_entry_id=forged['entry_id'],
            head_hash=forged['content_hash'],
        )
        head['checkpoint_hash'] = compute_checkpoint_hash(head)
        head_path.write_text(canonical_json(head) + '\n', encoding='utf-8')

    store = WorkRecordStore(base_dir)
    ag_path = tmp_path / 'ag_forged.jsonl'
    _write_synthetic_antigravity(ag_path)
    cid = store.import_conversation(ag_path, title='Forged Target Chat')['conversation']['conversation_id']

    cases = [
        ('missing_entry', lambda e: {
            'target_kind': 'entry', 'entry_id': 'wre_does_not_exist', 'target_seq': 1,
            'field': 'summary', 'start': 0, 'end': 4, 'span_length': 4,
            'span_sha256': span_sha256('Note'), 'export_scope': 'all',
        }),
        ('oob_entry', lambda e: {
            'target_kind': 'entry', 'entry_id': e.entry_id, 'target_seq': e.seq,
            'field': 'summary', 'start': 0, 'end': 999, 'span_length': 999,
            'span_sha256': span_sha256('x' * 999), 'export_scope': 'all',
        }),
        ('wrong_hash_entry', lambda e: {
            'target_kind': 'entry', 'entry_id': e.entry_id, 'target_seq': e.seq,
            'field': 'summary', 'start': 0, 'end': 4, 'span_length': 4,
            'span_sha256': '0' * 64, 'export_scope': 'all',
        }),
        ('wrong_hash_turn', lambda e: {
            'target_kind': 'conversation_turn', 'conversation_id': cid, 'turn_index': 1,
            'field': 'text', 'start': 0, 'end': 4, 'span_length': 4,
            'span_sha256': 'f' * 64, 'export_scope': 'all',
        }),
    ]
    for label, make_details in cases:
        rec_id = f'proj_forged_{label}'
        entry = store.append(
            rec_id,
            actor=Actor.user('Author'),
            entry_type='author_note',
            category='author_work',
            summary='Note with ForgedSecret11.',
        )
        store.link_conversation(cid, [rec_id])
        _append_forged_redaction(store, rec_id, make_details(entry))
        ver = store.verify(rec_id)
        assert ver.valid is False, label
        assert ver.status == 'tampered', label
        assert any(issue.code == 'invalid_redaction_target' for issue in ver.issues), label
        exp_html = store.export(rec_id, fmt='html')
        exp_md = store.export(rec_id, fmt='markdown')
        assert exp_html['active_redaction_count'] == 0, label
        assert 'ForgedSecret11' not in exp_html['content'], label
        assert 'ForgedSecret11' not in exp_md['content'], label
        assert '555-0142' not in exp_html['content'], label


def test_delete_respects_pending_governance_target_updates_and_cli_retain_flags(tmp_path):
    """Pending governance target_updates inform retention warnings & persist on delete; CLI validates retain flags."""
    from book_library import project_cli

    lib = Library(tmp_path / 'books_pending_and_cli')
    course = lib.create_course(
        term='Spring 2027',
        title='Retention Seminar',
        retain_until='2099-12-31',
    )
    proj = lib.create_project(title='Standalone Initially', work_record_enabled=True)
    lib.add_manual_ai_entry(
        proj['id'],
        event_date='2026-12-01',
        tool='NotesTool',
        description='Draft note.',
    )

    # Stage an interrupted governance event moving the project into the Course with a future retain_until.
    projects_path = lib.state / 'projects.json'
    raw_store = json.loads(projects_path.read_text(encoding='utf-8'))
    raw_store['projects'][proj['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_pending_move_1',
        'entry_type': 'work_record_enabled',
        'producer': 'reading_room',
        'summary': 'Enabled Project work record.',
        'details': {'enabled': True, 'source': 'course_default'},
        'target_updates': {
            'title': 'Moved Into Course',
            'course_id': course['id'],
            'series_id': None,
            'retain_until': '2099-06-30',
        },
    }
    projects_path.write_text(json.dumps(raw_store, indent=2), encoding='utf-8')

    # Deleting without acknowledging retention risk must fail closed AND leave projects.json untouched!
    with pytest.raises(ValueError, match='retention warning|2099-06-30'):
        lib.delete_work_record(
            proj['id'],
            confirm=True,
            confirm_project_id=proj['id'],
            acknowledge_retention_risk=False,
        )
    after_refusal = json.loads(projects_path.read_text(encoding='utf-8'))
    assert after_refusal['projects'][proj['id']]['course_id'] is None
    assert after_refusal['projects'][proj['id']]['work_record_pending_event'] is not None
    assert lib.project_work_record(proj['id'])['has_record_files'] is True

    # Confirming with retention acknowledgment deletes the record AND applies pending target_updates.
    deleted = lib.delete_work_record(
        proj['id'],
        confirm=True,
        confirm_project_id=proj['id'],
        acknowledge_retention_risk=True,
    )
    assert deleted['deleted'] is True
    assert deleted['project_title'] == 'Moved Into Course'
    assert deleted['retention']['warn_on_delete'] is True
    after_delete = json.loads(projects_path.read_text(encoding='utf-8'))
    saved_proj = after_delete['projects'][proj['id']]
    assert saved_proj['title'] == 'Moved Into Course'
    assert saved_proj['course_id'] == course['id']
    assert saved_proj['retain_until'] == '2099-06-30'
    assert saved_proj['work_record_pending_event'] is None
    assert saved_proj['work_record_generation'] == 1

    # CLI validation: --clear-retain-until is rejected on every non-update course/project action.
    for argv in (
        ('course', 'create', '--term', 'Fall 2027', '--title', 'Bad Course', '--clear-retain-until'),
        ('course', 'list', '--clear-retain-until'),
        ('course', 'show', course['id'], '--clear-retain-until'),
        ('course', 'rename', course['id'], '--title', 'Renamed', '--clear-retain-until'),
        ('course', 'archive', course['id'], '--clear-retain-until'),
        ('project', 'create', '--title', 'Bad Project', '--clear-retain-until'),
        ('project', 'list', '--clear-retain-until'),
        ('project', 'show', proj['id'], '--clear-retain-until'),
        ('project', 'rename', proj['id'], '--title', 'Renamed', '--clear-retain-until'),
        ('project', 'archive', proj['id'], '--clear-retain-until'),
    ):
        with pytest.raises(ValueError, match='--clear-retain-until can only be used with update'):
            _run_cli(lib.root, *argv)

    # Direct Namespace calls combining --retain-until and --clear-retain-until are also rejected.
    with pytest.raises(ValueError, match='not both'):
        project_cli.run(
            lib,
            SimpleNamespace(
                command='course',
                action='update',
                id=course['id'],
                retain_until='2028-01-01',
                clear_retain_until=True,
            ),
        )
    with pytest.raises(ValueError, match='not both'):
        project_cli.run(
            lib,
            SimpleNamespace(
                command='project',
                action='update',
                id=proj['id'],
                retain_until='2028-01-01',
                clear_retain_until=True,
            ),
        )


def test_crash_safe_pending_delete_recovery_and_snapshot_retention_parity(tmp_path, monkeypatch):
    """Pending delete intent survives post-unlink crashes, blocks retries, and snapshot retention matches delete."""
    from book_library import projects as projects_mod

    root = tmp_path / 'books_crash_del'
    source = docx(root / 'Fixture' / 'CrashSource.docx', [('Heading1', 'Chapter 1'), 'Crash test text.'])
    lib = seed(root, [{'title': 'Crash Source', 'author': 'A. Writer', 'paths': [source]}])
    work = lib.books()[0]
    unit_id = next(n['unit_id'] for n in lib.contents(work['id'])['nodes'] if n.get('unit_id'))

    course = lib.create_course(term='Spring 2027', title='Crash Course', retain_until='2099-12-31')
    proj = lib.create_project(title='Crash Resilience Paper', work_record_enabled=True)
    usage_payload = {
        'unit_id': unit_id,
        'target_scope': 'unit',
        'target_id': unit_id,
        'kind': 'used',
        'project_id': proj['id'],
        'notes': 'Pre-delete usage',
        'evidence': 'Explicit author note',
        'request_id': 'req_crash_use_1',
    }
    first_use = lib.record_usage(usage_payload)
    assert first_use['work_record_entry']['entry_type'] == 'author_note'

    # Stage a pending governance event moving the standalone project into the Course with future retain_until.
    projects_path = lib.state / 'projects.json'
    raw_store = json.loads(projects_path.read_text(encoding='utf-8'))
    raw_store['projects'][proj['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_pend_course_move',
        'entry_type': 'work_record_enabled',
        'producer': 'reading_room',
        'summary': 'Enabled Project work record.',
        'details': {'enabled': True, 'source': 'course_default'},
        'target_updates': {
            'title': 'Moved Under Crash Course',
            'course_id': course['id'],
            'series_id': None,
            'retain_until': '2099-08-15',
        },
    }
    projects_path.write_text(json.dumps(raw_store, indent=2), encoding='utf-8')

    # 1. Read-only snapshots MUST evaluate retention against pending target_updates just like delete does!
    snapshot = lib.project_work_record(proj['id'])
    assert snapshot['retention']['warn_on_delete'] is True
    assert snapshot['retention']['retain_until'] == '2099-08-15'
    assert snapshot['retention']['is_course_project'] is True

    wr_store = wr_mod.work_record_store(lib)
    loaded_store = projects_mod.load_store(lib)
    decorated_committed = projects_mod._decorate_project(loaded_store, loaded_store['projects'][proj['id']])
    opt_snap = wr_mod._with_optional_work_record_snapshot(wr_store, decorated_committed, projects_store=loaded_store)
    assert opt_snap['work_record'] is not None
    assert opt_snap['work_record']['retention']['warn_on_delete'] is True
    assert opt_snap['work_record']['retention']['retain_until'] == '2099-08-15'

    # 2. A stray file in the work-record dir fails preflight BEFORE mutating projects.json!
    rec_dir = lib.state / WORK_RECORDS_DIRNAME / proj['id']
    stray = rec_dir / 'unexpected.txt'
    stray.write_text('stray', encoding='utf-8')
    with pytest.raises(ValueError, match='unexpected entry'):
        lib.delete_work_record(
            proj['id'],
            confirm=True,
            confirm_project_id=proj['id'],
            acknowledge_retention_risk=True,
        )
    after_stray_err = json.loads(projects_path.read_text(encoding='utf-8'))
    assert after_stray_err['projects'][proj['id']].get('work_record_pending_delete') is None
    assert (rec_dir / LOG_FILENAME).is_file()
    stray.unlink()

    # 3. Simulate a crash AFTER staging work_record_pending_delete and unlinking chain files,
    #    BEFORE the final _save_store commits work_record_generation.
    real_save = wr_mod._save_store
    save_calls = {'count': 0}

    def _flaky_save(lib_arg, store_arg):
        save_calls['count'] += 1
        if save_calls['count'] == 2:
            raise OSError('Simulated crash after unlink before final store commit')
        return real_save(lib_arg, store_arg)

    monkeypatch.setattr(wr_mod, '_save_store', _flaky_save)
    with pytest.raises(OSError, match='Simulated crash after unlink'):
        lib.delete_work_record(
            proj['id'],
            confirm=True,
            confirm_project_id=proj['id'],
            acknowledge_retention_risk=True,
        )
    monkeypatch.setattr(wr_mod, '_save_store', real_save)

    # Verify chain files are gone, pending delete (bound to original chain) is persisted
    # (stripped from public project), and replaying historical req_crash_use_1 does NOT resurrect any entry!
    assert not (rec_dir / LOG_FILENAME).exists()
    mid_crash_store = json.loads(projects_path.read_text(encoding='utf-8'))
    mid_pending_del = mid_crash_store['projects'][proj['id']]['work_record_pending_delete']
    assert mid_pending_del['target_generation'] == 1
    assert isinstance(mid_pending_del.get('expected_chain'), dict)
    assert isinstance(mid_pending_del['expected_chain'].get('first_line_sha256'), str)
    assert len(mid_pending_del['expected_chain']['first_line_sha256']) == 64
    assert 'work_record_pending_delete' not in lib.project(proj['id'])

    replay_mid_crash = lib.record_usage(usage_payload)
    assert replay_mid_crash['duplicate'] is True
    assert 'work_record_entry' not in replay_mid_crash
    assert not (rec_dir / LOG_FILENAME).exists()

    # Retrying delete_work_record finishes cleanly even though chain files are already gone.
    finished = lib.delete_work_record(
        proj['id'],
        confirm=True,
        confirm_project_id=proj['id'],
        acknowledge_retention_risk=True,
    )
    assert finished['deleted'] is True
    assert finished['project_title'] == 'Moved Under Crash Course'
    final_store = json.loads(projects_path.read_text(encoding='utf-8'))
    final_proj = final_store['projects'][proj['id']]
    assert final_proj['work_record_pending_delete'] is None
    assert final_proj['work_record_pending_event'] is None
    assert final_proj['work_record_generation'] == 1
    assert final_proj['title'] == 'Moved Under Crash Course'
    assert final_proj['course_id'] == course['id']
    assert final_proj['retain_until'] == '2099-08-15'

    # 4. recover_work_record also completes an interrupted pending delete cleanly.
    proj2 = lib.create_project(title='Recover Pending Delete', work_record_enabled=True)
    lib.add_manual_ai_entry(proj2['id'], event_date='2026-12-01', tool='NotesTool', description='Hi')
    store2 = json.loads(projects_path.read_text(encoding='utf-8'))
    store2['projects'][proj2['id']]['work_record_pending_delete'] = {'target_generation': 1}
    projects_path.write_text(json.dumps(store2, indent=2), encoding='utf-8')
    rec_res = lib.recover_work_record(proj2['id'])
    assert rec_res['entry_count'] == 0
    store2_after = json.loads(projects_path.read_text(encoding='utf-8'))
    assert store2_after['projects'][proj2['id']]['work_record_pending_delete'] is None
    assert store2_after['projects'][proj2['id']]['work_record_generation'] == 1
    assert lib.project_work_record(proj2['id'])['has_record_files'] is False


def test_clipped_review_projection_nonlist_fields_withheld_conv_id_wrong_cat_and_temporal_link(tmp_path):
    """Verify clipped guided-review projection, non-list guard, withheld conv_id scrubbing, wrong category, and temporal link checks."""
    from book_library.work_record.export import _build_redaction_indexes
    from book_library.work_record.models import MAX_SUMMARY

    base_dir = tmp_path / 'work-records-followups'
    store = WorkRecordStore(base_dir)

    # 1. Clipped guided-review summaries with distinct unstored target_title project prefix & clipped work_title
    #    redactions, and non-list verified_fields/provisional_fields never raise TypeError.
    rec_clip = 'proj_clipped_review'
    fields_list = [f'bibliography.field_{i}' for i in range(37)]
    field_list_str = ', '.join(fields_list)
    confirmed_title = 'ClippedSecretTitle77'
    work_title = 'ClippedSecretWork88_' + ('W' * 80)

    # Case 1a: clips inside work_title after `” (` -> BOTH confirmed_title AND clipped work_title prefix masked!
    raw_summary_a = (
        f'Verified {field_list_str} (title “{confirmed_title}”) '
        f'for section “Distinct Unstored Section Heading” ({work_title}).'
    )
    assert len(raw_summary_a) > MAX_SUMMARY
    clipped_a = raw_summary_a[: MAX_SUMMARY - 1].rstrip() + '…'
    assert '” (ClippedSecretWork88' in clipped_a

    # Case 1c: clips inside prefix_parts/target_scope before target_title -> confirmed_title STILL masked!
    fields_list_long = [f'bibliography.field_{i}' for i in range(42)]
    raw_summary_c = (
        f'Verified {", ".join(fields_list_long)} (title “ClippedPrefixSecret33”) '
        f'for section “Another Heading” (Other Book).'
    )
    assert len(raw_summary_c) > MAX_SUMMARY
    clipped_c = raw_summary_c[: MAX_SUMMARY - 1].rstrip() + '…'
    assert 'ClippedPrefixSecret33' in clipped_c

    e_clip_a = store.append(
        rec_clip,
        actor=Actor.user('Author'),
        entry_type='citation_verified',
        category='author_work',
        summary=clipped_a,
        details={
            'target_scope': 'section',
            'fields': fields_list,
            'verified_fields': fields_list,
            'confirmed_title': confirmed_title,
            'work_title': work_title,
        },
    )
    e_clip_c = store.append(
        rec_clip,
        actor=Actor.user('Author'),
        entry_type='citation_verified',
        category='author_work',
        summary=clipped_c,
        details={
            'target_scope': 'section',
            'fields': fields_list_long,
            'verified_fields': fields_list_long,
            'confirmed_title': 'ClippedPrefixSecret33',
            'work_title': 'Other Book',
        },
    )
    store.redact_entry(
        rec_clip,
        entry_id=e_clip_a.entry_id,
        field='details.confirmed_title',
        start=0,
        end=len(confirmed_title),
        reason='Hide clipped confirmed title',
    )
    store.redact_entry(
        rec_clip,
        entry_id=e_clip_a.entry_id,
        field='details.work_title',
        start=0,
        end=len('ClippedSecretWork88'),
        reason='Hide clipped work title',
    )
    store.redact_entry(
        rec_clip,
        entry_id=e_clip_c.entry_id,
        field='details.confirmed_title',
        start=0,
        end=len('ClippedPrefixSecret33'),
        reason='Hide prefix-clipped confirmed title',
    )

    # Case 1b: non-list verified_fields / provisional_fields on an external-style entry must not crash export.
    e_nonlist = store.append(
        rec_clip,
        actor=Actor.user('Author'),
        entry_type='citation_verified',
        category='author_work',
        summary='Custom external citation entry.',
        details={
            'target_scope': 'work',
            'fields': [],
            'verified_fields': True,
            'provisional_fields': 42,
            'work_title': 'WeirdNonListSecret99',
        },
    )
    store.redact_entry(
        rec_clip,
        entry_id=e_nonlist.entry_id,
        field='details.work_title',
        start=0,
        end=len('WeirdNonListSecret99'),
        reason='Hide non-list work title',
    )

    # Pre-indexed detail_redacted_ids contains only entries with details.* redactions.
    active_objs = derive_redactions(store.entries(rec_clip))['active_objects']
    _em, _tm, detail_ids = _build_redaction_indexes(active_objs)
    assert detail_ids == frozenset({e_clip_a.entry_id, e_clip_c.entry_id, e_nonlist.entry_id})

    clip_html = store.export_html(rec_clip)
    clip_md = store.export_markdown(rec_clip)
    for rendered in (clip_html, clip_md):
        assert 'ClippedSecretTitle77' not in rendered
        assert 'ClippedSecretWork88' not in rendered
        assert 'ClippedPrefixSecret33' not in rendered
        assert 'WeirdNonListSecret99' not in rendered
        assert 'Distinct Unstored Section Heading' in rendered

    # 2. Withheld tampered exports must NEVER expose raw conversation_id in cards, archive warnings, or diagnostics.
    rec_scrub = 'proj_tamper_scrub_cid'
    ag_path = tmp_path / 'ag_scrub.jsonl'
    _write_synthetic_antigravity(ag_path)
    cid = store.import_conversation(ag_path, title='Scrub Chat')['conversation']['conversation_id']
    store.link_conversation(cid, [rec_scrub])
    # Corrupt BOTH the archived transcript (producing conv.integrity_error containing cid) AND the entry chain!
    raw_conv_file = base_dir / CONVERSATIONS_DIRNAME / cid / CONVERSATION_RAW_FILENAME
    orig_conv_bytes = raw_conv_file.read_bytes()
    raw_conv_file.write_bytes(orig_conv_bytes + b'corrupted')
    # Also append a valid-hash forged redaction referencing cid with wrong span_sha256 -> entry-chain tampered!
    rec_scrub_dir = base_dir / rec_scrub
    rows = [json.loads(l) for l in (rec_scrub_dir / LOG_FILENAME).read_text(encoding='utf-8').splitlines() if l.strip()]
    prev = rows[-1]
    bad_red = {
        'schema_version': 1,
        'record_id': rec_scrub,
        'seq': prev['seq'] + 1,
        'entry_id': 'wre_forged_cid_diag',
        'timestamp': '2026-12-01T12:00:00+00:00',
        'actor': {'kind': 'user', 'id': 'author', 'name': 'Author'},
        'producer': 'test',
        'category': 'record_event',
        'entry_type': 'redaction',
        'attestation': 'user_attested',
        'summary': 'Forged turn redaction.',
        'details': {
            'target_kind': 'conversation_turn',
            'conversation_id': cid,
            'turn_index': 1,
            'field': 'text',
            'start': 0,
            'end': 4,
            'span_length': 4,
            'span_sha256': 'a' * 64,
            'export_scope': 'all',
        },
        'prev_hash': prev['content_hash'],
    }
    bad_red['content_hash'] = compute_content_hash(bad_red)
    with (rec_scrub_dir / LOG_FILENAME).open('a', encoding='utf-8') as handle:
        handle.write(canonical_json(bad_red) + '\n')
    # Restore raw_conv_file so invalid_redaction_target diagnostic itself mentions cid, then also test with corrupt archive.
    head = json.loads((rec_scrub_dir / HEAD_FILENAME).read_text(encoding='utf-8'))
    head.update(entry_count=bad_red['seq'], head_seq=bad_red['seq'], head_hash=bad_red['content_hash'])
    head['checkpoint_hash'] = compute_checkpoint_hash(head)
    (rec_scrub_dir / HEAD_FILENAME).write_text(canonical_json(head) + '\n', encoding='utf-8')

    # Case 2a: corrupt archive + tampered chain (via invalid_redaction_target when archive is restored, or head mismatch).
    # First test with archive intact so invalid_redaction_target fires mentioning cid, AND corrupt head so both fire:
    raw_conv_file.write_bytes(orig_conv_bytes)
    scrub_html_1 = store.export_html(rec_scrub)
    scrub_md_1 = store.export_markdown(rec_scrub)
    for rendered in (scrub_html_1, scrub_md_1):
        assert 'Integrity warning:' in rendered
        assert 'invalid_redaction_target' in rendered
        assert cid not in rendered
        assert 'conversation ID withheld' in rendered

    # Case 2b: corrupt archive + head_hash_mismatch (exercises conv.integrity_error withholding too!).
    raw_conv_file.write_bytes(orig_conv_bytes + b'corrupted')
    head['head_hash'] = '0' * 64
    head['checkpoint_hash'] = compute_checkpoint_hash(head)
    (rec_scrub_dir / HEAD_FILENAME).write_text(canonical_json(head) + '\n', encoding='utf-8')
    scrub_html_2 = store.export_html(rec_scrub)
    scrub_md_2 = store.export_markdown(rec_scrub)
    for rendered in (scrub_html_2, scrub_md_2):
        assert 'Integrity warning:' in rendered
        assert 'Archive integrity warning:' in rendered
        assert 'head_hash_mismatch' in rendered
        assert cid not in rendered
    raw_conv_file.write_bytes(orig_conv_bytes)

    # 3. Structured redaction stored under wrong category ('author_work') MUST fail verify() closed.
    rec_wrong_cat = 'proj_wrong_cat_red'
    target_e = store.append(
        rec_wrong_cat,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='SecretNote123.',
    )
    wc_dir = base_dir / rec_wrong_cat
    wc_prev = json.loads((wc_dir / LOG_FILENAME).read_text(encoding='utf-8').splitlines()[-1])
    wc_forged = {
        'schema_version': 1,
        'record_id': rec_wrong_cat,
        'seq': 2,
        'entry_id': 'wre_wrong_cat_struct',
        'timestamp': '2026-12-01T12:00:00+00:00',
        'actor': {'kind': 'user', 'id': 'author', 'name': 'Author'},
        'producer': 'test',
        'category': 'author_work',
        'entry_type': 'redaction',
        'attestation': 'user_attested',
        'summary': 'Structured redaction in wrong category.',
        'details': {
            'target_kind': 'entry',
            'entry_id': target_e.entry_id,
            'target_seq': 1,
            'field': 'summary',
            'start': 0,
            'end': 6,
            'span_length': 6,
            'span_sha256': span_sha256('Secret'),
            'export_scope': 'all',
        },
        'prev_hash': wc_prev['content_hash'],
    }
    wc_forged['content_hash'] = compute_content_hash(wc_forged)
    with (wc_dir / LOG_FILENAME).open('a', encoding='utf-8') as handle:
        handle.write(canonical_json(wc_forged) + '\n')
    wc_head = json.loads((wc_dir / HEAD_FILENAME).read_text(encoding='utf-8'))
    wc_head.update(entry_count=2, head_seq=2, head_hash=wc_forged['content_hash'])
    wc_head['checkpoint_hash'] = compute_checkpoint_hash(wc_head)
    (wc_dir / HEAD_FILENAME).write_text(canonical_json(wc_head) + '\n', encoding='utf-8')
    wc_ver = store.verify(rec_wrong_cat)
    assert wc_ver.valid is False
    assert wc_ver.status == 'tampered'

    # 4. Conversation-turn redactions recorded BEFORE link or DURING an unlinked interval fail verify() closed.
    turn_text = 'Help me compare lantern motifs. Private callback: 555-0142 for later.'
    p_start = turn_text.index('555-0142')
    valid_turn_details = {
        'target_kind': 'conversation_turn',
        'conversation_id': cid,
        'turn_index': 1,
        'field': 'text',
        'start': p_start,
        'end': p_start + len('555-0142'),
        'span_length': len('555-0142'),
        'span_sha256': span_sha256('555-0142'),
        'export_scope': 'all',
    }

    def _append_raw_redaction(rec_id: str, details: dict) -> None:
        rdir = base_dir / rec_id
        rdir.mkdir(parents=True, exist_ok=True)
        lp = rdir / LOG_FILENAME
        hp = rdir / HEAD_FILENAME
        existing = [json.loads(l) for l in lp.read_text(encoding='utf-8').splitlines() if l.strip()] if lp.exists() else []
        prev_h = existing[-1]['content_hash'] if existing else '0' * 64
        seq_n = len(existing) + 1
        row = {
            'schema_version': 1,
            'record_id': rec_id,
            'seq': seq_n,
            'entry_id': f'wre_temp_red_{seq_n}',
            'timestamp': f'2026-12-01T12:0{seq_n}:00+00:00',
            'actor': {'kind': 'user', 'id': 'author', 'name': 'Author'},
            'producer': 'test',
            'category': 'record_event',
            'entry_type': 'redaction',
            'attestation': 'user_attested',
            'summary': 'Temporal turn redaction.',
            'details': details,
            'prev_hash': prev_h,
        }
        row['content_hash'] = compute_content_hash(row)
        with lp.open('a', encoding='utf-8') as handle:
            handle.write(canonical_json(row) + '\n')
        hbody = {
            'schema_version': 1,
            'record_id': rec_id,
            'entry_count': seq_n,
            'head_seq': seq_n,
            'head_hash': row['content_hash'],
            'updated_at': row['timestamp'],
        }
        hbody['checkpoint_hash'] = compute_checkpoint_hash(hbody)
        hp.write_text(canonical_json(hbody) + '\n', encoding='utf-8')

    # Case 4a: redaction recorded BEFORE first link (even when linked later in seq #2) -> invalid_redaction_target!
    rec_pre = 'proj_red_before_link'
    _append_raw_redaction(rec_pre, valid_turn_details)
    # Append a valid conversation_linked entry at seq #2 so the conversation IS linked later in the chain.
    pre_dir = base_dir / rec_pre
    pre_prev = json.loads((pre_dir / LOG_FILENAME).read_text(encoding='utf-8').splitlines()[-1])
    conv_meta = store.get_conversation(cid).to_dict()
    link_after = {
        'schema_version': 1,
        'record_id': rec_pre,
        'seq': 2,
        'entry_id': 'wre_link_after_red',
        'timestamp': '2026-12-01T12:05:00+00:00',
        'actor': {'kind': 'user', 'id': 'author', 'name': 'Author'},
        'producer': 'test',
        'category': 'ai_assistance',
        'entry_type': 'conversation_linked',
        'attestation': 'system_recorded',
        'summary': f"Linked Antigravity conversation: {conv_meta['title']} ({cid})",
        'details': {
            'conversation_id': cid,
            'title': conv_meta['title'],
            'format': conv_meta['format'],
            'content_sha256': conv_meta['content_sha256'],
            'byte_size': conv_meta['byte_size'],
            'turn_count': conv_meta['turn_count'],
            'source_path': conv_meta['source_path'],
            'imported_at': conv_meta['imported_at'],
        },
        'prev_hash': pre_prev['content_hash'],
    }
    link_after['content_hash'] = compute_content_hash(link_after)
    with (pre_dir / LOG_FILENAME).open('a', encoding='utf-8') as handle:
        handle.write(canonical_json(link_after) + '\n')
    pre_head = json.loads((pre_dir / HEAD_FILENAME).read_text(encoding='utf-8'))
    pre_head.update(entry_count=2, head_seq=2, head_hash=link_after['content_hash'])
    pre_head['checkpoint_hash'] = compute_checkpoint_hash(pre_head)
    (pre_dir / HEAD_FILENAME).write_text(canonical_json(pre_head) + '\n', encoding='utf-8')
    pre_ver = store.verify(rec_pre)
    assert pre_ver.valid is False
    assert any(i.code == 'invalid_redaction_target' for i in pre_ver.issues)

    # Case 4b: linked -> unlinked -> redaction during unlinked interval -> invalid_redaction_target!
    rec_gap = 'proj_red_during_unlinked'
    store.link_conversation(cid, [rec_gap])
    store.unlink_conversation(cid, [rec_gap], reason='Temporary unlink')
    _append_raw_redaction(rec_gap, valid_turn_details)
    gap_ver = store.verify(rec_gap)
    assert gap_ver.valid is False
    assert any(i.code == 'invalid_redaction_target' for i in gap_ver.issues)

    # Case 4c: linked -> redaction -> unlinked remains valid!
    rec_ok = 'proj_red_then_unlinked_ok'
    store.link_conversation(cid, [rec_ok])
    store.redact_conversation_turn(
        rec_ok,
        conversation_id=cid,
        turn_index=1,
        field='text',
        start=p_start,
        end=p_start + len('555-0142'),
        reason='Recorded while linked',
    )
    store.unlink_conversation(cid, [rec_ok], reason='Unlinked later')
    assert store.verify(rec_ok).valid is True


def test_whitespace_clipped_and_ambiguous_templates_and_independent_field_lists(tmp_path):
    """Verify whitespace-trimmed (len < MAX_SUMMARY) clips, ambiguous '” (' titles, and mixed field-list normalization."""
    from book_library.work_record.models import MAX_SUMMARY

    store = WorkRecordStore(tmp_path / 'work-records-clip-edge')
    rec_id = 'proj_clip_edges'

    # 1. Cut landing on whitespace produces len == 999 (MAX_SUMMARY - 1) via _clip_line:
    #    both prefix projection (confirmed_title) and clipped fallback must still mask redacted details!
    confirmed_ws = 'WhitespaceClipSecret11'
    # Construct summary where character at index 998 (the 999th char) is a space so rstrip() trims to 998 + '…' = 999!
    base_prefix = f'Verified bibliography.title (title “{confirmed_ws}”) for section “'
    pad_len = (MAX_SUMMARY - 2) - len(base_prefix)
    assert pad_len > 10
    target_heading_ws = ('H' * pad_len) + ' TailWordsAfterSpace'
    raw_ws = f'{base_prefix}{target_heading_ws}” (WorkBook).'
    assert raw_ws[MAX_SUMMARY - 2] == ' '
    clipped_ws = wr_mod._clip_line(raw_ws)
    assert len(clipped_ws) == MAX_SUMMARY - 1
    assert clipped_ws.endswith('…')
    assert confirmed_ws in clipped_ws

    e_ws = store.append(
        rec_id,
        actor=Actor.user('Author'),
        entry_type='citation_verified',
        category='author_work',
        summary=clipped_ws,
        details={
            'target_scope': 'section',
            'fields': ['bibliography.title'],
            'verified_fields': ['bibliography.title'],
            'confirmed_title': confirmed_ws,
            'work_title': 'WorkBook',
        },
    )
    store.redact_entry(
        rec_id,
        entry_id=e_ws.entry_id,
        field='details.confirmed_title',
        start=0,
        end=len(confirmed_ws),
        reason='Hide whitespace-clipped title',
    )

    # 2. Ambiguous '” (' inside work_title on a clipped summary must NOT misplace work_title redaction.
    ambig_work = 'PrivateSecret22 ” (NotesAppendixLongTail)'
    ambig_prefix = 'Verified bibliography.publisher for section “'
    ambig_suffix_need = '” (PrivateSecret22 ” (No'
    ambig_mid_len = (MAX_SUMMARY - 1) - len(ambig_prefix) - len(ambig_suffix_need)
    ambig_mid = 'M' * ambig_mid_len
    raw_ambig = f'{ambig_prefix}{ambig_mid}” ({ambig_work}).'
    clipped_ambig = raw_ambig[: MAX_SUMMARY - 1].rstrip() + '…'
    assert clipped_ambig.count('” (') == 2
    assert 'PrivateSecret22' in clipped_ambig

    e_ambig = store.append(
        rec_id,
        actor=Actor.user('Author'),
        entry_type='citation_verified',
        category='author_work',
        summary=clipped_ambig,
        details={
            'target_scope': 'section',
            'fields': ['bibliography.publisher'],
            'verified_fields': ['bibliography.publisher'],
            'work_title': ambig_work,
        },
    )
    store.redact_entry(
        rec_id,
        entry_id=e_ambig.entry_id,
        field='details.work_title',
        start=0,
        end=len('PrivateSecret22'),
        reason='Hide ambiguous work title',
    )

    # 3. Non-list provisional_fields ('') paired with valid list verified_fields still matches valid template!
    e_mixed_lists = store.append(
        rec_id,
        actor=Actor.user('Author'),
        entry_type='citation_verified',
        category='author_work',
        summary='Verified title (title “MixedListSecret44”) for work “WorkBook” (WorkBook).',
        details={
            'target_scope': 'work',
            'fields': ['title'],
            'verified_fields': ['title'],
            'provisional_fields': '',
            'confirmed_title': 'MixedListSecret44',
            'work_title': 'WorkBook',
        },
    )
    store.redact_entry(
        rec_id,
        entry_id=e_mixed_lists.entry_id,
        field='details.confirmed_title',
        start=0,
        end=len('MixedListSecret44'),
        reason='Hide mixed-list confirmed title',
    )

    # 4. Non-matching whitespace-trimmed len==999 clipped reading summary triggers whole-summary fail-closed fallback.
    fallback_body = 'Custom clipped reading summary mentioning FallbackClipSecret55 ' + ('Z' * 950)
    fallback_raw = fallback_body[: MAX_SUMMARY - 2] + ' TrailingAfterCut'
    fallback_clipped = wr_mod._clip_line(fallback_raw)
    assert len(fallback_clipped) == MAX_SUMMARY - 1
    assert fallback_clipped.endswith('…')
    e_fb = store.append(
        rec_id,
        actor=Actor.user('Author'),
        entry_type='reading_marked',
        category='author_work',
        summary=fallback_clipped,
        details={'scope': 'unit', 'work_title': 'FallbackClipSecret55', 'unit_title': 'Other'},
    )
    store.redact_entry(
        rec_id,
        entry_id=e_fb.entry_id,
        field='details.work_title',
        start=0,
        end=len('FallbackClipSecret55'),
        reason='Hide fallback clip secret',
    )

    html_out = store.export_html(rec_id)
    md_out = store.export_markdown(rec_id)
    for rendered in (html_out, md_out):
        assert 'WhitespaceClipSecret11' not in rendered
        assert 'PrivateSecret22' not in rendered
        assert 'MixedListSecret44' not in rendered
        assert 'FallbackClipSecret55' not in rendered
        assert ('H' * 20) in rendered  # unredacted heading in e_ws remains visible!


def test_pending_delete_ordering_stale_item_guard_replacement_chain_and_empty_fsync(tmp_path, monkeypatch):
    """Verify pending-activity clear ordering, stale in-memory item suppression, replacement-chain protection, and empty-dir fsync."""
    from book_library.work_record import store as wr_store_mod

    root = tmp_path / 'books_del_edge'
    source = docx(root / 'Fixture' / 'DelEdge.docx', [('Heading1', 'Chapter 1'), 'Selection body text.'])
    lib = seed(root, [{'title': 'Del Edge Book', 'author': 'A. Writer', 'paths': [source]}])
    work = lib.books()[0]
    unit_id = next(n['unit_id'] for n in lib.contents(work['id'])['nodes'] if n.get('unit_id'))
    proj = lib.create_project(title='Pending Delete Edge Paper', work_record_enabled=True)
    wr_store = wr_mod.work_record_store(lib)
    projects_path = lib.state / 'projects.json'

    # 1. _flush_pending_delete_locked clears .pending-activities.<pid>.json BEFORE clearing work_record_pending_delete via _save_store!
    pending_id = wr_mod.stage_pending_activity_locked(
        lib,
        kind='selection',
        project_id=proj['id'],
        entry_id='wre_sel_order_test',
        primary_key={'selection_id': 'sel_order_1', 'actor_key': '["user","author","Author"]', 'operation_id': 'op_1'},
        prepared={
            'actor': Actor.user('Author'),
            'entry_type': 'selection_created',
            'category': 'author_work',
            'summary': 'Staged selection entry.',
            'details': {'work_title': 'Del Edge Book'},
            'producer': 'reading_room',
            'attestation': 'system_recorded',
            'timestamp': None,
        },
    )
    assert pending_id
    pending_file = wr_mod.pending_activities_path(lib, proj['id'])
    assert pending_file.is_file()
    staged_items = wr_mod._read_pending_activities_locked(lib, proj['id'])
    assert staged_items[0]['work_record_generation'] == 0

    real_save = wr_mod._save_store
    pending_exists_on_final_save: list[bool] = []

    def _spy_save(lib_arg, store_arg):
        proj_row = store_arg['projects'][proj['id']]
        if proj_row.get('work_record_pending_delete') is None and proj_row.get('work_record_generation', 0) >= 1:
            pending_exists_on_final_save.append(pending_file.exists())
        return real_save(lib_arg, store_arg)

    monkeypatch.setattr(wr_mod, '_save_store', _spy_save)
    lib.delete_work_record(proj['id'], confirm=True, confirm_project_id=proj['id'])
    monkeypatch.setattr(wr_mod, '_save_store', real_save)
    assert pending_exists_on_final_save == [False]
    assert not pending_file.exists()

    # 2. Stale already-loaded pending item (including when work_record_pending_delete is present OR generation advanced)
    #    must return None from _complete_pending_activity_locked and NEVER resurrect into the chain!
    proj2 = lib.create_project(title='Stale Item Guard', work_record_enabled=True)
    wr_mod.stage_pending_activity_locked(
        lib,
        kind='selection',
        project_id=proj2['id'],
        entry_id='wre_sel_stale_1',
        primary_key={'selection_id': 'sel_stale_1', 'actor_key': '["user","author","Author"]', 'operation_id': 'op_stale'},
        prepared={
            'actor': Actor.user('Author'),
            'entry_type': 'selection_created',
            'category': 'author_work',
            'summary': 'Should never resurrect.',
            'details': {'work_title': 'Del Edge Book'},
            'producer': 'reading_room',
            'attestation': 'system_recorded',
            'timestamp': None,
        },
    )
    stale_item = wr_mod._read_pending_activities_locked(lib, proj2['id'])[0]
    # Stage a pending delete on proj2; calling _complete_pending_activity_locked with stale_item flushes the delete and returns None!
    raw_p = json.loads(projects_path.read_text(encoding='utf-8'))
    raw_p['projects'][proj2['id']]['work_record_pending_delete'] = {'target_generation': 1}
    projects_path.write_text(json.dumps(raw_p, indent=2), encoding='utf-8')
    assert wr_mod._complete_pending_activity_locked(lib, stale_item, wr_store) is None
    assert lib.project_work_record(proj2['id'])['has_record_files'] is False
    # Calling again after generation advanced to 1 also returns None and leaves record empty!
    assert wr_mod._complete_pending_activity_locked(lib, stale_item, wr_store) is None
    assert lib.project_work_record(proj2['id'])['has_record_files'] is False

    # 3. Chain-identity binding protects a brand-new replacement chain created by an independent
    #    WorkRecordStore.append after a post-unlink crash, while still deleting an extended original chain!
    proj3 = lib.create_project(title='Replacement Chain Safe', work_record_enabled=True)
    lib.add_manual_ai_entry(proj3['id'], event_date='2026-12-01', tool='OldTool', description='Old chain entry.')
    save_calls = {'n': 0}

    def _crash_after_unlink(lib_arg, store_arg):
        save_calls['n'] += 1
        if save_calls['n'] == 2:
            raise OSError('Crash after unlink before clearing pending delete')
        return real_save(lib_arg, store_arg)

    monkeypatch.setattr(wr_mod, '_save_store', _crash_after_unlink)
    with pytest.raises(OSError, match='Crash after unlink'):
        lib.delete_work_record(proj3['id'], confirm=True, confirm_project_id=proj3['id'])
    monkeypatch.setattr(wr_mod, '_save_store', real_save)

    # Independent WorkRecordStore writer starts a brand-new replacement chain under the same record_id!
    replacement = wr_store.append(
        proj3['id'],
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Brand-new replacement chain entry that must survive.',
    )
    # Completing the interrupted deletion via retry or recovery preserves the replacement chain untouched!
    fin = lib.delete_work_record(proj3['id'], confirm=True, confirm_project_id=proj3['id'])
    assert fin['deleted'] is True
    assert fin['deleted_entry_count'] == 0
    surviving = wr_store.entries(proj3['id'])
    assert [e.entry_id for e in surviving] == [replacement.entry_id]
    p3_raw = json.loads(projects_path.read_text(encoding='utf-8'))['projects'][proj3['id']]
    assert p3_raw['work_record_pending_delete'] is None
    assert p3_raw['work_record_generation'] == 1

    # Conversely, if the SAME original chain receives another append before retry (same line-1 hash), delete removes it.
    proj4 = lib.create_project(title='Extended Original Chain Delete', work_record_enabled=True)
    orig_fp = wr_store.preflight_delete_record(proj4['id'])
    assert orig_fp is not None
    wr_store.append(
        proj4['id'],
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Appended onto original chain before unlink.',
    )
    del_orig = wr_store.delete_record(proj4['id'], confirm=True, allow_missing=True, expected_chain=orig_fp)
    assert del_orig['deleted'] is True
    assert del_orig['deleted_entry_count'] == 2
    assert wr_store.entries(proj4['id']) == []

    # 4. delete_record(..., allow_missing=True) on an already-empty record dir still fsyncs dir_fd.
    fsync_fds: list[int] = []
    real_fsync = wr_store_mod.os.fsync

    def _spy_fsync(fd: int):
        fsync_fds.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(wr_store_mod.os, 'fsync', _spy_fsync)
    empty_retry = wr_store.delete_record(proj4['id'], confirm=True, allow_missing=True)
    assert empty_retry['deleted'] is True
    assert empty_retry['deleted_entry_count'] == 0
    assert len(fsync_fds) >= 1
    assert unit_id and work['id']


def test_prefix_chain_binding_sidecar_order_legacy_pending_markers_dir_fsync_and_short_ellipsis(
    tmp_path, monkeypatch
):
    """Verify full-prefix chain binding, sidecar-first unlink order, legacy pending markers, missing-file dir fsync, and short literal ellipses."""
    from book_library.work_record import store as wr_store_mod

    # 1a. Full-prefix log matching preserves any replacement chain that reuses entry #1 with a different entry #2
    #     or shorter log, while still deleting an extension of the exact targeted prefix.
    wr_base = tmp_path / 'work-records-prefix-guard'
    store = WorkRecordStore(wr_base)
    rec_prefix = 'proj_prefix_match'
    store.append(
        rec_prefix,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Original first entry.',
    )
    store.append(
        rec_prefix,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Original second entry.',
    )
    orig_fp = store.preflight_delete_record(rec_prefix)
    assert orig_fp is not None
    assert isinstance(orig_fp['log_byte_size'], int) and orig_fp['log_byte_size'] > 0
    assert orig_fp['pending_first_line_sha256'] is None

    rec_dir = wr_base / rec_prefix
    orig_log_bytes = (rec_dir / LOG_FILENAME).read_bytes()
    orig_head_bytes = (rec_dir / HEAD_FILENAME).read_bytes()
    line1_bytes = orig_log_bytes.splitlines(keepends=True)[0]
    entry1_dict = json.loads(line1_bytes.decode('utf-8'))

    # Replacement chain A: only entry #1 (same first_line_sha256, shorter than log_byte_size) -> preserved!
    store.delete_record(rec_prefix, confirm=True)
    (rec_dir / LOG_FILENAME).write_bytes(line1_bytes)
    head_one = {
        'schema_version': 1,
        'record_id': rec_prefix,
        'entry_count': 1,
        'head_seq': 1,
        'head_hash': entry1_dict['content_hash'],
        'updated_at': entry1_dict['timestamp'],
    }
    head_one['checkpoint_hash'] = compute_checkpoint_hash(head_one)
    (rec_dir / HEAD_FILENAME).write_text(canonical_json(head_one) + '\n', encoding='utf-8')
    res_short = store.delete_record(rec_prefix, confirm=True, allow_missing=True, expected_chain=orig_fp)
    assert res_short['deleted'] is True
    assert res_short['deleted_entry_count'] == 0
    assert len(store.entries(rec_prefix)) == 1

    # Replacement chain B: exact same entry #1 + a DIFFERENT entry #2 -> preserved!
    alt_entry2 = store.append(
        rec_prefix,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Replacement second entry that must survive.',
    )
    res_fork = store.delete_record(rec_prefix, confirm=True, allow_missing=True, expected_chain=orig_fp)
    assert res_fork['deleted'] is True
    assert res_fork['deleted_entry_count'] == 0
    assert [e.entry_id for e in store.entries(rec_prefix)] == [entry1_dict['entry_id'], alt_entry2.entry_id]

    # Restored original 2-entry prefix extended with a 3rd entry -> matches full prefix and deletes all 3!
    store.delete_record(rec_prefix, confirm=True)
    (rec_dir / LOG_FILENAME).write_bytes(orig_log_bytes)
    (rec_dir / HEAD_FILENAME).write_bytes(orig_head_bytes)
    store.append(
        rec_prefix,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Third entry appended to original prefix.',
    )
    res_ext = store.delete_record(rec_prefix, confirm=True, allow_missing=True, expected_chain=orig_fp)
    assert res_ext['deleted'] is True
    assert res_ext['deleted_entry_count'] == 3
    assert store.entries(rec_prefix) == []

    # 1b. Partial-prefix seq-1 recovery AND pending.json-only seq-1 materialization both match expected_chain,
    #     while an unrelated replacement seq-1 entry is preserved.
    rec_pend1 = 'proj_pending_seq1'
    pend_dir = wr_base / rec_pend1
    pend_dir.mkdir(parents=True)
    staged_e1 = build_entry(
        record_id=rec_pend1,
        seq=1,
        actor=Actor.user('Author'),
        producer='test',
        category='author_work',
        entry_type='author_note',
        attestation='user_attested',
        summary='Staged seq-1 pending entry.',
        details={},
        prev_hash='0' * 64,
        entry_id='wre_staged_seq1',
        timestamp='2026-12-01T10:00:00+00:00',
    )
    pending_payload1 = build_pending(
        record_id=rec_pend1,
        expected_entry_count=0,
        expected_head_seq=0,
        expected_head_hash='0' * 64,
        entry=staged_e1,
    )
    staged_line1_bytes = (canonical_json(staged_e1.to_dict()) + '\n').encode('utf-8')

    # Case 1b-i: pending.json only (no entries.jsonl yet) -> captures pending_first_line_sha256!
    (pend_dir / PENDING_FILENAME).write_text(
        canonical_json(pending_payload1) + '\n',
        encoding='utf-8',
    )
    fp_pend1_only = store.preflight_delete_record(rec_pend1)
    assert fp_pend1_only is not None
    assert fp_pend1_only['log_byte_size'] is None
    assert isinstance(fp_pend1_only['pending_first_line_sha256'], str)
    assert len(fp_pend1_only['pending_first_line_sha256']) == 64

    # Simulate partial write of staged_e1 followed by store.recover() completing entries.jsonl + head.json!
    (pend_dir / LOG_FILENAME).write_bytes(staged_line1_bytes[:20])
    fp_pend1_partial = store.preflight_delete_record(rec_pend1)
    assert fp_pend1_partial is not None
    assert fp_pend1_partial['log_byte_size'] == 20
    store.recover(rec_pend1)
    assert [e.entry_id for e in store.entries(rec_pend1)] == ['wre_staged_seq1']

    # Delete using the pending.json-only fingerprint matches via pending_first_line_sha256!
    del_pend1 = store.delete_record(rec_pend1, confirm=True, allow_missing=True, expected_chain=fp_pend1_only)
    assert del_pend1['deleted'] is True
    assert del_pend1['deleted_entry_count'] == 1
    assert store.entries(rec_pend1) == []

    # Partial-prefix fingerprint ALSO matches the completed seq-1 line via full-prefix hash!
    (pend_dir / LOG_FILENAME).write_bytes(staged_line1_bytes)
    del_partial = store.delete_record(rec_pend1, confirm=True, allow_missing=True, expected_chain=fp_pend1_partial)
    assert del_partial['deleted'] is True
    assert del_partial['deleted_entry_count'] == 1
    assert store.entries(rec_pend1) == []

    # A brand-new replacement seq-1 entry written afterward matches NEITHER fingerprint and survives!
    repl_after_pend1 = store.append(
        rec_pend1,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Unrelated new seq-1 chain.',
    )
    for old_fp in (fp_pend1_only, fp_pend1_partial):
        keep_repl = store.delete_record(rec_pend1, confirm=True, allow_missing=True, expected_chain=old_fp)
        assert keep_repl['deleted_entry_count'] == 0
        assert [e.entry_id for e in store.entries(rec_pend1)] == [repl_after_pend1.entry_id]

    # 1c. Sidecar-first unlink order: pending.json -> head.json -> entries.jsonl.
    rec_order = 'proj_unlink_order'
    store.append(
        rec_order,
        actor=Actor.user('Author'),
        entry_type='author_note',
        category='author_work',
        summary='Order check entry.',
    )
    (wr_base / rec_order / PENDING_FILENAME).write_text('{}\n', encoding='utf-8')
    unlinked_names: list[str] = []
    real_unlink = wr_store_mod.os.unlink

    def _spy_unlink(path_arg, *args, **kwargs):
        unlinked_names.append(str(path_arg))
        return real_unlink(path_arg, *args, **kwargs)

    monkeypatch.setattr(wr_store_mod.os, 'unlink', _spy_unlink)
    store.delete_record(rec_order, confirm=True)
    monkeypatch.setattr(wr_store_mod.os, 'unlink', real_unlink)
    assert unlinked_names == [PENDING_FILENAME, HEAD_FILENAME, LOG_FILENAME]

    # 2. Legacy pending-activity markers omitting work_record_generation remain None:
    #    - gen-1 committed usage (decision.work_record_generation == 1) STILL recovers!
    #    - legacy selection without generation on a gen-1 project is REJECTED!
    #    - legacy no-decision usage row on a gen-1 project is REJECTED and cleared!
    root = tmp_path / 'books_legacy_pending'
    source = docx(root / 'Fixture' / 'LegPend.docx', [('Heading1', 'Chapter 1'), 'Legacy pending text.'])
    lib = seed(root, [{'title': 'Legacy Pending Book', 'author': 'A. Writer', 'paths': [source]}])
    work = lib.books()[0]
    unit_id = next(n['unit_id'] for n in lib.contents(work['id'])['nodes'] if n.get('unit_id'))
    proj_leg = lib.create_project(title='Legacy Pending Project', work_record_enabled=True)
    lib.delete_work_record(proj_leg['id'], confirm=True, confirm_project_id=proj_leg['id'])
    wr_store = wr_mod.work_record_store(lib)

    # Trigger an interrupted gen-1 usage write so usage.jsonl commits with work_record_generation=1 while pending file remains.
    real_append = WorkRecordStore.append

    def _fail_append(*args, **kwargs):
        raise OSError('Simulated crash between usage commit and work-record append')

    monkeypatch.setattr(WorkRecordStore, 'append', _fail_append)
    with pytest.raises(OSError, match='Simulated crash between usage commit'):
        lib.record_usage(
            {
                'unit_id': unit_id,
                'target_scope': 'unit',
                'target_id': unit_id,
                'kind': 'used',
                'project_id': proj_leg['id'],
                'notes': 'Gen-1 usage with legacy pending marker',
                'evidence': 'Explicit author note',
                'request_id': 'req_leg_gen1_use',
            }
        )
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    pending_file = wr_mod.pending_activities_path(lib, proj_leg['id'])
    raw_pending = json.loads(pending_file.read_text(encoding='utf-8'))
    assert len(raw_pending['items']) == 1
    raw_pending['items'][0].pop('work_record_generation', None)
    pending_file.write_text(json.dumps(raw_pending, indent=2), encoding='utf-8')
    loaded_legacy = wr_mod._read_pending_activities_locked(lib, proj_leg['id'])
    assert loaded_legacy[0]['work_record_generation'] is None

    completed = wr_mod._flush_pending_activities_locked(lib, wr_store, project_id=proj_leg['id'])
    assert len(completed) == 1
    assert completed[0]['entry_id'] == loaded_legacy[0]['entry_id']
    assert [e.entry_id for e in wr_store.entries(proj_leg['id'])] == [loaded_legacy[0]['entry_id']]

    # Legacy selection item (work_record_generation=None) on a gen-1 project must NOT resurrect!
    legacy_sel_item = wr_mod._validate_pending_activity_item(
        {
            'pending_id': 'pend_leg_sel_1',
            'kind': 'selection',
            'project_id': proj_leg['id'],
            'entry_id': 'wre_leg_sel_blocked',
            'primary_key': {
                'selection_id': 'sel_leg_1',
                'actor_key': '["user","author","Author"]',
                'operation_id': 'op_leg_1',
            },
            'payload': {
                'actor': Actor.user('Author').to_dict(),
                'entry_type': 'selection_created',
                'category': 'author_work',
                'summary': 'Legacy selection that must not resurrect.',
                'details': {'work_title': 'Legacy Pending Book'},
                'producer': 'reading_room',
                'attestation': 'system_recorded',
                'timestamp': None,
            },
        },
        expected_project_id=proj_leg['id'],
    )
    assert legacy_sel_item['work_record_generation'] is None
    assert wr_mod._is_primary_committed(lib, legacy_sel_item, current_generation=1) is False
    assert wr_mod._complete_pending_activity_locked(lib, legacy_sel_item, wr_store) is None
    assert all(e.entry_id != 'wre_leg_sel_blocked' for e in wr_store.entries(proj_leg['id']))

    # Legacy no-decision usage row paired with a staged pending marker on a gen-1 project is rejected & cleared!
    legacy_use_item = wr_mod._validate_pending_activity_item(
        {
            'pending_id': 'pend_leg_use_nodec',
            'kind': 'usage',
            'project_id': proj_leg['id'],
            'entry_id': 'wre_leg_use_nodec_blocked',
            'primary_key': {'usage_id': 'use_nodec_1'},
            'payload': {
                'actor': Actor.user('Author').to_dict(),
                'entry_type': 'author_note',
                'category': 'author_work',
                'summary': 'Legacy no-decision usage that must not resurrect.',
                'details': {'work_title': 'Legacy Pending Book'},
                'producer': 'reading_room',
                'attestation': 'system_recorded',
                'timestamp': None,
            },
        },
        expected_project_id=proj_leg['id'],
    )
    wr_mod._write_pending_activities_locked(lib, proj_leg['id'], [legacy_use_item])
    assert (
        wr_mod.recover_usage_retry_activity_locked(
            lib,
            {'id': 'use_nodec_1', 'project_id': proj_leg['id']},
        )
        is None
    )
    assert wr_mod._read_pending_activities_locked(lib, proj_leg['id']) == []
    assert all(e.entry_id != 'wre_leg_use_nodec_blocked' for e in wr_store.entries(proj_leg['id']))

    # 3. Missing pending-activity file still fsyncs work-records/ dir when sync_if_missing=True (delete retry).
    wr_dir = lib.state / WORK_RECORDS_DIRNAME
    assert wr_dir.is_dir()
    assert not pending_file.exists()
    fsynced_dirs: list[Path] = []
    real_fsync_dir = wr_mod._fsync_dir_safe

    def _spy_fsync_dir(path_arg: Path, label: str) -> None:
        fsynced_dirs.append(path_arg)
        return real_fsync_dir(path_arg, label)

    monkeypatch.setattr(wr_mod, '_fsync_dir_safe', _spy_fsync_dir)
    wr_mod._write_pending_activities_locked(lib, proj_leg['id'], [], sync_if_missing=False)
    assert fsynced_dirs == []
    wr_mod._write_pending_activities_locked(lib, proj_leg['id'], [], sync_if_missing=True)
    monkeypatch.setattr(wr_mod, '_fsync_dir_safe', real_fsync_dir)
    assert fsynced_dirs == [wr_dir]

    # 4. Short summary ending in a literal ellipsis ('…') is NOT misclassified as a MAX_SUMMARY clip
    #    and must NOT be over-redacted when an unrelated detail field is redacted!
    rec_short_ell = 'proj_short_literal_ellipsis'
    short_entry = store.append(
        rec_short_ell,
        actor=Actor.user('Author'),
        entry_type='reading_marked',
        category='author_work',
        summary='Continuing review of lantern sources tomorrow…',
        details={'scope': 'unit', 'work_title': 'ShortEllipsisSecret99', 'unit_title': 'Chapter 2'},
    )
    store.redact_entry(
        rec_short_ell,
        entry_id=short_entry.entry_id,
        field='details.work_title',
        start=0,
        end=len('ShortEllipsisSecret99'),
        reason='Hide unrelated detail work title',
    )
    ell_html = store.export_html(rec_short_ell)
    ell_md = store.export_markdown(rec_short_ell)
    for rendered in (ell_html, ell_md):
        assert 'ShortEllipsisSecret99' not in rendered
        assert 'Continuing review of lantern sources tomorrow…' in rendered


def test_agent_cli_refuses_redaction_deletion_and_retention_mutations_and_preserves_override_seams(
    tmp_path, monkeypatch
):
    """Agent CLI refuses redaction/deletion/retention mutations, enforces forbid_all_ai, and preserves override seams."""
    import copy

    from book_library.agent_checkpoint import PolicyRefusalError

    lib = Library(tmp_path / 'books_agent_redaction_seam')
    course = lib.create_course(
        term='Spring 2027',
        title='Agent Guard Seminar',
        ai_policy_restrictions={'forbid_reading': True},
        retain_until='2099-12-31',
    )
    proj = lib.create_project(
        title='Agent Guard Essay',
        course_id=course['id'],
        work_record_enabled=True,
    )
    banned_course = lib.create_course(
        term='Spring 2027',
        title='No AI Course',
        ai_policy_restrictions={'forbid_all_ai': True},
    )
    banned_proj = lib.create_project(
        title='No AI Essay',
        course_id=banned_course['id'],
        work_record_enabled=True,
    )

    manual = lib.add_manual_ai_entry(
        proj['id'],
        event_date='2026-12-01',
        tool='NotesTool',
        description='Checked outline. Private token AgentSeamSecret42 inside.',
    )
    desc = manual['details']['description']
    start = desc.index('AgentSeamSecret42')
    red = lib.redact_work_record_entry(
        proj['id'],
        entry_id=manual['entry_id'],
        field='details.description',
        start=start,
        end=start + len('AgentSeamSecret42'),
        reason='Hide private token',
    )
    red_id = red['entry_id']

    # 1. In agent mode, redact / unredact / delete / export / retain-until updates MUST all fail closed.
    monkeypatch.setenv('LIBRARY_AGENT_NAME', 'Codex')
    export_out = tmp_path / 'agent_should_not_exist.html'
    refused_commands = [
        ('work-record', 'redact', proj['id'], '--entry', manual['entry_id'], '--field', 'summary', '--start', '0', '--end', '5'),
        ('work-record', 'redact'),
        ('work-record', 'unredact', proj['id'], '--redaction', red_id),
        ('work-record', 'unredact'),
        ('work-record', 'delete', proj['id'], '--confirm-delete', proj['id'], '--acknowledge-retention-risk'),
        ('work-record', 'delete', proj['id']),
        ('work-record', 'delete'),
        ('work-record', 'export', proj['id'], '--export-scope', 'instructor', '--output', str(export_out)),
        ('course', 'update', course['id'], '--retain-until', '2030-01-01'),
        ('course', 'update', course['id'], '--clear-retain-until'),
        ('project', 'update', proj['id'], '--retain-until', '2030-01-01'),
        ('project', 'update', proj['id'], '--clear-retain-until'),
    ]
    for argv in refused_commands:
        with pytest.raises(PolicyRefusalError) as exc_info:
            _run_cli(lib.root, *argv)
        assert exc_info.value.code == 'policy_refused', argv
        assert exc_info.value.refusal['rule'] == 'author_only_governance', argv

    assert not export_out.exists()
    # State remains completely unchanged after every refused agent command.
    snap = lib.project_work_record(proj['id'])
    assert snap['has_record_files'] is True
    assert [r['redaction_id'] for r in snap['redactions']] == [red_id]
    assert lib.course(course['id'])['retain_until'] == '2099-12-31'

    # 2. work-record show enforces forbid_all_ai in agent mode, while normal projects remain readable with redactions & retention.
    with pytest.raises(PolicyRefusalError) as banned_exc:
        _run_cli(lib.root, 'work-record', 'show', banned_proj['id'])
    assert banned_exc.value.code == 'policy_refused'
    assert banned_exc.value.refusal['rule'] == 'forbid_all_ai'

    shown = _run_cli(lib.root, 'work-record', 'show', proj['id'])
    assert shown['project_id'] == proj['id']
    assert [r['redaction_id'] for r in shown['redactions']] == [red_id]
    assert shown['retention']['retain_until'] == '2099-12-31'

    monkeypatch.delenv('LIBRARY_AGENT_NAME', raising=False)

    # 3. Generic activity / add-entry recording rejects ALL reserved entry types from both features.
    for reserved_type in ('redaction', 'redaction_removed', 'policy_override_recorded', 'policy_override_revoked'):
        with pytest.raises(ValueError, match='cannot be added manually'):
            lib.record_work_entry(
                proj['id'],
                actor=Actor.user('Author'),
                entry_type=reserved_type,
                summary='Should be rejected.',
            )

    # 4. Pending deletion flushes BEFORE recording an AI policy override (never appending onto a deleted chain),
    #    and deleting a work record while a policy_override_recorded governance event is pending preserves ai_policy_overrides!
    proj_ovr = lib.create_project(
        title='Override Seam Essay',
        course_id=course['id'],
        work_record_enabled=True,
    )
    lib.add_manual_ai_entry(
        proj_ovr['id'],
        event_date='2026-12-01',
        tool='OldTool',
        description='Old gen-0 entry.',
    )
    projects_path = lib.state / 'projects.json'
    raw_store = json.loads(projects_path.read_text(encoding='utf-8'))
    raw_store['projects'][proj_ovr['id']]['work_record_pending_delete'] = {'target_generation': 1}
    projects_path.write_text(json.dumps(raw_store, indent=2), encoding='utf-8')

    ovr_res = lib.record_project_ai_override(
        proj_ovr['id'],
        rule='forbid_reading',
        reason='Instructor approved reading excerpts.',
    )
    assert ovr_res['work_record_recorded'] is True
    after_ovr_raw = json.loads(projects_path.read_text(encoding='utf-8'))['projects'][proj_ovr['id']]
    assert after_ovr_raw['work_record_generation'] == 1
    assert after_ovr_raw['work_record_pending_delete'] is None
    wr_entries_after = wr_mod.work_record_store(lib).entries(proj_ovr['id'])
    assert len(wr_entries_after) == 1
    assert wr_entries_after[0].entry_type == 'policy_override_recorded'
    assert wr_entries_after[0].seq == 1

    # Staged pending override revocation is preserved in projects.json when delete_work_record runs.
    ovr_id = ovr_res['override']['id']
    staged_revoked = copy.deepcopy(after_ovr_raw['ai_policy_overrides'])
    staged_revoked[0]['active'] = False
    staged_revoked[0]['revoked_at'] = '2026-12-05T12:00:00+00:00'
    staged_revoked[0]['revoked_reason'] = 'Ending override before delete'
    raw_store2 = json.loads(projects_path.read_text(encoding='utf-8'))
    raw_store2['projects'][proj_ovr['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_pending_ovr_rev',
        'entry_type': 'policy_override_revoked',
        'actor': Actor.user('Author').to_dict(),
        'category': 'author_work',
        'attestation': 'user_attested',
        'producer': 'reading_room',
        'summary': f'Revoked Project AI policy override {ovr_id} (forbid_reading).',
        'details': {'override_id': ovr_id, 'rule': 'forbid_reading', 'revoked_reason': 'Ending override before delete'},
        'target_updates': {'ai_policy_overrides': staged_revoked},
    }
    projects_path.write_text(json.dumps(raw_store2, indent=2), encoding='utf-8')

    del_ovr = lib.delete_work_record(
        proj_ovr['id'],
        confirm=True,
        confirm_project_id=proj_ovr['id'],
        acknowledge_retention_risk=True,
    )
    assert del_ovr['deleted'] is True
    final_ovr_proj = lib.project(proj_ovr['id'])
    assert final_ovr_proj['active_ai_policy_overrides'] == []
    assert final_ovr_proj['ai_policy_overrides'][0]['active'] is False


def test_cli_agent_and_override_detail_redactions_project_into_summaries(tmp_path):
    """Redacting detail fields on real CLI search/read/cite/usage and policy-override entries masks summaries too."""
    root = tmp_path / 'books_cli_summary_redaction'
    source = docx(
        root / 'Fixture' / 'CliProjBook.docx',
        [('Heading1', 'CliSecretUnitTitle88'), 'Copper lantern passage for CLI summary projection tests.'],
    )
    lib = seed(
        root,
        [{'title': 'CliSecretBookTitle77 ' + ('B' * 170), 'author': 'A. Writer', 'paths': [source]}],
    )
    course = lib.create_course(
        term='Spring 2027',
        title='CLI Projection Seminar',
        ai_policy_restrictions={'forbid_reading': True},
    )
    proj = lib.create_project(
        title='CLI Summary Projection Essay',
        course_id=course['id'],
        work_record_enabled=True,
    )
    pid = proj['id']
    wr_store = wr_mod.work_record_store(lib)

    # 1. Real CLI search entries via record_cli_project_activity (author_action + agent_search, short + long clipped).
    author_q = 'Comparing copper lanterns with AuthorQuerySecret11 in chapter one'
    e_author_search = wr_mod.record_cli_project_activity(
        lib,
        pid,
        action='search',
        result={'direct': [{'id': 'p_1'}], 'connections': []},
        actor=Actor.user('Author'),
        context={'query': author_q, 'exact': True, 'engine': 'exact'},
    )
    assert e_author_search is not None and e_author_search['entry_type'] == 'author_action'

    agent_q = 'Investigating "AgentQuerySecret22" across lantern essays'
    e_agent_search = wr_mod.record_cli_project_activity(
        lib,
        pid,
        action='search',
        result={'direct': [], 'connections': []},
        actor=Actor.agent('Codex'),
        context={'query': agent_q, 'exact': False, 'engine': 'exact', 'with_context': True},
    )
    assert e_agent_search is not None and e_agent_search['entry_type'] == 'agent_search'

    # Long query (> 160 chars) where one secret sits inside the 160-char preview, one straddles index 159,
    # and one sits beyond char 160 (in details.query only).
    prefix_part = 'Intro ClippedPreviewSecret33 '
    pad_to_155 = 'w' * (155 - len(prefix_part))
    long_q = f'{prefix_part}{pad_to_155}BoundaryStraddleSecret44 trailing TailOnlySecret55 end'
    assert long_q.index('BoundaryStraddleSecret44') == 155
    e_long_search = wr_mod.record_cli_project_activity(
        lib,
        pid,
        action='search',
        result={'direct': [], 'connections': []},
        actor=Actor.agent('Codex'),
        context={'query': long_q, 'exact': True},
    )
    assert e_long_search is not None
    assert 'ClippedPreviewSecret33' in e_long_search['summary']
    assert 'Boun…' in e_long_search['summary']
    assert 'TailOnlySecret55' not in e_long_search['summary']

    # Also test a global ('all') redaction on a real CLI author search entry via cli_run!
    _run_cli(lib.root, 'search', 'GlobalCliQuerySecret66', '--exact', '--project', pid)
    all_entries = wr_store.entries(pid)
    e_global_cli = next(e for e in all_entries if 'GlobalCliQuerySecret66' in str(e.details.get('query', '')))
    assert e_global_cli.entry_type == 'author_action'

    # 2. Sibling CLI entries: read (long >160-char title + location), contents, read-unit, cite, selection, usage_record.
    long_book_title = 'ReadSecretTitle77 ' + ('T' * 170)
    e_cli_read = wr_mod.record_cli_project_activity(
        lib,
        pid,
        action='read',
        result={
            'passage': {
                'id': 'pas_cli_1',
                'work_id': 'work_cli_1',
                'title': long_book_title,
                'location': 'ReadSecretLoc88',
            },
            'offset': 0,
            'blocks': [],
        },
        actor=Actor.agent('Codex'),
        context={'passage_id': 'pas_cli_1'},
    )
    e_cli_contents = wr_mod.record_cli_project_activity(
        lib,
        pid,
        action='contents',
        result={'work': {'id': 'work_cli_2', 'title': 'ContentsSecretTitle99'}, 'offset': 0, 'total_nodes': 3, 'nodes': []},
        actor=Actor.agent('Codex'),
        context={'work_id': 'work_cli_2'},
    )
    e_cli_read_unit = wr_mod.record_cli_project_activity(
        lib,
        pid,
        action='read-unit',
        result={
            'unit': {'id': 'unit_cli_1', 'work_id': 'work_cli_1', 'title': 'ReadUnitSecret11'},
            'work': {'id': 'work_cli_1', 'title': 'ReadUnitWorkSecret22'},
            'cursor': 0,
            'blocks': [],
        },
        actor=Actor.agent('Codex'),
        context={'unit_id': 'unit_cli_1'},
    )
    e_cli_cite = wr_mod.record_cli_project_activity(
        lib,
        pid,
        action='cite',
        result={'target_scope': 'passage', 'target_id': 'pas_CiteSecret33', 'ready': True, 'warnings': []},
        actor=Actor.agent('Codex'),
        context={'target_id': 'pas_CiteSecret33'},
    )
    e_cli_sel = wr_mod.record_cli_project_activity(
        lib,
        pid,
        action='create-selection',
        result={'id': 'sel_SelSecret44', 'unit_id': 'unit_SelUnit55', 'work_id': 'work_cli_1', 'source_ranges': []},
        actor=Actor.agent('Codex'),
        context={'unit_id': 'unit_SelUnit55'},
    )
    e_cli_use = wr_mod.record_cli_project_activity(
        lib,
        pid,
        action='usage_record',
        result={'id': 'use_UseEventSecret66', 'kind': 'used', 'target_scope': 'work', 'target_id': 'work_UseTarget77', 'work_id': 'work_UseTarget77'},
        actor=Actor.agent('Codex'),
        context={'kind': 'used'},
    )

    # 3. Real policy_override_recorded & policy_override_revoked with multiline reasons (secret on line 2!).
    ovr_add = lib.record_project_ai_override(
        pid,
        rule='forbid_reading',
        reason='First line approved.\nSecond line OverrideSecretReason88 private note.',
    )
    ovr_rev = lib.revoke_project_ai_override(
        pid,
        ovr_add['override']['id'],
        reason='Done reading.\nLine two RevokeSecretReason99 private note.',
    )
    e_ovr_add = next(e for e in wr_store.entries(pid) if e.entry_id == ovr_add['work_record_entry_id'])
    e_ovr_rev = next(e for e in wr_store.entries(pid) if e.entry_id == ovr_rev['work_record_entry_id'])

    # 3b. CLI read with empty details.location + passage heading fallback, AND real agent_policy_refusal entries
    #     (both real AgentCheckpoint._refuse_project_rule and custom-rule fallback tail repeating rule 3 times).
    from book_library.agent_checkpoint import AgentCheckpoint, PolicyRefusalError

    e_cli_read_hdg = wr_mod.record_cli_project_activity(
        lib,
        pid,
        action='read',
        result={
            'passage': {
                'id': 'pas_cli_hdg',
                'work_id': 'work_cli_hdg',
                'title': 'HeadingReadSecret12',
                'location': '',
                'heading': 'VisibleChapterHeading',
            },
            'offset': 0,
            'blocks': [],
        },
        actor=Actor.agent('Codex'),
        context={'passage_id': 'pas_cli_hdg'},
    )
    checkpoint = AgentCheckpoint(lib, actor=Actor.agent('Codex'), project=lib.project(pid))
    with pytest.raises(PolicyRefusalError) as refusal_exc:
        checkpoint.enforce_project_policy('read')
    refusal_entry_id = refusal_exc.value.refusal['work_record_entry_id']
    e_refusal = next(e for e in wr_store.entries(pid) if e.entry_id == refusal_entry_id)
    assert "Refused agent command 'read'" in e_refusal.summary
    assert "enforces 'forbid_reading'" in e_refusal.summary

    e_refusal_fallback = wr_store.append(
        pid,
        actor=Actor.agent('Codex'),
        entry_type='agent_policy_refusal',
        category='ai_assistance',
        summary=(
            "Refused custom_cmd under SecretCustomRule99: Refused agent command 'custom_cmd' "
            "because the Project AI policy enforces 'SecretCustomRule99': Rule SecretCustomRule99 forbids this action."
        ),
        details={
            'cli_command': 'custom_cmd',
            'rule': 'SecretCustomRule99',
            'scope': 'project_policy',
            'policy_source': 'project',
        },
    )

    # 4. Custom/unmappable CLI search summary fails closed when details.query is redacted.
    e_custom_cli_search = wr_store.append(
        pid,
        actor=Actor.agent('Codex'),
        entry_type='agent_search',
        category='ai_assistance',
        summary='Custom shortened CLI search preview: UnmappableCliSecret00…',
        details={'cli_command': 'search', 'query': 'UnmappableCliSecret00 full query text'},
    )

    # Record redactions ONLY on details.* (NEVER directly on summary!) with export_scope='redacted' (except global CLI search).
    scoped_targets = [
        (e_author_search['entry_id'], e_author_search['details'], 'query', 'AuthorQuerySecret11'),
        (e_agent_search['entry_id'], e_agent_search['details'], 'query', 'AgentQuerySecret22'),
        (e_long_search['entry_id'], e_long_search['details'], 'query', 'ClippedPreviewSecret33'),
        (e_long_search['entry_id'], e_long_search['details'], 'query', 'BoundaryStraddleSecret44'),
        (e_long_search['entry_id'], e_long_search['details'], 'query', 'TailOnlySecret55'),
        (e_cli_read['entry_id'], e_cli_read['details'], 'title', 'ReadSecretTitle77'),
        (e_cli_read['entry_id'], e_cli_read['details'], 'location', 'ReadSecretLoc88'),
        (e_cli_contents['entry_id'], e_cli_contents['details'], 'title', 'ContentsSecretTitle99'),
        (e_cli_read_unit['entry_id'], e_cli_read_unit['details'], 'unit_title', 'ReadUnitSecret11'),
        (e_cli_read_unit['entry_id'], e_cli_read_unit['details'], 'work_title', 'ReadUnitWorkSecret22'),
        (e_cli_cite['entry_id'], e_cli_cite['details'], 'target_id', 'pas_CiteSecret33'),
        (e_cli_sel['entry_id'], e_cli_sel['details'], 'selection_id', 'sel_SelSecret44'),
        (e_cli_use['entry_id'], e_cli_use['details'], 'usage_event_id', 'use_UseEventSecret66'),
        (e_cli_read_hdg['entry_id'], e_cli_read_hdg['details'], 'title', 'HeadingReadSecret12'),
        (e_refusal.entry_id, e_refusal.details, 'cli_command', 'read'),
        (e_refusal.entry_id, e_refusal.details, 'rule', 'forbid_reading'),
        (e_refusal_fallback.entry_id, e_refusal_fallback.details, 'cli_command', 'custom_cmd'),
        (e_refusal_fallback.entry_id, e_refusal_fallback.details, 'rule', 'SecretCustomRule99'),
        (e_ovr_add.entry_id, e_ovr_add.details, 'reason', 'OverrideSecretReason88'),
        (e_ovr_rev.entry_id, e_ovr_rev.details, 'revoked_reason', 'RevokeSecretReason99'),
        (e_custom_cli_search.entry_id, e_custom_cli_search.details, 'query', 'UnmappableCliSecret00'),
    ]
    for entry_id, details, key, token in scoped_targets:
        val = str(details[key])
        s_idx = val.index(token)
        lib.redact_work_record_entry(
            pid,
            entry_id=entry_id,
            field=f'details.{key}',
            start=s_idx,
            end=s_idx + len(token),
            reason=f'Hide {key}',
            export_scope='redacted',
        )

    global_q_val = str(e_global_cli.details['query'])
    g_idx = global_q_val.index('GlobalCliQuerySecret66')
    lib.redact_work_record_entry(
        pid,
        entry_id=e_global_cli.entry_id,
        field='details.query',
        start=g_idx,
        end=g_idx + len('GlobalCliQuerySecret66'),
        reason='Hide global CLI query',
        export_scope='all',
    )

    # Scoped 'redacted' export (both HTML and Markdown) MUST hide EVERY secret in BOTH summary and details!
    red_html = lib.export_work_record(pid, fmt='html', export_scope='redacted')
    red_md = lib.export_work_record(pid, fmt='markdown', export_scope='redacted')
    assert red_html['active_redaction_count'] == len(scoped_targets) + 1
    assert red_md['active_redaction_count'] == len(scoped_targets) + 1
    assert 'class="redaction-marker"' in red_html['content']
    for rendered in (red_html['content'], red_md['content']):
        assert 'Redacted by ' in rendered
        for secret in (
            'AuthorQuerySecret11',
            'AgentQuerySecret22',
            'ClippedPreviewSecret33',
            'BoundaryStraddleSecret44',
            'Boun…',
            'TailOnlySecret55',
            'GlobalCliQuerySecret66',
            'ReadSecretTitle77',
            'ReadSecretLoc88',
            'HeadingReadSecret12',
            'ContentsSecretTitle99',
            'ReadUnitSecret11',
            'ReadUnitWorkSecret22',
            'pas_CiteSecret33',
            'sel_SelSecret44',
            'use_UseEventSecret66',
            'OverrideSecretReason88',
            'RevokeSecretReason99',
            'SecretCustomRule99',
            'custom_cmd',
            'UnmappableCliSecret00',
        ):
            assert secret not in rendered, f'{secret} leaked in redacted export'
        # Unredacted boilerplate and surrounding words remain intact!
        assert 'CLI search (exact) for' in rendered
        assert 'VisibleChapterHeading' in rendered
        assert 'Refused read under forbid_reading:' not in rendered
        assert "Refused agent command 'read'" not in rendered
        assert "enforces 'forbid_reading'" not in rendered
        assert 'Recorded Project AI policy override for forbid_reading:' in rendered
        assert 'First line approved.' in rendered

    # Full ('all') export keeps the global redaction masked while still showing 'redacted'-scoped items!
    full_html = lib.export_work_record(pid, fmt='html', export_scope='all')
    full_md = lib.export_work_record(pid, fmt='markdown', export_scope='all')
    assert full_html['active_redaction_count'] == 1
    assert full_md['active_redaction_count'] == 1
    for rendered in (full_html['content'], full_md['content']):
        assert 'GlobalCliQuerySecret66' not in rendered
        assert 'AuthorQuerySecret11' in rendered
        assert 'AgentQuerySecret22' in rendered
        assert 'OverrideSecretReason88' in rendered
