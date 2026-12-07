"""Comprehensive tests for lean pre-submission check across core, CLI, Agent CLI, and HTTP API.

All sources, drafts, policies, and work-record payloads use 100% synthetic prose.
"""

from __future__ import annotations

import ast
import base64
import importlib
import json
import os
from pathlib import Path
import stat
import sys
import typing
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from book_library import cli, work_records
from book_library.agent_checkpoint import PolicyRefusalError
from book_library.service import Library
from book_library.web import create_app
from book_library.work_record import (
    ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE,
    LOG_FILENAME,
    PRE_SUBMISSION_SEVERITY_ORDER,
    WorkRecordIntegrityError,
    build_ai_disclosure_draft,
    compute_ai_activity_tallies,
    extract_course_ai_level,
    format_pre_submission_text,
)
from test_service import docx as make_source_docx, seed


ORIGIN = 'http://127.0.0.1:18765'
_W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
_R_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'


def _xml_escape(text: str) -> str:
    return (
        text.replace('&', '&amp;')
        .replace('<', '&lt;')
        .replace('>', '&gt;')
        .replace('"', '&quot;')
    )


def _write_draft_docx(
    path: Path,
    *,
    body_paragraphs: list[str | dict],
    footnotes: list[tuple[str, str]] | None = None,
) -> Path:
    """Create a synthetic .docx draft supporting body paragraphs and Word footnotes."""
    styles_xml = (
        f'<w:styles xmlns:w="{_W_NS}">'
        '<w:style w:type="paragraph" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="Heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
        '</w:styles>'
    )
    body_parts: list[str] = []
    for para in body_paragraphs:
        if isinstance(para, str):
            para = {'runs': [{'text': para}]}
        style_id = para.get('style', 'Normal')
        inner = f'<w:pPr><w:pStyle w:val="{style_id}"/></w:pPr>'
        for run in para.get('runs', []):
            if 'footnote_id' in run:
                inner += f'<w:r><w:footnoteReference w:id="{_xml_escape(str(run["footnote_id"]))}"/></w:r>'
            else:
                inner += f'<w:r><w:t xml:space="preserve">{_xml_escape(run["text"])}</w:t></w:r>'
        body_parts.append(f'<w:p>{inner}</w:p>')
    doc_xml = (
        f'<w:document xmlns:w="{_W_NS}" xmlns:r="{_R_NS}">'
        f'<w:body>{"".join(body_parts)}</w:body>'
        '</w:document>'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, 'w') as zf:
        zf.writestr(
            '[Content_Types].xml',
            '<Types xmlns="http://schemas.openxmlformats.org/package/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '</Types>',
        )
        zf.writestr('word/styles.xml', styles_xml)
        zf.writestr('word/document.xml', doc_xml)
        if footnotes is not None:
            fn_xml = [
                f'<w:footnotes xmlns:w="{_W_NS}">',
                '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:t>---</w:t></w:r></w:p></w:footnote>',
            ]
            for fid, ftext in footnotes:
                fn_xml.append(
                    f'<w:footnote w:type="normal" w:id="{_xml_escape(fid)}">'
                    f'<w:p><w:r><w:footnoteRef/></w:r><w:r><w:t xml:space="preserve">{_xml_escape(ftext)}</w:t></w:r></w:p>'
                    '</w:footnote>'
                )
            fn_xml.append('</w:footnotes>')
            zf.writestr('word/footnotes.xml', ''.join(fn_xml))
    return path


def _seed_library(tmp_path: Path) -> Library:
    root = tmp_path / 'books'
    src_a = make_source_docx(
        root / 'Harbor Guide' / 'Harbor.docx',
        [
            ('Heading1', 'Publication'),
            'Harbor Guide by Jane Doe, Example Press, 2024.',
            ('Heading1', 'Chapter 1: Morning Tides'),
            'Copper birds gather beside the river. A thread connects their stories.',
            ('Heading1', 'Chapter 2: Night Watch'),
            'Lantern beacons shine across the quiet channel.',
        ],
    )
    src_ocr = make_source_docx(
        root / 'Field Ledger' / 'Ledger.docx',
        [
            ('Heading1', 'Section 1'),
            'Cedar ferns grow along the shaded granite ridge.',
        ],
    )
    lib = seed(
        root,
        [
            {
                'title': 'Harbor Guide',
                'author': 'Jane Doe',
                'paths': [src_a],
                'metadata': {'publisher': 'Example Press', 'year': 2024},
            },
            {
                'title': 'Field Ledger',
                'author': 'Robin Dale',
                'paths': [src_ocr],
                'metadata': {
                    'publisher': 'Granite Press',
                    'year': 2023,
                    'pdf_text_layer': {'status': 'ocr', 'ocr': {'status': 'completed'}},
                },
            },
        ],
    )
    return lib


def _csrf_headers(client: TestClient) -> dict[str, str]:
    boot = client.get('/api/ui/bootstrap')
    assert boot.status_code == 200
    token = boot.json()['csrf']
    return {
        'Origin': ORIGIN,
        'X-CSRF-Token': token,
        'Content-Type': 'application/json',
    }


