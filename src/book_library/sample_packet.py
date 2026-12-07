"""Generate a 100% synthetic Project work-record packet (and tampered copy) for demonstrations.

Uses wholly invented sources, invented draft text, ``MemoryKeychainBackend``, and
``FakeAssistantProvider`` with zero live network calls, zero macOS Keychain calls,
and zero access to any real library or ``~/Downloads`` directory.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import copy
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
import uuid
from xml.sax.saxutils import escape
from zipfile import ZipFile

from . import ai_permissions
from .assistant import (
    CompletionRequest,
    CompletionResponse,
    FakeAssistantProvider,
    MemoryKeychainBackend,
    TokenUsage,
    ToolCall,
    accept_assistant_budget,
    make_tool_call_response,
    save_provider_key,
    set_assistant_enabled,
)
from .assistant.chat_policy import DECLINE_ACTIVITY_TOOL_NAME
from .assistant.course_chat import (
    create_course_chat,
    link_chat_to_project,
    send_course_chat_message,
)
from .assistant.project_chat import (
    confirm_project_chat_selection_suggestion,
    create_project_chat,
    regenerate_project_chat_reply,
    send_project_chat_message,
)
from .assistant.research_tools import (
    TOOL_DRAFT_CITATION,
    TOOL_SEARCH_LIBRARY,
    TOOL_SUGGEST_SELECTION,
)
from .finish_submit import (
    finish_submit_create_stamp,
    finish_submit_page_data,
    finish_submit_run_check,
    finish_submit_save_disclosure,
    finish_submit_seal_submission,
)
from .intake_registration import register_intake
from .onboarding import initialize
from .service import Library
from .studio import run_studio_quotation_check
from .studio_proofread import (
    confirm_studio_proofread,
    reconcile_studio_proofread,
    record_studio_proofread_decision,
    run_studio_proofread_pass,
)
from .work_record import (
    Actor,
    SCHEMA_VERSION,
    build_bundle_zip_bytes,
    format_disclosure_reference_line,
    verify_bundle_directory,
    verify_bundle_manifest,
)
from .work_record.hybrid import (
    ATTACHMENT_META_FILENAME,
    ATTACHMENT_RAW_FILENAME,
    ATTACHMENTS_DIRNAME,
    ArchivedAttachment,
    read_attachment_source_file,
    utc_attachment_timestamp,
    validate_source_path_string,
)

SAMPLE_COURSE_SYLLABUS_STATEMENT = (
    'AI Assessment Scale Level 2: Brainstorming, draft feedback, and mechanics proofreading '
    'are permitted with disclosure; outlining and writing paper text are not allowed. '
    'Verify every quotation against the cited source.'
)
SAMPLE_EARLY_STAMP_NOTE = 'Milestone 1: reading notes and quotation verification complete'
SAMPLE_DISCLOSURE_STAMP_NOTE = 'Pre-seal Record stamp for paper AI disclosure'
SAMPLE_SEAL_NOTE = (
    'Sample Record packet sealed without an attached file so the checked-in example '
    'contains only readable HTML, Markdown, JSON, and plain-text files.'
)
SAMPLE_SYNTHETIC_KEY = 'synthetic-sample-packet-key-0001'
SAMPLE_LOCAL_ONLY_CHANNEL_TEXT = 'Lantern beacons shine across the quiet channel before dawn.'
SAMPLE_LOCAL_ONLY_QUOTE = 'Shared tables turn passing acquaintances into neighbors who listen carefully.'
SAMPLE_ALLOWED_QUOTE = 'Copper birds gather beside the river.'


class _RecordingFakeAssistantProvider(FakeAssistantProvider):
    """FakeAssistantProvider subclass capturing outgoing requests and supporting callable tool steps."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.recorded_requests: list[CompletionRequest] = []
        self._ordered_steps: list[CompletionResponse | Callable[[CompletionRequest], CompletionResponse]] = []

    def queue_steps(
        self,
        steps: list[CompletionResponse | Callable[[CompletionRequest], CompletionResponse]],
    ) -> None:
        self._ordered_steps.extend(steps)

    def complete(self, request: CompletionRequest, *, api_key: str) -> CompletionResponse:
        self.recorded_requests.append(request)
        if self._ordered_steps:
            step = self._ordered_steps.pop(0)
            return step(request) if callable(step) else step
        return super().complete(request, api_key=api_key)


def _write_synthetic_docx(path: Path, paragraphs: list[tuple[str, str]]) -> Path:
    """Write a minimal valid OOXML .docx book file with wholly invented text."""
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


