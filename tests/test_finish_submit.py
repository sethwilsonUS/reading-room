"""Tests for the guided, resumable per-project 'Finish and submit' flow.

All projects, courses, drafts, assistant chats, proofreading passes, and
work-record entries are 100% synthetic with zero live network or Keychain calls.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import re
import urllib.parse
import zipfile

from fastapi.testclient import TestClient
import pytest

from book_library import work_records
from book_library.ai_policy import PolicyConfigurationError
from book_library.finish_submit import (
    finish_submit_create_stamp,
    finish_submit_page_data,
    finish_submit_run_check,
    finish_submit_save_disclosure,
    finish_submit_seal_submission,
    finish_submit_state_path,
    finish_submit_update_step,
)
from book_library.service import Library
from book_library.web import create_app
from book_library.work_record import (
    ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE,
    BUNDLE_HOW_TO_CHECK_FILENAME,
    BUNDLE_HTML_FILENAME,
    BUNDLE_MANIFEST_FILENAME,
    BUNDLE_MARKDOWN_FILENAME,
    DISCLOSURE_REFERENCE_PREFIX,
    FIXED_BUNDLE_LIMITATIONS_STATEMENT,
    REDACTED_BUNDLE_NOTICE,
    SEAL_UPLOAD_EXACT_FILE_NOTICE,
    STAMP_TIMING_ONE_SENTENCE,
    Actor,
    WorkRecordIntegrityError,
    WorkRecordStore,
    build_guided_disclosure_template,
    build_mailto_stamp_href,
    format_disclosure_reference_line,
    verify_bundle_directory,
    verify_bundle_zip,
)
from test_service import docx as make_docx, seed


ORIGIN = 'http://localhost'


@pytest.fixture(scope='module', autouse=True)
def _isolate_downloads_dir(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Prevent finish_submit_page_data tests from ever scanning the developer's real ~/Downloads."""
    empty_downloads = tmp_path_factory.mktemp('empty_downloads')
    mp = pytest.MonkeyPatch()
    mp.setenv('LIBRARY_DOWNLOADS_DIR', str(empty_downloads))
    try:
        yield
    finally:
        mp.undo()


class _SafeHtmlInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.script_count = 0
        self.external_urls: list[str] = []
        self.csp_values: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        attr_map = {k.lower(): (v or '') for k, v in attrs}
        if lower == 'script':
            self.script_count += 1
        if lower == 'meta' and attr_map.get('http-equiv', '').lower() == 'content-security-policy':
            self.csp_values.append(attr_map.get('content', ''))
        for key in ('href', 'src', 'action'):
            val = attr_map.get(key, '').strip()
            if val.lower().startswith(('http://', 'https://', '//')):
                self.external_urls.append(val)


def _csrf_headers(client: TestClient) -> dict[str, str]:
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    return {
        'Origin': ORIGIN,
        'X-CSRF-Token': boot.json()['csrf'],
    }


def _record_chat_exchange(
    lib: Library,
    project_id: str,
    *,
    chat_id: str,
    chat_title: str,
    user_turn_id: str,
    asst_turn_id: str,
    provider: str,
    model: str,
    level: str,
    prompt: str,
    reply: str,
    turn_index_user: int = 1,
    turn_index_asst: int = 2,
    parent_turn_id: str | None = None,
    replaces_turn_id: str | None = None,
    regenerates_turn_id: str | None = None,
    include_decline: bool = False,
) -> None:
    user_details: dict[str, object] = {
        'chat_id': chat_id,
        'turn_id': user_turn_id,
        'turn_index': turn_index_user,
        'chat_title': chat_title,
        'role': 'user',
        'status': 'sent',
        'content': prompt,
        'provider': provider,
        'model': model,
        'requested_model': model,
        'level': level,
        'instruction_version': 'reading-room-project-v2',
        'request_id': f'req_{user_turn_id}',
    }
    if parent_turn_id is not None:
        user_details['parent_turn_id'] = parent_turn_id
    if replaces_turn_id is not None:
        user_details['replaces_turn_id'] = replaces_turn_id
    work_records.record_project_activity(
        lib,
        project_id,
        actor=Actor.user(),
        entry_type='assistant_chat_user_turn',
        summary=f'Author prompt in {chat_title}',
        details=user_details,
        producer='reading_room_chat',
        category='ai_assistance',
        attestation='system_recorded',
    )

    decline_ids: list[str] = []
    if include_decline:
        decline_entry = work_records.record_project_activity(
            lib,
            project_id,
            actor=Actor.agent(provider, provider),
            entry_type='agent_policy_refusal',
            summary='Declined writing paper text under course policy.',
            details={
                'chat_id': chat_id,
                'turn_id': asst_turn_id,
                'rule': 'forbid_writing_paper_text',
                'rule_label': 'Writing paper text',
                'policy_source': 'course',
                'enforcement': 'instruction_plus_recorded_decline',
                'reason': 'Course policy forbids AI drafting essay prose.',
            },
            producer='reading_room_chat',
            category='ai_assistance',
            attestation='system_recorded',
        )
        assert decline_entry is not None
        decline_ids.append(str(decline_entry['entry_id']))

    asst_details: dict[str, object] = {
        'chat_id': chat_id,
        'turn_id': asst_turn_id,
        'turn_index': turn_index_asst,
        'chat_title': chat_title,
        'role': 'assistant',
        'status': 'completed',
        'reply_received': True,
        'content': reply,
        'parent_turn_id': user_turn_id,
        'provider': provider,
        'model': model,
        'requested_model': model,
        'level': level,
        'instruction_version': 'reading-room-project-v2',
        'request_id': f'req_{asst_turn_id}',
    }
    if regenerates_turn_id is not None:
        asst_details['regenerates_turn_id'] = regenerates_turn_id
    if decline_ids:
        asst_details['policy_decline_entry_ids'] = decline_ids

    work_records.record_project_activity(
        lib,
        project_id,
        actor=Actor.agent(provider, provider),
        entry_type='assistant_chat_assistant_turn',
        summary=f'Assistant reply in {chat_title}',
        details=asst_details,
        producer='reading_room_chat',
        category='ai_assistance',
        attestation='system_recorded',
    )


