"""Tests for whole, byte-identical conversation archival, linking, unlinking, and export.

All test transcripts are 100% synthetic, invented prose — zero real conversation
text, IDs, or private paths ever enter the repository.
"""
from __future__ import annotations

import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import shutil
import stat
import sys

from fastapi.testclient import TestClient
import pytest

from book_library.cli import main as cli_main, parser as cli_parser, run as cli_run
from book_library.service import Library
from book_library.storage_maintenance import storage
from book_library.web import create_app
from book_library.work_record import (
    Actor,
    CONVERSATIONS_DIRNAME,
    CONVERSATION_META_FILENAME,
    CONVERSATION_RAW_FILENAME,
    ConversationNotFoundError,
    ExportContext,
    LOG_FILENAME,
    PENDING_FILENAME,
    WorkRecordIntegrityError,
    WorkRecordStore,
    build_entry,
    build_pending,
    canonical_json,
)
from book_library.work_record.conversations import read_transcript_source_file
from book_library.work_record.store import LOCK_FILENAME
from book_library.work_records import WORK_RECORDS_DIRNAME
from test_service import docx, seed


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = '\n'.join(json.dumps(obj, ensure_ascii=False) for obj in records) + '\n'
    path.write_bytes(text.encode('utf-8'))
    return path


def _synthetic_antigravity_transcript(
    path: Path,
    *,
    include_long_body: bool = False,
    include_xss: bool = False,
) -> Path:
    long_prompt_tail = (
        ' '.join(f'lighthouse-segment-{i}' for i in range(120)) + ' PROMPT_END_SENTINEL_ALPHA'
        if include_long_body
        else ''
    )
    long_reply_tail = (
        ' '.join(f'harbor-analysis-{i}' for i in range(120)) + ' REPLY_END_SENTINEL_OMEGA'
        if include_long_body
        else ''
    )
    xss_bit = (
        '\n# Injected Markdown Heading\n<script>window.convXss = true;</script><img src=x onerror=alert(1)>'
        if include_xss
        else ''
    )
    records = [
        {
            'step_index': 0,
            'type': 'USER_INPUT',
            'source': 'USER_EXPLICIT',
            'status': 'DONE',
            'created_at': '2026-12-01T14:00:00Z',
            'content': (
                'Compare two nineteenth-century coastal lantern designs from our synthetic maritime notes. '
                + long_prompt_tail
                + xss_bit
            ).strip(),
        },
        {
            'step_index': 1,
            'type': 'PLANNER_RESPONSE',
            'source': 'MODEL',
            'status': 'DONE',
            'created_at': '2026-12-01T14:00:05Z',
            'model': 'synthetic-planner-v1',
            'thinking': 'Checking Fresnel lens notes and brass reflector entries before summarizing.' + xss_bit,
            'tool_calls': [
                {
                    'name': 'search_synthetic_notes',
                    'args': {'query': 'coastal lantern optics' + (' <script>alert(2)</script>' if include_xss else '')},
                }
            ],
            'content': (
                'The parabolic brass reflector concentrated beam light horizontally, while the stepped glass lens '
                'reduced dispersion across foggy straits. '
                + long_reply_tail
                + xss_bit
            ).strip(),
            'input_tokens': 140,
            'output_tokens': 95,
            'cache_read_tokens': 20,
        },
        {
            'step_index': 2,
            'type': 'GENERIC',
            'source': 'MODEL',
            'status': 'DONE',
            'created_at': '2026-12-01T14:00:06Z',
            'content': 'Synthetic tool step returned 2 archival catalog entries.',
        },
        {
            'step_index': 3,
            'type': 'SYSTEM_MESSAGE',
            'source': 'SYSTEM',
            'status': 'DONE',
            'created_at': '2026-12-01T14:00:10Z',
            'content': 'Session checkpoint recorded cleanly.',
        },
        {
            'step_index': 4,
            'type': 'USER_INPUT',
            'source': 'USER_EXPLICIT',
            'status': 'DONE',
            'created_at': '2026-12-01T14:01:00Z',
            'content': 'Draft two follow-up questions I can verify in the printed harbor almanac.',
        },
        {
            'step_index': 5,
            'type': 'PLANNER_RESPONSE',
            'source': 'MODEL',
            'status': 'DONE',
            'created_at': '2026-12-01T14:01:08Z',
            'model': 'synthetic-planner-v1',
            'content': '1. Which winter storms prompted the 1854 lamp upgrade?\n2. What oil consumption figures appear in the keeper ledger?',
        },
    ]
    return _write_jsonl(path, records)


def _synthetic_codex_session(path: Path, *, include_xss: bool = False) -> Path:
    xss_bit = '\n## Fake Codex Heading\n<script>window.codexXss = true;</script>' if include_xss else ''
    records = [
        {
            'timestamp': '2026-12-01T15:00:00Z',
            'type': 'session_meta',
            'payload': {
                'id': 'syn_codex_session_01',
                'session_id': 'syn_codex_session_01',
                'timestamp': '2026-12-01T15:00:00Z',
                'cli_version': '0.0.1-synthetic',
                'model_provider': 'synthetic_provider',
                'originator': 'codex_cli_synthetic',
            },
        },
        {
            'timestamp': '2026-12-01T15:00:01Z',
            'type': 'turn_context',
            'payload': {
                'turn_id': 'turn_001',
                'model': 'synthetic-codex-model',
                'effort': 'medium',
            },
        },
        {
            'timestamp': '2026-12-01T15:00:02Z',
            'type': 'response_item',
            'payload': {
                'type': 'message',
                'id': 'msg_dev_1',
                'role': 'developer',
                'content': [{'type': 'input_text', 'text': 'Cite only verified passages from the synthetic maritime archive.'}],
            },
        },
        {
            'timestamp': '2026-12-01T15:00:05Z',
            'type': 'response_item',
            'payload': {
                'type': 'message',
                'id': 'msg_user_1',
                'role': 'user',
                'content': [
                    {
                        'type': 'input_text',
                        'text': 'List three structural motifs in the synthetic tide-table essays.' + xss_bit,
                    }
                ],
            },
        },
        # Mirror event_msg item_completed with identical id MUST NOT duplicate the user turn.
        {
            'timestamp': '2026-12-01T15:00:05Z',
            'type': 'event_msg',
            'payload': {
                'type': 'item_completed',
                'item': {
                    'type': 'UserMessage',
                    'id': 'msg_user_1',
                    'content': [{'type': 'input_text', 'text': 'List three structural motifs in the synthetic tide-table essays.' + xss_bit}],
                },
            },
        },
        {
            'timestamp': '2026-12-01T15:00:07Z',
            'type': 'response_item',
            'payload': {
                'type': 'reasoning',
                'id': 'rsn_1',
                'summary': [{'type': 'summary_text', 'text': 'Inspecting synthetic essay index entries.'}],
                'content': [],
            },
        },
        # Encrypted-only reasoning placeholder counted as telemetry without cluttering turns.
        {
            'timestamp': '2026-12-01T15:00:08Z',
            'type': 'response_item',
            'payload': {
                'type': 'reasoning',
                'id': 'rsn_enc',
                'encrypted_content': 'opaque-synthetic-ciphertext',
                'summary': [],
            },
        },
        {
            'timestamp': '2026-12-01T15:00:09Z',
            'type': 'response_item',
            'payload': {
                'type': 'function_call',
                'id': 'fc_1',
                'call_id': 'call_syn_01',
                'name': 'lookup_synthetic_index',
                'arguments': json.dumps({'topic': 'tide tables', 'limit': 3}),
            },
        },
        {
            'timestamp': '2026-12-01T15:00:10Z',
            'type': 'response_item',
            'payload': {
                'type': 'function_call_output',
                'id': 'fco_1',
                'call_id': 'call_syn_01',
                'name': 'lookup_synthetic_index',
                'output': 'Found 3 synthetic essays: Lunar Drift, Harbor Gauges, Equinox Charts.',
            },
        },
        {
            'timestamp': '2026-12-01T15:00:12Z',
            'type': 'response_item',
            'payload': {
                'type': 'message',
                'id': 'msg_asst_1',
                'role': 'assistant',
                'content': [
                    {
                        'type': 'output_text',
                        'text': 'Three recurring motifs appear: lunar periodicity, calibrated brass gauges, and seasonal equinox tables.' + xss_bit,
                    }
                ],
            },
        },
        # Mirror event_msg item_completed with identical id MUST NOT duplicate the assistant turn.
        {
            'timestamp': '2026-12-01T15:00:12Z',
            'type': 'event_msg',
            'payload': {
                'type': 'item_completed',
                'item': {
                    'type': 'AgentMessage',
                    'id': 'msg_asst_1',
                    'content': [{'type': 'output_text', 'text': 'Three recurring motifs appear: lunar periodicity, calibrated brass gauges, and seasonal equinox tables.' + xss_bit}],
                },
            },
        },
        {
            'timestamp': '2026-12-01T15:00:13Z',
            'type': 'event_msg',
            'payload': {
                'type': 'token_count',
                'info': {'total_token_usage': {'total_tokens': 320}},
            },
        },
        {
            'timestamp': '2026-12-01T15:00:14Z',
            'type': 'token_usage_record',
            'payload': {'session_id': 'syn_codex_session_01', 'usage': {'total_tokens': 320}},
        },
    ]
    return _write_jsonl(path, records)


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
    return {
        'Origin': 'http://localhost',
        'X-CSRF-Token': boot.json()['csrf'],
        'Content-Type': 'application/json',
    }


def test_import_both_formats_byte_identical_dedupe_and_grown_snapshot(tmp_path):
    store = WorkRecordStore(tmp_path / 'records')
    ag_src = _synthetic_antigravity_transcript(tmp_path / 'ag' / 'transcript_full.jsonl')
    cx_src = _synthetic_codex_session(tmp_path / 'codex' / 'rollout-2026-12-01.jsonl')

    ag_original = ag_src.read_bytes()
    cx_original = cx_src.read_bytes()

    # Auto-detect imports both Antigravity and Codex byte-for-byte identically.
    ag_res = store.import_conversation(
        ag_src,
        fmt='auto',
        title='Maritime Lantern Brainstorm',
        imported_at='2026-12-01T16:00:00+00:00',
    )
    assert ag_res['already_imported'] is False
    ag_conv = ag_res['conversation']
    assert ag_conv['format'] == 'antigravity'
    assert ag_conv['content_sha256'] == hashlib.sha256(ag_original).hexdigest()
    assert ag_conv['byte_size'] == len(ag_original)
    assert ag_conv['source_path'] == str(ag_src)
    assert ag_conv['imported_at'] == '2026-12-01T16:00:00+00:00'
    assert ag_conv['user_prompt_count'] == 2
    assert ag_conv['assistant_response_count'] == 2
    assert ag_conv['has_truncated_source_fields'] is False
    assert store.read_conversation_bytes(ag_conv['conversation_id']) == ag_original
    assert ag_src.read_bytes() == ag_original  # Original source file untouched.

    cx_res = store.import_conversation(
        cx_src,
        fmt='codex',
        imported_at='2026-12-01T16:05:00+00:00',
    )
    assert cx_res['already_imported'] is False
    cx_conv = cx_res['conversation']
    assert cx_conv['format'] == 'codex'
    assert cx_conv['source_session_id'] == 'syn_codex_session_01'
    assert cx_conv['content_sha256'] == hashlib.sha256(cx_original).hexdigest()
    assert cx_conv['byte_size'] == len(cx_original)
    assert cx_conv['source_path'] == str(cx_src)
    assert cx_conv['user_prompt_count'] == 1
    assert cx_conv['assistant_response_count'] == 2  # 1 reasoning summary + 1 assistant message (no duplicate from item_completed)
    assert cx_conv['tool_event_count'] == 2  # function_call + function_call_output
    assert store.read_conversation_bytes(cx_conv['conversation_id']) == cx_original
    assert cx_src.read_bytes() == cx_original

    # Re-importing identical bytes deduplicates cleanly without mutating the archived copy.
    ag_dup = store.import_conversation(ag_src, fmt='antigravity')
    assert ag_dup['already_imported'] is True
    assert ag_dup['conversation']['conversation_id'] == ag_conv['conversation_id']
    assert ag_dup['conversation']['imported_at'] == '2026-12-01T16:00:00+00:00'

    # Growing the transcript on disk creates a NEW immutable snapshot without overwriting the first.
    grown_line = json.dumps({
        'step_index': 6,
        'type': 'USER_INPUT',
        'source': 'USER_EXPLICIT',
        'status': 'DONE',
        'created_at': '2026-12-01T14:05:00Z',
        'content': 'One more follow-up on beacon foghorns.',
    }) + '\n'
    ag_src.write_bytes(ag_original + grown_line.encode('utf-8'))
    ag_v2 = store.import_conversation(ag_src, fmt='auto', title='Maritime Lantern Brainstorm (extended)')
    assert ag_v2['already_imported'] is False
    assert ag_v2['conversation']['conversation_id'] != ag_conv['conversation_id']
    assert store.read_conversation_bytes(ag_conv['conversation_id']) == ag_original
    assert store.read_conversation_bytes(ag_v2['conversation']['conversation_id']) == ag_src.read_bytes()

    # Format mismatch is rejected cleanly.
    with pytest.raises(ValueError, match='format mismatch'):
        store.import_conversation(ag_src, fmt='codex')
    with pytest.raises(ValueError, match='format mismatch'):
        store.import_conversation(cx_src, fmt='antigravity')

    # Event-only Codex log (no response_item messages) also parses author prompts and responses.
    ev_only = _write_jsonl(
        tmp_path / 'codex' / 'event-only.jsonl',
        [
            {'timestamp': '2026-12-01T17:00:00Z', 'type': 'session_meta', 'payload': {'id': 'syn_ev_01'}},
            {'timestamp': '2026-12-01T17:00:02Z', 'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Summarize the synthetic beacon notes.'}},
            {'timestamp': '2026-12-01T17:00:05Z', 'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': 'Beacon notes describe three coastal signal lamps.'}},
        ],
    )
    ev_res = store.import_conversation(ev_only, fmt='codex')
    assert ev_res['conversation']['user_prompt_count'] == 1
    assert ev_res['conversation']['assistant_response_count'] == 1


def test_import_security_and_boundary_guards(tmp_path):
    store = WorkRecordStore(tmp_path / 'records')
    valid_src = _synthetic_antigravity_transcript(tmp_path / 'valid.jsonl')

    # Reject symlink to file & dangling symlink.
    sym = tmp_path / 'symlink.jsonl'
    sym.symlink_to(valid_src)
    with pytest.raises(ValueError, match='symbolic link'):
        store.import_conversation(sym)

    dangling = tmp_path / 'dangling.jsonl'
    dangling.symlink_to(tmp_path / 'missing.jsonl')
    with pytest.raises(ValueError, match='symbolic link'):
        store.import_conversation(dangling)

    # Reject directory, traversal, empty, whitespace, binary, corrupt JSON, unrecognized schema, mixed schema, oversize.
    with pytest.raises(ValueError, match='directory'):
        store.import_conversation(tmp_path)

    with pytest.raises(ValueError, match='traversal'):
        store.import_conversation(str(tmp_path / 'sub' / '..' / 'valid.jsonl'))

    empty = tmp_path / 'empty.jsonl'
    empty.write_bytes(b'')
    with pytest.raises(ValueError, match='empty'):
        store.import_conversation(empty)

    blank = tmp_path / 'blank.jsonl'
    blank.write_text('   \n\n  ', encoding='utf-8')
    with pytest.raises(ValueError, match='no JSON records'):
        store.import_conversation(blank)

    binary = tmp_path / 'binary.jsonl'
    binary.write_bytes(b'\xff\xfe\x00\x01')
    with pytest.raises(ValueError, match='UTF-8'):
        store.import_conversation(binary)

    corrupt = tmp_path / 'corrupt.jsonl'
    corrupt.write_text('{"type":"USER_INPUT"}\nnot-json\n', encoding='utf-8')
    with pytest.raises(ValueError, match='not valid JSON'):
        store.import_conversation(corrupt)

    non_obj = tmp_path / 'array.jsonl'
    non_obj.write_text('[1, 2, 3]\n', encoding='utf-8')
    with pytest.raises(ValueError, match='JSON object'):
        store.import_conversation(non_obj)

    unrelated = _write_jsonl(tmp_path / 'unrelated.jsonl', [{'hello': 'world'}])
    with pytest.raises(ValueError, match='Could not recognize'):
        store.import_conversation(unrelated)

    mixed = _write_jsonl(
        tmp_path / 'mixed.jsonl',
        [
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': 'Hi'},
            {'type': 'session_meta', 'payload': {'id': 'syn_mix'}},
        ],
    )
    with pytest.raises(ValueError, match='mixes Antigravity and Codex'):
        store.import_conversation(mixed)

    # Compact Antigravity transcript with truncated_fields MUST be rejected and point to transcript_full.jsonl.
    compact_ag = _write_jsonl(
        tmp_path / 'transcript.jsonl',
        [
            {
                'step_index': 0,
                'type': 'USER_INPUT',
                'source': 'USER_EXPLICIT',
                'status': 'DONE',
                'created_at': '2026-12-01T14:00:00Z',
                'content': 'Short question.',
            },
            {
                'step_index': 1,
                'type': 'GENERIC',
                'source': 'MODEL',
                'status': 'DONE',
                'created_at': '2026-12-01T14:00:05Z',
                'content': 'Truncated synthetic output...',
                'truncated_fields': ['content'],
            },
        ],
    )
    with pytest.raises(ValueError, match='transcript_full.jsonl'):
        store.import_conversation(compact_ag)
    assert store.list_conversations() == []

    with pytest.raises(ValueError, match='maximum supported size'):
        read_transcript_source_file(valid_src, max_bytes=32)

    # Reject invalid conversation IDs & symlinked _conversations directory.
    with pytest.raises(ValueError, match='Invalid conversation identifier'):
        store.get_conversation('../escape')
    with pytest.raises(ConversationNotFoundError):
        store.get_conversation('conv_' + 'a' * 24)

    outside = tmp_path / 'outside-conv'
    outside.mkdir()
    store_sym = WorkRecordStore(tmp_path / 'records-sym')
    (tmp_path / 'records-sym').mkdir()
    (tmp_path / 'records-sym' / CONVERSATIONS_DIRNAME).symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='ordinary directory'):
        store_sym.import_conversation(valid_src)


def test_multi_project_link_append_only_unlink_relink_and_archive_tamper(tmp_path):
    store = WorkRecordStore(tmp_path / 'records')
    ag_src = _synthetic_antigravity_transcript(tmp_path / 'transcript.jsonl')
    ag_bytes = ag_src.read_bytes()
    imported = store.import_conversation(ag_src, title='Shared Maritime Research Chat')
    cid = imported['conversation']['conversation_id']

    # Link ONE conversation to TWO projects atomically.
    linked = store.link_conversation(
        cid,
        ['proj_alpha', 'proj_beta'],
        actor=Actor.user('J. Author'),
        producer='standalone_tool',
        note='Shared chat covering both papers.',
        timestamp='2026-12-01T16:10:00+00:00',
    )
    assert linked['linked_record_ids'] == ['proj_alpha', 'proj_beta']
    assert len(linked['entries']) == 2
    assert store.verify('proj_alpha').valid is True
    assert store.verify('proj_beta').valid is True

    # Preflight atomicity: attempting to link [proj_gamma, proj_alpha] fails before creating proj_gamma!
    with pytest.raises(ValueError, match='already linked'):
        store.link_conversation(cid, ['proj_gamma', 'proj_alpha'])
    assert not (store.base_dir / 'proj_gamma').exists()
    assert store.verify('proj_gamma').status == 'empty'
    assert store.entries('proj_gamma') == []

    # Unlink preflight also refuses without creating an empty directory for an unlinked project!
    with pytest.raises(ValueError, match='not currently linked'):
        store.unlink_conversation(cid, ['proj_never_linked'])
    assert not (store.base_dir / 'proj_never_linked').exists()

    # Archive lists both linked records.
    all_convs = store.list_conversations()
    assert len(all_convs) == 1
    assert all_convs[0]['linked_record_ids'] == ['proj_alpha', 'proj_beta']

    # Unlink from proj_alpha ONLY: appends conversation_unlinked entry, keeps archive intact, keeps proj_beta linked!
    unlinked = store.unlink_conversation(
        cid,
        ['proj_alpha'],
        actor=Actor.user('J. Author'),
        producer='standalone_tool',
        reason='Moved lamp notes solely to Project Beta.',
        timestamp='2026-12-01T16:20:00+00:00',
    )
    assert unlinked['archived_copy_retained'] is True
    assert store.verify('proj_alpha').valid is True
    assert [e.entry_type for e in store.entries('proj_alpha')] == [
        'conversation_linked',
        'conversation_unlinked',
    ]
    assert store.read_conversation_bytes(cid) == ag_bytes  # Archived transcript NEVER deleted!

    # Export of proj_alpha has 0 currently linked transcripts (but keeps link/unlink timeline entries);
    # Export of proj_beta STILL includes the full transcript!
    alpha_md = store.export_markdown('proj_alpha')
    beta_md = store.export_markdown('proj_beta')
    assert 'No agent conversations are currently linked to this project.' in alpha_md
    assert 'Moved lamp notes solely to Project Beta.' in alpha_md
    assert 'Compare two nineteenth-century coastal lantern designs' in beta_md

    # Cannot unlink twice when already unlinked.
    with pytest.raises(ValueError, match='not currently linked'):
        store.unlink_conversation(cid, ['proj_alpha'])

    # Re-link back to proj_alpha appends a third chained entry and restores full transcript in export.
    store.link_conversation(cid, ['proj_alpha'], note='Re-linked for appendix.')
    assert store.verify('proj_alpha').valid is True
    assert [e.entry_type for e in store.entries('proj_alpha')] == [
        'conversation_linked',
        'conversation_unlinked',
        'conversation_linked',
    ]
    assert 'Compare two nineteenth-century coastal lantern designs' in store.export_markdown('proj_alpha')

    # Tamper with archived transcript bytes on disk: verify() detects mismatch, append() refuses, export() warns safely!
    archive_file = tmp_path / 'records' / CONVERSATIONS_DIRNAME / cid / CONVERSATION_RAW_FILENAME
    archive_file.write_bytes(ag_bytes + b' ')
    tampered_verify = store.verify('proj_beta')
    assert tampered_verify.valid is False
    assert tampered_verify.status == 'tampered'
    assert any(i.code == 'conversation_hash_mismatch' for i in tampered_verify.issues)
    with pytest.raises(WorkRecordIntegrityError):
        store.append('proj_beta', actor=Actor.user(), entry_type='author_note', summary='Blocked after archive tamper.')
    tampered_html = store.export_html('proj_beta')
    assert 'Integrity warning:' in tampered_html
    assert 'Archive integrity warning:' in tampered_html

    # Restore bytes, test meta.json provenance tampering detection, then test missing archive after unlink!
    archive_file.write_bytes(ag_bytes)
    assert store.verify('proj_beta').valid is True

    meta_file = tmp_path / 'records' / CONVERSATIONS_DIRNAME / cid / 'meta.json'
    original_meta = meta_file.read_text(encoding='utf-8')
    tampered_meta = json.loads(original_meta)
    tampered_meta['source_path'] = '/tampered/fake-path.jsonl'
    meta_file.write_text(json.dumps(tampered_meta, indent=2) + '\n', encoding='utf-8')
    meta_verify = store.verify('proj_beta')
    assert meta_verify.valid is False
    assert any(i.code == 'conversation_meta_mismatch' for i in meta_verify.issues)
    # inspect() and export() must agree with verify() and fail closed on meta.json provenance tampering!
    meta_inspect = store.inspect('proj_beta')
    assert meta_inspect['verification']['valid'] is False
    assert meta_inspect['linked_conversations'][0]['integrity_valid'] is False
    assert 'source_path' in meta_inspect['linked_conversations'][0]['integrity_error']
    meta_html = store.export_html('proj_beta')
    meta_md = store.export_markdown('proj_beta')
    assert 'Archive integrity warning:' in meta_html
    assert 'Archive integrity warning:' in meta_md
    meta_file.write_text(original_meta, encoding='utf-8')
    assert store.verify('proj_beta').valid is True

    store.unlink_conversation(cid, ['proj_alpha', 'proj_beta'])
    assert store.verify('proj_beta').valid is True
    archive_file.unlink()
    missing_verify = store.verify('proj_beta')
    assert missing_verify.valid is False
    assert any(i.code == 'missing_conversation_archive' for i in missing_verify.issues)


def test_full_export_order_speaker_distinction_no_excerpts_xss_and_outline(tmp_path):
    store = WorkRecordStore(tmp_path / 'records')
    ag_src = _synthetic_antigravity_transcript(
        tmp_path / 'ag_full.jsonl',
        include_long_body=True,
        include_xss=True,
    )
    cx_src = _synthetic_codex_session(tmp_path / 'codex_full.jsonl', include_xss=True)

    # Record author's own work, manual AI entry, and both linked conversations.
    store.append(
        'proj_export',
        actor=Actor.user('J. Author'),
        entry_type='author_note',
        category='author_work',
        summary='Drafted thesis outline from primary synthetic maritime notes.',
        timestamp='2026-12-01T13:00:00+00:00',
    )
    store.add_manual_ai_entry(
        'proj_export',
        event_date='2026-12-01',
        tool='External Spell Checker',
        description='Checked hyphenation in section 2.',
        actor=Actor.user('J. Author'),
        timestamp='2026-12-01T13:30:00+00:00',
    )
    ag_imp = store.import_conversation(ag_src, title='Antigravity Lantern Chat <script>alert(3)</script>')
    cx_imp = store.import_conversation(cx_src, title='Codex Tide Tables Chat')
    store.link_conversation(ag_imp['conversation']['conversation_id'], ['proj_export'], note='Primary chat.')
    store.link_conversation(cx_imp['conversation']['conversation_id'], ['proj_export'], note='Secondary chat.')

    ctx = ExportContext(
        project_id='proj_export',
        project_title='Coastal Optics Essay',
        parent_label='Course: Maritime Studies (Spring 2027)',
        author_label='Author',
        generated_at='2026-12-01T18:00:00+00:00',
    )
    html_doc = store.export_html('proj_export', context=ctx)
    md_doc = store.export_markdown('proj_export', context=ctx)

    # 1. Section order preserved: Author's work FIRST -> AI assistance -> Linked conversations -> Timeline -> Verification.
    assert html_doc.index('id="authors-work"') < html_doc.index('id="ai-assistance"')
    assert html_doc.index('id="ai-assistance"') < html_doc.index('id="linked-conversations"')
    assert html_doc.index('id="linked-conversations"') < html_doc.index('id="complete-timeline"')
    assert html_doc.index('id="complete-timeline"') < html_doc.index('id="chain-verification"')

    assert md_doc.index("## Process summary: Author's work") < md_doc.index('## AI assistance')
    assert md_doc.index('## AI assistance') < md_doc.index('## Linked agent conversations (full transcripts)')
    assert md_doc.index('## Linked agent conversations (full transcripts)') < md_doc.index('## Complete evidence timeline')
    assert md_doc.index('## Complete evidence timeline') < md_doc.index('## Integrity and verification')

    # 2. Conversations are included IN FULL (never excerpted) — end sentinels of >2,000-char turns appear verbatim!
    for doc in (html_doc, md_doc):
        assert 'PROMPT_END_SENTINEL_ALPHA' in doc
        assert 'REPLY_END_SENTINEL_OMEGA' in doc
        assert 'Draft two follow-up questions I can verify in the printed harbor almanac.' in doc
        assert 'Three recurring motifs appear: lunar periodicity, calibrated brass gauges, and seasonal equinox tables.' in doc
        assert 'lookup_synthetic_index' in doc
        # Codex item_completed mirror must not duplicate the user prompt twice!
        assert doc.count('List three structural motifs in the synthetic tide-table essays.') == 1

    # 3. Author prompts are structurally and visually distinguished from assistant responses.
    assert 'transcript-turn--user' in html_doc
    assert 'data-speaker-role="user"' in html_doc
    assert 'speaker-badge--user' in html_doc
    assert 'transcript-turn--assistant' in html_doc
    assert 'data-speaker-role="assistant"' in html_doc
    assert 'speaker-badge--assistant' in html_doc
    assert 'Turn 1 — Author prompt' in html_doc
    assert 'Turn 2 — Assistant response' in html_doc
    assert '#### Turn 1 — Author prompt' in md_doc
    assert '- **Speaker role:** Author prompt' in md_doc
    assert '- **Speaker role:** Assistant response' in md_doc

    # 4. Complete XSS safety and verbatim Markdown fenced blocks (no raw HTML, no > #, dynamic fences).
    assert '<script>' not in html_doc
    assert '<img ' not in html_doc
    assert '&lt;script&gt;window.convXss = true;&lt;/script&gt;' in html_doc
    assert '&lt;script&gt;window.codexXss = true;&lt;/script&gt;' in html_doc
    assert 'http://' not in html_doc and 'https://' not in html_doc

    def assert_verbatim_markdown(markdown_text: str) -> None:
        in_fence = False
        fence_len = 0
        outside_lines: list[str] = []
        inside_lines: list[str] = []
        for line in markdown_text.splitlines():
            assert not line.startswith('> #'), f'Blockquoted heading found in Markdown export: {line!r}'
            if not in_fence:
                stripped = line.lstrip()
                if stripped.startswith('```'):
                    run = len(stripped) - len(stripped.lstrip('`'))
                    in_fence = True
                    fence_len = run
                    continue
                outside_lines.append(line)
            else:
                stripped = line.strip()
                if stripped and set(stripped) == {'`'} and len(stripped) >= fence_len:
                    in_fence = False
                    fence_len = 0
                    continue
                inside_lines.append(line)
        assert not in_fence, 'Unclosed fenced code block in Markdown export.'
        outside_text = '\n'.join(outside_lines)
        inside_text = '\n'.join(inside_lines)
        assert '<script>' not in outside_text
        assert '<img ' not in outside_text
        assert '# Injected Markdown Heading' not in outside_lines
        assert '## Fake Codex Heading' not in outside_lines
        assert '<script>window.convXss = true;</script>' in inside_text
        assert '# Injected Markdown Heading' in inside_text
        assert '## Fake Codex Heading' in inside_text

    assert_verbatim_markdown(md_doc)


def test_codex_harness_wrappers_not_credited_to_author_and_markdown_verbatim_fences(tmp_path):
    """Codex harness wrappers with explicit provenance stay system events, prefix-only user messages stay visible and uncertain, and Markdown fences stay verbatim."""
    store = WorkRecordStore(tmp_path / 'records')
    special_body = (
        '# AGENTS.md synthetic note\n'
        '<environment_context>keep-visible</environment_context>\n'
        '<img src=x onerror=alert(1)>\n'
        'Path C:\\\\notes\\\\draft and *literal* plus snake_case\n'
        '```python\nprint("nested triple backticks")\n```'
    )
    codex_file = _write_jsonl(
        tmp_path / 'codex_harness.jsonl',
        [
            {'timestamp': '2026-12-01T15:00:00Z', 'type': 'session_meta', 'payload': {'id': 'syn_harness_01'}},
            {'timestamp': '2026-12-01T15:00:01Z', 'type': 'turn_context', 'payload': {'model': 'synthetic-codex-a'}},
            {
                'timestamp': '2026-12-01T15:00:02Z',
                'type': 'response_item',
                'payload': {
                    'type': 'message',
                    'id': 'wrap_agents',
                    'role': 'user',
                    'origin': 'harness',
                    'content': [{'type': 'input_text', 'text': '# AGENTS.md instructions for synthetic workspace\nStay local.'}],
                },
            },
            {
                'timestamp': '2026-12-01T15:00:03Z',
                'type': 'response_item',
                'payload': {
                    'type': 'message',
                    'id': 'wrap_env',
                    'role': 'user',
                    'source': 'system',
                    'content': [{'type': 'input_text', 'text': '<environment_context>\n  <shell>zsh</shell>\n</environment_context>'}],
                },
            },
            {
                'timestamp': '2026-12-01T15:00:04Z',
                'type': 'response_item',
                'payload': {
                    'type': 'message',
                    'id': 'wrap_user_instr',
                    'role': 'user',
                    'is_meta': True,
                    'content': [{'type': 'input_text', 'text': '<user_instructions>Keep citations verified.</user_instructions>'}],
                },
            },
            {
                'timestamp': '2026-12-01T15:00:05Z',
                'type': 'response_item',
                'payload': {
                    'type': 'message',
                    'id': 'wrap_hb',
                    'role': 'user',
                    'synthetic': True,
                    'content': [{'type': 'input_text', 'text': '<heartbeat>tick</heartbeat>'}],
                },
            },
            {
                'timestamp': '2026-12-01T15:00:05.500Z',
                'type': 'response_item',
                'payload': {
                    'type': 'message',
                    'id': 'uncertain_prefix_user',
                    'role': 'user',
                    'content': [{'type': 'input_text', 'text': '<environment_context> Why does this tag appear in logs?'}],
                },
            },
            {
                'timestamp': '2026-12-01T15:00:06Z',
                'type': 'response_item',
                'payload': {
                    'type': 'message',
                    'id': 'real_user_1',
                    'role': 'user',
                    'content': [{'type': 'input_text', 'text': 'Genuine author prompt:\n' + special_body}],
                },
            },
            {
                'timestamp': '2026-12-01T15:00:08Z',
                'type': 'response_item',
                'payload': {
                    'type': 'message',
                    'id': 'real_asst_1',
                    'role': 'assistant',
                    'content': [{'type': 'output_text', 'text': 'Genuine assistant answer with <script>alert(9)</script> and ````quad````.'}],
                },
            },
        ],
    )
    imp = store.import_conversation(codex_file, fmt='codex', title='Harness Separation Check')
    conv = imp['conversation']
    # The 4 wrappers with explicit provenance are verified system events; the prefix-only message
    # without provenance stays visible in user_prompt_count alongside the genuine author prompt.
    assert conv['user_prompt_count'] == 2
    assert conv['system_event_count'] == 4
    assert conv['assistant_response_count'] == 1

    store.link_conversation(conv['conversation_id'], ['proj_harness'])
    md_doc = store.export_markdown('proj_harness')
    html_doc = store.export_html('proj_harness')

    # Verified harness wrappers are labelled as harness context; prefix-only user-role messages
    # stay visible as user turns with an explicit uncertain-origin label (never verified harness).
    assert html_doc.count('data-speaker-role="user"') == 2
    assert html_doc.count('data-speaker-role="system"') == 4
    assert 'Harness context (sent as user role)' in html_doc
    assert 'Harness context (sent as user role)' in md_doc
    assert 'User-role message (origin uncertain — possible harness context)' in html_doc
    assert 'User-role message (origin uncertain — possible harness context)' in md_doc
    assert 'Why does this tag appear in logs?' in html_doc
    assert 'Why does this tag appear in logs?' in md_doc
    assert '#### Turn 5 — User-role message (origin uncertain — possible harness context)' in md_doc
    assert '#### Turn 6 — Author prompt' in md_doc

    # Dynamic fences: nested ``` uses ```` fence, nested ```` uses ````` fence; no raw HTML or > # outside fences!
    assert '````text\nGenuine author prompt:' in md_doc
    assert '`````text\nGenuine assistant answer' in md_doc
    in_fence = False
    fence_len = 0
    outside: list[str] = []
    inside: list[str] = []
    for line in md_doc.splitlines():
        assert not line.startswith('> #')
        if not in_fence:
            stripped = line.lstrip()
            if stripped.startswith('```'):
                in_fence = True
                fence_len = len(stripped) - len(stripped.lstrip('`'))
                continue
            outside.append(line)
        else:
            stripped = line.strip()
            if stripped and set(stripped) == {'`'} and len(stripped) >= fence_len:
                in_fence = False
                fence_len = 0
                continue
            inside.append(line)
    assert not in_fence
    outside_blob = '\n'.join(outside)
    inside_blob = '\n'.join(inside)
    for danger in ('<script>', '<img ', '<environment_context>', '<heartbeat>'):
        assert danger not in outside_blob
        assert danger in inside_blob
    assert 'Path C:\\\\notes\\\\draft and *literal* plus snake_case' in inside_blob

    # 5. Dark-mode @media print resets all new conversation CSS custom properties with paper-safe dark ink.
    assert '--user-bg: #ffffff;' in html_doc
    assert '--user-badge-bg: #e6e6e6;' in html_doc
    assert '--user-badge-ink: #000000;' in html_doc
    assert 'border: 2px solid #000000;' in html_doc
    assert '--assistant-bg: #ffffff;' in html_doc
    assert '--tool-bg: #ffffff;' in html_doc

    # 6. Strict heading hierarchy (single h1, zero skipped levels) & unique DOM IDs.
    class OutlineParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.headings: list[int] = []
            self.ids: list[str] = []
            self.tags: set[str] = set()

        def handle_starttag(self, tag, attrs):
            self.tags.add(tag)
            attr_map = dict(attrs)
            if 'id' in attr_map:
                self.ids.append(attr_map['id'])
            if tag in {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}:
                self.headings.append(int(tag[1]))

    parser = OutlineParser()
    parser.feed(html_doc)
    assert 'script' not in parser.tags
    assert parser.headings.count(1) == 1
    assert parser.headings[0] == 1
    for prev, curr in zip(parser.headings, parser.headings[1:]):
        assert curr <= prev + 1, f'Skipped heading level: h{prev} -> h{curr}'
    assert len(parser.ids) == len(set(parser.ids))


def test_cli_conversation_import_multi_link_unlink_list_verify_and_export(tmp_path, monkeypatch, capsys):
    root = tmp_path / 'books'
    course = _run_cli(root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Maritime History')
    p1 = _run_cli(root, 'project', 'create', '--title', 'Essay One', '--course', course['id'])
    p2 = _run_cli(root, 'project', 'create', '--title', 'Essay Two', '--course', course['id'])
    disabled = _run_cli(root, 'project', 'create', '--title', 'Disabled Standalone')

    ag_src = _synthetic_antigravity_transcript(tmp_path / 'ag.jsonl')
    cx_src = _synthetic_codex_session(tmp_path / 'codex.jsonl')

    # Importing with a disabled target project OR invalid link note fails cleanly BEFORE archiving!
    with pytest.raises(ValueError, match='Enable the Project work record'):
        _run_cli(
            root,
            'work-record',
            'import-conversation',
            '--file',
            str(ag_src),
            '--project',
            p1['id'],
            '--project',
            disabled['id'],
        )
    assert _run_cli(root, 'work-record', 'list-conversations')['conversations'] == []

    with pytest.raises(ValueError, match='control characters'):
        Library(root).import_work_record_conversation(
            ag_src,
            project_ids=[p1['id']],
            note='Bad\x00note',
        )
    assert _run_cli(root, 'work-record', 'list-conversations')['conversations'] == []

    # Import Antigravity conversation and link to BOTH p1 and p2 in one CLI command.
    imp = _run_cli(
        root,
        'work-record',
        'import-conversation',
        '--file',
        str(ag_src),
        '--format',
        'antigravity',
        '--title',
        'Lantern Design Chat',
        '--project',
        p1['id'],
        '--project',
        p2['id'],
        '--note',
        'Covers both essays.',
    )
    ag_cid = imp['conversation']['conversation_id']
    assert imp['linked_project_ids'] == [p1['id'], p2['id']]

    # Import Codex conversation without linking yet, then link via link-conversation as a named agent.
    cx_imp = _run_cli(
        root,
        'work-record',
        'import-conversation',
        '--file',
        str(cx_src),
        '--format',
        'codex',
        '--title',
        'Tide Table Session',
    )
    cx_cid = cx_imp['conversation']['conversation_id']
    assert cx_imp['linked_project_ids'] == []

    linked_cx = _run_cli(
        root,
        'work-record',
        'link-conversation',
        p1['id'],
        '--conversation',
        cx_cid,
        '--actor-kind',
        'agent',
        '--actor-name',
        'Codex Assistant',
    )
    assert linked_cx['linked_project_ids'] == [p1['id']]
    assert linked_cx['entries'][0]['actor']['kind'] == 'agent'

    # List conversations library-wide and per-project.
    all_list = _run_cli(root, 'work-record', 'list-conversations')
    assert len(all_list['conversations']) == 2
    p2_list = _run_cli(root, 'work-record', 'list-conversations', p2['id'])
    assert [c['conversation_id'] for c in p2_list['linked_conversations']] == [ag_cid]
    assert [c['conversation_id'] for c in p2_list['available_conversations']] == [cx_cid]

    # Unlink Antigravity conversation from p1 via CLI; archive stays intact and p2 stays linked.
    unlinked = _run_cli(
        root,
        'work-record',
        'unlink-conversation',
        p1['id'],
        '--conversation',
        ag_cid,
        '--reason',
        'Moved solely to Essay Two.',
    )
    assert unlinked['archived_copy_retained'] is True

    # Verify both chains exit 0 cleanly.
    for pid in (p1['id'], p2['id']):
        code, out, err = _cli_main(monkeypatch, capsys, root, 'work-record', 'verify', pid, '--json')
        assert code == 0 and err == ''
        assert json.loads(out)['valid'] is True

    # Export Markdown from p1 (has Codex full transcript, NOT Antigravity full transcript) & p2 (has Antigravity full).
    code1, p1_md, _ = _cli_main(monkeypatch, capsys, root, 'work-record', 'export', p1['id'], '--format', 'md')
    assert code1 == 0
    assert 'Tide Table Session' in p1_md
    assert 'Three recurring motifs appear' in p1_md
    assert 'Compare two nineteenth-century coastal lantern designs' not in p1_md

    code2, p2_md, _ = _cli_main(monkeypatch, capsys, root, 'work-record', 'export', p2['id'], '--format', 'markdown')
    assert code2 == 0
    assert 'Compare two nineteenth-century coastal lantern designs' in p2_md


def test_web_conversation_routes_csrf_and_multi_project_workflow(tmp_path):
    lib = Library(tmp_path / 'books')
    course = lib.create_course(term='Spring 2027', title='Maritime Seminar')
    p1 = lib.create_project(title='Paper One', course_id=course['id'])
    p2 = lib.create_project(title='Paper Two', course_id=course['id'])
    ag_src = _synthetic_antigravity_transcript(tmp_path / 'ag_web.jsonl')
    cx_src = _synthetic_codex_session(tmp_path / 'cx_web.jsonl')

    app = create_app(lib, enable_intake_worker=False)
    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)

        # Negative CSRF & cross-origin checks on ALL 3 new conversation POST routes.
        post_cases = [
            (
                f'/api/ui/projects/{p1["id"]}/work-record/conversations/import',
                {'source_path': str(ag_src), 'format': 'auto'},
            ),
            (
                f'/api/ui/projects/{p1["id"]}/work-record/conversations/link',
                {'conversation_id': 'conv_' + 'a' * 24},
            ),
            (
                f'/api/ui/projects/{p1["id"]}/work-record/conversations/unlink',
                {'conversation_id': 'conv_' + 'a' * 24},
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

        # Import Antigravity & Codex transcripts into Paper One.
        imp_ag = client.post(
            f'/api/ui/projects/{p1["id"]}/work-record/conversations/import',
            headers=headers,
            json={
                'fields': {
                    'source_path': str(ag_src),
                    'format': 'antigravity',
                    'title': 'Web Lantern Chat',
                    'note': 'Imported over UI.',
                }
            },
        )
        assert imp_ag.status_code == 200
        wr1 = imp_ag.json()['data']['work_record']
        assert len(wr1['linked_conversations']) == 1
        ag_cid = wr1['linked_conversations'][0]['conversation_id']

        imp_cx = client.post(
            f'/api/ui/projects/{p1["id"]}/work-record/conversations/import',
            headers=headers,
            json={'fields': {'source_path': str(cx_src), 'format': 'auto', 'title': 'Web Codex Chat'}},
        )
        assert imp_cx.status_code == 200
        assert len(imp_cx.json()['data']['work_record']['linked_conversations']) == 2

        # Link already-archived Antigravity conversation to Paper Two.
        link_p2 = client.post(
            f'/api/ui/projects/{p2["id"]}/work-record/conversations/link',
            headers=headers,
            json={'fields': {'conversation_id': ag_cid, 'note': 'Shared with Paper Two.'}},
        )
        assert link_p2.status_code == 200
        assert len(link_p2.json()['data']['work_record']['linked_conversations']) == 1

        # Unlink from Paper One via UI route (appends entry, retains archive).
        unlink_p1 = client.post(
            f'/api/ui/projects/{p1["id"]}/work-record/conversations/unlink',
            headers=headers,
            json={'fields': {'conversation_id': ag_cid, 'reason': 'Belongs to Paper Two.'}},
        )
        assert unlink_p1.status_code == 200
        assert len(unlink_p1.json()['data']['work_record']['linked_conversations']) == 1
        assert 'remains intact' in unlink_p1.json()['data']['message'].lower()

        # Read-only JSON APIs report expected linked & available conversations.
        api_all = client.get('/api/work-record/conversations')
        assert api_all.status_code == 200
        assert len(api_all.json()['conversations']) == 2
        api_p2 = client.get(f'/api/projects/{p2["id"]}/work-record/conversations')
        assert api_p2.status_code == 200
        assert len(api_p2.json()['linked_conversations']) == 1
        assert len(api_p2.json()['available_conversations']) == 1

        # Export HTML from Paper Two includes the full Antigravity conversation.
        exp = client.post(
            f'/api/ui/projects/{p2["id"]}/work-record/export',
            headers=headers,
            json={'fields': {'format': 'html'}},
        )
        assert exp.status_code == 200
        assert 'Compare two nineteenth-century coastal lantern designs' in exp.text
        assert 'transcript-turn--user' in exp.text
        assert 'transcript-turn--assistant' in exp.text

        # Missing conversation ID returns 404; bad source path returns 400.
        not_found = client.post(
            f'/api/ui/projects/{p2["id"]}/work-record/conversations/link',
            headers=headers,
            json={'fields': {'conversation_id': 'conv_' + 'b' * 24}},
        )
        assert not_found.status_code == 404
        bad_path = client.post(
            f'/api/ui/projects/{p2["id"]}/work-record/conversations/import',
            headers=headers,
            json={'fields': {'source_path': str(tmp_path / 'does-not-exist.jsonl'), 'format': 'auto'}},
        )
        assert bad_path.status_code == 400


def test_archived_conversations_survive_rebuild_compaction_and_backup_restore(tmp_path):
    root = tmp_path / 'books'
    source = docx(root / 'Fixture' / 'Source.docx', [('Heading1', 'Chapter 1'), 'Lantern optics along the coast.'])
    lib = seed(root, [{'title': 'Coastal Optics', 'author': 'J. Author', 'paths': [source]}])
    course = lib.create_course(term='Spring 2027', title='Maritime Seminar')
    project = lib.create_project(title='Final Essay', course_id=course['id'])

    ag_src = _synthetic_antigravity_transcript(tmp_path / 'outside_ag.jsonl')
    ag_bytes = ag_src.read_bytes()
    imported = lib.import_work_record_conversation(
        ag_src,
        fmt='auto',
        title='Durable Lantern Chat',
        project_ids=[project['id']],
    )
    cid = imported['conversation']['conversation_id']

    # Delete original source file OUTSIDE the library to prove the archived copy is wholly self-contained!
    ag_src.unlink()

    archive_file = lib.state / WORK_RECORDS_DIRNAME / CONVERSATIONS_DIRNAME / cid / CONVERSATION_RAW_FILENAME
    assert archive_file.is_file()
    assert archive_file.read_bytes() == ag_bytes

    # Rebuild exact index, compact storage, archive/unarchive, pause work record: archived copy never deleted!
    lib.sync(rebuild=True, semantic=False)
    report = storage(lib, compact=True)
    assert report['components']['work-records']['files'] >= 4
    lib.archive_project(project['id'])
    lib.unarchive_project(project['id'])
    lib.set_project_work_record(project['id'], enabled=False)

    assert archive_file.read_bytes() == ag_bytes
    assert lib.verify_work_record(project['id'])['valid'] is True

    # Backup and restore entire library to a brand-new filesystem path: hashes & full export remain intact!
    restored_root = tmp_path / 'restored-books'
    shutil.copytree(root, restored_root)
    restored = Library(restored_root)
    assert restored.verify_work_record(project['id'])['valid'] is True
    assert restored.work_record_store().read_conversation_bytes(cid) == ag_bytes
    restored_html = restored.export_work_record(project['id'], fmt='html')['content']
    assert 'Compare two nineteenth-century coastal lantern designs' in restored_html


def test_atomic_staged_import_crash_recovery_and_fsync_durability(tmp_path, monkeypatch):
    """Interrupted archive import leaves no corrupt half-directory and verifies fsync inode ordering."""
    store = WorkRecordStore(tmp_path / 'work-records')
    ag_src = _synthetic_antigravity_transcript(tmp_path / 'staged_ag.jsonl')
    raw_bytes = ag_src.read_bytes()

    real_rename = os.rename
    real_fsync = os.fsync
    events: list[tuple[str, tuple[int, int] | None]] = []

    def traced_fsync(fd: int) -> None:
        st = os.fstat(fd)
        events.append(('fsync', (st.st_dev, st.st_ino)))
        real_fsync(fd)

    def traced_rename(src, dst) -> None:
        events.append(('rename', None))
        real_rename(src, dst)

    # 1. Simulate crash right at atomic directory publish (os.rename): no partial conv_<id> visible.
    def failing_rename(src, dst):
        raise OSError('simulated power loss before archive publish')

    monkeypatch.setattr(os, 'rename', failing_rename)
    with pytest.raises(OSError, match='simulated power loss'):
        store.import_conversation(ag_src, title='Interrupted Lantern Import')

    conv_root = store.base_dir / CONVERSATIONS_DIRNAME
    assert store.list_conversations() == []
    assert not any(entry.name.startswith('conv_') for entry in os.scandir(conv_root))

    # 2. Leave an abandoned .importing-* staging directory as if the process died mid-write before cleanup.
    stale_staging = conv_root / '.importing-conv_stale_abandoned'
    stale_staging.mkdir(parents=True)
    (stale_staging / CONVERSATION_RAW_FILENAME).write_bytes(b'partial')
    assert store.list_conversations() == []

    # 3. Retry import cleanly: publishes atomically, verifies exact inode fsync order around os.rename.
    monkeypatch.setattr(os, 'rename', traced_rename)
    monkeypatch.setattr(os, 'fsync', traced_fsync)
    imported = store.import_conversation(ag_src, title='Recovered Lantern Import')
    cid = imported['conversation']['conversation_id']

    assert imported['already_imported'] is False
    assert not stale_staging.exists()
    assert store.read_conversation_bytes(cid) == raw_bytes

    conv_dir = conv_root / cid
    raw_inode = (os.stat(conv_dir / CONVERSATION_RAW_FILENAME).st_dev, os.stat(conv_dir / CONVERSATION_RAW_FILENAME).st_ino)
    meta_inode = (os.stat(conv_dir / CONVERSATION_META_FILENAME).st_dev, os.stat(conv_dir / CONVERSATION_META_FILENAME).st_ino)
    dir_inode = (os.stat(conv_dir).st_dev, os.stat(conv_dir).st_ino)
    root_inode = (os.stat(conv_root).st_dev, os.stat(conv_root).st_ino)

    rename_idx = [i for i, (kind, _) in enumerate(events) if kind == 'rename']
    assert len(rename_idx) == 1
    before_rename = [inode for kind, inode in events[: rename_idx[0]] if kind == 'fsync']
    after_rename = [inode for kind, inode in events[rename_idx[0] + 1 :] if kind == 'fsync']

    # transcript.jsonl, meta.json, and staging_dir (same inode as conv_dir) MUST fsync BEFORE os.rename!
    assert raw_inode in before_rename
    assert meta_inode in before_rename
    assert dir_inode in before_rename
    # conv_root MUST fsync AFTER os.rename!
    assert root_inode in after_rename
    # Private archived conversation files must be owner-only (0o600).
    assert stat.S_IMODE(os.stat(conv_dir / CONVERSATION_RAW_FILENAME).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(conv_dir / CONVERSATION_META_FILENAME).st_mode) == 0o600


def test_conversation_link_and_unlink_recover_pending_and_flush_governance(tmp_path):
    """Multi-project link AND unlink recover staged pending.json and flush pending governance events first."""
    # Part A: Standalone store recovers staged pending.json before BOTH link_conversation AND unlink_conversation.
    store = WorkRecordStore(tmp_path / 'standalone-records')
    ag_src = _synthetic_antigravity_transcript(tmp_path / 'pending_ag.jsonl')
    cid = store.import_conversation(ag_src, title='Pending Recovery Chat')['conversation']['conversation_id']

    first = store.append('proj_alpha', actor=Actor.user(), entry_type='author_note', summary='Opening note.')
    staged = build_entry(
        record_id='proj_alpha',
        seq=2,
        prev_hash=first.content_hash,
        actor=Actor.user(),
        entry_type='author_note',
        summary='Interrupted note before head commit.',
    )
    pending_payload = build_pending(
        record_id='proj_alpha',
        expected_entry_count=1,
        expected_head_seq=1,
        expected_head_hash=first.content_hash,
        entry=staged,
    )
    alpha_dir = store.base_dir / 'proj_alpha'
    (alpha_dir / PENDING_FILENAME).write_text(json.dumps(pending_payload) + '\n', encoding='utf-8')
    with (alpha_dir / LOG_FILENAME).open('ab') as log_stream:
        log_stream.write((canonical_json(staged.to_dict()) + '\n').encode('utf-8'))

    linked = store.link_conversation(cid, ['proj_alpha', 'proj_beta'], note='Shared after recovery.')
    assert linked['linked_record_ids'] == ['proj_alpha', 'proj_beta']
    assert not (alpha_dir / PENDING_FILENAME).exists()
    alpha_entries = store.entries('proj_alpha')
    assert [e.seq for e in alpha_entries] == [1, 2, 3]
    assert alpha_entries[1].entry_id == staged.entry_id
    assert alpha_entries[2].entry_type == 'conversation_linked'
    assert store.verify('proj_alpha').valid is True
    assert store.verify('proj_beta').valid is True

    # Now leave another staged pending.json on proj_alpha and verify unlink_conversation recovers it before unlinking!
    staged_before_unlink = build_entry(
        record_id='proj_alpha',
        seq=4,
        prev_hash=alpha_entries[-1].content_hash,
        actor=Actor.user(),
        entry_type='author_note',
        summary='Interrupted note before unlink.',
    )
    pending_unlink_payload = build_pending(
        record_id='proj_alpha',
        expected_entry_count=3,
        expected_head_seq=3,
        expected_head_hash=alpha_entries[-1].content_hash,
        entry=staged_before_unlink,
    )
    (alpha_dir / PENDING_FILENAME).write_text(json.dumps(pending_unlink_payload) + '\n', encoding='utf-8')
    with (alpha_dir / LOG_FILENAME).open('ab') as log_stream:
        log_stream.write((canonical_json(staged_before_unlink.to_dict()) + '\n').encode('utf-8'))

    unlinked = store.unlink_conversation(cid, ['proj_alpha'], reason='Unlinked after recovery.')
    assert unlinked['unlinked_record_ids'] == ['proj_alpha']
    assert not (alpha_dir / PENDING_FILENAME).exists()
    alpha_after = store.entries('proj_alpha')
    assert [e.seq for e in alpha_after] == [1, 2, 3, 4, 5]
    assert alpha_after[3].entry_id == staged_before_unlink.entry_id
    assert alpha_after[4].entry_type == 'conversation_unlinked'
    assert store.verify('proj_alpha').valid is True

    # Part B: Reading Room flushes work_record_pending_event before BOTH link AND unlink!
    lib = Library(tmp_path / 'library-books')
    lib.root.mkdir(parents=True)
    standalone = lib.create_project(title='Pending Governance Essay')
    assert standalone['work_record_enabled'] is False

    projects_file = lib.state / 'projects.json'
    raw_projects = json.loads(projects_file.read_text(encoding='utf-8'))
    raw_projects['projects'][standalone['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_pending_enable_01',
        'entry_type': 'work_record_enabled',
        'producer': 'reading_room',
        'summary': 'Enabled Project work record.',
        'details': {'enabled': True, 'source': 'project'},
        'target_updates': {'work_record_enabled': True},
    }
    projects_file.write_text(json.dumps(raw_projects, indent=2) + '\n', encoding='utf-8')

    imp = lib.import_work_record_conversation(
        ag_src,
        title='Governance Flush Chat',
        project_ids=[standalone['id']],
    )
    lib_cid = imp['conversation']['conversation_id']
    assert imp['linked_project_ids'] == [standalone['id']]
    reloaded = json.loads(projects_file.read_text(encoding='utf-8'))
    assert reloaded['projects'][standalone['id']]['work_record_enabled'] is True
    assert reloaded['projects'][standalone['id']]['work_record_pending_event'] is None
    wr = lib.project_work_record(standalone['id'])
    assert [e['entry_type'] for e in wr['entries']] == ['work_record_enabled', 'conversation_linked']
    assert wr['verification']['valid'] is True

    # Stage a pending re-enable governance event on standalone, then call unlink_work_record_conversation!
    raw_projects2 = json.loads(projects_file.read_text(encoding='utf-8'))
    raw_projects2['projects'][standalone['id']]['work_record_pending_event'] = {
        'entry_id': 'wre_pending_reenable_02',
        'entry_type': 'work_record_enabled',
        'producer': 'reading_room',
        'summary': 'Enabled Project work record.',
        'details': {'enabled': True, 'source': 'project'},
        'target_updates': {'work_record_enabled': True, 'title': 'Renamed After Flush'},
    }
    projects_file.write_text(json.dumps(raw_projects2, indent=2) + '\n', encoding='utf-8')

    unlinked_lib = lib.unlink_work_record_conversation(
        lib_cid,
        [standalone['id']],
        reason='Flush pending governance before unlink.',
    )
    assert unlinked_lib['unlinked_project_ids'] == [standalone['id']]
    reloaded2 = json.loads(projects_file.read_text(encoding='utf-8'))
    assert reloaded2['projects'][standalone['id']]['work_record_pending_event'] is None
    assert reloaded2['projects'][standalone['id']]['title'] == 'Renamed After Flush'
    wr2 = lib.project_work_record(standalone['id'])
    assert [e['entry_type'] for e in wr2['entries']] == [
        'work_record_enabled',
        'conversation_linked',
        'work_record_enabled',
        'conversation_unlinked',
    ]
    assert wr2['verification']['valid'] is True


def test_conversation_boundary_hardening_surrogates_null_meta_symlinks_and_semantics(tmp_path):
    """Verify strict handling of surrogates, JSON null metadata, symlinks, semantics, and Markdown & escaping."""
    store = WorkRecordStore(tmp_path / 'hardening-records')
    ag_src = _synthetic_antigravity_transcript(tmp_path / 'base_ag.jsonl')

    # 1. Direct user-supplied unpaired UTF-16 surrogates raise ValueError, never UnicodeEncodeError.
    with pytest.raises(ValueError, match='surrogate'):
        store.import_conversation(str(tmp_path / 'bad_\ud800.jsonl'))
    with pytest.raises(ValueError, match='surrogate'):
        store.import_conversation(ag_src, title='Broken \ud800 title')

    # 2. Byte-identical transcript containing JSON \ud800 escape imports identically & exports valid UTF-8.
    surrogate_file = tmp_path / 'surrogate_escaped_ag.jsonl'
    raw_surrogate_bytes = (
        '{"step_index":0,"type":"USER_INPUT","source":"USER_EXPLICIT","status":"DONE",'
        '"created_at":"2026-12-01T14:00:00Z","content":"Inspect glyph \\ud800 in synthetic notes."}\n'
        '{"step_index":1,"type":"PLANNER_RESPONSE","source":"MODEL","status":"DONE",'
        '"created_at":"2026-12-01T14:00:04Z","model":"synthetic-v1","content":"Reply with \\ud800 glyph."}\n'
    ).encode('utf-8')
    surrogate_file.write_bytes(raw_surrogate_bytes)
    imp = store.import_conversation(surrogate_file, title='Ampersand &lt;script&gt; & Lanterns')
    cid = imp['conversation']['conversation_id']
    assert store.read_conversation_bytes(cid) == raw_surrogate_bytes

    # Reject surrogates in link note, unlink reason, and timestamp upfront without creating record dir.
    with pytest.raises(ValueError, match='surrogate'):
        store.link_conversation(cid, ['proj_never_created'], note='Bad \ud800 note')
    with pytest.raises(ValueError, match='ISO-8601'):
        store.link_conversation(cid, ['proj_never_created'], timestamp='not-a-timestamp')
    assert not (store.base_dir / 'proj_never_created').exists()

    # 3. Domain attribution semantics forbid recording conversation_linked under author_work or user_attested.
    with pytest.raises(ValueError, match="category 'ai_assistance'"):
        store.append(
            'proj_sem',
            actor=Actor.user(),
            entry_type='conversation_linked',
            category='author_work',
            summary='Invalid category.',
        )
    with pytest.raises(ValueError, match="attestation 'system_recorded'"):
        store.append(
            'proj_sem',
            actor=Actor.user(),
            entry_type='conversation_unlinked',
            category='ai_assistance',
            attestation='user_attested',
            summary='Invalid attestation.',
        )

    # 4. Link and export valid UTF-8 HTML & Markdown; Markdown _md_inline escapes & before < and >.
    store.link_conversation(cid, ['proj_clean'])
    md_out = store.export_markdown('proj_clean')
    html_out = store.export_html('proj_clean')
    md_out.encode('utf-8')
    html_out.encode('utf-8')
    assert 'Ampersand &amp;lt;script&amp;gt; &amp; Lanterns' in md_out
    assert 'Ampersand &amp;lt;script&amp;gt; &amp; Lanterns' in html_out

    # 4b. Codex JSON escapes carrying lone UTF-16 surrogates in role, payload.type, item.type, and exit_code export valid UTF-8.
    codex_surrogate_file = tmp_path / 'codex_surrogate_fields.jsonl'
    codex_surrogate_bytes = (
        '{"timestamp":"2026-12-01T15:00:00Z","type":"session_meta","payload":{"id":"syn_surr_cx"}}\n'
        '{"timestamp":"2026-12-01T15:00:01Z","type":"response_item","payload":{"type":"message","role":"sys\\ud800role","content":"Check."}}\n'
        '{"timestamp":"2026-12-01T15:00:02Z","type":"event_msg","payload":{"type":"item_completed","item":{"type":"CommandExecution","command":"echo hi","exit_code":"err\\ud800"}}}\n'
    ).encode('utf-8')
    codex_surrogate_file.write_bytes(codex_surrogate_bytes)
    cx_surr_cid = store.import_conversation(codex_surrogate_file, fmt='codex')['conversation']['conversation_id']
    assert store.read_conversation_bytes(cx_surr_cid) == codex_surrogate_bytes
    store.link_conversation(cx_surr_cid, ['proj_cx_surr'])
    store.export_html('proj_cx_surr').encode('utf-8')
    store.export_markdown('proj_cx_surr').encode('utf-8')

    # 5. JSON null meta.json fails closed across verify(), get_conversation(), and list_conversations().
    conv_dir = store.base_dir / CONVERSATIONS_DIRNAME / cid
    meta_path = conv_dir / CONVERSATION_META_FILENAME
    saved_meta = meta_path.read_bytes()
    meta_path.write_text('null\n', encoding='utf-8')
    assert store.verify('proj_clean').valid is False
    with pytest.raises(WorkRecordIntegrityError):
        store.get_conversation(cid)
    listed = store.list_conversations()
    by_id = {row['conversation_id']: row for row in listed}
    assert set(by_id) == {cid, cx_surr_cid}
    assert by_id[cid]['integrity_valid'] is False
    assert by_id[cx_surr_cid]['integrity_valid'] is True
    meta_path.write_bytes(saved_meta)
    assert store.verify('proj_clean').valid is True

    # 6. Symlinked transcript.jsonl inside archive and symlinked _conversations/.lock fail closed.
    decoy = tmp_path / 'decoy.jsonl'
    decoy.write_bytes(raw_surrogate_bytes)
    raw_path = conv_dir / CONVERSATION_RAW_FILENAME
    raw_path.unlink()
    raw_path.symlink_to(decoy)
    assert store.verify('proj_clean').valid is False
    with pytest.raises(WorkRecordIntegrityError, match='ordinary file'):
        store.read_conversation_bytes(cid)
    raw_path.unlink()
    raw_path.write_bytes(raw_surrogate_bytes)

    lock_path = store.base_dir / CONVERSATIONS_DIRNAME / LOCK_FILENAME
    if lock_path.exists():
        lock_path.unlink()
    lock_path.symlink_to(decoy)
    with pytest.raises(ValueError, match='lock file must be an ordinary file'):
        store.get_conversation(cid)
    with pytest.raises(ValueError, match='lock file must be an ordinary file'):
        store.list_conversations()


def test_conversation_web_post_save_refresh_failure_returns_http_200(tmp_path, monkeypatch):
    """After durable import/link/unlink commits, a post-save refresh error returns HTTP 200 + warning."""
    lib = Library(tmp_path / 'books')
    lib.root.mkdir(parents=True)
    course = lib.create_course(term='Spring 2027', title='Seminar')
    p1 = lib.create_project(title='Paper Alpha', course_id=course['id'])
    p2 = lib.create_project(title='Paper Beta', course_id=course['id'])
    standalone = lib.create_project(title='Standalone Essay')

    ag_src = _synthetic_antigravity_transcript(tmp_path / 'web_refresh_ag.jsonl')
    app = create_app(lib, enable_intake_worker=False)

    # First verify enabling a standalone project returns available_conversations in its snapshot!
    pre = lib.import_work_record_conversation(ag_src, title='Pre-Archived Chat')
    pre_cid = pre['conversation']['conversation_id']
    toggled = lib.set_project_work_record(standalone['id'], enabled=True)
    assert toggled['work_record'] is not None
    assert [c['conversation_id'] for c in toggled['work_record']['available_conversations']] == [pre_cid]

    cx_src = _synthetic_codex_session(tmp_path / 'web_refresh_cx.jsonl')

    def failing_snapshot(_project_id: str):
        raise RuntimeError('simulated post-save refresh failure')

    from book_library.work_records import work_record_store

    with TestClient(app, base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        unpatched_store = work_record_store(lib)

        monkeypatch.setattr(lib, 'project_work_record', failing_snapshot)

        # 1. Import route commits durably and still returns HTTP 200 with saved_entry + unavailable status.
        imp_resp = client.post(
            f'/api/ui/projects/{p1["id"]}/work-record/conversations/import',
            headers=headers,
            json={'fields': {'source_path': str(cx_src), 'format': 'codex', 'title': 'Codex Refresh Test'}},
        )
        assert imp_resp.status_code == 200
        imp_data = imp_resp.json()['data']
        assert 'Imported and linked Codex session log' in imp_data['message']
        assert 'Your change was saved' in imp_data['error']
        assert imp_data['work_record']['verification']['status'] == 'unavailable'
        assert imp_data['work_record']['available_conversations_available'] is False
        assert len(imp_data['work_record']['entries']) == 1
        assert imp_data['work_record']['entries'][0]['entry_type'] == 'conversation_linked'
        imp_cid = imp_data['work_record']['entries'][0]['details']['conversation_id']
        # Verify through the unpatched store that both the archive and active link persisted.
        assert unpatched_store.get_conversation(imp_cid).title == 'Codex Refresh Test'
        p1_inspected = unpatched_store.inspect(p1['id'])
        assert p1_inspected['verification']['valid'] is True
        assert [row['conversation_id'] for row in p1_inspected['linked_conversations']] == [imp_cid]

        # 2. Link route commits durably and still returns HTTP 200 + warning.
        link_resp = client.post(
            f'/api/ui/projects/{p2["id"]}/work-record/conversations/link',
            headers=headers,
            json={'fields': {'conversation_id': pre_cid, 'note': 'Linked with refresh failure.'}},
        )
        assert link_resp.status_code == 200
        link_data = link_resp.json()['data']
        assert 'Linked conversation' in link_data['message']
        assert 'Your change was saved' in link_data['error']
        assert link_data['work_record']['entries'][0]['entry_type'] == 'conversation_linked'
        p2_after_link = unpatched_store.inspect(p2['id'])
        assert p2_after_link['verification']['valid'] is True
        assert [row['conversation_id'] for row in p2_after_link['linked_conversations']] == [pre_cid]

        # 3. Unlink route commits durably and still returns HTTP 200 + warning.
        unlink_resp = client.post(
            f'/api/ui/projects/{p2["id"]}/work-record/conversations/unlink',
            headers=headers,
            json={'fields': {'conversation_id': pre_cid, 'reason': 'Unlinked with refresh failure.'}},
        )
        assert unlink_resp.status_code == 200
        unlink_data = unlink_resp.json()['data']
        assert 'remains intact' in unlink_data['message']
        assert 'Your change was saved' in unlink_data['error']
        assert unlink_data['work_record']['entries'][0]['entry_type'] == 'conversation_unlinked'
        p2_after_unlink = unpatched_store.inspect(p2['id'])
        assert p2_after_unlink['verification']['valid'] is True
        assert p2_after_unlink['linked_conversations'] == []
        assert [entry['entry_type'] for entry in p2_after_unlink['entries']] == [
            'work_record_enabled',
            'conversation_linked',
            'conversation_unlinked',
        ]
        # The archive itself must remain intact after unlinking.
        assert unpatched_store.get_conversation(pre_cid).conversation_id == pre_cid


def test_malformed_conversation_link_fails_verify_and_session_id_and_u2028_parse_safely(tmp_path):
    """Malformed links fail closed, control session IDs sanitize cleanly, and U+2028/U+2029/NEL parse safely."""
    store = WorkRecordStore(tmp_path / 'records')

    # Malformed conversation_linked entry omitting content_sha256 MUST fail verify() with invalid_conversation_link.
    store.append(
        'proj_malformed',
        actor=Actor.user(),
        entry_type='conversation_linked',
        category='ai_assistance',
        attestation='system_recorded',
        summary='Malformed conversation link without digest.',
        details={'conversation_id': 'conv_' + '0' * 24},
    )
    malformed_res = store.verify('proj_malformed')
    assert malformed_res.valid is False
    assert any(issue.code == 'invalid_conversation_link' for issue in malformed_res.issues)

    # Missing conversation_id or mismatched conversation_id/content_sha256 also fails verify().
    store.append(
        'proj_mismatch',
        actor=Actor.user(),
        entry_type='conversation_linked',
        category='ai_assistance',
        attestation='system_recorded',
        summary='Mismatched conversation_id vs digest.',
        details={'conversation_id': 'conv_' + 'a' * 24, 'content_sha256': 'b' * 64},
    )
    mismatch_res = store.verify('proj_mismatch')
    assert mismatch_res.valid is False
    assert any(issue.code == 'invalid_conversation_link' for issue in mismatch_res.issues)

    # Codex session_meta.payload.id containing newlines/control chars sanitizes before title & meta.json.
    ctrl_session = _write_jsonl(
        tmp_path / 'codex_ctrl_session.jsonl',
        [
            {
                'timestamp': '2026-12-01T15:00:00Z',
                'type': 'session_meta',
                'payload': {'id': 'sess\n123\tbad\x07id', 'model_provider': 'synthetic_provider'},
            },
            {
                'timestamp': '2026-12-01T15:00:02Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Synthetic check.'}]},
            },
        ],
    )
    imp_ctrl = store.import_conversation(ctrl_session)
    ctrl_cid = imp_ctrl['conversation']['conversation_id']
    assert '\n' not in imp_ctrl['conversation']['title']
    assert '\t' not in imp_ctrl['conversation']['title']
    assert '\x07' not in imp_ctrl['conversation']['title']
    assert store.get_conversation(ctrl_cid).title == imp_ctrl['conversation']['title']
    store.link_conversation(ctrl_cid, ['proj_ctrl'])
    assert store.verify('proj_ctrl').valid is True

    # Control-only session ID falls back cleanly to raw_filename.
    ctrl_only = _write_jsonl(
        tmp_path / 'fallback_rollout.jsonl',
        [
            {
                'timestamp': '2026-12-01T15:01:00Z',
                'type': 'session_meta',
                'payload': {'id': '\n\t\x07\x1f', 'model_provider': 'synthetic_provider'},
            },
            {
                'timestamp': '2026-12-01T15:01:02Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Fallback check.'}]},
            },
        ],
    )
    imp_fb = store.import_conversation(ctrl_only)
    assert 'fallback_rollout.jsonl' in imp_fb['conversation']['title']
    assert store.get_conversation(imp_fb['conversation']['conversation_id']).source_session_id == ''

    # Valid UTF-8 JSONL containing literal U+2028, U+2029, and U+0085 (NEL) inside JSON strings parses cleanly.
    unicode_sep_file = tmp_path / 'unicode_separators_ag.jsonl'
    raw_sep_bytes = (
        '{"step_index":0,"type":"USER_INPUT","source":"USER_EXPLICIT","status":"DONE",'
        '"created_at":"2026-12-01T14:00:00Z","content":"Alpha\u2028Beta\u2029Gamma\u0085Delta"}\n'
        '{"step_index":1,"type":"PLANNER_RESPONSE","source":"MODEL","status":"DONE",'
        '"created_at":"2026-12-01T14:00:04Z","model":"syn-v1","content":"Preserved line separators."}\n'
    ).encode('utf-8')
    unicode_sep_file.write_bytes(raw_sep_bytes)
    imp_sep = store.import_conversation(unicode_sep_file, title='Unicode Separator Notes')
    sep_cid = imp_sep['conversation']['conversation_id']
    assert store.read_conversation_bytes(sep_cid) == raw_sep_bytes
    store.link_conversation(sep_cid, ['proj_sep'])
    assert 'Alpha\u2028Beta\u2029Gamma\u0085Delta' in store.export_markdown('proj_sep')


def test_multi_project_two_phase_rollback_partial_failure_and_nofollow_sync(tmp_path, monkeypatch):
    """Two-phase pending rollback, honest partial failure reporting, O_NOFOLLOW/O_NONBLOCK guards, and lock-race retry."""
    import book_library.work_record.store as store_mod

    store = WorkRecordStore(tmp_path / 'records')
    ag_src = _synthetic_antigravity_transcript(tmp_path / 'two_phase_ag.jsonl')
    cid = store.import_conversation(ag_src, title='Two-Phase Chat')['conversation']['conversation_id']

    # 1a. Pre-replacement Phase 1 staging failure on target 2 rolls back target 1's pending.json with zero committed writes.
    real_atomic_write_json = store_mod._atomic_write_json

    def fail_stage_second(path: Path, payload: dict, **kwargs):
        if path.name == PENDING_FILENAME and path.parent.name == 'proj_two':
            raise OSError('simulated staging disk full on proj_two')
        return real_atomic_write_json(path, payload, **kwargs)

    monkeypatch.setattr(store_mod, '_atomic_write_json', fail_stage_second)
    with pytest.raises(OSError, match='simulated staging disk full'):
        store.link_conversation(cid, ['proj_one', 'proj_two'])
    monkeypatch.setattr(store_mod, '_atomic_write_json', real_atomic_write_json)
    assert not (store.base_dir / 'proj_one' / PENDING_FILENAME).exists()
    assert not (store.base_dir / 'proj_two' / PENDING_FILENAME).exists()
    assert store.entries('proj_one') == []
    assert store.entries('proj_two') == []

    # 1b. Post-replacement Phase 1 _fsync_dir failure on target 2 ALSO rolls back target 2's replaced pending.json.
    real_fsync_dir = store_mod._fsync_dir
    post_replace_triggered = False

    def fail_stage_dir_sync_after_replace(path: Path):
        nonlocal post_replace_triggered
        if (
            not post_replace_triggered
            and path == (store.base_dir / 'proj_two')
            and (path / PENDING_FILENAME).exists()
        ):
            post_replace_triggered = True
            raise OSError('simulated post-replace dir sync failure on proj_two')
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_stage_dir_sync_after_replace)
    with pytest.raises(OSError, match='simulated post-replace dir sync failure'):
        store.link_conversation(cid, ['proj_one', 'proj_two'])
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
    assert post_replace_triggered is True
    assert not (store.base_dir / 'proj_one' / PENDING_FILENAME).exists()
    assert not (store.base_dir / 'proj_two' / PENDING_FILENAME).exists()
    assert store.entries('proj_one') == []
    assert store.entries('proj_two') == []

    # 2. Phase 2 append failure on target 2 after target 1 committed cleans target 3's pending,
    #    retains target 2's pending for recovery, and names committed vs failed vs unstarted records.
    real_open_ordinary = store_mod._open_ordinary_file

    def fail_append_second(path: Path, flags: int, label: str, *, mode: int = 0o600) -> int:
        if path.name == LOG_FILENAME and path.parent.name == 'proj_two' and (flags & os.O_APPEND):
            raise OSError('simulated I/O error appending proj_two')
        return real_open_ordinary(path, flags, label, mode=mode)

    monkeypatch.setattr(store_mod, '_open_ordinary_file', fail_append_second)
    with pytest.raises(OSError) as exc_info:
        store.link_conversation(cid, ['proj_one', 'proj_two', 'proj_three'])
    monkeypatch.setattr(store_mod, '_open_ordinary_file', real_open_ordinary)

    msg = str(exc_info.value)
    assert 'proj_one' in msg and 'proj_two' in msg and 'proj_three' in msg
    assert len(store.entries('proj_one')) == 1
    assert (store.base_dir / 'proj_two' / PENDING_FILENAME).exists()
    assert not (store.base_dir / 'proj_three' / PENDING_FILENAME).exists()
    assert store.entries('proj_three') == []
    # Recovery on proj_two cleanly discards the unappended staged pending.json!
    recovered = store.recover('proj_two')
    assert recovered.valid is True
    assert not (store.base_dir / 'proj_two' / PENDING_FILENAME).exists()

    # 3. Symlinked target_dir refused before mkdir, and symlinked/FIFO files refused via O_NOFOLLOW|O_NONBLOCK.
    outside_dir = tmp_path / 'outside_dir'
    outside_dir.mkdir()
    sym_rec = store.base_dir / 'proj_symlink'
    sym_rec.symlink_to(outside_dir)
    with pytest.raises(ValueError, match='ordinary directory'):
        store.append('proj_symlink', actor=Actor.user(), entry_type='author_note', summary='Blocked.')

    decoy_file = tmp_path / 'decoy_chain.jsonl'
    decoy_file.write_text('', encoding='utf-8')
    sym_log_dir = store.base_dir / 'proj_symlog'
    sym_log_dir.mkdir()
    (sym_log_dir / LOG_FILENAME).symlink_to(decoy_file)
    with pytest.raises(ValueError, match='ordinary file'):
        store.verify('proj_symlog')

    if hasattr(os, 'mkfifo'):
        fifo_src = tmp_path / 'transcript.fifo'
        os.mkfifo(fifo_src)
        with pytest.raises(ValueError, match='ordinary readable file'):
            store.import_conversation(fifo_src)

        fifo_dir = store.base_dir / 'proj_fifo'
        fifo_dir.mkdir()
        os.mkfifo(fifo_dir / LOG_FILENAME)
        with pytest.raises(ValueError, match='ordinary file'):
            store.verify('proj_fifo')

    # 4. _read_conversations_synchronized retries under LOCK_SH if conv_root + .lock appear mid-read.
    fresh_store = WorkRecordStore(tmp_path / 'race-records')
    fresh_conv_root = fresh_store.base_dir / CONVERSATIONS_DIRNAME
    calls = {'count': 0}

    def racing_reader(root: Path) -> str:
        calls['count'] += 1
        if calls['count'] == 1:
            # Simulate concurrent first import creating _conversations/ + .lock mid-read.
            fresh_conv_root.mkdir(parents=True, exist_ok=True)
            (fresh_conv_root / LOCK_FILENAME).write_bytes(b'')
            return 'stale'
        return 'fresh'

    assert fresh_store._read_conversations_synchronized(racing_reader) == 'fresh'
    assert calls['count'] == 2


def test_export_preserves_codex_reasoning_agent_headings_verbatim_notes_and_not_recorded(tmp_path, monkeypatch):
    """Export preserves distinct Codex headings, verbatim multiline notes/reasons, Not recorded fallbacks, and archive parse integrity."""
    import book_library.work_record.store as store_mod
    from book_library.work_record import LinkedConversationExport, render_markdown

    store = WorkRecordStore(tmp_path / 'export-records')
    codex_file = _write_jsonl(
        tmp_path / 'codex_headings.jsonl',
        [
            {
                'timestamp': '2026-12-01T15:00:00Z',
                'type': 'session_meta',
                'payload': {'id': 'syn_headings_01', 'model_provider': 'synthetic_provider'},
            },
            {
                'timestamp': '2026-12-01T15:00:01Z',
                'type': 'turn_context',
                'payload': {'model': 'gpt-syn'},
            },
            {
                'timestamp': '2026-12-01T15:00:02Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Check motifs.'}]},
            },
            {
                'timestamp': '2026-12-01T15:00:03Z',
                'type': 'response_item',
                'payload': {'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': 'Comparing tide tables.'}]},
            },
            {
                'timestamp': '2026-12-01T15:00:04Z',
                'type': 'response_item',
                'payload': {
                    'type': 'agent_message',
                    'author': 'alice',
                    'recipient': 'bob',
                    'content': [{'type': 'output_text', 'text': 'Delegated check complete.'}],
                },
            },
            {
                'timestamp': '2026-12-01T15:00:05Z',
                'type': 'response_item',
                'payload': {
                    'type': 'message',
                    'role': 'assistant',
                    'content': [{'type': 'output_text', 'text': 'Final summary.'}],
                },
            },
        ],
    )
    cid = store.import_conversation(codex_file, title='Headings Fidelity Session')['conversation']['conversation_id']
    multiline_note = 'Line 1\n# Injected Note Heading\n<script>alert(1)</script>'
    multiline_reason = 'Reason 1\n# Injected Reason Heading\n<script>alert(2)</script>'

    store.link_conversation(cid, ['proj_exp'], note=multiline_note)
    store.unlink_conversation(cid, ['proj_exp'], reason=multiline_reason)
    store.link_conversation(cid, ['proj_exp'], note=multiline_note)

    md_doc = store.export_markdown('proj_exp')
    html_doc = store.export_html('proj_exp')

    # Reasoning and agent_message preserve their distinct labels while appending (model) once.
    assert '#### Turn 2 — Assistant reasoning (gpt-syn)' in md_doc
    assert '#### Turn 3 — Agent message (alice → bob) (gpt-syn)' in md_doc
    assert '#### Turn 4 — Assistant response (gpt-syn)' in md_doc
    assert '(gpt-syn) (gpt-syn)' not in md_doc
    assert 'Turn 2 — Assistant reasoning (gpt-syn)' in html_doc
    assert 'Turn 3 — Agent message (alice → bob) (gpt-syn)' in html_doc

    # Multiline note/reason in Sections 2, 3, and 4 stay inside fenced code blocks (zero outside leakage).
    in_fence = False
    fence_len = 0
    outside_lines: list[str] = []
    for line in md_doc.splitlines():
        stripped = line.lstrip()
        if not in_fence:
            if stripped.startswith('```'):
                in_fence = True
                fence_len = len(stripped) - len(stripped.lstrip('`'))
                continue
            outside_lines.append(line)
        else:
            if stripped.startswith('`' * fence_len) and stripped.strip('`') == '':
                in_fence = False
                fence_len = 0
    assert not in_fence
    outside_blob = '\n'.join(outside_lines)
    assert '> # Injected Note Heading' not in outside_blob
    assert '> # Injected Reason Heading' not in outside_blob
    assert '<script>alert(1)</script>' not in outside_blob
    assert '<script>alert(2)</script>' not in outside_blob
    assert '<script>alert(1)</script>' in md_doc
    assert '<script>alert(2)</script>' in md_doc

    # Empty provenance fields render 'Not recorded' in Markdown (matching HTML) and omit empty linked_at cleanly.
    empty_md = render_markdown(
        [],
        store.verify('proj_empty_fallback'),
        linked_conversations=[
            LinkedConversationExport(
                conversation_id='conv_' + 'f' * 24,
                format='codex',
                title='Sparse Metadata Conversation',
                source_path='',
                content_sha256='',
                byte_size=0,
                imported_at='',
                linked_at='',
                linked_seq=1,
                linked_by='Author',
            )
        ],
    )
    assert '- **Original source path:** Not recorded' in empty_md
    assert '- **Content SHA-256:** Not recorded' in empty_md
    assert '- **Imported (UTC):** Not recorded' in empty_md
    assert '- **Linked in entry:** #1 (Author)' in empty_md
    assert '``' not in empty_md

    # Export verification must fail closed if transcript parsing fails during export even when hash checks passed.
    def fail_parse(*_args, **_kwargs):
        raise ValueError('simulated malformed archived transcript')

    monkeypatch.setattr(store_mod, 'detect_and_parse_transcript', fail_parse)
    corrupt_export = store.export('proj_exp', fmt='html')
    assert corrupt_export['verification']['valid'] is False
    assert corrupt_export['verification']['status'] == 'tampered'
    assert any(issue['code'] == 'conversation_archive_corrupt' for issue in corrupt_export['verification']['issues'])
    assert 'Integrity warning:' in corrupt_export['content']
    assert 'Archive integrity warning:' in corrupt_export['content']


def test_fsync_dir_nofollow_ancestor_symlink_walk_blockquote_escaping_and_strict_json_constants(tmp_path):
    """Verify _fsync_dir O_NOFOLLOW, ancestor symlink rejection, Markdown blockquote HTML escaping, and strict JSON parsing."""
    from book_library.work_record.export import _md_blockquote
    from book_library.work_record.store import HEAD_FILENAME, _fsync_dir

    # 1. _fsync_dir rejects symlinked directories and regular files via O_NOFOLLOW | O_DIRECTORY.
    outside_base = tmp_path / 'outside_base'
    outside_base.mkdir()
    sym_parent = tmp_path / 'sym_parent'
    sym_parent.symlink_to(outside_base, target_is_directory=True)
    with pytest.raises(ValueError, match='ordinary directory'):
        _fsync_dir(sym_parent)

    regular_file = tmp_path / 'plain.txt'
    regular_file.write_text('plain', encoding='utf-8')
    with pytest.raises(ValueError, match='ordinary directory'):
        _fsync_dir(regular_file)

    # 2. Both missing AND existing stores under a symlinked or non-directory ancestor fail closed.
    nested_store = WorkRecordStore(sym_parent / 'nested_wr')
    with pytest.raises(ValueError, match='ordinary directory'):
        nested_store.append('proj_a', actor=Actor.user(), entry_type='author_note', summary='Blocked.')
    ag_src = _synthetic_antigravity_transcript(tmp_path / 'ancestor_guard_ag.jsonl')
    with pytest.raises(ValueError, match='ordinary directory'):
        nested_store.import_conversation(ag_src)
    assert not (outside_base / 'nested_wr').exists()

    existing_real_store = WorkRecordStore(outside_base / 'existing_wr')
    existing_real_store.append('proj_ok', actor=Actor.user(), entry_type='author_note', summary='Real store entry.')
    existing_real_store.import_conversation(ag_src, title='Real Store Chat')
    existing_via_symlink = WorkRecordStore(sym_parent / 'existing_wr')
    with pytest.raises(ValueError, match='ordinary directory'):
        existing_via_symlink.verify('proj_ok')
    with pytest.raises(ValueError, match='ordinary directory'):
        existing_via_symlink.list_record_ids()
    with pytest.raises(ValueError, match='ordinary directory'):
        existing_via_symlink.list_conversations()
    with pytest.raises(ValueError, match='ordinary directory'):
        existing_via_symlink.import_conversation(ag_src)

    file_parent_store = WorkRecordStore(regular_file / 'nested_wr')
    with pytest.raises(ValueError, match='ordinary directory'):
        file_parent_store.append('proj_a', actor=Actor.user(), entry_type='author_note', summary='Blocked.')

    # 3. _md_blockquote escapes &, <, and > so untrusted multiline policy or entry descriptions emit zero raw HTML.
    quoted = _md_blockquote('A & B <script>alert(1)</script>\nSecond > line')
    assert quoted == '> A &amp; B &lt;script&gt;alert(1)&lt;/script&gt;\n> Second &gt; line'

    store = WorkRecordStore(tmp_path / 'blockquote-records')
    store.add_manual_ai_entry(
        'proj_bq',
        event_date='2026-12-01',
        tool='Web Assistant',
        description='Checked R&D notes\n<script>window.bqXss = true;</script>',
        timestamp='2026-12-01T15:00:00+00:00',
    )
    md_out = store.export_markdown(
        'proj_bq',
        context=ExportContext(
            project_id='proj_bq',
            project_title='Blockquote Safety',
            ai_policy='Keep & verify <img src=x onerror=alert(1)>',
        ),
    )
    assert '<script>' not in md_out
    assert '<img ' not in md_out
    assert '&lt;script&gt;window.bqXss = true;&lt;/script&gt;' in md_out
    assert '&lt;img src=x onerror=alert(1)&gt;' in md_out

    # 4. Recovery parses head.json strictly (rejecting NaN) and CLI --details/--details-file reject NaN/Infinity.
    rec_store = WorkRecordStore(tmp_path / 'strict-json-records')
    first = rec_store.append('proj_nan', actor=Actor.user(), entry_type='author_note', summary='First entry.')
    staged = build_entry(
        record_id='proj_nan',
        seq=2,
        prev_hash=first.content_hash,
        actor=Actor.user(),
        entry_type='author_note',
        summary='Recovered entry.',
    )
    pending_payload = build_pending(
        record_id='proj_nan',
        expected_entry_count=1,
        expected_head_seq=1,
        expected_head_hash=first.content_hash,
        entry=staged,
    )
    rec_dir = rec_store.base_dir / 'proj_nan'
    (rec_dir / PENDING_FILENAME).write_text(json.dumps(pending_payload) + '\n', encoding='utf-8')
    with (rec_dir / LOG_FILENAME).open('ab') as log_stream:
        log_stream.write((canonical_json(staged.to_dict()) + '\n').encode('utf-8'))
    # Corrupt head.json on disk with non-standard NaN before calling recover(); verify recovery
    # rejects the invalid checkpoint without deleting pending.json, then succeeds once restored.
    from book_library.work_record.chain import parse_strict_json

    with pytest.raises(ValueError, match='Invalid JSON constant'):
        parse_strict_json('{"entry_count": 2, "head_hash": "a", "extra": NaN}')
    head_path = rec_dir / HEAD_FILENAME
    valid_head_bytes = head_path.read_bytes()
    valid_head_obj = json.loads(valid_head_bytes.decode('utf-8'))
    head_path.write_text(
        '{"schema_version": 1, "record_id": "proj_nan", "entry_count": NaN, "head_seq": 1, '
        f'"head_hash": "{first.content_hash}", "updated_at": "{first.timestamp}", '
        f'"checkpoint_hash": "{valid_head_obj["checkpoint_hash"]}"}}\n',
        encoding='utf-8',
    )
    with pytest.raises(WorkRecordIntegrityError) as nan_exc:
        rec_store.recover('proj_nan')
    assert nan_exc.value.verification is not None
    assert any(
        issue.code == 'invalid_checkpoint' and 'Invalid JSON constant' in issue.message and 'NaN' in issue.message
        for issue in nan_exc.value.verification.issues
    )
    assert (rec_dir / PENDING_FILENAME).exists()

    head_path.write_bytes(valid_head_bytes)
    recovered_nan = rec_store.recover('proj_nan')
    assert recovered_nan.valid is True
    assert recovered_nan.entry_count == 2
    assert not (rec_dir / PENDING_FILENAME).exists()

    root = tmp_path / 'cli-strict-books'
    course = _run_cli(root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Strict JSON Seminar')
    proj = _run_cli(root, 'project', 'create', '--title', 'Strict Paper', '--course', course['id'])
    with pytest.raises(ValueError, match='valid JSON object'):
        _run_cli(
            root,
            'work-record',
            'add-entry',
            proj['id'],
            '--type',
            'author_note',
            '--summary',
            'Reject NaN inline.',
            '--details',
            '{"score": NaN}',
        )
    bad_details_file = tmp_path / 'bad-details.json'
    bad_details_file.write_text('{"score": Infinity}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='valid JSON'):
        _run_cli(
            root,
            'work-record',
            'add-entry',
            proj['id'],
            '--type',
            'author_note',
            '--summary',
            'Reject Infinity file.',
            '--details-file',
            str(bad_details_file),
        )


def test_pending_activity_flush_before_conversation_link_zero_len_dir_sync_and_openapi(tmp_path, monkeypatch):
    """Conversation linking flushes pending dual-log activities, dir-syncs zero-length logs before write, and exposes accurate OpenAPI error responses."""
    import errno
    from book_library.work_record import store as store_mod
    from book_library.work_records import (
        import_work_record_conversation,
        link_work_record_conversation,
        pending_activities_path,
        work_record_store,
    )

    # 1. Pending dual-log activity flushes cleanly before linking a conversation to the same project.
    root = tmp_path / 'flush-books'
    lib = Library(root)
    course = _run_cli(root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Activity Flush Seminar')
    proj = _run_cli(root, 'project', 'create', '--title', 'Flush Paper', '--course', course['id'])
    ag_src = _synthetic_antigravity_transcript(tmp_path / 'flush_ag.jsonl')
    imported = import_work_record_conversation(lib, ag_src, title='Flush Conversation')
    cid = imported['conversation']['conversation_id']

    # Commit a primary usage record while injecting a one-shot failure on WorkRecordStore.append
    # so the durable pending dual-log activity stays queued in .pending-activities.<project_id>.json.
    real_append = WorkRecordStore.append
    failed_once = False

    def fail_append_once(self, *args, **kwargs):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise OSError(errno.EIO, 'Simulated secondary work-record outage')
        return real_append(self, *args, **kwargs)

    monkeypatch.setattr(WorkRecordStore, 'append', fail_append_once)
    with pytest.raises(OSError, match='Simulated secondary work-record outage'):
        lib.record_usage({
            'id': 'use_flush_conv_1',
            'kind': 'inspected',
            'evidence': 'Draft argument outline for chapter one.',
            'project_id': proj['id'],
        })
    assert failed_once is True
    assert pending_activities_path(lib, proj['id']).exists()
    monkeypatch.setattr(WorkRecordStore, 'append', real_append)

    # Linking a conversation now must flush the pending dual-log activity first, then append conversation_linked.
    linked = link_work_record_conversation(lib, cid, [proj['id']], note='Outline review session')
    assert linked['linked_project_ids'] == [proj['id']]
    assert not pending_activities_path(lib, proj['id']).exists()

    inspected = work_record_store(lib).inspect(proj['id'])
    assert inspected['verification']['valid'] is True
    types = [entry['entry_type'] for entry in inspected['entries']]
    assert 'author_note' in types
    assert 'conversation_linked' in types
    assert types.index('author_note') < types.index('conversation_linked')

    # 2. First-create entries.jsonl triggers _fsync_dir(record_dir) BEFORE writing bytes on link_conversation.
    zstore = WorkRecordStore(tmp_path / 'zero-len-records')
    zconv = zstore.import_conversation(ag_src, title='Zero-Len Sync Check')
    zcid = zconv['conversation']['conversation_id']
    rec_dir = zstore.base_dir / 'proj_zero'
    log_path = rec_dir / LOG_FILENAME

    real_fsync_dir = store_mod._fsync_dir
    injected_zero_len_failure = False

    def fail_first_log_create_dir_fsync(path):
        nonlocal injected_zero_len_failure
        if path == rec_dir and not injected_zero_len_failure and log_path.exists() and (rec_dir / PENDING_FILENAME).exists():
            injected_zero_len_failure = True
            raise OSError(errno.EIO, 'Simulated directory sync failure')
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_first_log_create_dir_fsync)
    with pytest.raises(OSError, match='Simulated directory sync failure'):
        zstore.link_conversation(zcid, ['proj_zero'])
    assert injected_zero_len_failure is True
    # Because _fsync_dir ran BEFORE writing bytes, entries.jsonl remained 0 bytes.
    assert log_path.read_bytes() == b''
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)

    # Recovery discards the uncommitted 0-byte log + pending record and retry succeeds cleanly.
    res = zstore.link_conversation(zcid, ['proj_zero'])
    assert res['linked_record_ids'] == ['proj_zero']
    assert zstore.verify('proj_zero').valid is True

    # 3. Invalid project_id or conversation_id fails before creating .library/writer.lock on a fresh root.
    from book_library.work_records import unlink_work_record_conversation

    fresh_root = tmp_path / 'fresh-preguard-books'
    fresh_lib = Library(fresh_root)
    with pytest.raises(ValueError, match='project'):
        import_work_record_conversation(fresh_lib, ag_src, project_ids=['../escape'])
    with pytest.raises(ValueError, match='Invalid conversation identifier'):
        link_work_record_conversation(fresh_lib, '../escape', ['proj_01'])
    with pytest.raises(ValueError, match='Invalid conversation identifier'):
        unlink_work_record_conversation(fresh_lib, 'bad-cid', ['proj_01'])
    assert not (fresh_root / '.library').exists()

    # 4. Conversation JSON endpoints declare accurate UiError OpenAPI responses and omit inapplicable 422s.
    app = create_app(lib)
    schema = app.openapi()
    list_responses = schema['paths']['/api/work-record/conversations']['get']['responses']
    assert '400' in list_responses
    assert '422' not in list_responses
    proj_responses = schema['paths']['/api/projects/{project_id}/work-record/conversations']['get']['responses']
    assert '400' in proj_responses
    assert '404' in proj_responses
    assert '422' not in proj_responses


def test_path_redaction_cross_project_isolation_manual_link_guard_and_verify_export_parity(tmp_path, monkeypatch):
    """Sanitize meta.json/multi-record OSErrors, isolate sibling record faults, block manual add-entry links, and align verify/inspect/export on malformed link fields."""
    import errno
    from book_library.work_record import store as store_mod
    from book_library.work_record.conversations import CONVERSATION_META_FILENAME, CONVERSATIONS_DIRNAME
    from book_library.work_records import (
        export_project_work_record,
        import_work_record_conversation,
        list_work_record_conversations,
        verify_project_work_record,
        work_record_store,
    )

    root = tmp_path / 'audit-hardening-books'
    lib = Library(root)
    course = _run_cli(root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Audit Hardening Seminar')
    proj_a = _run_cli(root, 'project', 'create', '--title', 'Project Alpha', '--course', course['id'])
    proj_b = _run_cli(root, 'project', 'create', '--title', 'Project Beta', '--course', course['id'])
    ag_src = _synthetic_antigravity_transcript(tmp_path / 'audit_ag.jsonl')
    imported = import_work_record_conversation(lib, ag_src, title='Audit Session', project_ids=[proj_a['id']])
    cid = imported['conversation']['conversation_id']
    store = work_record_store(lib)

    # 1. meta.json OSError never leaks private library paths in verify/list/API/export, nor in partial multi-record errors.
    meta_path = store.base_dir / CONVERSATIONS_DIRNAME / cid / CONVERSATION_META_FILENAME
    real_read_ordinary_bytes = store_mod._read_ordinary_bytes

    def fail_meta_permission(path: Path, label: str, **kwargs):
        if path == meta_path:
            raise PermissionError(errno.EACCES, 'Permission denied', str(meta_path))
        return real_read_ordinary_bytes(path, label, **kwargs)

    monkeypatch.setattr(store_mod, '_read_ordinary_bytes', fail_meta_permission)
    try:
        verify_res = verify_project_work_record(lib, proj_a['id'])
        assert verify_res['valid'] is False
        assert verify_res['status'] == 'tampered'
        for issue in verify_res['issues']:
            assert str(root) not in issue['message']
            assert str(meta_path) not in issue['message']

        listed = list_work_record_conversations(lib)
        conv_row = next(row for row in listed['conversations'] if row['conversation_id'] == cid)
        assert conv_row['integrity_valid'] is False
        assert str(root) not in conv_row['integrity_error']
        assert str(meta_path) not in conv_row['integrity_error']

        for fmt in ('html', 'markdown'):
            exported = export_project_work_record(lib, proj_a['id'], fmt=fmt)
            assert exported['verification']['valid'] is False
            assert str(root) not in exported['content']
            assert str(meta_path) not in exported['content']

        with TestClient(create_app(lib), base_url='http://localhost') as client:
            api_list = client.get('/api/work-record/conversations')
            assert api_list.status_code == 200
            assert str(root) not in api_list.text
            assert str(meta_path) not in api_list.text
    finally:
        monkeypatch.setattr(store_mod, '_read_ordinary_bytes', real_read_ordinary_bytes)

    # Partial multi-record OSError also strips exc.filename from the raised message.
    pstore = WorkRecordStore(tmp_path / 'partial-err-records')
    pconv = pstore.import_conversation(ag_src, title='Partial Error Check')
    pcid = pconv['conversation']['conversation_id']
    real_atomic_write = store_mod._atomic_write_json
    head_writes = 0

    def fail_second_head(path, payload, **kwargs):
        nonlocal head_writes
        if path.name == store_mod.HEAD_FILENAME:
            head_writes += 1
            if head_writes == 2:
                raise OSError(errno.EACCES, 'Permission denied', '/private/leaked/secret/head.json')
        return real_atomic_write(path, payload, **kwargs)

    monkeypatch.setattr(store_mod, '_atomic_write_json', fail_second_head)
    with pytest.raises(OSError) as partial_exc:
        pstore.link_conversation(pcid, ['proj_one', 'proj_two'])
    assert '/private/leaked/secret/head.json' not in str(partial_exc.value)
    assert 'Permission denied' in str(partial_exc.value)
    monkeypatch.setattr(store_mod, '_atomic_write_json', real_atomic_write)

    # 2. A corrupted/symlinked or unreadable sibling project record does not break list_conversations() or healthy projects.
    proj_a_log = store.base_dir / proj_a['id'] / LOG_FILENAME
    original_log_bytes = proj_a_log.read_bytes()
    decoy = tmp_path / 'decoy_entries.jsonl'
    decoy.write_bytes(original_log_bytes)
    proj_a_log.unlink()
    proj_a_log.symlink_to(decoy)
    try:
        # Healthy Project B remains fully accessible via service and HTTP API/UI routes.
        healthy_rec = lib.project_work_record(proj_b['id'])
        assert healthy_rec['project_id'] == proj_b['id']
        assert healthy_rec['verification']['valid'] is True

        with TestClient(create_app(lib), base_url='http://localhost') as client:
            assert client.get(f'/api/projects/{proj_b["id"]}/work-record').status_code == 200
            assert client.get(f'/api/ui/projects/{proj_b["id"]}').status_code == 200
            assert client.get('/api/work-record/conversations').status_code == 200

        # Direct verification of corrupted Project A still fails closed.
        with pytest.raises(ValueError, match='ordinary file'):
            verify_project_work_record(lib, proj_a['id'])
    finally:
        proj_a_log.unlink()
        proj_a_log.write_bytes(original_log_bytes)

    def fail_proj_a_log_permission(path: Path, label: str, **kwargs):
        if path == proj_a_log:
            raise PermissionError(errno.EACCES, 'Permission denied', str(proj_a_log))
        return real_read_ordinary_bytes(path, label, **kwargs)

    monkeypatch.setattr(store_mod, '_read_ordinary_bytes', fail_proj_a_log_permission)
    try:
        healthy_rec = lib.project_work_record(proj_b['id'])
        assert healthy_rec['verification']['valid'] is True
        with TestClient(create_app(lib), base_url='http://localhost') as client:
            assert client.get(f'/api/projects/{proj_b["id"]}/work-record').status_code == 200
            assert client.get('/api/work-record/conversations').status_code == 200
        with pytest.raises(PermissionError):
            verify_project_work_record(lib, proj_a['id'])
    finally:
        monkeypatch.setattr(store_mod, '_read_ordinary_bytes', real_read_ordinary_bytes)

    # 3. record_work_entry / CLI add-entry reject manual conversation_linked / conversation_unlinked entries.
    before_count = lib.project_work_record(proj_b['id'])['verification']['entry_count']
    for forbidden_type in ('conversation_linked', 'conversation_unlinked'):
        with pytest.raises(ValueError, match='import-conversation, link-conversation, or unlink-conversation'):
            lib.record_work_entry(
                proj_b['id'],
                actor=Actor.user(),
                entry_type=forbidden_type,
                category='ai_assistance',
                summary='Should be rejected.',
                details={},
            )
        with pytest.raises(ValueError, match='import-conversation, link-conversation, or unlink-conversation'):
            _run_cli(
                root,
                'work-record',
                'add-entry',
                proj_b['id'],
                '--type',
                forbidden_type,
                '--category',
                'ai_assistance',
                '--summary',
                'Should be rejected via CLI.',
            )
    after_rec = lib.project_work_record(proj_b['id'])
    assert after_rec['verification']['valid'] is True
    assert after_rec['verification']['entry_count'] == before_count

    fresh_root = tmp_path / 'fresh-manual-conv-guard'
    with pytest.raises(ValueError, match='import-conversation'):
        Library(fresh_root).record_work_entry(
            'proj_01',
            actor=Actor.user(),
            entry_type='conversation_linked',
            category='ai_assistance',
            summary='Blocked before lock.',
        )
    assert not (fresh_root / '.library').exists()

    # 4. verify(), inspect(), and export() agree 100% on EACH malformed/empty conversation_linked field independently.
    mstore = WorkRecordStore(tmp_path / 'malformed-meta-records')
    mconv = mstore.import_conversation(ag_src, title='Parity Check')
    mc = mconv['conversation']
    valid_details = {
        'conversation_id': mc['conversation_id'],
        'content_sha256': mc['content_sha256'],
        'byte_size': mc['byte_size'],
        'format': mc['format'],
        'source_path': mc['source_path'],
        'imported_at': mc['imported_at'],
        'title': mc['title'],
    }
    # Positive control: valid metadata passes verify(), inspect(), and both exports.
    mstore.append(
        'proj_parity_ok',
        actor=Actor.user(),
        entry_type='conversation_linked',
        category='ai_assistance',
        attestation='system_recorded',
        summary='Valid conversation link metadata.',
        details=dict(valid_details),
    )
    assert mstore.verify('proj_parity_ok').valid is True
    ok_inspect = mstore.inspect('proj_parity_ok')
    assert ok_inspect['verification']['valid'] is True
    assert ok_inspect['linked_conversations'][0]['integrity_valid'] is True
    assert mstore.export('proj_parity_ok', fmt='html')['verification']['valid'] is True
    assert mstore.export('proj_parity_ok', fmt='markdown')['verification']['valid'] is True

    # Independent malformed cases: only ONE field is corrupted per record so earlier checks cannot mask later ones.
    malformed_cases: list[tuple[str, str, Any]] = [
        ('byte_size_bool', 'byte_size', True),
        ('byte_size_zero', 'byte_size', 0),
        ('format_list', 'format', ['bad']),
        ('format_empty', 'format', ''),
        ('format_blank', 'format', '   '),
        ('source_path_int', 'source_path', 12345),
        ('source_path_empty', 'source_path', ''),
        ('imported_at_list', 'imported_at', ['2026']),
        ('imported_at_empty', 'imported_at', ''),
    ]
    for case_name, bad_key, bad_val in malformed_cases:
        rec_id = f'proj_parity_{case_name}'
        case_details = {**valid_details, bad_key: bad_val}
        mstore.append(
            rec_id,
            actor=Actor.user(),
            entry_type='conversation_linked',
            category='ai_assistance',
            attestation='system_recorded',
            summary=f'Malformed {bad_key} case ({case_name}).',
            details=case_details,
        )
        v_res = mstore.verify(rec_id)
        assert v_res.valid is False, case_name
        assert v_res.status == 'tampered', case_name
        assert any(issue.code == 'invalid_conversation_link' and bad_key in issue.message for issue in v_res.issues), (
            case_name,
            v_res.issues,
        )

        i_res = mstore.inspect(rec_id)
        assert i_res['verification']['valid'] is False, case_name
        assert len(i_res['linked_conversations']) == 1
        linked_row = i_res['linked_conversations'][0]
        assert linked_row['integrity_valid'] is False, case_name
        assert bad_key in linked_row['integrity_error'], case_name
        if not isinstance(bad_val, str):
            assert linked_row[bad_key] in ('', 0), case_name

        for fmt in ('html', 'markdown'):
            e_res = mstore.export(rec_id, fmt=fmt)
            assert e_res['verification']['valid'] is False, (case_name, fmt)
            assert e_res['verification']['status'] == 'tampered', (case_name, fmt)
            assert any(issue['code'] == 'invalid_conversation_link' for issue in e_res['verification']['issues'])
            assert "['bad']" not in e_res['content']
            assert "['2026']" not in e_res['content']
            assert 'Integrity warning:' in e_res['content']


def test_corrupt_conversations_dir_isolation_malformed_transcript_fields_and_recovery_fsync(tmp_path, monkeypatch):
    """Isolate corrupt _conversations/ from unlinked projects, reject blank truncated_fields & non-str Codex meta, and fsync before unlinking pending.json."""
    import errno
    from book_library.work_record import store as store_mod
    from book_library.work_record.conversations import CONVERSATIONS_DIRNAME, detect_and_parse_transcript
    from book_library.work_records import (
        import_work_record_conversation,
        list_work_record_conversations,
        set_project_work_record,
        work_record_store,
    )

    # 1. Corrupt/unreadable _conversations/ does NOT break unrelated projects with 0 linked conversations,
    #    while direct conversation routes and projects with linked conversations still fail closed.
    root = tmp_path / 'isolated-conv-dir-books'
    lib = Library(root)
    course = _run_cli(root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Isolation Seminar')
    proj_unlinked = _run_cli(root, 'project', 'create', '--title', 'Unlinked Project', '--course', course['id'])
    proj_linked = _run_cli(root, 'project', 'create', '--title', 'Linked Project', '--course', course['id'])
    ag_src = _synthetic_antigravity_transcript(tmp_path / 'iso_ag.jsonl')
    import_work_record_conversation(lib, ag_src, title='Iso Conv', project_ids=[proj_linked['id']])

    wr_store = work_record_store(lib)
    conv_root = wr_store.base_dir / CONVERSATIONS_DIRNAME
    real_open_dir_fd = store_mod._open_ordinary_dir_fd

    def fail_conv_root_permission(path: Path, label: str, *, allow_missing_tail: bool = False):
        if path == conv_root or conv_root in path.parents:
            raise PermissionError(errno.EACCES, 'Permission denied', str(conv_root))
        return real_open_dir_fd(path, label, allow_missing_tail=allow_missing_tail)

    monkeypatch.setattr(store_mod, '_open_ordinary_dir_fd', fail_conv_root_permission)
    try:
        # Unlinked healthy project remains readable via service, HTTP UI/API, and toggle snapshot,
        # while clearly flagging available_conversations_available=False.
        snap = lib.project_work_record(proj_unlinked['id'])
        assert snap['verification']['valid'] is True
        assert snap['available_conversations'] == []
        assert snap['available_conversations_available'] is False

        with TestClient(create_app(lib), base_url='http://localhost') as client:
            assert client.get(f'/api/projects/{proj_unlinked["id"]}/work-record').status_code == 200
            ui_resp = client.get(f'/api/ui/projects/{proj_unlinked["id"]}')
            assert ui_resp.status_code == 200
            assert ui_resp.json()['data']['work_record']['available_conversations_available'] is False

        toggled = set_project_work_record(lib, proj_unlinked['id'], enabled=False)
        assert toggled['work_record'] is not None
        assert toggled['work_record']['available_conversations'] == []
        assert toggled['work_record']['available_conversations_available'] is False
        set_project_work_record(lib, proj_unlinked['id'], enabled=True)

        # Direct conversation listing and projects with linked conversations still fail closed.
        with pytest.raises(PermissionError):
            list_work_record_conversations(lib)
        with pytest.raises(PermissionError):
            lib.project_work_record(proj_linked['id'])
    finally:
        monkeypatch.setattr(store_mod, '_open_ordinary_dir_fd', real_open_dir_fd)

    # Also test _conversations replaced by a regular file as an independent filesystem check.
    file_root = tmp_path / 'file-conv-dir-books'
    file_lib = Library(file_root)
    f_course = _run_cli(file_root, 'course', 'create', '--term', 'Spring 2027', '--title', 'File Conv Seminar')
    f_proj = _run_cli(file_root, 'project', 'create', '--title', 'Unlinked File Conv Project', '--course', f_course['id'])
    f_conv_root = work_record_store(file_lib).base_dir / CONVERSATIONS_DIRNAME
    f_conv_root.write_text('not a directory\n', encoding='utf-8')
    f_snap = file_lib.project_work_record(f_proj['id'])
    assert f_snap['verification']['valid'] is True
    assert f_snap['available_conversations'] == []
    assert f_snap['available_conversations_available'] is False
    with pytest.raises(ValueError, match='ordinary directory'):
        list_work_record_conversations(file_lib)

    # 2. Antigravity blank truncated_fields entries are rejected, and Codex non-string metadata is never stringified.
    for bad_trunc in ([''], ['  '], '  '):
        payload = json.dumps({
            'step_index': 0,
            'type': 'USER_INPUT',
            'source': 'USER',
            'created_at': '2026-12-01T10:00:00Z',
            'content': 'Check truncated_fields guard.',
            'truncated_fields': bad_trunc,
        }).encode('utf-8') + b'\n'
        with pytest.raises(ValueError, match='truncated_fields'):
            detect_and_parse_transcript(payload, fmt='antigravity')

    # Positive control: empty list [] and empty string "" are allowed.
    for ok_trunc in ([], ''):
        payload = json.dumps({
            'step_index': 0,
            'type': 'USER_INPUT',
            'source': 'USER',
            'created_at': '2026-12-01T10:00:00Z',
            'content': 'Whole step with no truncated fields.',
            'truncated_fields': ok_trunc,
        }).encode('utf-8') + b'\n'
        parsed_ok = detect_and_parse_transcript(payload, fmt='antigravity')
        assert len(parsed_ok.turns) == 1

    codex_bad_meta = '\n'.join([
        json.dumps({
            'timestamp': '2026-12-01T10:00:00Z',
            'type': 'session_meta',
            'payload': {'id': ['bad', 'list'], 'model_provider': {'bad': 1}},
        }),
        json.dumps({
            'timestamp': '2026-12-01T10:00:01Z',
            'type': 'turn_context',
            'payload': {'model': ['m1']},
        }),
        json.dumps({
            'timestamp': '2026-12-01T10:00:02Z',
            'type': 'response_item',
            'payload': {
                'type': 'message',
                'role': 'user',
                'content': [{'type': 'input_text', 'text': 'Verify non-string metadata is ignored.'}],
            },
        }),
        json.dumps({
            'timestamp': '2026-12-01T10:00:03Z',
            'type': 'response_item',
            'payload': {
                'type': 'message',
                'role': 'assistant',
                'content': [{'type': 'output_text', 'text': 'Confirmed.'}],
            },
        }),
    ]).encode('utf-8') + b'\n'
    codex_path = tmp_path / 'codex_non_str_meta.jsonl'
    codex_path.write_bytes(codex_bad_meta)
    cstore = WorkRecordStore(tmp_path / 'codex-non-str-records')
    cimp = cstore.import_conversation(codex_path)
    assert cimp['conversation']['source_session_id'] == ''
    assert "['bad'" not in cimp['conversation']['title']
    assert "['m1']" not in cimp['conversation']['title']
    parsed_codex = detect_and_parse_transcript(codex_bad_meta, fmt='codex')
    assert parsed_codex.source_session_id == ''
    assert parsed_codex.model == ''
    assert all("['m1']" not in t.speaker_label and "['m1']" not in t.model for t in parsed_codex.turns)

    # 3. _recover_pending_unlocked fsyncs log + head + record_dir BEFORE unlinking pending.json when head already matches.
    rstore = WorkRecordStore(tmp_path / 'recover-fsync-records')
    first = rstore.append('proj_rec_sync', actor=Actor.user(), entry_type='author_note', summary='First entry.')
    second = rstore.append('proj_rec_sync', actor=Actor.user(), entry_type='author_note', summary='Second entry.')
    rec_dir = rstore.base_dir / 'proj_rec_sync'
    # Recreate the exact crash state where entries.jsonl AND head.json match entry #2 while pending.json remains.
    pending_payload = build_pending(
        record_id='proj_rec_sync',
        expected_entry_count=1,
        expected_head_seq=1,
        expected_head_hash=first.content_hash,
        entry=second,
    )
    pending_path = rec_dir / PENDING_FILENAME
    pending_path.write_text(json.dumps(pending_payload) + '\n', encoding='utf-8')

    real_fsync_dir = store_mod._fsync_dir
    injected_recover_error = False

    def fail_recover_dir_fsync(path):
        nonlocal injected_recover_error
        if path == rec_dir and not injected_recover_error and pending_path.exists():
            injected_recover_error = True
            raise OSError(errno.EIO, 'Simulated recovery dir sync failure')
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_recover_dir_fsync)
    with pytest.raises(OSError, match='Simulated recovery dir sync failure'):
        rstore.recover('proj_rec_sync')
    assert injected_recover_error is True
    # Because _fsync_dir ran BEFORE pending_path.unlink(), pending.json is still present on disk.
    assert pending_path.exists()
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)

    recovered = rstore.recover('proj_rec_sync')
    assert recovered.valid is True
    assert recovered.entry_count == 2
    assert not pending_path.exists()


def test_source_path_whitespace_parent_symlink_strict_json_and_utc_import_normalization(tmp_path):
    """Preserve path whitespace, block symlinked source parents, enforce strict/bounded JSON decoding, preserve surrogate key collisions and unknown Codex payloads, and normalize import timestamps to UTC."""
    from book_library.work_record.conversations import (
        detect_and_parse_transcript,
        read_transcript_source_file,
    )

    # 1. Preserve leading/trailing whitespace in source_path & raw_filename when sibling paths differ only by whitespace.
    dir_ws = tmp_path / 'whitespace_sources'
    dir_ws.mkdir()
    plain_file = _write_jsonl(
        dir_ws / 'session.jsonl',
        [
            {
                'step_index': 0,
                'type': 'USER_INPUT',
                'source': 'USER',
                'created_at': '2026-12-01T10:00:00Z',
                'content': 'Content from untrimmed sibling A.',
            },
        ],
    )
    trailing_file = _write_jsonl(
        dir_ws / 'session.jsonl ',
        [
            {
                'step_index': 0,
                'type': 'USER_INPUT',
                'source': 'USER',
                'created_at': '2026-12-01T10:00:00Z',
                'content': 'Content from trailing-space sibling B.',
            },
        ],
    )
    leading_file = _write_jsonl(
        dir_ws / ' lead_session.jsonl',
        [
            {
                'step_index': 0,
                'type': 'USER_INPUT',
                'source': 'USER',
                'created_at': '2026-12-01T10:00:00Z',
                'content': 'Content from leading-space sibling C.',
            },
        ],
    )

    store = WorkRecordStore(tmp_path / 'ws-records')
    imp_str = store.import_conversation(str(trailing_file))
    conv_b = imp_str['conversation']
    assert conv_b['source_path'] == str(trailing_file)
    assert conv_b['raw_filename'] == 'session.jsonl '
    assert store.read_conversation_bytes(conv_b['conversation_id']) == trailing_file.read_bytes()
    assert store.read_conversation_bytes(conv_b['conversation_id']) != plain_file.read_bytes()

    imp_lead = store.import_conversation(leading_file)
    assert imp_lead['conversation']['source_path'] == str(leading_file)
    assert imp_lead['conversation']['raw_filename'] == ' lead_session.jsonl'

    with pytest.raises(ValueError, match='Provide a path'):
        store.import_conversation('   ')

    # Verify HTTP web import route also preserves trailing whitespace in source_path.
    web_root = tmp_path / 'ws-web-books'
    web_lib = Library(web_root)
    web_course = _run_cli(web_root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Whitespace Seminar')
    web_proj = _run_cli(web_root, 'project', 'create', '--title', 'Whitespace Paper', '--course', web_course['id'])
    with TestClient(create_app(web_lib), base_url='http://localhost') as client:
        headers = _csrf_headers(client)
        resp = client.post(
            f'/api/ui/projects/{web_proj["id"]}/work-record/conversations/import',
            headers=headers,
            json={'fields': {'source_path': str(trailing_file), 'format': 'antigravity'}},
        )
        assert resp.status_code == 200
        linked = resp.json()['data']['work_record']['linked_conversations']
        assert len(linked) == 1
        assert linked[0]['source_path'] == str(trailing_file)
        assert linked[0]['raw_filename'] == 'session.jsonl '

    # 2. Parent directory symlinks are rejected before reading a regular transcript inside.
    real_parent = tmp_path / 'real_parent_dir'
    real_parent.mkdir()
    real_src = _synthetic_antigravity_transcript(real_parent / 'transcript.jsonl')
    sym_parent = tmp_path / 'sym_parent_dir'
    sym_parent.symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(ValueError, match='symbolic link'):
        read_transcript_source_file(sym_parent / 'transcript.jsonl')
    with pytest.raises(ValueError, match='symbolic link'):
        store.import_conversation(sym_parent / 'transcript.jsonl')
    # Positive control: reading through the real parent succeeds (and macOS /var -> /private/var root alias stays usable).
    raw_ok, _, _, _ = read_transcript_source_file(real_src)
    assert len(raw_ok) > 0
    if sys.platform == 'darwin' and str(real_src).startswith('/private/var/'):
        darwin_alias_src = '/' + str(real_src).removeprefix('/private/')
        raw_alias, _, _, _ = read_transcript_source_file(darwin_alias_src)
        assert raw_alias == raw_ok

    # 3. Duplicate JSON keys fail with line-numbered ValueError.
    dup_line = (
        b'{"step_index":0,"type":"USER_INPUT","source":"USER","created_at":"2026-12-01T10:00:00Z",'
        b'"content":"first","content":"second"}\n'
    )
    with pytest.raises(ValueError, match='line 1.*Duplicate JSON key'):
        detect_and_parse_transcript(dup_line, fmt='antigravity')

    # 4. Excessively nested JSON fails with line-numbered ValueError (never unhandled RecursionError).
    deep_norm = ('{"step_index":0,"type":"TOOL_RESULT","source":"SYSTEM","content":' + '[' * 90 + '1' + ']' * 90 + '}\n').encode('utf-8')
    with pytest.raises(ValueError, match='line 1.*nesting depth'):
        detect_and_parse_transcript(deep_norm, fmt='antigravity')
    deep_parser = ('{"step_index":0,"type":"USER_INPUT","source":"USER","content":' + '[' * 1500 + '1' + ']' * 1500 + '}\n').encode('utf-8')
    with pytest.raises(ValueError, match='line 1.*nesting depth'):
        detect_and_parse_transcript(deep_parser, fmt='antigravity')

    # 5. Surrogate dict key collision preserves BOTH values in exported/parsed tool arguments.
    surrogate_tool_line = (
        '{"step_index":0,"type":"TOOL_CALL","source":"AGENT","created_at":"2026-12-01T10:00:00Z",'
        '"tool_calls":[{"name":"inspect","arguments":{"?":"literal_q","\\ud800":"lone_surrogate"}}]}\n'
    ).encode('utf-8')
    parsed_surr = detect_and_parse_transcript(surrogate_tool_line, fmt='antigravity')
    assert len(parsed_surr.turns) == 1
    args_map = parsed_surr.turns[0].tool_calls[0]['args']
    assert len(args_map) == 2
    assert 'literal_q' in args_map.values()
    assert 'lone_surrogate' in args_map.values()
    assert args_map['?'] == 'literal_q'

    # 6. Unknown Codex records with non-dict payloads reach the preservation fallback (never silently telemetry).
    unknown_non_dict_codex = _write_jsonl(
        tmp_path / 'codex_unknown_nondict.jsonl',
        [
            {'timestamp': '2026-12-01T15:00:00Z', 'type': 'session_meta', 'payload': {'id': 'syn_nondict_01'}},
            {'timestamp': '2026-12-01T15:00:01Z', 'type': 'future_notice', 'payload': 'Important string notice'},
            {'timestamp': '2026-12-01T15:00:02Z', 'type': 'future_list', 'payload': ['item_alpha', 'item_beta']},
            {
                'timestamp': '2026-12-01T15:00:03Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Hello.'}]},
            },
        ],
    )
    parsed_unknown = detect_and_parse_transcript(unknown_non_dict_codex.read_bytes(), fmt='codex')
    # Only session_meta counts as telemetry; both unknown non-dict records become system events.
    assert parsed_unknown.telemetry_record_count == 1
    assert parsed_unknown.system_event_count == 2
    assert any('Important string notice' in turn.text for turn in parsed_unknown.turns)
    assert any('item_alpha' in turn.text for turn in parsed_unknown.turns)

    # 7. Explicit non-UTC imported_at timestamps are normalized to UTC while preserving the instant.
    imp_utc = store.import_conversation(
        plain_file,
        title='UTC Normalized Chat',
        imported_at='2026-12-01T10:00:00-05:00',
    )
    assert imp_utc['conversation']['imported_at'] == '2026-12-01T15:00:00+00:00'
    linked_utc = store.link_conversation(imp_utc['conversation']['conversation_id'], ['proj_utc'])
    assert linked_utc['entries'][0]['details']['imported_at'] == '2026-12-01T15:00:00+00:00'
    assert store.verify('proj_utc').valid is True


def test_codex_per_item_mirror_suppression_historical_entries_and_markdown_inline_escaping(tmp_path):
    """Suppress only matched Codex mirrors per item, keep historical schema-v1 entries readable, and escape Markdown inline syntax."""
    from book_library.work_record.chain import build_head, compute_content_hash, verify_chain
    from book_library.work_record.models import SCHEMA_VERSION, WorkRecordEntry

    # 1. Per-item message & tool mirror suppression keeps unmatched fallbacks visible while suppressing matched mirrors.
    codex_mixed = _write_jsonl(
        tmp_path / 'codex_per_item_mirrors.jsonl',
        [
            {'timestamp': '2026-12-01T16:00:00Z', 'type': 'session_meta', 'payload': {'id': 'syn_mirrors_01'}},
            # A developer-role response_item.message MUST NOT suppress later unmatched event_msg.user_message!
            {
                'timestamp': '2026-12-01T16:00:01Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'role': 'developer', 'content': [{'type': 'input_text', 'text': 'Developer guidance.'}]},
            },
            {
                'timestamp': '2026-12-01T16:00:02Z',
                'type': 'event_msg',
                'payload': {'type': 'user_message', 'message': 'Unmatched fallback user prompt.'},
            },
            # Matched canonical user prompt + both event_msg and item_completed mirrors -> keep once!
            {
                'timestamp': '2026-12-01T16:00:03Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'id': 'msg_u2', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Matched canonical prompt.'}]},
            },
            {
                'timestamp': '2026-12-01T16:00:03Z',
                'type': 'event_msg',
                'payload': {'type': 'user_message', 'message': 'Matched canonical prompt.'},
            },
            {
                'timestamp': '2026-12-01T16:00:03Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'item_completed',
                    'item': {'id': 'msg_u2', 'type': 'UserMessage', 'content': [{'text': 'Matched canonical prompt.'}]},
                },
            },
            # Matched canonical assistant reply + mirror + separate UNMATCHED assistant event_msg.
            {
                'timestamp': '2026-12-01T16:00:04Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'id': 'msg_a1', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Matched assistant reply.'}]},
            },
            {
                'timestamp': '2026-12-01T16:00:04Z',
                'type': 'event_msg',
                'payload': {'type': 'agent_message', 'message': 'Matched assistant reply.'},
            },
            {
                'timestamp': '2026-12-01T16:00:05Z',
                'type': 'event_msg',
                'payload': {'type': 'agent_message', 'message': 'Unmatched assistant fallback.'},
            },
            # Canonical function_call + matched CommandExecution mirror + UNMATCHED FileChange & CommandExecution.
            {
                'timestamp': '2026-12-01T16:00:06Z',
                'type': 'response_item',
                'payload': {'type': 'function_call', 'name': 'shell', 'call_id': 'call_cmd_1', 'arguments': '{"cmd":"ls"}'},
            },
            {
                'timestamp': '2026-12-01T16:00:06Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'item_completed',
                    'item': {'id': 'call_cmd_1', 'type': 'CommandExecution', 'command': 'ls', 'status': 'completed'},
                },
            },
            {
                'timestamp': '2026-12-01T16:00:07Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'item_completed',
                    'item': {'id': 'fc_unique_1', 'type': 'FileChange', 'changes': [{'path': 'chapter1.md', 'kind': 'update'}]},
                },
            },
            {
                'timestamp': '2026-12-01T16:00:08Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'item_completed',
                    'item': {'id': 'cmd_unique_2', 'type': 'CommandExecution', 'command': 'pytest -q', 'status': 'completed'},
                },
            },
            # Canonical web_search_call + matched WebSearch mirror + UNMATCHED WebSearch.
            {
                'timestamp': '2026-12-01T16:00:09Z',
                'type': 'response_item',
                'payload': {'type': 'web_search_call', 'action': {'query': 'alpha search query'}},
            },
            {
                'timestamp': '2026-12-01T16:00:09Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'item_completed',
                    'item': {'id': 'ws_m', 'type': 'WebSearch', 'query': 'alpha search query'},
                },
            },
            {
                'timestamp': '2026-12-01T16:00:10Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'item_completed',
                    'item': {'id': 'ws_u', 'type': 'WebSearch', 'query': 'beta search query'},
                },
            },
        ],
    )
    store = WorkRecordStore(tmp_path / 'mirror-records')
    imp = store.import_conversation(codex_mixed, fmt='codex', title='Mirror Fidelity Check')
    conv = imp['conversation']
    # User prompts: unmatched fallback + matched canonical (mirrors suppressed) = 2.
    assert conv['user_prompt_count'] == 2
    # Assistant replies: matched canonical (mirror suppressed) + unmatched fallback = 2.
    assert conv['assistant_response_count'] == 2
    # Tool events: function_call + unmatched FileChange + unmatched CommandExecution + web_search_call + unmatched WebSearch = 5.
    assert conv['tool_event_count'] == 5

    store.link_conversation(conv['conversation_id'], ['proj_mirrors'])
    md_doc = store.export_markdown('proj_mirrors')
    html_doc = store.export_html('proj_mirrors')
    for doc in (md_doc, html_doc):
        assert 'Unmatched fallback user prompt.' in doc
        assert doc.count('Matched canonical prompt.') == 1
        assert doc.count('Matched assistant reply.') == 1
        assert 'Unmatched assistant fallback.' in doc
        assert 'chapter1.md' in doc
        assert 'pytest -q' in doc
        assert doc.count('alpha search query') == 1
        assert 'beta search query' in doc

    # 1b. Unrendered telemetry response_item records (empty reasoning, unknown response_item types)
    #     must NEVER suppress completed tool events that share an id or call_id.
    codex_unrendered_ids = _write_jsonl(
        tmp_path / 'codex_unrendered_ids.jsonl',
        [
            {'timestamp': '2026-12-01T16:10:00Z', 'type': 'session_meta', 'payload': {'id': 'syn_unrendered_01'}},
            {
                'timestamp': '2026-12-01T16:10:01Z',
                'type': 'response_item',
                'payload': {'type': 'reasoning', 'id': 'item-empty-r', 'summary': '', 'content': ''},
            },
            {
                'timestamp': '2026-12-01T16:10:02Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'item_completed',
                    'item': {'id': 'item-empty-r', 'type': 'FileChange', 'changes': [{'path': 'empty_r_change.md', 'kind': 'update'}]},
                },
            },
            {
                'timestamp': '2026-12-01T16:10:03Z',
                'type': 'response_item',
                'payload': {'type': 'future_meta', 'id': 'item-unk', 'call_id': 'call-unk'},
            },
            {
                'timestamp': '2026-12-01T16:10:04Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'item_completed',
                    'item': {'id': 'item-unk', 'type': 'FileChange', 'changes': [{'path': 'unk_id_change.md', 'kind': 'create'}]},
                },
            },
            {
                'timestamp': '2026-12-01T16:10:05Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'item_completed',
                    'item': {'id': 'other-1', 'call_id': 'call-unk', 'type': 'CommandExecution', 'command': 'echo retained', 'status': 'completed'},
                },
            },
        ],
    )
    unrendered_imp = store.import_conversation(codex_unrendered_ids, fmt='codex', title='Unrendered Telemetry Non-Suppression')
    assert unrendered_imp['conversation']['turn_count'] == 3
    assert unrendered_imp['conversation']['tool_event_count'] == 3
    store.link_conversation(unrendered_imp['conversation']['conversation_id'], ['proj_unrendered_ids'])
    for doc in (store.export_markdown('proj_unrendered_ids'), store.export_html('proj_unrendered_ids')):
        assert 'empty_r_change.md' in doc
        assert 'unk_id_change.md' in doc
        assert 'echo retained' in doc

    # 2. Historical schema-v1 conversation_linked entries with legacy category/attestation stay readable & verifiable,
    #    while strict build_entry() rejects invalid category/attestation for newly constructed entries.
    legacy_body = {
        'schema_version': SCHEMA_VERSION,
        'record_id': 'proj_legacy',
        'seq': 1,
        'entry_id': 'wre_legacyconv00000001',
        'timestamp': '2026-01-01T12:00:00+00:00',
        'actor': Actor.user().to_dict(),
        'producer': 'work_record',
        'category': 'author_work',
        'entry_type': 'conversation_linked',
        'attestation': 'user_attested',
        'summary': 'Legacy conversation link entry.',
        'details': {'conversation_id': 'conv_' + 'a' * 24},
        'prev_hash': '0' * 64,
    }
    legacy_raw = {**legacy_body, 'content_hash': compute_content_hash(legacy_body)}
    parsed_legacy = WorkRecordEntry.from_dict(legacy_raw)
    assert parsed_legacy.entry_type == 'conversation_linked'
    assert parsed_legacy.category == 'author_work'
    assert parsed_legacy.attestation == 'user_attested'
    legacy_head = build_head(
        record_id='proj_legacy',
        entry_count=1,
        head_seq=1,
        head_hash=parsed_legacy.content_hash,
        updated_at=parsed_legacy.timestamp,
    )
    chain_ver, chain_entries = verify_chain(
        'proj_legacy',
        raw_log_bytes=(canonical_json(legacy_raw) + '\n').encode('utf-8'),
        raw_head_bytes=(json.dumps(legacy_head) + '\n').encode('utf-8'),
        has_log_file=True,
        has_head_file=True,
    )
    assert chain_ver.valid is True
    assert len(chain_entries) == 1

    with pytest.raises(ValueError, match="category 'ai_assistance'"):
        build_entry(
            record_id='proj_strict',
            seq=1,
            prev_hash='0' * 64,
            actor=Actor.user(),
            entry_type='conversation_linked',
            category='author_work',
            attestation='system_recorded',
            summary='Strict reject category.',
        )
    with pytest.raises(ValueError, match="attestation 'system_recorded'"):
        build_entry(
            record_id='proj_strict',
            seq=1,
            prev_hash='0' * 64,
            actor=Actor.user(),
            entry_type='conversation_unlinked',
            category='ai_assistance',
            attestation='user_attested',
            summary='Strict reject attestation.',
        )

    # 3. Markdown inline escaping prevents image/link rendering in titles and single-line notes outside fences.
    md_src = _synthetic_antigravity_transcript(tmp_path / 'md_inline_ag.jsonl')
    md_title = 'Draft ![pixel](https://example.invalid/p.png) [link](https://example.invalid) `code`'
    md_note = 'Check ![tracker](https://example.invalid/n.png) and [ref](https://example.invalid)'
    md_imp = store.import_conversation(md_src, title=md_title)
    store.link_conversation(md_imp['conversation']['conversation_id'], ['proj_md_escape'], note=md_note)
    escaped_md = store.export_markdown('proj_md_escape')

    in_fence = False
    fence_len = 0
    outside_lines: list[str] = []
    for line in escaped_md.splitlines():
        stripped = line.lstrip()
        if not in_fence:
            if stripped.startswith('```'):
                in_fence = True
                fence_len = len(stripped) - len(stripped.lstrip('`'))
                continue
            outside_lines.append(line)
        elif stripped.startswith('`' * fence_len) and stripped.strip('`') == '':
            in_fence = False
            fence_len = 0
    assert not in_fence
    outside_md = '\n'.join(outside_lines)
    assert '![pixel](' not in outside_md
    assert '![tracker](' not in outside_md
    assert '[link](' not in outside_md
    assert '[ref](' not in outside_md
    assert r'\!\[pixel\]' in outside_md
    assert r'\!\[tracker\]' in outside_md
    assert r'\[link\]' in outside_md


def test_bounded_archive_reads_retry_sync_metadata_discovery_resumable_partial_and_activity_guard(tmp_path, monkeypatch):
    """Verify bounded archive reads, post-rename retry sync, metadata-only discovery, invalid-chain association separation, resumable partial link/unlink, activity guard, and OpenAPI POST bodies."""
    import errno
    from book_library.work_record import PartialWorkRecordOperationError
    from book_library.work_record import store as store_mod
    from book_library.work_record.conversations import (
        CONVERSATION_RAW_FILENAME,
        CONVERSATIONS_DIRNAME,
    )
    from book_library.work_records import (
        import_work_record_conversation,
        work_record_store,
    )

    ag_src = _synthetic_antigravity_transcript(tmp_path / 'hardening_ag.jsonl')
    cx_src = _synthetic_codex_session(tmp_path / 'hardening_cx.jsonl')

    # 1. Bounded archive reads reject oversized archived replacements across verify/list/export without reading to EOF.
    cap_store = WorkRecordStore(tmp_path / 'cap-records')
    cap_imp = cap_store.import_conversation(ag_src, title='Bounded Read Chat')
    cap_cid = cap_imp['conversation']['conversation_id']
    cap_store.link_conversation(cap_cid, ['proj_cap'])
    raw_path = cap_store.base_dir / CONVERSATIONS_DIRNAME / cap_cid / CONVERSATION_RAW_FILENAME
    orig_bytes = raw_path.read_bytes()

    # Ordinary archive right at the limit remains verifiable.
    monkeypatch.setattr(store_mod, 'MAX_CONVERSATION_BYTES', len(orig_bytes))
    assert cap_store.verify('proj_cap').valid is True

    # Replacing with bytes larger than MAX_CONVERSATION_BYTES fails closed as conversation_size_mismatch
    # WITHOUT reading payload bytes to EOF (rejected upfront by fstat and capped while streaming).
    oversized_payload = orig_bytes + b'X' * 64
    raw_path.write_bytes(oversized_payload)
    raw_ino = os.lstat(raw_path).st_ino
    real_fdopen = os.fdopen
    oversized_fdopen_calls = 0

    def spy_fdopen(fd, *args, **kwargs):
        nonlocal oversized_fdopen_calls
        if os.fstat(fd).st_ino == raw_ino:
            oversized_fdopen_calls += 1
        return real_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(store_mod.os, 'fdopen', spy_fdopen)
    v_over = cap_store.verify('proj_cap')
    assert v_over.valid is False
    assert v_over.status == 'tampered'
    assert any(issue.code == 'conversation_size_mismatch' for issue in v_over.issues)

    l_over = cap_store.list_conversations(verify_content=True)
    assert l_over[0]['integrity_valid'] is False
    assert l_over[0]['integrity_status'] == 'corrupt'
    assert 'exceeds maximum supported size' in l_over[0]['integrity_error']

    e_over = cap_store.export('proj_cap', fmt='html')
    assert e_over['verification']['valid'] is False
    # Upfront fstat rejected the oversized replacement before os.fdopen read a single payload byte.
    assert oversized_fdopen_calls == 0

    # Also prove the streaming chunk loop stops strictly before EOF even if fstat under-reports size.
    stream_file = tmp_path / 'streaming_cap.jsonl'
    stream_total = store_mod._READ_CHUNK_BYTES * 4
    stream_cap = store_mod._READ_CHUNK_BYTES
    stream_file.write_bytes(b'A' * stream_total)
    stream_ino = os.lstat(stream_file).st_ino
    real_fstat = os.fstat
    stream_bytes_read = 0

    class _FakeSmallStat:
        def __init__(self, st):
            self._st = st
            self.st_size = 0

        def __getattr__(self, name):
            return getattr(self._st, name)

    class _CountingStream:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def read(self, size=-1):
            nonlocal stream_bytes_read
            chunk = self._inner.read(size)
            stream_bytes_read += len(chunk)
            return chunk

    def fake_small_fstat(fd):
        st = real_fstat(fd)
        if st.st_ino == stream_ino:
            return _FakeSmallStat(st)
        return st

    def counting_fdopen(fd, *args, **kwargs):
        st = real_fstat(fd)
        stream = real_fdopen(fd, *args, **kwargs)
        if st.st_ino == stream_ino:
            return _CountingStream(stream)
        return stream

    monkeypatch.setattr(store_mod.os, 'fstat', fake_small_fstat)
    monkeypatch.setattr(store_mod.os, 'fdopen', counting_fdopen)
    with pytest.raises(store_mod._ArchiveSizeExceededError):
        store_mod._read_ordinary_bytes(stream_file, 'Streaming test file', max_bytes=stream_cap)
    assert stream_cap < stream_bytes_read < stream_total

    # Restore MAX_CONVERSATION_BYTES & original bytes.
    monkeypatch.undo()
    raw_path.write_bytes(orig_bytes)
    assert cap_store.verify('proj_cap').valid is True

    # 2. Post-rename _fsync_dir failure leaves archive visible; retry syncs conv_root under write lock before returning already_imported=True.
    sync_store = WorkRecordStore(tmp_path / 'post-rename-sync-records')
    conv_root = sync_store.base_dir / CONVERSATIONS_DIRNAME
    real_fsync_dir = store_mod._fsync_dir
    post_rename_failed = False
    retry_fsync_targets: list[Path] = []

    def fail_post_rename_sync(path: Path):
        nonlocal post_rename_failed
        if path == conv_root and not post_rename_failed:
            # Trigger ONLY after os.rename has published a conv_* directory inside conv_root!
            if any(child.name.startswith('conv_') for child in conv_root.iterdir()):
                post_rename_failed = True
                raise OSError(errno.EIO, 'Simulated post-rename conv_root fsync failure')
        if post_rename_failed:
            retry_fsync_targets.append(path)
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_post_rename_sync)
    with pytest.raises(OSError, match='Simulated post-rename conv_root fsync failure'):
        sync_store.import_conversation(ag_src, title='Post-Rename Retry Sync')
    assert post_rename_failed is True

    # Clear spy after the failed first import so ONLY syncs executed by the retry are counted.
    retry_fsync_targets.clear()
    retried = sync_store.import_conversation(ag_src, title='Post-Rename Retry Sync')
    assert retried['already_imported'] is True
    assert conv_root in retry_fsync_targets
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)

    # 3. Metadata-only discovery in get_project_work_record & list_conversations(verify_content=False) avoids reading transcript.jsonl
    #    and never labels metadata-only rows as verified; invalid project chains are separated into unverified_linked_record_ids.
    disc_root = tmp_path / 'discovery-books'
    disc_lib = Library(disc_root)
    disc_course = _run_cli(disc_root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Discovery Seminar')
    disc_p1 = _run_cli(disc_root, 'project', 'create', '--title', 'Discovery One', '--course', disc_course['id'])
    disc_p2 = _run_cli(disc_root, 'project', 'create', '--title', 'Discovery Two', '--course', disc_course['id'])
    disc_p3 = _run_cli(disc_root, 'project', 'create', '--title', 'Discovery Unlinked', '--course', disc_course['id'])

    imp1 = import_work_record_conversation(disc_lib, ag_src, title='Discovery AG', project_ids=[disc_p1['id'], disc_p2['id']])
    imp2 = import_work_record_conversation(disc_lib, cx_src, title='Discovery CX')
    disc_cid1 = imp1['conversation']['conversation_id']
    disc_cid2 = imp2['conversation']['conversation_id']
    disc_store = work_record_store(disc_lib)

    # Tamper disc_p2's head checkpoint so its chain is invalid while disc_p1 remains valid.
    p2_head = disc_store.base_dir / disc_p2['id'] / store_mod.HEAD_FILENAME
    p2_head_orig = p2_head.read_bytes()
    p2_head.write_text('{"corrupt": true}\n', encoding='utf-8')

    read_paths: list[Path] = []
    real_read_ordinary = store_mod._read_ordinary_bytes

    def spy_read_ordinary(path: Path, label: str, **kwargs):
        read_paths.append(path)
        return real_read_ordinary(path, label, **kwargs)

    monkeypatch.setattr(store_mod, '_read_ordinary_bytes', spy_read_ordinary)
    try:
        snap = disc_lib.project_work_record(disc_p3['id'])
        assert snap['available_conversations_available'] is True
        avail = snap['available_conversations']
        assert {row['conversation_id'] for row in avail} == {disc_cid1, disc_cid2}
        # Metadata-only discovery MUST NEVER read transcript.jsonl or claim integrity_valid=True!
        assert not any(p.name == CONVERSATION_RAW_FILENAME for p in read_paths)
        for row in avail:
            assert row['integrity_valid'] is None
            assert row['integrity_status'] == 'unverified'
        row1 = next(row for row in avail if row['conversation_id'] == disc_cid1)
        assert row1['linked_record_ids'] == [disc_p1['id']]
        assert row1.get('unverified_linked_record_ids') == [disc_p2['id']]

        # Explicit full list_conversations(verify_content=True) DOES verify transcripts and marks integrity_valid=True.
        read_paths.clear()
        full_rows = disc_store.list_conversations(verify_content=True)
        assert any(p.name == CONVERSATION_RAW_FILENAME for p in read_paths)
        assert all(row['integrity_valid'] is True and row['integrity_status'] == 'verified' for row in full_rows)
        full_row1 = next(row for row in full_rows if row['conversation_id'] == disc_cid1)
        assert full_row1['linked_record_ids'] == [disc_p1['id']]
        assert full_row1.get('unverified_linked_record_ids') == [disc_p2['id']]
    finally:
        monkeypatch.setattr(store_mod, '_read_ordinary_bytes', real_read_ordinary)
        p2_head.write_bytes(p2_head_orig)

    # 4. Resumable partial multi-project link & unlink (both pre-append and post-append failures).
    res_store = WorkRecordStore(tmp_path / 'resume-records')
    rcid = res_store.import_conversation(ag_src, title='Resumable Session')['conversation']['conversation_id']

    # 4a. Pre-append failure on proj_b during link -> PartialWorkRecordOperationError -> resume=True completes cleanly.
    real_open_ordinary = store_mod._open_ordinary_file

    def fail_proj_b_pre_append(path: Path, flags: int, label: str, *, mode: int = 0o600) -> int:
        if path.name == LOG_FILENAME and path.parent.name == 'proj_b' and (flags & os.O_APPEND):
            raise OSError(errno.EIO, 'Simulated pre-append failure on proj_b')
        return real_open_ordinary(path, flags, label, mode=mode)

    monkeypatch.setattr(store_mod, '_open_ordinary_file', fail_proj_b_pre_append)
    with pytest.raises(PartialWorkRecordOperationError) as pre_exc:
        res_store.link_conversation(rcid, ['proj_a', 'proj_b', 'proj_c'])
    monkeypatch.setattr(store_mod, '_open_ordinary_file', real_open_ordinary)

    assert pre_exc.value.action == 'link'
    assert pre_exc.value.conversation_id == rcid
    assert pre_exc.value.committed_record_ids == ['proj_a']
    assert pre_exc.value.failed_record_id == 'proj_b'
    assert pre_exc.value.unstarted_record_ids == ['proj_c']
    assert pre_exc.value.target_statuses == {
        'proj_a': 'committed',
        'proj_b': 'failed_pending_recovery',
        'proj_c': 'unstarted',
    }
    # Without resume=True, retrying the original full list fails because proj_a is already linked.
    with pytest.raises(ValueError, match='already linked'):
        res_store.link_conversation(rcid, ['proj_a', 'proj_b', 'proj_c'])
    # With resume=True, proj_b recovers cleanly (discarding unappended pending), proj_a is skipped, and proj_b/proj_c link once.
    resumed_pre = res_store.link_conversation(rcid, ['proj_a', 'proj_b', 'proj_c'], resume=True)
    assert resumed_pre['linked_record_ids'] == ['proj_b', 'proj_c']
    assert resumed_pre['already_linked_record_ids'] == ['proj_a']
    assert resumed_pre['target_statuses'] == {'proj_a': 'already_linked', 'proj_b': 'linked', 'proj_c': 'linked'}
    for rid in ('proj_a', 'proj_b', 'proj_c'):
        assert res_store.verify(rid).valid is True
        assert len(res_store.entries(rid)) == 1

    # 4b. Post-append failure on proj_e (head.json write fails AFTER entries.jsonl appended) -> resume=True finishes proj_e
    #     via recovery, skips both proj_d and recovered proj_e without duplicating entries, and links proj_f.
    real_atomic_write = store_mod._atomic_write_json

    def fail_proj_e_head(path: Path, payload: dict, **kwargs):
        if path.name == store_mod.HEAD_FILENAME and path.parent.name == 'proj_e':
            raise OSError(errno.EIO, 'Simulated post-append head failure on proj_e')
        return real_atomic_write(path, payload, **kwargs)

    monkeypatch.setattr(store_mod, '_atomic_write_json', fail_proj_e_head)
    with pytest.raises(PartialWorkRecordOperationError) as post_exc:
        res_store.link_conversation(rcid, ['proj_d', 'proj_e', 'proj_f'])
    monkeypatch.setattr(store_mod, '_atomic_write_json', real_atomic_write)

    assert post_exc.value.committed_record_ids == ['proj_d']
    assert post_exc.value.failed_record_id == 'proj_e'
    assert post_exc.value.unstarted_record_ids == ['proj_f']
    resumed_post = res_store.link_conversation(rcid, ['proj_d', 'proj_e', 'proj_f'], resume=True)
    assert resumed_post['linked_record_ids'] == ['proj_f']
    assert resumed_post['already_linked_record_ids'] == ['proj_d', 'proj_e']
    assert resumed_post['target_statuses'] == {
        'proj_d': 'already_linked',
        'proj_e': 'already_linked',
        'proj_f': 'linked',
    }
    for rid in ('proj_d', 'proj_e', 'proj_f'):
        assert res_store.verify(rid).valid is True
        assert len(res_store.entries(rid)) == 1

    # 4c. Partial multi-project unlink failure + CLI --resume completes cleanly with zero duplicate unlinks.
    cli_root = tmp_path / 'cli-resume-books'
    cli_lib = Library(cli_root)
    cli_course = _run_cli(cli_root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Resume CLI Seminar')
    cp1 = _run_cli(cli_root, 'project', 'create', '--title', 'CLI Proj 1', '--course', cli_course['id'])
    cp2 = _run_cli(cli_root, 'project', 'create', '--title', 'CLI Proj 2', '--course', cli_course['id'])
    cp3 = _run_cli(cli_root, 'project', 'create', '--title', 'CLI Proj 3', '--course', cli_course['id'])
    cli_ids = sorted([cp1['id'], cp2['id'], cp3['id']])
    cli_imp = import_work_record_conversation(cli_lib, ag_src, title='CLI Resume Chat', project_ids=cli_ids)
    cli_cid = cli_imp['conversation']['conversation_id']

    def fail_second_unlink(path: Path, flags: int, label: str, *, mode: int = 0o600) -> int:
        if path.name == LOG_FILENAME and path.parent.name == cli_ids[1] and (flags & os.O_APPEND):
            raise OSError(errno.EIO, 'Simulated unlink failure on second project')
        return real_open_ordinary(path, flags, label, mode=mode)

    monkeypatch.setattr(store_mod, '_open_ordinary_file', fail_second_unlink)
    with pytest.raises(PartialWorkRecordOperationError) as unlink_exc:
        cli_lib.unlink_work_record_conversation(cli_cid, cli_ids, reason='Partial unlink test')
    monkeypatch.setattr(store_mod, '_open_ordinary_file', real_open_ordinary)
    assert unlink_exc.value.action == 'unlink'
    assert unlink_exc.value.committed_record_ids == [cli_ids[0]]
    assert unlink_exc.value.failed_record_id == cli_ids[1]
    assert unlink_exc.value.unstarted_record_ids == [cli_ids[2]]

    resumed_unlink = _run_cli(
        cli_root,
        'work-record',
        'unlink-conversation',
        '--conversation',
        cli_cid,
        '--project',
        cli_ids[0],
        '--project',
        cli_ids[1],
        '--project',
        cli_ids[2],
        '--reason',
        'Resumed unlink test',
        '--resume',
    )
    assert resumed_unlink['unlinked_project_ids'] == [cli_ids[1], cli_ids[2]]
    assert resumed_unlink['already_unlinked_project_ids'] == [cli_ids[0]]
    cli_store = work_record_store(cli_lib)
    for pid in cli_ids:
        inspected = cli_store.inspect(pid)
        assert inspected['verification']['valid'] is True
        assert inspected['linked_conversations'] == []
        assert [e['entry_type'] for e in inspected['entries']] == [
            'work_record_enabled',
            'conversation_linked',
            'conversation_unlinked',
        ]

    # 5. Library.record_project_activity rejects reserved conversation_linked / conversation_unlinked before locking.
    guard_root = tmp_path / 'activity-guard-books'
    guard_lib = Library(guard_root)
    for forbidden in ('conversation_linked', 'conversation_unlinked'):
        with pytest.raises(ValueError, match='import-conversation, link-conversation, or unlink-conversation'):
            guard_lib.record_project_activity(
                'proj_guard_01',
                actor=Actor.user(),
                entry_type=forbidden,
                category='ai_assistance',
                summary='Blocked via shared activity API.',
                details={},
            )
    assert not (guard_root / '.library').exists()

    # Also verify on an intact enabled project that record_project_activity rejects without corrupting the chain.
    before_entries = cli_store.entries(cli_ids[0])
    with pytest.raises(ValueError, match='import-conversation, link-conversation, or unlink-conversation'):
        cli_lib.record_project_activity(
            cli_ids[0],
            actor=Actor.user(),
            entry_type='conversation_linked',
            category='ai_assistance',
            summary='Blocked on active project.',
            details={},
        )
    assert cli_store.verify(cli_ids[0]).valid is True
    assert len(cli_store.entries(cli_ids[0])) == len(before_entries)

    # 6. Conversation POST routes (unprefixed HTML errors + /api/ui JSON UiError incl. 413/415)
    #    declare required action fields in both form & JSON schemas and omit phantom 422s.
    schema = create_app(disc_lib).openapi()
    expected_routes = {
        '/projects/{project_id}/work-record/conversations/import': (
            {'csrf', 'source_path', 'format', 'title', 'note'},
            'source_path',
        ),
        '/projects/{project_id}/work-record/conversations/link': (
            {'csrf', 'conversation_id', 'note'},
            'conversation_id',
        ),
        '/projects/{project_id}/work-record/conversations/unlink': (
            {'csrf', 'conversation_id', 'reason'},
            'conversation_id',
        ),
    }
    for route_path, (fields, required_field) in expected_routes.items():
        op = schema['paths'][route_path]['post']
        body = op['requestBody']
        assert body['required'] is True
        form_schema = body['content']['application/x-www-form-urlencoded']['schema']
        assert fields.issubset(set(form_schema['properties'].keys()))
        assert 'csrf' in form_schema['required']
        assert required_field in form_schema['required']
        json_schema = body['content']['application/json']['schema']
        assert json_schema['additionalProperties'] is False
        assert 'fields' in json_schema['required']
        fields_obj = json_schema['properties']['fields']
        assert fields_obj['maxProperties'] == 200
        assert 'additionalProperties' in fields_obj
        extra_branches = fields_obj['additionalProperties']['anyOf']
        assert any(b.get('type') == 'string' for b in extra_branches)
        assert any(b.get('type') == 'array' and b.get('items', {}).get('type') == 'string' for b in extra_branches)
        assert required_field in fields_obj['required']
        field_prop = fields_obj['properties'][required_field]
        str_branch = next(branch for branch in field_prop['anyOf'] if branch.get('type') == 'string')
        arr_branch = next(branch for branch in field_prop['anyOf'] if branch.get('type') == 'array')
        assert str_branch['minLength'] == 1
        assert arr_branch['minItems'] == 1
        assert arr_branch['items'] == {'type': 'string'}
        responses = op['responses']
        for code in ('400', '403', '404', '409', '413', '415', '500'):
            assert code in responses, (route_path, code)
            assert 'text/html' in responses[code]['content'], (route_path, code)
        assert '422' not in responses, route_path

        ui_path = '/api/ui' + route_path
        ui_op = schema['paths'][ui_path]['post']
        ui_json_schema = ui_op['requestBody']['content']['application/json']['schema']
        assert ui_json_schema['additionalProperties'] is False
        ui_fields_obj = ui_json_schema['properties']['fields']
        assert ui_fields_obj['maxProperties'] == 200
        assert required_field in ui_fields_obj['required']
        ui_arr_branch = next(
            b for b in ui_fields_obj['properties'][required_field]['anyOf'] if b.get('type') == 'array'
        )
        assert ui_arr_branch['minItems'] == 1
        assert ui_arr_branch['items'] == {'type': 'string'}
        ui_responses = ui_op['responses']
        for code in ('400', '403', '404', '409', '413', '415', '500'):
            assert code in ui_responses, (ui_path, code)
            assert 'application/json' in ui_responses[code]['content'], (ui_path, code)
        assert '422' not in ui_responses, ui_path

    # Live check: JSON array contract matches handler on both unprefixed and /api/ui routes:
    # empty array [] and trailing-empty [valid_id, ""] are rejected 400 with no link saved,
    # while ["", valid_id] is accepted 200 and saves the link on both route prefixes.
    with TestClient(create_app(disc_lib), base_url='http://localhost') as client:
        tok = client.get('/api/ui/bootstrap').json()['csrf']
        r_empty_arr = client.post(
            f'/api/ui/projects/{disc_p1["id"]}/work-record/conversations/link',
            headers={'Origin': 'http://localhost', 'X-CSRF-Token': tok},
            json={'fields': {'conversation_id': []}},
        )
        assert r_empty_arr.status_code == 400
        assert [c['conversation_id'] for c in disc_store.inspect(disc_p1['id'])['linked_conversations']] == [disc_cid1]

        r_trailing_unprefixed = client.post(
            f'/projects/{disc_p1["id"]}/work-record/conversations/link',
            headers={'Origin': 'http://localhost', 'X-CSRF-Token': tok},
            json={'fields': {'conversation_id': [disc_cid2, '']}},
        )
        assert r_trailing_unprefixed.status_code == 400
        assert [c['conversation_id'] for c in disc_store.inspect(disc_p1['id'])['linked_conversations']] == [disc_cid1]

        r_trailing_ui = client.post(
            f'/api/ui/projects/{disc_p3["id"]}/work-record/conversations/link',
            headers={'Origin': 'http://localhost', 'X-CSRF-Token': tok},
            json={'fields': {'conversation_id': [disc_cid2, '']}},
        )
        assert r_trailing_ui.status_code == 400
        assert [c['conversation_id'] for c in disc_store.inspect(disc_p3['id'])['linked_conversations']] == []

        r_leading_unprefixed = client.post(
            f'/projects/{disc_p1["id"]}/work-record/conversations/link',
            headers={'Origin': 'http://localhost', 'X-CSRF-Token': tok},
            json={'fields': {'conversation_id': ['', disc_cid2]}},
        )
        assert r_leading_unprefixed.status_code == 200
        assert [c['conversation_id'] for c in disc_store.inspect(disc_p1['id'])['linked_conversations']] == [
            disc_cid1,
            disc_cid2,
        ]

        r_leading_ui = client.post(
            f'/api/ui/projects/{disc_p3["id"]}/work-record/conversations/link',
            headers={'Origin': 'http://localhost', 'X-CSRF-Token': tok},
            json={'fields': {'conversation_id': ['', disc_cid2]}},
        )
        assert r_leading_ui.status_code == 200
        assert [c['conversation_id'] for c in disc_store.inspect(disc_p3['id'])['linked_conversations']] == [disc_cid2]


def test_codex_plans_utf8_values_summary_honesty_parent_sync_meta_depth_case_locks_and_single_observation(
    tmp_path, monkeypatch
):
    """Verify Codex Plan retention, distinct surrogate exports, honest summary & mirror wording, trailing-space paths, parent-dir sync retries, deep meta.json corruption, global case-safe lock ordering, Phase 1/2 partial status accuracy, web uncertain-commit 500s, list-route 400s, archive-ID resume, single-observation snapshots, and inspect single-read reuse."""
    import errno
    from book_library.work_record import PartialWorkRecordOperationError
    from book_library.work_record import store as store_mod
    from book_library.work_record.conversations import (
        CONVERSATION_META_FILENAME,
        CONVERSATION_RAW_FILENAME,
        CONVERSATIONS_DIRNAME,
        detect_and_parse_transcript,
    )
    from book_library.work_records import (
        get_project_work_record,
        import_work_record_conversation,
        list_work_record_conversations,
        work_record_store,
    )

    # 1. Distinct tool argument & plain-text values ('?', '\ufffd', literal '\\ud800', lone '\ud800', '\ud801',
    #    ordinary UTF-8) remain distinct in BOTH Markdown and HTML exports while ordinary UTF-8 stays unchanged.
    surr_vals_src = tmp_path / 'surrogate_distinct_exports.jsonl'
    surr_vals_bytes = (
        '{"step_index":0,"type":"USER_INPUT","source":"USER_EXPLICIT","created_at":"2026-12-01T10:00:00Z",'
        '"content":"Literal \\\\ud800 text."}\n'
        '{"step_index":1,"type":"USER_INPUT","source":"USER_EXPLICIT","created_at":"2026-12-01T10:00:01Z",'
        '"content":"Surrogate \\ud800 text."}\n'
        '{"step_index":2,"type":"TOOL_CALL","source":"AGENT","created_at":"2026-12-01T10:00:02Z",'
        '"tool_calls":[{"name":"check","arguments":{"q":"?","rep":"\\ufffd","lit":"\\\\ud800","s0":"\\ud800","s1":"\\ud801","plain":"hello"}}]}\n'
    ).encode('utf-8')
    surr_vals_src.write_bytes(surr_vals_bytes)
    parsed_vals = detect_and_parse_transcript(surr_vals_bytes, fmt='antigravity')
    assert parsed_vals.turns[0].text == 'Literal \\ud800 text.'
    assert parsed_vals.turns[1].text != 'Surrogate \\ud800 text.'
    assert '[non-UTF-8 escaped:' in parsed_vals.turns[1].text
    args_vals = parsed_vals.turns[2].tool_calls[0]['args']
    assert args_vals['q'] == '?'
    assert args_vals['rep'] == '\ufffd'
    assert args_vals['lit'] == '\\ud800'
    assert args_vals['plain'] == 'hello'
    assert args_vals['s0'] == '\ud800'
    assert args_vals['s1'] == '\ud801'
    surr_store = WorkRecordStore(tmp_path / 'surr-export-records')
    surr_cid = surr_store.import_conversation(surr_vals_src, fmt='antigravity', title='Surrogate Export Check')['conversation']['conversation_id']
    surr_store.link_conversation(surr_cid, ['proj_surr_exp'])
    surr_md = surr_store.export_markdown('proj_surr_exp')
    surr_html = surr_store.export_html('proj_surr_exp')
    surr_md.encode('utf-8')
    surr_html.encode('utf-8')
    # Markdown tool JSON keeps literal "\\ud800" (double backslash in JSON) distinct from lone "\ud800" (single backslash)
    # and preserves U+FFFD verbatim alongside '?'.
    assert '"lit": "\\\\ud800"' in surr_md
    assert '"s0": "\\ud800"' in surr_md
    assert '"s1": "\\ud801"' in surr_md
    assert '"q": "?"' in surr_md
    assert '"rep": "\ufffd"' in surr_md
    assert '"plain": "hello"' in surr_md
    assert 'Literal \\ud800 text.' in surr_md
    assert '[non-UTF-8 escaped: Surrogate \\ud800 text.]' in surr_md
    # HTML tool JSON escapes quotes to &quot; and likewise renders literal, lone surrogate, and U+FFFD distinctly.
    assert '&quot;lit&quot;: &quot;\\\\ud800&quot;' in surr_html
    assert '&quot;s0&quot;: &quot;\\ud800&quot;' in surr_html
    assert '&quot;s1&quot;: &quot;\\ud801&quot;' in surr_html
    assert '&quot;q&quot;: &quot;?&quot;' in surr_html
    assert '&quot;rep&quot;: &quot;\ufffd&quot;' in surr_html
    assert '&quot;plain&quot;: &quot;hello&quot;' in surr_html
    assert 'Literal \\ud800 text.' in surr_html
    assert '[non-UTF-8 escaped: Surrogate \\ud800 text.]' in surr_html

    import re

    def _md_turn_blocks(md_text: str) -> list[str]:
        return re.findall(r'^#### Turn \d+.*?(?=^#### Turn \d+|^## |\Z)', md_text, flags=re.MULTILINE | re.DOTALL)

    def _html_turn_blocks(html_text: str) -> list[str]:
        return re.findall(r'<article class="transcript-turn\b[^>]*>.*?</article>', html_text, flags=re.DOTALL)

    surr_note = 'Lone UTF-16 surrogates escaped for UTF-8 export'

    # 1b. Codex mirror matching uses unsanitized source text so literal "[non-UTF-8 escaped: ...]"
    #     is NEVER falsely suppressed by a canonical lone-surrogate message (while identical source
    #     surrogates still match as mirrors), and both rendered turns remain distinct in exports.
    codex_mirror_marker_src = tmp_path / 'codex_surrogate_vs_marker.jsonl'
    codex_mirror_marker_bytes = (
        '{"timestamp":"2026-12-01T16:00:00Z","type":"session_meta","payload":{"id":"syn_mirror_01"}}\n'
        '{"timestamp":"2026-12-01T16:00:01Z","type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"Prompt \\ud801"}]}}\n'
        '{"timestamp":"2026-12-01T16:00:02Z","type":"event_msg","payload":{"type":"user_message","message":"[non-UTF-8 escaped: Prompt \\\\ud801]"}}\n'
        '{"timestamp":"2026-12-01T16:00:03Z","type":"response_item","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"\\ud800"}]}}\n'
        '{"timestamp":"2026-12-01T16:00:04Z","type":"event_msg","payload":{"type":"agent_message","message":"\\ud800"}}\n'
        '{"timestamp":"2026-12-01T16:00:05Z","type":"event_msg","payload":{"type":"agent_message","message":"[non-UTF-8 escaped: \\\\ud800]"}}\n'
    ).encode('utf-8')
    codex_mirror_marker_src.write_bytes(codex_mirror_marker_bytes)
    parsed_cm = detect_and_parse_transcript(codex_mirror_marker_bytes, fmt='codex')
    assert parsed_cm.user_prompt_count == 2
    assert parsed_cm.assistant_response_count == 2
    assert parsed_cm.telemetry_record_count == 2  # session_meta + exact "\ud800" mirror only
    assert [t.has_escaped_surrogates for t in parsed_cm.turns] == [True, False, True, False]
    cm_cid = surr_store.import_conversation(codex_mirror_marker_src, fmt='codex', title='Marker Vs Surrogate')['conversation']['conversation_id']
    surr_store.link_conversation(cm_cid, ['proj_cm_marker'])
    cm_md = surr_store.export_markdown('proj_cm_marker')
    cm_html = surr_store.export_html('proj_cm_marker')
    cm_expected = [
        ('response_item.message', '[non-UTF-8 escaped: Prompt \\ud801]', True),
        ('event_msg.user_message', '[non-UTF-8 escaped: Prompt \\ud801]', False),
        ('response_item.message', '[non-UTF-8 escaped: \\ud800]', True),
        ('event_msg.agent_message', '[non-UTF-8 escaped: \\ud800]', False),
    ]
    for blocks in (_md_turn_blocks(cm_md), _html_turn_blocks(cm_html)):
        assert len(blocks) == len(cm_expected)
        for block, (rec_type, body_text, expect_warn) in zip(blocks, cm_expected, strict=True):
            assert rec_type in block
            assert body_text in block
            assert (surr_note in block) is expect_warn

    # 1c. Codex compacted, function_call (raw str args), and item_completed tool turns propagate
    #     has_escaped_surrogates consistently alongside ordinary UTF-8 turns — asserted per exported turn block.
    codex_tool_surr_src = tmp_path / 'codex_tool_and_compacted_surrogates.jsonl'
    codex_tool_surr_src.write_bytes(
        (
            '{"timestamp":"2026-12-01T16:30:00Z","type":"session_meta","payload":{"id":"syn_tool_surr_01"}}\n'
            '{"timestamp":"2026-12-01T16:30:01Z","type":"compacted","payload":{"message":"Compacted \\ud800"}}\n'
            '{"timestamp":"2026-12-01T16:30:02Z","type":"response_item","payload":{"type":"function_call","name":"grep_notes","call_id":"call_surr_1","arguments":"raw \\ud800 arg"}}\n'
            '{"timestamp":"2026-12-01T16:30:03Z","type":"event_msg","payload":{"type":"item_completed","item":{"id":"cmd_surr_1","type":"CommandExecution","command":["echo","\\ud800"],"stdout":"ok","exit_code":0}}}\n'
            '{"timestamp":"2026-12-01T16:30:04Z","type":"event_msg","payload":{"type":"item_completed","item":{"id":"mcp_surr_1","type":"McpToolCall","server":"srv","tool":"lookup","arguments":"mcp \\ud800","result":"clean"}}}\n'
            '{"timestamp":"2026-12-01T16:30:05Z","type":"event_msg","payload":{"type":"item_completed","item":{"id":"ws_surr_1","type":"WebSearch","query":"query \\ud800"}}}\n'
            '{"timestamp":"2026-12-01T16:30:06Z","type":"compacted","payload":{"message":"Clean compaction"}}\n'
        ).encode('utf-8')
    )
    parsed_tool_surr = detect_and_parse_transcript(codex_tool_surr_src.read_bytes(), fmt='codex')
    assert [t.record_type for t in parsed_tool_surr.turns] == [
        'compacted',
        'response_item.function_call',
        'event_msg.item_completed.CommandExecution',
        'event_msg.item_completed.McpToolCall',
        'event_msg.item_completed.WebSearch',
        'compacted',
    ]
    assert [t.has_escaped_surrogates for t in parsed_tool_surr.turns] == [True, True, True, True, True, False]
    ts_cid = surr_store.import_conversation(codex_tool_surr_src, fmt='codex', title='Tool & Compacted Surrogates')['conversation']['conversation_id']
    surr_store.link_conversation(ts_cid, ['proj_tool_surr'])
    ts_md = surr_store.export_markdown('proj_tool_surr')
    ts_html = surr_store.export_html('proj_tool_surr')
    ts_expected = [
        ('Compacted \\ud800', True),
        ('grep_notes', True),
        ('CommandExecution', True),
        ('McpToolCall', True),
        ('WebSearch', True),
        ('Clean compaction', False),
    ]
    for blocks in (_md_turn_blocks(ts_md), _html_turn_blocks(ts_html)):
        assert len(blocks) == len(ts_expected)
        for block, (marker, expect_warn) in zip(blocks, ts_expected, strict=True):
            assert marker in block
            assert (surr_note in block) is expect_warn

    # 1d. Antigravity unknown-record full-record JSON fallback flags escaped surrogates in extra fields
    #     while leaving ordinary UTF-8 fallback turns unflagged in both parser and exports.
    ag_fallback_src = tmp_path / 'ag_unknown_fallback_surrogates.jsonl'
    ag_fallback_src.write_bytes(
        (
            '{"step_index":0,"type":"CUSTOM_EVENT","created_at":"2026-12-01T16:40:00Z","extra":"\\ud800"}\n'
            '{"step_index":1,"type":"CUSTOM_EVENT","created_at":"2026-12-01T16:40:01Z","extra":"clean utf-8"}\n'
        ).encode('utf-8')
    )
    parsed_ag_fb = detect_and_parse_transcript(ag_fallback_src.read_bytes(), fmt='antigravity')
    assert [t.has_escaped_surrogates for t in parsed_ag_fb.turns] == [True, False]
    ag_fb_cid = surr_store.import_conversation(ag_fallback_src, fmt='antigravity', title='AG Fallback Surrogates')['conversation']['conversation_id']
    surr_store.link_conversation(ag_fb_cid, ['proj_ag_fb'])
    ag_fb_expected = [('\\ud800', True), ('clean utf-8', False)]
    for blocks in (
        _md_turn_blocks(surr_store.export_markdown('proj_ag_fb')),
        _html_turn_blocks(surr_store.export_html('proj_ag_fb')),
    ):
        assert len(blocks) == 2
        for block, (marker, expect_warn) in zip(blocks, ag_fb_expected, strict=True):
            assert marker in block
            assert (surr_note in block) is expect_warn

    # 1e. Codex mirror keys preserve per-part types and boundaries: structured fallback content (including
    #     mixed lists like [{"shared": 0}, {"x": 1}] vs [{"shared": 0}, '{"x": 1}'] and media/encrypted parts,
    #     even when media/encrypted objects also carry text/content keys) never suppresses literal prompts,
    #     while plain strings <-> input_text/output_text and identical structured lists still deduplicate
    #     cleanly in linear time per adjacent text run.
    from book_library.work_record.conversations import _codex_message_mirror_key

    codex_struct_mirror_src = tmp_path / 'codex_structured_vs_literal_mirror.jsonl'
    codex_struct_mirror_src.write_bytes(
        (
            '{"timestamp":"2026-12-01T16:45:00Z","type":"session_meta","payload":{"id":"syn_struct_01"}}\n'
            '{"timestamp":"2026-12-01T16:45:01Z","type":"response_item","payload":{"type":"message","role":"user","content":{"x":"\\ud800"}}}\n'
            '{"timestamp":"2026-12-01T16:45:02Z","type":"event_msg","payload":{"type":"user_message","message":"{\\"x\\": \\"\\ud800\\"}"}}\n'
            '{"timestamp":"2026-12-01T16:45:03Z","type":"response_item","payload":{"type":"message","role":"assistant","content":{"y":"ok"}}}\n'
            '{"timestamp":"2026-12-01T16:45:04Z","type":"event_msg","payload":{"type":"agent_message","message":"{\\"y\\": \\"ok\\"}"}}\n'
            '{"timestamp":"2026-12-01T16:45:05Z","type":"event_msg","payload":{"type":"item_completed","item":{"type":"AgentMessage","content":"{\\"y\\": \\"ok\\"}"}}}\n'
            '{"timestamp":"2026-12-01T16:45:06Z","type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"Part A"},{"type":"input_text","text":"Part B"}]}}\n'
            '{"timestamp":"2026-12-01T16:45:07Z","type":"event_msg","payload":{"type":"user_message","message":"Part A\\n\\nPart B"}}\n'
            '{"timestamp":"2026-12-01T16:45:08Z","type":"event_msg","payload":{"type":"item_completed","item":{"type":"UserMessage","content":[{"type":"input_text","text":"Part A"},{"type":"input_text","text":"Part B"}]}}}\n'
            '{"timestamp":"2026-12-01T16:45:09Z","type":"response_item","payload":{"type":"message","role":"user","content":[{"shared":0},{"x":1}]}}\n'
            '{"timestamp":"2026-12-01T16:45:10Z","type":"event_msg","payload":{"type":"item_completed","item":{"type":"UserMessage","content":[{"shared":0},"{\\"x\\": 1}"]}}}\n'
            '{"timestamp":"2026-12-01T16:45:11Z","type":"response_item","payload":{"type":"message","role":"assistant","content":[{"shared":0},{"x":1}]}}\n'
            '{"timestamp":"2026-12-01T16:45:12Z","type":"event_msg","payload":{"type":"item_completed","item":{"type":"AgentMessage","content":[{"shared":0},{"x":1}]}}}\n'
            '{"timestamp":"2026-12-01T16:45:13Z","type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_image","image_url":"chart.png"}]}}\n'
            '{"timestamp":"2026-12-01T16:45:14Z","type":"event_msg","payload":{"type":"user_message","message":"[Attached media: chart.png]"}}\n'
            '{"timestamp":"2026-12-01T16:45:15Z","type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_image","image_url":"chart.png","text":"Chart"}]}}\n'
            '{"timestamp":"2026-12-01T16:45:16Z","type":"event_msg","payload":{"type":"item_completed","item":{"type":"UserMessage","content":"Chart"}}}\n'
            '{"timestamp":"2026-12-01T16:45:17Z","type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"encrypted_content","content":"Secret"}]}}\n'
            '{"timestamp":"2026-12-01T16:45:18Z","type":"event_msg","payload":{"type":"user_message","message":"Secret"}}\n'
        ).encode('utf-8')
    )
    parsed_sm = detect_and_parse_transcript(codex_struct_mirror_src.read_bytes(), fmt='codex')
    assert [t.record_type for t in parsed_sm.turns] == [
        'response_item.message',
        'event_msg.user_message',
        'response_item.message',
        'event_msg.agent_message',
        'event_msg.item_completed.AgentMessage',
        'response_item.message',
        'response_item.message',
        'event_msg.item_completed.UserMessage',
        'response_item.message',
        'response_item.message',
        'event_msg.user_message',
        'response_item.message',
        'event_msg.item_completed.UserMessage',
        'response_item.message',
        'event_msg.user_message',
    ]
    assert parsed_sm.user_prompt_count == 11
    assert parsed_sm.assistant_response_count == 4
    assert parsed_sm.telemetry_record_count == 4  # session_meta + 2 Part A/B mirrors + 1 identical structured assistant mirror
    sm_cid = surr_store.import_conversation(codex_struct_mirror_src, fmt='codex', title='Typed Mirror Keys')['conversation']['conversation_id']
    surr_store.link_conversation(sm_cid, ['proj_sm_keys'])
    sm_md_blocks = _md_turn_blocks(surr_store.export_markdown('proj_sm_keys'))
    sm_html_blocks = _html_turn_blocks(surr_store.export_html('proj_sm_keys'))
    assert len(sm_md_blocks) == 15
    assert 'response_item.message' in sm_md_blocks[6] and '```text\n{"shared": 0}\n\n{"x": 1}\n```' in sm_md_blocks[6]
    assert 'event_msg.item_completed.UserMessage' in sm_md_blocks[7] and '```text\n{"shared": 0}\n\n{"x": 1}\n```' in sm_md_blocks[7]
    assert 'event_msg.user_message' in sm_md_blocks[10] and '[Attached media: chart.png]' in sm_md_blocks[10]
    assert 'response_item.message' in sm_md_blocks[11] and '```text\nChart\n```' in sm_md_blocks[11]
    assert 'event_msg.item_completed.UserMessage' in sm_md_blocks[12] and '```text\nChart\n```' in sm_md_blocks[12]
    assert 'response_item.message' in sm_md_blocks[13] and '```text\nSecret\n```' in sm_md_blocks[13]
    assert 'event_msg.user_message' in sm_md_blocks[14] and '```text\nSecret\n```' in sm_md_blocks[14]

    assert len(sm_html_blocks) == 15
    assert 'response_item.message' in sm_html_blocks[6] and '<div class="turn-text">{&quot;shared&quot;: 0}\n\n{&quot;x&quot;: 1}</div>' in sm_html_blocks[6]
    assert 'event_msg.item_completed.UserMessage' in sm_html_blocks[7] and '<div class="turn-text">{&quot;shared&quot;: 0}\n\n{&quot;x&quot;: 1}</div>' in sm_html_blocks[7]
    assert 'event_msg.user_message' in sm_html_blocks[10] and '[Attached media: chart.png]' in sm_html_blocks[10]
    assert 'response_item.message' in sm_html_blocks[11] and '<div class="turn-text">Chart</div>' in sm_html_blocks[11]
    assert 'event_msg.item_completed.UserMessage' in sm_html_blocks[12] and '<div class="turn-text">Chart</div>' in sm_html_blocks[12]
    assert 'response_item.message' in sm_html_blocks[13] and '<div class="turn-text">Secret</div>' in sm_html_blocks[13]
    assert 'event_msg.user_message' in sm_html_blocks[14] and '<div class="turn-text">Secret</div>' in sm_html_blocks[14]

    # Linear-time run joining preserves exact \n\n coalescing across large adjacent text runs without
    # repeated str concatenation, and keeps media/encrypted boundaries distinct from plain text wrappers.
    import time

    class _TrackedStr(str):
        concat_calls = 0

        def __add__(self, other: str) -> str:
            _TrackedStr.concat_calls += 1
            return super().__add__(other)

        def __radd__(self, other: str) -> str:
            _TrackedStr.concat_calls += 1
            return str.__add__(other, self)

    many_text_parts = [{'type': 'input_text', 'text': _TrackedStr(f'p{i}')} for i in range(5000)]
    assert _codex_message_mirror_key(many_text_parts) == (('text', '\n\n'.join(f'p{i}' for i in range(5000))),)
    assert _TrackedStr.concat_calls == 0

    chunk_4k = 'a' * 4096
    large_parts = [{'type': 'input_text', 'text': chunk_4k} for _ in range(6000)]
    t_join_start = time.perf_counter()
    large_key = _codex_message_mirror_key(large_parts)
    t_join_elapsed = time.perf_counter() - t_join_start
    assert large_key is not None and len(large_key) == 1
    assert len(large_key[0][1]) == 6000 * 4096 + 5999 * 2
    assert t_join_elapsed < 5.0

    assert _codex_message_mirror_key(
        [
            {'type': 'input_text', 'text': 'lead-a'},
            'lead-b',
            {'type': 'input_image', 'image_url': 'pic.png', 'text': 'caption'},
            {'type': 'encrypted_content', 'content': 'cipher'},
            {'type': 'output_text', 'text': 'tail-a'},
            'tail-b',
        ]
    ) == (
        ('text', 'lead-a\n\nlead-b'),
        ('media', '{"image_url": "pic.png", "text": "caption", "type": "input_image"}'),
        ('encrypted', '{"content": "cipher", "type": "encrypted_content"}'),
        ('text', 'tail-a\n\ntail-b'),
    )

    # Deep extra fields (>64 levels) inside renderable media/encrypted parts return None from
    # _codex_message_mirror_key instead of aborting transcript import; messages without a key are
    # neither counted as canonical messages nor suppressed as mirrors, while shallow messages in the
    # same transcript still deduplicate and unrenderable deep fallback JSON still fails closed.
    deep_nested: dict = {'leaf': 1}
    for _ in range(70):
        deep_nested = {'nested': deep_nested}
    deep_media_part = {'type': 'input_image', 'image_url': 'chart.png', 'text': 'Deep Chart', 'extra': deep_nested}
    deep_enc_part = {'type': 'encrypted_content', 'content': 'Deep Secret', 'extra': deep_nested}
    assert _codex_message_mirror_key([deep_media_part]) is None
    assert _codex_message_mirror_key([deep_enc_part]) is None

    codex_deep_media_src = _write_jsonl(
        tmp_path / 'codex_deep_media_and_shallow_mirror.jsonl',
        [
            {'timestamp': '2026-12-01T16:46:00Z', 'type': 'session_meta', 'payload': {'id': 'syn_deep_01'}},
            {
                'timestamp': '2026-12-01T16:46:01Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'role': 'user', 'content': [deep_media_part]},
            },
            {
                'timestamp': '2026-12-01T16:46:02Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'type': 'UserMessage', 'content': [deep_media_part]}},
            },
            {
                'timestamp': '2026-12-01T16:46:03Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'role': 'user', 'content': [deep_enc_part]},
            },
            {
                'timestamp': '2026-12-01T16:46:04Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Shallow prompt'}]},
            },
            {
                'timestamp': '2026-12-01T16:46:05Z',
                'type': 'event_msg',
                'payload': {'type': 'user_message', 'message': 'Shallow prompt'},
            },
        ],
    )
    parsed_deep = detect_and_parse_transcript(codex_deep_media_src.read_bytes(), fmt='codex')
    assert [t.record_type for t in parsed_deep.turns] == [
        'response_item.message',
        'event_msg.item_completed.UserMessage',
        'response_item.message',
        'response_item.message',
    ]
    assert [t.text for t in parsed_deep.turns] == ['Deep Chart', 'Deep Chart', 'Deep Secret', 'Shallow prompt']
    assert parsed_deep.user_prompt_count == 4
    assert parsed_deep.telemetry_record_count == 2  # session_meta + deduplicated shallow user_message mirror
    deep_imp = surr_store.import_conversation(codex_deep_media_src, fmt='codex', title='Deep Media Safe')
    assert deep_imp['already_imported'] is False

    # Shared-ID completed UserMessage and AgentMessage items must NOT be suppressed by ID when either
    # side has an unkeyable deep field (both-deep, canonical-deep, or completed-deep), while ordinary
    # shallow shared-ID mirrors remain suppressed; verify counts and both Markdown & HTML exports.
    def _deep_img(caption: str) -> dict:
        return {'type': 'input_image', 'image_url': 'chart.png', 'text': caption, 'extra': deep_nested}

    codex_shared_id_deep_src = _write_jsonl(
        tmp_path / 'codex_shared_id_deep_captions.jsonl',
        [
            {'timestamp': '2026-12-01T16:46:20Z', 'type': 'session_meta', 'payload': {'id': 'syn_deep_id_01'}},
            # 1. Both-deep UserMessage with shared ID and distinct captions -> BOTH retained
            {
                'timestamp': '2026-12-01T16:46:21Z',
                'type': 'response_item',
                'payload': {'id': 'id_u_both', 'type': 'message', 'role': 'user', 'content': [_deep_img('User Both Canon')]},
            },
            {
                'timestamp': '2026-12-01T16:46:22Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'id_u_both', 'type': 'UserMessage', 'content': [_deep_img('User Both Completed')]}},
            },
            # 2. Canonical-deep + completed-shallow UserMessage with shared ID -> BOTH retained
            {
                'timestamp': '2026-12-01T16:46:23Z',
                'type': 'response_item',
                'payload': {'id': 'id_u_cdeep', 'type': 'message', 'role': 'user', 'content': [_deep_img('User CDeep Canon')]},
            },
            {
                'timestamp': '2026-12-01T16:46:24Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'id_u_cdeep', 'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': 'User CDeep Completed'}]}},
            },
            # 3. Canonical-shallow + completed-deep UserMessage with shared ID -> BOTH retained
            {
                'timestamp': '2026-12-01T16:46:25Z',
                'type': 'response_item',
                'payload': {'id': 'id_u_kdeep', 'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'User KDeep Canon'}]},
            },
            {
                'timestamp': '2026-12-01T16:46:26Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'id_u_kdeep', 'type': 'UserMessage', 'content': [_deep_img('User KDeep Completed')]}},
            },
            # 4. Both-deep AgentMessage with shared ID and distinct captions -> BOTH retained
            {
                'timestamp': '2026-12-01T16:46:27Z',
                'type': 'response_item',
                'payload': {'id': 'id_a_both', 'type': 'agent_message', 'content': [_deep_img('Agent Both Canon')]},
            },
            {
                'timestamp': '2026-12-01T16:46:28Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'id_a_both', 'type': 'AgentMessage', 'content': [_deep_img('Agent Both Completed')]}},
            },
            # 5. Canonical-deep + completed-shallow AgentMessage with shared ID -> BOTH retained
            {
                'timestamp': '2026-12-01T16:46:29Z',
                'type': 'response_item',
                'payload': {'id': 'id_a_cdeep', 'type': 'message', 'role': 'assistant', 'content': [_deep_img('Agent CDeep Canon')]},
            },
            {
                'timestamp': '2026-12-01T16:46:30Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'id_a_cdeep', 'type': 'AgentMessage', 'content': [{'type': 'output_text', 'text': 'Agent CDeep Completed'}]}},
            },
            # 6. Canonical-shallow + completed-deep AgentMessage with shared ID -> BOTH retained
            {
                'timestamp': '2026-12-01T16:46:31Z',
                'type': 'response_item',
                'payload': {'id': 'id_a_kdeep', 'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Agent KDeep Canon'}]},
            },
            {
                'timestamp': '2026-12-01T16:46:32Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'id_a_kdeep', 'type': 'AgentMessage', 'content': [_deep_img('Agent KDeep Completed')]}},
            },
            # 7. Ordinary shallow shared-ID mirrors -> SUPPRESSED by ID
            {
                'timestamp': '2026-12-01T16:46:33Z',
                'type': 'response_item',
                'payload': {'id': 'id_u_shallow', 'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Shallow Shared User'}]},
            },
            {
                'timestamp': '2026-12-01T16:46:34Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'id_u_shallow', 'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': 'Shallow Shared User Mirror'}]}},
            },
            {
                'timestamp': '2026-12-01T16:46:35Z',
                'type': 'response_item',
                'payload': {'id': 'id_a_shallow', 'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Shallow Shared Agent'}]},
            },
            {
                'timestamp': '2026-12-01T16:46:36Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'id_a_shallow', 'type': 'AgentMessage', 'content': [{'type': 'output_text', 'text': 'Shallow Shared Agent Mirror'}]}},
            },
        ],
    )
    parsed_shared_id = detect_and_parse_transcript(codex_shared_id_deep_src.read_bytes(), fmt='codex')
    expected_shared_captions = [
        'User Both Canon',
        'User Both Completed',
        'User CDeep Canon',
        'User CDeep Completed',
        'User KDeep Canon',
        'User KDeep Completed',
        'Agent Both Canon',
        'Agent Both Completed',
        'Agent CDeep Canon',
        'Agent CDeep Completed',
        'Agent KDeep Canon',
        'Agent KDeep Completed',
        'Shallow Shared User',
        'Shallow Shared Agent',
    ]
    assert [t.text for t in parsed_shared_id.turns] == expected_shared_captions
    assert parsed_shared_id.user_prompt_count == 7
    assert parsed_shared_id.assistant_response_count == 7
    assert parsed_shared_id.telemetry_record_count == 3  # session_meta + 2 shallow shared-ID mirrors
    shared_id_cid = surr_store.import_conversation(
        codex_shared_id_deep_src, fmt='codex', title='Shared ID Deep Captions'
    )['conversation']['conversation_id']
    surr_store.link_conversation(shared_id_cid, ['proj_shared_id_deep'])
    shared_md = surr_store.export_markdown('proj_shared_id_deep')
    shared_html = surr_store.export_html('proj_shared_id_deep')
    for exported_blocks, full_doc in (
        (_md_turn_blocks(shared_md), shared_md),
        (_html_turn_blocks(shared_html), shared_html),
    ):
        assert len(exported_blocks) == len(expected_shared_captions)
        for block, caption in zip(exported_blocks, expected_shared_captions, strict=True):
            assert caption in block
        assert 'Shallow Shared User Mirror' not in full_doc
        assert 'Shallow Shared Agent Mirror' not in full_doc

    # Depth-limited completion with a same-type canonical counterpart (UserMessage & AgentMessage) emits
    # a clearly labeled system notice at the completion's source line in BOTH Markdown and HTML exports
    # (NOT silent telemetry, safely escaping HTML/Markdown/surrogate IDs) while keeping canonical turns
    # readable; standalone deep completions and type-mismatched ID collisions (e.g. function_call or
    # assistant message sharing an ID with UserMessage) still fail closed / never drop user turns.
    codex_deep_completion_with_canon = _write_jsonl(
        tmp_path / 'codex_deep_completion_with_canon.jsonl',
        [
            {'timestamp': '2026-12-01T16:46:40Z', 'type': 'session_meta', 'payload': {'id': 'syn_deep_comp_01'}},
            {
                'timestamp': '2026-12-01T16:46:41Z',
                'type': 'response_item',
                'payload': {'id': 'id_u_<script>_omit', 'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Canonical User Safe'}]},
            },
            {
                'timestamp': '2026-12-01T16:46:42Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'id_u_<script>_omit', 'type': 'UserMessage', 'content': [deep_nested]}},
            },
            {
                'timestamp': '2026-12-01T16:46:43Z',
                'type': 'response_item',
                'payload': {'id': 'id_a_deep_omit', 'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Canonical Agent Safe'}]},
            },
            {
                'timestamp': '2026-12-01T16:46:44Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'id_a_deep_omit', 'type': 'AgentMessage', 'content': [deep_nested]}},
            },
            # Shallow UserMessage sharing an ID with a function_call MUST be retained as a user turn (NOT dropped!).
            {
                'timestamp': '2026-12-01T16:46:44Z',
                'type': 'response_item',
                'payload': {'id': 'shared_fc_id', 'type': 'function_call', 'call_id': 'call_fc_shared', 'name': 'lookup', 'arguments': '{}'},
            },
            {
                'timestamp': '2026-12-01T16:46:44Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'shared_fc_id', 'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': 'Shallow User Sharing FC ID'}]}},
            },
        ],
    )
    parsed_dc = detect_and_parse_transcript(codex_deep_completion_with_canon.read_bytes(), fmt='codex')
    assert [t.record_type for t in parsed_dc.turns] == [
        'response_item.message',
        'event_msg.item_completed.UserMessage.depth_limited',
        'response_item.message',
        'event_msg.item_completed.AgentMessage.depth_limited',
        'response_item.function_call',
        'event_msg.item_completed.UserMessage',
    ]
    assert [t.line_number for t in parsed_dc.turns] == [2, 3, 4, 5, 6, 7]
    assert parsed_dc.user_prompt_count == 2  # Canonical User Safe + Shallow User Sharing FC ID
    assert parsed_dc.assistant_response_count == 1
    assert parsed_dc.tool_event_count == 1
    assert parsed_dc.system_event_count == 2  # 2 labeled depth-limited notices
    assert parsed_dc.telemetry_record_count == 1  # session_meta ONLY (depth-limited omissions NOT counted as telemetry!)
    dc_cid = surr_store.import_conversation(
        codex_deep_completion_with_canon, fmt='codex', title='Depth Limited Completion Safe'
    )['conversation']['conversation_id']
    surr_store.link_conversation(dc_cid, ['proj_deep_comp_safe'])
    dc_md = surr_store.export_markdown('proj_deep_comp_safe')
    dc_html = surr_store.export_html('proj_deep_comp_safe')
    assert '<script>' not in dc_html
    for blocks in (_md_turn_blocks(dc_md), _html_turn_blocks(dc_html)):
        assert len(blocks) == 6
        assert 'Canonical User Safe' in blocks[0]
        assert 'Depth-limited UserMessage omitted' in blocks[1]
        assert 'Line 3' in blocks[1] and 'source line 3' in blocks[1]
        assert 'does not establish that both records contain identical content' in blocks[1]
        assert 'Canonical Agent Safe' in blocks[2]
        assert 'Depth-limited AgentMessage omitted' in blocks[3]
        assert 'Line 5' in blocks[3] and 'source line 5' in blocks[3]
        assert 'id_a_deep_omit' in blocks[3]
        assert 'Shallow User Sharing FC ID' in blocks[5]

    for standalone_type in ('UserMessage', 'AgentMessage'):
        standalone_deep_comp = _write_jsonl(
            tmp_path / f'codex_standalone_deep_{standalone_type}.jsonl',
            [
                {'timestamp': '2026-12-01T16:46:45Z', 'type': 'session_meta', 'payload': {'id': f'syn_sd_{standalone_type}'}},
                {
                    'timestamp': '2026-12-01T16:46:46Z',
                    'type': 'event_msg',
                    'payload': {'type': 'item_completed', 'item': {'id': 'orphan_id', 'type': standalone_type, 'content': [deep_nested]}},
                },
            ],
        )
        with pytest.raises(ValueError, match='maximum supported JSON nesting depth'):
            detect_and_parse_transcript(standalone_deep_comp.read_bytes(), fmt='codex')

    # Type-mismatched canonical IDs (function_call or assistant message sharing an ID with a deep
    # UserMessage completion) must NOT suppress or omit the deep UserMessage — it MUST raise ValueError!
    for mismatch_name, canon_payload in (
        ('fc', {'id': 'cross_id', 'type': 'function_call', 'call_id': 'c1', 'name': 'grep', 'arguments': '{}'}),
        ('asst', {'id': 'cross_id', 'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Reply'}]}),
    ):
        mismatched_deep_src = _write_jsonl(
            tmp_path / f'codex_mismatched_deep_{mismatch_name}.jsonl',
            [
                {'timestamp': '2026-12-01T16:46:47Z', 'type': 'session_meta', 'payload': {'id': f'syn_mm_{mismatch_name}'}},
                {'timestamp': '2026-12-01T16:46:48Z', 'type': 'response_item', 'payload': canon_payload},
                {
                    'timestamp': '2026-12-01T16:46:49Z',
                    'type': 'event_msg',
                    'payload': {'type': 'item_completed', 'item': {'id': 'cross_id', 'type': 'UserMessage', 'content': [deep_nested]}},
                },
            ],
        )
        with pytest.raises(ValueError, match='maximum supported JSON nesting depth'):
            detect_and_parse_transcript(mismatched_deep_src.read_bytes(), fmt='codex')

    # Unkeyable shared-ID pair (canonical A with deep media captioned 'Draft', shallow completion A
    # captioned 'Final') must NOT consult the session-wide text counter and lose A's completion to an
    # unrelated canonical message B with identical text 'Final' (while B's duplicate still deduplicates).
    codex_unkeyable_cross_match_src = _write_jsonl(
        tmp_path / 'codex_unkeyable_cross_match.jsonl',
        [
            {'timestamp': '2026-12-01T16:46:50Z', 'type': 'session_meta', 'payload': {'id': 'syn_cross_01'}},
            # UserMessage pair A (deep) + B (shallow) + completions A & B
            {
                'timestamp': '2026-12-01T16:46:51Z',
                'type': 'response_item',
                'payload': {'id': 'u_a', 'type': 'message', 'role': 'user', 'content': [_deep_img('User Draft')]},
            },
            {
                'timestamp': '2026-12-01T16:46:52Z',
                'type': 'response_item',
                'payload': {'id': 'u_b', 'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'User Final'}]},
            },
            {
                'timestamp': '2026-12-01T16:46:53Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'u_a', 'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': 'User Final'}]}},
            },
            {
                'timestamp': '2026-12-01T16:46:54Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'u_b', 'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': 'User Final'}]}},
            },
            # AgentMessage pair A (deep) + B (shallow, no ID on completion B to also prove text counter stays intact)
            {
                'timestamp': '2026-12-01T16:46:55Z',
                'type': 'response_item',
                'payload': {'id': 'a_a', 'type': 'message', 'role': 'assistant', 'content': [_deep_img('Agent Draft')]},
            },
            {
                'timestamp': '2026-12-01T16:46:56Z',
                'type': 'response_item',
                'payload': {'id': 'a_b', 'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Agent Final'}]},
            },
            {
                'timestamp': '2026-12-01T16:46:57Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'a_a', 'type': 'AgentMessage', 'content': [{'type': 'output_text', 'text': 'Agent Final'}]}},
            },
            {
                'timestamp': '2026-12-01T16:46:58Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'type': 'AgentMessage', 'content': [{'type': 'output_text', 'text': 'Agent Final'}]}},
            },
        ],
    )
    parsed_cm = detect_and_parse_transcript(codex_unkeyable_cross_match_src.read_bytes(), fmt='codex')
    expected_cm = [
        ('response_item.message', 'User Draft'),
        ('response_item.message', 'User Final'),
        ('event_msg.item_completed.UserMessage', 'User Final'),
        ('response_item.message', 'Agent Draft'),
        ('response_item.message', 'Agent Final'),
        ('event_msg.item_completed.AgentMessage', 'Agent Final'),
    ]
    assert [(t.record_type, t.text) for t in parsed_cm.turns] == expected_cm
    assert parsed_cm.user_prompt_count == 3
    assert parsed_cm.assistant_response_count == 3
    assert parsed_cm.telemetry_record_count == 3  # session_meta + B's UserMessage & AgentMessage duplicates
    cm_cid = surr_store.import_conversation(
        codex_unkeyable_cross_match_src, fmt='codex', title='Unkeyable Cross Match Safe'
    )['conversation']['conversation_id']
    surr_store.link_conversation(cm_cid, ['proj_cross_match_safe'])
    for blocks in (
        _md_turn_blocks(surr_store.export_markdown('proj_cross_match_safe')),
        _html_turn_blocks(surr_store.export_html('proj_cross_match_safe')),
    ):
        assert len(blocks) == len(expected_cm)
        for block, (rec_type, body) in zip(blocks, expected_cm, strict=True):
            assert rec_type in block and body in block

    # Explicit 4-case completion mirror contract for BOTH UserMessage and AgentMessage:
    # (a) Cross-kind ID collisions (function_call / opposite role) never suppress or consume
    #     unrelated text mirrors; (b) unmatched item_id never steals an ID-ful canonical message,
    #     while still deduplicating against an ID-less canonical message; (c) ID-less completion
    #     ordering never double-matches a canonical message that already has its own ID completion.
    codex_mirror_contract_src = _write_jsonl(
        tmp_path / 'codex_mirror_contract.jsonl',
        [
            {'timestamp': '2026-12-01T16:47:00Z', 'type': 'session_meta', 'payload': {'id': 'syn_contract_01'}},
            # Cross-kind canonical items (including call_id-only function_call and web_search_call)
            # + ID-less canonical messages with matching text
            {
                'timestamp': '2026-12-01T16:47:01Z',
                'type': 'response_item',
                'payload': {'id': 'fc_coll', 'type': 'function_call', 'call_id': 'call_fc_coll', 'name': 'ls', 'arguments': '{}'},
            },
            {
                'timestamp': '2026-12-01T16:47:01Z',
                'type': 'response_item',
                'payload': {'type': 'function_call', 'call_id': 'call_only_42', 'name': 'pytest', 'arguments': '{}'},
            },
            {
                'timestamp': '2026-12-01T16:47:01Z',
                'type': 'response_item',
                'payload': {'type': 'web_search_call', 'query': 'tide chart'},
            },
            {
                'timestamp': '2026-12-01T16:47:02Z',
                'type': 'response_item',
                'payload': {'id': 'opp_asst_id', 'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Shared Assistant Text'}]},
            },
            {
                'timestamp': '2026-12-01T16:47:03Z',
                'type': 'response_item',
                'payload': {'id': 'opp_user_id', 'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Shared User Text'}]},
            },
            {
                'timestamp': '2026-12-01T16:47:04Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Shared User Text'}]},
            },
            {
                'timestamp': '2026-12-01T16:47:05Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Shared Assistant Text'}]},
            },
            # Completions sharing IDs with different canonical kinds (including call_id-only function_call)
            # MUST be retained (never consume text/query mirrors!)
            {
                'timestamp': '2026-12-01T16:47:06Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'fc_coll', 'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': 'Shared User Text'}]}},
            },
            {
                'timestamp': '2026-12-01T16:47:06Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'call_only_42', 'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': 'Shared User Text'}]}},
            },
            {
                'timestamp': '2026-12-01T16:47:07Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'opp_asst_id', 'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': 'Shared User Text'}]}},
            },
            {
                'timestamp': '2026-12-01T16:47:08Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'fc_coll', 'type': 'AgentMessage', 'content': [{'type': 'output_text', 'text': 'Shared Assistant Text'}]}},
            },
            {
                'timestamp': '2026-12-01T16:47:08Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'call_only_42', 'type': 'AgentMessage', 'content': [{'type': 'output_text', 'text': 'Shared Assistant Text'}]}},
            },
            {
                'timestamp': '2026-12-01T16:47:09Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'opp_user_id', 'type': 'AgentMessage', 'content': [{'type': 'output_text', 'text': 'Shared Assistant Text'}]}},
            },
            {
                'timestamp': '2026-12-01T16:47:09Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'opp_user_id', 'type': 'WebSearch', 'query': 'tide chart'}},
            },
            # Unmatched IDs mirroring the ID-less canonical messages & web search STILL deduplicate cleanly!
            {
                'timestamp': '2026-12-01T16:47:10Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'codex_turn_u1', 'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': 'Shared User Text'}]}},
            },
            {
                'timestamp': '2026-12-01T16:47:11Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'codex_turn_a1', 'type': 'AgentMessage', 'content': [{'type': 'output_text', 'text': 'Shared Assistant Text'}]}},
            },
            {
                'timestamp': '2026-12-01T16:47:11Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'ws_mirror_1', 'type': 'WebSearch', 'query': 'tide chart'}},
            },
            # Unmatched item_id alongside ID-ful canonical message MUST be retained (never steal canon_id!)
            {
                'timestamp': '2026-12-01T16:47:12Z',
                'type': 'response_item',
                'payload': {'id': 'canon_u_only', 'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Distinct ID User'}]},
            },
            {
                'timestamp': '2026-12-01T16:47:13Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'orphan_u_id', 'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': 'Distinct ID User'}]}},
            },
            {
                'timestamp': '2026-12-01T16:47:14Z',
                'type': 'response_item',
                'payload': {'id': 'canon_a_only', 'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Distinct ID Agent'}]},
            },
            {
                'timestamp': '2026-12-01T16:47:15Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'orphan_a_id', 'type': 'AgentMessage', 'content': [{'type': 'output_text', 'text': 'Distinct ID Agent'}]}},
            },
            # Order-independence: ID-less completion BEFORE same-kind ID completion cannot steal paired_u/paired_a
            {
                'timestamp': '2026-12-01T16:47:16Z',
                'type': 'response_item',
                'payload': {'id': 'paired_u', 'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Order Safe User'}]},
            },
            {
                'timestamp': '2026-12-01T16:47:17Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': 'Order Safe User'}]}},
            },
            {
                'timestamp': '2026-12-01T16:47:18Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'paired_u', 'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': 'Order Safe User'}]}},
            },
            {
                'timestamp': '2026-12-01T16:47:19Z',
                'type': 'response_item',
                'payload': {'id': 'paired_a', 'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Order Safe Agent'}]},
            },
            {
                'timestamp': '2026-12-01T16:47:20Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'type': 'AgentMessage', 'content': [{'type': 'output_text', 'text': 'Order Safe Agent'}]}},
            },
            {
                'timestamp': '2026-12-01T16:47:21Z',
                'type': 'event_msg',
                'payload': {'type': 'item_completed', 'item': {'id': 'paired_a', 'type': 'AgentMessage', 'content': [{'type': 'output_text', 'text': 'Order Safe Agent'}]}},
            },
        ],
    )
    parsed_mc = detect_and_parse_transcript(codex_mirror_contract_src.read_bytes(), fmt='codex')
    expected_mc = [
        ('response_item.function_call', ''),
        ('response_item.function_call', ''),
        ('response_item.web_search_call', 'tide chart'),
        ('response_item.message', 'Shared Assistant Text'),
        ('response_item.message', 'Shared User Text'),
        ('response_item.message', 'Shared User Text'),
        ('response_item.message', 'Shared Assistant Text'),
        ('event_msg.item_completed.UserMessage', 'Shared User Text'),
        ('event_msg.item_completed.UserMessage', 'Shared User Text'),
        ('event_msg.item_completed.UserMessage', 'Shared User Text'),
        ('event_msg.item_completed.AgentMessage', 'Shared Assistant Text'),
        ('event_msg.item_completed.AgentMessage', 'Shared Assistant Text'),
        ('event_msg.item_completed.AgentMessage', 'Shared Assistant Text'),
        ('event_msg.item_completed.WebSearch', 'tide chart'),
        ('response_item.message', 'Distinct ID User'),
        ('event_msg.item_completed.UserMessage', 'Distinct ID User'),
        ('response_item.message', 'Distinct ID Agent'),
        ('event_msg.item_completed.AgentMessage', 'Distinct ID Agent'),
        ('response_item.message', 'Order Safe User'),
        ('event_msg.item_completed.UserMessage', 'Order Safe User'),
        ('response_item.message', 'Order Safe Agent'),
        ('event_msg.item_completed.AgentMessage', 'Order Safe Agent'),
    ]
    assert [(t.record_type, t.text) for t in parsed_mc.turns] == [
        (rt, body if rt not in ('response_item.web_search_call', 'event_msg.item_completed.WebSearch') else t.text)
        for t, (rt, body) in zip(parsed_mc.turns, expected_mc, strict=True)
    ]
    assert parsed_mc.user_prompt_count == 9
    assert parsed_mc.assistant_response_count == 9
    assert parsed_mc.tool_event_count == 4
    assert parsed_mc.telemetry_record_count == 6  # session_meta + codex_turn_u1/a1 + ws_mirror_1 + paired_u/a
    mc_cid = surr_store.import_conversation(
        codex_mirror_contract_src, fmt='codex', title='Explicit Mirror Contract'
    )['conversation']['conversation_id']
    surr_store.link_conversation(mc_cid, ['proj_mirror_contract'])
    for blocks in (
        _md_turn_blocks(surr_store.export_markdown('proj_mirror_contract')),
        _html_turn_blocks(surr_store.export_html('proj_mirror_contract')),
    ):
        assert len(blocks) == len(expected_mc)
        for block, (rec_type, body) in zip(blocks, expected_mc, strict=True):
            assert rec_type in block
            if body:
                assert body in block

    codex_unrenderable_deep_src = _write_jsonl(
        tmp_path / 'codex_unrenderable_deep_json.jsonl',
        [
            {'timestamp': '2026-12-01T16:46:10Z', 'type': 'session_meta', 'payload': {'id': 'syn_deep_02'}},
            {
                'timestamp': '2026-12-01T16:46:11Z',
                'type': 'response_item',
                'payload': {'type': 'message', 'role': 'user', 'content': [deep_nested]},
            },
        ],
    )
    with pytest.raises(ValueError, match='maximum supported JSON nesting depth'):
        detect_and_parse_transcript(codex_unrenderable_deep_src.read_bytes(), fmt='codex')

    # 2. Completed Codex Plan is NEVER suppressed merely because an assistant message shares identical text
    #    (while confirmed AgentMessage mirrors stay suppressed), summary labels include suppressed mirrors
    #    (not solely "runtime telemetry"), and Markdown preserves trailing whitespace in source_path everywhere.
    shared_plan_text = '1. Compare tide charts.\n2. Cross-check equinox notes.'
    codex_plan_src = _write_jsonl(
        tmp_path / 'codex_plan_and_uncertain.jsonl ',
        [
            {'timestamp': '2026-12-01T17:00:00Z', 'type': 'session_meta', 'payload': {'id': 'syn_plan_01'}},
            {'timestamp': '2026-12-01T17:00:01Z', 'type': 'turn_context', 'payload': {'model': 'gpt-plan'}},
            {
                'timestamp': '2026-12-01T17:00:02Z',
                'type': 'response_item',
                'payload': {
                    'type': 'message',
                    'role': 'user',
                    'content': [{'type': 'input_text', 'text': '<environment_context> Is this wrapper literal?'}],
                },
            },
            {
                'timestamp': '2026-12-01T17:00:03Z',
                'type': 'response_item',
                'payload': {
                    'type': 'message',
                    'role': 'user',
                    'content': [{'type': 'input_text', 'text': 'Draft the two-step maritime plan.'}],
                },
            },
            {
                'timestamp': '2026-12-01T17:00:04Z',
                'type': 'response_item',
                'payload': {
                    'id': 'msg_1',
                    'type': 'message',
                    'role': 'assistant',
                    'content': [{'type': 'output_text', 'text': shared_plan_text}],
                },
            },
            {
                'timestamp': '2026-12-01T17:00:05Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'item_completed',
                    'item': {'id': 'plan_1', 'type': 'Plan', 'text': shared_plan_text},
                },
            },
            {
                'timestamp': '2026-12-01T17:00:06Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'item_completed',
                    'item': {'type': 'AgentMessage', 'content': [{'type': 'output_text', 'text': shared_plan_text}]},
                },
            },
            {
                'timestamp': '2026-12-01T17:00:07Z',
                'type': 'event_msg',
                'payload': {
                    'type': 'item_completed',
                    'item': {'id': 'reason_tel', 'type': 'Reasoning', 'summary': 'ignored telemetry'},
                },
            },
        ],
    )
    pstore = WorkRecordStore(tmp_path / 'plan-records')
    pimp = pstore.import_conversation(codex_plan_src, fmt='codex', title='Plan & Summary Honesty')
    assert pimp['conversation']['assistant_response_count'] == 2  # canonical assistant msg + completed Plan
    # session_meta + turn_context + suppressed AgentMessage mirror + Reasoning telemetry
    assert pimp['conversation']['telemetry_record_count'] == 4
    pstore.link_conversation(pimp['conversation']['conversation_id'], ['proj_plan'])
    plan_md = pstore.export_markdown('proj_plan')
    plan_html = pstore.export_html('proj_plan')
    for doc in (plan_md, plan_html):
        assert 'Compare tide charts.' in doc
        assert 'Cross-check equinox notes.' in doc
        assert 'Assistant response (gpt-plan)' in doc
        assert 'Assistant plan (gpt-plan)' in doc
        assert '1 author prompts, 1 uncertain-origin user-role messages' in doc
        assert '2 author prompts' not in doc
        assert '4 runtime metadata/telemetry or deduplicated mirror records preserved in archived copy' in doc
        assert 'runtime telemetry records preserved in archived copy' not in doc
    # Exact trailing space in source_path preserved across Section 2, Section 3, and Section 4 of Markdown and HTML.
    expected_md_path = f'- **Original source path:** `{str(codex_plan_src)}`'
    assert plan_md.count(expected_md_path) == 3
    assert plan_html.count(f'<code>{str(codex_plan_src)}</code>') == 3

    # 3. Parent-directory setup durability & retry vs routine-append independence:
    #    - Failed store setup (mkdir sandbox/records before .dir-ready) leaves directories visible;
    #      retry re-syncs base_dir.parent, base_dir, and conv_root before writing .dir-ready.
    #    - Multi-level newly created library root (sandbox/new-library/.library/work-records) re-syncs
    #      every ancestor on retry for both new-publication and incomplete-setup deduplicated retries,
    #      and propagates EACCES/EPERM/EROFS ancestor sync errors on both paths.
    #    - Failed new-record parent sync after mkdir(proj_new_sync) re-syncs base_dir on retry and persists the link.
    #    - Once setup is complete (.dir-ready present), routine append(), recover(), unlink_conversation(),
    #      and import_conversation() stay independent of unrelated ancestor sync failures (EIO).
    ag_src = _synthetic_antigravity_transcript(tmp_path / 'r2_ag.jsonl')
    cx_src = _synthetic_codex_session(tmp_path / 'r2_cx.jsonl')
    sandbox_dir = tmp_path / 'parent-sync-sandbox'
    sandbox_dir.mkdir()
    parent_sync_store = WorkRecordStore(sandbox_dir / 'records')
    real_fsync_dir = store_mod._fsync_dir
    sandbox_sync_failed = False
    retry_synced_dirs: list[Path] = []

    def fail_first_sandbox_sync(path: Path):
        nonlocal sandbox_sync_failed
        if path == sandbox_dir and not sandbox_sync_failed and parent_sync_store.base_dir.exists():
            sandbox_sync_failed = True
            raise OSError(errno.EIO, 'Simulated base_dir.parent fsync failure after mkdir')
        retry_synced_dirs.append(path)
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_first_sandbox_sync)
    with pytest.raises(OSError, match='Simulated base_dir.parent fsync failure'):
        parent_sync_store.import_conversation(ag_src, title='Parent Sync Retry')
    assert sandbox_sync_failed is True
    assert parent_sync_store.base_dir.exists()
    assert not (parent_sync_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
    retry_synced_dirs.clear()
    parent_res = parent_sync_store.import_conversation(ag_src, title='Parent Sync Retry')
    assert parent_res['already_imported'] is False
    assert (parent_sync_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
    assert sandbox_dir in retry_synced_dirs
    assert parent_sync_store.base_dir in retry_synced_dirs
    assert (parent_sync_store.base_dir / CONVERSATIONS_DIRNAME) in retry_synced_dirs

    # Multi-level newly created library root: sandbox/new-library/.library/work-records.
    # If syncing sandbox (parent of newly created new-library) fails during setup, BOTH new-publication
    # retry and incomplete-setup deduplicated retry re-sync every ancestor including new-library and sandbox!
    deep_sandbox = tmp_path / 'deep-ancestor-sandbox'
    deep_sandbox.mkdir()
    deep_lib_root = deep_sandbox / 'new-library'
    deep_dotlib = deep_lib_root / '.library'
    deep_store = WorkRecordStore(deep_dotlib / 'work-records')
    deep_first_failed = False

    def fail_deep_sandbox_mkdir_sync(path: Path):
        nonlocal deep_first_failed
        if path == deep_sandbox and not deep_first_failed and deep_lib_root.exists():
            deep_first_failed = True
            raise OSError(errno.EIO, 'Simulated deep ancestor sandbox fsync failure')
        retry_synced_dirs.append(path)
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_deep_sandbox_mkdir_sync)
    with pytest.raises(OSError, match='Simulated deep ancestor sandbox fsync failure'):
        deep_store.import_conversation(ag_src, title='Deep Ancestor Retry')
    assert deep_first_failed is True
    assert not deep_lib_root.exists()
    assert not (deep_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
    retry_synced_dirs.clear()
    deep_res = deep_store.import_conversation(ag_src, title='Deep Ancestor Retry')
    assert deep_res['already_imported'] is False
    for ancestor in (
        deep_store.base_dir / CONVERSATIONS_DIRNAME,
        deep_store.base_dir,
        deep_dotlib,
        deep_lib_root,
        deep_sandbox,
    ):
        assert ancestor in retry_synced_dirs, ancestor

    # Deduplicated retry when store setup marker is missing (incomplete prior setup) also re-syncs all ancestors!
    deep_store.import_conversation(cx_src, title='Deep Ancestor Dedup Seed')
    (deep_store.base_dir / store_mod.DIR_READY_FILENAME).unlink()
    retry_synced_dirs.clear()
    monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (retry_synced_dirs.append(p), real_fsync_dir(p))[1])
    deep_dedup_res = deep_store.import_conversation(cx_src, title='Deep Ancestor Dedup Retry')
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
    assert deep_dedup_res['already_imported'] is True
    assert (deep_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
    for ancestor in (
        deep_store.base_dir / CONVERSATIONS_DIRNAME,
        deep_store.base_dir,
        deep_dotlib,
        deep_lib_root,
        deep_sandbox,
    ):
        assert ancestor in retry_synced_dirs, ancestor

    # Ancestor sync errors (EACCES, EPERM, EROFS) above base_dir.parent MUST propagate during
    # setup on BOTH new publication AND incomplete-setup deduplicated retries.
    for idx_err, err_code in enumerate((errno.EACCES, errno.EPERM, errno.EROFS)):
        err_sandbox = tmp_path / f'err-ancestor-sandbox-{idx_err}'
        err_sandbox.mkdir()
        err_store = WorkRecordStore(err_sandbox / 'new-library' / '.library' / 'work-records')
        new_pub_src = _write_jsonl(
            tmp_path / f'ancestor_err_pub_{idx_err}.jsonl',
            [
                {
                    'step_index': 0,
                    'type': 'USER_INPUT',
                    'source': 'USER_EXPLICIT',
                    'created_at': '2026-12-01T16:50:00Z',
                    'content': f'Ancestor sync error probe {idx_err}.',
                },
            ],
        )

        def fail_setup_ancestor(path: Path, _code: int = err_code, _target: Path = err_sandbox):
            if path == _target:
                raise OSError(_code, f'Simulated setup ancestor sync failure {_code}')
            return real_fsync_dir(path)

        monkeypatch.setattr(store_mod, '_fsync_dir', fail_setup_ancestor)
        with pytest.raises(OSError) as new_pub_exc:
            err_store.import_conversation(new_pub_src, title=f'New Pub Err {idx_err}')
        assert new_pub_exc.value.errno == err_code
        assert not (err_sandbox / 'new-library').exists()
        assert not (err_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)

        # Complete setup (clears .dir-setup-pending), then simulate an interrupted setup with the
        # archive already on disk (.dir-ready absent and .dir-setup-pending pointing at err_sandbox)
        # and verify deduplicated retry propagates the exact ancestor error (EACCES/EPERM/EROFS).
        err_store.import_conversation(cx_src, title=f'Dedup Err Seed {idx_err}')
        assert not (err_store.base_dir / store_mod.DIR_SETUP_PENDING_FILENAME).exists()
        (err_store.base_dir / store_mod.DIR_READY_FILENAME).unlink()
        store_mod._write_setup_pending(err_store.base_dir, err_sandbox)
        monkeypatch.setattr(store_mod, '_fsync_dir', fail_setup_ancestor)
        with pytest.raises(OSError) as dedup_err_exc:
            err_store.import_conversation(cx_src, title=f'Dedup Err Retry {idx_err}')
        assert dedup_err_exc.value.errno == err_code
        assert not (err_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)

    # Failed parent sync after creating a new record directory (mkdir base_dir/proj_new_sync)
    # leaves proj_new_sync visible without .dir-ready; retry MUST re-sync base_dir and persist the link!
    rec_parent_store = WorkRecordStore(tmp_path / 'rec-parent-retry-records')
    rec_parent_cid = rec_parent_store.import_conversation(ag_src, title='Record Parent Retry')['conversation']['conversation_id']
    rec_parent_failed = False
    rec_parent_retry_syncs: list[Path] = []
    rec_target_dir = rec_parent_store.base_dir / 'proj_new_sync'

    def fail_first_rec_parent_sync(path: Path):
        nonlocal rec_parent_failed
        if path == rec_parent_store.base_dir and not rec_parent_failed and rec_target_dir.exists():
            rec_parent_failed = True
            raise OSError(errno.EIO, 'Simulated new record parent fsync failure')
        rec_parent_retry_syncs.append(path)
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_first_rec_parent_sync)
    with pytest.raises(OSError, match='Simulated new record parent fsync failure'):
        rec_parent_store.link_conversation(rec_parent_cid, ['proj_new_sync'])
    assert rec_parent_failed is True
    assert rec_target_dir.exists()
    assert not (rec_target_dir / store_mod.DIR_READY_FILENAME).exists()
    rec_parent_retry_syncs.clear()
    rec_retry_res = rec_parent_store.link_conversation(rec_parent_cid, ['proj_new_sync'])
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
    assert rec_retry_res['linked_record_ids'] == ['proj_new_sync']
    assert rec_parent_store.base_dir in rec_parent_retry_syncs
    assert (rec_target_dir / store_mod.DIR_READY_FILENAME).exists()
    persisted_proj = rec_parent_store.inspect('proj_new_sync')
    assert persisted_proj['verification']['valid'] is True
    assert [c['conversation_id'] for c in persisted_proj['linked_conversations']] == [rec_parent_cid]

    # Once setup is complete (.dir-ready valid on base_dir and proj_new_sync), routine append(),
    # pending recovery (with an actual pending.json left after a log write), unlink_conversation(),
    # and import_conversation() do NOT depend on unchanged base_dir or higher ancestor syncs!
    def fail_unrelated_ancestors(path: Path):
        if path == rec_parent_store.base_dir or path in rec_parent_store.base_dir.parents:
            raise OSError(errno.EIO, 'Simulated unrelated ancestor sync failure')
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_unrelated_ancestors)
    routine_entry = rec_parent_store.append(
        'proj_new_sync',
        actor=Actor.user(),
        entry_type='author_note',
        summary='Routine append stays independent of unchanged ancestors.',
    )
    assert routine_entry.seq == 2

    # Inject a post-log head-write failure so a real recoverable pending.json stays on disk,
    # then verify recover() commits that pending entry and removes pending.json while ancestors fail.
    real_atomic_write_json = store_mod._atomic_write_json
    head_write_failed = False

    def fail_head_write_once(path: Path, payload, *, on_replaced=None):
        nonlocal head_write_failed
        if path == rec_target_dir / store_mod.HEAD_FILENAME and not head_write_failed:
            head_write_failed = True
            raise OSError(errno.EIO, 'Simulated post-log head write failure')
        return real_atomic_write_json(path, payload, on_replaced=on_replaced)

    monkeypatch.setattr(store_mod, '_atomic_write_json', fail_head_write_once)
    with pytest.raises(OSError, match='Simulated post-log head write failure'):
        rec_parent_store.append(
            'proj_new_sync',
            actor=Actor.user(),
            entry_type='author_note',
            summary='Pending entry recovered while ancestor sync fails.',
        )
    monkeypatch.setattr(store_mod, '_atomic_write_json', real_atomic_write_json)
    assert head_write_failed is True
    assert (rec_target_dir / PENDING_FILENAME).exists()
    assert len((rec_target_dir / LOG_FILENAME).read_text(encoding='utf-8').splitlines()) == 3

    rec_check = rec_parent_store.recover('proj_new_sync')
    assert rec_check.valid is True
    assert rec_check.entry_count == 3
    assert not (rec_target_dir / PENDING_FILENAME).exists()
    assert rec_parent_store.entries('proj_new_sync')[-1].summary == 'Pending entry recovered while ancestor sync fails.'

    routine_unlink = rec_parent_store.unlink_conversation(rec_parent_cid, ['proj_new_sync'], reason='routine check')
    assert routine_unlink['unlinked_record_ids'] == ['proj_new_sync']
    routine_imp = rec_parent_store.import_conversation(cx_src, title='Routine Import Independent Of Ancestors')
    assert routine_imp['already_imported'] is False
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)

    # Restored libraries (copied with existing .dir-ready markers) AND renamed libraries MUST
    # re-establish destination directory durability before acknowledging either new or deduplicated imports.
    restore_orig_sandbox = tmp_path / 'restore-orig-sandbox'
    restore_orig_lib = restore_orig_sandbox / 'orig-library'
    restore_orig_store = WorkRecordStore(restore_orig_lib / '.library' / 'work-records')
    restore_seed_cid = restore_orig_store.import_conversation(ag_src, title='Restore Seed')['conversation']['conversation_id']
    restore_orig_store.link_conversation(restore_seed_cid, ['proj_restored'])
    assert (restore_orig_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
    assert (restore_orig_store.base_dir / CONVERSATIONS_DIRNAME / store_mod.DIR_READY_FILENAME).exists()

    restore_new_sandbox = tmp_path / 'restore-new-sandbox'
    restore_new_sandbox.mkdir()
    restore_new_lib = restore_new_sandbox / 'restored-library'
    shutil.copytree(restore_orig_lib, restore_new_lib)
    restore_new_store = WorkRecordStore(restore_new_lib / '.library' / 'work-records')

    restore_dedup_sandbox = tmp_path / 'restore-dedup-sandbox'
    restore_dedup_sandbox.mkdir()
    restore_dedup_lib = restore_dedup_sandbox / 'restored-library-dedup'
    shutil.copytree(restore_orig_lib, restore_dedup_lib)
    restore_dedup_store = WorkRecordStore(restore_dedup_lib / '.library' / 'work-records')
    assert (restore_new_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
    assert (restore_dedup_store.base_dir / store_mod.DIR_READY_FILENAME).exists()

    # Fail closed on restored libraries when destination ancestor sync fails (both new and dedup imports).
    monkeypatch.setattr(
        store_mod,
        '_fsync_dir',
        lambda p: (_ for _ in ()).throw(OSError(errno.EIO, 'Simulated restored ancestor failure'))
        if p in (restore_new_sandbox, restore_dedup_sandbox)
        else real_fsync_dir(p),
    )
    with pytest.raises(OSError, match='Simulated restored ancestor failure'):
        restore_new_store.import_conversation(cx_src, title='Restored New Blocked')
    with pytest.raises(OSError, match='Simulated restored ancestor failure'):
        restore_dedup_store.import_conversation(ag_src, title='Restored Dedup Blocked')
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)

    # Restored imports sync every destination ancestor and archive directory, then update .dir-ready.
    restore_new_syncs: list[Path] = []
    monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (restore_new_syncs.append(p), real_fsync_dir(p))[1])
    restore_new_res = restore_new_store.import_conversation(cx_src, title='Restored New Import')
    assert restore_new_res['already_imported'] is False
    for expected_dir in (
        restore_new_store.base_dir / CONVERSATIONS_DIRNAME,
        restore_new_store.base_dir,
        restore_new_lib / '.library',
        restore_new_lib,
        restore_new_sandbox,
    ):
        assert expected_dir in restore_new_syncs, expected_dir

    real_fsync_ordinary_file = store_mod._fsync_ordinary_file
    restore_dedup_events: list[tuple[str, Path]] = []
    restore_dedup_conv_dir = restore_dedup_store.base_dir / CONVERSATIONS_DIRNAME / restore_seed_cid
    monkeypatch.setattr(
        store_mod,
        '_fsync_ordinary_file',
        lambda p, label: (restore_dedup_events.append(('file', p)), real_fsync_ordinary_file(p, label))[1],
    )
    monkeypatch.setattr(
        store_mod,
        '_fsync_dir',
        lambda p: (restore_dedup_events.append(('dir', p)), real_fsync_dir(p))[1],
    )
    restore_dedup_res = restore_dedup_store.import_conversation(ag_src, title='Restored Dedup Import')
    monkeypatch.setattr(store_mod, '_fsync_ordinary_file', real_fsync_ordinary_file)
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
    assert restore_dedup_res['already_imported'] is True
    restore_dedup_dirs = [p for kind, p in restore_dedup_events if kind == 'dir']
    restore_dedup_files = [p for kind, p in restore_dedup_events if kind == 'file']
    for expected_file in (
        restore_dedup_conv_dir / CONVERSATION_RAW_FILENAME,
        restore_dedup_conv_dir / CONVERSATION_META_FILENAME,
    ):
        assert expected_file in restore_dedup_files, expected_file
    for expected_dir in (
        restore_dedup_conv_dir,
        restore_dedup_store.base_dir / CONVERSATIONS_DIRNAME,
        restore_dedup_store.base_dir,
        restore_dedup_lib / '.library',
        restore_dedup_lib,
        restore_dedup_sandbox,
    ):
        assert expected_dir in restore_dedup_dirs, expected_dir
    raw_idx = restore_dedup_events.index(('file', restore_dedup_conv_dir / CONVERSATION_RAW_FILENAME))
    meta_idx = restore_dedup_events.index(('file', restore_dedup_conv_dir / CONVERSATION_META_FILENAME))
    conv_dir_idx = restore_dedup_events.index(('dir', restore_dedup_conv_dir))
    conv_root_last_idx = len(restore_dedup_events) - 1 - list(reversed(restore_dedup_events)).index(
        ('dir', restore_dedup_store.base_dir / CONVERSATIONS_DIRNAME)
    )
    assert raw_idx < conv_dir_idx and meta_idx < conv_dir_idx < conv_root_last_idx

    # A failed restored-archive file fsync fails closed instead of acknowledging already_imported,
    # and the retry re-syncs both archive files, the conversation dir, and the archive root.
    fail_meta_once = False

    def fail_dedup_meta_fsync(path: Path, label: str):
        nonlocal fail_meta_once
        if path == restore_dedup_conv_dir / CONVERSATION_META_FILENAME and not fail_meta_once:
            fail_meta_once = True
            raise OSError(errno.EIO, 'Simulated dedup archive file fsync failure')
        return real_fsync_ordinary_file(path, label)

    monkeypatch.setattr(store_mod, '_fsync_ordinary_file', fail_dedup_meta_fsync)
    with pytest.raises(OSError, match='Simulated dedup archive file fsync failure'):
        restore_dedup_store.import_conversation(ag_src, title='Restored Dedup File Sync Blocked')
    assert fail_meta_once is True
    retry_dedup_files: list[Path] = []
    retry_dedup_dirs: list[Path] = []
    monkeypatch.setattr(
        store_mod,
        '_fsync_ordinary_file',
        lambda p, label: (retry_dedup_files.append(p), real_fsync_ordinary_file(p, label))[1],
    )
    monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (retry_dedup_dirs.append(p), real_fsync_dir(p))[1])
    assert restore_dedup_store.import_conversation(ag_src, title='Restored Dedup File Sync Retry')['already_imported'] is True
    monkeypatch.setattr(store_mod, '_fsync_ordinary_file', real_fsync_ordinary_file)
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
    assert restore_dedup_conv_dir / CONVERSATION_RAW_FILENAME in retry_dedup_files
    assert restore_dedup_conv_dir / CONVERSATION_META_FILENAME in retry_dedup_files
    assert restore_dedup_conv_dir in retry_dedup_dirs
    assert restore_dedup_store.base_dir / CONVERSATIONS_DIRNAME in retry_dedup_dirs

    # Once destination markers are refreshed, subsequent imports stay independent of destination ancestors.
    monkeypatch.setattr(
        store_mod,
        '_fsync_dir',
        lambda p: (_ for _ in ()).throw(OSError(errno.EIO, 'Simulated post-restore ancestor fault'))
        if p == restore_new_sandbox
        else real_fsync_dir(p),
    )
    assert restore_new_store.import_conversation(cx_src, title='Restored Follow-up Dedup')['already_imported'] is True
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)

    # In-place directory rename within the same parent also invalidates the fingerprint and re-syncs parent.
    renamed_lib = restore_new_sandbox / 'renamed-library'
    os.rename(restore_new_lib, renamed_lib)
    renamed_store = WorkRecordStore(renamed_lib / '.library' / 'work-records')
    renamed_syncs: list[Path] = []
    monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (renamed_syncs.append(p), real_fsync_dir(p))[1])
    assert renamed_store.import_conversation(cx_src, title='Renamed Dedup')['already_imported'] is True
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
    assert restore_new_sandbox in renamed_syncs

    # Corrupt, oversized-integer (>4300 digits), lone-surrogate ancestor, or excessively nested
    # .dir-ready files are treated as stale and safely re-established without crashing setup.
    for bad_marker in (
        'not-json\n',
        '[' * 2000 + ']' * 2000,
        '9' * 5000,
        '{"schema_version": 1, "fingerprint": "x", "ancestors": [[1, 2, "\\ud800"]]}\n',
    ):
        (renamed_store.base_dir / store_mod.DIR_READY_FILENAME).write_text(bad_marker, encoding='utf-8')
        corrupt_syncs: list[Path] = []
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (corrupt_syncs.append(p), real_fsync_dir(p))[1])
        assert renamed_store.import_conversation(cx_src, title='Corrupt Marker Refresh')['already_imported'] is True
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert restore_new_sandbox in corrupt_syncs

    # Non-UTF-8 POSIX directory names (surrogate-escaped in Path) fingerprint cleanly and distinctly
    # without raising UnicodeEncodeError.
    fake_st = os.lstat(tmp_path)
    real_lstat_opt = store_mod._lstat_optional
    surr_path_a = tmp_path / os.fsdecode(b'nonutf8-\xff')
    surr_path_b = tmp_path / os.fsdecode(b'nonutf8-\xfe')
    monkeypatch.setattr(
        store_mod,
        '_lstat_optional',
        lambda p: fake_st if p in (surr_path_a, surr_path_b) else real_lstat_opt(p),
    )
    fp_surr_a = store_mod._dir_fingerprint([surr_path_a, tmp_path])
    fp_surr_b = store_mod._dir_fingerprint([surr_path_b, tmp_path])
    monkeypatch.setattr(store_mod, '_lstat_optional', real_lstat_opt)
    assert fp_surr_a is not None and len(fp_surr_a) == 64
    assert fp_surr_b is not None and len(fp_surr_b) == 64
    assert fp_surr_a != fp_surr_b
    # On POSIX filesystems that allow raw non-UTF-8 directory bytes (e.g. Linux ext4/tmpfs),
    # verify end-to-end append() and recover() work cleanly too.
    try:
        surr_path_a.mkdir()
    except OSError:
        pass
    else:
        nonutf8_store = WorkRecordStore(surr_path_a / 'work-records')
        assert nonutf8_store.append('proj_nonutf8', actor=Actor.user(), entry_type='author_note', summary='Raw bytes ok.').seq == 1
        assert nonutf8_store.recover('proj_nonutf8').valid is True

    # Relative store paths sync created dirs + immediate existing parent on initial setup, reuse
    # .dir-ready before rename without syncing rel_cwd or rel_outer, sync rel_outer on rename, and
    # reuse the refreshed marker afterward.
    rel_outer = tmp_path / 'rel-ancestor-sandbox'
    rel_cwd = rel_outer / 'cwd-origin'
    rel_cwd.mkdir(parents=True)
    saved_cwd = Path.cwd()
    monkeypatch.chdir(rel_cwd)
    try:
        rel_store = WorkRecordStore(Path('inner/work-records'))
        rel_syncs: list[Path] = []
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (rel_syncs.append(p), real_fsync_dir(p))[1])
        assert rel_store.append('proj_rel', actor=Actor.user(), entry_type='author_note', summary='Rel 1.').seq == 1
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert rel_cwd in rel_syncs
        assert rel_outer in rel_syncs

        # Pre-rename append reuses .dir-ready and does NOT sync rel_cwd or rel_outer.
        rel_reuse_syncs: list[Path] = []
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (rel_reuse_syncs.append(p), real_fsync_dir(p))[1])
        assert rel_store.append('proj_rel', actor=Actor.user(), entry_type='author_note', summary='Rel 2 reuse.').seq == 2
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert rel_cwd not in rel_reuse_syncs
        assert rel_outer not in rel_reuse_syncs

        # Renaming cwd-origin -> cwd-renamed invalidates .dir-ready and syncs rel_outer (the LCA).
        rel_cwd_renamed = rel_outer / 'cwd-renamed'
        os.rename(rel_cwd, rel_cwd_renamed)
        monkeypatch.chdir(rel_cwd_renamed)
        rel_renamed_syncs: list[Path] = []
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (rel_renamed_syncs.append(p), real_fsync_dir(p))[1])
        assert rel_store.append('proj_rel', actor=Actor.user(), entry_type='author_note', summary='Rel 3 moved.').seq == 3
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert rel_outer in rel_renamed_syncs

        # Post-rename append reuses the refreshed marker without syncing rel_outer or rel_cwd_renamed.
        rel_post_reuse_syncs: list[Path] = []
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (rel_post_reuse_syncs.append(p), real_fsync_dir(p))[1])
        assert rel_store.append('proj_rel', actor=Actor.user(), entry_type='author_note', summary='Rel 4 reuse.').seq == 4
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert rel_outer not in rel_post_reuse_syncs
        assert rel_cwd_renamed not in rel_post_reuse_syncs
    finally:
        monkeypatch.chdir(saved_cwd)

    # Search-only (0111, execute without read) ancestors must NOT break fresh setup, marker reuse,
    # relocation below the 0111 ancestor, or corrupt-marker recovery (on both absolute and relative
    # paths), while relocation LCA sync errors still propagate strictly.
    no_read_root = tmp_path / 'search-only-ancestor'
    no_read_ws = no_read_root / 'workspace'
    no_read_ws.mkdir(parents=True)
    no_read_rel_outer = no_read_root / 'rel-outer'
    no_read_rel_cwd = no_read_rel_outer / 'cwd-a'
    no_read_rel_cwd.mkdir(parents=True)
    no_read_st = os.lstat(no_read_root)
    real_os_open = os.open
    real_os_mkdir = os.mkdir
    traverse_bit = getattr(os, 'O_SEARCH', getattr(os, 'O_PATH', 0))
    denied_non_search_opens: list[int] = []
    allowed_search_opens: list[int] = []

    def simulated_0111_os_open(path, flags, *args, **kwargs):
        # Simulate search-only (0111) EACCES on no_read_root unless the full search-only mask
        # (O_SEARCH on Darwin, O_PATH on Linux) is set, ensuring the fallback is exercised even as root.
        is_target = False
        if isinstance(path, (str, bytes, os.PathLike)):
            p_str = os.fsdecode(path)
            if p_str == str(no_read_root) or p_str == no_read_root.name:
                dir_fd = kwargs.get('dir_fd')
                if dir_fd is None:
                    is_target = p_str == str(no_read_root)
                else:
                    try:
                        st = os.lstat(path, dir_fd=dir_fd)
                        is_target = (st.st_dev, st.st_ino) == (no_read_st.st_dev, no_read_st.st_ino)
                    except OSError:
                        is_target = False
        if is_target:
            has_full_traverse = traverse_bit != 0 and (flags & traverse_bit) == traverse_bit
            if not has_full_traverse:
                denied_non_search_opens.append(flags)
                raise PermissionError(errno.EACCES, 'Simulated 0111 ancestor read denied', os.fsdecode(path))
            allowed_search_opens.append(flags)
        return real_os_open(path, flags, *args, **kwargs)

    applied_real_0111 = False
    if hasattr(os, 'geteuid') and os.geteuid() != 0:
        os.chmod(no_read_root, 0o111)
        applied_real_0111 = True
    monkeypatch.setattr(os, 'open', simulated_0111_os_open)
    try:
        # 1. Absolute fresh setup under 0111 ancestor succeeds, syncs no_read_ws, and stops cleanly
        #    on no_read_root EACCES without walking above no_read_root.
        nr_lib_a = no_read_ws / 'lib-a'
        nr_store_a = WorkRecordStore(nr_lib_a / '.library' / 'work-records')
        nr_setup_attempts: list[Path] = []
        nr_setup_synced: list[Path] = []

        def track_nr_setup_sync(p: Path):
            nr_setup_attempts.append(p)
            real_fsync_dir(p)
            nr_setup_synced.append(p)

        monkeypatch.setattr(store_mod, '_fsync_dir', track_nr_setup_sync)
        assert nr_store_a.append('proj_nr', actor=Actor.user(), entry_type='author_note', summary='NR abs 1.').seq == 1
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert no_read_ws in nr_setup_synced
        assert no_read_root not in nr_setup_synced
        assert tmp_path not in nr_setup_attempts
        assert (nr_store_a.base_dir / store_mod.DIR_READY_FILENAME).exists()
        assert not (nr_store_a.base_dir / store_mod.DIR_SETUP_PENDING_FILENAME).exists()

        # 2. Marker reuse under 0111 ancestor skips both no_read_ws and no_read_root.
        nr_reuse_syncs: list[Path] = []
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (nr_reuse_syncs.append(p), real_fsync_dir(p))[1])
        assert nr_store_a.append('proj_nr', actor=Actor.user(), entry_type='author_note', summary='NR abs 2.').seq == 2
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert no_read_ws not in nr_reuse_syncs
        assert no_read_root not in nr_reuse_syncs

        # 3. Relocation (rename) below 0111 ancestor syncs no_read_ws (LCA) strictly, propagates LCA errors,
        #    and never opens no_read_root.
        nr_lib_b = no_read_ws / 'lib-b'
        os.rename(nr_lib_a, nr_lib_b)
        nr_store_b = WorkRecordStore(nr_lib_b / '.library' / 'work-records')
        monkeypatch.setattr(
            store_mod,
            '_fsync_dir',
            lambda p: (_ for _ in ()).throw(PermissionError(errno.EACCES, 'Simulated LCA failure'))
            if p == no_read_ws
            else real_fsync_dir(p),
        )
        with pytest.raises(PermissionError, match='Simulated LCA failure'):
            nr_store_b.append('proj_nr', actor=Actor.user(), entry_type='author_note', summary='LCA error blocks.')
        nr_move_syncs: list[Path] = []
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (nr_move_syncs.append(p), real_fsync_dir(p))[1])
        assert nr_store_b.append('proj_nr', actor=Actor.user(), entry_type='author_note', summary='NR abs moved.').seq == 3
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert no_read_ws in nr_move_syncs
        assert no_read_root not in nr_move_syncs

        # 4. Corrupt .dir-ready under 0111 ancestor propagates EACCES on base_dir.parent strictly,
        #    while stopping cleanly on the higher 0111 ancestor (no_read_root) and rewriting .dir-ready.
        (nr_store_b.base_dir / store_mod.DIR_READY_FILENAME).write_text('not-json\n', encoding='utf-8')
        monkeypatch.setattr(
            store_mod,
            '_fsync_dir',
            lambda p: (_ for _ in ()).throw(PermissionError(errno.EACCES, 'Simulated direct parent EACCES'))
            if p == nr_store_b.base_dir.parent
            else real_fsync_dir(p),
        )
        with pytest.raises(PermissionError, match='Simulated direct parent EACCES'):
            nr_store_b.append('proj_nr', actor=Actor.user(), entry_type='author_note', summary='Parent EACCES blocks.')
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert nr_store_b.append('proj_nr', actor=Actor.user(), entry_type='author_note', summary='NR corrupt recovered.').seq == 4

        # 4b. Leftover .dir-setup-pending (from a crash between writing .dir-ready and clearing pending)
        #     must NOT override relocation LCA when a store is moved to a new parent; parent_b is synced
        #     and the leftover .dir-setup-pending is removed.
        leftover_parent_a = no_read_ws / 'leftover-parent-a'
        leftover_parent_b = no_read_ws / 'leftover-parent-b'
        leftover_parent_a.mkdir()
        leftover_parent_b.mkdir()
        leftover_sub_a = leftover_parent_a / 'sub'
        leftover_sub_a.mkdir()
        leftover_store_a = WorkRecordStore(leftover_sub_a / '.library' / 'work-records')
        assert leftover_store_a.append('proj_lo', actor=Actor.user(), entry_type='author_note', summary='LO 1.').seq == 1
        store_mod._write_setup_pending(leftover_store_a.base_dir, leftover_sub_a)
        assert (leftover_store_a.base_dir / store_mod.DIR_SETUP_PENDING_FILENAME).exists()
        leftover_sub_b = leftover_parent_b / 'sub'
        os.rename(leftover_sub_a, leftover_sub_b)
        leftover_store_b = WorkRecordStore(leftover_sub_b / '.library' / 'work-records')
        lo_move_syncs: list[Path] = []
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (lo_move_syncs.append(p), real_fsync_dir(p))[1])
        assert leftover_store_b.append('proj_lo', actor=Actor.user(), entry_type='author_note', summary='LO 2 moved.').seq == 2
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert leftover_parent_b in lo_move_syncs
        assert no_read_ws in lo_move_syncs
        assert no_read_root not in lo_move_syncs
        assert not (leftover_store_b.base_dir / store_mod.DIR_SETUP_PENDING_FILENAME).exists()

        # 5. Relative store setup, reuse, and relocation under 0111 ancestor.
        monkeypatch.chdir(no_read_rel_cwd)
        nr_rel_store = WorkRecordStore(Path('rel-inner/work-records'))
        nr_rel_attempts: list[Path] = []
        nr_rel_synced: list[Path] = []

        def track_nr_rel_setup(p: Path):
            nr_rel_attempts.append(p)
            real_fsync_dir(p)
            nr_rel_synced.append(p)

        monkeypatch.setattr(store_mod, '_fsync_dir', track_nr_rel_setup)
        assert nr_rel_store.append('proj_nr_rel', actor=Actor.user(), entry_type='author_note', summary='NR rel 1.').seq == 1
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert no_read_rel_cwd in nr_rel_synced
        assert no_read_root not in nr_rel_synced
        assert tmp_path not in nr_rel_attempts

        no_read_rel_cwd_b = no_read_rel_outer / 'cwd-b'
        os.rename(no_read_rel_cwd, no_read_rel_cwd_b)
        monkeypatch.chdir(no_read_rel_cwd_b)
        nr_rel_move_syncs: list[Path] = []
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (nr_rel_move_syncs.append(p), real_fsync_dir(p))[1])
        assert nr_rel_store.append('proj_nr_rel', actor=Actor.user(), entry_type='author_note', summary='NR rel moved.').seq == 2
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert no_read_rel_outer in nr_rel_move_syncs
        assert no_read_root not in nr_rel_move_syncs

        # 6. Pending setup boundary revalidates full ancestry:
        #    (a) unchanged retry stops strictly at P without opening old or no_read_root;
        #    (b) moving old/P -> new/P while .dir-setup-pending exists syncs new and ws (and propagates
        #        errors on new!) while never opening no_read_root.
        pend_old = no_read_ws / 'pend-old'
        pend_new = no_read_ws / 'pend-new'
        pend_old.mkdir()
        pend_new.mkdir()
        pend_p_stay = pend_old / 'P-stay'
        pend_p_stay.mkdir()
        pend_stay_store = WorkRecordStore(pend_p_stay / 'work-records')
        pend_stay_failed = False

        def fail_stay_parent_once(path: Path):
            nonlocal pend_stay_failed
            if path == pend_p_stay and not pend_stay_failed and pend_stay_store.base_dir.exists():
                pend_stay_failed = True
                raise OSError(errno.EIO, 'Simulated stay pending sync failure')
            return real_fsync_dir(path)

        monkeypatch.setattr(store_mod, '_fsync_dir', fail_stay_parent_once)
        with pytest.raises(OSError, match='Simulated stay pending sync failure'):
            pend_stay_store.append('proj_stay', actor=Actor.user(), entry_type='author_note', summary='Stay 1.')
        assert (pend_stay_store.base_dir / store_mod.DIR_SETUP_PENDING_FILENAME).exists()
        assert not (pend_stay_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
        stay_retry_syncs: list[Path] = []
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (stay_retry_syncs.append(p), real_fsync_dir(p))[1])
        assert pend_stay_store.append('proj_stay', actor=Actor.user(), entry_type='author_note', summary='Stay 1 ok.').seq == 1
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert pend_p_stay in stay_retry_syncs
        assert pend_old not in stay_retry_syncs
        assert no_read_root not in stay_retry_syncs

        pend_p_move = pend_old / 'P-move'
        pend_p_move.mkdir()
        pend_move_store = WorkRecordStore(pend_p_move / 'work-records')
        pend_move_failed = False

        def fail_move_parent_once(path: Path):
            nonlocal pend_move_failed
            if path == pend_p_move and not pend_move_failed and pend_move_store.base_dir.exists():
                pend_move_failed = True
                raise OSError(errno.EIO, 'Simulated move pending sync failure')
            return real_fsync_dir(path)

        monkeypatch.setattr(store_mod, '_fsync_dir', fail_move_parent_once)
        with pytest.raises(OSError, match='Simulated move pending sync failure'):
            pend_move_store.append('proj_pm', actor=Actor.user(), entry_type='author_note', summary='Move pending.')
        assert (pend_move_store.base_dir / store_mod.DIR_SETUP_PENDING_FILENAME).exists()
        assert not (pend_move_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
        pend_p_moved = pend_new / 'P-move'
        os.rename(pend_p_move, pend_p_moved)
        pend_moved_store = WorkRecordStore(pend_p_moved / 'work-records')
        monkeypatch.setattr(
            store_mod,
            '_fsync_dir',
            lambda p: (_ for _ in ()).throw(PermissionError(errno.EACCES, 'Simulated pending move dest failure'))
            if p == pend_new
            else real_fsync_dir(p),
        )
        with pytest.raises(PermissionError, match='Simulated pending move dest failure'):
            pend_moved_store.append('proj_pm', actor=Actor.user(), entry_type='author_note', summary='Dest error blocks.')
        pm_retry_syncs: list[Path] = []
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (pm_retry_syncs.append(p), real_fsync_dir(p))[1])
        assert pend_moved_store.append('proj_pm', actor=Actor.user(), entry_type='author_note', summary='Moved pending ok.').seq == 1
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert pend_new in pm_retry_syncs
        assert no_read_ws in pm_retry_syncs
        assert no_read_root not in pm_retry_syncs
        assert not (pend_moved_store.base_dir / store_mod.DIR_SETUP_PENDING_FILENAME).exists()

        # 7. Simulated crash right between os.mkdir(base_dir) and _write_setup_pending: verify BOTH
        #    crash_root and crash_lib are ALREADY synced immediately BEFORE os.mkdir creates
        #    work-records, and retry strictly syncs base_dir.parent (failing closed on EACCES) while
        #    stopping cleanly on unrelated 0111 no_read_root.
        crash_root = no_read_ws / 'crash-mid-setup'
        crash_root.mkdir()
        crash_lib = crash_root / 'new-lib'
        crash_dotlib = crash_lib / '.library'
        crash_store = WorkRecordStore(crash_dotlib / 'work-records')
        crash_syncs_before: list[Path] = []
        syncs_at_work_records_mkdir: list[Path] | None = None
        real_write_setup_pending = store_mod._write_setup_pending

        def spy_mkdir_order(path, *args, **kwargs):
            nonlocal syncs_at_work_records_mkdir
            if os.fsdecode(path) == 'work-records' or os.fsdecode(path) == str(crash_store.base_dir):
                syncs_at_work_records_mkdir = list(crash_syncs_before)
            return real_os_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(os, 'mkdir', spy_mkdir_order)
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (crash_syncs_before.append(p), real_fsync_dir(p))[1])
        monkeypatch.setattr(
            store_mod,
            '_write_setup_pending',
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EIO, 'Simulated crash before pending marker')),
        )
        with pytest.raises(OSError, match='Simulated crash before pending marker'):
            crash_store.append('proj_crash', actor=Actor.user(), entry_type='author_note', summary='Mid crash.')
        monkeypatch.setattr(os, 'mkdir', real_os_mkdir)
        monkeypatch.setattr(store_mod, '_write_setup_pending', real_write_setup_pending)
        assert syncs_at_work_records_mkdir is not None
        assert crash_root in syncs_at_work_records_mkdir
        assert crash_lib in syncs_at_work_records_mkdir
        assert crash_store.base_dir.exists()
        assert not (crash_store.base_dir / store_mod.DIR_SETUP_PENDING_FILENAME).exists()
        monkeypatch.setattr(
            store_mod,
            '_fsync_dir',
            lambda p: (_ for _ in ()).throw(PermissionError(errno.EACCES, 'Simulated crash retry parent EACCES'))
            if p == crash_dotlib
            else real_fsync_dir(p),
        )
        with pytest.raises(PermissionError, match='Simulated crash retry parent EACCES'):
            crash_store.append('proj_crash', actor=Actor.user(), entry_type='author_note', summary='Parent EACCES blocks.')
        crash_retry_attempts: list[Path] = []
        crash_retry_synced: list[Path] = []

        def track_crash_retry_sync(p: Path):
            crash_retry_attempts.append(p)
            real_fsync_dir(p)
            crash_retry_synced.append(p)

        monkeypatch.setattr(store_mod, '_fsync_dir', track_crash_retry_sync)
        assert crash_store.append('proj_crash', actor=Actor.user(), entry_type='author_note', summary='Crash retry ok.').seq == 1
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert crash_dotlib in crash_retry_synced
        assert no_read_root not in crash_retry_synced
        assert tmp_path not in crash_retry_attempts

        # 8. Crash after creating intermediate dir root/A before _fsync_dir(root) (no rollback):
        #    retry MUST sync root (and fail closed if root raises EIO) before acknowledging, while a
        #    later unchanged .dir-setup-pending retry keeps the narrow path without re-syncing root.
        inter_root = no_read_ws / 'inter-crash-root'
        inter_root.mkdir()
        inter_a = inter_root / 'A'
        inter_a.mkdir()  # Simulates abrupt process kill right after mkdir(A) before _fsync_dir(inter_root)
        inter_store = WorkRecordStore(inter_a / 'B' / 'work-records')
        monkeypatch.setattr(
            store_mod,
            '_fsync_dir',
            lambda p: (_ for _ in ()).throw(OSError(errno.EIO, 'Simulated inter_root EIO'))
            if p == inter_root
            else real_fsync_dir(p),
        )
        with pytest.raises(OSError, match='Simulated inter_root EIO'):
            inter_store.append('proj_inter', actor=Actor.user(), entry_type='author_note', summary='Inter blocked.')
        assert not (inter_a / 'B').exists()

        inter_retry_synced: list[Path] = []
        inter_fail_b_once = False

        def track_and_fail_b_once(p: Path):
            nonlocal inter_fail_b_once
            if p == inter_a / 'B' and not inter_fail_b_once and inter_store.base_dir.exists():
                inter_fail_b_once = True
                raise OSError(errno.EIO, 'Simulated B pending failure')
            real_fsync_dir(p)
            inter_retry_synced.append(p)

        monkeypatch.setattr(store_mod, '_fsync_dir', track_and_fail_b_once)
        with pytest.raises(OSError, match='Simulated B pending failure'):
            inter_store.append('proj_inter', actor=Actor.user(), entry_type='author_note', summary='Inter B fails.')
        assert inter_root in inter_retry_synced
        assert (inter_store.base_dir / store_mod.DIR_SETUP_PENDING_FILENAME).exists()
        assert not (inter_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
        narrow_pending_syncs: list[Path] = []
        monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (narrow_pending_syncs.append(p), real_fsync_dir(p))[1])
        assert inter_store.append('proj_inter', actor=Actor.user(), entry_type='author_note', summary='Inter narrow ok.').seq == 1
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert (inter_a / 'B') in narrow_pending_syncs
        assert inter_root not in narrow_pending_syncs
        assert no_read_root not in narrow_pending_syncs

        # 9. Concurrent setup: Caller 1 pauses right after mkdir(conc_root/A) and BEFORE _fsync_dir(conc_root);
        #    Caller 2 observes A while Caller 1 is paused and MUST sync conc_root itself (and fail closed if
        #    conc_root raises EIO) before writing .dir-ready and acknowledging its append!
        import threading

        conc_root = no_read_ws / 'conc-setup-root'
        conc_root.mkdir()
        conc_a = conc_root / 'A'
        conc_store = WorkRecordStore(conc_a / 'B' / 'work-records')
        c1_entered_sync = threading.Event()
        c1_release_sync = threading.Event()
        c1_tid = None
        c2_synced_before_ready: list[Path] = []
        c2_error_seen = False

        def concurrent_fsync_hook(p: Path):
            nonlocal c2_error_seen
            tid = threading.get_ident()
            if tid == c1_tid and p == conc_root and conc_a.exists():
                c1_entered_sync.set()
                assert c1_release_sync.wait(timeout=10.0)
                return real_fsync_dir(p)
            if tid != c1_tid and p == conc_root and not c2_error_seen:
                c2_error_seen = True
                raise OSError(errno.EIO, 'Simulated caller 2 conc_root EIO')
            real_fsync_dir(p)
            if tid != c1_tid and not (conc_store.base_dir / store_mod.DIR_READY_FILENAME).exists():
                c2_synced_before_ready.append(p)

        c1_exc: list[BaseException] = []

        def run_caller_1():
            nonlocal c1_tid
            c1_tid = threading.get_ident()
            try:
                conc_store.append('proj_conc', actor=Actor.user(), entry_type='author_note', summary='Caller 1.')
            except BaseException as exc:  # pragma: no cover - surfaced below
                c1_exc.append(exc)

        monkeypatch.setattr(store_mod, '_fsync_dir', concurrent_fsync_hook)
        t_c1 = threading.Thread(target=run_caller_1, daemon=True)
        t_c1.start()
        try:
            assert c1_entered_sync.wait(timeout=10.0)
            assert conc_a.exists()
            with pytest.raises(OSError, match='Simulated caller 2 conc_root EIO'):
                conc_store.append('proj_conc', actor=Actor.user(), entry_type='author_note', summary='Caller 2 blocked.')
            assert not (conc_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
            c2_entry = conc_store.append('proj_conc', actor=Actor.user(), entry_type='author_note', summary='Caller 2 ok.')
            assert c2_entry.seq == 1
            assert conc_root in c2_synced_before_ready
            assert (conc_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
        finally:
            c1_release_sync.set()
            t_c1.join(timeout=10.0)
            monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert not c1_exc
        assert len(conc_store.entries('proj_conc')) == 2

        # 10. Replaced first_existing (A1 -> A2) between Caller 2's pre-sync of root and creating B:
        #     (a) if re-syncing root for A2 raises EIO, setup MUST fail closed without creating B or .dir-ready;
        #     (b) when re-sync succeeds, Caller 2 MUST re-sync root covering A2's inode BEFORE writing .dir-ready
        #         and acknowledging append(), without touching unrelated 0111 no_read_root.
        def _replace_dir_distinct_inode(target: Path) -> int:
            """Simulate rmdir + mkdir while pinning the old inode open so POSIX filesystems cannot reuse it."""
            old_ino = os.lstat(target).st_ino
            old_fd = real_os_open(target, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
            try:
                os.rmdir(target)
                real_os_mkdir(target)
                new_ino = os.lstat(target).st_ino
            finally:
                os.close(old_fd)
            assert new_ino != old_ino
            return new_ino

        repl_root_eio = no_read_ws / 'replace-root-eio'
        repl_root_eio.mkdir()
        repl_a_eio = repl_root_eio / 'A'
        repl_a_eio.mkdir()
        a1_eio_ino = os.lstat(repl_a_eio).st_ino
        repl_store_eio = WorkRecordStore(repl_a_eio / 'B' / 'work-records')
        eio_root_syncs: list[int] = []

        def replace_then_fail_resync(p: Path):
            if p == repl_root_eio:
                cur_ino = os.lstat(repl_a_eio).st_ino
                eio_root_syncs.append(cur_ino)
                if len(eio_root_syncs) == 1:
                    real_fsync_dir(p)
                    # Caller 1 rolls back A1, Caller 3 creates a distinct-inode unsynced A2 before B is created.
                    _replace_dir_distinct_inode(repl_a_eio)
                    return
                raise OSError(errno.EIO, 'Simulated A2 re-sync EIO')
            return real_fsync_dir(p)

        monkeypatch.setattr(store_mod, '_fsync_dir', replace_then_fail_resync)
        with pytest.raises(OSError, match='Simulated A2 re-sync EIO'):
            repl_store_eio.append('proj_repl', actor=Actor.user(), entry_type='author_note', summary='Blocked A2.')
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert len(eio_root_syncs) == 2
        assert eio_root_syncs[0] == a1_eio_ino and eio_root_syncs[1] != a1_eio_ino
        assert not (repl_a_eio / 'B').exists()
        assert not (repl_store_eio.base_dir / store_mod.DIR_READY_FILENAME).exists()

        repl_root_ok = no_read_ws / 'replace-root-ok'
        repl_root_ok.mkdir()
        repl_a_ok = repl_root_ok / 'A'
        repl_a_ok.mkdir()
        a1_ok_ino = os.lstat(repl_a_ok).st_ino
        repl_store_ok = WorkRecordStore(repl_a_ok / 'B' / 'work-records')
        ok_root_sync_inodes: list[int] = []
        ok_synced_paths: list[Path] = []
        a2_ok_ino: int | None = None

        def replace_once_and_track(p: Path):
            nonlocal a2_ok_ino
            if p == repl_root_ok:
                cur_ino = os.lstat(repl_a_ok).st_ino
                real_fsync_dir(p)
                if not (repl_store_ok.base_dir / store_mod.DIR_READY_FILENAME).exists():
                    ok_root_sync_inodes.append(cur_ino)
                ok_synced_paths.append(p)
                if len(ok_root_sync_inodes) == 1:
                    a2_ok_ino = _replace_dir_distinct_inode(repl_a_ok)
                return
            real_fsync_dir(p)
            ok_synced_paths.append(p)

        monkeypatch.setattr(store_mod, '_fsync_dir', replace_once_and_track)
        assert repl_store_ok.append('proj_repl_ok', actor=Actor.user(), entry_type='author_note', summary='A2 ok.').seq == 1
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert a2_ok_ino is not None
        assert a1_ok_ino in ok_root_sync_inodes
        assert a2_ok_ino in ok_root_sync_inodes
        assert ok_root_sync_inodes.index(a2_ok_ino) > ok_root_sync_inodes.index(a1_ok_ino)
        assert no_read_root not in ok_synced_paths
        assert (repl_store_ok.base_dir / store_mod.DIR_READY_FILENAME).exists()
        assert not (repl_store_ok.base_dir / store_mod.DIR_SETUP_PENDING_FILENAME).exists()

        # 10c. Exact Step 2 -> Step 3 window: Step 2 pre-sync completes cleanly on A1, THEN A1 is
        #      rolled back and replaced by unsynced A2 right before Step 3 opens A to create B.
        #      Verify _open_verified_parent_fd catches the inode swap BEFORE os.mkdir('B'), fails
        #      closed on re-sync EIO, and on success re-syncs root for A2 BEFORE creating B.
        s3_root = no_read_ws / 'replace-step2-to-step3-root'
        s3_root.mkdir()
        s3_a = s3_root / 'A'
        s3_a.mkdir()
        s3_a1_ino = os.lstat(s3_a).st_ino
        s3_a2_ino: int | None = None
        s3_store = WorkRecordStore(s3_a / 'B' / 'work-records')
        real_open_verified = store_mod._open_verified_parent_fd
        s3_swapped = False
        s3_eio_fired = False
        s3_root_sync_inodes: list[int] = []
        s3_syncs_at_b_mkdir: list[int] | None = None

        def swap_right_before_step3(parent_dir: Path, expected_parent_entries):
            nonlocal s3_swapped, s3_a2_ino
            if parent_dir == s3_a and not s3_swapped:
                s3_swapped = True
                s3_a2_ino = _replace_dir_distinct_inode(s3_a)
            return real_open_verified(parent_dir, expected_parent_entries)

        def fail_s3_resync_once(p: Path):
            nonlocal s3_eio_fired
            if p == s3_root and s3_swapped and not s3_eio_fired:
                s3_eio_fired = True
                raise OSError(errno.EIO, 'Simulated step3 A2 re-sync EIO')
            if p == s3_root:
                cur_ino = os.lstat(s3_a).st_ino
                real_fsync_dir(p)
                s3_root_sync_inodes.append(cur_ino)
                return
            real_fsync_dir(p)

        def spy_s3_b_mkdir(path, *args, **kwargs):
            nonlocal s3_syncs_at_b_mkdir
            if os.fsdecode(path) == 'B' or os.fsdecode(path) == str(s3_a / 'B'):
                s3_syncs_at_b_mkdir = list(s3_root_sync_inodes)
            return real_os_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(store_mod, '_open_verified_parent_fd', swap_right_before_step3)
        monkeypatch.setattr(store_mod, '_fsync_dir', fail_s3_resync_once)
        monkeypatch.setattr(os, 'mkdir', spy_s3_b_mkdir)
        try:
            with pytest.raises(OSError, match='Simulated step3 A2 re-sync EIO'):
                s3_store.append('proj_s3', actor=Actor.user(), entry_type='author_note', summary='Step3 EIO.')
            assert s3_swapped is True and s3_eio_fired is True and s3_a2_ino is not None
            assert s3_syncs_at_b_mkdir is None
            assert not (s3_a / 'B').exists()
            assert not (s3_store.base_dir / store_mod.DIR_READY_FILENAME).exists()
            # Reset for a clean recovery swap so A1 -> A2 succeeds and re-syncs s3_root BEFORE mkdir('B').
            s3_swapped = False
            s3_root_sync_inodes.clear()
            s3_a1_ino = os.lstat(s3_a).st_ino
            assert s3_store.append('proj_s3', actor=Actor.user(), entry_type='author_note', summary='Step3 swap ok.').seq == 1
        finally:
            monkeypatch.setattr(os, 'mkdir', real_os_mkdir)
            monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
            monkeypatch.setattr(store_mod, '_open_verified_parent_fd', real_open_verified)
        assert s3_swapped is True and s3_a2_ino is not None
        assert s3_syncs_at_b_mkdir is not None
        assert s3_a1_ino in s3_syncs_at_b_mkdir
        assert s3_a2_ino in s3_syncs_at_b_mkdir
        assert s3_syncs_at_b_mkdir.index(s3_a2_ino) > s3_syncs_at_b_mkdir.index(s3_a1_ino)
        assert (s3_store.base_dir / store_mod.DIR_READY_FILENAME).exists()

        # 11. Continuous replacement past the retry ceiling fails closed with EAGAIN and never writes .dir-ready.
        storm_root = no_read_ws / 'replace-storm-root'
        storm_root.mkdir()
        storm_a = storm_root / 'A'
        storm_a.mkdir()
        storm_store = WorkRecordStore(storm_a / 'B' / 'work-records')
        storm_swaps = 0

        def swap_every_sync(p: Path):
            nonlocal storm_swaps
            real_fsync_dir(p)
            if p == storm_root:
                storm_swaps += 1
                os.rename(storm_a, storm_root / f'A-replaced-{storm_swaps}')
                os.mkdir(storm_a)

        monkeypatch.setattr(store_mod, '_fsync_dir', swap_every_sync)
        with pytest.raises(OSError) as storm_exc:
            storm_store.append('proj_storm', actor=Actor.user(), entry_type='author_note', summary='Storm blocked.')
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert storm_exc.value.errno == errno.EAGAIN
        assert storm_swaps >= store_mod._DIR_STABILITY_RETRIES
        assert not (storm_a / 'B').exists()
        assert not (storm_store.base_dir / store_mod.DIR_READY_FILENAME).exists()

        # 12. Late replacement right before .dir-ready publication (after work-records exists) is also
        #     caught by the stability loop, re-syncs late_root for the new inode, and publishes a valid marker.
        late_root = no_read_ws / 'late-replace-root'
        late_root.mkdir()
        late_a = late_root / 'A'
        late_a.mkdir()
        late_store = WorkRecordStore(late_a / 'B' / 'work-records')
        late_swapped = False
        late_a2_ino: int | None = None
        late_root_sync_inodes: list[int] = []
        real_write_ready_marker = store_mod._write_ready_marker

        def track_late_sync(p: Path):
            if p == late_root:
                cur_ino = os.lstat(late_a).st_ino
                real_fsync_dir(p)
                late_root_sync_inodes.append(cur_ino)
                return
            real_fsync_dir(p)

        def swap_before_first_ready_marker(directory: Path, fingerprint: str, **kwargs):
            nonlocal late_swapped, late_a2_ino
            if directory == late_store.base_dir and not late_swapped:
                late_swapped = True
                old_ino = os.lstat(late_a).st_ino
                os.rename(late_a, late_root / 'A-late-old')
                (late_a / 'B' / 'work-records').mkdir(parents=True)
                late_a2_ino = os.lstat(late_a).st_ino
                assert late_a2_ino != old_ino
            return real_write_ready_marker(directory, fingerprint, **kwargs)

        monkeypatch.setattr(store_mod, '_fsync_dir', track_late_sync)
        monkeypatch.setattr(store_mod, '_write_ready_marker', swap_before_first_ready_marker)
        try:
            assert late_store.append('proj_late', actor=Actor.user(), entry_type='author_note', summary='Late ok.').seq == 1
        finally:
            monkeypatch.setattr(store_mod, '_write_ready_marker', real_write_ready_marker)
            monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert late_swapped is True and late_a2_ino is not None
        assert late_a2_ino in late_root_sync_inodes
        late_entries = store_mod._dir_entries(store_mod._same_mount_ancestors(late_store.base_dir))
        assert late_entries is not None
        assert store_mod._ready_marker_state(
            late_store.base_dir,
            store_mod._fingerprint_entries(late_entries),
            'Work-record store directory',
        ) == 'valid'

        # Verify the 0111 mock genuinely intercepted non-search opens and exercised the full search mask.
        assert len(denied_non_search_opens) > 0
        assert len(allowed_search_opens) > 0
        assert all((f & traverse_bit) == traverse_bit for f in allowed_search_opens)
    finally:
        monkeypatch.chdir(saved_cwd)
        monkeypatch.setattr(os, 'mkdir', real_os_mkdir)
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        monkeypatch.setattr(os, 'open', real_os_open)
        if applied_real_0111:
            os.chmod(no_read_root, 0o755)

    # Cross-mount & Darwin root-alias parent-entry expectations:
    # - Cross-mount child under a mountpoint truncates parent entries to [mountpoint].
    # - Same-mount child retains full parent entries.
    # - On macOS, direct /tmp/<unique> and nested /tmp/<unique>/work-records succeed cleanly without
    #   spurious EAGAIN or extra /tmp re-syncs despite /tmp -> private/tmp symlink vs data-volume st_dev.
    assert store_mod._child_expected_parent_entries(
        Path('/mnt/ext'), [[20, 100, '657874'], [10, 1, '6d6e74']], 20
    ) == [[20, 100, '657874']]
    assert store_mod._child_expected_parent_entries(
        Path('/mnt/ext/sub'), [[20, 200, '737562'], [20, 100, '657874']], 20
    ) == [[20, 200, '737562'], [20, 100, '657874']]
    if sys.platform == 'darwin':
        import uuid

        darwin_direct = Path('/tmp') / f'rr-wr-direct-{uuid.uuid4().hex}'
        darwin_nested_root = Path('/tmp') / f'rr-wr-nested-{uuid.uuid4().hex}'
        darwin_nested = darwin_nested_root / 'work-records'
        try:
            direct_tmp_syncs: list[Path] = []
            monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (direct_tmp_syncs.append(p), real_fsync_dir(p))[1])
            direct_store = WorkRecordStore(darwin_direct)
            assert direct_store.append('proj_tmp_d', actor=Actor.user(), entry_type='author_note', summary='Direct /tmp ok.').seq == 1
            monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
            assert (darwin_direct / store_mod.DIR_READY_FILENAME).exists()
            assert not (darwin_direct / store_mod.DIR_SETUP_PENDING_FILENAME).exists()
            assert direct_tmp_syncs.count(Path('/tmp')) == 1

            nested_tmp_syncs: list[Path] = []
            monkeypatch.setattr(store_mod, '_fsync_dir', lambda p: (nested_tmp_syncs.append(p), real_fsync_dir(p))[1])
            nested_store = WorkRecordStore(darwin_nested)
            assert nested_store.append('proj_tmp_n', actor=Actor.user(), entry_type='author_note', summary='Nested /tmp ok.').seq == 1
            monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
            assert (darwin_nested / store_mod.DIR_READY_FILENAME).exists()
            assert not (darwin_nested / store_mod.DIR_SETUP_PENDING_FILENAME).exists()
            assert nested_tmp_syncs.count(Path('/tmp')) == 1
        finally:
            monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
            shutil.rmtree(darwin_direct, ignore_errors=True)
            shutil.rmtree(darwin_nested_root, ignore_errors=True)

    # A 0311 (write+search, no read) creation parent fails closed BEFORE creating any subdirectory
    # (never even invoking os.mkdir for blocked-lib), and retries never acknowledge writes.
    parent_0311 = tmp_path / 'write-only-parent-0311'
    parent_0311.mkdir()
    parent_0311_st = os.lstat(parent_0311)
    blocked_lib_mkdirs: list[str] = []

    def spy_0311_mkdir(path, *args, **kwargs):
        p_str = os.fsdecode(path)
        dir_fd = kwargs.get('dir_fd')
        if p_str == str(parent_0311 / 'blocked-lib'):
            blocked_lib_mkdirs.append(p_str)
        elif p_str == 'blocked-lib' and dir_fd is not None:
            try:
                st = os.fstat(dir_fd)
                if (st.st_dev, st.st_ino) == (parent_0311_st.st_dev, parent_0311_st.st_ino):
                    blocked_lib_mkdirs.append(p_str)
            except OSError:
                pass
        return real_os_mkdir(path, *args, **kwargs)

    def simulated_0311_os_open(path, flags, *args, **kwargs):
        is_0311 = False
        if isinstance(path, (str, bytes, os.PathLike)):
            p_str = os.fsdecode(path)
            if p_str == str(parent_0311) or p_str == parent_0311.name:
                dir_fd = kwargs.get('dir_fd')
                if dir_fd is None:
                    is_0311 = p_str == str(parent_0311)
                else:
                    try:
                        st = os.lstat(path, dir_fd=dir_fd)
                        is_0311 = (st.st_dev, st.st_ino) == (parent_0311_st.st_dev, parent_0311_st.st_ino)
                    except OSError:
                        is_0311 = False
        if is_0311 and (traverse_bit == 0 or (flags & traverse_bit) != traverse_bit):
            raise PermissionError(errno.EACCES, 'Simulated 0311 parent read denied', os.fsdecode(path))
        return real_os_open(path, flags, *args, **kwargs)

    applied_real_0311 = False
    if hasattr(os, 'geteuid') and os.geteuid() != 0:
        os.chmod(parent_0311, 0o311)
        applied_real_0311 = True
    monkeypatch.setattr(os, 'mkdir', spy_0311_mkdir)
    monkeypatch.setattr(os, 'open', simulated_0311_os_open)
    try:
        store_0311 = WorkRecordStore(parent_0311 / 'blocked-lib' / '.library' / 'work-records')
        for attempt in range(2):
            with pytest.raises(PermissionError):
                store_0311.append('proj_0311', actor=Actor.user(), entry_type='author_note', summary=f'Blocked {attempt}.')
            assert not (parent_0311 / 'blocked-lib').exists()
        assert blocked_lib_mkdirs == []
    finally:
        monkeypatch.setattr(os, 'mkdir', real_os_mkdir)
        monkeypatch.setattr(os, 'open', real_os_open)
        if applied_real_0311:
            os.chmod(parent_0311, 0o755)

    # Symlinked .dir-setup-pending marker fails closed as a non-ordinary file.
    sym_pending_store = WorkRecordStore(tmp_path / 'sym-pending-marker-records')
    sym_pending_store.base_dir.mkdir(parents=True)
    dummy_pending_target = tmp_path / 'dummy-pending-target'
    dummy_pending_target.write_text('{}\n', encoding='utf-8')
    (sym_pending_store.base_dir / store_mod.DIR_SETUP_PENDING_FILENAME).symlink_to(dummy_pending_target)
    with pytest.raises(ValueError, match='setup marker must be an ordinary file'):
        sym_pending_store.append('proj_sym_pending', actor=Actor.user(), entry_type='author_note', summary='Blocked.')

    # Pre-upgrade stores (created before .dir-ready existed, recognized via ordinary commit-protocol files)
    # keep accepting routine append() and pending recover() without syncing unrelated ancestors, while
    # fresh/interrupted setups (directory existence without commit files) remain fail-closed.
    legacy_sandbox = tmp_path / 'pre-upgrade-sandbox'
    legacy_lib = legacy_sandbox / 'legacy-library'
    legacy_store = WorkRecordStore(legacy_lib / '.library' / 'work-records')
    legacy_store.append('proj_legacy', actor=Actor.user(), entry_type='author_note', summary='Legacy entry 1.')
    (legacy_store.base_dir / store_mod.DIR_READY_FILENAME).unlink()
    (legacy_store.base_dir / 'proj_legacy' / store_mod.DIR_READY_FILENAME).unlink()
    legacy_rec_dir = legacy_store.base_dir / 'proj_legacy'

    # Leave a real pending.json on proj_legacy after writing log line 2.
    legacy_head_failed = False

    def fail_legacy_head_once(path: Path, payload, *, on_replaced=None):
        nonlocal legacy_head_failed
        if path == legacy_rec_dir / store_mod.HEAD_FILENAME and not legacy_head_failed:
            legacy_head_failed = True
            raise OSError(errno.EIO, 'Simulated legacy head write failure')
        return real_atomic_write_json(path, payload, on_replaced=on_replaced)

    monkeypatch.setattr(store_mod, '_atomic_write_json', fail_legacy_head_once)
    with pytest.raises(OSError, match='Simulated legacy head write failure'):
        legacy_store.append('proj_legacy', actor=Actor.user(), entry_type='author_note', summary='Legacy pending 2.')
    monkeypatch.setattr(store_mod, '_atomic_write_json', real_atomic_write_json)
    assert legacy_head_failed is True
    assert (legacy_rec_dir / PENDING_FILENAME).exists()
    assert not (legacy_store.base_dir / store_mod.DIR_READY_FILENAME).exists()

    def fail_legacy_base_and_ancestors(path: Path):
        if path == legacy_store.base_dir or path in legacy_store.base_dir.parents:
            raise OSError(errno.EIO, 'Simulated legacy ancestor failure')
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_legacy_base_and_ancestors)
    legacy_recovered = legacy_store.recover('proj_legacy')
    assert legacy_recovered.valid is True
    assert legacy_recovered.entry_count == 2
    assert not (legacy_rec_dir / PENDING_FILENAME).exists()
    legacy_appended = legacy_store.append(
        'proj_legacy',
        actor=Actor.user(),
        entry_type='author_note',
        summary='Legacy routine append 3.',
    )
    assert legacy_appended.seq == 3
    assert [e.summary for e in legacy_store.entries('proj_legacy')] == [
        'Legacy entry 1.',
        'Legacy pending 2.',
        'Legacy routine append 3.',
    ]
    assert not (legacy_store.base_dir / store_mod.DIR_READY_FILENAME).exists()

    # Creating a brand-new record inside a pre-upgrade store still syncs base_dir, without syncing
    # unrelated ancestors above base_dir.
    with pytest.raises(OSError, match='Simulated legacy ancestor failure'):
        legacy_store.append('proj_legacy_new', actor=Actor.user(), entry_type='author_note', summary='Blocked on base_dir.')
    monkeypatch.setattr(
        store_mod,
        '_fsync_dir',
        lambda p: (_ for _ in ()).throw(OSError(errno.EIO, 'Simulated higher ancestor failure'))
        if p in legacy_store.base_dir.parents
        else real_fsync_dir(p),
    )
    legacy_new_entry = legacy_store.append(
        'proj_legacy_new',
        actor=Actor.user(),
        entry_type='author_note',
        summary='New record syncs base_dir only.',
    )
    assert legacy_new_entry.seq == 1
    assert (legacy_store.base_dir / 'proj_legacy_new' / store_mod.DIR_READY_FILENAME).exists()

    # First conversation import on a pre-upgrade store still requires destination ancestor durability
    # (so even a restored pre-upgrade library cannot acknowledge an import before syncing ancestors).
    with pytest.raises(OSError, match='Simulated higher ancestor failure'):
        legacy_store.import_conversation(ag_src, title='Legacy First Import Blocked')
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
    assert legacy_store.import_conversation(ag_src, title='Legacy First Import Ready')['already_imported'] is False
    assert (legacy_store.base_dir / store_mod.DIR_READY_FILENAME).exists()

    # Empty directories or symlinked head.json are NEVER treated as completed pre-upgrade stores.
    interrupted_sandbox = tmp_path / 'interrupted-empty-sandbox'
    interrupted_store = WorkRecordStore(interrupted_sandbox / 'empty-lib' / '.library' / 'work-records')
    (interrupted_store.base_dir / 'proj_empty').mkdir(parents=True)
    fake_head_target = tmp_path / 'fake-head-target.json'
    fake_head_target.write_text('{}\n', encoding='utf-8')
    (interrupted_store.base_dir / 'proj_empty' / store_mod.HEAD_FILENAME).symlink_to(fake_head_target)
    monkeypatch.setattr(
        store_mod,
        '_fsync_dir',
        lambda p: (_ for _ in ()).throw(OSError(errno.EIO, 'Simulated interrupted ancestor failure'))
        if p == interrupted_sandbox
        else real_fsync_dir(p),
    )
    with pytest.raises(OSError, match='Simulated interrupted ancestor failure'):
        interrupted_store.append('proj_other', actor=Actor.user(), entry_type='author_note', summary='Must fail closed.')
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)

    # Symlinked setup marker fails closed as a non-ordinary file.
    sym_marker_store = WorkRecordStore(tmp_path / 'sym-marker-records')
    sym_marker_store.base_dir.mkdir(parents=True)
    dummy_marker = tmp_path / 'dummy-marker-target'
    dummy_marker.write_text('1\n', encoding='utf-8')
    (sym_marker_store.base_dir / store_mod.DIR_READY_FILENAME).symlink_to(dummy_marker)
    with pytest.raises(ValueError, match='setup marker must be an ordinary file'):
        sym_marker_store.append('proj_sym_marker', actor=Actor.user(), entry_type='author_note', summary='Blocked.')

    # 4. Excessively nested meta.json (< 1 MiB) reports conversation_archive_corrupt instead of crashing with RecursionError.
    nest_store = WorkRecordStore(tmp_path / 'nest-meta-records')
    nest_ok = nest_store.import_conversation(ag_src, title='Healthy Sibling')['conversation']['conversation_id']
    nest_bad = nest_store.import_conversation(cx_src, title='Deep Meta Target')['conversation']['conversation_id']
    nest_store.link_conversation(nest_bad, ['proj_nest'])
    bad_meta_path = nest_store.base_dir / CONVERSATIONS_DIRNAME / nest_bad / CONVERSATION_META_FILENAME
    bad_meta_path.write_text('[' * 2000 + '1' + ']' * 2000 + '\n', encoding='utf-8')

    meta_only_rows = nest_store.list_conversations(verify_content=False)
    by_id = {row['conversation_id']: row for row in meta_only_rows}
    assert by_id[nest_ok]['integrity_status'] == 'unverified'
    assert by_id[nest_bad]['integrity_valid'] is False
    assert by_id[nest_bad]['integrity_status'] == 'corrupt'

    full_rows = nest_store.list_conversations(verify_content=True)
    by_id_full = {row['conversation_id']: row for row in full_rows}
    assert by_id_full[nest_ok]['integrity_valid'] is True
    assert by_id_full[nest_bad]['integrity_valid'] is False
    assert nest_store.verify('proj_nest').valid is False

    # 5. Case-variant record IDs reject cleanly on case-insensitive volumes without hanging,
    #    AND concurrent link/unlink calls acquire locks in one case-insensitive-safe global order!
    case_store = WorkRecordStore(tmp_path / 'case-records')
    case_cid = case_store.import_conversation(ag_src, title='Case Guard Chat')['conversation']['conversation_id']
    monkeypatch.setattr(store_mod, '_is_case_insensitive_volume', lambda _path: True)
    with pytest.raises(ValueError, match='same record directory'):
        case_store.link_conversation(case_cid, ['Paper', 'paper'])
    assert not (case_store.base_dir / 'Paper').exists()
    monkeypatch.undo()
    # Verify global lock order matches physical directories across mixed-case spellings for BOTH link and unlink.
    real_write_lock = WorkRecordStore._write_lock
    acquired_order: list[str] = []

    def record_lock_order(self, target_dir: Path, label: str = 'Work-record directory', *, held_lock_inodes=None):
        acquired_order.append(target_dir.name)
        return real_write_lock(self, target_dir, label=label, held_lock_inodes=held_lock_inodes)

    case_store2 = WorkRecordStore(tmp_path / 'case-records-2')
    case_cid2 = case_store2.import_conversation(cx_src, title='Case Guard Chat 2')['conversation']['conversation_id']
    monkeypatch.setattr(WorkRecordStore, '_write_lock', record_lock_order)
    case_store.link_conversation(case_cid, ['Beta', 'alpha'])
    assert [name.casefold() for name in acquired_order] == ['alpha', 'beta']
    acquired_order.clear()
    case_store2.link_conversation(case_cid2, ['Alpha', 'beta'])
    assert [name.casefold() for name in acquired_order] == ['alpha', 'beta']
    acquired_order.clear()
    case_store.unlink_conversation(case_cid, ['Beta', 'alpha'])
    assert [name.casefold() for name in acquired_order] == ['alpha', 'beta']
    acquired_order.clear()
    case_store2.unlink_conversation(case_cid2, ['Alpha', 'beta'])
    assert [name.casefold() for name in acquired_order] == ['alpha', 'beta']
    monkeypatch.setattr(WorkRecordStore, '_write_lock', real_write_lock)

    # 6. Partial multi-record error reports committed_durability_uncertain, pending_cleanup_uncertain (both Phase 1
    #    staging rollback failure AND Phase 2 commit failure), and web routes handle PartialWorkRecordOperationError
    #    with HTTP 500 reload-before-retry guidance instead of generic 500 or false 200 success.
    pstat_store = WorkRecordStore(tmp_path / 'pstat-records')
    pstat_cid = pstat_store.import_conversation(ag_src, title='Partial Status Accuracy')['conversation']['conversation_id']
    # 6a. Phase 1 staging rollback failure reports target A as pending_cleanup_uncertain.
    rb_dir_a = pstat_store.base_dir / 'proj_rb_a'
    rb_dir_b = pstat_store.base_dir / 'proj_rb_b'
    real_atomic_write = store_mod._atomic_write_json

    def fail_stage_b(path: Path, payload: dict, *, on_replaced=None):
        if path.parent == rb_dir_b and path.name == PENDING_FILENAME:
            raise OSError(errno.EIO, 'Simulated Phase 1 staging failure on B')
        return real_atomic_write(path, payload, on_replaced=on_replaced)

    def fail_rollback_a_sync(path: Path):
        if path == rb_dir_a and not (rb_dir_a / PENDING_FILENAME).exists():
            raise OSError(errno.EIO, 'Simulated Phase 1 rollback sync failure on A')
        return real_fsync_dir(path)

    # First verify clean rollback still raises the original OSError unchanged.
    monkeypatch.setattr(store_mod, '_atomic_write_json', fail_stage_b)
    with pytest.raises(OSError, match='Simulated Phase 1 staging failure on B') as clean_rb_exc:
        pstat_store.link_conversation(pstat_cid, ['proj_rb_a', 'proj_rb_b', 'proj_rb_c'])
    assert not isinstance(clean_rb_exc.value, PartialWorkRecordOperationError)
    assert not (rb_dir_a / PENDING_FILENAME).exists()

    # Now fail rollback confirmation on A: must raise PartialWorkRecordOperationError naming A pending_cleanup_uncertain!
    monkeypatch.setattr(store_mod, '_fsync_dir', fail_rollback_a_sync)
    with pytest.raises(PartialWorkRecordOperationError) as rb_exc:
        pstat_store.link_conversation(pstat_cid, ['proj_rb_a', 'proj_rb_b', 'proj_rb_c'])
    monkeypatch.setattr(store_mod, '_atomic_write_json', real_atomic_write)
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
    assert rb_exc.value.committed_record_ids == []
    assert rb_exc.value.failed_record_id == 'proj_rb_b'
    assert rb_exc.value.failed_status == 'failed_staging'
    assert rb_exc.value.uncertain_record_ids == ['proj_rb_a']
    assert rb_exc.value.unstarted_record_ids == ['proj_rb_c']
    assert rb_exc.value.target_statuses == {
        'proj_rb_a': 'pending_cleanup_uncertain',
        'proj_rb_b': 'failed_staging',
        'proj_rb_c': 'unstarted',
    }

    # 6b. Phase 2 final dir sync failure + remaining target cleanup failure.
    dir_b = pstat_store.base_dir / 'proj_pstat_b'
    dir_c = pstat_store.base_dir / 'proj_pstat_c'
    fail_post_unlink = False

    def fail_b_final_sync_and_c_cleanup(path: Path):
        nonlocal fail_post_unlink
        if (
            path == dir_b
            and not fail_post_unlink
            and (dir_b / store_mod.HEAD_FILENAME).exists()
            and not (dir_b / PENDING_FILENAME).exists()
        ):
            fail_post_unlink = True
            raise OSError(errno.EIO, 'Simulated final dir sync failure on B')
        if fail_post_unlink and path == dir_c:
            raise OSError(errno.EIO, 'Simulated cleanup dir sync failure on C')
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_b_final_sync_and_c_cleanup)
    with pytest.raises(PartialWorkRecordOperationError) as pstat_exc:
        pstat_store.link_conversation(pstat_cid, ['proj_pstat_a', 'proj_pstat_b', 'proj_pstat_c'])
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)

    assert pstat_exc.value.committed_record_ids == ['proj_pstat_a']
    assert pstat_exc.value.failed_record_id == 'proj_pstat_b'
    assert pstat_exc.value.failed_status == 'committed_durability_uncertain'
    assert pstat_exc.value.unstarted_record_ids == []
    assert pstat_exc.value.uncertain_record_ids == ['proj_pstat_c']
    assert pstat_exc.value.target_statuses == {
        'proj_pstat_a': 'committed',
        'proj_pstat_b': 'committed_durability_uncertain',
        'proj_pstat_c': 'pending_cleanup_uncertain',
    }
    resumed_pstat = pstat_store.link_conversation(
        pstat_cid,
        ['proj_pstat_a', 'proj_pstat_b', 'proj_pstat_c'],
        resume=True,
    )
    assert resumed_pstat['linked_record_ids'] == ['proj_pstat_c']
    assert resumed_pstat['already_linked_record_ids'] == ['proj_pstat_a', 'proj_pstat_b']

    # 6c. First target failing BEFORE appending in Phase 2 (retaining pending.json) MUST raise
    #     PartialWorkRecordOperationError preserving the underlying OSError as __cause__,
    #     AND partial resume statuses MUST include already_linked / already_unlinked targets
    #     without adding them to committed_record_ids!
    real_open_ordinary = store_mod._open_ordinary_file

    def fail_first_target_open(path: Path, flags: int, label: str, *, mode: int = 0o600) -> int:
        if path.name == LOG_FILENAME and path.parent.name == 'proj_first_a' and (flags & os.O_APPEND):
            raise OSError(errno.EIO, 'Simulated first-target log open failure')
        return real_open_ordinary(path, flags, label, mode=mode)

    monkeypatch.setattr(store_mod, '_open_ordinary_file', fail_first_target_open)
    with pytest.raises(PartialWorkRecordOperationError) as first_fail_exc:
        pstat_store.link_conversation(pstat_cid, ['proj_first_a', 'proj_first_b'], note="Primary 'harbor' note")
    monkeypatch.setattr(store_mod, '_open_ordinary_file', real_open_ordinary)
    assert isinstance(first_fail_exc.value.__cause__, OSError)
    assert first_fail_exc.value.conversation_id == pstat_cid
    assert first_fail_exc.value.committed_record_ids == []
    assert first_fail_exc.value.failed_record_id == 'proj_first_a'
    assert first_fail_exc.value.failed_status == 'failed_pending_recovery'
    assert first_fail_exc.value.unstarted_record_ids == ['proj_first_b']
    assert first_fail_exc.value.target_statuses == {
        'proj_first_a': 'failed_pending_recovery',
        'proj_first_b': 'unstarted',
    }
    assert (pstat_store.base_dir / 'proj_first_a' / PENDING_FILENAME).exists()
    assert not (pstat_store.base_dir / 'proj_first_b' / PENDING_FILENAME).exists()
    assert f'CLI: library work-record link-conversation --conversation {pstat_cid}' in str(first_fail_exc.value)
    assert "--note='Primary '\"'\"'harbor'\"'\"' note'" in str(first_fail_exc.value)

    # Partial resume across [A (already_linked), B (commits), C (fails), D (cleared)]:
    pstat_store.link_conversation(pstat_cid, ['proj_res_a'])

    def fail_res_c_open(path: Path, flags: int, label: str, *, mode: int = 0o600) -> int:
        if path.name == LOG_FILENAME and path.parent.name == 'proj_res_c' and (flags & os.O_APPEND):
            raise OSError(errno.EIO, 'Simulated resume failure on C')
        return real_open_ordinary(path, flags, label, mode=mode)

    monkeypatch.setattr(store_mod, '_open_ordinary_file', fail_res_c_open)
    with pytest.raises(PartialWorkRecordOperationError) as res_part_exc:
        pstat_store.link_conversation(
            pstat_cid,
            ['proj_res_a', 'proj_res_b', 'proj_res_c', 'proj_res_d'],
            resume=True,
        )
    monkeypatch.setattr(store_mod, '_open_ordinary_file', real_open_ordinary)
    assert res_part_exc.value.committed_record_ids == ['proj_res_b']
    assert res_part_exc.value.failed_record_id == 'proj_res_c'
    assert res_part_exc.value.unstarted_record_ids == ['proj_res_d']
    assert res_part_exc.value.target_statuses == {
        'proj_res_a': 'already_linked',
        'proj_res_b': 'committed',
        'proj_res_c': 'failed_pending_recovery',
        'proj_res_d': 'unstarted',
    }

    # Phase 1 staging rollback uncertainty during resume ALSO preserves already_linked statuses!
    rb_res_b_dir = pstat_store.base_dir / 'proj_rbr_b'
    rb_res_c_dir = pstat_store.base_dir / 'proj_rbr_c'
    pstat_store.link_conversation(pstat_cid, ['proj_rbr_a'])
    rbr_stage_c_failed = False

    def fail_rbr_stage_c(path: Path, payload: dict, *, on_replaced=None):
        nonlocal rbr_stage_c_failed
        if path.parent == rb_res_c_dir and path.name == PENDING_FILENAME:
            rbr_stage_c_failed = True
            raise OSError(errno.EIO, 'Simulated resume Phase 1 staging failure on C')
        return real_atomic_write(path, payload, on_replaced=on_replaced)

    def fail_rbr_rollback_b(path: Path):
        if rbr_stage_c_failed and path == rb_res_b_dir and not (rb_res_b_dir / PENDING_FILENAME).exists():
            raise OSError(errno.EIO, 'Simulated resume Phase 1 rollback sync failure on B')
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_atomic_write_json', fail_rbr_stage_c)
    monkeypatch.setattr(store_mod, '_fsync_dir', fail_rbr_rollback_b)
    with pytest.raises(PartialWorkRecordOperationError) as rbr_exc:
        pstat_store.link_conversation(
            pstat_cid,
            ['proj_rbr_a', 'proj_rbr_b', 'proj_rbr_c'],
            resume=True,
        )
    monkeypatch.setattr(store_mod, '_atomic_write_json', real_atomic_write)
    monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
    assert rbr_exc.value.committed_record_ids == []
    assert rbr_exc.value.target_statuses == {
        'proj_rbr_a': 'already_linked',
        'proj_rbr_b': 'pending_cleanup_uncertain',
        'proj_rbr_c': 'failed_staging',
    }

    # 7. Partial multi-project import recovery binds strictly to the original archived conversation_id
    #    via runnable `library --root=... work-record link-conversation --conversation <id> --project ... --note=... --resume`
    #    (NOT by re-reading a mutable transcript file via import-conversation --resume!), preserves a non-default
    #    --root (including paths with spaces) without needing a separate root argument, and unlink preserves --reason.
    import shlex
    imp_cli_root = tmp_path / 'cli import resume books'
    decoy_root = tmp_path / 'wrong-default-library'
    monkeypatch.setenv('LIBRARY_ROOT', str(decoy_root))
    imp_course = _run_cli(imp_cli_root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Import Resume Seminar')
    ip1 = _run_cli(imp_cli_root, 'project', 'create', '--title', 'Import Proj 1', '--course', imp_course['id'])
    ip2 = _run_cli(imp_cli_root, 'project', 'create', '--title', 'Import Proj 2', '--course', imp_course['id'])
    ip_ids = sorted([ip1['id'], ip2['id']])
    growing_src = tmp_path / 'growing_transcript.jsonl'
    growing_src.write_bytes(ag_src.read_bytes())

    def fail_second_import_link(path: Path, flags: int, label: str, *, mode: int = 0o600) -> int:
        if path.name == LOG_FILENAME and path.parent.name == ip_ids[1] and (flags & os.O_APPEND):
            raise OSError(errno.EIO, 'Simulated partial import link failure')
        return real_open_ordinary(path, flags, label, mode=mode)

    def _run_printed_cli_hint(err_text: str) -> dict:
        prefix = 'CLI: '
        start = err_text.index(prefix) + len(prefix)
        cmd_str = err_text[start:].rstrip(').')
        tokens = shlex.split(cmd_str)
        assert tokens[0] == 'library'
        return cli_run(cli_parser().parse_args(tokens[1:]))

    link_note_text = '- primary seminar chat (draft 1)'
    monkeypatch.setattr(store_mod, '_open_ordinary_file', fail_second_import_link)
    with pytest.raises(PartialWorkRecordOperationError) as imp_part_exc:
        _run_cli(
            imp_cli_root,
            'work-record',
            'import-conversation',
            '--file',
            str(growing_src),
            '--project',
            ip_ids[0],
            '--project',
            ip_ids[1],
            f'--note={link_note_text}',
        )
    monkeypatch.setattr(store_mod, '_open_ordinary_file', real_open_ordinary)
    orig_cid = imp_part_exc.value.conversation_id
    err_hint_text = str(imp_part_exc.value)
    expected_root_flag = f'--root={shlex.quote(str(imp_cli_root.resolve()))}'
    assert f'CLI: library {expected_root_flag} work-record link-conversation --conversation {orig_cid}' in err_hint_text
    assert f'--project {ip_ids[0]}' in err_hint_text
    assert f'--project {ip_ids[1]}' in err_hint_text
    assert f'--note={shlex.quote(link_note_text)}' in err_hint_text

    # Mutate the source transcript on disk before recovery (snapshot V2!).
    with growing_src.open('a', encoding='utf-8') as f:
        f.write(
            '{"step_index":99,"type":"USER_INPUT","source":"USER_EXPLICIT","status":"DONE",'
            '"created_at":"2026-12-01T18:00:00Z","content":"Later follow-up turn in V2."}\n'
        )
    # import-conversation --resume is explicitly rejected so mutable files cannot silently switch snapshots!
    with pytest.raises(ValueError, match='link-conversation --conversation'):
        _run_cli(
            imp_cli_root,
            'work-record',
            'import-conversation',
            '--file',
            str(growing_src),
            '--project',
            ip_ids[0],
            '--project',
            ip_ids[1],
            '--resume',
        )
    with pytest.raises(ValueError, match='--resume'):
        _run_cli(imp_cli_root, 'work-record', 'show', ip_ids[0], '--resume')

    # Execute the EXACT emitted CLI command as-is (WITHOUT supplying --root separately, even while
    # LIBRARY_ROOT points to decoy_root!) to prove it resolves straight to imp_cli_root and preserves --note!
    resumed_link = _run_printed_cli_hint(err_hint_text)
    assert not decoy_root.exists()
    assert resumed_link['linked_project_ids'] == [ip_ids[1]]
    assert resumed_link['already_linked_project_ids'] == [ip_ids[0]]
    imp_lib_check = Library(imp_cli_root)
    for pid in ip_ids:
        rec_snap = get_project_work_record(imp_lib_check, pid)
        assert [c['conversation_id'] for c in rec_snap['linked_conversations']] == [orig_cid]
        assert rec_snap['linked_conversations'][0]['note'] == link_note_text

    # Also verify partial unlink CLI hint preserves --root and --reason and is directly runnable as-is!
    unlink_reason_text = '- moved to separate anthology'
    monkeypatch.setattr(store_mod, '_open_ordinary_file', fail_second_import_link)
    with pytest.raises(PartialWorkRecordOperationError) as unlink_part_exc:
        _run_cli(
            imp_cli_root,
            'work-record',
            'unlink-conversation',
            '--conversation',
            orig_cid,
            '--project',
            ip_ids[0],
            '--project',
            ip_ids[1],
            f'--reason={unlink_reason_text}',
        )
    monkeypatch.setattr(store_mod, '_open_ordinary_file', real_open_ordinary)
    unlink_hint_text = str(unlink_part_exc.value)
    assert f'CLI: library {expected_root_flag} work-record unlink-conversation --conversation {orig_cid}' in unlink_hint_text
    assert f'--reason={shlex.quote(unlink_reason_text)}' in unlink_hint_text
    resumed_unlink = _run_printed_cli_hint(unlink_hint_text)
    assert not decoy_root.exists()
    assert resumed_unlink['unlinked_record_ids' if 'unlinked_record_ids' in resumed_unlink else 'unlinked_project_ids'] == [ip_ids[1]]
    assert resumed_unlink['already_unlinked_project_ids'] == [ip_ids[0]]
    ip2_entries = work_record_store(imp_lib_check).entries(ip_ids[1])
    assert ip2_entries[-1].entry_type == 'conversation_unlinked'
    assert ip2_entries[-1].details['reason'] == unlink_reason_text

    # Also verify agent-attributed AND custom user-attributed partial link failures raise
    # PartialWorkRecordOperationError (never AttributeError) with runnable --root + --actor-* CLI hints!
    agent_actor = Actor.agent('Codex Helper', actor_id='codex-1')
    monkeypatch.setattr(store_mod, '_open_ordinary_file', fail_second_import_link)
    with pytest.raises(PartialWorkRecordOperationError) as agent_part_exc:
        work_record_store(imp_lib_check).link_conversation(
            orig_cid,
            ip_ids,
            note='agent partial link',
            actor=agent_actor,
        )
    monkeypatch.setattr(store_mod, '_open_ordinary_file', real_open_ordinary)
    agent_hint = str(agent_part_exc.value)
    assert expected_root_flag in agent_hint
    assert '--actor-kind agent' in agent_hint
    assert "--actor-name='Codex Helper'" in agent_hint
    assert '--actor-id=codex-1' in agent_hint
    resumed_agent = _run_printed_cli_hint(agent_hint)
    assert not decoy_root.exists()
    assert resumed_agent['linked_project_ids'] == [ip_ids[1]]
    assert resumed_agent['already_linked_project_ids'] == [ip_ids[0]]
    agent_entry = work_record_store(imp_lib_check).entries(ip_ids[1])[-1]
    assert agent_entry.actor == agent_actor

    # Custom non-default user actor on partial unlink preserves --root, --actor-name, and --actor-id too.
    custom_user = Actor.user(name='Lead Researcher', actor_id='researcher-2')
    monkeypatch.setattr(store_mod, '_open_ordinary_file', fail_second_import_link)
    with pytest.raises(PartialWorkRecordOperationError) as user_part_exc:
        work_record_store(imp_lib_check).unlink_conversation(
            orig_cid,
            ip_ids,
            reason='reorganizing projects',
            actor=custom_user,
        )
    monkeypatch.setattr(store_mod, '_open_ordinary_file', real_open_ordinary)
    user_hint = str(user_part_exc.value)
    assert expected_root_flag in user_hint
    assert '--actor-kind' not in user_hint
    assert "--actor-name='Lead Researcher'" in user_hint
    assert '--actor-id=researcher-2' in user_hint
    resumed_custom_user = _run_printed_cli_hint(user_hint)
    assert not decoy_root.exists()
    assert resumed_custom_user['unlinked_project_ids'] == [ip_ids[1]]
    assert resumed_custom_user['already_unlinked_project_ids'] == [ip_ids[0]]
    cu_entry = work_record_store(imp_lib_check).entries(ip_ids[1])[-1]
    assert cu_entry.actor == custom_user

    # Ordinary import-conversation (no --resume) still archives updated V2 cleanly as a separate snapshot!
    v2_imp = _run_cli(imp_cli_root, 'work-record', 'import-conversation', '--file', str(growing_src))
    assert v2_imp['already_imported'] is False
    assert v2_imp['conversation']['conversation_id'] != orig_cid

    # 8. Both conversation list GET routes return HTTP 400 JSON UiError on invalid archive state while preserving 404
    #    for unknown projects; AND single-project web link/unlink catches PartialWorkRecordOperationError with HTTP 500
    #    warning the user to reload and check current linked conversations before retrying.
    bad_list_root = tmp_path / 'bad-list-api-books'
    bad_list_lib = Library(bad_list_root)
    bl_course = _run_cli(bad_list_root, 'course', 'create', '--term', 'Spring 2027', '--title', 'List Error Seminar')
    bl_proj = _run_cli(bad_list_root, 'project', 'create', '--title', 'List Error Proj', '--course', bl_course['id'])
    bl_store = work_record_store(bad_list_lib)
    bl_cid = import_work_record_conversation(bad_list_lib, ag_src, title='Uncertain Web Commit')['conversation']['conversation_id']
    bl_rec_dir = bl_store.base_dir / bl_proj['id']
    uncertain_triggered = False

    def fail_web_final_sync(path: Path):
        nonlocal uncertain_triggered
        if (
            path == bl_rec_dir
            and not uncertain_triggered
            and (bl_rec_dir / store_mod.HEAD_FILENAME).exists()
            and not (bl_rec_dir / PENDING_FILENAME).exists()
        ):
            uncertain_triggered = True
            raise OSError(errno.EIO, 'Simulated web final dir sync failure')
        return real_fsync_dir(path)

    with TestClient(create_app(bad_list_lib), base_url='http://localhost') as client:
        tok = client.get('/api/ui/bootstrap').json()['csrf']
        monkeypatch.setattr(store_mod, '_fsync_dir', fail_web_final_sync)
        r_uncertain = client.post(
            f'/api/ui/projects/{bl_proj["id"]}/work-record/conversations/link',
            headers={'Origin': 'http://localhost', 'X-CSRF-Token': tok},
            json={'fields': {'conversation_id': bl_cid}},
        )
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert uncertain_triggered is True
        assert r_uncertain.status_code == 500
        err_msg = r_uncertain.json()['error']
        assert 'may already be visible' in err_msg
        assert 'Reload the page' in err_msg
        assert str(bad_list_root) not in err_msg
        # Also verify unprefixed HTML route returns HTTP 500 text/html with reload-before-retry guidance on unlink!
        uncertain_unlink_triggered = False

        def fail_web_unlink_final_sync(path: Path):
            nonlocal uncertain_unlink_triggered
            if (
                path == bl_rec_dir
                and not uncertain_unlink_triggered
                and (bl_rec_dir / store_mod.HEAD_FILENAME).exists()
                and not (bl_rec_dir / PENDING_FILENAME).exists()
            ):
                uncertain_unlink_triggered = True
                raise OSError(errno.EIO, 'Simulated unprefixed web final dir sync failure')
            return real_fsync_dir(path)

        monkeypatch.setattr(store_mod, '_fsync_dir', fail_web_unlink_final_sync)
        r_uncertain_html = client.post(
            f'/projects/{bl_proj["id"]}/work-record/conversations/unlink',
            headers={'Origin': 'http://localhost'},
            data={'csrf': tok, 'conversation_id': bl_cid},
        )
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert uncertain_unlink_triggered is True
        assert r_uncertain_html.status_code == 500
        assert 'text/html' in r_uncertain_html.headers['content-type']
        assert 'may already be visible' in r_uncertain_html.text
        assert 'Reload the page' in r_uncertain_html.text
        assert str(bad_list_root) not in r_uncertain_html.text

    # Replace _conversations with a regular file to verify GET list routes return HTTP 400.
    shutil.rmtree(bl_store.base_dir / CONVERSATIONS_DIRNAME)
    (bl_store.base_dir / CONVERSATIONS_DIRNAME).write_text('not a directory\n', encoding='utf-8')
    with TestClient(create_app(bad_list_lib), base_url='http://localhost') as client:
        r_all = client.get('/api/work-record/conversations')
        assert r_all.status_code == 400
        assert 'ordinary directory' in r_all.json()['error']
        r_proj = client.get(f'/api/projects/{bl_proj["id"]}/work-record/conversations')
        assert r_proj.status_code == 400
        assert 'ordinary directory' in r_proj.json()['error']
        r_missing = client.get('/api/projects/proj_missing_999/work-record/conversations')
        assert r_missing.status_code == 404

    # 9. Single project-chain observation in get_project_work_record & list_work_record_conversations(project_id=...)
    #    prevents contradictory available_conversations vs linked_projects when links mutate between calls;
    #    AND inspect() reads each active linked transcript.jsonl ONCE (reusing verified archive results).
    obs_root = tmp_path / 'single-obs-books'
    obs_lib = Library(obs_root)
    obs_course = _run_cli(obs_root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Single Obs Seminar')
    obs_proj = _run_cli(obs_root, 'project', 'create', '--title', 'Single Obs Proj', '--course', obs_course['id'])
    obs_c1 = import_work_record_conversation(obs_lib, ag_src, title='Obs Chat 1')['conversation']['conversation_id']
    obs_c2 = import_work_record_conversation(obs_lib, cx_src, title='Obs Chat 2')['conversation']['conversation_id']
    obs_store = work_record_store(obs_lib)

    # Simulate another client linking obs_c1 to obs_proj RIGHT AFTER inspect() returns!
    real_inspect = WorkRecordStore.inspect
    linked_midflight = False

    def link_during_snapshot(self, record_id: str):
        nonlocal linked_midflight
        res = real_inspect(self, record_id)
        if not linked_midflight and record_id == obs_proj['id']:
            linked_midflight = True
            self.link_conversation(obs_c1, [obs_proj['id']])
        return res

    monkeypatch.setattr(WorkRecordStore, 'inspect', link_during_snapshot)
    snap_obs = get_project_work_record(obs_lib, obs_proj['id'])
    monkeypatch.setattr(WorkRecordStore, 'inspect', real_inspect)
    assert linked_midflight is True
    # Because the snapshot used ONE observation of obs_proj (before the concurrent link), linked_conversations
    # is empty, available_conversations contains exactly {obs_c1, obs_c2}, and obs_proj does NOT appear in
    # linked_projects on any row in available_conversations!
    assert snap_obs['linked_conversations'] == []
    assert {row['conversation_id'] for row in snap_obs['available_conversations']} == {obs_c1, obs_c2}
    for row in snap_obs['available_conversations']:
        assert all(p['project_id'] != obs_proj['id'] for p in row.get('linked_projects', []))

    # Also verify inspect() reads each active linked transcript.jsonl exactly ONCE (no double hashing).
    obs_store.link_conversation(obs_c2, [obs_proj['id']])
    raw_reads: list[str] = []
    real_read_ordinary = store_mod._read_ordinary_bytes

    def count_raw_reads(path: Path, label: str, **kwargs):
        if path.name == CONVERSATION_RAW_FILENAME:
            raw_reads.append(path.parent.name)
        return real_read_ordinary(path, label, **kwargs)

    monkeypatch.setattr(store_mod, '_read_ordinary_bytes', count_raw_reads)
    inspected_once = obs_store.inspect(obs_proj['id'])
    monkeypatch.setattr(store_mod, '_read_ordinary_bytes', real_read_ordinary)
    assert inspected_once['verification']['valid'] is True
    assert sorted(raw_reads) == sorted([obs_c1, obs_c2])
    assert len(raw_reads) == 2

    # Also confirm list_work_record_conversations(project_id=...) stays consistent under mid-flight unlink.
    unlinked_midflight = False

    def unlink_during_list(self, record_id: str):
        nonlocal unlinked_midflight
        res = real_inspect(self, record_id)
        if not unlinked_midflight and record_id == obs_proj['id']:
            unlinked_midflight = True
            self.unlink_conversation(obs_c1, [obs_proj['id']])
        return res

    monkeypatch.setattr(WorkRecordStore, 'inspect', unlink_during_list)
    listed_obs = list_work_record_conversations(obs_lib, project_id=obs_proj['id'])
    monkeypatch.setattr(WorkRecordStore, 'inspect', real_inspect)
    assert unlinked_midflight is True
    assert {row['conversation_id'] for row in listed_obs['linked_conversations']} == {obs_c1, obs_c2}
    assert listed_obs['available_conversations'] == []


def test_conversation_recovery_errors_surface_partial_statuses_resume_hints_and_web_500(
    tmp_path, monkeypatch
):
    """Verify link/unlink recovery failures wrap into PartialWorkRecordOperationError with statuses, resume hints, and web 500 guidance."""
    import errno
    from book_library.work_record import PartialWorkRecordOperationError, WorkRecordIntegrityError
    from book_library.work_record import store as store_mod
    from book_library.work_records import import_work_record_conversation, work_record_store

    real_atomic_write = store_mod._atomic_write_json
    real_fsync_dir = store_mod._fsync_dir

    ag_src = _synthetic_antigravity_transcript(tmp_path / 'recovery_partial_ag.jsonl')
    store = WorkRecordStore(tmp_path / 'rec-store' / '.library' / 'work-records', cli_root=tmp_path / 'rec-store')
    cid = store.import_conversation(ag_src, fmt='antigravity', title='Recovery Partial Chat')['conversation']['conversation_id']

    def _stage_interrupted_append(target_store: WorkRecordStore, rid: str, summary: str) -> None:
        """Create a real interrupted pending.json with entry in entries.jsonl and stale/absent head.json."""
        rec_dir = target_store.base_dir / rid

        def fail_head_write(path: Path, payload, **kwargs):
            if path == rec_dir / store_mod.HEAD_FILENAME:
                raise OSError(errno.EIO, 'Simulated crash before head write')
            return real_atomic_write(path, payload, **kwargs)

        monkeypatch.setattr(store_mod, '_atomic_write_json', fail_head_write)
        try:
            with pytest.raises(OSError, match='Simulated crash before head write'):
                target_store.append(rid, actor=Actor.user(), entry_type='author_note', summary=summary)
        finally:
            monkeypatch.setattr(store_mod, '_atomic_write_json', real_atomic_write)
        assert (rec_dir / PENDING_FILENAME).exists()

    def _stage_interrupted_conv_op(
        target_store: WorkRecordStore,
        action: str,
        conv_id: str,
        rids: list[str],
        fail_rid: str,
    ) -> None:
        """Leave a real interrupted link/unlink pending.json (log written, head stale) on ``fail_rid``."""
        fail_dir = target_store.base_dir / fail_rid

        def fail_head_write(path: Path, payload, **kwargs):
            if path == fail_dir / store_mod.HEAD_FILENAME:
                raise OSError(errno.EIO, f'Simulated head crash on {fail_rid}')
            return real_atomic_write(path, payload, **kwargs)

        monkeypatch.setattr(store_mod, '_atomic_write_json', fail_head_write)
        try:
            with pytest.raises(PartialWorkRecordOperationError):
                if action == 'link':
                    target_store.link_conversation(conv_id, rids)
                else:
                    target_store.unlink_conversation(conv_id, rids)
        finally:
            monkeypatch.setattr(store_mod, '_atomic_write_json', real_atomic_write)
        assert (fail_dir / PENDING_FILENAME).exists()

    # 1. Single-target link_conversation: _recover_pending_unlocked updates head.json and removes pending.json,
    #    then fails final _fsync_dir -> PartialWorkRecordOperationError with committed_durability_uncertain,
    #    redacted strerror (no path leak), and runnable --resume CLI hint preserving --note.
    _stage_interrupted_append(store, 'proj_single_link', 'Pending note before link.')
    single_link_dir = store.base_dir / 'proj_single_link'
    single_link_fired = False

    def fail_single_link_recovery_sync(path: Path):
        nonlocal single_link_fired
        if (
            path == single_link_dir
            and not single_link_fired
            and (single_link_dir / store_mod.HEAD_FILENAME).exists()
            and not (single_link_dir / PENDING_FILENAME).exists()
        ):
            single_link_fired = True
            raise OSError(errno.EIO, 'Simulated recovery dir sync failure', '/private/leaked/single_link')
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_single_link_recovery_sync)
    try:
        with pytest.raises(PartialWorkRecordOperationError) as sl_exc:
            store.link_conversation(cid, ['proj_single_link'], note='Single link note')
    finally:
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
    assert single_link_fired is True
    assert isinstance(sl_exc.value.__cause__, OSError)
    assert sl_exc.value.action == 'link'
    assert sl_exc.value.conversation_id == cid
    assert sl_exc.value.failed_record_id == 'proj_single_link'
    assert sl_exc.value.failed_status == 'committed_durability_uncertain'
    assert sl_exc.value.target_statuses == {'proj_single_link': 'committed_durability_uncertain'}
    assert '/private/leaked/single_link' not in str(sl_exc.value)
    assert 'Simulated recovery dir sync failure' in str(sl_exc.value)
    assert f"work-record link-conversation --conversation {cid} --project proj_single_link --note='Single link note' --resume" in str(sl_exc.value)
    # Pre-unlink recovery failure reports failed_pending_recovery cleanly too.
    _stage_interrupted_append(store, 'proj_single_pre', 'Pending note pre-unlink.')
    single_pre_dir = store.base_dir / 'proj_single_pre'
    monkeypatch.setattr(
        store_mod,
        '_atomic_write_json',
        lambda path, payload, **kw: (_ for _ in ()).throw(OSError(errno.EIO, 'Simulated recovery head EIO'))
        if path == single_pre_dir / store_mod.HEAD_FILENAME
        else real_atomic_write(path, payload, **kw),
    )
    try:
        with pytest.raises(PartialWorkRecordOperationError) as sp_exc:
            store.link_conversation(cid, ['proj_single_pre'], note='Pre unlink note')
    finally:
        monkeypatch.setattr(store_mod, '_atomic_write_json', real_atomic_write)
    assert sp_exc.value.failed_status == 'failed_pending_recovery'
    assert sp_exc.value.target_statuses == {'proj_single_pre': 'failed_pending_recovery'}
    assert (single_pre_dir / PENDING_FILENAME).exists()

    # 2. Multi-target link_conversation(resume=True): proj_ml_a recovers cleanly (already_linked),
    #    proj_ml_b writes head + removes pending then fails final dir sync (committed_durability_uncertain),
    #    proj_ml_c is unstarted -> preserves all target statuses & retries cleanly with zero duplicates.
    _stage_interrupted_conv_op(store, 'link', cid, ['proj_ml_a'], 'proj_ml_a')
    _stage_interrupted_conv_op(store, 'link', cid, ['proj_ml_b'], 'proj_ml_b')
    ml_b_dir = store.base_dir / 'proj_ml_b'
    ml_b_fired = False

    def fail_ml_b_recovery_sync(path: Path):
        nonlocal ml_b_fired
        if (
            path == ml_b_dir
            and not ml_b_fired
            and (ml_b_dir / store_mod.HEAD_FILENAME).exists()
            and not (ml_b_dir / PENDING_FILENAME).exists()
        ):
            ml_b_fired = True
            raise OSError(errno.EIO, 'Simulated multi link B recovery sync failure')
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_ml_b_recovery_sync)
    try:
        with pytest.raises(PartialWorkRecordOperationError) as ml_exc:
            store.link_conversation(
                cid,
                ['proj_ml_a', 'proj_ml_b', 'proj_ml_c'],
                note='Multi recovery note',
                resume=True,
            )
    finally:
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
    assert ml_b_fired is True
    assert ml_exc.value.action == 'link'
    assert ml_exc.value.committed_record_ids == []
    assert ml_exc.value.failed_record_id == 'proj_ml_b'
    assert ml_exc.value.failed_status == 'committed_durability_uncertain'
    assert ml_exc.value.unstarted_record_ids == ['proj_ml_c']
    assert ml_exc.value.target_statuses == {
        'proj_ml_a': 'already_linked',
        'proj_ml_b': 'committed_durability_uncertain',
        'proj_ml_c': 'unstarted',
    }
    assert "already complete ['proj_ml_a']" in str(ml_exc.value)
    assert "--note='Multi recovery note'" in str(ml_exc.value)
    assert '--resume' in str(ml_exc.value)
    resumed_ml = store.link_conversation(
        cid,
        ['proj_ml_a', 'proj_ml_b', 'proj_ml_c'],
        note='Multi recovery note',
        resume=True,
    )
    assert resumed_ml['target_statuses'] == {
        'proj_ml_a': 'already_linked',
        'proj_ml_b': 'already_linked',
        'proj_ml_c': 'linked',
    }
    for rid in ('proj_ml_a', 'proj_ml_b', 'proj_ml_c'):
        linked_entries = [e for e in store.entries(rid) if e.entry_type == 'conversation_linked']
        assert len(linked_entries) == 1

    # Also verify earlier unrelated pending recovery ('recovered') + remaining target still holding pending ('pending_recovery').
    _stage_interrupted_append(store, 'proj_mix_a', 'Unrelated pending note A.')
    _stage_interrupted_append(store, 'proj_mix_b', 'Unrelated pending note B.')
    _stage_interrupted_append(store, 'proj_mix_c', 'Unrelated pending note C.')
    mix_b_dir = store.base_dir / 'proj_mix_b'
    monkeypatch.setattr(
        store_mod,
        '_atomic_write_json',
        lambda path, payload, **kw: (_ for _ in ()).throw(OSError(errno.EIO, 'Simulated mix B head EIO'))
        if path == mix_b_dir / store_mod.HEAD_FILENAME
        else real_atomic_write(path, payload, **kw),
    )
    try:
        with pytest.raises(PartialWorkRecordOperationError) as mix_exc:
            store.link_conversation(cid, ['proj_mix_a', 'proj_mix_b', 'proj_mix_c'])
    finally:
        monkeypatch.setattr(store_mod, '_atomic_write_json', real_atomic_write)
    assert mix_exc.value.target_statuses == {
        'proj_mix_a': 'recovered',
        'proj_mix_b': 'failed_pending_recovery',
        'proj_mix_c': 'pending_recovery',
    }
    assert mix_exc.value.unstarted_record_ids == []
    assert mix_exc.value.uncertain_record_ids == ['proj_mix_c']

    # 3. Multi-target unlink_conversation(resume=True): proj_ml_a recovers cleanly (already_unlinked),
    #    proj_ml_b updates head + removes pending then fails final dir sync (committed_durability_uncertain),
    #    proj_ml_c is unstarted -> preserves statuses, --reason, and retries cleanly with zero duplicates.
    _stage_interrupted_conv_op(store, 'unlink', cid, ['proj_ml_a'], 'proj_ml_a')
    _stage_interrupted_conv_op(store, 'unlink', cid, ['proj_ml_b'], 'proj_ml_b')
    ml_ub_fired = False

    def fail_ml_b_unlink_recovery_sync(path: Path):
        nonlocal ml_ub_fired
        if (
            path == ml_b_dir
            and not ml_ub_fired
            and (ml_b_dir / store_mod.HEAD_FILENAME).exists()
            and not (ml_b_dir / PENDING_FILENAME).exists()
        ):
            ml_ub_fired = True
            raise OSError(errno.EIO, 'Simulated multi unlink B recovery sync failure')
        return real_fsync_dir(path)

    monkeypatch.setattr(store_mod, '_fsync_dir', fail_ml_b_unlink_recovery_sync)
    try:
        with pytest.raises(PartialWorkRecordOperationError) as mu_exc:
            store.unlink_conversation(
                cid,
                ['proj_ml_a', 'proj_ml_b', 'proj_ml_c'],
                reason='Multi unlink reason',
                resume=True,
            )
    finally:
        monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
    assert ml_ub_fired is True
    assert mu_exc.value.action == 'unlink'
    assert mu_exc.value.failed_record_id == 'proj_ml_b'
    assert mu_exc.value.failed_status == 'committed_durability_uncertain'
    assert mu_exc.value.unstarted_record_ids == ['proj_ml_c']
    assert mu_exc.value.target_statuses == {
        'proj_ml_a': 'already_unlinked',
        'proj_ml_b': 'committed_durability_uncertain',
        'proj_ml_c': 'unstarted',
    }
    assert "already complete ['proj_ml_a']" in str(mu_exc.value)
    assert "--reason='Multi unlink reason'" in str(mu_exc.value)
    assert '--resume' in str(mu_exc.value)
    resumed_mu = store.unlink_conversation(
        cid,
        ['proj_ml_a', 'proj_ml_b', 'proj_ml_c'],
        reason='Multi unlink reason',
        resume=True,
    )
    assert resumed_mu['target_statuses'] == {
        'proj_ml_a': 'already_unlinked',
        'proj_ml_b': 'already_unlinked',
        'proj_ml_c': 'unlinked',
    }
    for rid in ('proj_ml_a', 'proj_ml_b', 'proj_ml_c'):
        unlinked_entries = [e for e in store.entries(rid) if e.entry_type == 'conversation_unlinked']
        assert len(unlinked_entries) == 1

    # 4. Integrity & validation errors (WorkRecordIntegrityError and ValueError) still propagate unchanged.
    store.link_conversation(cid, ['proj_val_check'])
    with pytest.raises(ValueError, match='already linked'):
        store.link_conversation(cid, ['proj_val_check'])
    tampered_log = store.base_dir / 'proj_val_check' / store_mod.LOG_FILENAME
    tampered_log.write_text(tampered_log.read_text(encoding='utf-8') + '{"corrupt": true}\n', encoding='utf-8')
    with pytest.raises(WorkRecordIntegrityError):
        store.unlink_conversation(cid, ['proj_val_check'])

    # 5. Web HTTP 500 handler surfaces committed_durability_uncertain reload guidance (not generic retry)
    #    for BOTH JSON /api/ui/.../link AND HTML /projects/.../unlink when pending recovery fails final dir sync.
    web_root = tmp_path / 'web-recovery-books'
    web_lib = Library(web_root)
    web_course = _run_cli(web_root, 'course', 'create', '--term', 'Spring 2027', '--title', 'Recovery Web Seminar')
    web_proj = _run_cli(web_root, 'project', 'create', '--title', 'Recovery Web Proj', '--course', web_course['id'])
    web_store = work_record_store(web_lib)
    web_cid = import_work_record_conversation(web_lib, ag_src, title='Web Recovery Chat')['conversation']['conversation_id']
    web_rec_dir = web_store.base_dir / web_proj['id']

    with TestClient(create_app(web_lib), base_url='http://localhost') as client:
        tok = client.get('/api/ui/bootstrap').json()['csrf']

        # 5a. Link route (/api/ui JSON) hitting recovery final-sync failure -> HTTP 500 with reload guidance.
        _stage_interrupted_append(web_store, web_proj['id'], 'Pending note before web link.')
        web_link_rec_fired = False

        def fail_web_link_recovery_sync(path: Path):
            nonlocal web_link_rec_fired
            if (
                path == web_rec_dir
                and not web_link_rec_fired
                and (web_rec_dir / store_mod.HEAD_FILENAME).exists()
                and not (web_rec_dir / PENDING_FILENAME).exists()
            ):
                web_link_rec_fired = True
                raise OSError(errno.EIO, 'Simulated web link recovery sync EIO')
            return real_fsync_dir(path)

        monkeypatch.setattr(store_mod, '_fsync_dir', fail_web_link_recovery_sync)
        try:
            r_web_link = client.post(
                f'/api/ui/projects/{web_proj["id"]}/work-record/conversations/link',
                headers={'Origin': 'http://localhost', 'X-CSRF-Token': tok},
                json={'fields': {'conversation_id': web_cid, 'note': 'Web link note'}},
            )
        finally:
            monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert web_link_rec_fired is True
        assert r_web_link.status_code == 500
        link_err = r_web_link.json()['error']
        assert 'may already be visible' in link_err
        assert 'final disk durability could not be confirmed' in link_err
        assert 'Reload the page' in link_err
        assert str(web_root) not in link_err
        # Recovery updated head and removed pending before link Phase 2 even started!
        assert not (web_rec_dir / PENDING_FILENAME).exists()
        assert web_store.entries(web_proj['id'])[-1].summary == 'Pending note before web link.'

        # Complete the link cleanly, then stage an interrupted note and hit recovery final-sync failure on HTML unlink.
        web_store.link_conversation(web_cid, [web_proj['id']])
        _stage_interrupted_append(web_store, web_proj['id'], 'Pending note before web unlink.')
        web_unlink_rec_fired = False

        def fail_web_unlink_recovery_sync(path: Path):
            nonlocal web_unlink_rec_fired
            if (
                path == web_rec_dir
                and not web_unlink_rec_fired
                and (web_rec_dir / store_mod.HEAD_FILENAME).exists()
                and not (web_rec_dir / PENDING_FILENAME).exists()
            ):
                web_unlink_rec_fired = True
                raise OSError(errno.EIO, 'Simulated web unlink recovery sync EIO')
            return real_fsync_dir(path)

        monkeypatch.setattr(store_mod, '_fsync_dir', fail_web_unlink_recovery_sync)
        try:
            r_web_unlink = client.post(
                f'/projects/{web_proj["id"]}/work-record/conversations/unlink',
                headers={'Origin': 'http://localhost'},
                data={'csrf': tok, 'conversation_id': web_cid, 'reason': 'Web unlink reason'},
            )
        finally:
            monkeypatch.setattr(store_mod, '_fsync_dir', real_fsync_dir)
        assert web_unlink_rec_fired is True
        assert r_web_unlink.status_code == 500
        assert 'text/html' in r_web_unlink.headers['content-type']
        assert 'may already be visible' in r_web_unlink.text
        assert 'final disk durability could not be confirmed' in r_web_unlink.text
        assert 'Reload the page' in r_web_unlink.text
        assert str(web_root) not in r_web_unlink.text
        assert not (web_rec_dir / PENDING_FILENAME).exists()
        assert web_store.entries(web_proj['id'])[-1].summary == 'Pending note before web unlink.'