def _run_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], root: Path, *argv: str):
    monkeypatch.setattr(sys, 'argv', ['library', '--root', str(root), *argv])
    code = cli.main()
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_work_record_package_stays_pure_stdlib_and_type_hints_resolve():
    """Guard pure-stdlib work_record invariant and runtime typing resolution."""
    pkg_dir = Path(__file__).resolve().parents[1] / 'src' / 'book_library' / 'work_record'
    stdlib = sys.stdlib_module_names
    work_record_modules = {p.stem for p in pkg_dir.glob('*.py') if p.stem != '__init__'}
    for py_path in sorted(pkg_dir.glob('*.py')):
        tree = ast.parse(py_path.read_text(encoding='utf-8'), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split('.')[0]
                    assert top in stdlib, f'{py_path.name} imports non-stdlib module {alias.name}'
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    assert node.module is not None
                    top = node.module.split('.')[0]
                    assert top in stdlib, f'{py_path.name} imports non-stdlib module {node.module}'
                else:
                    assert node.level == 1, f'{py_path.name} escapes work_record package via relative import'
                    if node.module:
                        mod_top = node.module.split('.')[0]
                        assert mod_top in work_record_modules, f'{py_path.name} imports unknown module {node.module}'

    for mod_name in (
        'book_library.work_record.models',
        'book_library.work_record.pre_submission',
        'book_library.work_record.export',
        'book_library.pre_submission_check',
        'book_library.projects',
        'book_library.work_records',
        'book_library.service',
        'book_library.work_record_web',
        'book_library.ui_models',
        'book_library.ui_routes',
    ):
        mod = importlib.import_module(mod_name)
        for obj_name in dir(mod):
            obj = getattr(mod, obj_name)
            if callable(obj) and getattr(obj, '__module__', None) == mod.__name__:
                try:
                    typing.get_type_hints(obj)
                except TypeError:
                    pass


def test_assistive_technology_never_counted_as_ai_and_opt_in_sentence(tmp_path):
    """Read-aloud sessions and OCR intake produce NO AI assistance; neutral opt-in stays off by default."""
    lib = _seed_library(tmp_path)
    course = lib.create_course(
        term='Spring 2027',
        title='Field Seminar',
        ai_policy='AI permitted for brainstorming only; disclose any AI tools used.',
    )
    proj = lib.create_project(title='Granite Notes', course_id=course['id'])
    pid = proj['id']
    assert proj['include_assistive_technology_disclosure'] is False

    # Record multiple read-aloud sessions and cite an OCR-processed source (zero AI tools).
    author = {'kind': 'user', 'id': 'author', 'name': 'Seth'}
    lib.record_work_entry(
        pid,
        actor=author,
        entry_type='read_aloud',
        summary='Listened to Harbor Guide chapter 1 via read-aloud',
    )
    lib.record_work_entry(
        pid,
        actor=author,
        entry_type='read_aloud',
        summary='Listened to draft paragraph two via read-aloud',
    )
    ledger_hit = lib.search('"Cedar ferns"')['direct'][0]
    lib.mark_read(pid, passage_id=ledger_hit['id'], note='Reviewed OCR source')

    draft = tmp_path / 'clean_draft.md'
    draft.write_text(
        'As Field Ledger observes, "Cedar ferns grow along the shaded granite ridge." (Field Ledger, Section 1)\n',
        encoding='utf-8',
    )

    # Record an author work-record quotation verification or quote cleanly from Field Ledger without an invalid locator.
    report_default = lib.pre_submission_check(pid, file_path=draft)
    assert report_default['sections']['record_completeness']['has_ai_assistance'] is False
    assert report_default['soft_gate'] is True
    assert report_default['blocks_submission'] is False
    completeness = report_default['sections']['record_completeness']
    assert completeness['has_ai_assistance'] is False
    assert completeness['agent_cli_action_count'] == 0
    assert completeness['proofread_pass_count'] == 0
    assert completeness['manual_ai_count'] == 0
    assert completeness['read_aloud_count'] == 2

    draft_text = report_default['disclosure_draft']['text']
    assert 'no generative ai' in draft_text.lower()
    assert 'AI permitted for brainstorming only' in draft_text
    assert ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE not in draft_text
    assert 'assistive technology' not in draft_text.lower()
    for forbidden in ('disability', 'diagnosis', 'accommodation', 'mcp'):
        assert forbidden not in draft_text.lower()
        assert forbidden not in json.dumps(report_default).lower()

    # Author explicitly enables the optional assistive-technology disclosure sentence per project.
    updated = lib.set_project_assistive_technology_disclosure(pid, enabled=True)
    assert updated['include_assistive_technology_disclosure'] is True

    # Remembered across subsequent checks when include_assistive_tech is omitted.
    report_opted_in = lib.pre_submission_check(pid, file_path=draft)
    assert report_opted_in['sections']['record_completeness']['has_ai_assistance'] is False
    opted_text = report_opted_in['disclosure_draft']['text']
    assert report_opted_in['disclosure_draft']['include_assistive_technology_disclosure'] is True
    assert ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE in opted_text
    assert 'no generative ai' in opted_text.lower()
    assert report_opted_in['disclosure_draft']['sentence_count'] <= 4
    for forbidden in ('disability', 'diagnosis', 'accommodation', 'mcp'):
        assert forbidden not in opted_text.lower()

    # Toggling back off persists False cleanly.
    updated_off = lib.set_project_assistive_technology_disclosure(pid, enabled=False)
    assert updated_off['include_assistive_technology_disclosure'] is False
    report_off = lib.pre_submission_check(pid, file_path=draft)
    assert ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE not in report_off['disclosure_draft']['text']


def test_course_ai_level_echoed_verbatim_without_taxonomy_inference():
    """Echo explicit policy wording verbatim; claim nothing when policy names no level."""
    assert extract_course_ai_level(
        'Course policy uses AI Assessment Scale Level 2 (idea generation only).'
    ) == 'AI Assessment Scale Level 2'
    assert extract_course_ai_level(
        'AI permitted for brainstorming only; do not generate prose.'
    ) == 'AI permitted for brainstorming only'
    assert extract_course_ai_level(
        'Level 1: No AI allowed on any assignment.'
    ) == 'No AI allowed on any assignment'

    # Policy naming no AI-use level or category produces None and claims no level.
    no_level_policy = 'Please submit papers in 12-point serif font with standard citations.'
    assert extract_course_ai_level(no_level_policy) is None

    tallies = compute_ai_activity_tallies([])
    draft = build_ai_disclosure_draft(
        tallies=tallies,
        proofread_summaries=[],
        course_ai_level=extract_course_ai_level(no_level_policy),
        course_ai_level_source=no_level_policy,
        include_assistive_technology_disclosure=False,
    )
    assert draft['course_ai_level'] is None
    assert 'AI Assessment Scale' not in draft['text']
    assert 'no generative ai' in draft['text'].lower()
    assert 2 <= draft['sentence_count'] <= 4


def test_five_section_report_docx_body_footnotes_proofreading_notes_and_remediation(tmp_path):
    """Verify 5-section report, severity order, remediation, ack persistence/expiration, and soft gate."""
    lib = _seed_library(tmp_path)
    course = lib.create_course(
        term='Fall 2027',
        title='Textual Craft',
        ai_policy='AI Assessment Scale Level 2: AI permitted for brainstorming and local proofreading.',
    )
    proj = lib.create_project(title='Harbor Essay', course_id=course['id'])
    pid = proj['id']

    # 1) Create initial draft snapshot and record a proofreading pass with 4 edits (no linked chat/evidence yet).
    base_md = tmp_path / 'proof_base.md'
    base_md.write_text(
        'Paragraph one has teh spelling issue.\n'
        'Lantern beacons shine across the quiet channel.\n'
        'Morning mists fade slowly.\n'
        'Repeated phrase appears here and Repeated phrase appears there.\n',
        encoding='utf-8',
    )
    snap = lib.snapshot_proofread_draft(pid, draft_path=base_md, agent_name='codex-cli')
    edits_payload = {
        'edits': [
            {
                'edit_id': 'ed_adopted',
                'anchor': 'Paragraph 1',
                'category': 'spelling',
                'before': 'teh spelling',
                'after': 'the spelling',
                'note': 'Typo fix',
            },
            {
                'edit_id': 'ed_rejected',
                'anchor': 'Paragraph 2',
                'category': 'spelling',
                'before': 'quiet channel',
                'after': 'calm channel',
                'note': 'Lexical variation',
            },
            {
                'edit_id': 'ed_rewritten',
                'anchor': 'Paragraph 3',
                'category': 'punctuation',
                'before': 'Morning mists fade slowly.',
                'after': 'Morning mists vanish rapidly.',
                'note': 'Pacing',
            },
            {
                'edit_id': 'ed_ambig',
                'anchor': 'Paragraph 4',
                'category': 'grammar',
                'before': 'Repeated phrase',
                'after': 'Revised phrase',
                'note': 'Clarity',
            },
        ],
    }
    proof_pass = lib.record_proofread_pass(
        pid,
        agent_name='codex-cli',
        snapshot_id=snap['snapshot']['snapshot_id'],
        edits_payload=edits_payload,
        producer='agent_cli',
    )
    pass_id = proof_pass['pass_id']

    # 2) Add an agent-dictated Work note (pending confirmation).
    note_res = lib.add_work_note(
        pid,
        note_category='drafting',
        text='Remember to verify footnote page number for Harbor Guide.',
        actor={'kind': 'agent', 'id': 'codex-cli', 'name': 'codex-cli'},
        producer='agent_cli',
    )
    note_id = note_res['details']['note_id']

    # 3) Exported .docx draft has:
    #    - body quote discrepancy ("Silver birds gather beside the river.")
    #    - footnote quote/locator discrepancy ("Lantern beacons blaze across the loud channel." with bad page)
    #    - reconciled proofread outcomes: adopted ("near the river"), rejected ("quiet channel"),
    #      rewritten ("Morning mists drift at dawn."), ambiguous ("Harbor bells ring gently." — close to after!)
    draft_docx = _write_draft_docx(
        tmp_path / 'final_submission.docx',
        body_paragraphs=[
            'Quote check: "Silver birds gather beside the river." (Harbor Guide, Chapter 1).',
            'Paragraph one has the spelling issue.',
            {'runs': [{'text': 'Lantern beacons shine across the quiet channel.'}, {'footnote_id': '1'}]},
            'Morning mists drift toward dawn.',
            'Repeated phrase appears here and Revised phrase appears there.',
        ],
        footnotes=[
            ('1', 'Jane Doe, Harbor Guide (Example Press, 2024), p. 999: "Lantern beacons blaze across the loud channel."'),
        ],
    )

    report = lib.pre_submission_check(pid, file_path=draft_docx)
    assert report['ready'] is False
    assert report['ready_status'] == 'needs_review'
    assert report['soft_gate'] is True
    assert report['blocks_submission'] is False

    # Report sections + AI disclosure draft cover all pre-submission areas (including footnotes).
    assert set(report['sections'].keys()) == {
        'quotations',
        'footnotes',
        'proofreading',
        'work_notes',
        'record_completeness',
    }
    assert report['counts']['total_footnotes'] == 1
    assert 'disclosure_draft' in report
    # Findings ordered strictly by severity_rank.
    ranks = [f['severity_rank'] for f in report['findings']]
    assert ranks == sorted(ranks)
    kinds = {f['kind'] for f in report['findings']}
    sections = {f['section'] for f in report['findings']}
    assert 'quotations' in sections
    assert 'proofread_ambiguous_edit' in kinds
    assert 'pending_work_note' in kinds
    assert 'missing_ai_chat_evidence' in kinds

    # Check body & footnote quotation findings both caught.
    locations = ' | '.join(
        str(f['target'].get('draft_location', ''))
        for f in report['findings']
        if f.get('remediation_kind') == 'quotation'
    )
    assert 'footnote' in locations.lower()

    # Reconciled proofreading outcomes present.
    passes = report['sections']['proofreading']['passes']
    assert len(passes) == 1
    assert passes[0]['adopted_count'] == 1
    assert passes[0]['rejected_count'] == 1
    assert passes[0]['rewritten_count'] == 1
    assert passes[0]['ambiguous_count'] == 1

    # Soft gate NEVER blocks work-record export even while needs_review!
    exported = lib.export_work_record(pid, fmt='md')
    assert exported['content']

    # Listenable text format works cleanly and never mentions MCP.
    spoken = format_pre_submission_text(report)
    assert 'Ready-to-submit check' in spoken
    assert 'MCP' not in spoken
    assert 'Agent CLI' in spoken

    # Chained entry recorded & chain verifies cleanly.
    wr = lib.project_work_record(pid)
    assert any(e['entry_type'] == 'pre_submission_check' for e in wr['entries'])
    verify = lib.verify_work_record(pid)
    assert verify['valid'] is True

    # 4) Remediate all blockers:
    #    - confirm agent work note
    lib.confirm_work_note(pid, note_id, note='Verified note scope')
    #    - resolve ambiguous proofread edit
    lib.confirm_proofread_decisions(
        pid,
        pass_id=pass_id,
        decisions={'ed_ambig': 'rewritten'},
        note='Confirmed author rewrite',
    )
    #    - acknowledge quotation discrepancy findings and missing chat evidence finding
    for finding in report['findings']:
        if finding.get('remediation_kind') == 'quotation':
            target = finding['target']
            lib.acknowledge_quotation_discrepancy(
                pid,
                quote_text=target['quote_text'],
                quote_sha256=target['quote_sha256'],
                cited_locator=target['cited_locator'],
                locator_sha256=target['locator_sha256'],
                issue_status=target['issue_status'],
                reason='Intentional synthetic test paraphrase',
                draft_label=target['draft_location'],
                source_work_id=target.get('source_work_id') or None,
                source_passage_id=target.get('source_passage_id') or None,
            )
        elif finding['kind'] == 'missing_ai_chat_evidence':
            target = finding['target']
            # Test idempotent retry with request_id.
            ack1 = lib.acknowledge_pre_submission_finding(
                pid,
                finding_kind=target['finding_kind'],
                target_key=target['target_key'],
                target_sha256=target['target_sha256'],
                reason='Used inline CLI session without saved transcript',
                finding_label=finding['title'],
                request_id='req_ack_chat_1',
            )
            ack2 = lib.acknowledge_pre_submission_finding(
                pid,
                finding_kind=target['finding_kind'],
                target_key=target['target_key'],
                target_sha256=target['target_sha256'],
                reason='Used inline CLI session without saved transcript',
                finding_label=finding['title'],
                request_id='req_ack_chat_1',
            )
            assert ack1['acknowledgment']['acknowledgment_id'] == ack2['acknowledgment']['acknowledgment_id']
            assert ack2.get('duplicate') is True or ack2.get('already_acknowledged') is True

    # Re-run: acknowledgments persist and status is ready!
    report_ready = lib.pre_submission_check(pid, file_path=draft_docx)
    assert report_ready['ready'] is True
    assert report_ready['ready_status'] == 'ready'
    assert report_ready['counts']['blocking_count'] == 0
    assert report_ready['counts']['acknowledged_count'] >= 1
    assert report_ready['counts']['pending_work_note_count'] == 0

    # Check .md draft parity runs cleanly too.
    draft_md = tmp_path / 'final_submission.md'
    draft_md.write_text(
        '"Copper birds gather beside the river." (Harbor Guide, Chapter 1)\n',
        encoding='utf-8',
    )
    report_md = lib.pre_submission_check(pid, file_path=draft_md)
    assert report_md['draft']['format'] == 'md'
    assert 'AI Assessment Scale Level 2' in report_md['disclosure_draft']['course_ai_level']

    # Modifying the underlying draft quote expires its prior quotation acknowledgment cleanly.
    draft_docx_changed = _write_draft_docx(
        tmp_path / 'final_submission_v2.docx',
        body_paragraphs=[
            'Quote check: "Golden birds gather beside the river." (Harbor Guide, Chapter 1).',
            'Paragraph one has the spelling issue.',
            {'runs': [{'text': 'Lantern beacons shine across the quiet channel.'}, {'footnote_id': '1'}]},
            'Morning mists drift toward dawn.',
            'Repeated phrase appears here and Revised phrase appears there.',
        ],
        footnotes=[
            ('1', 'Jane Doe, Harbor Guide (Example Press, 2024), p. 999: "Lantern beacons blaze across the loud channel."'),
        ],
    )
    report_expired = lib.pre_submission_check(pid, file_path=draft_docx_changed)
    assert report_expired['ready'] is False
    assert any(
        f.get('remediation_kind') == 'quotation' and not f['acknowledged'] and f.get('expired_acknowledgment')
        for f in report_expired['findings']
    )

    # Revoking a pre-submission ack returns blocking count > 0 and drops ready back to False.
    acks = lib.pre_submission_acknowledgments(pid)
    assert acks
    target_ack = acks[0]
    lib.revoke_pre_submission_acknowledgment(pid, target_ack['acknowledgment_id'], reason='Double-checking evidence')
    report_reopened = lib.pre_submission_check(pid, file_path=draft_docx)
    assert report_reopened['ready'] is False

    # Re-acknowledge missing_ai_chat_evidence, then attach external_chat evidence -> state hash changes,
    # evidence completeness resolves cleanly!
    chat_file = tmp_path / 'chat_log.txt'
    chat_file.write_text('Agent CLI session log summary.', encoding='utf-8')
    lib.attach_work_record_evidence(
        pid,
        chat_file,
        kind='external_chat',
        source_label='Codex CLI session log',
    )
    report_with_evidence = lib.pre_submission_check(pid, file_path=draft_docx)
    assert not any(f['kind'] == 'missing_ai_chat_evidence' for f in report_with_evidence['findings'])


def test_fail_closed_guards_tampered_chain_archived_and_unsafe_paths(tmp_path):
    """Fail closed on archived projects, tampered hash chains, symlinks, and direct add-entry calls."""
    lib = _seed_library(tmp_path)
    proj = lib.create_project(title='Guarded Project')
    pid = proj['id']
    lib.set_project_work_record(pid, enabled=True)

    draft = tmp_path / 'draft.txt'
    draft.write_text('Plain synthetic draft sentence.\n', encoding='utf-8')

    # Direct add-entry with pre-submission system entry types is blocked.
    with pytest.raises(ValueError):
        work_records.record_project_entry(
            lib,
            pid,
            actor={'kind': 'user', 'id': 'author', 'name': 'Seth'},
            entry_type='pre_submission_check',
            summary='Spoofed check',
        )

    # Symlink draft fails closed.
    link_draft = tmp_path / 'link.txt'
    os.symlink(draft, link_draft)
    with pytest.raises(Exception):
        lib.pre_submission_check(pid, file_path=link_draft)

    # Tampered hash chain fails closed.
    log_path = next((lib.root / '.library').rglob(LOG_FILENAME))
    lines = log_path.read_text(encoding='utf-8').splitlines()
    obj = json.loads(lines[0])
    obj['summary'] = 'Tampered summary'
    lines[0] = json.dumps(obj)
    log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    with pytest.raises(WorkRecordIntegrityError):
        lib.pre_submission_check(pid, file_path=draft)

    # Archived project fails closed.
    proj2 = lib.create_project(title='Archived Project')
    lib.archive_project(proj2['id'])
    with pytest.raises(Exception):
        lib.pre_submission_check(proj2['id'], file_path=draft)


def test_cli_agent_cli_and_web_api_parity_and_csrf_guards(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Verify CLI, Agent CLI policy enforcement, HTML/API HTTP parity, CSRF 403, and HTML escaping."""
    lib = _seed_library(tmp_path)
    course = lib.create_course(
        term='Winter 2027',
        title='Parity Studies',
        ai_policy='AI permitted for proofreading only.',
    )
    proj = lib.create_project(title='Parity Paper', course_id=course['id'])
    pid = proj['id']
    draft = tmp_path / 'parity.md'
    draft.write_text('"Silver birds gather beside the river." <script>alert(1)</script>\n', encoding='utf-8')

    # CLI JSON run.
    code, out, _err = _run_cli(
        monkeypatch,
        capsys,
        lib.root,
        'work-record',
        'pre-submission-check',
        '--project',
        pid,
        '--draft',
        str(draft),
        '--json',
    )
    assert code == 0
    cli_payload = json.loads(out)
    assert cli_payload['ready'] is False
    assert cli_payload['counts']['quotation_open_discrepancies'] >= 1

    # CLI project toggle for assistive-tech disclosure works and remembers per project.
    code_on, out_on, _ = _run_cli(
        monkeypatch,
        capsys,
        lib.root,
        'project',
        'update',
        pid,
        '--include-assistive-tech',
        '--json',
    )
    assert code_on == 0
    assert json.loads(out_on)['include_assistive_technology_disclosure'] is True

    # Agent CLI is allowed normally and logs agent-attributed check, while author-only commands refuse.
    code_agent, out_agent, _ = _run_cli(
        monkeypatch,
        capsys,
        lib.root,
        'work-record',
        'pre-submission-check',
        '--project',
        pid,
        '--draft',
        str(draft),
        '--agent-name',
        'codex-cli',
        '--json',
    )
    assert code_agent == 0
    _ = json.loads(out_agent)
    wr_after_agent = lib.project_work_record(pid)
    agent_entries = [e for e in wr_after_agent['entries'] if e['entry_type'] == 'pre_submission_check' and e['actor']['kind'] == 'agent']
    assert len(agent_entries) >= 1

    # Record an Agent CLI search action via CLI, then verify count and completeness reminder.
    code_search, _out_search, _ = _run_cli(
        monkeypatch,
        capsys,
        lib.root,
        'search',
        'Copper birds',
        '--project',
        pid,
        '--agent-name',
        'codex-cli',
        '--json',
    )
    assert code_search == 0
    subsequent = lib.pre_submission_check(pid, file_path=draft)
    assert subsequent['counts']['agent_cli_action_count'] >= 1
    assert any(f['kind'] == 'missing_ai_chat_evidence' for f in subsequent['findings'])

    code_refused, out_refused, err_refused = _run_cli(
        monkeypatch,
        capsys,
        lib.root,
        'work-record',
        'pre-submission-check',
        '--project',
        pid,
        '--draft',
        str(draft),
        '--agent-name',
        'codex-cli',
        '--include-assistive-tech',
        '--json',
    )
    assert code_refused != 0
    assert 'author' in (out_refused + err_refused).lower()

    with pytest.raises(PolicyRefusalError):
        lib.pre_submission_check(
            pid,
            file_path=draft,
            agent_name='codex-cli',
            include_assistive_tech=True,
        )

    # Enforcing forbid_search blocks Agent CLI pre-submission-check.
    lib.update_project(pid, ai_policy_restrictions={'forbid_search': True})
    code_blocked, out_blocked, err_blocked = _run_cli(
        monkeypatch,
        capsys,
        lib.root,
        'work-record',
        'pre-submission-check',
        '--project',
        pid,
        '--draft',
        str(draft),
        '--agent-name',
        'codex-cli',
        '--json',
    )
    assert code_blocked != 0
    assert 'forbid_search' in (out_blocked + err_blocked)

    with pytest.raises(PolicyRefusalError):
        lib.pre_submission_check(pid, file_path=draft, agent_name='codex-cli')

    # Web API + CSRF / Origin checks + HTML export escaping.
    app = create_app(lib)
    with TestClient(app, base_url=ORIGIN) as client:
        headers = _csrf_headers(client)

        # Missing CSRF -> 403
        res_nocsrf = client.post(
            f'/api/projects/{pid}/work-record/pre-submission-check',
            headers={'Origin': ORIGIN, 'Content-Type': 'application/json'},
            json={'fields': {'draft_text': '"Copper birds gather beside the river."', 'draft_format': 'md'}},
        )
        assert res_nocsrf.status_code == 403

        # Wrong Origin -> 403
        res_bad_origin = client.post(
            f'/api/projects/{pid}/work-record/pre-submission-check',
            headers={**headers, 'Origin': 'https://evil.example'},
            json={'fields': {'draft_text': '"Copper birds gather beside the river."', 'draft_format': 'md'}},
        )
        assert res_bad_origin.status_code == 403

        # Valid JSON API check
        res_api = client.post(
            f'/api/projects/{pid}/work-record/pre-submission-check',
            headers=headers,
            json={
                'fields': {
                    'draft_text': '"Silver birds gather beside the river."',
                    'draft_filename': 'draft.md',
                    'draft_format': 'md',
                },
            },
        )
        assert res_api.status_code == 200
        api_data = res_api.json()
        assert api_data['ready'] is False
        finding = next(f for f in api_data['findings'] if f['kind'] == 'missing_ai_chat_evidence')

        # Valid API ack + revoke with CSRF
        res_ack = client.post(
            f'/api/projects/{pid}/work-record/pre-submission-check/acknowledge',
            headers=headers,
            json={
                'fields': {
                    'finding_kind': finding['target']['finding_kind'],
                    'target_key': finding['target']['target_key'],
                    'target_sha256': finding['target']['target_sha256'],
                    'reason': 'Verified locally in seminar check',
                    'finding_label': finding['title'],
                    'request_id': 'web_ack_1',
                },
            },
        )
        assert res_ack.status_code == 200
        ack_id = res_ack.json()['acknowledgment']['acknowledgment_id']

        res_revoke = client.post(
            f'/api/projects/{pid}/work-record/pre-submission-check/revoke',
            headers=headers,
            json={'fields': {'acknowledgment_id': ack_id, 'request_id': 'web_rev_1'}},
        )
        assert res_revoke.status_code == 200

        # Valid UI route for .docx base64 upload
        docx_path = _write_draft_docx(
            tmp_path / 'web_upload.docx',
            body_paragraphs=['"Copper birds gather beside the river."'],
        )
        res_ui = client.post(
            f'/api/ui/projects/{pid}/work-record/pre-submission-check',
            headers=headers,
            json={
                'fields': {
                    'draft_base64': base64.b64encode(docx_path.read_bytes()).decode('ascii'),
                    'draft_filename': 'web_upload.docx',
                    'draft_format': 'docx',
                },
            },
        )
        assert res_ui.status_code == 200
        ui_page = res_ui.json()
        assert ui_page['data']['pre_submission_report']['draft']['format'] == 'docx'

    # Work-record HTML export escapes draft filenames/text safely.
    exported_html = lib.export_work_record(pid, fmt='html')['content']
    assert 'Ready-to-submit check' in exported_html
    assert '<script>alert(1)</script>' not in exported_html


def test_audit_regressions_negation_bounds_sha_binding_recovery_and_hydration(tmp_path):
    """Regression coverage for negation parsing, disclosure grounding, bounds, SHA binding, recovery, and hydration."""
    # #3 Negation precedence & scope preservation in extract_course_ai_level.
    assert extract_course_ai_level('No AI is permitted for writing.') == 'No AI is permitted for writing'
    assert extract_course_ai_level('AI is not permitted for drafting.') == 'AI is not permitted for drafting'
    assert extract_course_ai_level('AI permitted for brainstorming only; no prose.') == 'AI permitted for brainstorming only'

    # #4 & #14 Grounded disclosure honesty (no overclaims) & 4000-char cap on long tool lists.
    many_tools = [f'SyntheticTool_{i:02d}_' + ('x' * 55) for i in range(60)]
    long_tallies = {
        'has_ai_assistance': True,
        'agent_cli_action_count': 2,
        'proofread_pass_count': 0,
        'manual_ai_count': 60,
        'linked_conversation_count': 0,
        'external_chat_attachment_count': 0,
        'named_agents': ['codex-cli'],
        'manual_tools': many_tools,
    }
    honest_draft = build_ai_disclosure_draft(
        tallies=long_tallies,
        proofread_summaries=[],
        course_ai_level=None,
        course_ai_level_source=None,
        include_assistive_technology_disclosure=False,
    )
    assert 'I authored the thesis' not in honest_draft['text']
    assert 'Complete prompts' not in honest_draft['text']
    assert 'no linked chat transcripts or external chat attachments are recorded' in honest_draft['text']
    assert len(honest_draft['text']) <= 4000

    # #17 Strict severity order: high (proofread_incomplete_batch) precedes medium (wording_drift).
    assert PRE_SUBMISSION_SEVERITY_ORDER.index('proofread_incomplete_batch') < PRE_SUBMISSION_SEVERITY_ORDER.index('wording_drift')

    lib = _seed_library(tmp_path)
    proj = lib.create_project(title='Audit Hardening Project')
    pid = proj['id']
    lib.set_project_work_record(pid, enabled=True)

    # #1 & #2 Excerpt bounds across full report + forbid_proofreading enforcement.
    lib.configure_agent_policy(local_only_max_excerpt_chars=100)
    lib.update_project(pid, ai_policy_restrictions={'max_excerpt_chars': 100})
    lib.add_work_note(
        pid,
        note_category='drafting',
        text='Very long provisional agent note ' + ('z' * 200),
        actor={'kind': 'agent', 'id': 'codex-cli', 'name': 'codex-cli'},
        producer='agent_cli',
    )
    bounded_draft = tmp_path / 'bounded_draft.md'
    bounded_draft.write_text(
        '"Silver birds gather beside the river." (Harbor Guide, Chapter 1)\n',
        encoding='utf-8',
    )
    bounded_report = lib.pre_submission_check(pid, file_path=bounded_draft, agent_name='codex-cli', producer='agent_cli')
    assert bounded_report.get('bounded') is True
    wn_finding = next(f for f in bounded_report['findings'] if f['kind'] == 'pending_work_note')
    assert len(wn_finding['target']['text']) <= 100
    assert len(bounded_report['spoken_summary']) <= 100

    # forbid_proofreading blocks Agent CLI pre-submission-check cleanly.
    lib.update_project(pid, ai_policy_restrictions={'forbid_proofreading': True})
    with pytest.raises(PolicyRefusalError) as exc_info:
        lib.pre_submission_check(pid, file_path=bounded_draft, agent_name='codex-cli', producer='agent_cli')
    assert 'forbid_proofreading' in str(exc_info.value)
    lib.update_project(pid, ai_policy_restrictions={})

    # #6 Citation-only quotation target uses cited_locator == '' matching locator_sha256.
    cit_only = tmp_path / 'cit_only.md'
    cit_only.write_text('"Silver birds gather beside the river." (Jane Doe, 2024)\n', encoding='utf-8')
    cit_rep = lib.pre_submission_check(pid, file_path=cit_only)
    q_finding = next(f for f in cit_rep['findings'] if f.get('remediation_kind') == 'quotation')
    assert q_finding['target']['cited_locator'] == ''
    ack_q = lib.acknowledge_quotation_discrepancy(
        pid,
        quote_text=q_finding['target']['quote_text'],
        quote_sha256=q_finding['target']['quote_sha256'],
        cited_locator=q_finding['target']['cited_locator'],
        locator_sha256=q_finding['target']['locator_sha256'],
        issue_status=q_finding['target']['issue_status'],
        reason='Citation-only synthetic test',
    )
    assert ack_q['acknowledgment']['acknowledgment_id']

    # #5 Bind proofreading confirmations strictly to checked draft SHA-256.
    p5 = lib.create_project(title='SHA Bound Proofread')
    p5_id = p5['id']
    lib.set_project_work_record(p5_id, enabled=True)
    base = tmp_path / 'p5_base.md'
    base.write_text('Repeated token here and Repeated token there.\n', encoding='utf-8')
    snap = lib.snapshot_proofread_draft(p5_id, draft_path=base, agent_name='codex-cli')
    pp = lib.record_proofread_pass(
        p5_id,
        agent_name='codex-cli',
        snapshot_id=snap['snapshot']['snapshot_id'],
        edits_payload={
            'edits': [
                {
                    'edit_id': 'ed_rep',
                    'anchor': 'Line 1',
                    'category': 'grammar',
                    'before': 'Repeated token',
                    'after': 'Updated token',
                    'note': 'Clarity',
                }
            ]
        },
        producer='agent_cli',
    )
    v1 = tmp_path / 'p5_v1.md'
    v1.write_text('Repeated token here and Updated token there.\n', encoding='utf-8')
    v2 = tmp_path / 'p5_v2.md'
    v2.write_text('Opening note: Repeated token here and Updated token there.\n', encoding='utf-8')
    r_v1 = lib.pre_submission_check(p5_id, file_path=v1)
    assert r_v1['sections']['proofreading']['passes'][0]['ambiguous_count'] == 1
    lib.confirm_proofread_decisions(
        p5_id,
        pass_id=pp['pass_id'],
        decisions={'ed_rep': 'rewritten'},
        checked_draft_sha256=r_v1['draft']['sha256'],
    )
    assert lib.pre_submission_check(p5_id, file_path=v1)['sections']['proofreading']['passes'][0]['ambiguous_count'] == 0
    # Moving to a modified draft v2 invalidates v1 confirmation cleanly!
    r_v2 = lib.pre_submission_check(p5_id, file_path=v2)
    assert r_v2['sections']['proofreading']['passes'][0]['ambiguous_count'] == 1

    # #7 work_record_enabled_at_event blocks replay after pause -> ack -> enable -> retry.
    p7 = lib.create_project(title='Pause Replay Guard')
    p7_id = p7['id']
    lib.set_project_work_record(p7_id, enabled=False)
    sample_sha = 'a' * 64
    paused_ack = lib.acknowledge_pre_submission_finding(
        p7_id,
        finding_kind='missing_ai_chat_evidence',
        target_key='record:missing_ai_chat_evidence',
        target_sha256=sample_sha,
        reason='Paused ack',
        request_id='req_paused_1',
    )
    assert paused_ack['work_record_entry'] is None
    lib.set_project_work_record(p7_id, enabled=True)
    replayed_ack = lib.acknowledge_pre_submission_finding(
        p7_id,
        finding_kind='missing_ai_chat_evidence',
        target_key='record:missing_ai_chat_evidence',
        target_sha256=sample_sha,
        reason='Paused ack',
        request_id='req_paused_1',
    )
    assert replayed_ack['work_record_entry'] is None

    # #15 Project page navigation stays decoupled from pre-submission-acknowledgments.jsonl.
    from book_library.pre_submission_check import pre_submission_acknowledgments_path
    ack_file = pre_submission_acknowledgments_path(lib)
    ack_file.write_bytes(b'\xff\xfe{bad utf8 and corrupt json\n')
    app = create_app(lib)
    with TestClient(app, base_url=ORIGIN) as client:
        res_page = client.get(f'/api/ui/projects/{pid}')
        assert res_page.status_code == 200
        assert 'pre_submission_acknowledgments' not in res_page.json()['data']


def test_post_review_regressions_negation_bounds_sha_recovery(tmp_path: Path) -> None:
    from book_library.work_record.pre_submission import extract_course_ai_level

    lib = _seed_library(tmp_path)

    # 1. Negation/prohibition precedence in extract_course_ai_level.
    assert (
        extract_course_ai_level('No use of AI is permitted for writing.')
        == 'No use of AI is permitted for writing'
    )
    assert (
        extract_course_ai_level('Do not use generative AI on any draft.')
        == 'Do not use generative AI on any draft'
    )
    assert (
        extract_course_ai_level('Generative AI is not permitted for prose.')
        == 'Generative AI is not permitted for prose'
    )

    course = lib.create_course(
        title='Policy Seminar',
        term='Spring 2027',
        ai_policy='No use of AI is permitted for writing.',
    )
    p = lib.create_project(
        title='Policy & Bounds',
        course_id=course['id'],
    )
    pid = p['id']
    lib.set_project_work_record(pid, enabled=True)

    # 2. Bounds clipping covers work_notes.pending[*].revisions[*] as well as findings.
    lib.configure_agent_policy(local_only_max_excerpt_chars=100)
    lib.update_project(pid, ai_policy_restrictions={'max_excerpt_chars': 100})
    long_note = 'Long agent dictation excerpt ' + ('x' * 300)
    lib.add_work_note(
        pid,
        note_category='drafting',
        text=long_note,
        actor={'kind': 'agent', 'id': 'codex-cli', 'name': 'codex-cli'},
        producer='agent_cli',
    )
    clean_draft = tmp_path / 'clean.md'
    clean_draft.write_text('My own sentence without quotations.\n', encoding='utf-8')
    bounded = lib.pre_submission_check(
        pid,
        file_path=clean_draft,
        agent_name='codex-cli',
        producer='agent_cli',
    )
    assert (
        bounded['disclosure_draft']['course_ai_level'] == 'No use of AI is permitted for writing'
    )
    assert bounded.get('bounded') is True
    pending_notes = bounded['sections']['work_notes']['pending']
    assert pending_notes
    for rev in pending_notes[0].get('revisions') or []:
        assert len(rev.get('text') or '') <= 100

    # 3. Two-edit pass: per-edit confirmed_draft_sha256 does not bleed across edits on draft v2.
    p3 = lib.create_project(title='Per-Edit SHA Isolation')
    p3_id = p3['id']
    lib.set_project_work_record(p3_id, enabled=True)
    base = tmp_path / 'p3_base.md'
    base.write_text(
        'Alpha token one and Alpha token two.\nBeta token one and Beta token two.\n',
        encoding='utf-8',
    )
    snap = lib.snapshot_proofread_draft(p3_id, draft_path=base, agent_name='codex-cli')
    pp = lib.record_proofread_pass(
        p3_id,
        agent_name='codex-cli',
        snapshot_id=snap['snapshot']['snapshot_id'],
        edits_payload={
            'edits': [
                {
                    'edit_id': 'ed_alpha',
                    'anchor': 'Line 1',
                    'category': 'grammar',
                    'before': 'Alpha token',
                    'after': 'Alpha next',
                    'note': 'Clarity A',
                },
                {
                    'edit_id': 'ed_beta',
                    'anchor': 'Line 2',
                    'category': 'grammar',
                    'before': 'Beta token',
                    'after': 'Beta next',
                    'note': 'Clarity B',
                },
            ]
        },
        producer='agent_cli',
    )
    v1 = tmp_path / 'p3_v1.md'
    v1.write_text(
        'Alpha token one and Alpha next two.\nBeta token one and Beta next two.\n',
        encoding='utf-8',
    )
    v2 = tmp_path / 'p3_v2.md'
    v2.write_text(
        'Updated header.\nAlpha token one and Alpha next two.\nBeta token one and Beta next two.\n',
        encoding='utf-8',
    )
    r1 = lib.pre_submission_check(p3_id, file_path=v1)
    assert r1['sections']['proofreading']['passes'][0]['ambiguous_count'] == 2
    lib.confirm_proofread_decisions(
        p3_id,
        pass_id=pp['pass_id'],
        decisions={'ed_alpha': 'rewritten'},
        checked_draft_sha256=r1['draft']['sha256'],
    )
    r1_after = lib.pre_submission_check(p3_id, file_path=v1)
    assert r1_after['sections']['proofreading']['passes'][0]['ambiguous_count'] == 1

    # Draft v2 starts with both edits ambiguous again; confirming ed_beta on v2 must NOT inherit ed_alpha's v1 confirmation!
    r2_before = lib.pre_submission_check(p3_id, file_path=v2)
    assert r2_before['sections']['proofreading']['passes'][0]['ambiguous_count'] == 2
    lib.confirm_proofread_decisions(
        p3_id,
        pass_id=pp['pass_id'],
        decisions={'ed_beta': 'adopted'},
        checked_draft_sha256=r2_before['draft']['sha256'],
    )
    r2_after = lib.pre_submission_check(p3_id, file_path=v2)
    outcomes_v2 = {
        o['edit_id']: o['classification']
        for o in r2_after['sections']['proofreading']['passes'][0]['outcomes']
    }
    assert outcomes_v2 == {'ed_alpha': 'ambiguous', 'ed_beta': 'adopted'}
    assert r2_after['sections']['proofreading']['passes'][0]['ambiguous_count'] == 1

    # 4. Recover interrupted pre-submission acknowledgment and revocation work-record entries before checking.
    p4 = lib.create_project(title='Recover Ack Entries')
    p4_id = p4['id']
    lib.set_project_work_record(p4_id, enabled=True)
    p4_wr = lib.project_work_record(p4_id)
    gen = int((p4_wr.get('project') or {}).get('work_record_generation') or 0)
    from book_library.pre_submission_check import pre_submission_acknowledgments_path

    ack_path = pre_submission_acknowledgments_path(lib)
    orphan_ack = {
        'event': 'acknowledge',
        'acknowledgment_id': 'psa_0000000000000001',
        'project_id': p4_id,
        'finding_kind': 'missing_ai_chat_evidence',
        'target_key': 'record:missing_ai_chat_evidence',
        'target_sha256': 'c' * 64,
        'reason': 'Interrupted before work-record append',
        'request_id': None,
        'created_at': '2026-12-06T00:00:00Z',
        'work_record_enabled_at_event': True,
        'work_record_generation': gen,
    }
    orphan_revoke = {
        'event': 'revoke',
        'acknowledgment_id': 'psa_0000000000000002',
        'target_acknowledgment_id': 'psa_0000000000000001',
        'project_id': p4_id,
        'request_id': None,
        'revoked_at': '2026-12-06T00:01:00Z',
        'work_record_enabled_at_event': True,
        'work_record_generation': gen,
    }
    with ack_path.open('a', encoding='utf-8') as fh:
        fh.write(json.dumps(orphan_ack) + '\n')
        fh.write(json.dumps(orphan_revoke) + '\n')

    r4 = tmp_path / 'p4.md'
    r4.write_text('Simple clean sentence.\n', encoding='utf-8')
    lib.pre_submission_check(p4_id, file_path=r4)
    wr = lib.project_work_record(p4_id)
    entry_types = [e.get('entry_type') for e in wr['entries']]
    assert 'pre_submission_acknowledged' in entry_types
    assert 'pre_submission_acknowledgment_revoked' in entry_types
    assert lib.verify_work_record(p4_id)['valid'] is True