def _seed_synthetic_project(tmp_path: Path) -> tuple[Library, dict[str, object], Path]:
    """Create a rich synthetic project with chats, proofreading, quotations, notes, and read-aloud."""
    books = tmp_path / 'books'
    source_path = make_docx(
        books / 'Synthetic' / 'ArchivalGuide.docx',
        [('Heading1', 'Chapter 1'), 'Primary archival inventories establish reliable source provenance.'],
    )
    lib = seed(books, [{'title': 'Archival Guide', 'author': 'M. Archivist', 'paths': [source_path]}])
    course = lib.create_course(
        term='Fall 2026',
        title='Synthetic Seminar in Archival Methods',
        ai_policy='AI Assessment Scale Level 2 — AI permitted for brainstorming and proofreading only.',
    )
    project = lib.create_project(
        title='Archival Methods Final Paper',
        course_id=course['id'],
        work_record_enabled=True,
    )
    pid = str(project['id'])

    # Author work: reading, selection, quotation verification, confirmed note, read-aloud
    works = lib.books()
    first_work = works[0]
    work_records.record_project_activity(
        lib,
        pid,
        actor=Actor.user(),
        entry_type='reading_marked',
        summary='Marked chapter 1 as read for seminar essay.',
        details={'work_id': first_work['id'], 'scope': 'unit', 'target_id': first_work['id']},
        producer='reading_room_ui',
        category='author_work',
        attestation='user_attested',
    )
    work_records.record_project_activity(
        lib,
        pid,
        actor=Actor.user(),
        entry_type='read_aloud',
        summary='Listened to chapter 1 via on-device read-aloud.',
        details={'work_id': first_work['id'], 'scope': 'passage', 'target_id': first_work['id']},
        producer='reading_room_ui',
        category='author_work',
        attestation='user_attested',
    )
    lib.add_work_note(
        pid,
        note_category='reading',
        note_date='2026-12-01',
        text='Compared primary archival inventory against secondary summary.',
        source='Reading Room',
    )
    pending_note_res = lib.add_work_note(
        pid,
        note_category='drafting',
        note_date='2026-12-02',
        text='Drafted outline headings during voice dictation session.',
        source='Dictation',
        actor=Actor.agent('SyntheticAgent', 'synthetic_agent'),
        producer='agent_cli',
    )

    # Native recorded assistant chats across two providers/models/levels + branch + decline
    _record_chat_exchange(
        lib,
        pid,
        chat_id='chat_11111111111111111111',
        chat_title='Outline brainstorming',
        user_turn_id='turn_11111111111111111101',
        asst_turn_id='turn_11111111111111111102',
        provider='openai',
        model='gpt-5.2',
        level='everyday',
        prompt='Help me test three possible section orders for my outline.',
        reply='Here are three clear structural options you can compare.',
    )
    _record_chat_exchange(
        lib,
        pid,
        chat_id='chat_22222222222222222222',
        chat_title='Clarity review',
        user_turn_id='turn_22222222222222222201',
        asst_turn_id='turn_22222222222222222202',
        provider='claude',
        model='claude-sonnet-4-6',
        level='careful',
        prompt='Please write the conclusion paragraph for me.',
        reply='I cannot write paper prose under your course policy, so here is a checklist for your own conclusion.',
        include_decline=True,
    )

    # Studio in-app proofreading pass with accepted, rewritten, rejected, and undecided proposals
    draft_path = tmp_path / 'draft_v1.docx'
    make_docx(
        draft_path,
        [
            ('Heading1', 'Archival Methods Final Paper'),
            'First paragraph with teh minor typo and unclear phrase.',
            'Second paragraph with a punctuation glitch and extra word.',
        ],
    )
    pass_id = 'prf_11111111111111111111'
    for edit in (
        {'edit_id': 'e1', 'category': 'spelling', 'before': 'teh', 'after': 'the'},
        {'edit_id': 'e2', 'category': 'grammar', 'before': 'unclear phrase', 'after': 'clearer phrase'},
        {'edit_id': 'e3', 'category': 'punctuation', 'before': 'glitch', 'after': 'glitch,'},
        {'edit_id': 'e4', 'category': 'turabian', 'before': 'extra word', 'after': 'word'},
    ):
        work_records.record_project_activity(
            lib,
            pid,
            actor=Actor.agent('Studio AI Proofreader', 'reading_room_studio_ai'),
            entry_type='ai_revision',
            summary=f"Proposed {edit['category']} edit {edit['edit_id']}.",
            details={
                'pass_id': pass_id,
                'revision_kind': 'mechanics_edit',
                'edit_id': edit['edit_id'],
                'category': edit['category'],
                'before': edit['before'],
                'after': edit['after'],
                'provider': 'openai',
                'model': 'gpt-5.2',
                'level': 'careful',
            },
            producer='reading_room_studio_ai',
            category='ai_assistance',
            attestation='system_recorded',
        )
    for edit_id, decision in (('e1', 'accepted'), ('e2', 'rewrite'), ('e3', 'rejected')):
        work_records.record_project_activity(
            lib,
            pid,
            actor=Actor.user(),
            entry_type='editorial_decision',
            summary=f'Studio decision {decision} for {edit_id}.',
            details={
                'pass_id': pass_id,
                'decision_kind': 'proofread_proposal_decision',
                'edit_id': edit_id,
                'decision': decision,
            },
            producer='reading_room_studio',
            category='author_work',
            attestation='user_attested',
        )

    return lib, {
        'project': project,
        'course': course,
        'pending_note_id': pending_note_res['details']['note_id'],
        'pass_id': pass_id,
    }, draft_path


def test_disclosure_template_deterministic_author_first_and_zero_ai_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, info, draft_path = _seed_synthetic_project(tmp_path)
    pid = str(info['project']['id'])

    # Guard against any accidental AI provider or HTTP network call
    def _forbid_network(*args, **kwargs):
        raise AssertionError('Finish and submit must NEVER invoke an AI provider or live network.')

    import httpx
    monkeypatch.setattr(httpx.Client, 'send', _forbid_network)
    monkeypatch.setattr(httpx.AsyncClient, 'send', _forbid_network)

    state1 = finish_submit_page_data(lib, pid)
    state2 = finish_submit_page_data(lib, pid)
    tpl = state1['disclosure']['template']
    assert tpl['text'] == state2['disclosure']['template']['text']
    assert tpl['template_sha256'] == state2['disclosure']['template']['template_sha256']
    assert tpl['author_work_first'] is True
    assert tpl['record_limits_included'] is True

    text_out = tpl['text']
    # Author's own work opens the statement BEFORE AI assistance
    author_idx = text_out.find('My recorded work for this project includes')
    ai_idx = text_out.find('Recorded AI assistance covered')
    assert author_idx >= 0
    assert ai_idx > author_idx

    # Recorded facts: activities, chat count, providers/models/levels, proofreading counts
    assert 'in-app assistant chats' in text_out
    assert 'in-app proofreading' in text_out
    assert '2 recorded assistant chats' in text_out
    assert 'OpenAI gpt-5.2 (Everyday)' in text_out
    assert 'Claude claude-sonnet-4-6 (Careful)' in text_out
    assert 'OpenAI gpt-5.2 (Careful)' in text_out
    assert '1 accepted, 1 rewritten, 1 rejected, and 1 still undecided' in text_out
    # Course policy level echoed verbatim
    assert 'Level 2' in text_out
    # Record limits explicitly stated
    assert 'Record limits:' in text_out
    assert 'cannot prove that no other AI was used' in text_out
    # Assistive technology (read-aloud) is NEVER listed as AI assistance
    assert 'read-aloud' not in text_out.lower()
    assert 'read_aloud' not in text_out.lower()
    # Optional assistive-tech sentence is OFF by default
    assert ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE not in text_out

    # When opted in, neutral assistive-technology sentence appears with zero disability terms
    entries = work_records.work_record_store(lib).entries(pid)
    opted_in = build_guided_disclosure_template(
        project=info['project'],
        entries=entries,
        work_record_enabled=True,
        include_assistive_technology_disclosure=True,
    )
    assert ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE in opted_in['text']
    for forbidden in ('blind', 'disability', 'low vision', 'screen reader', 'voiceover'):
        assert forbidden not in opted_in['text'].lower()


def test_disclosure_template_never_overclaims_empty_or_work_record_off(tmp_path: Path) -> None:
    books = tmp_path / 'books'
    src = make_docx(books / 'Synthetic' / 'Note.docx', [('Heading1', 'Note'), 'Synthetic note text.'])
    lib = seed(books, [{'title': 'Note Book', 'author': 'A. Writer', 'paths': [src]}])

    # Empty work-record-on project
    p_on = lib.create_project(title='Quiet Essay', work_record_enabled=True)
    s_on = finish_submit_page_data(lib, p_on['id'])
    tpl_on = s_on['disclosure']['template']['text']
    assert 'No generative AI assistance is recorded in this project work record' in tpl_on
    assert 'cannot prove that no other AI was used' in tpl_on

    # Work-record-off project
    p_off = lib.create_project(title='Unrecorded Essay', work_record_enabled=False)
    s_off = finish_submit_page_data(lib, p_off['id'])
    tpl_off = s_off['disclosure']['template']['text']
    assert 'work record is turned off' in tpl_off
    assert 'cannot summarize unrecorded work or AI use' in tpl_off