def _build_synthetic_draft_docx_bytes(
    paragraphs: list[str],
    footnotes: dict[str, str] | None = None,
) -> bytes:
    """Create a valid synthetic .docx draft in memory with optional footnotes."""
    namespace = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    body_paras: list[str] = []
    for idx, para in enumerate(paragraphs, start=1):
        escaped = escape(para)
        note_ref = ''
        if footnotes and str(idx) in footnotes:
            note_ref = f'<w:r><w:footnoteReference w:id="{idx}"/></w:r>'
        body_paras.append(f'<w:p><w:r><w:t xml:space="preserve">{escaped}</w:t></w:r>{note_ref}</w:p>')

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{namespace}"><w:body>{"".join(body_paras)}</w:body></w:document>'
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
            fn_parts = [
                f'<w:footnote w:id="{nid}"><w:p><w:r>'
                f'<w:t xml:space="preserve">{escape(note_text)}</w:t>'
                '</w:r></w:p></w:footnote>'
                for nid, note_text in footnotes.items()
            ]
            zf.writestr(
                'word/footnotes.xml',
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:footnotes xmlns:w="{namespace}">{"".join(fn_parts)}</w:footnotes>',
            )
    return buf.getvalue()


def tamper_packet_files(files: dict[str, bytes]) -> dict[str, bytes]:
    """Return a copy of Record packet files with one unredacted entry summary altered for failure testing."""
    tampered = dict(files)
    manifest_raw = tampered.get('manifest.json')
    if manifest_raw is None:
        raise ValueError('Sample Record packet is missing manifest.json.')
    manifest = json.loads(manifest_raw.decode('utf-8'))
    entries = manifest.get('chain', {}).get('entries', [])
    target = next(
        (item for item in entries if not item.get('redacted') and isinstance(item.get('entry'), dict)),
        None,
    )
    if target is None:
        raise ValueError('Sample Record packet has no unredacted entry to tamper for demonstration.')
    original_summary = str(target['entry'].get('summary') or '')
    target['entry']['summary'] = f'{original_summary} [tampered demo text]'
    tampered['manifest.json'] = (
        json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + '\n'
    ).encode('utf-8')
    return tampered


_ISOLATED_ENV_VARS: tuple[str, ...] = (
    'LIBRARY_PROJECT',
    'LIBRARY_AGENT_NAME',
    'LIBRARY_ROOT',
    'READING_ROOM_ROOT_SOURCE',
    'LIBRARY_DOWNLOADS_DIR',
    'OPENAI_API_KEY',
    'LIBRARY_OPENAI_ENV',
    'ANTHROPIC_API_KEY',
    'LIBRARY_ANTHROPIC_ENV',
    'GEMINI_API_KEY',
    'LIBRARY_GEMINI_ENV',
)


@contextmanager
def _isolated_sample_env(empty_downloads_dir: Path) -> Iterator[None]:
    """Temporarily clear caller library/agent/provider env vars and isolate Downloads during generation."""
    saved = {key: os.environ.pop(key) for key in _ISOLATED_ENV_VARS if key in os.environ}
    os.environ['LIBRARY_DOWNLOADS_DIR'] = str(empty_downloads_dir)
    try:
        yield
    finally:
        for key in _ISOLATED_ENV_VARS:
            os.environ.pop(key, None)
        os.environ.update(saved)


def _assert_no_local_only_text_sent(provider: _RecordingFakeAssistantProvider) -> None:
    """Fail loudly if restricted Local-only wording ever reached the fake provider."""
    needles = (
        SAMPLE_LOCAL_ONLY_QUOTE.lower(),
        SAMPLE_LOCAL_ONLY_CHANNEL_TEXT.lower(),
    )
    for req in provider.recorded_requests:
        for msg in req.messages:
            lowered = str(msg.content or '').lower()
            for needle in needles:
                if needle in lowered:
                    raise RuntimeError('Synthetic generator leaked Local-only quotation text to fake provider.')
        prompt_lower = str(req.system_prompt or '').lower()
        for needle in needles:
            if needle in prompt_lower:
                raise RuntimeError('Synthetic generator leaked Local-only quotation text in system prompt.')


