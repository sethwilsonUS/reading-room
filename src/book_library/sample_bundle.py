"""Generate a 100% synthetic Project work-record submission bundle (and tampered copy) for demonstrations."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Iterator
from xml.sax.saxutils import escape
from zipfile import ZipFile

from .intake_registration import register_intake
from .onboarding import initialize
from .service import Library
from .work_record import (
    Actor,
    build_bundle_zip_bytes,
    verify_bundle_directory,
    verify_bundle_manifest,
)

SAMPLE_EARLY_FINGERPRINT_NOTE = 'Milestone 1: reading notes and quotation verification complete'
SAMPLE_SEAL_NOTE = 'Sample bundle sealed without an attached submission file so the directory stays plain-text/HTML/Markdown/JSON.'
SAMPLE_DISCLOSURE_TEXT = (
    'Course AI policy level: Level 2 (AI permitted for local grammar and clarity checks with disclosure). '
    'All reading notes, selections, quotation checks, and final writing are my own. '
    'I used local Agent CLI lookups and a bring-your-own agent proofreading pass on mechanics '
    '(accepting one spelling edit, rewriting one phrasing edit, and rejecting one word-choice edit), '
    'plus a brief web assistant transition check recorded in the work record. '
    'Assistive read-aloud used while reviewing sources is excluded from generative AI counts.'
)


def _write_synthetic_docx(path: Path, paragraphs: list[tuple[str, str]]) -> Path:
    """Write a minimal valid OOXML .docx file with wholly invented text."""
    path.parent.mkdir(parents=True, exist_ok=True)
    namespace = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    elements: list[str] = []
    for style, text in paragraphs:
        properties = f'<w:pPr><w:pStyle w:val="{escape(style)}"/></w:pPr>' if style else ''
        runs = '<w:br/>'.join(
            f'<w:t xml:space="preserve">{escape(line)}</w:t>' for line in text.split('\n')
        )
        elements.append(f'<w:p>{properties}<w:r>{runs}</w:r></w:p>')
    with ZipFile(path, 'w') as archive:
        archive.writestr(
            '[Content_Types].xml',
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '</Types>',
        )
        archive.writestr(
            'word/document.xml',
            f'<w:document xmlns:w="{namespace}"><w:body>{"".join(elements)}</w:body></w:document>',
        )
        archive.writestr(
            'word/styles.xml',
            f'<w:styles xmlns:w="{namespace}">'
            '<w:style w:type="paragraph" w:styleId="Heading1">'
            '<w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr>'
            '</w:style>'
            '</w:styles>',
        )
    return path


def _write_synthetic_codex_transcript(path: Path) -> Path:
    """Write a wholly invented Codex JSONL conversation log for sample import."""
    records = [
        {
            'type': 'session_meta',
            'timestamp': '2026-12-02T14:00:00Z',
            'payload': {'id': 'sess_sample_demo_01', 'model': 'sample-local-assistant'},
        },
        {
            'type': 'response_item',
            'timestamp': '2026-12-02T14:01:00Z',
            'payload': {
                'type': 'message',
                'role': 'user',
                'content': [
                    {
                        'type': 'input_text',
                        'text': (
                            'In a Chicago footnote for an invented source titled The River and the Thread, '
                            'does the comma go inside the closing quotation mark before the citation?'
                        ),
                    }
                ],
            },
        },
        {
            'type': 'response_item',
            'timestamp': '2026-12-02T14:01:08Z',
            'payload': {
                'type': 'message',
                'role': 'assistant',
                'content': [
                    {
                        'type': 'output_text',
                        'text': (
                            'Yes, in standard US Chicago notes-and-bibliography style, periods and commas '
                            'precede the closing quotation mark unless you are following a variant house rule.'
                        ),
                    }
                ],
            },
        },
    ]
    path.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in records) + '\n', encoding='utf-8')
    return path


def tamper_bundle_files(files: dict[str, bytes]) -> dict[str, bytes]:
    """Return a copy of bundle files with one unredacted entry summary altered for failure testing."""
    tampered = dict(files)
    manifest_raw = tampered.get('manifest.json')
    if manifest_raw is None:
        raise ValueError('Sample bundle is missing manifest.json.')
    manifest = json.loads(manifest_raw.decode('utf-8'))
    entries = manifest.get('chain', {}).get('entries', [])
    target = next(
        (item for item in entries if not item.get('redacted') and isinstance(item.get('entry'), dict)),
        None,
    )
    if target is None:
        raise ValueError('Sample bundle has no unredacted entry to tamper for demonstration.')
    original_summary = str(target['entry'].get('summary') or '')
    target['entry']['summary'] = f'{original_summary} [tampered demo text]'
    tampered['manifest.json'] = (json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
    return tampered


_ISOLATED_ENV_VARS: tuple[str, ...] = (
    'LIBRARY_PROJECT',
    'LIBRARY_AGENT_NAME',
    'LIBRARY_ROOT',
    'READING_ROOM_ROOT_SOURCE',
    'OPENAI_API_KEY',
    'LIBRARY_OPENAI_ENV',
)


@contextmanager
def _isolated_sample_env() -> Iterator[None]:
    """Temporarily clear caller library/agent/provider environment variables during synthetic generation."""
    saved = {key: os.environ.pop(key) for key in _ISOLATED_ENV_VARS if key in os.environ}
    try:
        yield
    finally:
        for key in _ISOLATED_ENV_VARS:
            os.environ.pop(key, None)
        os.environ.update(saved)


def generate_sample_bundle_artifacts() -> dict[str, Any]:
    """Build a 100% synthetic submission bundle and tampered copy inside a temporary directory."""
    with _isolated_sample_env(), TemporaryDirectory(prefix='reading-room-sample-bundle-') as tmp:
        tmp_path = Path(tmp)
        lib_root = tmp_path / 'sample-library'
        lib_root.mkdir(parents=True, exist_ok=True)

        book_one = _write_synthetic_docx(
            lib_root / 'Example Author - The River and the Thread' / 'The River and the Thread.docx',
            [
                ('Heading1', 'The River and the Thread'),
                ('', 'Example Author'),
                ('', 'An original fictional demonstration book. Reading Room Examples, 2026.'),
                ('Heading1', 'A gathering'),
                ('', 'Copper birds gather beside the river. A thread connects their stories.'),
                ('', 'The river carries yesterday’s rain.\nThe path makes room for another traveler.'),
                ('Heading1', 'The shared table'),
                ('', 'Silver bells mark the morning. Neighbors bring bread and stories to a shared table.'),
                ('', 'Careful readers distinguish a quotation from an interpretation. This invented book is safe to use in demonstrations.'),
            ],
        )
        book_two = _write_synthetic_docx(
            lib_root / 'Avery Mercer - Harbor Guide' / 'Harbor Guide.docx',
            [
                ('Heading1', 'Harbor Guide'),
                ('', 'Avery Mercer'),
                ('', 'Harbor Press, 2025. Original synthetic fixture text.'),
                ('Heading1', 'Chapter 1: Morning Tides'),
                ('', 'Lantern beacons shine across the quiet channel before dawn.'),
                ('Heading1', 'Chapter 2: Civic Hospitality'),
                ('', 'Shared tables turn passing acquaintances into neighbors who listen carefully.'),
            ],
        )

        lib = Library(lib_root)
        initialize(lib, timezone='UTC')
        register_intake(
            lib,
            book_one.parent,
            {'provider': 'local', 'title': 'The River and the Thread', 'authors': ['Example Author']},
        )
        register_intake(
            lib,
            book_two.parent,
            {'provider': 'local', 'title': 'Harbor Guide', 'authors': ['Avery Mercer']},
        )
        lib.sync(semantic=False)

        course = lib.create_course(
            term='Spring 2027',
            title='Civic Ethics Workshop',
            ai_policy=(
                'AI Assessment Scale Level 2: AI permitted for local grammar and clarity checks with disclosure. '
                'Verify every quotation against the cited source.'
            ),
        )
        project = lib.create_project(
            title='Reading the River: Sample Seminar Paper',
            course_id=course['id'],
        )
        pid = project['id']

        # 1. Author's own work first: reading, selection + quotation verification, Work notes, assistive read-aloud, outline evidence.
        river_hit = lib.search('"Copper birds gather beside the river."', engine='exact')['direct'][0]
        river_book_id = river_hit['work_id']
        river_contents = lib.contents(river_book_id)
        all_nodes: list[dict[str, Any]] = []
        stack = list(river_contents.get('nodes') or [])
        while stack:
            node = stack.pop(0)
            all_nodes.append(node)
            stack[0:0] = list(node.get('children') or [])
        gathering_node = next(
            n for n in all_nodes if 'gathering' in str(n.get('title') or '').lower() and n.get('unit_id')
        )
        gathering_unit_id = str(gathering_node['unit_id'])
        lib.mark_read(
            pid,
            unit_id=gathering_unit_id,
            note='Read "A gathering" closely for opening imagery.',
        )

        unit_data = lib.read_unit(gathering_unit_id)
        target_block = next(
            b for b in unit_data['blocks'] if 'Copper birds gather beside the river.' in b['text']
        )
        quote_end = len('Copper birds gather beside the river.')
        selection_res = lib.create_selection(
            gathering_unit_id,
            [{'block_id': target_block['id'], 'start': 0, 'end': quote_end}],
            project_id=pid,
        )
        lib.record_quotation_verification(
            pid,
            selection_id=selection_res['id'],
            evidence='Checked exact wording in The River and the Thread, section "A gathering".',
            note='Verified before drafting.',
        )

        lib.add_work_note(
            pid,
            note_category='reading',
            note_date='2026-12-01',
            source='Bookshare Web Reader',
            text='Compared the gathering scene with Harbor Guide chapter 2 on civic hospitality.',
        )
        dictated_note = lib.add_work_note(
            pid,
            note_category='drafting',
            note_date='2026-12-01',
            source='Outline notebook',
            text='Opening thesis: shared hospitality connects careful reading with neighborhood trust.',
            actor=Actor.agent('codex'),
            producer='agent_cli',
        )
        lib.confirm_work_note(pid, dictated_note['details']['note_id'], note='Confirmed after reviewing outline.')

        # Assistive technology stays in Author's work and never counts as generative AI.
        lib.record_work_entry(
            pid,
            actor=Actor.user(),
            entry_type='read_aloud',
            summary='Listened to "A gathering" using Read aloud while checking sentence rhythm.',
        )

        outline_file = tmp_path / 'outline-notes.md'
        outline_file.write_text(
            '# Sample Outline Notes\n\n'
            '1. Opening scene: copper birds beside the river (*The River and the Thread*, A gathering).\n'
            '2. Second source: shared tables in *Harbor Guide* (Chapter 2: Civic Hospitality).\n'
            '3. Conclusion: distinguishing direct quotation from interpretation.\n',
            encoding='utf-8',
        )
        lib.attach_work_record_evidence(
            pid,
            outline_file,
            kind='process_evidence',
            source_label='Working outline',
            event_date='2026-12-01',
            display_source_path='sample-project/outline-notes.md',
        )

        # Share an early milestone Record fingerprint before AI proofreading / later entries.
        early_fp_res = lib.produce_work_record_fingerprint(pid, note=SAMPLE_EARLY_FINGERPRINT_NOTE)
        early_fingerprint = early_fp_res['fingerprint']

        # 2. AI assistance: Agent CLI search, linked whole conversation, Manual AI entry (partially redacted),
        #    external chat attachment (redacted for instructor-share), proofreading pass, and pre-submission check.
        wr = lib.work_record_store()
        wr.append(
            pid,
            actor=Actor.agent('codex'),
            entry_type='agent_search',
            category='ai_assistance',
            attestation='system_recorded',
            summary='Agent CLI ran exact search for "quiet channel" in Harbor Guide.',
            details={'engine': 'exact', 'query': 'quiet channel', 'hit_count': 1},
            producer='agent_cli',
        )

        conv_file = _write_synthetic_codex_transcript(tmp_path / 'sample-codex-session.jsonl')
        lib.import_work_record_conversation(
            conv_file,
            fmt='codex',
            title='Chicago Punctuation Check',
            project_ids=[pid],
            display_source_path='sample-project/sample-codex-session.jsonl',
        )

        ext_chat_file = tmp_path / 'external-brainstorm-scratch.txt'
        ext_chat_file.write_text(
            'Sample external chat note: asked for two transition ideas.\n'
            'Private scheduling reminder: dentist appointment Tuesday at 3pm.\n',
            encoding='utf-8',
        )
        ext_att = lib.attach_work_record_evidence(
            pid,
            ext_chat_file,
            kind='external_chat',
            source_label='External web assistant scratchpad',
            event_date='2026-12-02',
            display_source_path='sample-project/external-brainstorm-scratch.txt',
        )
        ext_att_id = ext_att['attachment']['attachment_id']
        lib.redact_work_record_attachment(
            pid,
            attachment_id=ext_att_id,
            field='content',
            start=0,
            end=len(ext_chat_file.read_text(encoding='utf-8')),
            reason='Scratchpad contains personal schedule unrelated to assignment',
            export_scope='instructor-share',
        )

        manual_desc = 'Checked paragraph transitions in web assistant. Personal scheduling note: call family after class.'
        manual_entry = lib.add_manual_ai_entry(
            pid,
            event_date='2026-12-03',
            tool='Web assistant',
            description=manual_desc,
        )
        red_phrase = 'Personal scheduling note: call family after class.'
        red_start = manual_desc.index(red_phrase)
        lib.redact_work_record_entry(
            pid,
            entry_id=manual_entry['entry_id'],
            field='details.description',
            start=red_start,
            end=red_start + len(red_phrase),
            reason='Personal reminder unrelated to coursework',
            export_scope='instructor-share',
        )

        # Proofreading pass: snapshot -> propose edits -> revise draft -> reconcile -> confirm.
        draft_v1 = _write_synthetic_docx(
            tmp_path / 'draft-v1.docx',
            [
                ('Heading1', 'Reading the River'),
                ('', 'As Example Author writes, "Copper birds gather beside the river." (Example Author, sec. "A gathering")'),
                ('', 'Lantern beacons shine across teh quiet channel before dawn.'),
                ('', 'Shared tables turn passing acquaintances into neighbors.'),
                ('', 'Careful readers seperate a quotation from an interpretation.'),
            ],
        )
        snap = lib.snapshot_proofread_draft(
            pid,
            draft_path=draft_v1,
            agent_name='codex',
            display_source_path='sample-project/draft-v1.docx',
        )
        edits_payload = {
            'edits': [
                {
                    'edit_id': 'edit_01',
                    'anchor': 'Paragraph 2',
                    'category': 'spelling',
                    'before': 'across teh quiet',
                    'after': 'across the quiet',
                    'note': 'Fix transposed letters.',
                },
                {
                    'edit_id': 'edit_02',
                    'anchor': 'Paragraph 3',
                    'category': 'grammar',
                    'before': 'turn passing acquaintances into neighbors',
                    'after': 'transform passing strangers into neighbors',
                    'note': 'Optional word choice.',
                },
                {
                    'edit_id': 'edit_03',
                    'anchor': 'Paragraph 4',
                    'category': 'spelling',
                    'before': 'seperate a quotation',
                    'after': 'separate a quotation',
                    'note': 'Fix spelling and clarify sentence.',
                },
            ],
            'comments': [
                {
                    'comment_id': 'comment_01',
                    'anchor': 'Paragraph 1',
                    'topic': 'quotation',
                    'text': 'Quotation wording matches The River and the Thread, section A gathering.',
                }
            ],
        }
        proof_pass = lib.record_proofread_pass(
            pid,
            agent_name='codex',
            snapshot_id=snap['snapshot']['snapshot_id'],
            edits_payload=edits_payload,
            producer='agent_cli',
        )
        pass_id = proof_pass['pass_id']

        draft_v2 = _write_synthetic_docx(
            tmp_path / 'draft-v2.docx',
            [
                ('Heading1', 'Reading the River'),
                ('', 'As Example Author writes, "Copper birds gather beside the river." (Example Author, sec. "A gathering")'),
                ('', 'Lantern beacons shine across the quiet channel before dawn.'),
                ('', 'Shared tables turn passing acquaintances into neighbors.'),
                ('', 'Careful readers carefully separate a quotation from an interpretation.'),
            ],
        )
        lib.reconcile_proofread_pass(pid, pass_id=pass_id, draft_path=draft_v2)
        lib.confirm_proofread_decisions(
            pid,
            pass_id=pass_id,
            decisions={
                'edit_01': 'adopted',
                'edit_02': 'rejected',
                'edit_03': 'rewritten',
            },
        )

        # Pre-submission check on the revised synthetic draft.
        lib.pre_submission_check(pid, file_path=draft_v2)

        # 3. Seal submission (no_file_attached so the exported folder stays pure HTML/MD/JSON/text for repo sharing)
        #    and export the instructor-share submission bundle.
        sealed = lib.seal_work_record_submission(
            pid,
            disclosure_text=SAMPLE_DISCLOSURE_TEXT,
            source_path=None,
            note=SAMPLE_SEAL_NOTE,
        )
        post_seal_fingerprint = sealed['fingerprint']

        bundle = lib.export_submission_bundle(pid, fmt='zip', export_scope='instructor-share')
        files = copy.deepcopy(bundle['files'])
        tampered_files = tamper_bundle_files(files)

        manifest_obj = json.loads(files['manifest.json'].decode('utf-8'))
        manifest_verification = verify_bundle_manifest(manifest_obj, fingerprint=early_fingerprint)
        if not manifest_verification['valid']:
            raise RuntimeError(f'Internal sample bundle check failed: {manifest_verification["issues"]}')

        tampered_dir = tmp_path / 'tampered-check'
        for rel, raw in tampered_files.items():
            dest = tampered_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        tampered_verification = verify_bundle_directory(tampered_dir, fingerprint=early_fingerprint)

        return {
            'project_id': pid,
            'project_title': project['title'],
            'export_scope': bundle['export_scope'],
            'early_fingerprint': early_fingerprint,
            'post_seal_fingerprint': post_seal_fingerprint,
            'active_redaction_count': bundle['active_redaction_count'],
            'redacted_entry_count': bundle['redacted_entry_count'],
            'redacted_attachment_count': bundle['redacted_attachment_count'],
            'files': files,
            'zip_bytes': build_bundle_zip_bytes(files),
            'tampered_files': tampered_files,
            'verification': manifest_verification,
            'tampered_verification': tampered_verification,
        }