def test_disclosure_save_records_final_wording_idempotency_and_resume(tmp_path: Path) -> None:
    lib, info, _draft_path = _seed_synthetic_project(tmp_path)
    pid = str(info['project']['id'])

    custom_wording = (
        'I wrote and verified every section of this archival essay myself. '
        'I used OpenAI and Claude for outline brainstorming and proofreading review, '
        'accepting 1 edit, rewriting 1, and rejecting 1. '
        'This summary covers only activity recorded in this project work record.'
    )
    res1 = finish_submit_save_disclosure(
        lib,
        pid,
        disclosure_text=custom_wording,
        include_assistive_tech=True,
        request_id='disc_req_001',
    )
    assert res1['ok'] is True
    assert res1['duplicate'] is False
    assert res1['entry'] is not None
    assert res1['entry']['entry_type'] == 'ai_disclosure_finalized'
    assert res1['entry']['details']['disclosure_text'] == custom_wording
    assert res1['entry']['details']['customized'] is True
    assert res1['state']['disclosure']['saved'] is True
    assert res1['state']['disclosure']['final_text'] == custom_wording
    step2 = next(s for s in res1['state']['steps'] if s['id'] == 'disclosure')
    assert step2['status'] == 'done'
    assert step2['status_label'] == 'done'

    # Idempotent replay with same request_id
    res2 = finish_submit_save_disclosure(
        lib,
        pid,
        disclosure_text=custom_wording,
        include_assistive_tech=True,
        request_id='disc_req_001',
    )
    assert res2['duplicate'] is True
    assert res2['entry']['entry_id'] == res1['entry']['entry_id']

    # Conflicting payload with same request_id raises and MUST NOT flip assistive-tech pref
    with pytest.raises(ValueError, match='request_id'):
        finish_submit_save_disclosure(
            lib,
            pid,
            disclosure_text='Completely different wording.',
            include_assistive_tech=False,
            request_id='disc_req_001',
        )
    assert lib.project(pid)['include_assistive_technology_disclosure'] is True

    # Fresh Library instance resumes exact saved wording and step status
    fresh_lib = Library(lib.root)
    resumed = finish_submit_page_data(fresh_lib, pid)
    assert resumed['disclosure']['saved'] is True
    assert resumed['disclosure']['draft_text'] == custom_wording
    assert resumed['disclosure']['final_text'] == custom_wording
    assert resumed['disclosure']['customized'] is True
    assert next(s for s in resumed['steps'] if s['id'] == 'disclosure')['status'] == 'done'


def test_resumable_checklist_statuses_skip_corrupt_isolation_and_generation_reset(
    tmp_path: Path,
) -> None:
    lib, info, draft_path = _seed_synthetic_project(tmp_path)
    pid = str(info['project']['id'])
    other = lib.create_project(title='Second Independent Project', work_record_enabled=True)

    initial = finish_submit_page_data(lib, pid)
    assert [s['id'] for s in initial['steps']] == [
        'ready_check',
        'disclosure',
        'stamp',
        'seal',
        'packet',
    ]
    step1 = initial['steps'][0]
    assert step1['status'] == 'needs_attention'
    assert step1['status_label'] == 'needs attention'
    assert '1 proofreading suggestion is still undecided' in step1['status_reason']
    assert '1 agent-dictated Work note is still unconfirmed' in step1['status_reason']

    # Resolve Step 1 items: confirm pending note, decide e4, run draft check
    lib.confirm_work_note(pid, str(info['pending_note_id']))
    work_records.record_project_activity(
        lib,
        pid,
        actor=Actor.user(),
        entry_type='editorial_decision',
        summary='Resolved final Studio proofreading suggestion.',
        details={
            'pass_id': info['pass_id'],
            'decision_kind': 'proofread_proposal_decision',
            'edit_id': 'e4',
            'decision': 'accepted',
        },
        producer='reading_room_studio',
        category='author_work',
        attestation='user_attested',
    )
    clean_draft = tmp_path / 'clean_draft.md'
    clean_draft.write_text('# Essay\n\nOriginal prose with no direct quotes.\n', encoding='utf-8')
    chk = finish_submit_run_check(
        lib,
        pid,
        draft_source='upload',
        raw_bytes=clean_draft.read_bytes(),
        filename='clean_draft.md',
        fmt='md',
    )
    assert chk['ok'] is True
    # Seeded project has an unlinked agent_cli note + snapshotless Studio pass -> Step 1 stays needs_attention
    # until those blocking findings are acknowledged (or resolved).
    assert chk['state']['steps'][0]['status'] == 'needs_attention'
    from book_library.pre_submission_check import acknowledge_pre_submission_finding
    for finding in chk['report']['findings']:
        if finding.get('blocking') and not finding.get('acknowledged'):
            target = finding.get('target') or {}
            acknowledge_pre_submission_finding(
                lib,
                pid,
                finding_kind=str(target.get('finding_kind') or finding['kind']),
                target_key=str(target['target_key']),
                target_sha256=str(target['target_sha256']),
                reason='Reviewed synthetic test fixture finding.',
                finding_label=str(finding.get('title') or ''),
            )
    after_acks = finish_submit_page_data(lib, pid)
    assert after_acks['steps'][0]['status'] == 'done'
    assert after_acks['steps'][0]['status_label'] == 'done'

    # Skip and unskip Step 3 (optional timing) persists across fresh Library reload
    skipped = finish_submit_update_step(lib, pid, step_id='stamp', action='skip')
    assert skipped['state']['steps'][2]['status'] == 'skipped'
    assert skipped['state']['steps'][2]['status_label'] == 'skipped'
    reloaded = finish_submit_page_data(Library(lib.root), pid)
    assert reloaded['steps'][2]['status'] == 'skipped'

    unskipped = finish_submit_update_step(lib, pid, step_id='stamp', action='unskip')
    assert unskipped['state']['steps'][2]['status'] == 'needs_attention'

    # Corrupt finish-submit state isolates other projects and fails closed BEFORE mutating work record
    state_file = finish_submit_state_path(lib, pid)
    state_file.write_text('{not valid json', encoding='utf-8')
    corrupt_view = finish_submit_page_data(lib, pid)
    assert corrupt_view['state_unavailable'] is True
    assert corrupt_view['state_error']
    # Other project stays completely healthy
    other_view = finish_submit_page_data(lib, other['id'])
    assert other_view['state_unavailable'] is False

    head_before = work_records.work_record_store(lib).verify(pid).head_seq
    with pytest.raises(PolicyConfigurationError):
        finish_submit_create_stamp(lib, pid)
    assert work_records.work_record_store(lib).verify(pid).head_seq == head_before

    # Remove corrupt file, save disclosure & create stamp, then delete work record -> generation resets stale state
    state_file.unlink()
    finish_submit_save_disclosure(lib, pid, disclosure_text='Disclosure before work record deletion.')
    finish_submit_create_stamp(lib, pid)
    assert finish_submit_page_data(lib, pid)['stamp']['latest_pre_seal'] is not None
    assert finish_submit_page_data(lib, pid)['disclosure']['saved'] is True

    lib.delete_work_record(pid, confirm=True, confirm_project_id=pid, acknowledge_retention_risk=True)
    after_del = finish_submit_page_data(lib, pid)
    assert after_del['stamp']['latest_pre_seal'] is None
    assert after_del['steps'][2]['status'] == 'needs_attention'
    assert after_del['disclosure']['saved'] is False
    assert after_del['steps'][1]['status'] == 'needs_attention'