def _attach_synthetic_evidence(
    lib: Library,
    project_id: str,
    file_path: Path,
    *,
    kind: Literal['external_chat', 'process_evidence'],
    source_label: str,
    event_date: str,
) -> dict[str, Any]:
    """Archive a synthetic sample attachment with a neutral sample-project path without touching production APIs."""
    raw_bytes, content_sha256, _observed_path, raw_filename, extension = read_attachment_source_file(file_path)
    neutral_source_path = validate_source_path_string(f'sample-project/{raw_filename}')
    att_id = f'att_{uuid.uuid4().hex[:24]}'
    archived_at = utc_attachment_timestamp(None)
    archived = ArchivedAttachment.from_dict(
        ArchivedAttachment(
            schema_version=SCHEMA_VERSION,
            attachment_id=att_id,
            record_id=project_id,
            kind=kind,
            source_label=source_label,
            event_date=event_date,
            extension=extension,
            content_sha256=content_sha256,
            byte_size=len(raw_bytes),
            raw_filename=raw_filename,
            source_path=neutral_source_path,
            archived_at=archived_at,
        ).to_dict()
    )
    wr = lib.work_record_store()
    att_dir = wr.base_dir / ATTACHMENTS_DIRNAME / project_id / att_id
    att_dir.mkdir(parents=True, exist_ok=True)
    raw_dest = att_dir / ATTACHMENT_RAW_FILENAME
    raw_dest.write_bytes(raw_bytes)
    os.chmod(raw_dest, 0o600)
    meta_dest = att_dir / ATTACHMENT_META_FILENAME
    meta_dest.write_text(
        json.dumps(archived.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + '\n',
        encoding='utf-8',
    )
    os.chmod(meta_dest, 0o600)

    kind_label = 'External chat' if kind == 'external_chat' else 'Process evidence'
    entry_category: Literal['ai_assistance', 'author_work'] = (
        'ai_assistance' if kind == 'external_chat' else 'author_work'
    )
    record_dir = wr._record_dir(project_id)
    with wr._write_lock(record_dir):
        verification, parsed = wr._recover_pending_unlocked(project_id, record_dir)
        if not verification.valid:
            raise RuntimeError('Synthetic sample work record failed integrity check before attaching evidence.')
        entry = wr._append_entry_unlocked(
            project_id,
            record_dir,
            verification,
            parsed,
            actor=Actor.user(),
            entry_type='evidence_attached',
            category=entry_category,
            attestation='user_attested',
            producer='reading_room',
            summary=f'Attached {kind_label}: {source_label} — {raw_filename} ({event_date})',
            details={
                'attachment_id': att_id,
                'kind': kind,
                'source_label': source_label,
                'event_date': event_date,
                'extension': extension,
                'content_sha256': content_sha256,
                'byte_size': len(raw_bytes),
                'raw_filename': raw_filename,
                'source_path': neutral_source_path,
                'archived_at': archived_at,
            },
        )
    return {'attachment': archived.to_dict(), 'entry': entry.to_dict()}


def generate_sample_packet_artifacts() -> dict[str, Any]:
    """Build a 100% synthetic Record packet and tampered copy inside a temporary directory."""
    with TemporaryDirectory(prefix='reading-room-sample-packet-') as tmp:
        tmp_path = Path(tmp).resolve()
        empty_downloads = tmp_path / 'empty-downloads'
        empty_downloads.mkdir(parents=True, exist_ok=True)
        with _isolated_sample_env(empty_downloads):
            return _build_sample_packet_in_dir(tmp_path)


def _build_sample_packet_in_dir(tmp_path: Path) -> dict[str, Any]:
    lib_root = tmp_path / 'sample-library'
    lib_root.mkdir(parents=True, exist_ok=True)

    # 1. Two wholly invented synthetic books (one External AI allowed, one Local only).
    book_one = _write_synthetic_docx(
        lib_root / 'Example Author - The River and the Thread' / 'The River and the Thread.docx',
        [
            ('Heading1', 'The River and the Thread'),
            ('', 'Example Author'),
            ('', 'An original fictional demonstration book. Reading Room Examples, 2026.'),
            ('Heading1', 'Chapter 1: A Gathering'),
            ('', f'{SAMPLE_ALLOWED_QUOTE} A thread connects their stories.'),
            ('', 'The river carries yesterday’s rain.\nThe path makes room for another traveler.'),
            ('Heading1', 'Chapter 2: The Shared Table'),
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
            ('', SAMPLE_LOCAL_ONLY_CHANNEL_TEXT),
            ('Heading1', 'Chapter 2: Civic Hospitality'),
            ('', SAMPLE_LOCAL_ONLY_QUOTE),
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

    harbor_work = next(b for b in lib.books() if b['title'] == 'Harbor Guide')
    ai_permissions.set_work_permission(
        lib,
        harbor_work['id'],
        permission='local_only',
        origin='institutional_license',
        reason='Synthetic licensed institutional demonstration copy kept on this computer.',
    )

    # Configure isolated fake in-app assistant (MemoryKeychainBackend + zero network calls).
    keychain = MemoryKeychainBackend()
    lib._assistant_keychain = keychain
    save_provider_key(lib, 'openai', SAMPLE_SYNTHETIC_KEY, keychain=keychain)
    set_assistant_enabled(lib, True, keychain=keychain)
    accept_assistant_budget(lib, monthly_usd='10', timezone='UTC')

    course = lib.create_course(
        term='Spring 2027',
        title='Civic Ethics Workshop',
        citation_style='chicago_18',
        retain_until='2027-07-01',
        syllabus_ai_statement=SAMPLE_COURSE_SYLLABUS_STATEMENT,
        ai_activity_rules={
            'brainstorming_and_qa': True,
            'outlining': False,
            'draft_feedback': True,
            'writing_paper_text': False,
        },
    )

    # Course chat started before the project exists (later linked whole into the Project work record).
    course_chat_provider = _RecordingFakeAssistantProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
    )
    course_chat_provider.queue_steps([
        CompletionResponse(
            provider='openai',
            model='gpt-6.2-sol',
            requested_model='gpt-6.2-sol',
            text=(
                'A strong seminar question compares how shared civic spaces foster recurring listening '
                'habits rather than one-off politeness. Check your two course readings locally before '
                'deciding which passage anchors your opening claim.'
            ),
            usage=TokenUsage(input_tokens=160, output_tokens=54, total_tokens=214),
        ),
    ])
    course_chat = create_course_chat(
        lib,
        course['id'],
        title='Course Seminar Ideation',
        level='everyday',
    )
    course_chat_id = str(course_chat['id'])
    course_turn = send_course_chat_message(
        lib,
        course['id'],
        course_chat_id,
        'Before I start my seminar paper project, what kinds of questions make a good focus on civic hospitality?',
        level='everyday',
        request_id='req_sample_course_chat_01',
        keychain=keychain,
        adapter=course_chat_provider,
    )
    if course_turn['status'] != 'completed':
        raise RuntimeError(f'Synthetic course chat turn failed: {course_turn}')
    _assert_no_local_only_text_sent(course_chat_provider)

    project = lib.create_project(
        title='Reading the River: Sample Seminar Paper',
        course_id=course['id'],
    )
    pid = project['id']

    # 2. Author's own work first: reading, selection + quotation verification,
    #    confirmed Work notes, assistive read-aloud, and process-evidence outline.
    river_hit = lib.search(f'"{SAMPLE_ALLOWED_QUOTE}"', engine='exact')['direct'][0]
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
        note='Read "Chapter 1: A Gathering" closely for opening imagery.',
    )

    unit_data = lib.read_unit(gathering_unit_id)
    target_block = next(b for b in unit_data['blocks'] if SAMPLE_ALLOWED_QUOTE in b['text'])
    selection_res = lib.create_selection(
        gathering_unit_id,
        [{'block_id': target_block['id'], 'start': 0, 'end': len(SAMPLE_ALLOWED_QUOTE)}],
        project_id=pid,
    )
    lib.record_quotation_verification(
        pid,
        selection_id=selection_res['id'],
        evidence='Checked exact wording in The River and the Thread, Chapter 1: A Gathering.',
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
    lib.confirm_work_note(
        pid,
        dictated_note['details']['note_id'],
        note='Confirmed after reviewing outline.',
    )

    # Assistive technology stays in Author's work and never counts as generative AI.
    lib.record_work_entry(
        pid,
        actor=Actor.user(),
        entry_type='read_aloud',
        summary='Listened to "Chapter 1: A Gathering" using Read aloud while checking sentence rhythm.',
    )

    outline_file = tmp_path / 'outline-notes.md'
    outline_file.write_text(
        '# Sample Outline Notes\n\n'
        '1. Opening scene: copper birds beside the river (*The River and the Thread*, Chapter 1: A Gathering).\n'
        '2. Second source: shared tables in *Harbor Guide* (Chapter 2: Civic Hospitality).\n'
        '3. Conclusion: distinguishing direct quotation from interpretation.\n',
        encoding='utf-8',
    )
    _attach_synthetic_evidence(
        lib,
        pid,
        outline_file,
        kind='process_evidence',
        source_label='Working outline',
        event_date='2026-12-01',
    )

    # Early milestone Record stamp BEFORE any redactions (verifies with zero redacted gaps before it).
    early_stamp_res = lib.produce_work_record_fingerprint(pid, note=SAMPLE_EARLY_STAMP_NOTE)
    early_stamp = early_stamp_res['fingerprint']

    # 3. Link the earlier Course chat whole into this Project work record (preserves original turn timestamps).
    linked_course_res = link_chat_to_project(
        lib,
        course_chat_id,
        pid,
        expected_source_kind='course',
        expected_course_id=course['id'],
        request_id='req_sample_link_course_chat_01',
    )
    if not (linked_course_res.get('link') or {}).get('link_entry_id'):
        raise RuntimeError(f'Expected assistant_chat_linked entry when linking course chat: {linked_course_res}')

    # 4. Native Project Assistant chat (live-recorded with activity-rule decline, in-app library
    #    research tools returning Passage pointers for the Local only source, assistant-suggested
    #    selection accepted by the author, Chicago 18 citation draft, and Regenerate branch).
    chat_provider = _RecordingFakeAssistantProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
    )

    def _research_step_1(req: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=210, output_tokens=42, total_tokens=252),
            tool_calls=(
                ToolCall(
                    id='call_sample_search_local_01',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'shared tables'},
                ),
                ToolCall(
                    id='call_sample_search_ext_01',
                    name=TOOL_SEARCH_LIBRARY,
                    arguments={'query': 'copper birds'},
                ),
            ),
        )

    def _research_step_2(req: CompletionRequest) -> CompletionResponse:
        tool_msgs = [m for m in req.messages if m.role == 'tool']
        local_payload = json.loads(tool_msgs[-2].content)
        ext_payload = json.loads(tool_msgs[-1].content)
        local_direct = list(local_payload.get('direct') or [])
        ext_direct = list(ext_payload.get('direct') or [])
        if not local_direct or not ext_direct:
            raise RuntimeError(
                f'Expected direct hits for synthetic research tools: local={local_payload} ext={ext_payload}'
            )
        local_handle = str(local_direct[0]['passage_pointer']['handle'])
        ext_handle = str(ext_direct[0]['passage_pointer']['handle'])
        if local_direct[0]['passage_pointer'].get('pointer_only') is not True:
            raise RuntimeError(f'Expected Local only search hit to be pointer_only: {local_direct[0]}')
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text='',
            finish_reason='tool_calls',
            usage=TokenUsage(input_tokens=290, output_tokens=56, total_tokens=346),
            tool_calls=(
                ToolCall(
                    id='call_sample_suggest_local_01',
                    name=TOOL_SUGGEST_SELECTION,
                    arguments={
                        'handle': local_handle,
                        'reason': (
                            'Core civic hospitality passage in Harbor Guide (Local only); '
                            'preview the wording locally before saving as a Selection.'
                        ),
                    },
                ),
                ToolCall(
                    id='call_sample_cite_ext_01',
                    name=TOOL_DRAFT_CITATION,
                    arguments={'handle': ext_handle},
                ),
            ),
        )

    def _research_step_3(req: CompletionRequest) -> CompletionResponse:
        sugg_msgs = [m for m in req.messages if m.role == 'tool' and m.tool_name == TOOL_SUGGEST_SELECTION]
        cite_msgs = [m for m in req.messages if m.role == 'tool' and m.tool_name == TOOL_DRAFT_CITATION]
        if not sugg_msgs or not cite_msgs:
            raise RuntimeError('Expected suggest_selection and draft_citation tool outputs before final reply.')
        sugg_body = json.loads(sugg_msgs[-1].content)
        cite_body = json.loads(cite_msgs[-1].content)
        local_handle = str(sugg_body.get('handle') or '')
        note_draft = str(
            cite_body.get('full_note')
            or cite_body.get('short_note')
            or cite_body.get('bibliography')
            or ''
        ).strip()
        if not note_draft:
            raise RuntimeError(f'Expected non-empty Chicago 18 citation draft from draft_citation: {cite_body}')
        return CompletionResponse(
            provider='openai',
            model=req.model,
            requested_model=req.model,
            text=(
                f'Because Harbor Guide is marked Local only, the library returned only a Passage pointer [{local_handle}] '
                'with zero wording. Open that passage locally using the confirmation card below to preview the exact '
                'text and choose whether to save it as your Selection.\n\n'
                f'For The River and the Thread, here is a Chicago 18 draft note to verify against your copy: {note_draft}'
            ),
            finish_reason='stop',
            usage=TokenUsage(input_tokens=340, output_tokens=88, total_tokens=428),
        )

    chat_provider.queue_steps([
        make_tool_call_response(
            model='gpt-6.2-sol',
            calls=[
                ToolCall(
                    id='call_sample_decline_01',
                    name=DECLINE_ACTIVITY_TOOL_NAME,
                    arguments={
                        'rule': 'outlining',
                        'reason': 'Course policy marks Outlining as Not allowed.',
                        'offered_alternative': (
                            'Ask guiding questions so the author can decide their own paper structure.'
                        ),
                        'quoted_syllabus_statement': True,
                    },
                )
            ],
            usage=TokenUsage(input_tokens=180, output_tokens=48, total_tokens=228),
        ),
        CompletionResponse(
            provider='openai',
            model='gpt-6.2-sol',
            requested_model='gpt-6.2-sol',
            text=(
                'I cannot write an outline for your paper because Outlining is not allowed under this course’s policy. '
                f'Your course syllabus states: “{SAMPLE_COURSE_SYLLABUS_STATEMENT}”\n\n'
                'Since Brainstorming and Q&A is allowed, here are two guiding questions to help you build your own '
                'structure: which claim connects the gathering imagery to neighborhood trust, and what tension between '
                'your two sources do you want readers to weigh first?'
            ),
            usage=TokenUsage(input_tokens=240, output_tokens=92, total_tokens=332),
        ),
        _research_step_1,
        _research_step_2,
        _research_step_3,
        CompletionResponse(
            provider='openai',
            model='gpt-6.2-sol',
            requested_model='gpt-6.2-sol',
            text=(
                'One lens is distinguishing brief courtesy from durable civic hospitality: you might compare how '
                'each source describes shared space and whether mutual listening requires recurring habits.'
            ),
            usage=TokenUsage(input_tokens=310, output_tokens=56, total_tokens=366),
        ),
        CompletionResponse(
            provider='openai',
            model='gpt-6.2-sol',
            requested_model='gpt-6.2-sol',
            text=(
                'Consider contrasting two habits in your own words: first, noticing who is invited into a shared '
                'space; second, separating what a source explicitly says from the ethical claim you draw from it.'
            ),
            usage=TokenUsage(input_tokens=310, output_tokens=62, total_tokens=372),
        ),
    ])

    chat_created = create_project_chat(
        lib,
        pid,
        title='Seminar Paper Brainstorming',
        level='everyday',
    )
    chat_id = chat_created['id']

    turn_decline = send_project_chat_message(
        lib,
        pid,
        chat_id,
        'Could you write a three-part outline for my seminar paper on civic hospitality?',
        level='everyday',
        request_id='req_sample_chat_decline_01',
        keychain=keychain,
        adapter=chat_provider,
    )
    if turn_decline['status'] != 'completed':
        raise RuntimeError(f'Synthetic chat decline turn failed: {turn_decline}')

    turn_research = send_project_chat_message(
        lib,
        pid,
        chat_id,
        (
            'Search my library for shared tables and copper birds, suggest the Harbor Guide passage '
            'so I can review it locally, and draft a Chicago 18 citation for The River and the Thread.'
        ),
        level='everyday',
        parent_turn_id=turn_decline['assistant_turn']['id'],
        request_id='req_sample_chat_research_01',
        keychain=keychain,
        adapter=chat_provider,
    )
    if turn_research['status'] != 'completed':
        raise RuntimeError(f'Synthetic chat research turn failed: {turn_research}')
    suggested_cards = list(turn_research['assistant_turn'].get('suggested_selections') or [])
    if len(suggested_cards) != 1:
        raise RuntimeError(f'Expected 1 assistant-suggested selection card, got {suggested_cards}')
    confirmed_sugg = confirm_project_chat_selection_suggestion(
        lib,
        pid,
        chat_id,
        str(suggested_cards[0]['id']),
    )
    suggested_selection_id = str((confirmed_sugg.get('selection') or {}).get('id') or '')
    if not suggested_selection_id:
        raise RuntimeError(f'Expected confirmed suggested selection ID: {confirmed_sugg}')
    lib.record_quotation_verification(
        pid,
        selection_id=suggested_selection_id,
        evidence='Previewed locally and verified exact wording in Harbor Guide, Chapter 2: Civic Hospitality.',
        note='Verified locally after accepting assistant suggestion.',
    )

    turn_brainstorm = send_project_chat_message(
        lib,
        pid,
        chat_id,
        'Thanks—let us brainstorm instead. What conceptual distinction could help me compare gathering imagery and civic hospitality?',
        level='everyday',
        parent_turn_id=turn_research['assistant_turn']['id'],
        request_id='req_sample_chat_brainstorm_01',
        keychain=keychain,
        adapter=chat_provider,
    )
    if turn_brainstorm['status'] != 'completed':
        raise RuntimeError(f'Synthetic chat brainstorm turn failed: {turn_brainstorm}')

    turn_regen = regenerate_project_chat_reply(
        lib,
        pid,
        chat_id,
        turn_brainstorm['assistant_turn']['id'],
        level='everyday',
        request_id='req_sample_chat_regen_01',
        keychain=keychain,
        adapter=chat_provider,
    )
    if turn_regen['status'] != 'completed':
        raise RuntimeError(f'Synthetic chat regenerate turn failed: {turn_regen}')
    _assert_no_local_only_text_sent(chat_provider)

    # 4. External tool activity + visible export redactions (one entry span, one external chat attachment).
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

    ext_chat_file = tmp_path / 'external-brainstorm-scratch.txt'
    ext_chat_file.write_text(
        'Sample external chat note: asked for two transition ideas.\n'
        'Private scheduling reminder: dentist appointment Tuesday at 3pm.\n',
        encoding='utf-8',
    )
    ext_att = _attach_synthetic_evidence(
        lib,
        pid,
        ext_chat_file,
        kind='external_chat',
        source_label='External web assistant scratchpad',
        event_date='2026-12-02',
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

    # 5. Check & Proofread Studio: local quotation + footnote check, Careful-level in-app
    #    proofreading pass with Withheld Local-only quotation + Chicago 18 style note,
    #    one-at-a-time author review decisions, and final draft reconciliation.
    draft_v1_bytes = _build_synthetic_draft_docx_bytes(
        [
            'Reading the River',
            f'As Example Author writes, "{SAMPLE_ALLOWED_QUOTE}" (Example Author, Chapter 1)',
            'Morning mist drifted across teh quiet valley before sunrise.',
            f'Avery Mercer notes that "{SAMPLE_LOCAL_ONLY_QUOTE}" (Avery Mercer, Chapter 2)',
            'Neighbors walked along the pier while comparing stories.',
            'Careful readers seperate a quotation from an interpretation.',
        ],
        footnotes={
            '2': 'Example Author, The River and the Thread (Reading Room Examples, 2026), Chapter 1.',
            '4': 'Avery Mercer, Harbor Guide (Harbor Press, 2025), Chapter 2.',
        },
    )
    studio_qc = run_studio_quotation_check(
        lib,
        pid,
        draft_source='upload',
        raw_bytes=draft_v1_bytes,
        filename='draft-v1.docx',
    )
    if (
        int(studio_qc['report'].get('total_quotations', 0)) != 2
        or int(studio_qc['report'].get('open_discrepancies_count', 0)) != 0
        or int(studio_qc['footnote_report'].get('total_notes', 0)) != 2
        or int(studio_qc['footnote_report'].get('open_mismatches_count', 0)) != 0
    ):
        raise RuntimeError(
            f'Expected 2 clean quotations and 2 clean footnotes in synthetic Studio check: {studio_qc["message"]}'
        )

    proofread_provider = _RecordingFakeAssistantProvider(
        provider_id='openai',
        available_models={'gpt-6.2-sol', 'gpt-6.2-astra'},
    )
    proofread_structured = {
        'edits': [
            {
                'category': 'spelling',
                'before': 'across teh quiet',
                'after': 'across the quiet',
                'anchor': 'Paragraph 3',
                'context': 'Morning mist drifted across teh quiet valley before sunrise.',
                'note': 'Fix transposed letters in "the".',
            },
            {
                'category': 'grammar',
                'before': 'walked along the pier',
                'after': 'strolled beside the wooden pier',
                'anchor': 'Paragraph 5',
                'context': 'Neighbors walked along the pier while comparing stories.',
                'note': 'Optional wording variation.',
            },
            {
                'category': 'spelling',
                'before': 'seperate a quotation',
                'after': 'separate a quotation',
                'anchor': 'Paragraph 6',
                'context': 'Careful readers seperate a quotation from an interpretation.',
                'note': 'Correct spelling of "separate".',
            },
        ],
        'substantive_notes': [
            {
                'topic': 'clarity',
                'anchor': 'Paragraph 6',
                'comment': 'Consider adding one transitional phrase linking this conclusion back to your opening claim.',
            }
        ],
        'citation_style_notes': [
            {
                'anchor': 'Footnote 1',
                'rule_label': 'Chicago 18 notes-bibliography: section locator punctuation',
                'comment': 'Check that short section references match your instructor’s preferred Chicago 18 punctuation.',
                'reference_url': 'https://www.chicagomanualofstyle.org/book/ed18/frontmatter/toc.html',
            }
        ],
    }
    proofread_provider.queue_response(
        CompletionResponse(
            provider='openai',
            model='gpt-6.2-astra',
            requested_model='gpt-6.2-astra',
            text=json.dumps(proofread_structured, ensure_ascii=False),
            structured_data=proofread_structured,
            usage=TokenUsage(input_tokens=420, output_tokens=210, total_tokens=630),
        )
    )

    studio_pass = run_studio_proofread_pass(
        lib,
        pid,
        draft_source='upload',
        raw_bytes=draft_v1_bytes,
        filename='draft-v1.docx',
        level='careful',
        note='First Studio proofreading pass before final revision.',
        request_id='req_sample_studio_proofread_01',
        keychain=keychain,
        adapter=proofread_provider,
    )
    _assert_no_local_only_text_sent(proofread_provider)
    if int(studio_pass.get('withheld_quotation_count', 0)) < 1:
        raise RuntimeError(
            f'Expected Local-only quotation to be withheld during Studio proofreading pass: {studio_pass}'
        )
    # Confirm placeholder reached fake provider in place of restricted text.
    sent_payload = '\n'.join(
        str(msg.content or '')
        for req in proofread_provider.recorded_requests
        for msg in req.messages
    )
    if '[Quotation 1, kept on this computer]' not in sent_payload:
        raise RuntimeError('Expected withheld quotation placeholder in Studio proofread request.')

    pass_id = str(studio_pass['pass_id'])
    pass_obj = studio_pass['proofread_pass']
    edits = list(pass_obj.get('edits') or [])
    comments = list(pass_obj.get('comments') or [])
    if len(edits) != 3:
        raise RuntimeError(f'Expected 3 proofreading edits in synthetic pass, got {len(edits)}')

    # Record one-at-a-time Studio review decisions (Accept, Reject, I'll rewrite it, Mark note reviewed).
    edit_by_before = {str(ed['before']): str(ed['edit_id']) for ed in edits}
    spelling_the_id = edit_by_before['across teh quiet']
    wording_pier_id = edit_by_before['walked along the pier']
    spelling_sep_id = edit_by_before['seperate a quotation']

    record_studio_proofread_decision(
        lib,
        pid,
        pass_id=pass_id,
        edit_id=spelling_the_id,
        decision='accepted',
        note='Accepted typo fix.',
        request_id='req_sample_dec_01',
    )
    record_studio_proofread_decision(
        lib,
        pid,
        pass_id=pass_id,
        edit_id=wording_pier_id,
        decision='rejected',
        note='Kept my plain wording.',
        request_id='req_sample_dec_02',
    )
    record_studio_proofread_decision(
        lib,
        pid,
        pass_id=pass_id,
        edit_id=spelling_sep_id,
        decision='rewrite',
        note='Will fix spelling and revise sentence myself.',
        request_id='req_sample_dec_03',
    )
    for idx, comment in enumerate(comments, start=1):
        record_studio_proofread_decision(
            lib,
            pid,
            pass_id=pass_id,
            comment_id=str(comment['comment_id']),
            decision='reviewed',
            note='Reviewed note locally.',
            request_id=f'req_sample_note_dec_{idx:02d}',
        )

    draft_v2_bytes = _build_synthetic_draft_docx_bytes(
        [
            'Reading the River',
            f'As Example Author writes, "{SAMPLE_ALLOWED_QUOTE}" (Example Author, Chapter 1)',
            'Morning mist drifted across the quiet valley before sunrise.',
            f'Avery Mercer notes that "{SAMPLE_LOCAL_ONLY_QUOTE}" (Avery Mercer, Chapter 2)',
            'Neighbors walked along the pier while comparing stories.',
            'Careful readers clearly separate a quotation from an interpretation.',
        ],
        footnotes={
            '2': 'Example Author, The River and the Thread (Reading Room Examples, 2026), Chapter 1.',
            '4': 'Avery Mercer, Harbor Guide (Harbor Press, 2025), Chapter 2.',
        },
    )
    reconciled = reconcile_studio_proofread(
        lib,
        pid,
        pass_id=pass_id,
        draft_source='upload',
        raw_bytes=draft_v2_bytes,
        filename='draft-v2.docx',
        request_id='req_sample_reconcile_01',
    )
    confirm_studio_proofread(
        lib,
        pid,
        pass_id=pass_id,
        decisions={
            spelling_the_id: 'adopted',
            wording_pier_id: 'rejected',
            spelling_sep_id: 'rewritten',
        },
        note='Confirmed all editorial decisions against final draft.',
        checked_draft_sha256=str(reconciled['reconciliation']['current_sha256']),
        request_id='req_sample_confirm_01',
    )

    # 6. Guided "Finish and submit" flow: Ready-to-submit check -> pre-seal Record stamp ->
    #    deterministic local AI disclosure with "Work record reference: RRFP1 ..." ->
    #    Submission seal (no_file_attached so checked-in folder stays text/HTML/MD/JSON) -> Record packet.
    ready_step = finish_submit_run_check(
        lib,
        pid,
        draft_source='upload',
        raw_bytes=draft_v2_bytes,
        filename='draft-v2.docx',
    )
    if not ready_step['report'].get('ready'):
        raise RuntimeError(f'Expected synthetic Ready-to-submit check to be ready: {ready_step["message"]}')
    stamp_step = finish_submit_create_stamp(
        lib,
        pid,
        note=SAMPLE_DISCLOSURE_STAMP_NOTE,
    )
    disclosure_stamp = str(stamp_step['stamp']['fingerprint'])
    disclosure_reference_line = format_disclosure_reference_line(disclosure_stamp)

    finish_state = finish_submit_page_data(lib, pid)
    template_disclosure = str(finish_state['disclosure']['template']['text']).strip()
    final_disclosure = f'{template_disclosure}\n\n{disclosure_reference_line}'

    finish_submit_save_disclosure(
        lib,
        pid,
        disclosure_text=final_disclosure,
        request_id='req_sample_disclosure_01',
    )
    seal_step = finish_submit_seal_submission(
        lib,
        pid,
        disclosure_text=final_disclosure,
        no_file=True,
        note=SAMPLE_SEAL_NOTE,
    )
    post_seal_stamp = str(seal_step['sealed']['fingerprint'])

    packet = lib.export_submission_bundle(pid, fmt='zip', export_scope='instructor-share')
    files = copy.deepcopy(packet['files'])
    tampered_files = tamper_packet_files(files)

    manifest_obj = json.loads(files['manifest.json'].decode('utf-8'))
    manifest_verification = verify_bundle_manifest(manifest_obj, fingerprint=early_stamp)
    if not manifest_verification['valid']:
        raise RuntimeError(f'Internal sample Record packet check failed: {manifest_verification["issues"]}')

    # Verify full directory against both early milestone stamp and disclosure stamp.
    clean_dir = tmp_path / 'clean-check'
    for rel, raw in files.items():
        dest = clean_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    dir_verification_early = verify_bundle_directory(clean_dir, fingerprint=early_stamp)
    if not dir_verification_early['valid']:
        raise RuntimeError(f'Clean sample directory verification failed: {dir_verification_early["issues"]}')
    dir_verification_disclosure = verify_bundle_directory(clean_dir, fingerprint=disclosure_stamp)
    if not dir_verification_disclosure['valid']:
        raise RuntimeError(
            f'Disclosure stamp verification failed: {dir_verification_disclosure["issues"]}'
        )

    tampered_dir = tmp_path / 'tampered-check'
    for rel, raw in tampered_files.items():
        dest = tampered_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    tampered_verification = verify_bundle_directory(tampered_dir, fingerprint=early_stamp)
    if tampered_verification['valid']:
        raise RuntimeError('Expected tampered synthetic sample Record packet to fail verification.')

    return {
        'project_id': pid,
        'project_title': project['title'],
        'export_scope': packet['export_scope'],
        'early_stamp': early_stamp,
        'disclosure_stamp': disclosure_stamp,
        'disclosure_reference_line': disclosure_reference_line,
        'post_seal_stamp': post_seal_stamp,
        'linked_course_chat_id': course_chat_id,
        'suggested_selection_id': suggested_selection_id,
        'active_redaction_count': packet['active_redaction_count'],
        'redacted_entry_count': packet['redacted_entry_count'],
        'redacted_attachment_count': packet['redacted_attachment_count'],
        'withheld_quotation_count': int(studio_pass.get('withheld_quotation_count', 0)),
        'files': files,
        'zip_bytes': build_bundle_zip_bytes(files),
        'tampered_files': tampered_files,
        'verification': dir_verification_early,
        'disclosure_stamp_verification': dir_verification_disclosure,
        'tampered_verification': tampered_verification,
    }