def test_stamp_copy_line_mailto_and_stamp_paste_export_seal_order_plus_reseal(
    tmp_path: Path,
) -> None:
    lib, info, _draft_path = _seed_synthetic_project(tmp_path)
    pid = str(info['project']['id'])

    # Step 2: Save final disclosure
    init = finish_submit_page_data(lib, pid)
    base_disclosure = init['disclosure']['template']['text']
    finish_submit_save_disclosure(lib, pid, disclosure_text=base_disclosure)

    # Step 3: Create pre-seal Record stamp
    stamped = finish_submit_create_stamp(lib, pid, note='Before final export')
    assert stamped['ok'] is True
    stamp_info = stamped['state']['stamp']['latest_pre_seal']
    assert stamp_info is not None
    assert stamped['state']['stamp']['explanation'] == STAMP_TIMING_ONE_SENTENCE
    assert stamp_info['copy_line'].startswith(DISCLOSURE_REFERENCE_PREFIX)
    assert '\n' not in stamp_info['copy_line']
    assert '\r' not in stamp_info['copy_line']
    assert stamp_info['copy_line'] == format_disclosure_reference_line(stamp_info['fingerprint'])

    mailto = stamp_info['mailto_href']
    assert mailto.startswith('mailto:?')
    parsed_mailto = urllib.parse.parse_qs(urllib.parse.urlparse(mailto).query)
    assert 'subject' in parsed_mailto
    assert 'body' in parsed_mailto
    assert stamp_info['copy_line'] in parsed_mailto['body'][0]
    assert STAMP_TIMING_ONE_SENTENCE in parsed_mailto['body'][0]
    assert build_mailto_stamp_href(
        project_title=str(info['project']['title']),
        stamp_line=stamp_info['fingerprint'],
        spoken_summary=stamp_info['spoken_summary'],
    ) == mailto

    # Step 4: Paste stamp into final exported .docx and seal THAT exact file (stamp -> paste -> export -> seal)
    final_v1 = tmp_path / 'final_submission_v1.docx'
    make_docx(
        final_v1,
        [
            ('Heading1', 'Archival Methods Final Paper'),
            'Body of the final essay written by the author.',
            f'AI Disclosure: {base_disclosure} {stamp_info["copy_line"]}',
        ],
    )
    sealed1 = finish_submit_seal_submission(
        lib,
        pid,
        file_bytes=final_v1.read_bytes(),
        filename='final_submission_v1.docx',
        note='First final export',
    )
    assert sealed1['ok'] is True
    assert sealed1['state']['seal']['upload_exact_notice'] == SEAL_UPLOAD_EXACT_FILE_NOTICE
    assert SEAL_UPLOAD_EXACT_FILE_NOTICE in sealed1['message']
    seal1_seq = sealed1['state']['seal']['latest_submission']['seq']
    assert stamp_info['seq'] < seal1_seq
    assert sealed1['state']['seal']['reseal_recommended'] is False
    assert sealed1['state']['steps'][3]['status'] == 'done'

    # Mark Step 5 packet saved
    pkt_marked = finish_submit_update_step(lib, pid, step_id='packet', action='mark_packet_saved')
    assert pkt_marked['state']['steps'][4]['status'] == 'done'
    assert pkt_marked['state']['packet']['outdated'] is False

    # Edit disclosure after sealing -> reseal_recommended becomes True, Step 4 -> needs attention, Step 5 -> outdated
    updated_disclosure = base_disclosure + '\n\nClarified final editing review note.'
    after_edit = finish_submit_save_disclosure(lib, pid, disclosure_text=updated_disclosure)
    assert after_edit['state']['seal']['reseal_recommended'] is True
    assert after_edit['state']['steps'][3]['status'] == 'needs_attention'
    assert after_edit['state']['packet']['outdated'] is True
    assert after_edit['state']['steps'][4]['status'] == 'needs_attention'

    # Reseal updated .docx -> preserves seal history (count == 2), clears reseal_recommended
    final_v2 = tmp_path / 'final_submission_v2.docx'
    make_docx(
        final_v2,
        [
            ('Heading1', 'Archival Methods Final Paper (Revised)'),
            'Revised final essay text.',
            f'AI Disclosure: {updated_disclosure} {stamp_info["copy_line"]}',
        ],
    )
    sealed2 = finish_submit_seal_submission(
        lib,
        pid,
        file_bytes=final_v2.read_bytes(),
        filename='final_submission_v2.docx',
        note='Resealed after wording update',
    )
    assert sealed2['state']['seal']['submission_count'] == 2
    assert sealed2['state']['seal']['reseal_recommended'] is False
    assert sealed2['state']['steps'][3]['status'] == 'done'
    assert sealed2['state']['seal']['latest_submission']['raw_filename'] == 'final_submission_v2.docx'


def test_record_packet_includes_how_to_check_zero_scripts_and_verifies_against_stamps(
    tmp_path: Path,
) -> None:
    lib, info, _draft_path = _seed_synthetic_project(tmp_path)
    pid = str(info['project']['id'])

    init = finish_submit_page_data(lib, pid)
    finish_submit_save_disclosure(lib, pid, disclosure_text=init['disclosure']['template']['text'])
    stamped = finish_submit_create_stamp(lib, pid)
    pre_seal_fp = stamped['state']['stamp']['latest_pre_seal']['fingerprint']

    final_docx = tmp_path / 'paper_final.docx'
    make_docx(final_docx, [('Heading1', 'Final Paper'), 'Author text.', stamped['state']['stamp']['latest_pre_seal']['copy_line']])
    sealed = finish_submit_seal_submission(
        lib,
        pid,
        file_bytes=final_docx.read_bytes(),
        filename='paper_final.docx',
    )
    post_seal_fp = sealed['sealed']['fingerprint']

    zip_path = tmp_path / 'record-packet.zip'
    exported = lib.export_submission_bundle(pid, fmt='zip')
    zip_path.write_bytes(exported['zip_bytes'])

    with zipfile.ZipFile(zip_path, 'r') as zf:
        names = set(zf.namelist())
        assert BUNDLE_HTML_FILENAME in names
        assert BUNDLE_MARKDOWN_FILENAME in names
        assert BUNDLE_HOW_TO_CHECK_FILENAME in names
        assert BUNDLE_MANIFEST_FILENAME in names
        # Verifier is NEVER included inside the Record packet
        assert all('work-record-verifier.html' not in name for name in names)

        manifest = json.loads(zf.read(BUNDLE_MANIFEST_FILENAME).decode('utf-8'))
        roles = {item['path']: item['role'] for item in manifest['files']}
        assert roles[BUNDLE_HOW_TO_CHECK_FILENAME] == 'how_to_check'

        how_to_check = zf.read(BUNDLE_HOW_TO_CHECK_FILENAME).decode('utf-8')
        inspector = _SafeHtmlInspector()
        inspector.feed(how_to_check)
        assert inspector.script_count == 0
        assert inspector.external_urls == []
        assert any("default-src 'none'" in csp for csp in inspector.csp_values)

        # Plain-language content & limitations
        assert 'How to check: Archival Methods Final Paper' in how_to_check
        assert 'work record reference' in how_to_check.lower()
        assert 'work-record-verifier.html' in how_to_check
        assert FIXED_BUNDLE_LIMITATIONS_STATEMENT in how_to_check

        # Also inspect index.html links to how-to-check.html and has 0 scripts
        index_html = zf.read(BUNDLE_HTML_FILENAME).decode('utf-8')
        assert BUNDLE_HOW_TO_CHECK_FILENAME in index_html
        idx_inspector = _SafeHtmlInspector()
        idx_inspector.feed(index_html)
        assert idx_inspector.script_count == 0
        assert idx_inspector.external_urls == []

    # Verify packet against BOTH pre-seal and post-seal Record stamps
    ver_pre = verify_bundle_zip(zip_path, fingerprint=pre_seal_fp)
    assert ver_pre['valid'] is True
    assert ver_pre['fingerprint_verification']['valid'] is True

    ver_post = verify_bundle_zip(zip_path, fingerprint=post_seal_fp)
    assert ver_post['valid'] is True
    assert ver_post['fingerprint_verification']['valid'] is True

    # Tampering with how-to-check.html (or injecting <script>) MUST fail verification
    extract_dir = tmp_path / 'unzipped'
    with zipfile.ZipFile(zip_path, 'r') as zf:
        zf.extractall(extract_dir)
    assert verify_bundle_directory(extract_dir)['valid'] is True

    how_path = extract_dir / BUNDLE_HOW_TO_CHECK_FILENAME
    tampered_bytes = (how_path.read_text(encoding='utf-8') + '<script>alert(1)</script>').encode('utf-8')
    how_path.write_bytes(tampered_bytes)
    tampered_ver = verify_bundle_directory(extract_dir)
    assert tampered_ver['valid'] is False
    codes = {issue['code'] for issue in tampered_ver['issues']}
    assert codes & {'bundled_file_size_mismatch', 'bundled_file_hash_mismatch', 'unsafe_html'}

    # Even if an attacker recomputes manifest.json size & sha256, unsafe <script> in how-to-check.html fails!
    import hashlib
    manifest_path = extract_dir / BUNDLE_MANIFEST_FILENAME
    m_obj = json.loads(manifest_path.read_text(encoding='utf-8'))
    for f_entry in m_obj['files']:
        if f_entry['path'] == BUNDLE_HOW_TO_CHECK_FILENAME:
            f_entry['byte_size'] = len(tampered_bytes)
            f_entry['sha256'] = hashlib.sha256(tampered_bytes).hexdigest()
    manifest_path.write_text(json.dumps(m_obj, indent=2), encoding='utf-8')
    script_ver = verify_bundle_directory(extract_dir)
    assert script_ver['valid'] is False
    assert any('script' in issue['message'].lower() or 'html' in issue['code'] for issue in script_ver['issues'])

    # Tampered source record export withholds private title/stamps in how-to-check.html
    wr_log = work_records.work_record_store(lib)._record_dir(pid) / 'entries.jsonl'
    raw_log = wr_log.read_text(encoding='utf-8')
    assert 'Marked chapter 1' in raw_log
    wr_log.write_text(raw_log.replace('Marked chapter 1', 'Tampered chapter 1', 1), encoding='utf-8')
    tampered_zip = tmp_path / 'tampered-packet.zip'
    tampered_zip.write_bytes(lib.export_submission_bundle(pid, fmt='zip')['zip_bytes'])
    with zipfile.ZipFile(tampered_zip, 'r') as zf:
        withheld_how = zf.read(BUNDLE_HOW_TO_CHECK_FILENAME).decode('utf-8')
        assert pre_seal_fp not in withheld_how
        assert post_seal_fp not in withheld_how
        assert 'Archival Methods Final Paper' not in withheld_how


def test_finish_submit_http_api_routes_and_verifier_download(tmp_path: Path) -> None:
    """CI-no-dist safe HTTP tests: exercise /api/ui/... and /api/... JSON routes + verifier download."""
    lib, info, _draft_path = _seed_synthetic_project(tmp_path)
    pid = str(info['project']['id'])
    app = create_app(lib)

    with TestClient(app, base_url=ORIGIN) as client:
        # Typed UI page payload (never asserts SPA HTML 200 without frontend_dist)
        ui_res = client.get(f'/api/ui/projects/{pid}/finish')
        assert ui_res.status_code == 200
        ui_payload = ui_res.json()
        assert ui_payload['page'] == 'finish_submit'
        assert len(ui_payload['data']['steps']) == 5

        api_res = client.get(f'/api/projects/{pid}/finish')
        assert api_res.status_code == 200
        assert api_res.json()['project']['id'] == pid
        assert api_res.json()['upload_limits']['submission_bytes'] == 20 * 1024 * 1024

        # 404 on unknown project
        assert client.get('/api/projects/proj_does_not_exist/finish').status_code == 404

        # CSRF enforced on POST mutations
        no_csrf = client.post(
            f'/api/projects/{pid}/finish/disclosure',
            json={'fields': {'disclosure_text': 'Test disclosure.'}},
        )
        assert no_csrf.status_code == 403

        headers = _csrf_headers(client)

        # Step 1: check pasted text via API
        chk_res = client.post(
            f'/api/projects/{pid}/finish/check',
            headers=headers,
            json={
                'fields': {
                    'draft_source': 'text',
                    'draft_format': 'md',
                    'draft_filename': 'draft.md',
                    'draft_text': '# Title\n\nClean synthetic essay text without direct quotes.\n',
                }
            },
        )
        assert chk_res.status_code == 200
        assert chk_res.json()['ok'] is True
        assert chk_res.json()['state']['ready_check']['quotations']['checked'] is True

        # Step 2: save disclosure via API (idempotent + conflict 400)
        disc_text = 'Author wrote this work and used recorded AI brainstorming and proofreading.'
        d1 = client.post(
            f'/api/projects/{pid}/finish/disclosure',
            headers=headers,
            json={
                'fields': {
                    'disclosure_text': disc_text,
                    'include_assistive_tech': 'false',
                    'request_id': 'api_disc_1',
                }
            },
        )
        assert d1.status_code == 200
        assert d1.json()['duplicate'] is False
        d2 = client.post(
            f'/api/projects/{pid}/finish/disclosure',
            headers=headers,
            json={
                'fields': {
                    'disclosure_text': disc_text,
                    'include_assistive_tech': 'false',
                    'request_id': 'api_disc_1',
                }
            },
        )
        assert d2.status_code == 200
        assert d2.json()['duplicate'] is True
        d_conflict = client.post(
            f'/api/projects/{pid}/finish/disclosure',
            headers=headers,
            json={
                'fields': {
                    'disclosure_text': 'Different wording for same request_id.',
                    'request_id': 'api_disc_1',
                }
            },
        )
        assert d_conflict.status_code == 400

        # Step 3: create Record stamp via API
        st_res = client.post(
            f'/api/projects/{pid}/finish/stamp',
            headers=headers,
            json={'fields': {'note': 'API pre-seal stamp'}},
        )
        assert st_res.status_code == 200
        st_json = st_res.json()
        assert st_json['stamp']['copy_line'].startswith(DISCLOSURE_REFERENCE_PREFIX)
        assert st_json['stamp']['mailto_href'].startswith('mailto:?')

        # Invalid no_file value rejected cleanly with 400
        bad_seal = client.post(
            f'/api/projects/{pid}/finish/seal',
            headers=headers,
            json={'fields': {'no_file': 'maybe'}},
        )
        assert bad_seal.status_code == 400

        # Omitting file/path with no_file=false (or empty base64) rejected cleanly with 400 (#9)
        empty_seal = client.post(
            f'/api/projects/{pid}/finish/seal',
            headers=headers,
            json={'fields': {'no_file': 'false', 'submitted_base64': ''}},
        )
        assert empty_seal.status_code == 400

        # >32 KiB draft check AND >32 KiB PDF seal succeed under upload body cap,
        # while non-upload JSON routes enforce the 32 KiB cap (#1)
        large_text = '# Large Essay\n\n' + ('Original synthetic prose sentence. ' * 1600)
        assert len(large_text.encode('utf-8')) > 50_000
        large_chk = client.post(
            f'/api/projects/{pid}/finish/check',
            headers=headers,
            json={
                'fields': {
                    'draft_source': 'text',
                    'draft_format': 'md',
                    'draft_filename': 'large_draft.md',
                    'draft_text': large_text,
                }
            },
        )
        assert large_chk.status_code == 200
        assert large_chk.json()['ok'] is True

        oversized_disc = client.post(
            f'/api/projects/{pid}/finish/disclosure',
            headers=headers,
            json={'fields': {'disclosure_text': 'x' * 40_000}},
        )
        assert oversized_disc.status_code == 413

        large_pdf_bytes = b'%PDF-1.4\n' + (b'% synthetic pdf padding line\n' * 1600) + b'%%EOF\n'
        assert len(large_pdf_bytes) > 40_000
        large_pdf_seal = client.post(
            f'/api/projects/{pid}/finish/seal',
            headers=headers,
            json={
                'fields': {
                    'submitted_base64': base64.b64encode(large_pdf_bytes).decode('ascii'),
                    'submitted_filename': 'large_paper.pdf',
                    'note': 'Large PDF seal',
                    'no_file': 'false',
                }
            },
        )
        assert large_pdf_seal.status_code == 200

        # Step 4: seal uploaded .docx via API
        seal_docx = tmp_path / 'api_final.docx'
        make_docx(seal_docx, [('Heading1', 'Final Paper'), 'Author prose.', st_json['stamp']['copy_line']])
        seal_res = client.post(
            f'/api/projects/{pid}/finish/seal',
            headers=headers,
            json={
                'fields': {
                    'submitted_base64': base64.b64encode(seal_docx.read_bytes()).decode('ascii'),
                    'submitted_filename': 'api_final.docx',
                    'note': 'Submitted to LMS',
                    'no_file': 'false',
                }
            },
        )
        assert seal_res.status_code == 200
        assert seal_res.json()['state']['steps'][3]['status'] == 'done'

        # Export packet response headers carry exact exported head_seq & submission_id (#6)
        dl_res = client.post(
            f'/api/ui/projects/{pid}/work-record/export-bundle',
            headers=headers,
            json={'fields': {'export_scope': 'all'}},
        )
        assert dl_res.status_code == 200
        exp_head = dl_res.headers.get('x-reading-room-export-head-seq')
        exp_sub = dl_res.headers.get('x-reading-room-export-submission-id')
        assert exp_head and exp_head.isdigit()
        assert exp_sub == seal_res.json()['state']['seal']['latest_submission']['submission_id']

        # Concurrent work-record append between export and mark_packet_saved marks Step 5 outdated (#6)
        lib.add_work_note(
            pid,
            note_category='drafting',
            note_date='2026-12-07',
            text='Concurrent note added right after ZIP export started.',
            source='Reading Room',
        )
        stale_pkt = client.post(
            f'/api/projects/{pid}/finish/step',
            headers=headers,
            json={
                'fields': {
                    'step_id': 'packet',
                    'action': 'mark_packet_saved',
                    'export_scope': 'all',
                    'exported_head_seq': exp_head,
                    'exported_submission_id': exp_sub,
                }
            },
        )
        assert stale_pkt.status_code == 200
        assert stale_pkt.json()['state']['packet']['outdated'] is True
        assert stale_pkt.json()['state']['steps'][4]['status'] == 'needs_attention'

        # Re-exporting and marking saved with fresh headers marks Step 5 done
        dl_res2 = client.post(
            f'/api/ui/projects/{pid}/work-record/export-bundle',
            headers=headers,
            json={'fields': {'export_scope': 'all'}},
        )
        assert dl_res2.status_code == 200
        pkt_res = client.post(
            f'/api/projects/{pid}/finish/step',
            headers=headers,
            json={
                'fields': {
                    'step_id': 'packet',
                    'action': 'mark_packet_saved',
                    'export_scope': 'all',
                    'exported_head_seq': dl_res2.headers['x-reading-room-export-head-seq'],
                    'exported_submission_id': dl_res2.headers['x-reading-room-export-submission-id'],
                }
            },
        )
        assert pkt_res.status_code == 200
        assert pkt_res.json()['state']['packet']['outdated'] is False
        assert pkt_res.json()['state']['steps'][4]['status'] == 'done'

        ver_res = client.get(f'/projects/{pid}/finish/verifier')
        assert ver_res.status_code == 200
        assert 'attachment; filename="work-record-verifier.html"' in ver_res.headers.get('content-disposition', '')
        assert ver_res.headers.get('cache-control') == 'no-store'
        assert ver_res.headers.get('x-content-type-options') == 'nosniff'
        assert '<!DOCTYPE html>' in ver_res.text
        assert 'work-record-verifier' in ver_res.text.lower() or 'record packet' in ver_res.text.lower()


def test_audit_regressions_blocking_findings_proofreading_tamper_agent_check_and_races(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression coverage for Step 1 blocking findings, proofreading observations, tamper/unreadable
    disclosure safety, agent-run checks, request_id replay, external seals, paused saves, stamp
    marker binding, missing-snapshot Studio passes, and concurrent work-record deletion."""
    books = tmp_path / 'books'
    src = make_docx(books / 'Synthetic' / 'Guide.docx', [('Heading1', 'Ch 1'), 'Synthetic source wording.'])
    lib = seed(books, [{'title': 'Guide', 'author': 'A. Author', 'paths': [src]}])
    proj = lib.create_project(title='Audit Edge Cases Project', work_record_enabled=True)
    pid = str(proj['id'])

    # (#5) Agent-run pre_submission_check is attributed to AI/agent activity, NOT author work
    from book_library.pre_submission_check import run_pre_submission_check
    run_pre_submission_check(
        lib,
        pid,
        text='# Draft\n\nClean synthetic prose.\n',
        fmt='md',
        filename='agent_checked.md',
        agent_name='SyntheticAgent',
        producer='agent_cli',
    )
    after_agent_check = finish_submit_page_data(lib, pid)
    tpl_agent = after_agent_check['disclosure']['template']['text']
    assert 'My recorded work for this project includes' not in tpl_agent
    assert 'Agent CLI ready-to-submit checks' in tpl_agent
    assert '1 agent-run ready-to-submit check' in tpl_agent

    # (#2 & #13) Studio pass with missing snapshot: no spurious missing_ai_chat_evidence,
    # AND Step 1 stays needs_attention while proofread_missing_snapshot is blocking!
    pass_missing = 'prf_missing_snap_001'
    work_records.record_project_activity(
        lib,
        pid,
        actor=Actor.agent('Studio AI Proofreader', 'reading_room_studio_ai'),
        entry_type='ai_revision',
        summary='Studio proofreading pass without snapshot.',
        details={
            'pass_id': pass_missing,
            'revision_kind': 'clean_pass',
            'provider': 'openai',
            'model': 'gpt-5.2',
            'level': 'everyday',
        },
        producer='reading_room_studio_ai',
        category='ai_assistance',
        attestation='system_recorded',
    )
    chk_missing = finish_submit_run_check(
        lib,
        pid,
        draft_source='text',
        text='# Draft\n\nClean prose without quotes.\n',
        fmt='md',
        filename='clean.md',
    )
    finding_kinds = {f['kind'] for f in chk_missing['report']['findings']}
    assert 'proofread_missing_snapshot' in finding_kinds
    assert 'missing_ai_chat_evidence' not in finding_kinds
    assert chk_missing['state']['steps'][0]['status'] == 'needs_attention'
    assert 'snapshot' in chk_missing['state']['steps'][0]['status_reason'].lower()

    # (#3) Explicit Studio 'rejected' overrides unconfirmed diff wording match ('observed_match_only'),
    # and unconfirmed diff observations without an author decision stay separate from 'accepted'.
    from book_library.work_record.finish_submit import summarize_proofreading_decisions
    mixed_passes = [
        {
            'producer': 'reading_room_studio_ai',
            'provider': 'openai',
            'model': 'gpt-5.2',
            'level': 'careful',
            'edits': [
                {
                    'edit_id': 'e_conflict',
                    'classification': 'adopted',
                    'confirmed': False,
                    'needs_author_confirmation': False,
                    'observed_match_only': True,
                    'review_decision': 'rejected',
                },
                {
                    'edit_id': 'e_obs_only',
                    'classification': 'adopted',
                    'confirmed': False,
                    'needs_author_confirmation': False,
                    'observed_match_only': True,
                    'review_decision': '',
                },
                {
                    'edit_id': 'e_confirmed',
                    'classification': 'adopted',
                    'confirmed': True,
                    'needs_author_confirmation': False,
                    'review_decision': '',
                },
            ],
            'comments': [],
        }
    ]
    ps = summarize_proofreading_decisions(mixed_passes)
    assert ps['rejected'] == 1
    assert ps['accepted'] == 1
    assert ps['observed_adopted'] == 1
    assert ps['unconfirmed_diff_observations'] == 1

    # (#7) request_id idempotency when reusing unchanged wording A -> B -> retry req=b must NOT revert B
    finish_submit_save_disclosure(lib, pid, disclosure_text='Wording A.', request_id='req_a')
    finish_submit_save_disclosure(lib, pid, disclosure_text='Wording A.', request_id='req_b')
    finish_submit_save_disclosure(lib, pid, disclosure_text='Wording B.', request_id='req_c')
    replay_b = finish_submit_save_disclosure(lib, pid, disclosure_text='Wording A.', request_id='req_b')
    assert replay_b['duplicate'] is True
    assert replay_b['state']['disclosure']['final_text'] == 'Wording B.'

    # (#8) Newer disclosure finalized via Project page / CLI seal becomes active wording with NO spurious reseal
    sealed_ext = lib.seal_work_record_submission(pid, disclosure_text='Wording C from CLI seal.')
    assert sealed_ext['submission']['submission_id']
    after_ext_seal = finish_submit_page_data(lib, pid)
    assert after_ext_seal['disclosure']['final_text'] == 'Wording C from CLI seal.'
    assert after_ext_seal['seal']['reseal_recommended'] is False

    # (#16) Stamp copy marker binds strictly to matching stamp_entry_id
    st1 = finish_submit_create_stamp(lib, pid, note='Stamp 1')
    st1_id = st1['state']['stamp']['latest_pre_seal']['entry_id']
    finish_submit_update_step(lib, pid, step_id='stamp', action='mark_copied', stamp_entry_id=st1_id)
    assert finish_submit_page_data(lib, pid)['stamp']['latest_pre_seal']['copied_at'] is not None
    # Creating a fresh stamp via CLI/Project page must NOT inherit st1's copied_at
    lib.produce_work_record_fingerprint(pid, note='Stamp 2 via CLI')
    after_st2 = finish_submit_page_data(lib, pid)
    assert after_st2['stamp']['latest_pre_seal']['entry_id'] != st1_id
    assert after_st2['stamp']['latest_pre_seal']['copied_at'] is None

    # (#12) Saving wording while paused clears saved_entry_id and saved_seq
    lib.set_project_work_record(pid, enabled=False)
    paused_save = finish_submit_save_disclosure(lib, pid, disclosure_text='Paused local wording D.')
    assert paused_save['state']['disclosure']['saved_entry_id'] is None
    assert paused_save['state']['disclosure']['saved_seq'] is None
    assert paused_save['state']['disclosure']['final_text'] == 'Paused local wording D.'
    lib.set_project_work_record(pid, enabled=True)

    # (#9) Omitting file/path with no_file=False raises ValueError directly
    with pytest.raises(ValueError, match='exported .docx or .pdf'):
        finish_submit_seal_submission(lib, pid, no_file=False)

    # (#11) Concurrent work-record deletion during create_stamp discards stale sidecar write
    import book_library.finish_submit as fs_mod
    real_produce = fs_mod.produce_work_record_fingerprint

    def _produce_then_delete(l, project_id_arg, **kw):
        res = real_produce(l, project_id_arg, **kw)
        l.delete_work_record(project_id_arg, confirm=True, confirm_project_id=project_id_arg, acknowledge_retention_risk=True)
        return res

    monkeypatch.setattr(fs_mod, 'produce_work_record_fingerprint', _produce_then_delete)
    finish_submit_create_stamp(lib, pid, note='Race stamp')
    monkeypatch.setattr(fs_mod, 'produce_work_record_fingerprint', real_produce)
    after_race_del = finish_submit_page_data(lib, pid)
    assert after_race_del['stamp']['latest_pre_seal'] is None
    assert after_race_del['steps'][2]['status'] == 'needs_attention'

    # (#4) Unreadable AND tampered work records return unavailable disclosure state (never fake zero-AI draft)
    finish_submit_save_disclosure(lib, pid, disclosure_text='Fresh wording before tamper.')
    real_inspect = work_records.work_record_store(lib).__class__.inspect

    def _fail_inspect(self, record_id):
        raise OSError('Simulated unreadable work record')

    monkeypatch.setattr(work_records.work_record_store(lib).__class__, 'inspect', _fail_inspect)
    unreadable_state = finish_submit_page_data(lib, pid)
    monkeypatch.setattr(work_records.work_record_store(lib).__class__, 'inspect', real_inspect)
    assert unreadable_state['work_record_verification_unavailable'] is True
    assert unreadable_state['disclosure']['template']['unavailable'] is True
    assert unreadable_state['disclosure']['draft_text'] == ''
    assert 'No generative AI assistance' not in unreadable_state['disclosure']['template']['text']
    assert unreadable_state['steps'][1]['status'] == 'needs_attention'

    wr_log = work_records.work_record_store(lib)._record_dir(pid) / 'entries.jsonl'
    raw = wr_log.read_text(encoding='utf-8')
    assert 'Fresh wording before tamper.' in raw
    wr_log.write_text(raw.replace('Fresh wording before tamper.', 'Tampered wording!'), encoding='utf-8')
    tampered_state = finish_submit_page_data(lib, pid)
    assert tampered_state['work_record_valid'] is False
    assert tampered_state['disclosure']['template']['unavailable'] is True
    assert tampered_state['disclosure']['draft_text'] == ''
    assert 'No generative AI assistance' not in tampered_state['disclosure']['template']['text']
    assert tampered_state['steps'][1]['status'] == 'needs_attention'


def test_save_a_external_seal_b_resave_a_appends_new_active_disclosure(tmp_path: Path) -> None:
    """Re-saving earlier wording A after an external seal with wording B must append a fresh entry
    so A becomes the active disclosure and resealing is recommended."""
    books = tmp_path / 'books'
    src = make_docx(books / 'Synthetic' / 'Guide.docx', [('Heading1', 'Ch 1'), 'Synthetic source wording.'])
    lib = seed(books, [{'title': 'Guide', 'author': 'A. Author', 'paths': [src]}])
    proj = lib.create_project(title='Disclosure Revert Project', work_record_enabled=True)
    pid = str(proj['id'])

    save_a1 = finish_submit_save_disclosure(lib, pid, disclosure_text='Wording A.')
    seq_a1 = int(save_a1['state']['disclosure']['saved_seq'])
    assert save_a1['state']['disclosure']['final_text'] == 'Wording A.'

    sealed_b = lib.seal_work_record_submission(pid, disclosure_text='Wording B from external seal.')
    seq_b = int(sealed_b['seal_entry']['seq'])
    assert seq_b > seq_a1
    mid_state = finish_submit_page_data(lib, pid)
    assert mid_state['disclosure']['final_text'] == 'Wording B from external seal.'
    assert mid_state['seal']['reseal_recommended'] is False

    # Re-saving wording A must NOT reuse seq_a1; it must append a fresh entry after seq_b.
    save_a2 = finish_submit_save_disclosure(lib, pid, disclosure_text='Wording A.')
    seq_a2 = int(save_a2['state']['disclosure']['saved_seq'])
    assert seq_a2 > seq_b
    assert save_a2['state']['disclosure']['final_text'] == 'Wording A.'
    assert save_a2['state']['seal']['reseal_recommended'] is True

    reloaded = finish_submit_page_data(Library(lib.root), pid)
    assert reloaded['disclosure']['final_text'] == 'Wording A.'
    assert reloaded['seal']['reseal_recommended'] is True


def test_reopening_acknowledged_blocking_finding_restores_step1_needs_attention(
    tmp_path: Path,
) -> None:
    """Blocking-capable findings acknowledged at check time must be retained so reopening them later
    immediately transitions Step 1 back to needs_attention without re-running the check."""
    from book_library.pre_submission_check import (
        acknowledge_pre_submission_finding,
        revoke_pre_submission_acknowledgment,
    )

    books = tmp_path / 'books'
    src = make_docx(books / 'Synthetic' / 'Guide.docx', [('Heading1', 'Ch 1'), 'Synthetic source wording.'])
    lib = seed(books, [{'title': 'Guide', 'author': 'A. Author', 'paths': [src]}])
    proj = lib.create_project(title='Reopen Finding Project', work_record_enabled=True)
    pid = str(proj['id'])

    work_records.record_project_activity(
        lib,
        pid,
        actor=Actor.agent('Studio AI Proofreader', 'reading_room_studio_ai'),
        entry_type='ai_revision',
        summary='Studio proofreading pass without baseline snapshot.',
        details={
            'pass_id': 'prf_reopen_001',
            'revision_kind': 'clean_pass',
            'provider': 'openai',
            'model': 'gpt-5.2',
            'level': 'everyday',
        },
        producer='reading_room_studio_ai',
        category='ai_assistance',
        attestation='system_recorded',
    )

    # First check reveals proofread_missing_snapshot; acknowledge it before running the check again.
    first_chk = finish_submit_run_check(
        lib,
        pid,
        draft_source='text',
        text='# Draft\n\nClean synthetic essay.\n',
        fmt='md',
        filename='essay.md',
    )
    snap_finding = next(
        f for f in first_chk['report']['findings'] if f['kind'] == 'proofread_missing_snapshot'
    )
    ack_res = acknowledge_pre_submission_finding(
        lib,
        pid,
        finding_kind='proofread_missing_snapshot',
        target_key=str(snap_finding['target']['target_key']),
        target_sha256=str(snap_finding['target']['target_sha256']),
        reason='Baseline snapshot verified separately.',
        finding_label=str(snap_finding['title']),
    )
    ack_id = str(ack_res['acknowledgment']['acknowledgment_id'])

    # Run the check WHILE the finding is already acknowledged -> report is ready and Step 1 is done.
    acked_chk = finish_submit_run_check(
        lib,
        pid,
        draft_source='text',
        text='# Draft\n\nClean synthetic essay.\n',
        fmt='md',
        filename='essay.md',
    )
    assert acked_chk['report']['ready'] is True
    assert acked_chk['state']['steps'][0]['status'] == 'done'

    # Reopen (revoke) the acknowledgment -> Step 1 must immediately flip back to needs_attention!
    revoke_pre_submission_acknowledgment(lib, pid, ack_id, reason='Reopened for second look.')
    after_reopen = finish_submit_page_data(lib, pid)
    assert after_reopen['steps'][0]['status'] == 'needs_attention'
    assert 'snapshot' in after_reopen['steps'][0]['status_reason'].lower()


def test_saved_disclosure_surfaces_in_exports_and_packets_with_redactions_and_tamper_withhold(
    tmp_path: Path,
) -> None:
    """Saved Step 2 AI disclosures surface cleanly in standalone Markdown/HTML exports and Record
    packets (unsealed and newer-than-seal), while respecting visible redactions and tamper withholding."""
    books = tmp_path / 'books'
    src = make_docx(books / 'Synthetic' / 'Guide.docx', [('Heading1', 'Ch 1'), 'Synthetic source wording.'])
    lib = seed(books, [{'title': 'Guide', 'author': 'A. Author', 'paths': [src]}])
    proj = lib.create_project(title='Export Disclosure Project', work_record_enabled=True)
    pid = str(proj['id'])

    # 1. Unsealed Step 2 disclosure (skipped sealing)
    unsealed_text = 'Author wrote all prose; Step 2 unsealed wording <safe>.'
    finish_submit_save_disclosure(lib, pid, disclosure_text=unsealed_text)

    md_unsealed = lib.export_work_record(pid, fmt='md')['content']
    html_unsealed = lib.export_work_record(pid, fmt='html')['content']
    assert '## Finalized AI disclosure statement' in md_unsealed
    assert 'Saved AI disclosure statement (unsealed)' in md_unsealed
    assert 'Step 2 unsealed wording' in md_unsealed
    assert '<safe>' not in md_unsealed
    assert 'id="finalized-ai-disclosure"' in html_unsealed
    assert 'Saved AI disclosure statement (unsealed)' in html_unsealed
    assert 'Step 2 unsealed wording &lt;safe&gt;.' in html_unsealed

    bundle_unsealed = lib.export_submission_bundle(pid)
    with zipfile.ZipFile(io.BytesIO(bundle_unsealed['zip_bytes'])) as zf:
        pkt_md = zf.read('index.md').decode('utf-8')
        pkt_html = zf.read('index.html').decode('utf-8')
    assert 'Saved AI disclosure statement (unsealed)' in pkt_md
    assert 'Step 2 unsealed wording' in pkt_md
    assert 'Saved AI disclosure statement (unsealed)' in pkt_html
    assert 'Step 2 unsealed wording &lt;safe&gt;.' in pkt_html
    assert verify_bundle_zip(bundle_unsealed['zip_bytes'])['valid'] is True

    # 2. Sealed wording V1 followed by newer Step 2 wording V2 (not yet resealed)
    lib.seal_work_record_submission(pid, disclosure_text='Sealed disclosure V1 wording.')
    updated_text = 'Updated V2 wording containing PRIVATE-TOKEN-999 after seal.'
    saved_v2 = finish_submit_save_disclosure(lib, pid, disclosure_text=updated_text)
    v2_entry_id = str(saved_v2['state']['disclosure']['saved_entry_id'])

    md_newer = lib.export_work_record(pid, fmt='md')['content']
    html_newer = lib.export_work_record(pid, fmt='html')['content']
    assert 'Sealed disclosure V1 wording.' in md_newer
    assert 'Newer saved AI disclosure statement (unsealed — saved after latest Submission seal)' in md_newer
    assert 'Updated V2 wording containing PRIVATE-TOKEN-999 after seal.' in md_newer
    assert 'Sealed disclosure V1 wording.' in html_newer
    assert 'Newer saved AI disclosure statement (unsealed — saved after latest Submission seal)' in html_newer
    assert 'Updated V2 wording containing PRIVATE-TOKEN-999 after seal.' in html_newer

    bundle_newer = lib.export_submission_bundle(pid)
    with zipfile.ZipFile(io.BytesIO(bundle_newer['zip_bytes'])) as zf:
        pkt_md_2 = zf.read('index.md').decode('utf-8')
        pkt_html_2 = zf.read('index.html').decode('utf-8')
    assert 'Sealed disclosure V1 wording.' in pkt_md_2
    assert 'Newer saved AI disclosure statement (saved after latest Submission seal — not yet resealed)' in pkt_md_2
    assert 'Updated V2 wording containing PRIVATE-TOKEN-999 after seal.' in pkt_md_2
    assert 'Sealed disclosure V1 wording.' in pkt_html_2
    assert 'Updated V2 wording containing PRIVATE-TOKEN-999 after seal.' in pkt_html_2
    assert verify_bundle_zip(bundle_newer['zip_bytes'])['valid'] is True

    # 3. Visible redaction on details.disclosure_text of the Step 2 entry
    start_idx = updated_text.index('PRIVATE-TOKEN-999')
    end_idx = start_idx + len('PRIVATE-TOKEN-999')
    lib.redact_work_record_entry(
        pid,
        entry_id=v2_entry_id,
        field='details.disclosure_text',
        start=start_idx,
        end=end_idx,
        reason='Hide private identifier.',
    )

    md_red = lib.export_work_record(pid, fmt='md')['content']
    html_red = lib.export_work_record(pid, fmt='html')['content']
    assert 'PRIVATE-TOKEN-999' not in md_red
    assert 'PRIVATE-TOKEN-999' not in html_red
    assert '[Redacted' in md_red
    assert 'Redacted' in html_red

    bundle_red = lib.export_submission_bundle(pid)
    with zipfile.ZipFile(io.BytesIO(bundle_red['zip_bytes'])) as zf:
        pkt_md_r = zf.read('index.md').decode('utf-8')
        pkt_html_r = zf.read('index.html').decode('utf-8')
        pkt_manifest_r = zf.read('manifest.json').decode('utf-8')
    assert 'PRIVATE-TOKEN-999' not in pkt_md_r
    assert 'PRIVATE-TOKEN-999' not in pkt_html_r
    assert 'PRIVATE-TOKEN-999' not in pkt_manifest_r
    assert REDACTED_BUNDLE_NOTICE in pkt_md_r
    assert REDACTED_BUNDLE_NOTICE in pkt_html_r
    assert verify_bundle_zip(bundle_red['zip_bytes'])['valid'] is True

    # 4. Tampered chain (content_withheld=True): zero disclosure text leaked anywhere
    wr_log = work_records.work_record_store(lib)._record_dir(pid) / 'entries.jsonl'
    raw_log = wr_log.read_text(encoding='utf-8')
    assert 'Sealed disclosure V1 wording.' in raw_log
    wr_log.write_text(raw_log.replace('Sealed disclosure V1 wording.', 'Tampered seal wording!'), encoding='utf-8')

    md_tampered = lib.export_work_record(pid, fmt='md')['content']
    html_tampered = lib.export_work_record(pid, fmt='html')['content']
    assert 'Tampered seal wording!' not in md_tampered
    assert 'Updated V2 wording' not in md_tampered
    assert 'Tampered seal wording!' not in html_tampered
    assert 'Updated V2 wording' not in html_tampered

    bundle_tampered = lib.export_submission_bundle(pid)
    assert bundle_tampered['content_withheld'] is True
    with zipfile.ZipFile(io.BytesIO(bundle_tampered['zip_bytes'])) as zf:
        pkt_md_t = zf.read('index.md').decode('utf-8')
        pkt_html_t = zf.read('index.html').decode('utf-8')
    assert 'Tampered seal wording!' not in pkt_md_t
    assert 'Updated V2 wording' not in pkt_md_t
    assert 'Tampered seal wording!' not in pkt_html_t
    assert 'Updated V2 wording' not in pkt_html_t
