"""Screen-reader-friendly HTML and Markdown timeline exports for project work records.

Export order follows ADR 0011:
1. Process summary of the author's own work (FIRST)
2. AI assistance (distinguishing system-recorded agent entries, conversation links, and Manual AI entries)
3. Linked agent conversations in full (unexcerpted, with author prompts distinguished from responses)
4. Complete chronological evidence timeline (appendix)
5. Integrity and hash-chain verification report
"""
from __future__ import annotations

from collections import Counter
from html import escape
import json
import re
from typing import Any, Mapping, Sequence

from .assistant_chats import derive_assistant_chats
from .conversations import (
    ConversationTurn,
    LinkedConversationExport,
    ParsedConversation,
    UNCERTAIN_USER_HARNESS_LABEL,
    conversation_format_label,
    derive_conversation_links,
)
from .hybrid import (
    LinkedAttachmentExport,
    derive_evidence_attachments,
    derive_work_notes,
)
from .models import (
    ASSISTANT_CHAT_ENTRY_TYPES,
    ATTACHMENT_KIND_LABELS,
    ExportContext,
    GLOBAL_EXPORT_SCOPE,
    INLINE_TEXT_ATTACHMENT_EXTENSIONS,
    MAX_SUMMARY,
    WORK_NOTE_CATEGORY_LABELS,
    VerificationResult,
    WorkRecordEntry,
    entry_type_label,
    is_strict_int,
    utc_now,
)
from .redactions import (
    ActiveRedaction,
    RedactedSegment,
    apply_redactions_to_segments,
    apply_redactions_to_text,
    derive_redactions,
    format_tool_call_args,
    normalize_redactable_text,
    redactions_for_export,
)

_FILENAME_SLUG_RE = re.compile(r'[^a-z0-9]+')

CATEGORY_LABELS: dict[str, str] = {
    'author_work': 'Author’s work',
    'ai_assistance': 'AI assistance',
    'record_event': 'Record event',
}

ATTESTATION_LABELS: dict[str, str] = {
    'system_recorded': 'Recorded by producer',
    'user_attested': 'Attested by author (not verified by the library)',
}


def safe_export_filename(record_id: str, project_title: str, fmt: str) -> str:
    """Return an ASCII attachment filename safe for Content-Disposition headers."""
    ext = 'html' if fmt == 'html' else 'md'
    slug = _FILENAME_SLUG_RE.sub('-', (project_title or '').lower()).strip('-')[:60]
    if not slug:
        slug = _FILENAME_SLUG_RE.sub('-', record_id.lower()).strip('-')[:60] or 'project'
    return f'work-record-{slug}.{ext}'


def summarize_entries(entries: list[WorkRecordEntry]) -> dict[str, Any]:
    """Compute structured summary counts for UI display and exports."""
    author_entries = [e for e in entries if e.category == 'author_work']
    ai_entries = [e for e in entries if e.category == 'ai_assistance']
    record_events = [e for e in entries if e.category == 'record_event']
    manual_ai_entries = [e for e in ai_entries if e.entry_type == 'manual_ai_entry']
    conversation_events = [
        e for e in ai_entries if e.entry_type in ('conversation_linked', 'conversation_unlinked')
    ]
    agent_entries = [
        e
        for e in ai_entries
        if e.entry_type
        not in (
            'manual_ai_entry',
            'conversation_linked',
            'conversation_unlinked',
            'work_note',
            'evidence_attached',
            'assistant_chat_linked',
            'assistant_chat_user_turn',
            'assistant_chat_assistant_turn',
        )
    ]
    agent_cli_action_entries = [
        e
        for e in ai_entries
        if e.producer != 'in_app_assistant'
        and e.entry_type
        in ('agent_search', 'agent_read', 'agent_selection', 'agent_citation', 'agent_action')
    ]
    in_app_tool_action_entries = [
        e
        for e in ai_entries
        if e.producer == 'in_app_assistant'
        and e.entry_type
        in ('agent_search', 'agent_read', 'agent_selection', 'agent_citation', 'agent_action', 'selection_suggested')
    ]
    proofread_pass_ids = {
        str(e.details.get('pass_id')).strip()
        for e in entries
        if e.entry_type in ('draft_snapshot', 'ai_revision')
        and isinstance(e.details.get('pass_id'), str)
        and str(e.details.get('pass_id')).strip()
    }
    assistant_chats_state = derive_assistant_chats(entries)
    conversation_links = derive_conversation_links(entries)
    work_notes_state = derive_work_notes(entries)
    attachment_state = derive_evidence_attachments(entries)
    redaction_state = derive_redactions(entries)
    redaction_events = [
        e for e in record_events if e.entry_type in ('redaction', 'redaction_removed')
    ]

    author_type_counts = Counter(e.entry_type for e in author_entries)
    ai_type_counts = Counter(e.entry_type for e in ai_entries)

    tools = sorted({
        str(e.details.get('tool')).strip()
        for e in manual_ai_entries
        if isinstance(e.details.get('tool'), str) and str(e.details.get('tool')).strip()
    })
    agents = sorted({e.actor.name for e in ai_entries if e.actor.kind == 'agent'})

    author_dates = sorted({e.timestamp[:10] for e in author_entries if len(e.timestamp) >= 10})
    all_dates = sorted({e.timestamp[:10] for e in entries if len(e.timestamp) >= 10})
    linked_attachments = attachment_state['linked']

    return {
        'total_entries': len(entries),
        'author_work_count': len(author_entries),
        'ai_assistance_count': len(ai_entries),
        'manual_ai_count': len(manual_ai_entries),
        'agent_action_count': len(agent_entries),
        'agent_cli_action_count': len(agent_cli_action_entries),
        'in_app_tool_action_count': len(in_app_tool_action_entries),
        'read_aloud_count': author_type_counts.get('read_aloud', 0),
        'assistant_chat_count': assistant_chats_state['chat_count'],
        'assistant_chat_linked_count': assistant_chats_state['linked_chat_count'],
        'assistant_chat_turn_count': assistant_chats_state['total_turns'],
        'assistant_chat_user_turn_count': assistant_chats_state['user_turn_count'],
        'assistant_chat_assistant_turn_count': assistant_chats_state['assistant_turn_count'],
        'assistant_chat_branch_count': assistant_chats_state['branch_event_count'],
        'assistant_chat_interrupted_or_failed_count': assistant_chats_state['interrupted_or_failed_count'],
        'assistant_chat_policy_decline_count': assistant_chats_state['policy_decline_count'],
        'policy_refusal_count': ai_type_counts.get('agent_policy_refusal', 0),
        'conversation_link_event_count': len(conversation_events),
        'linked_conversation_count': len(conversation_links['linked']),
        'work_note_confirmed_count': work_notes_state['counts']['confirmed'],
        'work_note_pending_count': work_notes_state['counts']['pending'],
        'work_note_dismissed_count': work_notes_state['counts']['dismissed'],
        'linked_attachment_count': len(linked_attachments),
        'process_evidence_attachment_count': sum(
            1 for item in linked_attachments if item.get('kind') == 'process_evidence'
        ),
        'external_chat_attachment_count': sum(
            1 for item in linked_attachments if item.get('kind') == 'external_chat'
        ),
        'proofread_pass_count': len(proofread_pass_ids),
        'ai_revision_count': ai_type_counts.get('ai_revision', 0),
        'draft_snapshot_count': author_type_counts.get('draft_snapshot', 0),
        'editorial_decision_count': author_type_counts.get('editorial_decision', 0),
        'active_redaction_count': len(redaction_state['active']),
        'redaction_event_count': len(redaction_events),
        'record_event_count': len(record_events),
        'author_type_counts': dict(sorted(author_type_counts.items())),
        'ai_type_counts': dict(sorted(ai_type_counts.items())),
        'manual_tools': tools,
        'named_agents': agents,
        'author_first_date': author_dates[0] if author_dates else None,
        'author_last_date': author_dates[-1] if author_dates else None,
        'first_timestamp': entries[0].timestamp if entries else None,
        'last_timestamp': entries[-1].timestamp if entries else None,
        'active_dates': all_dates,
    }


def _actor_display(entry: WorkRecordEntry) -> str:
    if entry.actor.kind == 'agent':
        return f'Agent: {entry.actor.name}'
    return f'{entry.actor.name} (author)'


def _verification_label(verification: VerificationResult) -> str:
    if verification.status == 'valid':
        return f'Verified intact ({verification.entry_count} {"entry" if verification.entry_count == 1 else "entries"})'
    if verification.status == 'empty':
        return 'Verified intact (no entries recorded yet)'
    return f'Integrity warning — tampering or corruption detected ({len(verification.issues)} {"issue" if len(verification.issues) == 1 else "issues"})'


def _format_detail_value(value: Any) -> str:
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    if value is None:
        return 'None'
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _detail_str(details: dict[str, Any], key: str, fallback: str = '') -> str:
    value = details.get(key)
    if isinstance(value, str) and value.strip():
        return value
    return fallback


_INTERNAL_DETAIL_KEYS: frozenset[str] = frozenset({'request_fingerprint', 'span_sha256', 'source_mtime_ns'})

ARCHIVE_ONLY_ISSUE_CODES: frozenset[str] = frozenset({
    'conversation_archive_corrupt',
    'missing_conversation_archive',
    'conversation_hash_mismatch',
    'conversation_size_mismatch',
    'conversation_meta_mismatch',
    'attachment_archive_corrupt',
    'missing_attachment_archive',
    'attachment_hash_mismatch',
    'attachment_size_mismatch',
    'attachment_meta_mismatch',
    'snapshot_archive_corrupt',
    'missing_snapshot_archive',
    'snapshot_hash_mismatch',
    'snapshot_size_mismatch',
    'submission_archive_corrupt',
    'missing_submission_archive',
    'submission_hash_mismatch',
    'submission_size_mismatch',
    'submission_meta_mismatch',
})

_TAMPERED_ENTRY_WITHHELD_NOTICE = (
    'Entry content withheld because work-record hash-chain verification failed and active redactions cannot be verified.'
)
_TAMPERED_TRANSCRIPT_WITHHELD_NOTICE = (
    'Transcript content withheld because work-record hash-chain verification failed and active redactions cannot be verified.'
)
_TAMPERED_ATTACHMENT_WITHHELD_NOTICE = (
    'Attachment content withheld because work-record hash-chain verification failed and active redactions cannot be verified.'
)


def is_entry_chain_tampered(verification: VerificationResult) -> bool:
    """Return True when the entry hash chain itself (not merely a conversation archive) failed verification."""
    if verification.valid:
        return False
    if not verification.issues:
        return True
    return any(issue.code not in ARCHIVE_ONLY_ISSUE_CODES for issue in verification.issues)


def _detail_pairs(entry: WorkRecordEntry) -> list[tuple[str, str, str]]:
    if not entry.details:
        return []
    label_map = {
        'event_date': 'Date of AI use',
        'tool': 'AI tool or platform',
        'description': 'Description',
        'attested_by': 'Attested by',
        'verified_by_library': 'Verified by library',
        'scope': 'Scope',
        'work_title': 'Book',
        'work_id': 'Book ID',
        'unit_title': 'Reading unit',
        'unit_id': 'Reading unit ID',
        'section_title': 'Section',
        'section_id': 'Section ID',
        'passage_id': 'Passage ID',
        'segment_id': 'Component segment ID',
        'selection_id': 'Selection ID',
        'target_scope': 'Target scope',
        'target_id': 'Target ID',
        'locator': 'Citation locator',
        'locator_type': 'Locator type',
        'locator_origin': 'Locator source',
        'locator_rung': 'Locator rung',
        'printed_page': 'Printed page',
        'page_witness_id': 'Page witness ID',
        'page_witness_identity': 'Page witness identity',
        'page_witness_kind': 'Page witness type',
        'page_witness_edition_evidence': 'Page witness edition evidence',
        'page_witness_checked_by': 'Page witness checked by',
        'page_witness_checked_at': 'Page witness check date',
        'page_witness_page': 'Witnessed printed page',
        'usage_location': 'Source context',
        'unresolved_target': 'Unresolved target reference',
        'attribution': 'Attribution',
        'confirmed_title': 'Confirmed title',
        'updated_title': 'Updated title',
        'quotation': 'Quotation excerpt',
        'char_count': 'Selected characters',
        'usage_kind': 'Research activity',
        'purpose': 'Purpose',
        'usage_id': 'Research-use record ID',
        'annotation_id': 'Annotation ID',
        'field': 'Field',
        'fields': 'Fields',
        'verified_fields': 'Verified fields',
        'provisional_fields': 'Provisional fields',
        'status': 'Verification status',
        'evidence': 'Source evidence',
        'conversation_id': 'Conversation ID',
        'format': 'Transcript format',
        'title': 'Conversation title',
        'source_path': 'Original source path',
        'content_sha256': 'Content SHA-256',
        'byte_size': 'Byte size',
        'imported_at': 'Imported (UTC)',
        'source_session_id': 'Source session ID',
        'turn_count': 'Rendered turns / events',
        'user_prompt_count': 'User-role messages',
        'assistant_response_count': 'Assistant responses',
        'archive_relpath': 'Private archive path',
        'archived_copy_retained': 'Archived transcript copy retained',
        'note': 'Note',
        'full_note': 'Citation note',
        'enabled': 'Recording enabled',
        'source': 'Source / setting',
        'reason': 'Reason',
        'note_id': 'Work note ID',
        'note_date': 'Work note date',
        'note_category': 'Work note category',
        'text': 'Work note text',
        'confirmation_status': 'Confirmation status',
        'dictated_by': 'Dictated by agent',
        'revision_note': 'Revision note',
        'dismissed_by': 'Dismissed by',
        'attachment_id': 'Attachment ID',
        'source_label': 'Source label',
        'extension': 'File extension',
        'raw_filename': 'Filename',
        'archived_at': 'Archived (UTC)',
        'retained': 'Existing entries retained',
        'redaction_id': 'Redaction ID',
        'target_kind': 'Redaction target',
        'entry_id': 'Target entry ID',
        'target_seq': 'Target entry sequence',
        'turn_index': 'Conversation turn',
        'turn_line_number': 'Transcript line',
        'field': 'Target field',
        'start': 'Character start',
        'end': 'Character end',
        'span_length': 'Redacted span length',
        'span_sha256': 'Redacted span SHA-256',
        'export_scope': 'Export scope',
        'original_entry_retained': 'Prior redaction entry retained',
        'fingerprint': 'Work record reference (Record stamp)',
        'format_version': 'Record stamp format',
        'record_tag': 'Opaque record label',
        'fingerprinted_seq': 'Stamped sequence',
        'fingerprinted_hash': 'Stamped head SHA-256',
        'captured_at': 'Captured (UTC)',
        'spoken_summary': 'Spoken summary',
        'delivery_claimed': 'Delivery claimed',
        'pass_id': 'Proofreading pass ID',
        'snapshot_id': 'Draft snapshot ID',
        'snapshot_date': 'Snapshot date',
        'draft_format': 'Draft format',
        'filename': 'Draft filename',
        'extracted_text_sha256': 'Extracted text SHA-256',
        'body_paragraph_count': 'Body paragraphs',
        'footnote_count': 'Footnotes / endnotes',
        'revision_kind': 'Revision kind',
        'edit_id': 'Edit ID',
        'category': 'Mechanics category',
        'before': 'Before',
        'after': 'After',
        'anchor': 'Anchor',
        'context': 'Context',
        'comment_id': 'Comment ID',
        'comment': 'Substantive comment',
        'topic': 'Topic',
        'attachment_id': 'Attachment ID',
        'decision_kind': 'Editorial decision kind',
        'current_filename': 'Current draft filename',
        'current_format': 'Current draft format',
        'current_sha256': 'Current draft SHA-256',
        'current_byte_size': 'Current draft byte size',
        'total_edits': 'Total proposed edits',
        'adopted_count': 'Adopted count',
        'rejected_count': 'Rejected count',
        'rewritten_count': 'Rewritten count',
        'ambiguous_count': 'Ambiguous count',
        'unresolved_count': 'Unresolved count',
        'provisional': 'Provisional',
        'confirmed': 'Author confirmed',
        'ambiguity_notice': 'Reconciliation boundary notice',
        'outcomes': 'Reconciled outcomes',
        'draft_filename': 'Checked draft filename',
        'draft_sha256': 'Checked draft SHA-256',
        'draft_byte_size': 'Checked draft byte size',
        'ready': 'Ready-to-submit check (soft gate)',
        'blocking_count': 'Unacknowledged blocking findings',
        'acknowledged_count': 'Acknowledged findings',
        'total_findings': 'Total flagged findings',
        'quotation_count': 'Quotations checked',
        'quotation_open_discrepancies': 'Open quotation discrepancies',
        'proofread_pass_count': 'Proofreading passes checked',
        'pending_work_note_count': 'Unconfirmed agent-dictated Work notes',
        'agent_cli_action_count': 'Agent CLI actions',
        'linked_conversation_count': 'Linked conversations',
        'external_chat_attachment_count': 'External chat attachments',
        'has_ai_assistance': 'Recorded AI assistance present',
        'include_assistive_technology_disclosure': 'Include assistive technology sentence',
        'course_ai_level': 'Course AI policy level wording',
        'disclosure_draft': 'Generated AI disclosure draft',
        'finding_kind': 'Finding kind',
        'target_key': 'Finding target key',
        'target_sha256': 'Finding target SHA-256',
        'finding_label': 'Finding label',
        'submission_id': 'Submission seal ID',
        'sealed_head_seq': 'Sealed pre-seal head sequence',
        'sealed_head_hash': 'Sealed pre-seal head SHA-256',
        'has_submitted_file': 'Submitted file attached',
        'submission_mode': 'Submission mode',
        'file_sha256': 'Submitted file SHA-256',
        'disclosure_text': 'Finalized AI disclosure statement',
        'seal_seq': 'Submission seal sequence',
        'chat_id': 'Assistant chat ID',
        'chat_title': 'Assistant chat title',
        'turn_id': 'Turn ID',
        'role': 'Speaker role',
        'content': 'Turn text',
        'provider': 'AI provider',
        'model': 'Model',
        'requested_model': 'Requested model',
        'level': 'Model level',
        'instruction_version': 'Instruction version',
        'reply_received': 'Reply received',
        'status_reason': 'Outcome reason',
        'finish_reason': 'Finish reason',
        'parent_turn_id': 'Replies to turn',
        'replaces_turn_id': 'Replaces prompt turn',
        'regenerates_turn_id': 'Regenerates reply turn',
        'request_id': 'Request ID',
        'cost_usd': 'Recorded cost (USD)',
        'cost_basis': 'Cost basis',
        'outgoing_check': 'Outgoing-text check summary',
        'surface': 'Surface',
        'refusal_kind': 'Refusal kind',
        'enforcement': 'Enforcement mode',
        'enforcement_label': 'Enforcement level',
        'tool_name': 'Tool name',
        'tool_call_id': 'Tool call ID',
        'rule': 'Policy rule',
        'rule_label': 'Policy rule label',
        'policy_source': 'Policy source',
        'override_allowed': 'Author override permitted',
        'offered_alternative': 'Offered alternative',
        'syllabus_statement_present': 'Syllabus AI statement present',
        'syllabus_statement_quoted': 'Syllabus AI statement quoted',
        'parent_user_turn_id': 'Author prompt turn ID',
        'policy_decline_entry_ids': 'Linked policy decline entries',
    }
    is_conv_entry = entry.entry_type in ('conversation_linked', 'conversation_unlinked')
    ordered_keys = [
        k for k in label_map if k in entry.details and k not in _INTERNAL_DETAIL_KEYS
    ] + [
        k for k in sorted(entry.details) if k not in label_map and k not in _INTERNAL_DETAIL_KEYS
    ]
    pairs: list[tuple[str, str, str]] = []
    for key in ordered_keys:
        if key == 'note' and is_conv_entry:
            label = 'Link note'
        else:
            label = label_map.get(key, key.replace('_', ' ').capitalize())
        pairs.append((key, label, _format_detail_value(entry.details[key])))
    return pairs


def _speaker_role_badge(
    role: str,
    author_label: str = 'Author',
    speaker_label: str = '',
) -> str:
    cleaned_author = author_label.strip() or 'Author'
    if role == 'user':
        if speaker_label and speaker_label != 'Author prompt':
            return speaker_label
        return f'{cleaned_author} prompt'
    if role == 'assistant':
        return 'Assistant response'
    if role == 'tool':
        return 'Tool event'
    return 'System event'


def _turn_heading_text(turn: ConversationTurn, author_label: str = 'Author') -> str:
    cleaned_author = author_label.strip() or 'Author'
    if turn.speaker_role == 'user':
        if turn.speaker_label and turn.speaker_label != 'Author prompt':
            return f'Turn {turn.index} — {turn.speaker_label}'
        return f'Turn {turn.index} — {cleaned_author} prompt'
    if turn.speaker_role == 'assistant':
        label = turn.speaker_label or 'Assistant response'
        if turn.model and f'({turn.model})' not in label:
            return f'Turn {turn.index} — {label} ({turn.model})'
        return f'Turn {turn.index} — {label}'
    return f'Turn {turn.index} — {turn.speaker_label}'


def _user_prompt_counts(parsed: ParsedConversation) -> tuple[int, int]:
    """Return ``(author_prompt_count, uncertain_user_count)`` without merging uncertain messages into author prompts."""
    uncertain_user_count = sum(
        1
        for turn in parsed.turns
        if turn.speaker_role == 'user' and turn.speaker_label == UNCERTAIN_USER_HARNESS_LABEL
    )
    author_prompt_count = max(0, parsed.user_prompt_count - uncertain_user_count)
    return author_prompt_count, uncertain_user_count


def _transcript_records_summary(parsed: ParsedConversation) -> str:
    """Format transcript record counts while keeping uncertain user-role messages distinct from author prompts."""
    author_prompt_count, uncertain_user_count = _user_prompt_counts(parsed)
    if uncertain_user_count > 0:
        user_summary = (
            f'{author_prompt_count} author prompts, '
            f'{uncertain_user_count} uncertain-origin user-role messages'
        )
    else:
        user_summary = f'{parsed.user_prompt_count} author prompts'
    return (
        f'{parsed.record_count} total JSONL records '
        f'({user_summary}, {parsed.assistant_response_count} assistant responses, '
        f'{parsed.tool_event_count} tool events, {parsed.system_event_count} system events, '
        f'{parsed.telemetry_record_count} runtime metadata/telemetry or deduplicated mirror records preserved in archived copy)'
    )


def _format_tool_call_args(args: Any) -> str:
    return format_tool_call_args(args)


_TAMPERED_ARCHIVE_WITHHELD_NOTICE = (
    'Archive integrity verification also failed for this linked conversation; '
    'details are withheld while chain verification is failing.'
)
_CONV_ID_INLINE_RE = re.compile(r'\bconv_[0-9a-f]{24}\b')
_SUMMARY_DETAIL_KEYS: frozenset[str] = frozenset({
    'work_title',
    'unit_title',
    'section_title',
    'target_title',
    'confirmed_title',
    'updated_title',
    'locator',
    'printed_page',
    'usage_kind',
    'field',
    'status',
    'tool',
    'event_date',
    'description',
    'title',
    'conversation_id',
    'query',
    'reference',
    'engine',
    'local_candidate',
    'location',
    'passage_id',
    'work_id',
    'unit_id',
    'selection_id',
    'target_scope',
    'target_id',
    'usage_event_id',
    'kind',
    'cli_command',
    'override_id',
    'rule',
    'rule_label',
    'reason',
    'revoked_reason',
    'note_id',
    'note_date',
    'note_category',
    'text',
    'source',
    'revision_note',
    'attachment_id',
    'source_label',
    'raw_filename',
    'archived_at',
    'chat_id',
    'chat_title',
    'turn_id',
    'content',
    'provider',
    'model',
    'level',
    'instruction_version',
    'status_reason',
})


def _collect_known_conversation_ids(
    entries: Sequence[WorkRecordEntry],
    conversations: Sequence[LinkedConversationExport],
) -> set[str]:
    known: set[str] = {
        conv.conversation_id for conv in conversations if isinstance(conv.conversation_id, str) and conv.conversation_id
    }
    for entry in entries:
        cid = entry.details.get('conversation_id')
        if isinstance(cid, str) and cid.strip():
            known.add(cid.strip())
    return known


def _scrub_tampered_diagnostic_message(message: str, known_conv_ids: set[str]) -> str:
    cleaned = _CONV_ID_INLINE_RE.sub('[conversation ID withheld]', message)
    for cid in sorted(known_conv_ids, key=len, reverse=True):
        if cid and cid in cleaned:
            cleaned = cleaned.replace(cid, '[conversation ID withheld]')
    return cleaned


def _build_redaction_indexes(
    active: Sequence[ActiveRedaction],
) -> tuple[
    dict[tuple[str, str], list[ActiveRedaction]],
    dict[tuple[str, int, str], list[ActiveRedaction]],
    frozenset[str],
]:
    by_entry: dict[tuple[str, str], list[ActiveRedaction]] = {}
    by_turn: dict[tuple[str, int, str], list[ActiveRedaction]] = {}
    detail_redacted_ids: set[str] = set()
    for item in active:
        if item.target_kind == 'entry' and item.entry_id:
            by_entry.setdefault((item.entry_id, item.field), []).append(item)
            if item.field.startswith('details.'):
                detail_redacted_ids.add(item.entry_id)
        elif item.target_kind == 'conversation_turn' and item.conversation_id and item.turn_index is not None:
            by_turn.setdefault((item.conversation_id, item.turn_index, item.field), []).append(item)
    return by_entry, by_turn, frozenset(detail_redacted_ids)


def _build_attachment_redaction_index(
    active: Sequence[ActiveRedaction],
) -> dict[tuple[str, str], list[ActiveRedaction]]:
    by_attachment: dict[tuple[str, str], list[ActiveRedaction]] = {}
    for item in active:
        if item.target_kind == 'attachment' and item.attachment_id:
            by_attachment.setdefault((item.attachment_id, item.field), []).append(item)
    return by_attachment


def _segments_to_text(segments: Sequence[RedactedSegment]) -> str:
    return ''.join(seg.text for seg in segments)


def _project_redaction(item: ActiveRedaction, new_start: int, new_end: int) -> ActiveRedaction:
    return ActiveRedaction(
        redaction_id=item.redaction_id,
        seq=item.seq,
        timestamp=item.timestamp,
        actor_kind=item.actor_kind,
        actor_id=item.actor_id,
        actor_name=item.actor_name,
        target_kind=item.target_kind,
        field=item.field,
        start=new_start,
        end=new_end,
        span_length=new_end - new_start,
        span_sha256=item.span_sha256,
        reason=item.reason,
        export_scope=item.export_scope,
        entry_id=item.entry_id,
        target_seq=item.target_seq,
        conversation_id=item.conversation_id,
        turn_index=item.turn_index,
    )


def _project_linear_redactions(
    redactions: Sequence[ActiveRedaction],
    *,
    offset: int,
    field_len: int,
    summary_len: int,
) -> list[ActiveRedaction]:
    projected: list[ActiveRedaction] = []
    for item in redactions:
        if item.start >= field_len or item.end <= 0:
            continue
        start = max(offset + max(item.start, 0), 0)
        end = min(offset + min(item.end, field_len), summary_len)
        if offset + min(item.end, field_len) > summary_len and start < summary_len:
            end = summary_len
        if start < end:
            projected.append(_project_redaction(item, start, end))
    return projected


def _clip_summary_expected(value: str) -> str:
    if len(value) <= MAX_SUMMARY:
        return value
    return value[: MAX_SUMMARY - 1].rstrip() + '…'


def _clip_collapsed_preview(value: str, maximum: int) -> str:
    """Replicate whitespace-collapsing preview clipping used by CLI and governance summaries."""
    compact = ' '.join(normalize_redactable_text(value).split())
    if len(compact) <= maximum:
        return compact
    return compact[: max(1, maximum - 1)].rstrip() + '…'


def _project_collapsed_preview_redactions(
    raw_text: str,
    redactions: Sequence[ActiveRedaction],
    *,
    preview_len: int,
    clipped: bool,
    offset: int,
    summary_len: int,
    summary_clipped: bool = False,
) -> list[ActiveRedaction]:
    """Project detail redactions through full-text whitespace-collapsing and preview clipping."""
    if not redactions or preview_len <= 0 or offset >= summary_len:
        return []
    normalized = normalize_redactable_text(raw_text)
    if not normalized:
        return []
    collapsed_ranges: list[tuple[int, int]] = []
    collapsed_pos = 0
    seen_token = False
    pending_space = False
    for ch in normalized:
        if ch.isspace():
            if seen_token:
                pending_space = True
                collapsed_ranges.append((collapsed_pos, collapsed_pos + 1))
            else:
                collapsed_ranges.append((0, 0))
        else:
            if pending_space:
                collapsed_pos += 1
                pending_space = False
            collapsed_ranges.append((collapsed_pos, collapsed_pos + 1))
            collapsed_pos += 1
            seen_token = True
    collapsed_len = collapsed_pos
    idx = len(normalized) - 1
    while idx >= 0 and normalized[idx].isspace():
        collapsed_ranges[idx] = (collapsed_len, collapsed_len)
        idx -= 1

    visible_body_len = (preview_len - 1) if clipped else preview_len
    summary_body_len = (summary_len - 1) if summary_clipped else summary_len
    slot_end = min(offset + preview_len, summary_len)
    projected: list[ActiveRedaction] = []
    for item in redactions:
        rs = max(item.start, 0)
        re_ = min(item.end, len(normalized))
        if rs >= re_:
            continue
        non_empty = [collapsed_ranges[i] for i in range(rs, re_) if collapsed_ranges[i][0] < collapsed_ranges[i][1]]
        if not non_empty:
            continue
        c_start = min(r[0] for r in non_empty)
        c_end = max(r[1] for r in non_empty)
        if c_start >= visible_body_len:
            continue
        s_start = max(offset + c_start, 0)
        if s_start >= summary_body_len:
            continue
        if c_end > visible_body_len:
            s_end = slot_end
        else:
            s_end = min(offset + c_end, summary_len)
        if offset + c_end > summary_body_len and s_start < summary_len:
            s_end = max(s_end, summary_len)
        if s_start < s_end:
            projected.append(_project_redaction(item, s_start, s_end))
    return projected


def _project_collapsed_template_parts(
    summary_text: str,
    specs: Sequence[tuple[str | tuple[str, ...] | None, str, int | None]],
    *,
    summary_limit: int,
    entry_id: str,
    entry_map: dict[tuple[str, str], list[ActiveRedaction]],
) -> list[ActiveRedaction] | None:
    """Match a template whose dynamic detail parts are whitespace-collapsed and optionally preview-clipped."""
    rendered_parts: list[tuple[str | tuple[str, ...] | None, str, str, bool]] = []
    for key_spec, raw_val, preview_limit in specs:
        if key_spec is None:
            rendered_parts.append((None, raw_val, raw_val, False))
        elif preview_limit is not None:
            compact = ' '.join(normalize_redactable_text(raw_val).split())
            piece = _clip_collapsed_preview(raw_val, preview_limit)
            rendered_parts.append((key_spec, raw_val, piece, len(compact) > preview_limit))
        else:
            compact = ' '.join(normalize_redactable_text(raw_val).split())
            rendered_parts.append((key_spec, raw_val, compact, False))

    full_joined = ''.join(piece for _, _, piece, _ in rendered_parts)
    if len(full_joined) <= summary_limit:
        expected = full_joined
        summary_clipped = False
    else:
        expected = full_joined[: max(1, summary_limit - 1)].rstrip() + '…'
        summary_clipped = True
    if summary_text != expected:
        return None

    summary_len = len(summary_text)
    projected: list[ActiveRedaction] = []
    offset = 0
    for key_spec, raw_val, piece, part_clipped in rendered_parts:
        if offset >= summary_len:
            break
        if key_spec is not None:
            keys = (key_spec,) if isinstance(key_spec, str) else key_spec
            for key in keys:
                reds = entry_map.get((entry_id, f'details.{key}'), [])
                if reds:
                    projected.extend(
                        _project_collapsed_preview_redactions(
                            raw_val,
                            reds,
                            preview_len=len(piece),
                            clipped=part_clipped,
                            offset=offset,
                            summary_len=summary_len,
                            summary_clipped=summary_clipped,
                        )
                    )
        offset += len(piece)
    return projected


def _project_cli_activity_summary(
    summary_text: str,
    entry: WorkRecordEntry,
    entry_map: dict[tuple[str, str], list[ActiveRedaction]],
) -> list[ActiveRedaction] | None:
    """Project detail redactions onto CLI-recorded activity, override, and refusal summaries."""
    details = entry.details
    cli_command = details.get('cli_command')
    if isinstance(cli_command, str) and cli_command:
        if cli_command == 'search' and entry.entry_type in ('agent_search', 'author_action'):
            raw_query = str(details.get('query') or '')
            exact = details.get('exact') is True
            raw_local_candidate = str(details.get('local_candidate') or '')
            raw_engine = str(details.get('engine') or '')
            if exact:
                engine_parts: list[tuple[str | None, str, int | None]] = [(None, 'exact', None)]
            elif raw_local_candidate:
                engine_parts = [(None, 'local:', None), ('local_candidate', raw_local_candidate, 80)]
            else:
                engine_label = raw_engine or 'default'
                engine_key: str | None = None if not raw_engine else 'engine'
                engine_parts = [(engine_key, engine_label, 40)]
            extra_parts: list[tuple[str | None, str, int | None]] = []
            if details.get('hybrid') is True:
                extra_parts.append((None, ', hybrid' if details.get('hybrid_fusion') is True else ', exact-only rank fusion', None))
            if details.get('rerank') is True:
                raw_reranker = str(details.get('reranker') or '')
                if raw_reranker:
                    extra_parts.append((None, ', rerank=', None))
                    extra_parts.append(('reranker', raw_reranker, 64))
                else:
                    extra_parts.append((None, ', rerank', None))
            if details.get('with_context') is True:
                extra_parts.append((None, ', with context', None))
            direct_count = details.get('direct_count')
            connections_count = details.get('connections_count')
            if is_strict_int(direct_count) and is_strict_int(connections_count):
                for search_prefix in ('CLI search (', 'Assistant search ('):
                    matched = _project_collapsed_template_parts(
                        summary_text,
                        [
                            (None, search_prefix, None),
                            *engine_parts,
                            *extra_parts,
                            (None, ') for "', None),
                            ('query', raw_query, 160),
                            (None, f'" ({direct_count} direct, {connections_count} connections).', None),
                        ],
                        summary_limit=900,
                        entry_id=entry.entry_id,
                        entry_map=entry_map,
                    )
                    if matched is not None:
                        return matched
            # Fail closed on custom/unmappable search summaries when details.query is redacted.
            query_reds = entry_map.get((entry.entry_id, 'details.query'), [])
            if query_reds:
                return [_project_redaction(item, 0, len(summary_text)) for item in query_reds]
            return None

        if cli_command == 'scripture passage' and entry.entry_type in ('agent_search', 'author_action'):
            raw_ref = str(details.get('reference') or '')
            total_matches = details.get('total_matches')
            total_books = details.get('total_books')
            explicit_matches = details.get('explicit_matches')
            inferred_matches = details.get('inferred_matches')
            if (
                is_strict_int(total_matches)
                and is_strict_int(total_books)
                and is_strict_int(explicit_matches)
                and is_strict_int(inferred_matches)
            ):
                for sc_prefix in ('Assistant scripture passage lookup for "', 'CLI scripture passage lookup for "'):
                    matched = _project_collapsed_template_parts(
                        summary_text,
                        [
                            (None, sc_prefix, None),
                            ('reference', raw_ref, 160),
                            (
                                None,
                                f'" ({total_matches} match(es) across {total_books} book(s); '
                                f'{explicit_matches} explicit, {inferred_matches} inferred).',
                                None,
                            ),
                        ],
                        summary_limit=900,
                        entry_id=entry.entry_id,
                        entry_map=entry_map,
                    )
                    if matched is not None:
                        return matched
            ref_reds = entry_map.get((entry.entry_id, 'details.reference'), [])
            if ref_reds:
                return [_project_redaction(item, 0, len(summary_text)) for item in ref_reds]
            return None

        if cli_command == 'read' and entry.entry_type in ('agent_read', 'author_action'):
            passage_id = str(details.get('passage_id') or '')
            work_id = str(details.get('work_id') or '')
            raw_title = str(details.get('title') or '')
            raw_location = str(details.get('location') or '')
            offset_val = details.get('offset')
            if is_strict_int(offset_val):
                title_key = 'title' if raw_title else 'work_id'
                title_raw = raw_title or work_id
                for read_prefix in ('CLI read passage ', 'Assistant read passage '):
                    base_specs: list[tuple[str | tuple[str, ...] | None, str, int | None]] = [
                        (None, read_prefix, None),
                        ('passage_id', passage_id, 160),
                        (None, ' from "', None),
                        (title_key, title_raw, 160),
                    ]
                    if raw_location:
                        matched = _project_collapsed_template_parts(
                            summary_text,
                            [
                                *base_specs,
                                (None, '" (', None),
                                ('location', raw_location, 160),
                                (None, f', offset {offset_val}).', None),
                            ],
                            summary_limit=900,
                            entry_id=entry.entry_id,
                            entry_map=entry_map,
                        )
                        if matched is not None:
                            return matched
                    else:
                        matched = _project_collapsed_template_parts(
                            summary_text,
                            [*base_specs, (None, f'" (offset {offset_val}).', None)],
                            summary_limit=900,
                            entry_id=entry.entry_id,
                            entry_map=entry_map,
                        )
                        if matched is not None:
                            return matched
                        # Passage heading fallback when details.location is empty: project verified prefix before heading.
                        prefix_specs: list[tuple[str | tuple[str, ...] | None, str, int | None]] = [
                            *base_specs,
                            (None, '" (', None),
                        ]
                        prefix_str = (
                            f'{read_prefix}{_clip_collapsed_preview(passage_id, 160)} '
                            f'from "{_clip_collapsed_preview(title_raw, 160)}" ('
                        )
                        suffix_str = f', offset {offset_val}).'
                        if summary_text.startswith(prefix_str) and summary_text.endswith(suffix_str):
                            return _project_collapsed_template_parts(
                                prefix_str,
                                prefix_specs,
                                summary_limit=900,
                                entry_id=entry.entry_id,
                                entry_map=entry_map,
                            )
            return None

        if cli_command == 'contents' and entry.entry_type in ('agent_read', 'author_action'):
            work_id = str(details.get('work_id') or '')
            raw_title = str(details.get('title') or '')
            offset_val = details.get('offset')
            total_nodes = details.get('total_nodes')
            if is_strict_int(offset_val) and is_strict_int(total_nodes):
                title_key = 'title' if raw_title else 'work_id'
                title_raw = raw_title or work_id
                for contents_prefix in ('CLI listed contents of "', 'Assistant listed contents of "'):
                    matched = _project_collapsed_template_parts(
                        summary_text,
                        [
                            (None, contents_prefix, None),
                            (title_key, title_raw, 160),
                            (None, '" (', None),
                            ('work_id', work_id, 160),
                            (None, f'; offset {offset_val}, {total_nodes} outline nodes).', None),
                        ],
                        summary_limit=900,
                        entry_id=entry.entry_id,
                        entry_map=entry_map,
                    )
                    if matched is not None:
                        return matched
            return None

        if cli_command == 'read-unit' and entry.entry_type in ('agent_read', 'author_action'):
            unit_id = str(details.get('unit_id') or '')
            work_id = str(details.get('work_id') or '')
            raw_unit_title = str(details.get('unit_title') or '')
            raw_work_title = str(details.get('work_title') or '')
            cursor_val = details.get('cursor')
            block_count = details.get('block_count')
            if is_strict_int(cursor_val) and is_strict_int(block_count):
                u_key = 'unit_title' if raw_unit_title else 'unit_id'
                u_raw = raw_unit_title or unit_id
                w_key = 'work_title' if raw_work_title else 'work_id'
                w_raw = raw_work_title or work_id
                for unit_prefix in ('CLI read unit "', 'Assistant read unit "'):
                    matched = _project_collapsed_template_parts(
                        summary_text,
                        [
                            (None, unit_prefix, None),
                            (u_key, u_raw, 160),
                            (None, '" in "', None),
                            (w_key, w_raw, 160),
                            (None, '" (', None),
                            ('unit_id', unit_id, 160),
                            (None, f'; cursor {cursor_val}, {block_count} blocks).', None),
                        ],
                        summary_limit=900,
                        entry_id=entry.entry_id,
                        entry_map=entry_map,
                    )
                    if matched is not None:
                        return matched
            return None

        if cli_command in ('cite', 'cite-unit', 'cite-selection') and entry.entry_type in (
            'agent_citation',
            'author_action',
        ):
            target_scope = str(details.get('target_scope') or '')
            target_id = str(details.get('target_id') or '')
            warning_count = details.get('warning_count')
            if is_strict_int(warning_count):
                ready_str = 'yes' if details.get('ready') is True else 'no'
                for cite_prefix in (
                    'CLI drafted citation for ',
                    'Assistant drafted Chicago 18 citation for ',
                ):
                    matched = _project_collapsed_template_parts(
                        summary_text,
                        [
                            (None, cite_prefix, None),
                            ('target_scope', target_scope, 40),
                            (None, ' ', None),
                            ('target_id', target_id, 160),
                            (None, f' (ready: {ready_str}, warnings: {warning_count}).', None),
                        ],
                        summary_limit=900,
                        entry_id=entry.entry_id,
                        entry_map=entry_map,
                    )
                    if matched is not None:
                        return matched
            return None

        if cli_command in ('create-selection', 'selection') and entry.entry_type in (
            'agent_selection',
            'agent_read',
            'author_action',
        ):
            sel_id = str(details.get('selection_id') or '')
            unit_id = str(details.get('unit_id') or '')
            verb = 'created selection' if cli_command == 'create-selection' else 'inspected selection'
            return _project_collapsed_template_parts(
                summary_text,
                [
                    (None, f'CLI {verb} ', None),
                    ('selection_id', sel_id, 160),
                    (None, ' in unit ', None),
                    ('unit_id', unit_id, 160),
                    (None, '.', None),
                ],
                summary_limit=900,
                entry_id=entry.entry_id,
                entry_map=entry_map,
            )

        if cli_command == 'usage_record' and entry.entry_type in ('agent_action', 'author_action'):
            event_id = str(details.get('usage_event_id') or '')
            kind = str(details.get('kind') or '')
            target_scope = str(details.get('target_scope') or '')
            raw_target_id = str(details.get('target_id') or '')
            raw_work_id = str(details.get('work_id') or '')
            target_id = raw_target_id or raw_work_id
            if target_id:
                tid_key: str | tuple[str, ...] = (
                    ('target_id', 'work_id')
                    if raw_target_id and raw_target_id == raw_work_id
                    else ('target_id' if raw_target_id else 'work_id')
                )
                return _project_collapsed_template_parts(
                    summary_text,
                    [
                        (None, 'CLI recorded research use (', None),
                        ('kind', kind, 60),
                        (None, ') for ', None),
                        ('target_scope', target_scope, 40),
                        (None, ' ', None),
                        (tid_key, target_id, 160),
                        (None, ' (event ', None),
                        ('usage_event_id', event_id, 160),
                        (None, ').', None),
                    ],
                    summary_limit=900,
                    entry_id=entry.entry_id,
                    entry_map=entry_map,
                )
            return _project_collapsed_template_parts(
                summary_text,
                [
                    (None, 'CLI recorded research use (', None),
                    ('kind', kind, 60),
                    (None, ') (', None),
                    ('target_scope', target_scope, 40),
                    (None, ') (event ', None),
                    ('usage_event_id', event_id, 160),
                    (None, ').', None),
                ],
                summary_limit=900,
                entry_id=entry.entry_id,
                entry_map=entry_map,
            )

        if entry.entry_type == 'agent_policy_refusal':
            rule = str(details.get('rule') or '')
            cmd_norm = ' '.join(normalize_redactable_text(cli_command).split())
            rule_norm = ' '.join(normalize_redactable_text(rule).split())
            if cmd_norm and rule_norm:
                policy_source = str(details.get('policy_source') or '')
                source_phrase = {
                    'course': 'parent Course AI policy',
                    'project': 'Project AI policy',
                    'course_and_project': 'parent Course and Project AI policy',
                }.get(policy_source, 'source AI processing permission')
                full_rule_prefix = (
                    f"Refused {cmd_norm} under {rule_norm}: "
                    f"Refused agent command '{cmd_norm}' because the {source_phrase} enforces '{rule_norm}': "
                )
                full_rule_specs: list[tuple[str | tuple[str, ...] | None, str, int | None]] = [
                    (None, 'Refused ', None),
                    ('cli_command', cli_command, None),
                    (None, ' under ', None),
                    ('rule', rule, None),
                    (None, ": Refused agent command '", None),
                    ('cli_command', cli_command, None),
                    (None, f"' because the {source_phrase} enforces '", None),
                    ('rule', rule, None),
                    (None, "': ", None),
                ]
                default_tail_specs: list[tuple[str | tuple[str, ...] | None, str, int | None]] = [
                    *full_rule_specs,
                    (None, 'Rule ', None),
                    ('rule', rule, None),
                    (None, ' forbids this action.', None),
                ]
                matched_default = _project_collapsed_template_parts(
                    summary_text,
                    default_tail_specs,
                    summary_limit=900,
                    entry_id=entry.entry_id,
                    entry_map=entry_map,
                )
                if matched_default is not None:
                    return matched_default
                if summary_text.startswith(full_rule_prefix):
                    return _project_collapsed_template_parts(
                        full_rule_prefix,
                        full_rule_specs,
                        summary_limit=900,
                        entry_id=entry.entry_id,
                        entry_map=entry_map,
                    )
                short_prefix = f'Refused {cmd_norm} under {rule_norm}: '
                if summary_text.startswith(short_prefix):
                    return _project_collapsed_template_parts(
                        short_prefix,
                        [
                            (None, 'Refused ', None),
                            ('cli_command', cli_command, None),
                            (None, ' under ', None),
                            ('rule', rule, None),
                            (None, ': ', None),
                        ],
                        summary_limit=900,
                        entry_id=entry.entry_id,
                        entry_map=entry_map,
                    )
            return None

    if entry.entry_type == 'selection_suggested':
        suggestion_id = str(details.get('suggestion_id') or '')
        raw_work_title = str(details.get('work_title') or '')
        work_id = str(details.get('work_id') or '')
        work_title = raw_work_title or work_id
        loc_text = str(details.get('location') or '')
        if suggestion_id and work_title:
            wt_key: str | tuple[str, ...] = (
                ('work_title', 'work_id') if not raw_work_title and work_id else 'work_title'
            )
            parts: list[tuple[str | tuple[str, ...] | None, str, int | None]] = [
                (None, 'Assistant suggested selection ', None),
                ('suggestion_id', suggestion_id, 160),
                (None, ' from "', None),
                (wt_key, work_title, 160),
                (None, '"', None),
            ]
            if loc_text:
                parts.extend([
                    (None, ' (', None),
                    ('location', loc_text, 160),
                    (None, ')', None),
                ])
            parts.append((None, ' (awaiting author confirmation).', None))
            return _project_collapsed_template_parts(
                summary_text,
                parts,
                summary_limit=900,
                entry_id=entry.entry_id,
                entry_map=entry_map,
            )
        return None

    if entry.entry_type == 'agent_policy_refusal':
        refusal_kind = str(details.get('refusal_kind') or '')
        rule = str(details.get('rule') or '')
        reason = str(details.get('reason') or '')
        if refusal_kind == 'activity_rule_decline':
            chat_title = str(details.get('chat_title') or '')
            rule_label = str(details.get('rule_label') or '')
            if chat_title and rule_label and rule and reason:
                return _project_collapsed_template_parts(
                    summary_text,
                    [
                        (None, 'Assistant chat “', None),
                        ('chat_title', chat_title, None),
                        (None, '”: declined request under ', None),
                        ('rule_label', rule_label, None),
                        (None, ' (', None),
                        ('rule', rule, None),
                        (None, ') — ', None),
                        ('reason', reason, None),
                    ],
                    summary_limit=MAX_SUMMARY,
                    entry_id=entry.entry_id,
                    entry_map=entry_map,
                )
        if rule == 'forbid_all_ai' and reason and summary_text.startswith('Assistant chat blocked under forbid_all_ai: '):
            return _project_collapsed_template_parts(
                summary_text,
                [
                    (None, 'Assistant chat blocked under ', None),
                    ('rule', rule, None),
                    (None, ': ', None),
                    ('reason', reason, None),
                ],
                summary_limit=MAX_SUMMARY,
                entry_id=entry.entry_id,
                entry_map=entry_map,
            )
        return None

    if entry.entry_type == 'policy_override_recorded':
        rule = str(details.get('rule') or '')
        reason = str(details.get('reason') or '')
        if rule and reason:
            return _project_collapsed_template_parts(
                summary_text,
                [
                    (None, 'Recorded Project AI policy override for ', None),
                    ('rule', rule, None),
                    (None, ': ', None),
                    ('reason', reason, None),
                ],
                summary_limit=800,
                entry_id=entry.entry_id,
                entry_map=entry_map,
            )
        return None

    if entry.entry_type == 'policy_override_revoked':
        override_id = str(details.get('override_id') or '')
        rule = str(details.get('rule') or '')
        revoked_reason = str(details.get('revoked_reason') or '')
        if override_id and rule:
            if revoked_reason:
                return _project_collapsed_template_parts(
                    summary_text,
                    [
                        (None, 'Revoked Project AI policy override ', None),
                        ('override_id', override_id, None),
                        (None, ' (', None),
                        ('rule', rule, None),
                        (None, '): ', None),
                        ('revoked_reason', revoked_reason, None),
                    ],
                    summary_limit=800,
                    entry_id=entry.entry_id,
                    entry_map=entry_map,
                )
            return _project_collapsed_template_parts(
                summary_text,
                [
                    (None, 'Revoked Project AI policy override ', None),
                    ('override_id', override_id, None),
                    (None, ' (', None),
                    ('rule', rule, None),
                    (None, ').', None),
                ],
                summary_limit=800,
                entry_id=entry.entry_id,
                entry_map=entry_map,
            )
        return None

    if entry.entry_type == 'assistant_chat_linked':
        meta_reds_link: list[ActiveRedaction] = []
        for fkey in (
            'details.chat_title',
            'details.source_home_kind',
            'details.source_course_title',
            'details.source_course_id',
            'details.chat_id',
            'details.linked_at',
        ):
            meta_reds_link.extend(entry_map.get((entry.entry_id, fkey), []))
        if not meta_reds_link:
            return None
        return [_project_redaction(item, 0, len(summary_text)) for item in meta_reds_link]

    if entry.entry_type in ('assistant_chat_user_turn', 'assistant_chat_assistant_turn'):
        meta_reds: list[ActiveRedaction] = []
        for fkey in ('details.chat_title', 'details.model', 'details.provider', 'details.instruction_version', 'details.level'):
            meta_reds.extend(entry_map.get((entry.entry_id, fkey), []))
        if not meta_reds:
            return None
        chat_title = str(details.get('chat_title') or '')
        turn_index = details.get('turn_index')
        if is_strict_int(turn_index):
            if entry.entry_type == 'assistant_chat_user_turn':
                for action_str in ('author prompt edited and resent', 'author prompt sent'):
                    matched = _project_collapsed_template_parts(
                        summary_text,
                        [
                            (None, 'Assistant chat “', None),
                            ('chat_title', chat_title, None),
                            (None, f'”: {action_str} (turn {turn_index}).', None),
                        ],
                        summary_limit=1000,
                        entry_id=entry.entry_id,
                        entry_map=entry_map,
                    )
                    if matched is not None:
                        return matched
            else:
                model_val = str(details.get('model') or '')
                lvl_raw = str(details.get('level') or '')
                lvl_lbl = _assistant_chat_level_label(lvl_raw)
                lvl_reds = entry_map.get((entry.entry_id, 'details.level'), [])
                for outcome_str in (
                    'regenerated reply',
                    'assistant reply',
                    'stopped early with partial reply',
                    'stopped before a reply arrived',
                    'request failed with partial reply',
                    'request failed, no reply',
                    'request interrupted with partial reply',
                    'request interrupted before reply',
                ):
                    matched = _project_collapsed_template_parts(
                        summary_text,
                        [
                            (None, 'Assistant chat “', None),
                            ('chat_title', chat_title, None),
                            (None, f'”: {outcome_str} ({lvl_lbl}, ', None),
                            ('model', model_val, None),
                            (None, f', turn {turn_index}).', None),
                        ],
                        summary_limit=1000,
                        entry_id=entry.entry_id,
                        entry_map=entry_map,
                    )
                    if matched is not None:
                        if lvl_reds:
                            marker = f'”: {outcome_str} ('
                            pos = summary_text.find(marker)
                            lvl_start = pos + len(marker) if pos >= 0 else -1
                            lvl_end = lvl_start + len(lvl_lbl) if lvl_start >= 0 else -1
                            if lvl_start >= 0 and summary_text[lvl_start:lvl_end] == lvl_lbl:
                                matched = [
                                    *matched,
                                    *(_project_redaction(item, lvl_start, lvl_end) for item in lvl_reds),
                                ]
                            else:
                                return [_project_redaction(item, 0, len(summary_text)) for item in meta_reds]
                        return matched
        # Fail closed on custom/unmappable chat summaries when redacted metadata fields may appear in summary.
        return [_project_redaction(item, 0, len(summary_text)) for item in meta_reds]

    return None


def _locator_suffix_parts(details: dict[str, Any]) -> list[tuple[str | tuple[str, ...] | None, str]]:
    printed_page = normalize_redactable_text(str(details.get('printed_page') or ''))
    locator = normalize_redactable_text(str(details.get('locator') or ''))
    locator_origin = normalize_redactable_text(str(details.get('locator_origin') or ''))
    if printed_page:
        keys: str | tuple[str, ...] = (
            ('printed_page', 'locator') if locator == printed_page else 'printed_page'
        )
        if locator_origin == 'page_witness':
            return [(None, ' (p. '), (keys, printed_page), (None, ' via page witness)')]
        return [(None, ' (p. '), (keys, printed_page), (None, ')')]
    if locator:
        return [(None, ' ('), ('locator', locator), (None, ')')]
    return []


def _project_parts_into_prefix(
    parts: Sequence[tuple[str | tuple[str, ...] | None, str]],
    *,
    entry_id: str,
    entry_map: dict[tuple[str, str], list[ActiveRedaction]],
    summary_len: int,
) -> list[ActiveRedaction]:
    projected: list[ActiveRedaction] = []
    offset = 0
    for key_spec, piece in parts:
        if offset >= summary_len:
            break
        if key_spec is not None:
            keys = (key_spec,) if isinstance(key_spec, str) else key_spec
            for key in keys:
                reds = entry_map.get((entry_id, f'details.{key}'), [])
                if reds:
                    projected.extend(
                        _project_linear_redactions(
                            reds,
                            offset=offset,
                            field_len=len(piece),
                            summary_len=summary_len,
                        )
                    )
        offset += len(piece)
    return projected


def _project_template_parts(
    summary_text: str,
    parts: Sequence[tuple[str | tuple[str, ...] | None, str]],
    entry_id: str,
    entry_map: dict[tuple[str, str], list[ActiveRedaction]],
) -> list[ActiveRedaction] | None:
    expected = _clip_summary_expected(''.join(piece for _, piece in parts))
    if summary_text != expected:
        return None
    return _project_parts_into_prefix(
        parts,
        entry_id=entry_id,
        entry_map=entry_map,
        summary_len=len(summary_text),
    )


def _project_for_target_template(
    summary_text: str,
    prefix_parts: Sequence[tuple[str | tuple[str, ...] | None, str]],
    *,
    target_scope: str,
    work_title: str,
    target_title_detail: str,
    entry_id: str,
    entry_map: dict[tuple[str, str], list[ActiveRedaction]],
) -> list[ActiveRedaction] | None:
    """Match ``<prefix> for <target_scope> “<target_title>” (<work_title>).`` (including MAX_SUMMARY clipping)."""
    # First try exact match when target_title == work_title (or stored target_title detail).
    exact_candidates: list[tuple[str, str]] = []
    if target_title_detail:
        exact_candidates.append(('target_title', target_title_detail))
    if work_title:
        exact_candidates.append(('work_title', work_title))
    for t_key, t_val in exact_candidates:
        parts = [
            *prefix_parts,
            ('target_scope', target_scope),
            (None, ' “'),
            (t_key, t_val),
            (None, '” ('),
            ('work_title', work_title),
            (None, ').'),
        ]
        matched = _project_template_parts(summary_text, parts, entry_id, entry_map)
        if matched is not None:
            return matched

    # Fallback for section/unit annotations & guided reviews where target_title is not stored separately.
    lead_parts: list[tuple[str | tuple[str, ...] | None, str]] = [
        *prefix_parts,
        ('target_scope', target_scope),
        (None, ' “'),
    ]
    prefix_str = ''.join(piece for _, piece in lead_parts)
    suffix_str = f'” ({work_title}).'
    summary_len = len(summary_text)
    is_clipped = summary_len >= MAX_SUMMARY - 1 and summary_text.endswith('…')

    # Case A: clipped inside prefix_parts or target_scope before target_title even starts
    # (note: _clip_line / _clip_summary_expected strip trailing whitespace before '…', so len can be < MAX_SUMMARY).
    if (
        is_clipped
        and len(prefix_str) >= MAX_SUMMARY - 1
        and (prefix_str[: MAX_SUMMARY - 1].rstrip() + '…') == summary_text
    ):
        return _project_parts_into_prefix(
            lead_parts,
            entry_id=entry_id,
            entry_map=entry_map,
            summary_len=summary_len,
        )

    if not summary_text.startswith(prefix_str):
        return None

    # Case B1: unclipped summary ending cleanly with ” (<work_title>).
    if (
        not is_clipped
        and summary_text.endswith(suffix_str)
        and summary_len > len(prefix_str) + len(suffix_str)
    ):
        mid_title = summary_text[len(prefix_str) : summary_len - len(suffix_str)]
        mid_key: str | None = (
            'target_title'
            if target_title_detail and mid_title == target_title_detail
            else ('work_title' if work_title and mid_title == work_title else None)
        )
        parts = [
            *lead_parts,
            (mid_key, mid_title),
            (None, '” ('),
            ('work_title', work_title),
            (None, ').'),
        ]
        return _project_template_parts(summary_text, parts, entry_id, entry_map)

    # Case B2: clipped summary — always project matched prefix_parts & target_scope,
    # project an unambiguous clipped trailing ” (<work_title>… span, and fail closed on ambiguous/unmappable tails.
    if is_clipped:
        projected = _project_parts_into_prefix(
            lead_parts,
            entry_id=entry_id,
            entry_map=entry_map,
            summary_len=summary_len,
        )
        tail = summary_text[len(prefix_str) : -1]
        work_title_mapped = False
        if tail.count('” (') == 1:
            marker = tail.index('” (')
            mid_title = tail[:marker]
            reconstructed = f'{prefix_str}{mid_title}” ({work_title}).'
            has_target_red = bool(entry_map.get((entry_id, 'details.target_title')))
            if _clip_summary_expected(reconstructed) == summary_text and (
                not has_target_red or (target_title_detail and mid_title == target_title_detail)
            ):
                work_title_mapped = True
                mid_key_c: str | None = (
                    'target_title'
                    if target_title_detail and mid_title == target_title_detail
                    else ('work_title' if work_title and mid_title == work_title else None)
                )
                tail_parts: list[tuple[str | tuple[str, ...] | None, str]] = [
                    *lead_parts,
                    (mid_key_c, mid_title),
                    (None, '” ('),
                    ('work_title', work_title),
                    (None, ').'),
                ]
                return _project_parts_into_prefix(
                    tail_parts,
                    entry_id=entry_id,
                    entry_map=entry_map,
                    summary_len=summary_len,
                )
        if not work_title_mapped:
            unmapped_tail_reds = [
                *entry_map.get((entry_id, 'details.target_title'), []),
                *entry_map.get((entry_id, 'details.work_title'), []),
            ]
            if unmapped_tail_reds and len(prefix_str) < summary_len:
                for item in unmapped_tail_reds:
                    projected.append(_project_redaction(item, len(prefix_str), summary_len))
        return projected
    return None


def _project_collapsed_line_redactions(
    raw_text: str,
    redactions: Sequence[ActiveRedaction],
    *,
    summary_offset: int,
    summary_len: int,
) -> list[ActiveRedaction]:
    """Project redactions from the first non-empty line through whitespace-collapsing into summary coordinates."""
    if not redactions:
        return []
    normalized = normalize_redactable_text(raw_text)
    pos = 0
    line_start = 0
    line_end = 0
    found = False
    for body in normalized.split('\n'):
        if body.strip():
            line_start = pos
            line_end = pos + len(body)
            found = True
            break
        pos += len(body) + 1
    if not found:
        return []

    line_text = normalized[line_start:line_end]
    # Build exact [start, end) range in collapsed string `' '.join(line_text.split())` for each char index.
    collapsed_ranges: list[tuple[int, int]] = []
    collapsed_pos = 0
    seen_token = False
    pending_space = False
    for ch in line_text:
        if ch.isspace():
            if seen_token:
                pending_space = True
                collapsed_ranges.append((collapsed_pos, collapsed_pos + 1))
            else:
                collapsed_ranges.append((0, 0))
        else:
            if pending_space:
                collapsed_pos += 1
                pending_space = False
            collapsed_ranges.append((collapsed_pos, collapsed_pos + 1))
            collapsed_pos += 1
            seen_token = True
    collapsed_len = collapsed_pos
    # Trailing whitespace after the last token maps cleanly to (collapsed_len, collapsed_len).
    idx = len(line_text) - 1
    while idx >= 0 and line_text[idx].isspace():
        collapsed_ranges[idx] = (collapsed_len, collapsed_len)
        idx -= 1

    projected: list[ActiveRedaction] = []
    for item in redactions:
        if item.end <= line_start or item.start >= line_end:
            continue
        rs = max(item.start - line_start, 0)
        re_ = min(item.end - line_start, len(line_text))
        if rs >= re_:
            continue
        non_empty = [collapsed_ranges[i] for i in range(rs, re_) if collapsed_ranges[i][0] < collapsed_ranges[i][1]]
        if not non_empty:
            continue
        c_start = min(r[0] for r in non_empty)
        c_end = max(r[1] for r in non_empty)
        s_start = max(summary_offset + c_start, 0)
        s_end = min(summary_offset + c_end, summary_len)
        # If truncation clipped inside the redacted span, extend across the trailing ellipsis too.
        if summary_offset + c_end > summary_len and s_start < summary_len:
            s_end = summary_len
        if s_start < s_end:
            projected.append(_project_redaction(item, s_start, s_end))
    return projected


def _sanitize_assistant_turn_tool_calls_detail(
    tool_calls: list[Any],
    *,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    redacted_entry_ids: Mapping[str, list[str]] | None,
) -> tuple[list[Any], bool]:
    """Return a copy of ``details.tool_calls`` with redacted linked-entry fields suppressed."""
    sanitized: list[Any] = []
    any_pointer_redacted = False
    for raw_tc in tool_calls:
        if not isinstance(raw_tc, Mapping):
            sanitized.append(raw_tc)
            continue
        tc_eid = str(raw_tc.get('work_record_entry_id') or '')
        whole_red = bool(tc_eid and redacted_entry_ids is not None and tc_eid in redacted_entry_ids)
        linked_fields = [fld for (eid, fld) in entry_redactions if eid == tc_eid] if tc_eid else []
        if whole_red or linked_fields:
            notice, ptr_red = _redacted_tool_call_summary(
                raw_tc,
                entry_redactions=entry_redactions,
                redacted_entry_ids=redacted_entry_ids,
            )
            if ptr_red:
                any_pointer_redacted = True
            cloned = dict(raw_tc)
            if 'summary' in cloned:
                cloned['summary'] = notice
            if 'status_line' in cloned:
                cloned['status_line'] = notice
            sanitized.append(cloned)
        else:
            sanitized.append(raw_tc)
    return sanitized, any_pointer_redacted


def _sanitize_pointer_list_for_redaction(raw_ptrs: list[Any]) -> list[Any]:
    """Return a wording-free, metadata-redacted projection of persisted passage pointers."""
    return [
        {
            'handle': p.get('handle'),
            'scope': p.get('scope'),
            'match_kind': p.get('match_kind'),
            'pointer_only': p.get('pointer_only'),
            'metadata_redacted': True,
        }
        if isinstance(p, Mapping)
        else p
        for p in raw_ptrs
    ]


def _entry_detail_segments(
    entry: WorkRecordEntry,
    key: str,
    fallback_text: str,
    entry_map: dict[tuple[str, str], list[ActiveRedaction]],
    *,
    redacted_entry_ids: Mapping[str, list[str]] | None = None,
) -> list[RedactedSegment]:
    raw_val = entry.details.get(key)
    redactions = entry_map.get((entry.entry_id, f'details.{key}'), [])
    if isinstance(raw_val, str):
        segments, _ = apply_redactions_to_segments(raw_val, redactions)
        return segments
    if entry.entry_type in ('agent_search', 'agent_read', 'agent_citation', 'selection_suggested') and key == 'passage_pointers' and isinstance(raw_val, list):
        whole_red = bool(redacted_entry_ids is not None and entry.entry_id in redacted_entry_ids)
        sensitive_red = any(
            (entry.entry_id, fld) in entry_map for fld in _POINTER_SENSITIVE_DETAIL_FIELDS
        )
        if whole_red or sensitive_red:
            text = _format_detail_value(_sanitize_pointer_list_for_redaction(raw_val))
            return [RedactedSegment(kind='text', text=text)] if text else []
    if entry.entry_type == 'assistant_chat_assistant_turn' and isinstance(raw_val, list):
        if key == 'tool_calls':
            if (entry.entry_id, 'details.tool_calls') in entry_map:
                sanitized_tcs = [
                    {
                        **{k: v for k, v in raw_tc.items() if k not in ('summary', 'status_line')},
                        'summary': '[Redacted — library research tool details withheld]',
                    }
                    if isinstance(raw_tc, Mapping)
                    else raw_tc
                    for raw_tc in raw_val
                ]
                text = _format_detail_value(sanitized_tcs)
                return [RedactedSegment(kind='text', text=text)] if text else []
            sanitized_tcs, _ = _sanitize_assistant_turn_tool_calls_detail(
                raw_val,
                entry_redactions=entry_map,
                redacted_entry_ids=redacted_entry_ids,
            )
            text = _format_detail_value(sanitized_tcs)
            return [RedactedSegment(kind='text', text=text)] if text else []
        if key == 'passage_pointers':
            direct_ptr_red = (
                (entry.entry_id, 'details.passage_pointers') in entry_map
                or (entry.entry_id, 'details.tool_calls') in entry_map
            )
            ptr_red = direct_ptr_red
            raw_tcs = entry.details.get('tool_calls')
            if not ptr_red and isinstance(raw_tcs, list):
                _, ptr_red = _sanitize_assistant_turn_tool_calls_detail(
                    raw_tcs,
                    entry_redactions=entry_map,
                    redacted_entry_ids=redacted_entry_ids,
                )
            if ptr_red:
                text = _format_detail_value(_sanitize_pointer_list_for_redaction(raw_val))
                return [RedactedSegment(kind='text', text=text)] if text else []
    return [RedactedSegment(kind='text', text=fallback_text)] if fallback_text else []


def _entry_summary_segments(
    entry: WorkRecordEntry,
    entry_map: dict[tuple[str, str], list[ActiveRedaction]],
    detail_redacted_ids: frozenset[str] | None = None,
) -> list[RedactedSegment]:
    """Apply direct ``summary`` redactions together with projected redactions from auto-derived details."""
    summary_text = normalize_redactable_text(entry.summary)
    if not summary_text:
        return []
    combined: list[ActiveRedaction] = list(entry_map.get((entry.entry_id, 'summary'), []))
    summary_len = len(summary_text)
    has_detail_redaction = (
        entry.entry_id in detail_redacted_ids
        if detail_redacted_ids is not None
        else any(eid == entry.entry_id and fld.startswith('details.') for eid, fld in entry_map)
    )

    if entry.entry_type == 'manual_ai_entry' and (
        (entry.entry_id, 'details.description') in entry_map
        or (entry.entry_id, 'details.tool') in entry_map
        or (entry.entry_id, 'details.event_date') in entry_map
    ):
        raw_tool = normalize_redactable_text(str(entry.details.get('tool') or ''))
        raw_date = normalize_redactable_text(str(entry.details.get('event_date') or ''))
        raw_desc = str(entry.details.get('description') or '')
        first_line = ' '.join(
            next((line for line in normalize_redactable_text(raw_desc).split('\n') if line.strip()), '').split()
        )
        expected = f'{raw_tool} ({raw_date}): {first_line}'
        if len(expected) > MAX_SUMMARY:
            expected = expected[: MAX_SUMMARY - 1].rstrip() + '…'
        if summary_text == expected:
            combined.extend(
                _project_linear_redactions(
                    entry_map.get((entry.entry_id, 'details.tool'), []),
                    offset=0,
                    field_len=len(raw_tool),
                    summary_len=summary_len,
                )
            )
            date_offset = len(raw_tool) + 2
            combined.extend(
                _project_linear_redactions(
                    entry_map.get((entry.entry_id, 'details.event_date'), []),
                    offset=date_offset,
                    field_len=len(raw_date),
                    summary_len=summary_len,
                )
            )
            desc_offset = date_offset + len(raw_date) + 3
            combined.extend(
                _project_collapsed_line_redactions(
                    raw_desc,
                    entry_map.get((entry.entry_id, 'details.description'), []),
                    summary_offset=desc_offset,
                    summary_len=summary_len,
                )
            )

    if entry.entry_type in ('conversation_linked', 'conversation_unlinked') and (
        (entry.entry_id, 'details.title') in entry_map
        or (entry.entry_id, 'details.conversation_id') in entry_map
    ):
        fmt_label = conversation_format_label(str(entry.details.get('format') or ''))
        raw_title = normalize_redactable_text(str(entry.details.get('title') or ''))
        raw_cid = normalize_redactable_text(str(entry.details.get('conversation_id') or ''))
        if entry.entry_type == 'conversation_linked':
            prefix = f'Linked {fmt_label}: '
            expected = f'{prefix}{raw_title} ({raw_cid})'
        else:
            prefix = f'Unlinked {fmt_label}: '
            expected = f'{prefix}{raw_title} ({raw_cid}). Archived transcript copy remains intact.'
        if len(expected) > MAX_SUMMARY:
            expected = expected[: MAX_SUMMARY - 1].rstrip() + '…'
        if summary_text == expected:
            title_offset = len(prefix)
            combined.extend(
                _project_linear_redactions(
                    entry_map.get((entry.entry_id, 'details.title'), []),
                    offset=title_offset,
                    field_len=len(raw_title),
                    summary_len=summary_len,
                )
            )
            cid_offset = title_offset + len(raw_title) + 2
            combined.extend(
                _project_linear_redactions(
                    entry_map.get((entry.entry_id, 'details.conversation_id'), []),
                    offset=cid_offset,
                    field_len=len(raw_cid),
                    summary_len=summary_len,
                )
            )

    if has_detail_redaction and entry.entry_type == 'draft_snapshot':
        details = entry.details
        raw_fmt = normalize_redactable_text(str(details.get('draft_format') or ''))
        raw_fn = normalize_redactable_text(str(details.get('filename') or ''))
        raw_size = details.get('byte_size')
        size_str = f'{raw_size:,}' if is_strict_int(raw_size) else ''
        if raw_fmt and raw_fn and size_str:
            matched_snap = _project_template_parts(
                summary_text,
                [
                    (None, 'Saved .'),
                    ('draft_format', raw_fmt),
                    (None, ' draft snapshot “'),
                    ('filename', raw_fn),
                    (None, f'” ({size_str} bytes) in Check & Proofread Studio.'),
                ],
                entry.entry_id,
                entry_map,
            )
            if matched_snap:
                combined.extend(matched_snap)

    if has_detail_redaction and entry.entry_type in (
        'work_note',
        'work_note_confirmed',
        'work_note_edited',
        'work_note_dismissed',
        'evidence_attached',
        'evidence_unlinked',
    ):
        details = entry.details
        matched_hybrid: list[ActiveRedaction] | None = None
        if entry.entry_type in ('work_note', 'work_note_confirmed', 'work_note_edited'):
            raw_date = normalize_redactable_text(str(details.get('note_date') or ''))
            raw_cat = normalize_redactable_text(str(details.get('note_category') or ''))
            raw_source = normalize_redactable_text(str(details.get('source') or ''))
            raw_text = str(details.get('text') or '')
            first_line = ' '.join(
                next((line for line in normalize_redactable_text(raw_text).split('\n') if line.strip()), '').split()
            )
            if entry.entry_type == 'work_note':
                cat_lead = '[pending ' if entry.actor.kind == 'agent' else '['
                prefix = f'{cat_lead}{raw_cat}] '
                source_part = f' ({raw_source})' if raw_source else ''
            elif entry.entry_type == 'work_note_confirmed':
                cat_lead = 'Confirmed Work note ['
                prefix = f'{cat_lead}{raw_cat}] '
                source_part = ''
            else:
                cat_lead = 'Revised Work note ['
                prefix = f'{cat_lead}{raw_cat}] '
                source_part = f' ({raw_source})' if raw_source else ''
            expected = _clip_summary_expected(f'{prefix}{raw_date}{source_part}: {first_line}')
            if summary_text == expected:
                matched_hybrid = []
                matched_hybrid.extend(
                    _project_linear_redactions(
                        entry_map.get((entry.entry_id, 'details.note_category'), []),
                        offset=len(cat_lead),
                        field_len=len(raw_cat),
                        summary_len=summary_len,
                    )
                )
                date_offset = len(prefix)
                matched_hybrid.extend(
                    _project_linear_redactions(
                        entry_map.get((entry.entry_id, 'details.note_date'), []),
                        offset=date_offset,
                        field_len=len(raw_date),
                        summary_len=summary_len,
                    )
                )
                if source_part:
                    source_offset = date_offset + len(raw_date) + 2
                    matched_hybrid.extend(
                        _project_linear_redactions(
                            entry_map.get((entry.entry_id, 'details.source'), []),
                            offset=source_offset,
                            field_len=len(raw_source),
                            summary_len=summary_len,
                        )
                    )
                text_offset = date_offset + len(raw_date) + len(source_part) + 2
                matched_hybrid.extend(
                    _project_collapsed_line_redactions(
                        raw_text,
                        entry_map.get((entry.entry_id, 'details.text'), []),
                        summary_offset=text_offset,
                        summary_len=summary_len,
                    )
                )
        elif entry.entry_type == 'work_note_dismissed':
            raw_nid = normalize_redactable_text(str(details.get('note_id') or ''))
            raw_reason = normalize_redactable_text(str(details.get('reason') or ''))
            collapsed_reason = ' '.join(raw_reason.split()) if raw_reason else ''
            prefix = 'Dismissed pending agent Work note ('
            if collapsed_reason:
                expected = _clip_summary_expected(f'{prefix}{raw_nid}). Reason: {collapsed_reason}')
                if summary_text == expected:
                    matched_hybrid = _project_parts_into_prefix(
                        [(None, prefix), ('note_id', raw_nid), (None, '). Reason: ')],
                        entry_id=entry.entry_id,
                        entry_map=entry_map,
                        summary_len=summary_len,
                    )
                    reason_offset = len(prefix) + len(raw_nid) + len('). Reason: ')
                    reason_reds = entry_map.get((entry.entry_id, 'details.reason'), [])
                    if reason_reds:
                        if raw_reason == collapsed_reason:
                            matched_hybrid.extend(
                                _project_linear_redactions(
                                    reason_reds,
                                    offset=reason_offset,
                                    field_len=len(raw_reason),
                                    summary_len=summary_len,
                                )
                            )
                        elif reason_offset < summary_len:
                            for item in reason_reds:
                                matched_hybrid.append(_project_redaction(item, reason_offset, summary_len))
            else:
                matched_hybrid = _project_template_parts(
                    summary_text,
                    [(None, prefix), ('note_id', raw_nid), (None, ').')],
                    entry.entry_id,
                    entry_map,
                )
        elif entry.entry_type == 'evidence_attached':
            kind_label = 'External chat' if details.get('kind') == 'external_chat' else 'Process evidence'
            raw_src_label = normalize_redactable_text(str(details.get('source_label') or ''))
            raw_fn = normalize_redactable_text(str(details.get('raw_filename') or ''))
            raw_date = normalize_redactable_text(str(details.get('event_date') or ''))
            matched_hybrid = _project_template_parts(
                summary_text,
                [
                    (None, f'Attached {kind_label}: '),
                    ('source_label', raw_src_label),
                    (None, ' — '),
                    ('raw_filename', raw_fn),
                    (None, ' ('),
                    ('event_date', raw_date),
                    (None, ')'),
                ],
                entry.entry_id,
                entry_map,
            )
        elif entry.entry_type == 'evidence_unlinked':
            raw_src_label = normalize_redactable_text(str(details.get('source_label') or ''))
            raw_fn = normalize_redactable_text(str(details.get('raw_filename') or ''))
            raw_aid = normalize_redactable_text(str(details.get('attachment_id') or ''))
            matched_hybrid = _project_template_parts(
                summary_text,
                [
                    (None, 'Unlinked evidence attachment: '),
                    ('source_label', raw_src_label),
                    (None, ' — '),
                    ('raw_filename', raw_fn),
                    (None, ' ('),
                    ('attachment_id', raw_aid),
                    (None, ')'),
                ],
                entry.entry_id,
                entry_map,
            )

        if matched_hybrid:
            combined.extend(matched_hybrid)
        elif matched_hybrid is None and summary_len >= MAX_SUMMARY - 1 and summary_text.endswith('…'):
            for key in _SUMMARY_DETAIL_KEYS:
                for item in entry_map.get((entry.entry_id, f'details.{key}'), []):
                    combined.append(_project_redaction(item, 0, summary_len))

    # Library-generated Reading Room, CLI, agent, and policy-override activity summaries
    # (template-anchored to avoid false-positive boilerplate hits).
    if has_detail_redaction and entry.entry_type in (
        'reading_marked',
        'quotation_verified',
        'quotation_check_acknowledged',
        'quotation_check_acknowledgment_revoked',
        'agent_quotation',
        'selection_created',
        'selection_suggested',
        'selection_suggestion_dismissed',
        'agent_selection',
        'citation_verified',
        'agent_citation',
        'author_note',
        'author_action',
        'agent_search',
        'agent_read',
        'agent_action',
        'agent_policy_refusal',
        'policy_override_recorded',
        'policy_override_revoked',
        'assistant_chat_linked',
        'assistant_chat_user_turn',
        'assistant_chat_assistant_turn',
    ):
        details = entry.details
        matched_proj: list[ActiveRedaction] | None = _project_cli_activity_summary(
            summary_text,
            entry,
            entry_map,
        )
        is_cli_or_override = (
            entry.entry_type in (
                'author_action',
                'agent_search',
                'agent_read',
                'agent_policy_refusal',
                'policy_override_recorded',
                'policy_override_revoked',
                'assistant_chat_linked',
                'assistant_chat_user_turn',
                'assistant_chat_assistant_turn',
            )
            or (isinstance(details.get('cli_command'), str) and bool(details.get('cli_command')))
        )
        if matched_proj is None and not is_cli_or_override:
            work_title = normalize_redactable_text(str(details.get('work_title') or ''))
            unit_title = normalize_redactable_text(str(details.get('unit_title') or ''))
            section_title = normalize_redactable_text(str(details.get('section_title') or ''))
            target_title_detail = normalize_redactable_text(str(details.get('target_title') or ''))
            scope = normalize_redactable_text(str(details.get('scope') or ''))
            loc_parts = _locator_suffix_parts(details)
            section_parts: list[tuple[str | None, str]] = (
                [(None, ' — '), ('section_title', section_title)] if section_title else []
            )
            if entry.entry_type == 'reading_marked':
                if scope == 'unit':
                    matched_proj = _project_template_parts(
                        summary_text,
                        [
                            (None, 'Marked reading unit as read: “'),
                            ('unit_title', unit_title),
                            (None, '” in '),
                            ('work_title', work_title),
                            *loc_parts,
                            (None, '.'),
                        ],
                        entry.entry_id,
                        entry_map,
                    )
                elif scope == 'passage':
                    matched_proj = _project_template_parts(
                        summary_text,
                        [
                            (None, 'Marked passage as read: '),
                            ('work_title', work_title),
                            *section_parts,
                            *loc_parts,
                            (None, '.'),
                        ],
                        entry.entry_id,
                        entry_map,
                    )
            elif entry.entry_type == 'quotation_check_acknowledged':
                draft_label = normalize_redactable_text(str(details.get('draft_label') or ''))
                issue_status = str(details.get('issue_status') or '')
                status_labels = {
                    'not_in_library': 'Not in library',
                    'embedded_quotation': 'Embedded quotation (“quoted in”)',
                    'locator_mismatch': 'Locator mismatch',
                    'wording_drift': 'Wording drift',
                    'verified': 'Verified',
                }
                status_label = status_labels.get(issue_status, issue_status)
                parts: list[tuple[str | None, str]] = [
                    (None, f'Acknowledged quotation-check discrepancy ({status_label})'),
                ]
                if draft_label:
                    parts.extend([(None, ' at '), ('draft_label', draft_label)])
                parts.append((None, ' without verifying.'))
                matched_proj = _project_template_parts(
                    summary_text,
                    parts,
                    entry.entry_id,
                    entry_map,
                )
            elif entry.entry_type == 'quotation_check_acknowledgment_revoked':
                ack_id = normalize_redactable_text(str(details.get('acknowledgment_id') or ''))
                matched_proj = _project_template_parts(
                    summary_text,
                    [
                        (None, 'Reopened quotation-check discrepancy ('),
                        ('acknowledgment_id', ack_id),
                        (None, ').'),
                    ],
                    entry.entry_id,
                    entry_map,
                )
            elif entry.entry_type in ('quotation_verified', 'agent_quotation'):
                if scope == 'selection':
                    first_key = 'unit_title' if unit_title else 'work_title'
                    first_val = unit_title or work_title
                    matched_proj = _project_template_parts(
                        summary_text,
                        [
                            (None, 'Verified quotation and citation for selection in “'),
                            (first_key, first_val),
                            (None, '” ('),
                            ('work_title', work_title),
                            (None, ')'),
                            *loc_parts,
                            (None, '.'),
                        ],
                        entry.entry_id,
                        entry_map,
                    )
                elif scope == 'unit':
                    matched_proj = _project_template_parts(
                        summary_text,
                        [
                            (None, 'Verified citation for reading unit “'),
                            ('unit_title', unit_title),
                            (None, '” in '),
                            ('work_title', work_title),
                            *loc_parts,
                            (None, '.'),
                        ],
                        entry.entry_id,
                        entry_map,
                    )
                elif scope == 'passage':
                    matched_proj = _project_template_parts(
                        summary_text,
                        [
                            (None, 'Verified quotation and citation for passage in '),
                            ('work_title', work_title),
                            *section_parts,
                            *loc_parts,
                            (None, '.'),
                        ],
                        entry.entry_id,
                        entry_map,
                    )
            elif entry.entry_type in ('selection_created', 'agent_selection'):
                prov_label = normalize_redactable_text(str(details.get('provenance') or ''))
                prov_parts: list[tuple[str | None, str]] = (
                    [(None, ' — '), ('provenance', prov_label)] if prov_label else []
                )
                matched_proj = _project_template_parts(
                    summary_text,
                    [
                        (None, 'Created exact source selection in “'),
                        ('unit_title', unit_title),
                        (None, '” ('),
                        ('work_title', work_title),
                        (None, ')'),
                        *loc_parts,
                        *prov_parts,
                        (None, '.'),
                    ],
                    entry.entry_id,
                    entry_map,
                )
            elif entry.entry_type == 'selection_suggestion_dismissed':
                matched_proj = _project_template_parts(
                    summary_text,
                    [
                        (None, 'Dismissed assistant selection suggestion for “'),
                        ('unit_title', unit_title),
                        (None, '” ('),
                        ('work_title', work_title),
                        (None, ')'),
                        *loc_parts,
                        (None, '.'),
                    ],
                    entry.entry_id,
                    entry_map,
                )
            else:
                # Usage notes (`author_note` / `agent_action`)
                usage_kind = normalize_redactable_text(str(details.get('usage_kind') or ''))
                if usage_kind:
                    scope_label = {
                        'selection': 'selection',
                        'unit': 'reading unit',
                        'passage': 'passage',
                        'section': 'section',
                    }.get(scope, 'source')
                    target_parts: list[tuple[str | None, str]] = (
                        [
                            (None, '“'),
                            ('unit_title', unit_title),
                            (None, '” ('),
                            ('work_title', work_title),
                            (None, ')'),
                        ]
                        if unit_title and unit_title != work_title
                        else [(None, '“'), ('work_title', work_title), (None, '”')]
                    )
                    matched_proj = _project_template_parts(
                        summary_text,
                        [
                            (None, f'Recorded {scope_label} research note ('),
                            ('usage_kind', usage_kind),
                            (None, ') for '),
                            *target_parts,
                            (None, '.'),
                        ],
                        entry.entry_id,
                        entry_map,
                    )

                # Annotation and guided-review apply templates
                if matched_proj is None and details.get('target_scope'):
                    target_scope = normalize_redactable_text(str(details.get('target_scope') or ''))
                    confirmed_title = normalize_redactable_text(str(details.get('confirmed_title') or ''))
                    updated_title = normalize_redactable_text(str(details.get('updated_title') or ''))
                    title_key = 'confirmed_title' if confirmed_title else ('updated_title' if updated_title else None)
                    submitted_title = confirmed_title or updated_title
                    ann_field = normalize_redactable_text(str(details.get('field') or ''))
                    ann_status = normalize_redactable_text(str(details.get('status') or ''))
                    candidate_prefixes: list[list[tuple[str | None, str]]] = []
                    if ann_field:
                        title_as_parts: list[tuple[str | None, str]] = (
                            [(None, ' as “'), (title_key, submitted_title), (None, '”')] if title_key else []
                        )
                        if ann_field == 'notes':
                            candidate_prefixes.append([(None, 'Saved note on ')])
                        candidate_prefixes.append([
                            (None, 'Verified '),
                            ('field', ann_field),
                            (None, ' citation details'),
                            *title_as_parts,
                            (None, ' for '),
                        ])
                        candidate_prefixes.append([
                            (None, 'Verified '),
                            ('field', ann_field),
                            (None, ' citation details for '),
                        ])
                        if ann_status:
                            candidate_prefixes.append([
                                (None, 'Recorded '),
                                ('field', ann_field),
                                (None, ' annotation ('),
                                ('status', ann_status),
                                (None, ')'),
                                *title_as_parts,
                                (None, ' for '),
                            ])
                            candidate_prefixes.append([
                                (None, 'Recorded '),
                                ('field', ann_field),
                                (None, ' annotation ('),
                                ('status', ann_status),
                                (None, ') for '),
                            ])
                    if isinstance(details.get('fields'), list):
                        raw_vf = details.get('verified_fields')
                        raw_pf = details.get('provisional_fields')
                        all_fields = [str(f) for f in details['fields'] if isinstance(f, str)]
                        verified_fields = (
                            [str(f) for f in raw_vf if isinstance(f, str)]
                            if isinstance(raw_vf, list)
                            else []
                        )
                        provisional_fields = (
                            [str(f) for f in raw_pf if isinstance(f, str)]
                            if isinstance(raw_pf, list)
                            else []
                        )
                        title_paren_parts: list[tuple[str | None, str]] = (
                            [(None, ' (title “'), (title_key, submitted_title), (None, '”)')]
                            if title_key
                            else []
                        )
                        field_list_all = ', '.join(all_fields) or 'metadata'
                        if ann_status:
                            candidate_prefixes.append([
                                (None, f'Recorded {field_list_all} ('),
                                ('status', ann_status),
                                (None, ')'),
                                *title_paren_parts,
                                (None, ' for '),
                            ])
                            candidate_prefixes.append([
                                (None, f'Recorded {field_list_all} ('),
                                ('status', ann_status),
                                (None, ') for '),
                            ])
                        if verified_fields and provisional_fields:
                            ver_str = ', '.join(verified_fields)
                            prov_str = ', '.join(provisional_fields)
                            candidate_prefixes.append([
                                (None, f'Verified {ver_str} and saved provisional {prov_str}'),
                                *title_paren_parts,
                                (None, ' for '),
                            ])
                            candidate_prefixes.append([
                                (None, f'Verified {ver_str} and saved provisional {prov_str} for '),
                            ])
                        verb = 'Verified' if verified_fields else 'Saved'
                        field_list_v = ', '.join(verified_fields or all_fields) or 'metadata'
                        candidate_prefixes.append([
                            (None, f'{verb} {field_list_v}'),
                            *title_paren_parts,
                            (None, ' for '),
                        ])
                        candidate_prefixes.append([(None, f'{verb} {field_list_v} for ')])

                    for prefix_parts in candidate_prefixes:
                        matched_proj = _project_for_target_template(
                            summary_text,
                            prefix_parts,
                            target_scope=target_scope,
                            work_title=work_title,
                            target_title_detail=target_title_detail,
                            entry_id=entry.entry_id,
                            entry_map=entry_map,
                        )
                        if matched_proj is not None:
                            break
        clip_min_len = (
            799
            if entry.entry_type in ('policy_override_recorded', 'policy_override_revoked')
            else (
                899
                if (isinstance(details.get('cli_command'), str) and bool(details.get('cli_command')))
                else MAX_SUMMARY - 1
            )
        )
        if matched_proj:
            combined.extend(matched_proj)
        elif matched_proj is None and summary_len >= clip_min_len and summary_text.endswith('…'):
            # Fail closed on clipped summaries when a summary-contributing detail redaction
            # cannot be mapped safely to exact offsets.
            fallback_reds: list[ActiveRedaction] = []
            for key in _SUMMARY_DETAIL_KEYS:
                fallback_reds.extend(entry_map.get((entry.entry_id, f'details.{key}'), []))
            for item in fallback_reds:
                combined.append(_project_redaction(item, 0, summary_len))

    segments, _ = apply_redactions_to_segments(summary_text, combined)
    return segments


def _export_scope_label(scope: str) -> str:
    if scope == GLOBAL_EXPORT_SCOPE:
        return 'All exports (global redactions)'
    return f'{scope} (global + scope-specific redactions)'


def _redaction_target_summary(item: ActiveRedaction) -> str:
    if item.target_kind == 'entry':
        seq_part = f'Entry #{item.target_seq} ({item.entry_id})' if item.target_seq else f'Entry {item.entry_id}'
        return f'{seq_part}, field {item.field}, characters {item.start}–{item.end}'
    if item.target_kind == 'attachment':
        return f'Evidence attachment {item.attachment_id}, field {item.field}, characters {item.start}–{item.end}'
    return (
        f'Conversation {item.conversation_id}, turn {item.turn_index}, '
        f'field {item.field}, characters {item.start}–{item.end}'
    )


def _md_inline(value: str) -> str:
    cleaned = ' '.join(value.replace('\r\n', '\n').replace('\r', '\n').split())
    escaped = cleaned.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    return (
        escaped.replace('\\', '\\\\')
        .replace('!', '\\!')
        .replace('[', '\\[')
        .replace(']', '\\]')
        .replace('`', '\\`')
    )


def _md_blockquote(value: str) -> str:
    escaped = (
        value.replace('\r\n', '\n')
        .replace('\r', '\n')
        .replace('&', '&amp;')
        .replace('<', '&lt;')
        .replace('>', '&gt;')
    )
    lines = escaped.split('\n')
    return '\n'.join(f'> {line}' if line else '>' for line in lines)


def _md_code_span(value: str) -> str:
    cleaned = ' '.join(value.replace('\r\n', '\n').replace('\r', '\n').split())
    ticks = '`'
    while ticks in cleaned:
        ticks += '`'
    pad = ' ' if cleaned.startswith('`') or cleaned.endswith('`') else ''
    return f'{ticks}{pad}{cleaned}{pad}{ticks}'


def _md_literal_code_span(value: str) -> str:
    """Format a single-line string as a CommonMark code span preserving leading, trailing, and internal whitespace."""
    longest_run = max((len(match.group(0)) for match in re.finditer(r'`+', value)), default=0)
    ticks = '`' * (longest_run + 1)
    needs_pad = (
        value.startswith('`')
        or value.endswith('`')
        or (len(value) >= 2 and value.startswith(' ') and value.endswith(' ') and bool(value.strip(' ')))
    )
    pad = ' ' if needs_pad else ''
    return f'{ticks}{pad}{value}{pad}{ticks}'


def _append_md_source_path(
    out: list[str],
    label: str,
    value: str,
    *,
    fallback: str = 'Not recorded',
) -> None:
    """Append a Markdown metadata line preserving exact leading, trailing, and internal whitespace."""
    safe_label = _md_inline(label)
    if not value or not value.strip():
        out.append(f'- **{safe_label}:** {fallback}')
    elif '\n' in value or '\r' in value:
        out.extend([f'- **{safe_label}:**', '', _md_verbatim_block(value)])
    else:
        out.append(f'- **{safe_label}:** {_md_literal_code_span(value)}')


def _append_md_entry_details(
    out: list[str],
    entry: WorkRecordEntry,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    *,
    is_conv_entry: bool = False,
    escape_multiline: bool = False,
    redacted_entry_ids: Mapping[str, list[str]] | None = None,
) -> None:
    """Render redacted, Markdown-escaped entry detail key/value bullets."""
    for key, label, val in _detail_pairs(entry):
        safe_label = _md_inline(label)
        rendered_val = _segments_to_text(
            _entry_detail_segments(
                entry,
                key,
                val,
                entry_redactions,
                redacted_entry_ids=redacted_entry_ids,
            )
        )
        if key == 'source_path' and is_conv_entry:
            _append_md_source_path(out, label, rendered_val)
        elif '\n' in rendered_val:
            if is_conv_entry:
                block = _md_verbatim_block(rendered_val)
            elif escape_multiline:
                block = _md_escaped_blockquote(rendered_val)
            else:
                block = _md_blockquote(rendered_val)
            out.extend([f'- **{safe_label}:**', '', block])
        else:
            out.append(f'- **{safe_label}:** {_md_inline(rendered_val)}')


def _md_verbatim_block(value: str, *, info: str = 'text') -> str:
    """Render untrusted transcript content verbatim inside a CommonMark fenced code block.

    Uses a backtick fence strictly longer than the longest contiguous run of
    backticks in ``value`` so embedded code fences, raw HTML, headings, and
    Markdown punctuation stay literal and cannot break out of the block.
    """
    normalized = value.replace('\r\n', '\n').replace('\r', '\n')
    longest_run = max((len(match.group(0)) for match in re.finditer(r'`+', normalized)), default=0)
    fence = '`' * max(3, longest_run + 1)
    if normalized.endswith('\n'):
        return f'{fence}{info}\n{normalized}{fence}'
    return f'{fence}{info}\n{normalized}\n{fence}'


def _md_escaped_blockquote(value: str) -> str:
    """Render untrusted multiline text inside a Markdown blockquote with HTML and Markdown escaping."""
    escaped = (
        value.replace('\r\n', '\n')
        .replace('\r', '\n')
        .replace('&', '&amp;')
        .replace('<', '&lt;')
        .replace('>', '&gt;')
        .replace('\\', '\\\\')
        .replace('!', '\\!')
        .replace('[', '\\[')
        .replace(']', '\\]')
        .replace('`', '\\`')
        .replace('*', '\\*')
        .replace('_', '\\_')
        .replace('#', '\\#')
        .replace('~', '\\~')
    )
    lines = escaped.split('\n')
    return '\n'.join(f'> {line}' if line else '>' for line in lines)


def _matching_note_entry_ids(
    note: dict[str, Any],
    field: str,
    raw_value: str,
) -> list[str]:
    """Return entry IDs whose recorded field snapshot matches the currently rendered note value."""
    normalized_target = normalize_redactable_text(raw_value)
    revisions = note.get('revisions')
    if isinstance(revisions, list) and revisions:
        matched: list[str] = []
        for rev in revisions:
            if not isinstance(rev, dict):
                continue
            eid = str(rev.get('entry_id') or '').strip()
            if not eid or eid in matched:
                continue
            if field in rev and normalize_redactable_text(str(rev.get(field) or '')) == normalized_target:
                matched.append(eid)
        if matched:
            return matched
    fallback: list[str] = []
    for key in ('content_entry_id', 'latest_entry_id', 'created_entry_id'):
        eid = str(note.get(key) or '').strip()
        if eid and eid not in fallback:
            fallback.append(eid)
            break
    return fallback


def _note_field_redactions(
    note: dict[str, Any],
    field: str,
    raw_value: str,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
) -> list[ActiveRedaction]:
    combined: list[ActiveRedaction] = []
    for eid in _matching_note_entry_ids(note, field, raw_value):
        combined.extend(entry_redactions.get((eid, f'details.{field}'), []))
    return combined


def _apply_note_field_redactions(
    note: dict[str, Any],
    field: str,
    raw_value: str,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
) -> str:
    """Apply active entry redactions matching the rendered Work note revision."""
    combined = _note_field_redactions(note, field, raw_value, entry_redactions)
    if not combined:
        return raw_value
    rendered, _ = apply_redactions_to_text(raw_value, combined)
    return rendered


def _note_category_segments(
    note: dict[str, Any],
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
) -> list[RedactedSegment]:
    """Render a Work note's category label while honoring active ``details.note_category`` redactions."""
    raw_cat = str(note.get('note_category') or '')
    cat_label = WORK_NOTE_CATEGORY_LABELS.get(raw_cat, raw_cat)
    redactions = _note_field_redactions(note, 'note_category', raw_cat, entry_redactions)
    if not redactions:
        return [RedactedSegment(kind='text', text=cat_label)] if cat_label else []
    target = cat_label if len(cat_label) == len(raw_cat) else raw_cat
    segments, _ = apply_redactions_to_segments(target, redactions)
    return segments


def _author_work_entries(
    entries: Sequence[WorkRecordEntry],
    notes_state: dict[str, Any],
) -> list[WorkRecordEntry]:
    """Return author_work timeline entries not represented by derived Work note or Evidence cards."""
    represented_note_entry_ids = {
        str(rev.get('entry_id') or '').strip()
        for item in notes_state['notes']
        for rev in (item.get('revisions') or ())
        if isinstance(rev, dict) and str(rev.get('entry_id') or '').strip()
    }
    att_state = derive_evidence_attachments(entries)
    represented_attachment_entry_ids = {
        str(item.get('entry_id') or '').strip()
        for item in att_state['history']
        if isinstance(item, dict) and item.get('action') == 'attached' and str(item.get('entry_id') or '').strip()
    }
    return [
        e
        for e in entries
        if e.category == 'author_work'
        and e.entry_id not in represented_note_entry_ids
        and e.entry_id not in represented_attachment_entry_ids
    ]


def _attachment_detail_text(
    att: LinkedAttachmentExport,
    field: str,
    raw_value: str,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
) -> str:
    if not att.attached_entry_id or not raw_value:
        return raw_value
    rendered, _ = apply_redactions_to_text(
        raw_value,
        entry_redactions.get((att.attached_entry_id, f'details.{field}'), []),
    )
    return rendered


def _render_markdown_attachment(
    out: list[str],
    att: LinkedAttachmentExport,
    *,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    att_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    withhold_content: bool,
) -> None:
    kind_label = ATTACHMENT_KIND_LABELS.get(att.kind, att.kind)
    if withhold_content:
        out.extend([
            f'#### Evidence attachment ({_md_inline(kind_label)}, {_md_inline(att.extension or "file")})',
            '',
            f'- **Recorded (UTC):** {_md_inline(att.attached_at or "Not recorded")}',
            f'- **Content:** {_TAMPERED_ATTACHMENT_WITHHELD_NOTICE}',
            '',
        ])
        if att.integrity_error:
            out.extend([
                f'> **Attachment integrity warning:** {_TAMPERED_ATTACHMENT_WITHHELD_NOTICE}',
                '',
            ])
        return

    src_label = _attachment_detail_text(att, 'source_label', att.source_label, entry_redactions)
    raw_fn = _attachment_detail_text(att, 'raw_filename', att.raw_filename, entry_redactions)
    event_date_text = _attachment_detail_text(att, 'event_date', att.event_date, entry_redactions)
    archived_at_text = (
        _attachment_detail_text(att, 'archived_at', att.archived_at, entry_redactions)
        if att.archived_at
        else 'Not recorded'
    )
    sha = _attachment_detail_text(att, 'content_sha256', att.content_sha256, entry_redactions)
    note_text = _attachment_detail_text(att, 'note', att.attach_note, entry_redactions)
    out.extend([
        f'#### Evidence attachment: {_md_inline(src_label)} — {_md_inline(raw_fn)} ({_md_inline(event_date_text)})',
        '',
        f'- **Attachment ID:** {_md_code_span(att.attachment_id)}',
        f'- **Kind:** {_md_inline(kind_label)}',
        f'- **Source label:** {_md_inline(src_label)}',
        f'- **Date:** {_md_inline(event_date_text)}',
        f'- **Filename:** {_md_inline(raw_fn)} ({_md_code_span(att.extension)})',
        f'- **Byte size:** {att.byte_size:,} bytes',
        f'- **Content SHA-256:** {_md_code_span(sha)}',
        f'- **Archived (UTC):** {_md_inline(archived_at_text)}',
        f'- **Attached in entry:** #{att.attached_seq} ({_md_inline(att.attached_at)}, {_md_inline(att.attached_by)})',
    ])
    if note_text:
        out.append(f'- **Note:** {_md_inline(note_text)}')
    if att.integrity_error:
        out.extend([
            '',
            f'> **Attachment integrity warning:** {_md_inline(att.integrity_error)}',
            '',
        ])
        return
    if att.extension in INLINE_TEXT_ATTACHMENT_EXTENSIONS and att.inline_text is not None:
        segments, _ = apply_redactions_to_segments(
            att.inline_text,
            att_redactions.get((att.attachment_id, 'content'), []),
        )
        out.append('- **Archived text content (escaped inline):**')
        if att.has_escaped_surrogates:
            out.append('- **Encoding note:** Non-UTF-8 bytes or control characters were escaped for UTF-8 export (original bytes preserved in archive).')
        out.append('')
        out.append(_md_escaped_blockquote(_segments_to_text(segments)))
    else:
        out.append(
            f'- **Archived artifact:** Referenced by SHA-256 digest {_md_code_span(sha)} '
            '(binary/structured attachment is preserved byte-identically in private archive without inline rendering).'
        )
    out.append('')


def _assistant_chat_provider_label(provider: str) -> str:
    cleaned = (provider or '').strip().lower()
    if cleaned == 'openai':
        return 'OpenAI'
    if cleaned == 'claude':
        return 'Anthropic Claude'
    if cleaned == 'gemini':
        return 'Google Gemini'
    return provider or 'Unknown'


def _assistant_chat_turn_status_segments(
    turn: dict[str, Any],
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
) -> list[RedactedSegment]:
    """Build status segments with ``details.status_reason`` redactions applied to the raw reason BEFORE prefixing."""
    eid = str(turn.get('entry_id') or '')
    role = str(turn.get('role') or '')
    status = str(turn.get('status') or '')
    reply_received = bool(turn.get('reply_received', True))
    raw_reason = str(turn.get('status_reason') or '')

    if role == 'user':
        text = (
            'Sent — no reply recorded (request interrupted before completion).'
            if not turn.get('has_assistant_reply', True)
            else 'Sent'
        )
        return [RedactedSegment(kind='text', text=text)]
    if status == 'completed':
        return [RedactedSegment(kind='text', text='Completed')]

    if status == 'stopped':
        prefix = 'Stopped early (partial reply)' if reply_received else 'Stopped before a reply arrived (no reply)'
    elif status == 'failed':
        prefix = 'Request failed (partial reply)' if reply_received else 'Request failed (sent, no reply)'
    elif status == 'interrupted':
        prefix = 'Request interrupted (partial reply)' if reply_received else 'Request interrupted (sent, no reply)'
    else:
        prefix = status or 'Recorded'

    if not raw_reason.strip():
        return [RedactedSegment(kind='text', text=prefix)]
    reason_segs, _ = apply_redactions_to_segments(
        raw_reason,
        entry_redactions.get((eid, 'details.status_reason'), []),
    )
    return [RedactedSegment(kind='text', text=f'{prefix}: '), *reason_segs]


def _assistant_chat_level_label(level: str) -> str:
    raw = str(level or '').strip().lower()
    if raw == 'everyday':
        return 'Everyday'
    if raw == 'careful':
        return 'Careful'
    if raw == 'custom':
        return 'Custom model'
    return str(level or '').title()


def _dedupe_active_redactions(items: Sequence[ActiveRedaction]) -> list[ActiveRedaction]:
    seen: set[str] = set()
    out: list[ActiveRedaction] = []
    for item in items:
        if item.redaction_id not in seen:
            seen.add(item.redaction_id)
            out.append(item)
    return out


def _assistant_chat_branch_note_segments(
    turn: dict[str, Any],
    *,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    turn_id_redactions_by_tid: Mapping[str, list[ActiveRedaction]],
    withheld_turn_ids: set[str],
) -> list[RedactedSegment]:
    eid = str(turn.get('entry_id') or '')
    note_parts: list[list[RedactedSegment]] = []

    def _ref_segments(field_name: str, raw_ref: str) -> list[RedactedSegment]:
        if raw_ref in withheld_turn_ids:
            return [RedactedSegment(kind='text', text='withheld turn')]
        combined = _dedupe_active_redactions([
            *entry_redactions.get((eid, field_name), []),
            *turn_id_redactions_by_tid.get(raw_ref, []),
        ])
        if not combined:
            return [RedactedSegment(kind='text', text=raw_ref)]
        segs, _ = apply_redactions_to_segments(raw_ref, combined)
        return segs

    if turn.get('replaces_turn_id'):
        raw_ref = str(turn['replaces_turn_id'])
        idx = turn.get('replaces_turn_index')
        seq = turn.get('replaces_seq')
        prefix = (
            f'Edited and resent (replaces Turn {idx}, entry #{seq}, '
            if idx is not None and seq is not None
            else 'Edited and resent (replaces '
        )
        note_parts.append([
            RedactedSegment(kind='text', text=prefix),
            *_ref_segments('details.replaces_turn_id', raw_ref),
            RedactedSegment(kind='text', text=')'),
        ])
    if turn.get('regenerates_turn_id'):
        raw_ref = str(turn['regenerates_turn_id'])
        idx = turn.get('regenerates_turn_index')
        seq = turn.get('regenerates_seq')
        prefix = (
            f'Regenerated response (alternative to Turn {idx}, entry #{seq}, '
            if idx is not None and seq is not None
            else 'Regenerated response (alternative to '
        )
        note_parts.append([
            RedactedSegment(kind='text', text=prefix),
            *_ref_segments('details.regenerates_turn_id', raw_ref),
            RedactedSegment(kind='text', text=')'),
        ])
    if turn.get('parent_turn_id'):
        raw_ref = str(turn['parent_turn_id'])
        p_idx = turn.get('parent_turn_index')
        p_seq = turn.get('parent_seq')
        if p_idx is not None and p_seq is not None:
            note_parts.append([
                RedactedSegment(kind='text', text=f'Follows Turn {p_idx} (entry #{p_seq}, '),
                *_ref_segments('details.parent_turn_id', raw_ref),
                RedactedSegment(kind='text', text=')'),
            ])
        else:
            note_parts.append([
                RedactedSegment(kind='text', text='Follows '),
                *_ref_segments('details.parent_turn_id', raw_ref),
            ])

    combined_segs: list[RedactedSegment] = []
    for i, part in enumerate(note_parts):
        if i > 0:
            combined_segs.append(RedactedSegment(kind='text', text='; '))
        combined_segs.extend(part)
    return combined_segs


def _assistant_chat_outgoing_note(turn: dict[str, Any]) -> str:
    og = turn.get('outgoing_check')
    if not isinstance(og, dict):
        return ''
    parts: list[str] = []
    withheld = int(og.get('withheld_count') or 0)
    removed = int(og.get('removed_count') or 0)
    restored = int(og.get('restored_withheld_count') or 0)
    if withheld > 0:
        parts.append(f'{withheld} Local only quotation(s) withheld with placeholders before sending')
    if removed > 0:
        parts.append(f'{removed} matched Local only passage(s) removed before sending')
    if restored > 0:
        parts.append(f'{restored} withheld quotation(s) kept as placeholders in recorded text')
    event_ids = og.get('event_entry_ids')
    if isinstance(event_ids, list) and event_ids:
        cleaned_ids = [str(eid) for eid in event_ids if isinstance(eid, str) and eid.strip()]
        if cleaned_ids:
            parts.append(f'recorded outgoing-check entries: {", ".join(cleaned_ids)}')
    return '; '.join(parts)


def _turn_field_display(
    eid: str,
    field_name: str,
    raw_value: str,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    *,
    unredacted_formatter: Any = None,
) -> tuple[str, list[RedactedSegment], bool]:
    """Apply active field redactions to raw metadata; returns ``(plain_text, segments, was_redacted)``."""
    reds = entry_redactions.get((eid, field_name), [])
    if reds:
        segs, applied = apply_redactions_to_segments(raw_value, reds)
        if applied:
            return _segments_to_text(segs), segs, True
    formatted = unredacted_formatter(raw_value) if callable(unredacted_formatter) else raw_value
    return formatted, [RedactedSegment(kind='text', text=formatted)], False


def _visible_chat_title_segments(
    chat: dict[str, Any],
    *,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    redacted_entry_ids: Mapping[str, list[str]] | None,
    withhold_content: bool,
    withhold_notice: str,
) -> tuple[str, list[RedactedSegment]]:
    if withhold_content:
        return '', []
    unredacted_turns = [
        t
        for t in (chat.get('all_turns') or [])
        if redacted_entry_ids is None or t['entry_id'] not in redacted_entry_ids
    ]
    link_info = chat.get('link_info') if isinstance(chat.get('link_info'), dict) else None
    link_eid = str(link_info.get('link_entry_id') or '') if link_info else ''
    link_visible = bool(link_eid and (redacted_entry_ids is None or link_eid not in redacted_entry_ids))
    if not unredacted_turns and not link_visible:
        return withhold_notice, [RedactedSegment(kind='text', text=withhold_notice)]
    if unredacted_turns:
        latest_turn = unredacted_turns[-1]
        raw_title = str(latest_turn.get('chat_title') or chat.get('title') or chat.get('chat_id') or '')
    else:
        raw_title = str((link_info or {}).get('chat_title') or chat.get('title') or chat.get('chat_id') or '')
    title_reds: list[ActiveRedaction] = []
    for t in unredacted_turns:
        t_title = str(t.get('chat_title') or '')
        if t_title == raw_title:
            title_reds.extend(entry_redactions.get((str(t['entry_id']), 'details.chat_title'), []))
    if link_visible and str((link_info or {}).get('chat_title') or '') == raw_title:
        title_reds.extend(entry_redactions.get((link_eid, 'details.chat_title'), []))
    segs, _ = apply_redactions_to_segments(raw_title, _dedupe_active_redactions(title_reds))
    text = _segments_to_text(segs) or raw_title
    return text, segs


def _visible_chat_id_display(
    chat: dict[str, Any],
    *,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    redacted_entry_ids: Mapping[str, list[str]] | None,
) -> tuple[str, list[RedactedSegment], bool]:
    """Apply any active ``details.chat_id`` redactions across non-withheld turns and link entry."""
    raw_chat_id = str(chat.get('chat_id') or '')
    reds: list[ActiveRedaction] = []
    for t in chat.get('all_turns') or []:
        eid = str(t.get('entry_id') or '')
        if redacted_entry_ids is not None and eid in redacted_entry_ids:
            continue
        reds.extend(entry_redactions.get((eid, 'details.chat_id'), []))
    link_info = chat.get('link_info') if isinstance(chat.get('link_info'), dict) else None
    link_eid = str(link_info.get('link_entry_id') or '') if link_info else ''
    if link_eid and (redacted_entry_ids is None or link_eid not in redacted_entry_ids):
        reds.extend(entry_redactions.get((link_eid, 'details.chat_id'), []))
    deduped = _dedupe_active_redactions(reds)
    if deduped:
        segs, applied = apply_redactions_to_segments(raw_chat_id, deduped)
        if applied:
            return _segments_to_text(segs), segs, True
    return raw_chat_id, [RedactedSegment(kind='text', text=raw_chat_id)], False


def _assistant_chat_link_origin_description(
    chat: dict[str, Any],
    *,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    redacted_entry_ids: Mapping[str, list[str]] | None,
) -> tuple[str, list[RedactedSegment]] | None:
    """Build a redaction-aware description of a linked-after-the-fact assistant chat's origin and link time."""
    if not chat.get('linked_after_the_fact'):
        return None
    link_info = chat.get('link_info') if isinstance(chat.get('link_info'), dict) else None
    link_eid = str((link_info or {}).get('link_entry_id') or chat.get('link_entry_id') or '')
    link_withheld = bool(link_eid and redacted_entry_ids is not None and link_eid in redacted_entry_ids)
    src_kind = str(chat.get('source_home_kind') or '')
    linked_at = str(chat.get('linked_at') or '')
    link_seq = chat.get('link_seq')
    started = bool(chat.get('started_project_from_chat'))
    linked_turns = int(chat.get('linked_turn_count') or 0)
    live_turns = int(chat.get('live_turn_count') or 0)

    segs: list[RedactedSegment] = []
    sk_reds: list[ActiveRedaction] = []
    la_reds: list[ActiveRedaction] = []
    has_visible_linked_turn = False
    if link_eid:
        sk_reds.extend(entry_redactions.get((link_eid, 'details.source_home_kind'), []))
        la_reds.extend(entry_redactions.get((link_eid, 'details.linked_at'), []))
    for t in chat.get('all_turns') or []:
        if not t.get('linked_after_the_fact'):
            continue
        t_eid = str(t.get('entry_id') or '')
        if not t_eid or (redacted_entry_ids is not None and t_eid in redacted_entry_ids):
            continue
        has_visible_linked_turn = True
        sk_reds.extend(entry_redactions.get((t_eid, 'details.source_home_kind'), []))
        la_reds.extend(entry_redactions.get((t_eid, 'details.linked_at'), []))
    if link_withheld and not has_visible_linked_turn:
        segs.append(RedactedSegment(kind='text', text='Linked after the fact (origin entry withheld)'))
        if live_turns > 0:
            segs.append(
                RedactedSegment(
                    kind='text',
                    text=f' · {live_turns} turn(s) recorded live afterward',
                )
            )
        return _segments_to_text(segs), segs
    deduped_sk = _dedupe_active_redactions(sk_reds)
    deduped_la = _dedupe_active_redactions(la_reds)

    sk_applied = False
    sk_segs: list[RedactedSegment] = []
    if src_kind and deduped_sk:
        sk_segs, sk_applied = apply_redactions_to_segments(src_kind, deduped_sk)

    if sk_applied:
        segs.append(RedactedSegment(kind='text', text='Linked after the fact from '))
        segs.extend(sk_segs)
        segs.append(RedactedSegment(kind='text', text=' chat'))
    elif src_kind == 'course':
        segs.append(RedactedSegment(kind='text', text='Linked after the fact from course chat'))
        raw_course_title = str(chat.get('source_course_title') or '')
        if raw_course_title and not link_withheld:
            _ct_text, ct_segs, _ct_red = _turn_field_display(
                link_eid,
                'details.source_course_title',
                raw_course_title,
                entry_redactions,
            )
            segs.append(RedactedSegment(kind='text', text=' (“'))
            segs.extend(ct_segs)
            segs.append(RedactedSegment(kind='text', text='”)'))
    elif src_kind == 'private':
        segs.append(RedactedSegment(kind='text', text='Linked after the fact from private chat'))
    else:
        segs.append(RedactedSegment(kind='text', text='Linked after the fact'))

    if linked_at:
        if deduped_la:
            la_segs, la_applied = apply_redactions_to_segments(linked_at, deduped_la)
            if la_applied:
                segs.append(RedactedSegment(kind='text', text=' on '))
                segs.extend(la_segs)
            else:
                segs.append(RedactedSegment(kind='text', text=f' on {linked_at}'))
        else:
            segs.append(RedactedSegment(kind='text', text=f' on {linked_at}'))
    if link_seq is not None and not link_withheld:
        segs.append(RedactedSegment(kind='text', text=f' (Entry #{link_seq})'))
    if started and not link_withheld:
        segs.append(RedactedSegment(kind='text', text=' · started project from this chat'))
    if live_turns > 0:
        segs.append(
            RedactedSegment(
                kind='text',
                text=f' · {linked_turns} linked turn(s) with original timestamps, {live_turns} recorded live afterward',
            )
        )
    elif linked_turns > 0:
        segs.append(
            RedactedSegment(
                kind='text',
                text=f' · all {linked_turns} turn(s) attached whole with original timestamps preserved',
            )
        )
    return _segments_to_text(segs), segs


def _chat_turn_id_redaction_context(
    chat: dict[str, Any],
    *,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    redacted_entry_ids: Mapping[str, list[str]] | None,
) -> tuple[dict[str, list[ActiveRedaction]], set[str]]:
    """Map each turn ID to its own ``details.turn_id`` redactions and identify hash-only withheld turn IDs."""
    by_tid: dict[str, list[ActiveRedaction]] = {}
    withheld_tids: set[str] = set()
    for t in chat.get('all_turns') or []:
        eid = str(t.get('entry_id') or '')
        tid = str(t.get('turn_id') or '')
        if not tid:
            continue
        if redacted_entry_ids is not None and eid in redacted_entry_ids:
            withheld_tids.add(tid)
            continue
        reds = entry_redactions.get((eid, 'details.turn_id'), [])
        if reds:
            by_tid[tid] = _dedupe_active_redactions([*by_tid.get(tid, []), *reds])
    return by_tid, withheld_tids


def _visible_chat_header_metadata(
    chat: dict[str, Any],
    *,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    redacted_entry_ids: Mapping[str, list[str]] | None,
) -> tuple[
    list[tuple[str, list[Any], bool]],
    list[tuple[str, list[Any], bool]],
    list[tuple[str, list[Any], bool]],
]:
    """Collect deduplicated provider, model, and instruction-version labels from non-withheld, redaction-aware turns."""
    providers: list[tuple[str, list[Any], bool]] = []
    seen_providers: set[str] = set()
    models: list[tuple[str, list[Any], bool]] = []
    seen_models: set[str] = set()
    versions: list[tuple[str, list[Any], bool]] = []
    seen_versions: set[str] = set()

    for turn in chat.get('all_turns') or []:
        eid = str(turn.get('entry_id') or '')
        if redacted_entry_ids is not None and eid in redacted_entry_ids:
            continue
        p_raw = str(turn.get('provider') or '')
        if p_raw:
            p_text, p_segs, p_red = _turn_field_display(
                eid,
                'details.provider',
                p_raw,
                entry_redactions,
                unredacted_formatter=_assistant_chat_provider_label,
            )
            if p_text not in seen_providers:
                seen_providers.add(p_text)
                providers.append((p_text, p_segs, p_red))
        m_raw = str(turn.get('model') or '')
        if m_raw:
            m_text, m_segs, m_red = _turn_field_display(eid, 'details.model', m_raw, entry_redactions)
            if m_text not in seen_models:
                seen_models.add(m_text)
                models.append((m_text, m_segs, m_red))
        v_raw = str(turn.get('instruction_version') or '')
        if v_raw:
            v_text, v_segs, v_red = _turn_field_display(
                eid, 'details.instruction_version', v_raw, entry_redactions
            )
            if v_text not in seen_versions:
                seen_versions.add(v_text)
                versions.append((v_text, v_segs, v_red))
    return providers, models, versions


def _policy_source_display_label_stdlib(source: str) -> str:
    return {
        'course': 'Course',
        'project': 'Project',
        'course_and_project': 'Course & Project',
        'overridden': 'Author override',
        'none': 'None',
    }.get(str(source or '').strip(), str(source or 'Project'))


_POINTER_SENSITIVE_DETAIL_FIELDS: frozenset[str] = frozenset({
    'summary',
    'details.title',
    'details.location',
    'details.work_id',
    'details.passage_id',
    'details.unit_id',
    'details.unit_title',
    'details.work_title',
    'details.source_title',
    'details.reference',
    'details.target_id',
    'details.segment_id',
    'details.pointer_handle',
    'details.suggestion_id',
    'details.passage_pointers',
})


def _pointer_export_fields(ptr: Mapping[str, Any]) -> tuple[str, str, list[str]]:
    """Extract display title, locator, and deduplicated tags from a persisted or enriched pointer."""
    title = str(ptr.get('source_title') or ptr.get('title') or ptr.get('work_id') or '')
    raw_loc = ptr.get('locator_display')
    if not raw_loc:
        loc_val = ptr.get('locator')
        if isinstance(loc_val, Mapping):
            raw_loc = loc_val.get('display')
        else:
            raw_loc = loc_val
    loc = str(raw_loc or '')
    res_kind = ptr.get('resolution_kind') or ptr.get('scripture_provenance')
    mk = str(ptr.get('match_kind') or '')
    tags: list[str] = []
    if res_kind == 'inferred' or mk == 'scripture_inferred':
        tags.append('Inferred Scripture reference')
    elif res_kind == 'explicit' or mk == 'scripture_explicit':
        tags.append('Explicit Scripture reference')
    elif mk == 'direct':
        tags.append('Direct match')
    elif mk == 'connection':
        tags.append('Possible connection')
    elif mk == 'citation_draft':
        tags.append('Citation draft')
    elif mk == 'suggested_selection':
        tags.append('Suggested selection')
    elif mk == 'project_selection':
        tags.append('Project selection')
    if ptr.get('pointer_only'):
        tags.append('Local only — Passage pointer')
    return title, loc, tags


def _redacted_tool_call_summary(
    tc: Mapping[str, Any],
    *,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    redacted_entry_ids: Mapping[str, list[str]] | None,
) -> tuple[str, bool]:
    """Return ``(summary_text, pointer_metadata_redacted)`` respecting linked tool-entry redactions."""
    tc_eid = str(tc.get('work_record_entry_id') or '')
    if tc_eid:
        if redacted_entry_ids is not None and tc_eid in redacted_entry_ids:
            return '[Withheld — linked research tool entry redacted]', True
        linked_fields = [field for (entry_id, field) in entry_redactions if entry_id == tc_eid]
        if linked_fields:
            pointer_sensitive = any(f in _POINTER_SENSITIVE_DETAIL_FIELDS for f in linked_fields)
            return '[Redacted — see linked research tool entry]', pointer_sensitive
    summary_text = str(tc.get('summary') or tc.get('status_line') or '').strip()
    if summary_text:
        return summary_text, False
    ptr_count = int(tc.get('pointer_count') or 0)
    return f'{ptr_count} pointer(s)', False


def _render_markdown_assistant_chat(
    out: list[str],
    chat: dict[str, Any],
    *,
    index: int,
    mode: str,
    author_label: str,
    heading_level: int,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    redacted_entry_ids: Mapping[str, list[str]] | None = None,
    withhold_content: bool = False,
    withhold_notice: str = _TAMPERED_ENTRY_WITHHELD_NOTICE,
) -> None:
    """Render one project assistant chat as Markdown (latest path summary or complete all-branches)."""
    h_chat = '#' * min(6, max(2, heading_level))
    h_turn = '#' * min(6, max(3, heading_level + 1))
    turns = list(chat['latest_path'] if mode == 'latest_path' else chat['all_turns'])
    cleaned_author = author_label.strip() or 'Author'
    scope_label = 'Latest path' if mode == 'latest_path' else 'Complete record — all branches'

    if withhold_content:
        out.extend([
            f'{h_chat} Project chat {index} ({scope_label})',
            '',
            f'- **Recorded turns:** {chat["total_turns"]} ({chat["latest_path_turn_count"]} on latest path, {chat["branch_count"]} branch event(s))',
            f'- **Content:** {withhold_notice}',
            '',
        ])
        return

    all_turns_list = list(chat.get('all_turns') or [])
    link_info = chat.get('link_info') if isinstance(chat.get('link_info'), dict) else None
    link_eid = str((link_info or {}).get('link_entry_id') or '')
    link_withheld = bool(link_eid and redacted_entry_ids is not None and link_eid in redacted_entry_ids)
    all_turns_withheld = bool(
        redacted_entry_ids is not None
        and (
            (all_turns_list and all(str(t['entry_id']) in redacted_entry_ids for t in all_turns_list) and (not link_eid or link_withheld))
            or (not all_turns_list and link_withheld)
        )
    )
    if all_turns_withheld:
        out.extend([
            f'{h_chat} Project chat {index} ({scope_label}) — Withheld',
            '',
            f'- **Status:** {withhold_notice}',
            '',
        ])
        for turn in turns:
            eid = str(turn['entry_id'])
            out.extend([
                f'{h_turn} Turn {turn["turn_index"]} (Entry #{turn["seq"]}) — Withheld',
                '',
                f'- **Entry ID:** {_md_code_span(eid)}',
                f'- **Status:** {withhold_notice}',
                '',
            ])
        return

    chat_title, _title_segs = _visible_chat_title_segments(
        chat,
        entry_redactions=entry_redactions,
        redacted_entry_ids=redacted_entry_ids,
        withhold_content=withhold_content,
        withhold_notice=withhold_notice,
    )
    chat_id_text, _chat_id_segs, chat_id_red = _visible_chat_id_display(
        chat,
        entry_redactions=entry_redactions,
        redacted_entry_ids=redacted_entry_ids,
    )
    chat_id_md = _md_inline(chat_id_text) if chat_id_red else _md_code_span(chat_id_text)
    hdr_providers, hdr_models, hdr_versions = _visible_chat_header_metadata(
        chat,
        entry_redactions=entry_redactions,
        redacted_entry_ids=redacted_entry_ids,
    )
    turn_id_redactions_by_tid, withheld_turn_ids = _chat_turn_id_redaction_context(
        chat,
        entry_redactions=entry_redactions,
        redacted_entry_ids=redacted_entry_ids,
    )
    providers_md = ', '.join(_md_inline(t) for t, _s, _r in hdr_providers) or 'Withheld'
    models_md = ', '.join(_md_inline(t) if r else _md_code_span(t) for t, _s, r in hdr_models) or 'withheld'
    versions_md = ', '.join(_md_inline(t) if r else _md_code_span(t) for t, _s, r in hdr_versions) or 'withheld'

    link_origin = _assistant_chat_link_origin_description(
        chat,
        entry_redactions=entry_redactions,
        redacted_entry_ids=redacted_entry_ids,
    )
    out.extend([
        f'{h_chat} Project chat {index}: {_md_inline(chat_title)} ({scope_label})',
        '',
        f'- **Assistant chat ID:** {chat_id_md}',
        *(
            [f'- **Origin & linking:** {_md_inline(link_origin[0])}']
            if link_origin is not None
            else ['- **Origin & linking:** Recorded live in this project']
        ),
        f'- **Recorded turns:** {chat["total_turns"]} total ({chat["latest_path_turn_count"]} on latest path, '
        f'{chat["edit_branch_count"]} edited prompt(s), {chat["regenerate_branch_count"]} regenerated reply/ies, '
        f'{chat["interrupted_or_failed_count"]} stopped/failed/interrupted'
        + (
            f', {chat["policy_decline_count"]} policy decline(s)'
            if chat.get('policy_decline_count')
            else ''
        )
        + ')',
        *(
            [f'- **Providers / models:** {providers_md} ({models_md})']
            if chat['total_turns'] > 0
            else []
        ),
        *(
            [f'- **Instruction version(s):** {versions_md}']
            if chat['total_turns'] > 0
            else []
        ),
        f'- **{"Original turn span" if chat.get("linked_after_the_fact") else "Recorded span"} (UTC):** '
        f'{_md_inline(chat["first_timestamp"])} to {_md_inline(chat["last_timestamp"])}',
        '',
    ])
    if mode == 'latest_path' and chat['branch_count'] > 0:
        out.extend([
            f'> Showing the latest path ({len(turns)} of {chat["total_turns"]} recorded turns). '
            'All earlier edited and regenerated branches appear in full in the detailed appendix.',
            '',
        ])

    for turn in turns:
        eid = str(turn['entry_id'])
        if redacted_entry_ids is not None and eid in redacted_entry_ids:
            out.extend([
                f'{h_turn} Turn {turn["turn_index"]} (Entry #{turn["seq"]}) — Withheld',
                '',
                f'- **Entry ID:** {_md_code_span(eid)}',
                f'- **Status:** {withhold_notice}',
                '',
            ])
            continue

        is_user = turn['role'] == 'user'
        prov_text, _prov_segs, _prov_red = _turn_field_display(
            eid,
            'details.provider',
            str(turn['provider']),
            entry_redactions,
            unredacted_formatter=_assistant_chat_provider_label,
        )
        model_text, _model_segs, model_red = _turn_field_display(
            eid,
            'details.model',
            str(turn['model']),
            entry_redactions,
        )
        ver_text, _ver_segs, ver_red = _turn_field_display(
            eid,
            'details.instruction_version',
            str(turn['instruction_version']),
            entry_redactions,
        )
        tid_text, _tid_segs, tid_red = _turn_field_display(
            eid,
            'details.turn_id',
            str(turn['turn_id']),
            entry_redactions,
        )
        level_text, _level_segs, _level_red = _turn_field_display(
            eid,
            'details.level',
            str(turn.get('level') or ''),
            entry_redactions,
            unredacted_formatter=_assistant_chat_level_label,
        )
        speaker = f'{cleaned_author} prompt' if is_user else f'Assistant reply ({level_text}, {model_text})'
        branch_tag = 'Latest path' if turn.get('on_latest_path') else 'Earlier branch'
        linked_tag = ' · Linked after the fact' if turn.get('linked_after_the_fact') else ''
        model_md_val = _md_inline(model_text) if model_red else _md_code_span(model_text)
        ver_md_val = _md_inline(ver_text) if ver_red else _md_code_span(ver_text)
        tid_md_val = _md_inline(tid_text) if tid_red else _md_code_span(tid_text)
        turn_time_label = 'Original turn time (UTC)' if turn.get('linked_after_the_fact') else 'Recorded (UTC)'
        turn_linked_at_md = ''
        if turn.get('linked_after_the_fact') and turn.get('linked_at'):
            raw_turn_la = str(turn.get('linked_at') or '')
            la_text, _la_segs, _la_red = _turn_field_display(
                eid, 'details.linked_at', raw_turn_la, entry_redactions
            )
            turn_linked_at_md = _md_inline(la_text)
        out.extend([
            f'{h_turn} Turn {turn["turn_index"]} (Entry #{turn["seq"]}) — {_md_inline(speaker)} [{branch_tag}{linked_tag}]',
            '',
            f'- **{turn_time_label}:** {_md_inline(turn["timestamp"])}',
            *(
                [f'- **Linked after the fact (UTC):** {turn_linked_at_md}']
                if turn_linked_at_md
                else []
            ),
            f'- **Turn ID / Entry ID:** {tid_md_val} / {_md_code_span(eid)}',
            f'- **Provider / model / level:** {_md_inline(prov_text)} · '
            f'{model_md_val} · {_md_inline(level_text)}',
            f'- **Instruction version:** {ver_md_val}',
        ])
        branch_segs = _assistant_chat_branch_note_segments(
            turn,
            entry_redactions=entry_redactions,
            turn_id_redactions_by_tid=turn_id_redactions_by_tid,
            withheld_turn_ids=withheld_turn_ids,
        )
        if branch_segs:
            out.append(f'- **Branch reference:** {_md_inline(_segments_to_text(branch_segs))}')
        status_segs = _assistant_chat_turn_status_segments(turn, entry_redactions)
        out.append(f'- **Outcome:** {_md_inline(_segments_to_text(status_segs))}')
        og_note = _assistant_chat_outgoing_note(turn)
        if og_note:
            out.append(f'- **Outgoing-text check:** {_md_inline(og_note)}')
        for dec in turn.get('policy_declines') or []:
            dec_eid = str(dec.get('entry_id') or '')
            dec_seq = dec.get('seq')
            if redacted_entry_ids is not None and dec_eid in redacted_entry_ids:
                out.append(f'- **Policy decline (Entry #{dec_seq}):** {withhold_notice}')
                continue
            r_label_text, _r_lbl_segs, _r_lbl_red = _turn_field_display(
                dec_eid,
                'details.rule_label',
                str(dec.get('rule_label') or dec.get('rule') or ''),
                entry_redactions,
            )
            r_key_text, _r_key_segs, r_key_red = _turn_field_display(
                dec_eid,
                'details.rule',
                str(dec.get('rule') or ''),
                entry_redactions,
            )
            reason_text, _reason_segs, _reason_red = _turn_field_display(
                dec_eid,
                'details.reason',
                str(dec.get('reason') or ''),
                entry_redactions,
            )
            src_text, _src_segs, _src_red = _turn_field_display(
                dec_eid,
                'details.policy_source',
                str(dec.get('policy_source') or ''),
                entry_redactions,
                unredacted_formatter=_policy_source_display_label_stdlib,
            )
            enf_text, _enf_segs, _enf_red = _turn_field_display(
                dec_eid,
                'details.enforcement_label',
                str(dec.get('enforcement_label') or 'Instruction the assistant follows'),
                entry_redactions,
            )
            r_key_md = _md_inline(r_key_text) if r_key_red else _md_code_span(r_key_text)
            syl_note = ' · Course syllabus AI statement quoted' if dec.get('syllabus_statement_quoted') else ''
            reason_suffix = f' — {_md_inline(reason_text)}' if reason_text.strip() else ''
            out.append(
                f'- **Policy decline recorded (Entry #{dec_seq}):** {_md_inline(r_label_text)} '
                f'({r_key_md}; source: {_md_inline(src_text)}; {_md_inline(enf_text)}{syl_note}){reason_suffix}'
            )

        tool_calls = turn.get('tool_calls') or []
        direct_tc_redacted = bool(entry_redactions.get((eid, 'details.tool_calls')))
        direct_ptr_redacted = bool(entry_redactions.get((eid, 'details.passage_pointers')))
        pointer_meta_redacted = direct_tc_redacted or direct_ptr_redacted
        if tool_calls:
            out.append(f'- **Library research tools ({len(tool_calls)} step(s)):**')
            for tc in tool_calls:
                step_num = tc.get('step_number') or ''
                tname = str(tc.get('tool_name') or '')
                tstatus = str(tc.get('status') or 'completed')
                if direct_tc_redacted:
                    tsum = '[Redacted — library research tool details withheld]'
                    ptr_red = True
                else:
                    tsum, ptr_red = _redacted_tool_call_summary(
                        tc,
                        entry_redactions=entry_redactions,
                        redacted_entry_ids=redacted_entry_ids,
                    )
                if ptr_red:
                    pointer_meta_redacted = True
                seq_part = f' (Entry #{tc["work_record_seq"]})' if tc.get('work_record_seq') else ''
                out.append(
                    f'  - Step {step_num}: {_md_code_span(tname)} [{_md_inline(tstatus)}]{seq_part} — {_md_inline(tsum)}'
                )

        ptrs = turn.get('passage_pointers') or []
        if ptrs:
            out.append(f'- **Passage pointers supplied ({len(ptrs)}, zero restricted wording):**')
            for ptr in ptrs:
                handle = str(ptr.get('handle') or '')
                ptr_src_eid = str(ptr.get('source_work_record_entry_id') or '')
                ptr_src_redacted = bool(
                    ptr_src_eid
                    and (
                        (redacted_entry_ids is not None and ptr_src_eid in redacted_entry_ids)
                        or any(
                            (ptr_src_eid, fld) in entry_redactions
                            for fld in _POINTER_SENSITIVE_DETAIL_FIELDS
                        )
                    )
                )
                if pointer_meta_redacted or ptr_src_redacted:
                    out.append(
                        f'  - {_md_code_span(handle)}: [Source metadata redacted — see linked research tool entry]'
                    )
                    continue
                title, loc, tags = _pointer_export_fields(ptr)
                tag_str = f' ({_md_inline(", ".join(tags))})' if tags else ''
                loc_str = f' — {_md_inline(loc)}' if loc else ''
                detail_str = f'{_md_inline(title)}{loc_str}{tag_str}'.strip()
                if detail_str:
                    out.append(f'  - {_md_code_span(handle)}: {detail_str}')
                else:
                    out.append(f'  - {_md_code_span(handle)}')

        raw_body = str(turn.get('content') or '')
        if raw_body.strip():
            body_segs, _ = apply_redactions_to_segments(
                raw_body,
                entry_redactions.get((eid, 'details.content'), []),
            )
            out.append('')
            out.append(_md_escaped_blockquote(_segments_to_text(body_segs)))
            out.append('')
        else:
            out.extend([
                '',
                '_No reply wording received for this request._',
                '',
            ])


def _render_html_assistant_chat(
    chat: dict[str, Any],
    *,
    index: int,
    mode: str,
    author_label: str,
    heading_level: int,
    anchor_prefix: str,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    redacted_entry_ids: Mapping[str, list[str]] | None = None,
    withhold_content: bool = False,
    withhold_notice: str = _TAMPERED_ENTRY_WITHHELD_NOTICE,
) -> str:
    """Render one project assistant chat as accessible semantic HTML."""
    chat_tag = f'h{min(6, max(2, heading_level))}'
    turn_tag = f'h{min(6, max(3, heading_level + 1))}'
    turns = list(chat['latest_path'] if mode == 'latest_path' else chat['all_turns'])
    cleaned_author = author_label.strip() or 'Author'
    scope_label = 'Latest path' if mode == 'latest_path' else 'Complete record — all branches'
    chat_anchor = f'{anchor_prefix}-{index}'
    heading_id = f'{chat_anchor}-heading'

    if withhold_content:
        return (
            f'<li id="{_esc(chat_anchor)}"><article class="conversation-card" aria-labelledby="{_esc(heading_id)}">'
            f'<{chat_tag} id="{_esc(heading_id)}">Project chat {index} ({_esc(scope_label)})</{chat_tag}>'
            + _html_dl([
                (
                    'Recorded turns',
                    f'{chat["total_turns"]} ({chat["latest_path_turn_count"]} on latest path, {chat["branch_count"]} branch event(s))',
                ),
            ])
            + f'<p class="muted">{_esc(withhold_notice)}</p>'
            '</article></li>'
        )

    all_turns_list = list(chat.get('all_turns') or [])
    link_info = chat.get('link_info') if isinstance(chat.get('link_info'), dict) else None
    link_eid = str((link_info or {}).get('link_entry_id') or '')
    link_withheld = bool(link_eid and redacted_entry_ids is not None and link_eid in redacted_entry_ids)
    all_turns_withheld = bool(
        redacted_entry_ids is not None
        and (
            (all_turns_list and all(str(t['entry_id']) in redacted_entry_ids for t in all_turns_list) and (not link_eid or link_withheld))
            or (not all_turns_list and link_withheld)
        )
    )
    if all_turns_withheld:
        withheld_items: list[str] = []
        for turn in turns:
            eid = str(turn['entry_id'])
            turn_anchor = f'{chat_anchor}-turn-{turn["turn_index"]}'
            turn_heading_id = f'{turn_anchor}-heading'
            withheld_items.append(
                f'<li id="{_esc(turn_anchor)}"><article class="turn-card" aria-labelledby="{_esc(turn_heading_id)}">'
                f'<{turn_tag} id="{_esc(turn_heading_id)}">Turn {turn["turn_index"]} (Entry #{turn["seq"]}) — Withheld</{turn_tag}>'
                + _html_dl([('Entry ID', _html_code(eid))])
                + f'<p class="withheld-box">{_esc(withhold_notice)}</p>'
                '</article></li>'
            )
        return (
            f'<li id="{_esc(chat_anchor)}"><article class="conversation-card" aria-labelledby="{_esc(heading_id)}">'
            f'<{chat_tag} id="{_esc(heading_id)}">Project chat {index} ({_esc(scope_label)}) — Withheld</{chat_tag}>'
            f'<p class="withheld-box">{_esc(withhold_notice)}</p>'
            f'<ol class="turn-list">{"".join(withheld_items)}</ol>'
            '</article></li>'
        )

    _chat_title_text, title_segs = _visible_chat_title_segments(
        chat,
        entry_redactions=entry_redactions,
        redacted_entry_ids=redacted_entry_ids,
        withhold_content=withhold_content,
        withhold_notice=withhold_notice,
    )
    chat_id_text, chat_id_segs, chat_id_red = _visible_chat_id_display(
        chat,
        entry_redactions=entry_redactions,
        redacted_entry_ids=redacted_entry_ids,
    )
    hdr_providers, hdr_models, hdr_versions = _visible_chat_header_metadata(
        chat,
        entry_redactions=entry_redactions,
        redacted_entry_ids=redacted_entry_ids,
    )
    turn_id_redactions_by_tid, withheld_turn_ids = _chat_turn_id_redaction_context(
        chat,
        entry_redactions=entry_redactions,
        redacted_entry_ids=redacted_entry_ids,
    )
    providers_html = (
        ', '.join(_html_segments(segs).html if red else _esc(text) for text, segs, red in hdr_providers)
        or 'Withheld'
    )
    models_html = (
        ', '.join(_html_segments(segs).html if red else _html_code(text).html for text, segs, red in hdr_models)
        or 'withheld'
    )
    versions_html = (
        ', '.join(_html_segments(segs).html if red else _html_code(text).html for text, segs, red in hdr_versions)
        or 'withheld'
    )
    link_origin = _assistant_chat_link_origin_description(
        chat,
        entry_redactions=entry_redactions,
        redacted_entry_ids=redacted_entry_ids,
    )
    chat_id_cell: str | _TrustedHtml = _html_segments(chat_id_segs) if chat_id_red else _html_code(chat_id_text)
    meta_pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('Assistant chat ID', chat_id_cell),
        (
            'Origin & linking',
            _html_segments(link_origin[1]) if link_origin is not None else 'Recorded live in this project',
        ),
        (
            'Recorded turns',
            f'{chat["total_turns"]} total ({chat["latest_path_turn_count"]} on latest path, '
            f'{chat["edit_branch_count"]} edited prompt(s), {chat["regenerate_branch_count"]} regenerated reply/ies, '
            f'{chat["interrupted_or_failed_count"]} stopped/failed/interrupted'
            + (
                f', {chat["policy_decline_count"]} policy decline(s)'
                if chat.get('policy_decline_count')
                else ''
            )
            + ')',
        ),
        *(
            [
                (
                    'Providers and models',
                    _TrustedHtml(f'{providers_html} ({models_html})'),
                ),
                (
                    'Instruction version(s)',
                    _TrustedHtml(versions_html),
                ),
            ]
            if chat['total_turns'] > 0
            else []
        ),
        (
            'Original turn span (UTC)' if chat.get('linked_after_the_fact') else 'Recorded span (UTC)',
            _TrustedHtml(f'{_html_time(chat["first_timestamp"]).html} to {_html_time(chat["last_timestamp"]).html}'),
        ),
    ]
    summary_note = ''
    if mode == 'latest_path' and chat['branch_count'] > 0:
        summary_note = (
            f'<p class="scope-note">Showing the latest path ({len(turns)} of {chat["total_turns"]} recorded turns). '
            'All earlier edited and regenerated branches appear in full in the detailed appendix.</p>'
        )

    turn_items: list[str] = []
    for turn in turns:
        eid = str(turn['entry_id'])
        turn_anchor = f'{chat_anchor}-turn-{turn["turn_index"]}'
        turn_heading_id = f'{turn_anchor}-heading'
        if redacted_entry_ids is not None and eid in redacted_entry_ids:
            turn_items.append(
                f'<li id="{_esc(turn_anchor)}"><article class="turn-card" aria-labelledby="{_esc(turn_heading_id)}">'
                f'<{turn_tag} id="{_esc(turn_heading_id)}">Turn {turn["turn_index"]} (Entry #{turn["seq"]}) — Withheld</{turn_tag}>'
                + _html_dl([('Entry ID', _html_code(eid))])
                + f'<p class="withheld-box">{_esc(withhold_notice)}</p>'
                '</article></li>'
            )
            continue

        is_user = turn['role'] == 'user'
        prov_text, prov_segs, prov_red = _turn_field_display(
            eid,
            'details.provider',
            str(turn['provider']),
            entry_redactions,
            unredacted_formatter=_assistant_chat_provider_label,
        )
        model_text, model_segs, model_red = _turn_field_display(
            eid,
            'details.model',
            str(turn['model']),
            entry_redactions,
        )
        ver_text, ver_segs, ver_red = _turn_field_display(
            eid,
            'details.instruction_version',
            str(turn['instruction_version']),
            entry_redactions,
        )
        tid_text, tid_segs, tid_red = _turn_field_display(
            eid,
            'details.turn_id',
            str(turn['turn_id']),
            entry_redactions,
        )
        level_text, level_segs, level_red = _turn_field_display(
            eid,
            'details.level',
            str(turn.get('level') or ''),
            entry_redactions,
            unredacted_formatter=_assistant_chat_level_label,
        )
        level_cell_html = _html_segments(level_segs).html if level_red else _esc(level_text)
        if is_user:
            speaker_html = _esc(f'{cleaned_author} prompt')
        else:
            model_heading_html = _html_segments(model_segs).html if model_red else _esc(model_text)
            speaker_html = f'Assistant reply ({level_cell_html}, {model_heading_html})'
        branch_tag = 'Latest path' if turn.get('on_latest_path') else 'Earlier branch'
        role_cls = 'turn-user' if is_user else 'turn-assistant'
        role_attr = 'user' if is_user else 'assistant'
        badges = (
            f'<span class="badge">{speaker_html}</span> '
            f'<span class="badge">{_esc(branch_tag)}</span>'
            + (
                ' <span class="badge">Linked after the fact</span>'
                if turn.get('linked_after_the_fact')
                else ''
            )
        )
        prov_cell_html = _html_segments(prov_segs).html if prov_red else _esc(prov_text)
        model_cell_html = _html_segments(model_segs).html if model_red else _html_code(model_text).html
        ver_cell: str | _TrustedHtml = _html_segments(ver_segs) if ver_red else _html_code(ver_text)
        tid_cell_html = _html_segments(tid_segs).html if tid_red else _html_code(tid_text).html
        turn_linked_at_cell: _TrustedHtml | None = None
        if turn.get('linked_after_the_fact') and turn.get('linked_at'):
            raw_turn_la = str(turn.get('linked_at') or '')
            _la_text, la_segs, la_red = _turn_field_display(
                eid, 'details.linked_at', raw_turn_la, entry_redactions
            )
            turn_linked_at_cell = _html_segments(la_segs) if la_red else _html_time(raw_turn_la)
        t_pairs: list[tuple[str, str | _TrustedHtml]] = [
            (
                'Original turn time (UTC)' if turn.get('linked_after_the_fact') else 'Recorded (UTC)',
                _html_time(turn['timestamp']),
            ),
            *(
                [('Linked after the fact (UTC)', turn_linked_at_cell)]
                if turn_linked_at_cell is not None
                else []
            ),
            ('Turn / Entry ID', _TrustedHtml(f'{tid_cell_html} / {_html_code(eid).html}')),
            (
                'Provider / model / level',
                _TrustedHtml(f'{prov_cell_html} · {model_cell_html} · {level_cell_html}'),
            ),
            ('Instruction version', ver_cell),
        ]
        branch_segs = _assistant_chat_branch_note_segments(
            turn,
            entry_redactions=entry_redactions,
            turn_id_redactions_by_tid=turn_id_redactions_by_tid,
            withheld_turn_ids=withheld_turn_ids,
        )
        if branch_segs:
            t_pairs.append(('Branch reference', _html_segments(branch_segs)))
        status_segs = _assistant_chat_turn_status_segments(turn, entry_redactions)
        t_pairs.append(('Outcome', _html_segments(status_segs)))
        og_note = _assistant_chat_outgoing_note(turn)
        if og_note:
            t_pairs.append(('Outgoing-text check', og_note))
        for dec in turn.get('policy_declines') or []:
            dec_eid = str(dec.get('entry_id') or '')
            dec_seq = dec.get('seq')
            if redacted_entry_ids is not None and dec_eid in redacted_entry_ids:
                t_pairs.append((f'Policy decline (Entry #{dec_seq})', withhold_notice))
                continue
            r_label_text, r_lbl_segs, r_lbl_red = _turn_field_display(
                dec_eid,
                'details.rule_label',
                str(dec.get('rule_label') or dec.get('rule') or ''),
                entry_redactions,
            )
            r_key_text, r_key_segs, r_key_red = _turn_field_display(
                dec_eid,
                'details.rule',
                str(dec.get('rule') or ''),
                entry_redactions,
            )
            reason_text, reason_segs, reason_red = _turn_field_display(
                dec_eid,
                'details.reason',
                str(dec.get('reason') or ''),
                entry_redactions,
            )
            src_text, src_segs, src_red = _turn_field_display(
                dec_eid,
                'details.policy_source',
                str(dec.get('policy_source') or ''),
                entry_redactions,
                unredacted_formatter=_policy_source_display_label_stdlib,
            )
            enf_text, enf_segs, enf_red = _turn_field_display(
                dec_eid,
                'details.enforcement_label',
                str(dec.get('enforcement_label') or 'Instruction the assistant follows'),
                entry_redactions,
            )
            r_lbl_html = _html_segments(r_lbl_segs).html if r_lbl_red else _esc(r_label_text)
            r_key_html = _html_segments(r_key_segs).html if r_key_red else _html_code(r_key_text).html
            src_html = _html_segments(src_segs).html if src_red else _esc(src_text)
            enf_html = _html_segments(enf_segs).html if enf_red else _esc(enf_text)
            syl_html = ' · Course syllabus AI statement quoted' if dec.get('syllabus_statement_quoted') else ''
            reason_html = ''
            if reason_text.strip():
                reason_inner = _html_segments(reason_segs).html if reason_red else _esc(reason_text)
                reason_html = f' — {reason_inner}'
            t_pairs.append((
                f'Policy decline (Entry #{dec_seq})',
                _TrustedHtml(
                    f'<strong>{r_lbl_html}</strong> ({r_key_html}; source: {src_html}; '
                    f'{enf_html}{syl_html}){reason_html}'
                ),
            ))

        research_blocks: list[str] = []
        tool_calls = turn.get('tool_calls') or []
        direct_tc_redacted = bool(entry_redactions.get((eid, 'details.tool_calls')))
        direct_ptr_redacted = bool(entry_redactions.get((eid, 'details.passage_pointers')))
        pointer_meta_redacted = direct_tc_redacted or direct_ptr_redacted
        if tool_calls:
            tc_lis: list[str] = []
            for tc in tool_calls:
                step_num = tc.get('step_number') or ''
                tname = str(tc.get('tool_name') or '')
                tstatus = str(tc.get('status') or 'completed')
                if direct_tc_redacted:
                    tsum = '[Redacted — library research tool details withheld]'
                    ptr_red = True
                else:
                    tsum, ptr_red = _redacted_tool_call_summary(
                        tc,
                        entry_redactions=entry_redactions,
                        redacted_entry_ids=redacted_entry_ids,
                    )
                if ptr_red:
                    pointer_meta_redacted = True
                seq_part = f' (Entry #{int(tc["work_record_seq"])})' if tc.get('work_record_seq') else ''
                tc_lis.append(
                    f'<li>Step {_esc(str(step_num))}: {_html_code(tname).html} '
                    f'<span class="badge">{_esc(tstatus)}</span>{_esc(seq_part)} — {_esc(tsum)}</li>'
                )
            research_blocks.append(
                f'<section class="turn-research"><h5>Library research tools ({len(tool_calls)})</h5>'
                f'<ol>{"".join(tc_lis)}</ol></section>'
            )

        ptrs = turn.get('passage_pointers') or []
        if ptrs:
            ptr_lis: list[str] = []
            for ptr in ptrs:
                handle = str(ptr.get('handle') or '')
                ptr_src_eid = str(ptr.get('source_work_record_entry_id') or '')
                ptr_src_redacted = bool(
                    ptr_src_eid
                    and (
                        (redacted_entry_ids is not None and ptr_src_eid in redacted_entry_ids)
                        or any(
                            (ptr_src_eid, fld) in entry_redactions
                            for fld in _POINTER_SENSITIVE_DETAIL_FIELDS
                        )
                    )
                )
                if pointer_meta_redacted or ptr_src_redacted:
                    ptr_lis.append(
                        f'<li>{_html_code(handle).html}: [Source metadata redacted — see linked research tool entry]</li>'
                    )
                    continue
                title, loc, tags = _pointer_export_fields(ptr)
                badges_html = ''.join(f' <span class="badge">{_esc(t)}</span>' for t in tags)
                loc_html = f' — {_esc(loc)}' if loc else ''
                detail_html = f'{_esc(title)}{loc_html}{badges_html}'.strip()
                if detail_html:
                    ptr_lis.append(f'<li>{_html_code(handle).html}: {detail_html}</li>')
                else:
                    ptr_lis.append(f'<li>{_html_code(handle).html}</li>')
            research_blocks.append(
                f'<section class="turn-pointers"><h5>Passage pointers supplied ({len(ptrs)}, zero restricted wording)</h5>'
                f'<ul>{"".join(ptr_lis)}</ul></section>'
            )
        research_html = ''.join(research_blocks)

        raw_body = str(turn.get('content') or '')
        if raw_body.strip():
            body_segs, _ = apply_redactions_to_segments(
                raw_body,
                entry_redactions.get((eid, 'details.content'), []),
            )
            body_block = f'<blockquote class="turn-text"><p class="multiline">{_html_segments(body_segs).html}</p></blockquote>'
        else:
            body_block = '<p class="muted">No reply wording received for this request.</p>'

        turn_items.append(
            f'<li id="{_esc(turn_anchor)}">'
            f'<article class="turn-card {role_cls}" data-speaker-role="{role_attr}" aria-labelledby="{_esc(turn_heading_id)}">'
            f'<div class="turn-header"><{turn_tag} id="{_esc(turn_heading_id)}">'
            f'Turn {turn["turn_index"]} (Entry #{turn["seq"]}) — {speaker_html} [{_esc(branch_tag)}]</{turn_tag}>'
            f'<p>{badges}</p></div>'
            f'{_html_dl(t_pairs)}'
            f'{research_html}'
            f'{body_block}'
            '</article></li>'
        )

    turns_html = f'<ol class="turn-list">{"".join(turn_items)}</ol>'
    return (
        f'<li id="{_esc(chat_anchor)}"><article class="conversation-card" aria-labelledby="{_esc(heading_id)}">'
        f'<{chat_tag} id="{_esc(heading_id)}">Project chat {index}: {_html_segments(title_segs).html} ({_esc(scope_label)})</{chat_tag}>'
        f'{_html_dl(meta_pairs)}'
        f'{summary_note}'
        f'{turns_html}'
        '</article></li>'
    )


def render_markdown(
    entries: list[WorkRecordEntry],
    verification: VerificationResult,
    *,
    context: ExportContext | None = None,
    linked_conversations: list[LinkedConversationExport] | None = None,
    linked_attachments: list[LinkedAttachmentExport] | None = None,
    export_scope: str | None = None,
) -> str:
    """Render a readable, structured Markdown timeline with the author's work first."""
    ctx = context or ExportContext(project_id=verification.record_id)
    conversations = list(linked_conversations or [])
    attachments = list(linked_attachments or [])
    withhold_content = is_entry_chain_tampered(verification)
    raw_scope = export_scope if export_scope is not None else ctx.export_scope
    rendered_conv_ids = (
        set()
        if withhold_content
        else {conv.conversation_id for conv in conversations if conv.parsed is not None}
    )
    rendered_att_ids = (
        set()
        if withhold_content
        else {att.attachment_id for att in attachments if not att.integrity_error}
    )
    if withhold_content:
        resolved_scope = raw_scope.strip() if isinstance(raw_scope, str) and raw_scope.strip() else GLOBAL_EXPORT_SCOPE
        matching_redactions: list[ActiveRedaction] = []
    else:
        resolved_scope, matching_redactions = redactions_for_export(
            entries,
            export_scope=raw_scope,
            linked_conversation_ids=rendered_conv_ids,
            linked_attachment_ids=rendered_att_ids,
        )
    entry_redactions, turn_redactions, detail_redacted_ids = _build_redaction_indexes(
        matching_redactions
    )
    att_redactions = _build_attachment_redaction_index(matching_redactions)
    known_conv_ids = _collect_known_conversation_ids(entries, conversations) if withhold_content else set()

    title = ctx.project_title.strip() or ctx.project_id
    generated_at = ctx.generated_at or utc_now()
    stats = summarize_entries(entries)
    notes_state = derive_work_notes(entries)
    assistant_chats_state = derive_assistant_chats(entries)
    assistant_chats = assistant_chats_state['chats']
    confirmed_work_notes = notes_state['confirmed']
    pending_work_notes = notes_state['pending']
    process_attachments = [att for att in attachments if att.kind == 'process_evidence']
    external_chat_attachments = [att for att in attachments if att.kind == 'external_chat']

    author_entries = _author_work_entries(entries, notes_state)
    ai_entries = [e for e in entries if e.category == 'ai_assistance']
    manual_ai_entries = [e for e in ai_entries if e.entry_type == 'manual_ai_entry']
    conversation_events = [
        e for e in ai_entries if e.entry_type in ('conversation_linked', 'conversation_unlinked')
    ]
    agent_entries = [
        e
        for e in ai_entries
        if e.entry_type
        not in (
            'manual_ai_entry',
            'conversation_linked',
            'conversation_unlinked',
            'work_note',
            'evidence_attached',
            'assistant_chat_linked',
            'assistant_chat_user_turn',
            'assistant_chat_assistant_turn',
        )
    ]
    agent_cli_action_entries = [
        e
        for e in ai_entries
        if e.producer != 'in_app_assistant'
        and e.entry_type
        in ('agent_search', 'agent_read', 'agent_selection', 'agent_citation', 'agent_action')
    ]
    in_app_tool_action_entries = [
        e
        for e in ai_entries
        if e.producer == 'in_app_assistant'
        and e.entry_type
        in ('agent_search', 'agent_read', 'agent_selection', 'agent_citation', 'agent_action', 'selection_suggested')
    ]
    redacted_manual_tools = (
        []
        if withhold_content
        else sorted({
            _segments_to_text(_entry_detail_segments(e, 'tool', str(e.details.get('tool') or ''), entry_redactions)).strip()
            for e in manual_ai_entries
            if isinstance(e.details.get('tool'), str) and str(e.details.get('tool')).strip()
        })
    )

    out: list[str] = [
        f'# Project work record: {_md_inline(title)}',
        '',
        f'- **Project ID:** {_md_code_span(ctx.project_id)}',
    ]
    if ctx.parent_label.strip():
        out.append(f'- **Scope:** {_md_inline(ctx.parent_label)}')
    out.extend([
        f'- **Integrity status:** {_verification_label(verification)}',
        f'- **Recorded entries:** {stats["total_entries"]}',
        f'- **Currently linked conversations:** {len(conversations)}',
    ])
    if resolved_scope != GLOBAL_EXPORT_SCOPE or matching_redactions:
        out.append(f'- **Export scope:** {_md_inline(_export_scope_label(resolved_scope))}')
    if matching_redactions:
        unit = 'redaction' if len(matching_redactions) == 1 else 'redactions'
        out.append(
            f'- **Visible export redactions:** {len(matching_redactions)} active {unit} applied in this export '
            '(originals remain intact in the private hash chain)'
        )
    out.extend([
        f'- **Head SHA-256 hash:** {_md_code_span(verification.head_hash)}',
        f'- **Exported (UTC):** {_md_inline(generated_at)}',
        '',
    ])

    if not verification.valid:
        if withhold_content:
            out.extend([
                '> **Integrity warning:** Hash-chain verification failed for this project work record. '
                'Entry content and linked conversation transcripts are withheld from this export because '
                'chain integrity failed and active redactions cannot be verified.',
                '',
            ])
        else:
            out.extend([
                '> **Integrity warning:** Hash-chain verification failed for this project work record. '
                'The entries or archived transcripts below may have been altered, removed, inserted, or reordered.',
                '',
            ])

    if matching_redactions:
        out.extend([
            '> **Visible export redactions applied:** One or more spans in this export are replaced with visible '
            'labelled markers. Redactions are recorded as hash-chained entries and do not edit or remove the '
            'original bytes in the private work record or archived transcripts.',
            '',
        ])
        for item in matching_redactions:
            reason_suffix = f' — Reason: {_md_inline(item.reason)}' if item.reason else ''
            out.append(
                f'- **Entry #{item.seq}** ({_md_inline(item.timestamp)}, {_md_inline(item.actor_name)}, '
                f'scope {_md_code_span(item.export_scope)}): '
                f'{_md_inline(_redaction_target_summary(item))}{reason_suffix}'
            )
        out.append('')

    if ctx.ai_policy.strip():
        out.extend([
            '**Project AI policy:**',
            '',
            _md_blockquote(ctx.ai_policy.strip()),
            '',
        ])

    # Section 1: Author's own work FIRST.
    out.extend([
        "## Process summary: Author's work",
        '',
        'This section summarizes recorded process steps attributed to the author before listing AI assistance. '
        'A work record evidences recorded process steps rather than complete authorship or the origin of ideas.',
        '',
        f'- **Author-attributed entries:** {stats["author_work_count"]}',
        f'- **Confirmed Work notes (attested by author):** {stats["work_note_confirmed_count"]}',
        f'- **Process-evidence attachments:** {len(process_attachments)}',
    ])
    if stats['work_note_pending_count']:
        out.append(
            f'- **Unconfirmed agent-dictated Work notes (pending confirmation):** {stats["work_note_pending_count"]} '
            '(listed under AI assistance; not counted as confirmed author work)'
        )
    if stats['author_first_date']:
        if stats['author_first_date'] == stats['author_last_date']:
            out.append(f'- **Recorded author activity date:** {stats["author_first_date"]}')
        else:
            out.append(f'- **Recorded author activity span:** {stats["author_first_date"]} to {stats["author_last_date"]}')
    if stats['author_type_counts']:
        breakdown = ', '.join(f'{entry_type_label(k)} ({v})' for k, v in stats['author_type_counts'].items())
        out.append(f'- **Activity breakdown:** {breakdown}')
    out.append('')

    if pending_work_notes and not withhold_content:
        unit = 'note awaits' if len(pending_work_notes) == 1 else 'notes await'
        out.extend([
            f'> **Pending agent-dictated Work notes:** {len(pending_work_notes)} agent-dictated Work {unit} '
            'author confirmation and are kept separate under AI assistance rather than presented as confirmed author work.',
            '',
        ])

    if confirmed_work_notes:
        out.extend(['### Work notes (attested by author)', ''])
        for note in confirmed_work_notes:
            if withhold_content:
                out.extend([
                    f'#### Work note ({_md_inline(note["note_date"])})',
                    '',
                    f'- **Recorded (UTC):** {_md_inline(note["latest_at"])}',
                    f'- **Content:** {_TAMPERED_ENTRY_WITHHELD_NOTICE}',
                    '',
                ])
                continue
            cat_display = _segments_to_text(_note_category_segments(note, entry_redactions))
            note_date_text = _apply_note_field_redactions(note, 'note_date', note['note_date'], entry_redactions)
            note_source = _apply_note_field_redactions(note, 'source', note['source'], entry_redactions)
            note_text = _apply_note_field_redactions(note, 'text', note['text'], entry_redactions)
            origin_note = (
                f'Initially dictated by Agent: {note["dictated_by"]["name"]}; confirmed by author'
                if note.get('dictated_by')
                else 'Entered directly by author'
            )
            if note.get('revision_count'):
                origin_note += f' (revised {note["revision_count"]} {"time" if note["revision_count"] == 1 else "times"})'
            out.extend([
                f'#### Work note ({_md_inline(cat_display)} — {_md_inline(note_date_text)})',
                '',
                f'- **Attribution:** {_md_inline(note["attribution"])}',
                f'- **Origin:** {_md_inline(origin_note)}',
                f'- **Category:** {_md_inline(cat_display)}',
                f'- **Date:** {_md_inline(note_date_text)}',
            ])
            if note_source:
                out.append(f'- **Source / surface:** {_md_inline(note_source)}')
            out.extend([
                f'- **Note ID:** {_md_code_span(note["note_id"])}',
                '- **Note text:**',
                '',
                _md_escaped_blockquote(note_text),
                '',
            ])

    if process_attachments:
        out.extend(["### Process-evidence attachments (Author's work)", ''])
        for att in process_attachments:
            _render_markdown_attachment(
                out,
                att,
                entry_redactions=entry_redactions,
                att_redactions=att_redactions,
                withhold_content=withhold_content,
            )

    if author_entries:
        for entry in author_entries:
            if withhold_content:
                out.extend([
                    f'### Entry {entry.seq}: {_md_inline(entry_type_label(entry.entry_type))} ({entry.timestamp})',
                    '',
                    f'- **Producer:** {_md_code_span(entry.producer)}',
                    f'- **Content:** {_TAMPERED_ENTRY_WITHHELD_NOTICE}',
                    '',
                ])
                continue
            rendered_summary = _segments_to_text(
                _entry_summary_segments(entry, entry_redactions, detail_redacted_ids)
            )
            out.extend([
                f'### Entry {entry.seq}: {_md_inline(entry_type_label(entry.entry_type))} ({entry.timestamp})',
                '',
                f'- **Actor:** {_md_inline(_actor_display(entry))}',
                f'- **Producer:** {_md_code_span(entry.producer)}',
                f'- **Summary:** {_md_inline(rendered_summary)}',
            ])
            _append_md_entry_details(out, entry, entry_redactions)
            out.append('')
    elif not confirmed_work_notes and not process_attachments:
        out.extend([
            'No author-work entries have been recorded in this chain yet.',
            '',
        ])

    # Section 2: AI assistance SECOND.
    out.extend([
        '## AI assistance',
        '',
        'System-recorded agent actions, linked conversations, external chat attachments, unconfirmed agent-dictated Work notes, '
        'and author-attested Manual AI entries are kept distinct. A Manual AI entry is attested by the author, not verified by the library.',
        '',
        f'- **Total AI-assistance entries:** {stats["ai_assistance_count"]}',
        f'- **Project assistant chats:** {stats["assistant_chat_count"]} chat(s)'
        + (
            f' ({stats["assistant_chat_linked_count"]} linked after the fact)'
            if stats.get('assistant_chat_linked_count')
            else ''
        )
        + f', {stats["assistant_chat_turn_count"]} total turn(s) '
        f'({stats["assistant_chat_branch_count"]} branch event(s), '
        f'{stats["assistant_chat_interrupted_or_failed_count"]} stopped/failed/interrupted)',
        f'- **Manual AI entries (attested by author):** {stats["manual_ai_count"]}',
        f'- **Recorded agent actions:** {stats["agent_action_count"]}',
        f'- **Currently linked conversations:** {len(conversations)}',
        f'- **External-chat attachments:** {len(external_chat_attachments)}',
    ])
    if stats['policy_refusal_count']:
        out.append(
            f'- **Policy refusals & activity-rule declines:** {stats["policy_refusal_count"]}'
        )
    if stats['work_note_pending_count']:
        out.append(
            f'- **Pending agent-dictated Work notes (unconfirmed):** {stats["work_note_pending_count"]}'
        )
    if stats['conversation_link_event_count']:
        out.append(f'- **Conversation link / unlink events:** {stats["conversation_link_event_count"]}')
    if redacted_manual_tools:
        out.append(f'- **Manual AI tools noted:** {", ".join(_md_inline(t) for t in redacted_manual_tools)}')
    if stats['named_agents']:
        out.append(f'- **Named agents recorded:** {", ".join(_md_inline(a) for a in stats["named_agents"])}')
    out.append('')

    if assistant_chats:
        out.extend([
            '### Project assistant chats (latest path summary)',
            '',
            'Each recorded project assistant chat appears below along its latest path; '
            'the complete record including all edited and regenerated branches appears in full in the detailed appendix.',
            '',
        ])
        for idx, chat in enumerate(assistant_chats, start=1):
            _render_markdown_assistant_chat(
                out,
                chat,
                index=idx,
                mode='latest_path',
                author_label=ctx.author_label,
                heading_level=4,
                entry_redactions=entry_redactions,
                withhold_content=withhold_content,
            )

    if pending_work_notes:
        out.extend(['### Unconfirmed agent-dictated Work notes (pending author confirmation)', ''])
        for note in pending_work_notes:
            if withhold_content:
                out.extend([
                    f'#### Pending Work note ({_md_inline(note["note_date"])})',
                    '',
                    f'- **Recorded (UTC):** {_md_inline(note["created_at"])}',
                    f'- **Content:** {_TAMPERED_ENTRY_WITHHELD_NOTICE}',
                    '',
                ])
                continue
            cat_display = _segments_to_text(_note_category_segments(note, entry_redactions))
            note_date_text = _apply_note_field_redactions(note, 'note_date', note['note_date'], entry_redactions)
            note_source = _apply_note_field_redactions(note, 'source', note['source'], entry_redactions)
            note_text = _apply_note_field_redactions(note, 'text', note['text'], entry_redactions)
            agent_name = note['dictated_by']['name'] if note.get('dictated_by') else 'Agent'
            out.extend([
                f'#### Pending Work note ({_md_inline(cat_display)} — {_md_inline(note_date_text)})',
                '',
                f'- **Attribution:** {_md_inline(note["attribution"])}',
                f'- **Dictated by:** Agent: {_md_inline(agent_name)}',
                f'- **Category:** {_md_inline(cat_display)}',
                f'- **Date:** {_md_inline(note_date_text)}',
            ])
            if note_source:
                out.append(f'- **Source / surface:** {_md_inline(note_source)}')
            out.extend([
                f'- **Note ID:** {_md_code_span(note["note_id"])}',
                '- **Dictated text (unconfirmed):**',
                '',
                _md_escaped_blockquote(note_text),
                '',
            ])

    if external_chat_attachments:
        out.extend(['### External-chat evidence attachments (AI assistance)', ''])
        for att in external_chat_attachments:
            _render_markdown_attachment(
                out,
                att,
                entry_redactions=entry_redactions,
                att_redactions=att_redactions,
                withhold_content=withhold_content,
            )

    if manual_ai_entries:
        out.extend(['### Manual AI entries (attested by author)', ''])
        for entry in manual_ai_entries:
            if withhold_content:
                out.extend([
                    f'#### Entry {entry.seq}: Manual AI entry ({_md_inline(entry.timestamp[:10])})',
                    '',
                    f'- **Recorded (UTC):** {_md_inline(entry.timestamp)}',
                    f'- **Content:** {_TAMPERED_ENTRY_WITHHELD_NOTICE}',
                    '',
                ])
                continue
            tool = _segments_to_text(_entry_detail_segments(entry, 'tool', _detail_str(entry.details, 'tool'), entry_redactions))
            event_date = _segments_to_text(
                _entry_detail_segments(entry, 'event_date', _detail_str(entry.details, 'event_date'), entry_redactions)
            )
            if isinstance(entry.details.get('description'), str) and entry.details['description'].strip():
                description = _segments_to_text(
                    _entry_detail_segments(entry, 'description', entry.details['description'], entry_redactions)
                )
            else:
                description = _segments_to_text(
                    _entry_summary_segments(entry, entry_redactions, detail_redacted_ids)
                )
            out.extend([
                f'#### Entry {entry.seq}: {_md_inline(tool or "Manual AI entry")} ({_md_inline(event_date or entry.timestamp[:10])})',
                '',
                f'- **Attestation:** {ATTESTATION_LABELS[entry.attestation]}',
                f'- **Date of AI use:** {_md_inline(event_date)}',
                f'- **AI tool or platform:** {_md_inline(tool)}',
                f'- **Recorded (UTC):** {_md_inline(entry.timestamp)}',
                f'- **Entered by:** {_md_inline(_actor_display(entry))}',
                '- **Description:**',
                '',
                _md_blockquote(description),
                '',
            ])

    if agent_entries:
        out.extend(['### Recorded agent actions', ''])
        for entry in agent_entries:
            if withhold_content:
                out.extend([
                    f'#### Entry {entry.seq}: {_md_inline(entry_type_label(entry.entry_type))} ({entry.timestamp})',
                    '',
                    f'- **Producer:** {_md_code_span(entry.producer)}',
                    f'- **Content:** {_TAMPERED_ENTRY_WITHHELD_NOTICE}',
                    '',
                ])
                continue
            rendered_summary = _segments_to_text(
                _entry_summary_segments(entry, entry_redactions, detail_redacted_ids)
            )
            out.extend([
                f'#### Entry {entry.seq}: {_md_inline(entry_type_label(entry.entry_type))} — {_md_inline(entry.actor.name)} ({entry.timestamp})',
                '',
                f'- **Actor:** {_md_inline(_actor_display(entry))}',
                f'- **Producer:** {_md_code_span(entry.producer)}',
                f'- **Attestation:** {ATTESTATION_LABELS[entry.attestation]}',
                f'- **Summary:** {_md_inline(rendered_summary)}',
            ])
            _append_md_entry_details(out, entry, entry_redactions)
            out.append('')

    if conversation_events:
        out.extend(['### Conversation link and unlink records', ''])
        for entry in conversation_events:
            if withhold_content:
                out.extend([
                    f'#### Entry {entry.seq}: {_md_inline(entry_type_label(entry.entry_type))} ({entry.timestamp})',
                    '',
                    f'- **Producer:** {_md_code_span(entry.producer)}',
                    f'- **Content:** {_TAMPERED_ENTRY_WITHHELD_NOTICE}',
                    '',
                ])
                continue
            rendered_summary = _segments_to_text(
                _entry_summary_segments(entry, entry_redactions, detail_redacted_ids)
            )
            out.extend([
                f'#### Entry {entry.seq}: {_md_inline(entry_type_label(entry.entry_type))} ({entry.timestamp})',
                '',
                f'- **Actor:** {_md_inline(_actor_display(entry))}',
                f'- **Producer:** {_md_code_span(entry.producer)}',
                f'- **Summary:** {_md_inline(rendered_summary)}',
            ])
            _append_md_entry_details(out, entry, entry_redactions, is_conv_entry=True)
            out.append('')

    if not ai_entries:
        out.extend([
            'No AI-assistance entries have been recorded in this chain.',
            '',
        ])

    latest_seal_entry: WorkRecordEntry | None = None
    latest_disc_entry: WorkRecordEntry | None = None
    for entry in entries:
        if (
            entry.entry_type == 'submission_seal'
            and isinstance(entry.details, dict)
            and isinstance(entry.details.get('disclosure_text'), str)
            and entry.details['disclosure_text'].strip()
        ):
            latest_seal_entry = entry
        elif (
            entry.entry_type == 'ai_disclosure_finalized'
            and isinstance(entry.details, dict)
            and isinstance(entry.details.get('disclosure_text'), str)
            and entry.details['disclosure_text'].strip()
        ):
            latest_disc_entry = entry

    if latest_seal_entry is not None or latest_disc_entry is not None:
        out.extend([
            '## Finalized AI disclosure statement',
            '',
        ])
        if latest_seal_entry is not None:
            out.extend([
                '### Sealed AI disclosure statement',
                '',
                f'- **Recorded entry:** sequence #{latest_seal_entry.seq}',
                f'- **Sealed (UTC):** {_md_inline(latest_seal_entry.timestamp)}',
            ])
            if withhold_content:
                out.extend([
                    f'- **Content:** {_TAMPERED_ENTRY_WITHHELD_NOTICE}',
                    '',
                ])
            else:
                raw_sub_id = str(latest_seal_entry.details.get('submission_id') or '').strip()
                if raw_sub_id:
                    sub_id_text = _segments_to_text(
                        _entry_detail_segments(latest_seal_entry, 'submission_id', raw_sub_id, entry_redactions)
                    )
                    out.append(f'- **Submission seal ID:** {_md_code_span(sub_id_text)}')
                raw_seal_disc = str(latest_seal_entry.details.get('disclosure_text') or '').strip()
                seal_disc_text = _segments_to_text(
                    _entry_detail_segments(latest_seal_entry, 'disclosure_text', raw_seal_disc, entry_redactions)
                )
                out.extend([
                    '',
                    _md_escaped_blockquote(seal_disc_text),
                    '',
                ])

        if latest_disc_entry is not None and (
            latest_seal_entry is None or latest_disc_entry.seq > latest_seal_entry.seq
        ):
            saved_md_heading = (
                '### Saved AI disclosure statement (unsealed)'
                if latest_seal_entry is None
                else '### Newer saved AI disclosure statement (unsealed — saved after latest Submission seal)'
            )
            saved_md_note = (
                'Saved by the author in Finish and submit; no Submission seal has been recorded yet.'
                if latest_seal_entry is None
                else 'Saved by the author after the latest Submission seal above and not yet resealed.'
            )
            out.extend([
                saved_md_heading,
                '',
                saved_md_note,
                '',
                f'- **Recorded entry:** sequence #{latest_disc_entry.seq}',
                f'- **Saved (UTC):** {_md_inline(latest_disc_entry.timestamp)}',
            ])
            if withhold_content:
                out.extend([
                    f'- **Content:** {_TAMPERED_ENTRY_WITHHELD_NOTICE}',
                    '',
                ])
            else:
                raw_disc_text = str(latest_disc_entry.details.get('disclosure_text') or '').strip()
                disc_text = _segments_to_text(
                    _entry_detail_segments(latest_disc_entry, 'disclosure_text', raw_disc_text, entry_redactions)
                )
                out.extend([
                    '',
                    _md_escaped_blockquote(disc_text),
                    '',
                ])

    if assistant_chats:
        out.extend([
            '## Project assistant chats (complete record, all branches)',
            '',
            'Every project assistant chat recorded live in this work record appears in full below, '
            'preserving every edited prompt, regenerated response, outgoing-text check event reference, '
            'and interrupted or failed request in chronological order.',
            '',
        ])
        for idx, chat in enumerate(assistant_chats, start=1):
            _render_markdown_assistant_chat(
                out,
                chat,
                index=idx,
                mode='all_branches',
                author_label=ctx.author_label,
                heading_level=3,
                entry_redactions=entry_redactions,
                withhold_content=withhold_content,
            )

    # Section 3: Linked agent conversations IN FULL (unexcerpted; visible redactions applied for export).
    out.extend([
        '## Linked agent conversations (full transcripts)',
        '',
        'Each currently linked conversation is included in full from its byte-identical private archive copy, '
        'with author prompts structurally separated from assistant responses and tool/system events. '
        'Unlinking a conversation records an unlink entry without deleting the archived copy.',
        '',
    ])
    if conversations:
        for idx, conv in enumerate(conversations, start=1):
            fmt_label = conversation_format_label(conv.format)
            if withhold_content:
                out.extend([
                    f'### Conversation {idx} ({_md_inline(fmt_label)})',
                    '',
                    f'- **Transcript format:** {_md_inline(fmt_label)}',
                    f'- **Content:** {_TAMPERED_TRANSCRIPT_WITHHELD_NOTICE}',
                    '',
                ])
                if conv.integrity_error:
                    out.extend([
                        f'> **Archive integrity warning:** {_TAMPERED_ARCHIVE_WITHHELD_NOTICE}',
                        '',
                    ])
                continue
            linked_entry_meta = (
                f'#{conv.linked_seq} ({_md_inline(conv.linked_at)}, {_md_inline(conv.linked_by)})'
                if conv.linked_at.strip()
                else f'#{conv.linked_seq} ({_md_inline(conv.linked_by)})'
            )
            conv_title = conv.title
            conv_cid_display = conv.conversation_id
            conv_source_path = conv.source_path
            conv_sha256 = conv.content_sha256
            conv_imported_at = conv.imported_at
            conv_session_id = conv.source_session_id
            conv_note = conv.link_note
            if conv.linked_entry_id:
                conv_title, _ = apply_redactions_to_text(
                    conv.title,
                    entry_redactions.get((conv.linked_entry_id, 'details.title'), []),
                )
                conv_cid_display, _ = apply_redactions_to_text(
                    conv.conversation_id,
                    entry_redactions.get((conv.linked_entry_id, 'details.conversation_id'), []),
                )
                if conv.source_path:
                    conv_source_path, _ = apply_redactions_to_text(
                        conv.source_path,
                        entry_redactions.get((conv.linked_entry_id, 'details.source_path'), []),
                    )
                if conv.content_sha256:
                    conv_sha256, _ = apply_redactions_to_text(
                        conv.content_sha256,
                        entry_redactions.get((conv.linked_entry_id, 'details.content_sha256'), []),
                    )
                if conv.imported_at:
                    conv_imported_at, _ = apply_redactions_to_text(
                        conv.imported_at,
                        entry_redactions.get((conv.linked_entry_id, 'details.imported_at'), []),
                    )
                if conv.source_session_id:
                    conv_session_id, _ = apply_redactions_to_text(
                        conv.source_session_id,
                        entry_redactions.get((conv.linked_entry_id, 'details.source_session_id'), []),
                    )
                if conv.link_note:
                    conv_note, _ = apply_redactions_to_text(
                        conv.link_note,
                        entry_redactions.get((conv.linked_entry_id, 'details.note'), []),
                    )
            out.extend([
                f'### Conversation {idx}: {_md_inline(conv_title)} ({_md_inline(fmt_label)})',
                '',
                f'- **Conversation ID:** {_md_code_span(conv_cid_display)}',
                f'- **Transcript format:** {_md_inline(fmt_label)}',
            ])
            _append_md_source_path(out, 'Original source path', conv_source_path)
            out.extend([
                f'- **Content SHA-256:** {_md_code_span(conv_sha256) if conv_sha256 else "Not recorded"}',
                f'- **Byte size:** {conv.byte_size:,} bytes',
                f'- **Imported (UTC):** {_md_inline(conv_imported_at) if conv_imported_at else "Not recorded"}',
                f'- **Linked in entry:** {linked_entry_meta}',
            ])
            if conv_session_id:
                out.append(f'- **Source session ID:** {_md_code_span(conv_session_id)}')
            if conv_note:
                out.append('- **Link note:**')
                out.append('')
                out.append(_md_verbatim_block(conv_note))
            if conv.integrity_error:
                out.extend([
                    '',
                    f'> **Archive integrity warning:** {_md_inline(conv.integrity_error)}',
                    '',
                ])
                continue
            if conv.parsed is not None:
                parsed = conv.parsed
                if parsed.model:
                    out.append(f'- **Model noted in log:** {_md_inline(parsed.model)}')
                out.append(f'- **Transcript records:** {_transcript_records_summary(parsed)}')
                out.append('')
                if parsed.turns:
                    for turn in parsed.turns:
                        heading = _turn_heading_text(turn, ctx.author_label)
                        time_suffix = f' — {_md_inline(turn.timestamp)}' if turn.timestamp else ''
                        out.extend([
                            f'#### {_md_inline(heading)} (Line {turn.line_number}{time_suffix})',
                            '',
                            f'- **Speaker role:** {_md_inline(_speaker_role_badge(turn.speaker_role, ctx.author_label, turn.speaker_label))}',
                            f'- **Record type:** {_md_code_span(turn.record_type)}',
                        ])
                        if turn.timestamp:
                            out.append(f'- **Timestamp:** {_md_inline(turn.timestamp)}')
                        if turn.has_escaped_surrogates:
                            out.append(
                                '- **Encoding note:** Lone UTF-16 surrogates escaped for UTF-8 export '
                                '(original bytes preserved in archive).'
                            )
                        if turn.text:
                            redacted_text, _ = apply_redactions_to_text(
                                turn.text,
                                turn_redactions.get((conv.conversation_id, turn.index, 'text'), []),
                            )
                            out.extend(['', _md_verbatim_block(redacted_text)])
                        if turn.thinking:
                            redacted_thinking, _ = apply_redactions_to_text(
                                turn.thinking,
                                turn_redactions.get((conv.conversation_id, turn.index, 'thinking'), []),
                            )
                            out.extend([
                                '',
                                '**Model reasoning / thinking:**',
                                '',
                                _md_verbatim_block(redacted_thinking),
                            ])
                        if turn.tool_calls:
                            out.extend(['', '**Tool calls:**', ''])
                            for call_idx, call in enumerate(turn.tool_calls):
                                call_name = str(call.get('name') or 'tool')
                                call_id = str(call.get('call_id') or '')
                                id_part = f' ({_md_code_span(call_id)})' if call_id else ''
                                out.append(f'- {_md_code_span(call_name)}{id_part}')
                                if 'args' in call and call['args'] is not None:
                                    raw_args = _format_tool_call_args(call['args'])
                                    redacted_args, _ = apply_redactions_to_text(
                                        raw_args,
                                        turn_redactions.get(
                                            (conv.conversation_id, turn.index, f'tool_call.{call_idx}.args'),
                                            [],
                                        ),
                                    )
                                    out.append('')
                                    out.append(_md_verbatim_block(redacted_args))
                        if turn.media:
                            out.extend(['', '**Attached media references:**', ''])
                            for item in turn.media:
                                mime = item.get('mime_type', '')
                                uri = item.get('uri', '')
                                out.append(
                                    f'- {_md_code_span(mime or "media")}: {_md_code_span(uri or "(no uri)")}'
                                )
                        out.append('')
                else:
                    out.extend([
                        'No conversational turns were present in this transcript (all lines were runtime metadata/telemetry or deduplicated mirror records preserved in the archived file).',
                        '',
                    ])
            else:
                out.append('')
    else:
        if conversation_events:
            out.extend([
                'No agent conversations are currently linked to this project. '
                'Previously linked conversations remain preserved in private archive storage and appear in the timeline below.',
                '',
            ])
        else:
            out.extend([
                'No agent conversations are currently linked to this project.',
                '',
            ])

    # Section 4: Complete evidence timeline appendix.
    out.extend([
        '## Complete evidence timeline',
        '',
    ])
    if entries:
        for entry in entries:
            if withhold_content:
                out.extend([
                    f'### Entry {entry.seq}: {_md_inline(entry_type_label(entry.entry_type))}',
                    '',
                    f'- **Sequence:** #{entry.seq}',
                    f'- **Entry ID:** {_md_code_span(entry.entry_id)}',
                    f'- **Recorded (UTC):** {_md_inline(entry.timestamp)}',
                    f'- **Section:** {CATEGORY_LABELS[entry.category]}',
                    f'- **Producer:** {_md_code_span(entry.producer)}',
                    f'- **Content:** {_TAMPERED_ENTRY_WITHHELD_NOTICE}',
                    f'- **Previous hash:** {_md_code_span(entry.prev_hash)}',
                    f'- **Content hash:** {_md_code_span(entry.content_hash)}',
                    '',
                ])
                continue
            rendered_summary = _segments_to_text(
                _entry_summary_segments(entry, entry_redactions, detail_redacted_ids)
            )
            out.extend([
                f'### Entry {entry.seq}: {_md_inline(entry_type_label(entry.entry_type))} — {_md_inline(_actor_display(entry))}',
                '',
                f'- **Sequence:** #{entry.seq}',
                f'- **Entry ID:** {_md_code_span(entry.entry_id)}',
                f'- **Recorded (UTC):** {_md_inline(entry.timestamp)}',
                f'- **Section:** {CATEGORY_LABELS[entry.category]}',
                f'- **Actor:** {_md_inline(_actor_display(entry))}',
                f'- **Attestation:** {ATTESTATION_LABELS[entry.attestation]}',
                f'- **Producer:** {_md_code_span(entry.producer)}',
                f'- **Summary:** {_md_inline(rendered_summary)}',
            ])
            is_conv_entry = entry.entry_type in ('conversation_linked', 'conversation_unlinked')
            _append_md_entry_details(out, entry, entry_redactions, is_conv_entry=is_conv_entry)
            out.extend([
                f'- **Previous hash:** {_md_code_span(entry.prev_hash)}',
                f'- **Content hash:** {_md_code_span(entry.content_hash)}',
                '',
            ])
    else:
        out.extend([
            'No entries have been recorded in this chain yet.',
            '',
        ])

    # Section 5: Integrity and verification.
    out.extend([
        '## Integrity and verification',
        '',
        f'- **Status:** {_verification_label(verification)}',
        f'- **Entry count:** {verification.entry_count}',
        f'- **Head sequence:** #{verification.head_seq}',
        f'- **Head SHA-256 hash:** {_md_code_span(verification.head_hash)}',
        '- **Chain method:** Append-only SHA-256 hash chain over canonical JSON with head checkpoint and archived conversation SHA-256 verification.',
        '',
    ])
    if verification.issues:
        out.extend(['### Detected integrity issues', ''])
        for issue in verification.issues:
            loc = f' (line {issue.line})' if issue.line is not None else ''
            msg = (
                _scrub_tampered_diagnostic_message(issue.message, known_conv_ids)
                if withhold_content
                else issue.message
            )
            out.append(f'- {_md_code_span(issue.code)}{loc}: {_md_inline(msg)}')
        out.append('')

    return '\n'.join(out)


_HTML_STYLES = """\
:root {
  --bg: #fbfaf7;
  --surface: #ffffff;
  --ink: #1b1a18;
  --muted: #4b4740;
  --line: #cfc8bc;
  --accent: #0e5a63;
  --warn-bg: #fff3f1;
  --warn-border: #9f2d20;
  --warn-ink: #6e1a11;
  --badge-bg: #eef3f3;
  --focus: #0a58ca;
  --user-bg: #edf5f6;
  --user-border: #0e5a63;
  --user-badge-bg: #0e5a63;
  --user-badge-ink: #ffffff;
  --assistant-bg: #f7f4ee;
  --assistant-border: #6b5335;
  --assistant-badge-bg: #ebe3d5;
  --assistant-badge-ink: #1b1a18;
  --tool-bg: #f3f1f7;
  --tool-border: #4f4668;
  --tool-badge-bg: #e6e2f0;
  --tool-badge-ink: #1b1a18;
  --system-bg: #f3f3f1;
  --system-border: #595954;
  --system-badge-bg: #e6e6e1;
  --system-badge-ink: #1b1a18;
  --redact-bg: #f6e7c8;
  --redact-border: #8a4b08;
  --redact-ink: #4a2400;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #151618;
    --surface: #1e2024;
    --ink: #f3f1eb;
    --muted: #c2bdb2;
    --line: #444850;
    --accent: #7fd4dd;
    --warn-bg: #351816;
    --warn-border: #f08a7e;
    --warn-ink: #ffd8d4;
    --badge-bg: #263135;
    --focus: #8ac4ff;
    --user-bg: #162a2e;
    --user-border: #7fd4dd;
    --user-badge-bg: #7fd4dd;
    --user-badge-ink: #101618;
    --assistant-bg: #24211c;
    --assistant-border: #d7ba92;
    --assistant-badge-bg: #383126;
    --assistant-badge-ink: #f3f1eb;
    --tool-bg: #22202b;
    --tool-border: #c0b1eb;
    --tool-badge-bg: #342f45;
    --tool-badge-ink: #f3f1eb;
    --system-bg: #222326;
    --system-border: #a5a8ad;
    --system-badge-bg: #323438;
    --system-badge-ink: #f3f1eb;
    --redact-bg: #3b2a0e;
    --redact-border: #f0b860;
    --redact-ink: #ffe7bf;
  }
}
* { box-sizing: border-box; }
html { font-size: 100%; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  line-height: 1.6;
  overflow-wrap: anywhere;
}
.skip-link {
  position: absolute;
  left: -9999px;
  top: 0.5rem;
  background: var(--surface);
  color: var(--ink);
  border: 2px solid var(--focus);
  padding: 0.5rem 0.9rem;
  text-decoration: none;
  font-weight: 600;
}
.skip-link:focus {
  left: 0.5rem;
  z-index: 100;
}
a { color: var(--accent); text-underline-offset: 0.18em; }
a:focus-visible, main:focus-visible, h2:focus-visible {
  outline: 3px solid var(--focus);
  outline-offset: 3px;
}
header, nav, main, footer {
  max-width: 54rem;
  margin: 0 auto;
  padding: 1.25rem 1.25rem;
}
header { border-bottom: 2px solid var(--line); }
nav { border-bottom: 1px solid var(--line); padding-top: 0.75rem; padding-bottom: 0.75rem; }
nav ul {
  list-style: none;
  padding: 0;
  margin: 0;
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem 1.25rem;
}
main > section {
  margin: 2rem 0;
  padding-top: 1.25rem;
  border-top: 2px solid var(--line);
}
main > section:first-child { border-top: 0; margin-top: 0.5rem; padding-top: 0; }
h1 { font-size: 1.85rem; line-height: 1.25; margin: 0 0 0.75rem; }
h2 { font-size: 1.45rem; line-height: 1.3; margin: 0 0 0.65rem; }
h3 { font-size: 1.15rem; line-height: 1.35; margin: 1.1rem 0 0.45rem; }
h4 { font-size: 1.02rem; line-height: 1.35; margin: 0.75rem 0 0.35rem; }
.scope-note, .muted { color: var(--muted); }
.alert-banner {
  margin: 1rem 0;
  padding: 0.9rem 1rem;
  background: var(--warn-bg);
  color: var(--warn-ink);
  border: 1px solid var(--warn-border);
  border-left: 4px solid var(--warn-border);
}
.policy-box {
  margin: 1rem 0;
  padding: 0.85rem 1rem;
  background: var(--surface);
  border: 1px solid var(--line);
  border-left: 4px solid var(--accent);
}
.redaction-notice {
  margin: 1rem 0;
  padding: 0.9rem 1rem;
  background: var(--redact-bg);
  color: var(--redact-ink);
  border: 1px solid var(--redact-border);
  border-left: 4px solid var(--redact-border);
}
.redaction-notice h2 {
  font-size: 1.08rem;
  margin: 0 0 0.4rem;
}
.redaction-notice ul {
  margin: 0.5rem 0 0;
  padding-left: 1.25rem;
}
.redaction-marker {
  display: inline;
  padding: 0.04rem 0.3rem;
  border: 1px solid var(--redact-border);
  border-radius: 3px;
  background: var(--redact-bg);
  color: var(--redact-ink);
  font-weight: 600;
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
}
.multiline { white-space: pre-wrap; margin: 0.25rem 0 0; }
dl.meta-list {
  display: grid;
  grid-template-columns: minmax(10rem, 15rem) minmax(0, 1fr);
  gap: 0.35rem 1rem;
  margin: 0.75rem 0;
}
dl.meta-list dt { font-weight: 600; }
dl.meta-list dd { margin: 0; min-width: 0; }
ol.entry-list,
ol.conversation-list,
ol.transcript-turns {
  list-style: none;
  padding: 0;
  margin: 1rem 0;
}
ol.entry-list > li + li { margin-top: 1rem; }
ol.conversation-list > li + li { margin-top: 1.75rem; }
ol.transcript-turns > li + li { margin-top: 0.9rem; }
article.entry-card,
article.conversation-card {
  padding: 0.95rem 1.1rem;
  background: var(--surface);
  border: 1px solid var(--line);
  border-left: 4px solid var(--accent);
}
article.transcript-turn {
  padding: 0.85rem 1rem;
  border-radius: 4px;
}
article.transcript-turn--user {
  background: var(--user-bg);
  border: 1px solid var(--user-border);
  border-left: 6px solid var(--user-border);
  margin-right: 1.5rem;
}
article.transcript-turn--assistant {
  background: var(--assistant-bg);
  border: 1px solid var(--line);
  border-left: 4px solid var(--assistant-border);
  margin-left: 1.5rem;
}
article.transcript-turn--tool {
  background: var(--tool-bg);
  border: 1px dashed var(--tool-border);
  border-left: 4px solid var(--tool-border);
  margin-left: 1.5rem;
}
article.transcript-turn--system {
  background: var(--system-bg);
  border: 1px solid var(--line);
  border-left: 4px solid var(--system-border);
}
.turn-heading {
  margin: 0 0 0.35rem;
}
.turn-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.35rem 0.75rem;
  font-size: 0.88rem;
  color: var(--muted);
  margin-bottom: 0.55rem;
}
.speaker-badge {
  display: inline-block;
  padding: 0.12rem 0.55rem;
  border-radius: 3px;
  font-size: 0.84rem;
  font-weight: 700;
  letter-spacing: 0.01em;
}
.speaker-badge--user {
  background: var(--user-badge-bg);
  color: var(--user-badge-ink);
  border: 1px solid var(--user-border);
}
.speaker-badge--assistant {
  background: var(--assistant-badge-bg);
  color: var(--assistant-badge-ink);
  border: 1px solid var(--assistant-border);
}
.speaker-badge--tool {
  background: var(--tool-badge-bg);
  color: var(--tool-badge-ink);
  border: 1px solid var(--tool-border);
}
.speaker-badge--system {
  background: var(--system-badge-bg);
  color: var(--system-badge-ink);
  border: 1px solid var(--system-border);
}
.turn-text {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  margin: 0.35rem 0 0;
}
.turn-subblock {
  margin-top: 0.75rem;
  padding-top: 0.55rem;
  border-top: 1px solid var(--line);
}
.turn-sublabel {
  margin: 0 0 0.35rem;
  font-size: 0.92rem;
}
.turn-tool-list {
  margin: 0.35rem 0 0;
  padding-left: 1.25rem;
}
.turn-tool-args,
.attachment-content {
  margin: 0.35rem 0 0.5rem;
  padding: 0.55rem 0.7rem;
  background: var(--surface);
  border: 1px solid var(--line);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  word-break: break-word;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.86rem;
  max-width: 100%;
}
.badge-row {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem 0.65rem;
  margin: 0.35rem 0 0.6rem;
}
.badge {
  display: inline-block;
  padding: 0.1rem 0.5rem;
  border: 1px solid var(--line);
  border-radius: 3px;
  background: var(--badge-bg);
  font-size: 0.85rem;
  font-weight: 600;
}
code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.9em;
  white-space: pre-wrap;
  word-break: break-all;
}
footer {
  border-top: 2px solid var(--line);
  color: var(--muted);
  font-size: 0.9rem;
  margin-top: 2rem;
}
@media (max-width: 40rem) {
  dl.meta-list { display: block; }
  dl.meta-list dt { margin-top: 0.5rem; }
  article.transcript-turn--user,
  article.transcript-turn--assistant,
  article.transcript-turn--tool {
    margin-left: 0;
    margin-right: 0;
  }
}
@media (prefers-reduced-motion: reduce) {
  * { scroll-behavior: auto !important; transition: none !important; animation: none !important; }
}
@media (forced-colors: active) {
  .badge,
  .speaker-badge,
  .redaction-marker,
  .redaction-notice,
  article.entry-card,
  article.conversation-card,
  article.transcript-turn,
  .alert-banner,
  .policy-box {
    border: 1px solid CanvasText;
  }
  .redaction-marker,
  .redaction-notice {
    background: Canvas;
    color: CanvasText;
  }
  article.transcript-turn--user {
    border-left: 6px solid Highlight;
  }
}
@media print {
  :root {
    color-scheme: light;
    --bg: #ffffff;
    --surface: #ffffff;
    --ink: #000000;
    --muted: #333333;
    --line: #666666;
    --accent: #000000;
    --warn-bg: #ffffff;
    --warn-border: #000000;
    --warn-ink: #000000;
    --badge-bg: #f2f2f2;
    --focus: #000000;
    --user-bg: #ffffff;
    --user-border: #000000;
    --user-badge-bg: #e6e6e6;
    --user-badge-ink: #000000;
    --assistant-bg: #ffffff;
    --assistant-border: #444444;
    --assistant-badge-bg: #eeeeee;
    --assistant-badge-ink: #000000;
    --tool-bg: #ffffff;
    --tool-border: #555555;
    --tool-badge-bg: #f2f2f2;
    --tool-badge-ink: #000000;
    --system-bg: #ffffff;
    --system-border: #555555;
    --system-badge-bg: #f2f2f2;
    --system-badge-ink: #000000;
    --redact-bg: #f2f2f2;
    --redact-border: #000000;
    --redact-ink: #000000;
  }
  .skip-link, nav { display: none !important; }
  body { background: #ffffff; color: #000000; }
  .speaker-badge--user {
    border: 2px solid #000000;
  }
  dl.meta-list { display: block; }
  dl.meta-list dt { margin-top: 0.35rem; }
  article.transcript-turn--user,
  article.transcript-turn--assistant,
  article.transcript-turn--tool {
    margin-left: 0;
    margin-right: 0;
  }
  article.entry-card, .policy-box, .alert-banner, .redaction-notice {
    background: #ffffff;
    color: #000000;
    border: 1px solid #666666;
    break-inside: avoid;
  }
  .redaction-notice {
    border: 1px solid #000000;
    border-left: 4px solid #000000;
  }
  .redaction-marker {
    background: #f2f2f2;
    color: #000000;
    border: 1px solid #000000;
  }
  article.conversation-card {
    background: #ffffff;
    border: 1px solid #666666;
  }
  article.transcript-turn {
    background: #ffffff;
    border: 1px solid #666666;
  }
  article.transcript-turn--user {
    border-left: 6px solid #000000;
  }
  article.transcript-turn--assistant {
    border-left: 4px solid #444444;
  }
}
"""


class _TrustedHtml:
    """Explicit marker for internally escaped HTML fragments so untrusted text is always escaped."""

    __slots__ = ('html',)

    def __init__(self, html: str):
        self.html = html


def _esc(value: str) -> str:
    return escape(value, quote=True)


def _html_time(value: str) -> _TrustedHtml:
    escaped = _esc(value)
    return _TrustedHtml(f'<time datetime="{escaped}">{escaped}</time>')


def _html_code(value: str) -> _TrustedHtml:
    return _TrustedHtml(f'<code>{_esc(value)}</code>')


def _html_segments(segments: Sequence[RedactedSegment]) -> _TrustedHtml:
    """Render plain-text and visible-redaction segments with complete HTML escaping."""
    parts: list[str] = []
    for seg in segments:
        if seg.kind == 'redaction':
            ids_attr = ','.join(seg.redaction_ids)
            parts.append(
                f'<span class="redaction-marker" data-redaction-ids="{_esc(ids_attr)}">{_esc(seg.text)}</span>'
            )
        else:
            parts.append(_esc(seg.text))
    return _TrustedHtml(''.join(parts))


def _html_value_from_segments(segments: Sequence[RedactedSegment]) -> _TrustedHtml:
    rendered = _html_segments(segments)
    if any('\n' in seg.text for seg in segments if seg.kind == 'text'):
        return _TrustedHtml(f'<p class="multiline">{rendered.html}</p>')
    return rendered


def _html_code_segments(segments: Sequence[RedactedSegment]) -> _TrustedHtml:
    parts: list[str] = []
    for seg in segments:
        if seg.kind == 'redaction':
            ids_attr = ','.join(seg.redaction_ids)
            parts.append(
                f'<span class="redaction-marker" data-redaction-ids="{_esc(ids_attr)}">{_esc(seg.text)}</span>'
            )
        elif seg.text:
            parts.append(f'<code>{_esc(seg.text)}</code>')
    return _TrustedHtml(''.join(parts))


def _has_redaction_segment(segments: Sequence[RedactedSegment]) -> bool:
    return any(seg.kind == 'redaction' for seg in segments)


def _html_dl(pairs: list[tuple[str, str | _TrustedHtml]]) -> str:
    rows: list[str] = ['<dl class="meta-list">']
    for label, value in pairs:
        if isinstance(value, _TrustedHtml):
            rendered = value.html
        elif '\n' in value:
            rendered = f'<p class="multiline">{_esc(value)}</p>'
        else:
            rendered = _esc(value)
        rows.append(f'<dt>{_esc(label)}</dt><dd>{rendered}</dd>')
    rows.append('</dl>')
    return '\n'.join(rows)


def _render_html_entry(
    entry: WorkRecordEntry,
    *,
    heading_level: int,
    anchor_id: str | None = None,
    include_hashes: bool = False,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]] | None = None,
    detail_redacted_ids: frozenset[str] | None = None,
    withhold_content: bool = False,
    redacted_entry_ids: Mapping[str, list[str]] | None = None,
) -> str:
    entry_map = entry_redactions or {}
    tag = f'h{heading_level}'
    heading_id = f'{anchor_id}-heading' if anchor_id else ''
    heading_attr = f' id="{_esc(heading_id)}"' if heading_id else ''
    article_attr = f' aria-labelledby="{_esc(heading_id)}"' if heading_id else ''
    li_attr = f' id="{_esc(anchor_id)}"' if anchor_id else ''

    if withhold_content:
        heading_html = _esc(f'Entry {entry.seq}: {entry_type_label(entry.entry_type)}')
        badges = [CATEGORY_LABELS[entry.category]]
        pairs: list[tuple[str, str | _TrustedHtml]] = [
            ('Sequence', f'#{entry.seq}'),
            ('Recorded (UTC)', _html_time(entry.timestamp)),
            ('Producer', _html_code(entry.producer)),
            ('Content', _TAMPERED_ENTRY_WITHHELD_NOTICE),
        ]
        if include_hashes:
            pairs.append(('Entry ID', _html_code(entry.entry_id)))
            pairs.append(('Previous hash', _html_code(entry.prev_hash)))
            pairs.append(('Content hash', _html_code(entry.content_hash)))
        badge_html = ''.join(f'<span class="badge">{_esc(b)}</span>' for b in badges)
        return (
            f'<li{li_attr}><article class="entry-card"{article_attr}>'
            f'<{tag}{heading_attr}>{heading_html}</{tag}>'
            f'<div class="badge-row">{badge_html}</div>'
            f'{_html_dl(pairs)}'
            '</article></li>'
        )

    if entry.entry_type == 'manual_ai_entry':
        raw_tool = _detail_str(entry.details, 'tool', 'Manual AI entry')
        raw_date = _detail_str(entry.details, 'event_date')
        tool_segs = _entry_detail_segments(entry, 'tool', raw_tool, entry_map)
        date_segs = _entry_detail_segments(entry, 'event_date', raw_date, entry_map) if raw_date else []
        heading_parts: list[RedactedSegment] = [
            RedactedSegment(kind='text', text=f'Entry {entry.seq}: '),
            *(tool_segs or [RedactedSegment(kind='text', text='Manual AI entry')]),
        ]
        if date_segs:
            heading_parts.extend([
                RedactedSegment(kind='text', text=' ('),
                *date_segs,
                RedactedSegment(kind='text', text=')'),
            ])
        heading_html = _html_segments(heading_parts).html
    elif entry.actor.kind == 'agent':
        heading_html = _esc(f'Entry {entry.seq}: {entry_type_label(entry.entry_type)} — {entry.actor.name}')
    else:
        heading_html = _esc(f'Entry {entry.seq}: {entry_type_label(entry.entry_type)} — {_actor_display(entry)}')

    badges = [
        CATEGORY_LABELS[entry.category],
        _actor_display(entry),
    ]
    if entry.entry_type == 'manual_ai_entry':
        badges.append('Manual AI entry — attested by author')
    elif entry.attestation == 'user_attested':
        badges.append('Attested by author')

    summary_segs = _entry_summary_segments(entry, entry_map, detail_redacted_ids)
    pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('Sequence', f'#{entry.seq}'),
        ('Recorded (UTC)', _html_time(entry.timestamp)),
        ('Actor', _actor_display(entry)),
        ('Attestation', ATTESTATION_LABELS[entry.attestation]),
        ('Producer', _html_code(entry.producer)),
        ('Summary', _html_value_from_segments(summary_segs)),
    ]

    code_detail_keys = {
        'conversation_id',
        'content_sha256',
        'source_path',
        'archive_relpath',
        'source_session_id',
        'redaction_id',
        'entry_id',
        'span_sha256',
        'field',
        'export_scope',
        'pass_id',
        'snapshot_id',
        'edit_id',
        'comment_id',
        'attachment_id',
        'current_sha256',
        'extracted_text_sha256',
    }
    time_detail_keys = {'event_date', 'imported_at', 'captured_at', 'snapshot_date'}
    for key, label, val in _detail_pairs(entry):
        raw_val = entry.details.get(key)
        detail_segs = _entry_detail_segments(
            entry,
            key,
            val,
            entry_map,
            redacted_entry_ids=redacted_entry_ids,
        )
        if _has_redaction_segment(detail_segs):
            if key in code_detail_keys:
                pairs.append((label, _html_code_segments(detail_segs)))
            else:
                pairs.append((label, _html_value_from_segments(detail_segs)))
        elif key in time_detail_keys and isinstance(raw_val, str) and raw_val.strip():
            pairs.append((label, _html_time(raw_val.strip())))
        elif key in code_detail_keys and isinstance(raw_val, str) and raw_val.strip():
            pairs.append((label, _html_code(raw_val if key == 'source_path' else raw_val.strip())))
        else:
            pairs.append((label, _segments_to_text(detail_segs) if detail_segs else val))

    if include_hashes:
        pairs.append(('Entry ID', _html_code(entry.entry_id)))
        pairs.append(('Previous hash', _html_code(entry.prev_hash)))
        pairs.append(('Content hash', _html_code(entry.content_hash)))

    badge_html = ''.join(f'<span class="badge">{_esc(b)}</span>' for b in badges)
    return (
        f'<li{li_attr}><article class="entry-card"{article_attr}>'
        f'<{tag}{heading_attr}>{heading_html}</{tag}>'
        f'<div class="badge-row">{badge_html}</div>'
        f'{_html_dl(pairs)}'
        '</article></li>'
    )


def _render_html_turn(
    turn: ConversationTurn,
    *,
    conversation_id: str,
    conv_index: int,
    author_label: str,
    turn_redactions: dict[tuple[str, int, str], list[ActiveRedaction]] | None = None,
) -> str:
    turn_map = turn_redactions or {}
    turn_id = f'conv-{conv_index}-turn-{turn.index}'
    heading_id = f'{turn_id}-heading'
    role = turn.speaker_role if turn.speaker_role in ('user', 'assistant', 'tool', 'system') else 'system'
    heading_text = _turn_heading_text(turn, author_label)
    role_badge = _speaker_role_badge(role, author_label, turn.speaker_label)

    meta_parts: list[str] = [
        f'<span class="speaker-badge speaker-badge--{_esc(role)}">{_esc(role_badge)}</span>',
        f'<span>Line {turn.line_number}</span>',
        f'<code>{_esc(turn.record_type)}</code>',
    ]
    if turn.timestamp.strip():
        meta_parts.append(_html_time(turn.timestamp.strip()).html)

    body_parts: list[str] = []
    if turn.text:
        text_segs, _ = apply_redactions_to_segments(
            turn.text,
            turn_map.get((conversation_id, turn.index, 'text'), []),
        )
        body_parts.append(f'<div class="turn-text">{_html_segments(text_segs).html}</div>')
    if turn.thinking:
        thinking_segs, _ = apply_redactions_to_segments(
            turn.thinking,
            turn_map.get((conversation_id, turn.index, 'thinking'), []),
        )
        body_parts.append(
            '<div class="turn-subblock">'
            '<p class="turn-sublabel"><strong>Model reasoning / thinking</strong></p>'
            f'<div class="turn-text">{_html_segments(thinking_segs).html}</div>'
            '</div>'
        )
    if turn.tool_calls:
        call_items: list[str] = []
        for call_idx, call in enumerate(turn.tool_calls):
            call_name = str(call.get('name') or 'tool')
            call_id = str(call.get('call_id') or '')
            id_html = f' (<code>{_esc(call_id)}</code>)' if call_id else ''
            args_html = ''
            if 'args' in call and call['args'] is not None:
                args_segs, _ = apply_redactions_to_segments(
                    _format_tool_call_args(call['args']),
                    turn_map.get((conversation_id, turn.index, f'tool_call.{call_idx}.args'), []),
                )
                args_html = f'<pre class="turn-tool-args">{_html_segments(args_segs).html}</pre>'
            call_items.append(f'<li><code>{_esc(call_name)}</code>{id_html}{args_html}</li>')
        body_parts.append(
            '<div class="turn-subblock">'
            '<p class="turn-sublabel"><strong>Tool calls</strong></p>'
            f'<ul class="turn-tool-list">{"".join(call_items)}</ul>'
            '</div>'
        )
    if turn.media:
        media_items = ''.join(
            f'<li><code>{_esc(item.get("mime_type") or "media")}</code>: '
            f'<code>{_esc(item.get("uri") or "(no uri)")}</code></li>'
            for item in turn.media
        )
        body_parts.append(
            '<div class="turn-subblock">'
            '<p class="turn-sublabel"><strong>Attached media references</strong></p>'
            f'<ul class="turn-tool-list">{media_items}</ul>'
            '</div>'
        )
    if turn.has_escaped_surrogates:
        body_parts.append(
            '<p class="scope-note">Lone UTF-16 surrogates escaped for UTF-8 export '
            '(original bytes preserved in archive).</p>'
        )
    if turn.truncated_fields:
        fields_html = ', '.join(f'<code>{_esc(field)}</code>' for field in turn.truncated_fields)
        body_parts.append(
            f'<p class="scope-note">Source transcript marked truncated fields on this step: {fields_html}</p>'
        )
    if not body_parts:
        body_parts.append('<p class="muted">(Empty step content in source log.)</p>')

    return (
        f'<li id="{_esc(turn_id)}">'
        f'<article class="transcript-turn transcript-turn--{_esc(role)}" '
        f'data-speaker-role="{_esc(role)}" aria-labelledby="{_esc(heading_id)}">'
        f'<h4 id="{_esc(heading_id)}" class="turn-heading">{_esc(heading_text)}</h4>'
        f'<div class="turn-meta">{"".join(meta_parts)}</div>'
        f'<div class="turn-body">{"".join(body_parts)}</div>'
        '</article></li>'
    )


def _render_html_conversation(
    conv: LinkedConversationExport,
    *,
    index: int,
    author_label: str,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]] | None = None,
    turn_redactions: dict[tuple[str, int, str], list[ActiveRedaction]] | None = None,
    withhold_content: bool = False,
) -> str:
    entry_map = entry_redactions or {}
    conv_anchor = f'linked-conversation-{index}'
    heading_id = f'{conv_anchor}-heading'
    fmt_label = conversation_format_label(conv.format)

    if withhold_content:
        heading_html = _esc(f'Conversation {index} ({fmt_label})')
        badges = [fmt_label]
        if conv.integrity_error:
            badges.append('Archive integrity warning')
        pairs: list[tuple[str, str | _TrustedHtml]] = [
            ('Transcript format', fmt_label),
            ('Content', _TAMPERED_TRANSCRIPT_WITHHELD_NOTICE),
        ]
        transcript_html = ''
        if conv.integrity_error:
            transcript_html = (
                '<div class="alert-banner" role="alert">'
                f'<strong>Archive integrity warning:</strong> {_esc(_TAMPERED_ARCHIVE_WITHHELD_NOTICE)}'
                '</div>'
            )
        badge_html = ''.join(f'<span class="badge">{_esc(b)}</span>' for b in badges)
        return (
            f'<li id="{_esc(conv_anchor)}">'
            f'<article class="conversation-card" aria-labelledby="{_esc(heading_id)}">'
            f'<h3 id="{_esc(heading_id)}">{heading_html}</h3>'
            f'<div class="badge-row">{badge_html}</div>'
            f'{_html_dl(pairs)}'
            f'{transcript_html}'
            '</article></li>'
        )

    title_segs, _ = apply_redactions_to_segments(
        conv.title,
        entry_map.get((conv.linked_entry_id, 'details.title'), []) if conv.linked_entry_id else [],
    )
    title_plain = _segments_to_text(title_segs) or conv.title
    heading_html = _html_segments([
        RedactedSegment(kind='text', text=f'Conversation {index}: '),
        *(title_segs or [RedactedSegment(kind='text', text=conv.title)]),
        RedactedSegment(kind='text', text=f' ({fmt_label})'),
    ]).html

    badges = [fmt_label]
    if conv.integrity_error:
        badges.append('Archive integrity warning')
    elif conv.parsed is not None:
        author_prompt_count, uncertain_user_count = _user_prompt_counts(conv.parsed)
        badges.append(
            f'{author_prompt_count} '
            f'{"author prompt" if author_prompt_count == 1 else "author prompts"}'
        )
        if uncertain_user_count > 0:
            badges.append(
                f'{uncertain_user_count} '
                f'{"uncertain user-role message" if uncertain_user_count == 1 else "uncertain user-role messages"}'
            )
        badges.append(
            f'{conv.parsed.assistant_response_count} '
            f'{"assistant response" if conv.parsed.assistant_response_count == 1 else "assistant responses"}'
        )

    linked_display: str | _TrustedHtml
    if conv.linked_at.strip():
        linked_display = _TrustedHtml(
            f'#{conv.linked_seq} ({_html_time(conv.linked_at.strip()).html}, {_esc(conv.linked_by)})'
        )
    else:
        linked_display = f'#{conv.linked_seq} ({conv.linked_by})'

    def _conv_code_value(raw_val: str, detail_key: str, *, empty_label: str = 'Not recorded') -> str | _TrustedHtml:
        if not raw_val.strip():
            return empty_label
        reds = entry_map.get((conv.linked_entry_id, f'details.{detail_key}'), []) if conv.linked_entry_id else []
        segs, _ = apply_redactions_to_segments(raw_val, reds)
        if _has_redaction_segment(segs):
            return _html_code_segments(segs)
        return _html_code(raw_val)

    def _conv_time_value(raw_val: str, detail_key: str) -> str | _TrustedHtml:
        if not raw_val.strip():
            return 'Not recorded'
        reds = entry_map.get((conv.linked_entry_id, f'details.{detail_key}'), []) if conv.linked_entry_id else []
        segs, _ = apply_redactions_to_segments(raw_val, reds)
        if _has_redaction_segment(segs):
            return _html_value_from_segments(segs)
        return _html_time(raw_val.strip())

    pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('Conversation ID', _conv_code_value(conv.conversation_id, 'conversation_id', empty_label='')),
        ('Transcript format', fmt_label),
        ('Original source path', _conv_code_value(conv.source_path, 'source_path')),
        ('Content SHA-256', _conv_code_value(conv.content_sha256, 'content_sha256')),
        ('Byte size', f'{conv.byte_size:,} bytes'),
        ('Imported (UTC)', _conv_time_value(conv.imported_at, 'imported_at')),
        ('Linked in entry', linked_display),
    ]
    if conv.source_session_id:
        pairs.append(('Source session ID', _conv_code_value(conv.source_session_id, 'source_session_id')))
    if conv.link_note:
        note_segs, _ = apply_redactions_to_segments(
            conv.link_note,
            entry_map.get((conv.linked_entry_id, 'details.note'), []) if conv.linked_entry_id else [],
        )
        pairs.append(('Link note', _html_value_from_segments(note_segs)))

    transcript_html = ''
    if conv.integrity_error:
        transcript_html = (
            '<div class="alert-banner" role="alert">'
            f'<strong>Archive integrity warning:</strong> {_esc(conv.integrity_error)}'
            '</div>'
        )
    elif conv.parsed is not None:
        parsed = conv.parsed
        if parsed.model:
            pairs.append(('Model noted in log', parsed.model))
        pairs.append(('Transcript records', _transcript_records_summary(parsed)))
        if parsed.turns:
            turns_html = '\n'.join(
                _render_html_turn(
                    turn,
                    conversation_id=conv.conversation_id,
                    conv_index=index,
                    author_label=author_label,
                    turn_redactions=turn_redactions,
                )
                for turn in parsed.turns
            )
            transcript_html = (
                f'<ol class="transcript-turns" aria-label="Full transcript for {_esc(title_plain)}">'
                f'{turns_html}</ol>'
            )
        else:
            transcript_html = (
                '<p class="muted">No conversational turns were present in this transcript '
                '(all lines were runtime metadata/telemetry or deduplicated mirror records preserved in the archived file).</p>'
            )

    badge_html = ''.join(f'<span class="badge">{_esc(b)}</span>' for b in badges)
    return (
        f'<li id="{_esc(conv_anchor)}">'
        f'<article class="conversation-card" aria-labelledby="{_esc(heading_id)}">'
        f'<h3 id="{_esc(heading_id)}">{heading_html}</h3>'
        f'<div class="badge-row">{badge_html}</div>'
        f'{_html_dl(pairs)}'
        f'{transcript_html}'
        '</article></li>'
    )


def _apply_note_field_segments(
    note: dict[str, Any],
    field: str,
    raw_value: str,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
) -> list[RedactedSegment]:
    combined = _note_field_redactions(note, field, raw_value, entry_redactions)
    segments, _ = apply_redactions_to_segments(raw_value, combined)
    return segments


def _html_time_or_redacted_segments(raw_iso: str, segs: list[RedactedSegment]) -> _TrustedHtml:
    if any(seg.kind == 'redaction' for seg in segs):
        return _html_segments(segs)
    return _html_time(raw_iso)


def _render_html_work_note(
    note: dict[str, Any],
    *,
    index: int,
    pending: bool,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    withhold_content: bool,
) -> str:
    anchor_id = f'{"pending" if pending else "confirmed"}-work-note-{index}'
    if withhold_content:
        pairs: list[tuple[str, str | _TrustedHtml]] = [
            ('Recorded (UTC)', _html_time(str(note.get('latest_at') or note.get('created_at') or ''))),
            ('Content', _TAMPERED_ENTRY_WITHHELD_NOTICE),
        ]
        heading = f'Pending Work note ({note["note_date"]})' if pending else f'Work note ({note["note_date"]})'
        return (
            f'<li id="{_esc(anchor_id)}"><article class="entry-card">'
            f'<h4>{_esc(heading)}</h4>'
            f'{_html_dl(pairs)}'
            '</article></li>'
        )
    cat_segs = _note_category_segments(note, entry_redactions)
    cat_display = _segments_to_text(cat_segs)
    date_segs = _apply_note_field_segments(note, 'note_date', note['note_date'], entry_redactions)
    date_display = _segments_to_text(date_segs)
    source_segs = (
        _apply_note_field_segments(note, 'source', note['source'], entry_redactions)
        if note.get('source')
        else []
    )
    text_segs = _apply_note_field_segments(note, 'text', note['text'], entry_redactions)
    pairs = [
        ('Attribution', note['attribution']),
        ('Category', _html_segments(cat_segs)),
        ('Date', _html_time_or_redacted_segments(note['note_date'], date_segs)),
    ]
    if pending:
        agent_name = note['dictated_by']['name'] if note.get('dictated_by') else 'Agent'
        pairs.append(('Dictated by', f'Agent: {agent_name}'))
    else:
        origin = (
            f'Initially dictated by Agent: {note["dictated_by"]["name"]}; confirmed by author'
            if note.get('dictated_by')
            else 'Entered directly by author'
        )
        if note.get('revision_count'):
            origin += f' (revised {note["revision_count"]} {"time" if note["revision_count"] == 1 else "times"})'
        pairs.append(('Origin', origin))
    if source_segs:
        pairs.append(('Source / surface', _html_segments(source_segs)))
    pairs.append(('Note ID', _html_code(note['note_id'])))
    pairs.append(
        ('Dictated text (unconfirmed)' if pending else 'Note text', _html_value_from_segments(text_segs))
    )
    heading = (
        f'Pending Work note ({cat_display} — {date_display})'
        if pending
        else f'Work note ({cat_display} — {date_display})'
    )
    return (
        f'<li id="{_esc(anchor_id)}"><article class="entry-card">'
        f'<h4>{_esc(heading)}</h4>'
        f'{_html_dl(pairs)}'
        '</article></li>'
    )


def _render_html_attachment(
    att: LinkedAttachmentExport,
    *,
    index: int,
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    att_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    withhold_content: bool,
) -> str:
    anchor_id = f'attachment-{att.kind}-{index}'
    kind_label = ATTACHMENT_KIND_LABELS.get(att.kind, att.kind)
    if withhold_content:
        pairs: list[tuple[str, str | _TrustedHtml]] = [
            ('Kind', kind_label),
            ('Recorded (UTC)', _html_time(att.attached_at) if att.attached_at else 'Not recorded'),
            ('Content', _TAMPERED_ATTACHMENT_WITHHELD_NOTICE),
        ]
        warn = (
            f'<div class="alert-banner" role="alert"><strong>Attachment integrity warning:</strong> '
            f'{_esc(_TAMPERED_ATTACHMENT_WITHHELD_NOTICE)}</div>'
            if att.integrity_error
            else ''
        )
        return (
            f'<li id="{_esc(anchor_id)}"><article class="entry-card">'
            f'<h4>{_esc(f"Evidence attachment ({kind_label})")}</h4>'
            f'{_html_dl(pairs)}{warn}'
            '</article></li>'
        )

    def _att_detail_segs(field: str, raw_val: str) -> list[RedactedSegment]:
        if not att.attached_entry_id or not raw_val:
            return [RedactedSegment(kind='text', text=raw_val)] if raw_val else []
        segs, _ = apply_redactions_to_segments(
            raw_val,
            entry_redactions.get((att.attached_entry_id, f'details.{field}'), []),
        )
        return segs

    src_segs = _att_detail_segs('source_label', att.source_label)
    date_segs = _att_detail_segs('event_date', att.event_date)
    fn_segs = _att_detail_segs('raw_filename', att.raw_filename)
    sha_segs = _att_detail_segs('content_sha256', att.content_sha256)
    archived_segs = _att_detail_segs('archived_at', att.archived_at) if att.archived_at else []
    note_segs = _att_detail_segs('note', att.attach_note)
    pairs = [
        ('Attachment ID', _html_code(att.attachment_id)),
        ('Kind', kind_label),
        ('Source label', _html_segments(src_segs)),
        ('Date', _html_time_or_redacted_segments(att.event_date, date_segs)),
        ('Filename', _TrustedHtml(f'{_html_segments(fn_segs).html} ({_html_code(att.extension).html})')),
        ('Byte size', f'{att.byte_size:,} bytes'),
        ('Content SHA-256', _html_code_segments(sha_segs)),
        (
            'Archived (UTC)',
            _html_time_or_redacted_segments(att.archived_at, archived_segs)
            if att.archived_at
            else 'Not recorded',
        ),
        (
            'Attached in entry',
            _TrustedHtml(f'#{att.attached_seq} ({_html_time(att.attached_at).html}, {_esc(att.attached_by)})'),
        ),
    ]
    if note_segs:
        pairs.append(('Note', _html_value_from_segments(note_segs)))

    body_html = ''
    if att.integrity_error:
        body_html = (
            f'<div class="alert-banner" role="alert"><strong>Attachment integrity warning:</strong> '
            f'{_esc(att.integrity_error)}</div>'
        )
    elif att.extension in INLINE_TEXT_ATTACHMENT_EXTENSIONS and att.inline_text is not None:
        text_segs, _ = apply_redactions_to_segments(
            att.inline_text,
            att_redactions.get((att.attachment_id, 'content'), []),
        )
        enc_note = (
            '<p class="scope-note">Non-UTF-8 bytes or control characters were escaped for UTF-8 export '
            '(original bytes remain preserved in private archive).</p>'
            if att.has_escaped_surrogates
            else ''
        )
        body_html = (
            f'{enc_note}'
            f'<pre class="attachment-content">{_html_segments(text_segs).html}</pre>'
        )
    else:
        pairs.append((
            'Archived artifact',
            _TrustedHtml(
                f'Referenced by SHA-256 digest {_html_code_segments(sha_segs).html} '
                '(binary/structured attachment is preserved byte-identically in private archive without inline rendering).'
            ),
        ))
    heading = f'Evidence attachment: {_segments_to_text(src_segs)} — {_segments_to_text(fn_segs)} ({_segments_to_text(date_segs)})'
    return (
        f'<li id="{_esc(anchor_id)}"><article class="entry-card">'
        f'<h4>{_esc(heading)}</h4>'
        f'{_html_dl(pairs)}{body_html}'
        '</article></li>'
    )


def render_html(
    entries: list[WorkRecordEntry],
    verification: VerificationResult,
    *,
    context: ExportContext | None = None,
    linked_conversations: list[LinkedConversationExport] | None = None,
    linked_attachments: list[LinkedAttachmentExport] | None = None,
    export_scope: str | None = None,
) -> str:
    """Render a standalone, self-contained, screen-reader-friendly semantic HTML timeline."""
    ctx = context or ExportContext(project_id=verification.record_id)
    conversations = list(linked_conversations or [])
    attachments = list(linked_attachments or [])
    withhold_content = is_entry_chain_tampered(verification)
    raw_scope = export_scope if export_scope is not None else ctx.export_scope
    rendered_conv_ids = (
        set()
        if withhold_content
        else {conv.conversation_id for conv in conversations if conv.parsed is not None}
    )
    rendered_att_ids = (
        set()
        if withhold_content
        else {att.attachment_id for att in attachments if not att.integrity_error}
    )
    if withhold_content:
        resolved_scope = raw_scope.strip() if isinstance(raw_scope, str) and raw_scope.strip() else GLOBAL_EXPORT_SCOPE
        matching_redactions: list[ActiveRedaction] = []
    else:
        resolved_scope, matching_redactions = redactions_for_export(
            entries,
            export_scope=raw_scope,
            linked_conversation_ids=rendered_conv_ids,
            linked_attachment_ids=rendered_att_ids,
        )
    entry_redactions, turn_redactions, detail_redacted_ids = _build_redaction_indexes(
        matching_redactions
    )
    att_redactions = _build_attachment_redaction_index(matching_redactions)
    known_conv_ids = _collect_known_conversation_ids(entries, conversations) if withhold_content else set()

    title = ctx.project_title.strip() or ctx.project_id
    generated_at = ctx.generated_at or utc_now()
    stats = summarize_entries(entries)
    notes_state = derive_work_notes(entries)
    assistant_chats_state = derive_assistant_chats(entries)
    assistant_chats = assistant_chats_state['chats']
    confirmed_work_notes = notes_state['confirmed']
    pending_work_notes = notes_state['pending']
    process_attachments = [att for att in attachments if att.kind == 'process_evidence']
    external_chat_attachments = [att for att in attachments if att.kind == 'external_chat']

    author_entries = _author_work_entries(entries, notes_state)
    ai_entries = [e for e in entries if e.category == 'ai_assistance']
    manual_ai_entries = [e for e in ai_entries if e.entry_type == 'manual_ai_entry']
    conversation_events = [
        e for e in ai_entries if e.entry_type in ('conversation_linked', 'conversation_unlinked')
    ]
    agent_entries = [
        e
        for e in ai_entries
        if e.entry_type
        not in (
            'manual_ai_entry',
            'conversation_linked',
            'conversation_unlinked',
            'work_note',
            'evidence_attached',
            'assistant_chat_linked',
            'assistant_chat_user_turn',
            'assistant_chat_assistant_turn',
        )
    ]
    agent_cli_action_entries = [
        e
        for e in ai_entries
        if e.producer != 'in_app_assistant'
        and e.entry_type
        in ('agent_search', 'agent_read', 'agent_selection', 'agent_citation', 'agent_action')
    ]
    in_app_tool_action_entries = [
        e
        for e in ai_entries
        if e.producer == 'in_app_assistant'
        and e.entry_type
        in ('agent_search', 'agent_read', 'agent_selection', 'agent_citation', 'agent_action', 'selection_suggested')
    ]
    redacted_manual_tools = (
        []
        if withhold_content
        else sorted({
            _segments_to_text(_entry_detail_segments(e, 'tool', str(e.details.get('tool') or ''), entry_redactions)).strip()
            for e in manual_ai_entries
            if isinstance(e.details.get('tool'), str) and str(e.details.get('tool')).strip()
        })
    )

    header_pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('Project ID', _html_code(ctx.project_id)),
    ]
    if ctx.parent_label.strip():
        header_pairs.append(('Scope', ctx.parent_label.strip()))
    header_pairs.extend([
        ('Integrity status', _verification_label(verification)),
        ('Recorded entries', str(stats['total_entries'])),
        ('Currently linked conversations', str(len(conversations))),
    ])
    if resolved_scope != GLOBAL_EXPORT_SCOPE or matching_redactions:
        header_pairs.append(('Export scope', _export_scope_label(resolved_scope)))
    if matching_redactions:
        unit = 'redaction' if len(matching_redactions) == 1 else 'redactions'
        header_pairs.append((
            'Visible export redactions',
            f'{len(matching_redactions)} active {unit} applied in this export '
            '(originals remain intact in the private hash chain)',
        ))
    header_pairs.extend([
        ('Head SHA-256 hash', _html_code(verification.head_hash)),
        ('Exported (UTC)', _html_time(generated_at)),
    ])

    alert_html = ''
    if not verification.valid:
        if withhold_content:
            alert_html = (
                '<div class="alert-banner" role="alert">'
                '<strong>Integrity warning:</strong> Hash-chain verification failed for this project work record. '
                'Entry content and linked conversation transcripts are withheld from this export because '
                'chain integrity failed and active redactions cannot be verified. '
                'Review the Integrity and verification section for exact details.'
                '</div>'
            )
        else:
            alert_html = (
                '<div class="alert-banner" role="alert">'
                '<strong>Integrity warning:</strong> Hash-chain verification failed for this project work record. '
                'The entries or archived transcripts below may have been altered, removed, inserted, or reordered. '
                'Review the Integrity and verification section for exact details.'
                '</div>'
            )

    redaction_notice_html = ''
    if matching_redactions:
        redaction_lis = ''.join(
            '<li>'
            f'<strong>Entry #{item.seq}</strong> '
            f'({_html_time(item.timestamp).html}, {_esc(item.actor_name)}, '
            f'scope {_html_code(item.export_scope).html}): '
            f'{_esc(_redaction_target_summary(item))}'
            + (f' — Reason: {_esc(item.reason)}' if item.reason else '')
            + '</li>'
            for item in matching_redactions
        )
        redaction_notice_html = (
            '<aside class="redaction-notice" aria-labelledby="redaction-notice-heading">'
            '<h2 id="redaction-notice-heading">Visible export redactions applied</h2>'
            '<p>Spans replaced below are visibly marked for this export. Each redaction is recorded as a '
            'hash-chained entry; original bytes remain intact in the private work record and archived transcripts.</p>'
            f'<ul>{redaction_lis}</ul>'
            '</aside>'
        )

    policy_html = ''
    if ctx.ai_policy.strip():
        policy_html = (
            '<div class="policy-box">'
            '<strong>Project AI policy</strong>'
            f'<p class="multiline">{_esc(ctx.ai_policy.strip())}</p>'
            '</div>'
        )

    # Section 1: Author's work summary (FIRST).
    author_meta: list[tuple[str, str | _TrustedHtml]] = [
        ('Author-attributed entries', str(stats['author_work_count'])),
        ('Confirmed Work notes (attested by author)', str(stats['work_note_confirmed_count'])),
        ('Process-evidence attachments', str(len(process_attachments))),
    ]
    if stats['work_note_pending_count']:
        author_meta.append((
            'Unconfirmed agent-dictated Work notes',
            f'{stats["work_note_pending_count"]} pending confirmation (listed under AI assistance; not counted as confirmed author work)',
        ))
    if stats['author_first_date']:
        if stats['author_first_date'] == stats['author_last_date']:
            author_meta.append(('Recorded author activity date', _html_time(stats['author_first_date'])))
        else:
            span = _TrustedHtml(
                f'{_html_time(stats["author_first_date"]).html} to {_html_time(stats["author_last_date"]).html}'
            )
            author_meta.append(('Recorded author activity span', span))
    if stats['author_type_counts']:
        breakdown = ', '.join(f'{entry_type_label(k)} ({v})' for k, v in stats['author_type_counts'].items())
        author_meta.append(('Activity breakdown', breakdown))

    author_body_parts: list[str] = []
    if pending_work_notes and not withhold_content:
        unit = 'note awaits' if len(pending_work_notes) == 1 else 'notes await'
        author_body_parts.append(
            '<div class="policy-box">'
            f'<strong>Pending agent-dictated Work notes:</strong> {len(pending_work_notes)} agent-dictated Work {unit} '
            'author confirmation and are kept separate under AI assistance rather than presented as confirmed author work.'
            '</div>'
        )
    if confirmed_work_notes:
        note_items = '\n'.join(
            _render_html_work_note(
                note,
                index=idx,
                pending=False,
                entry_redactions=entry_redactions,
                withhold_content=withhold_content,
            )
            for idx, note in enumerate(confirmed_work_notes, start=1)
        )
        author_body_parts.append(
            '<section aria-labelledby="confirmed-work-notes-heading">'
            '<h3 id="confirmed-work-notes-heading">Work notes (attested by author)</h3>'
            f'<ol class="entry-list">{note_items}</ol>'
            '</section>'
        )
    if process_attachments:
        proc_items = '\n'.join(
            _render_html_attachment(
                att,
                index=idx,
                entry_redactions=entry_redactions,
                att_redactions=att_redactions,
                withhold_content=withhold_content,
            )
            for idx, att in enumerate(process_attachments, start=1)
        )
        author_body_parts.append(
            '<section aria-labelledby="process-attachments-heading">'
            '<h3 id="process-attachments-heading">Process-evidence attachments (Author’s work)</h3>'
            f'<ol class="entry-list">{proc_items}</ol>'
            '</section>'
        )
    if author_entries:
        author_body_parts.append(
            '<ol class="entry-list">' + '\n'.join(
                _render_html_entry(
                    e,
                    heading_level=3,
                    anchor_id=f'author-entry-{idx}',
                    entry_redactions=entry_redactions,
                    detail_redacted_ids=detail_redacted_ids,
                    withhold_content=withhold_content,
                )
                for idx, e in enumerate(author_entries, start=1)
            ) + '</ol>'
        )
    if not confirmed_work_notes and not process_attachments and not author_entries:
        author_body_parts.append('<p class="muted">No author-work entries have been recorded in this chain yet.</p>')
    author_items_html = '\n'.join(author_body_parts)

    # Section 2: AI assistance (SECOND).
    ai_meta: list[tuple[str, str | _TrustedHtml]] = [
        ('Total AI-assistance entries', str(stats['ai_assistance_count'])),
        (
            'Project assistant chats',
            f'{stats["assistant_chat_count"]} chat(s)'
            + (
                f' ({stats["assistant_chat_linked_count"]} linked after the fact)'
                if stats.get('assistant_chat_linked_count')
                else ''
            )
            + f', {stats["assistant_chat_turn_count"]} total turn(s) '
            f'({stats["assistant_chat_branch_count"]} branch event(s), '
            f'{stats["assistant_chat_interrupted_or_failed_count"]} stopped/failed/interrupted)',
        ),
        ('Manual AI entries (attested by author)', str(stats['manual_ai_count'])),
        ('Recorded agent actions', str(stats['agent_action_count'])),
        ('Currently linked conversations', str(len(conversations))),
        ('External-chat attachments', str(len(external_chat_attachments))),
    ]
    if stats['policy_refusal_count']:
        ai_meta.append(('Policy refusals & activity-rule declines', str(stats['policy_refusal_count'])))
    if stats['work_note_pending_count']:
        ai_meta.append(('Pending agent-dictated Work notes (unconfirmed)', str(stats['work_note_pending_count'])))
    if stats['conversation_link_event_count']:
        ai_meta.append(('Conversation link / unlink events', str(stats['conversation_link_event_count'])))
    if redacted_manual_tools:
        ai_meta.append(('Manual AI tools noted', ', '.join(redacted_manual_tools)))
    if stats['named_agents']:
        ai_meta.append(('Named agents recorded', ', '.join(stats['named_agents'])))

    ai_body_parts: list[str] = []
    if assistant_chats:
        chat_summary_items = '\n'.join(
            _render_html_assistant_chat(
                chat,
                index=idx,
                mode='latest_path',
                author_label=ctx.author_label,
                heading_level=4,
                anchor_prefix='assistant-chat-summary',
                entry_redactions=entry_redactions,
                withhold_content=withhold_content,
            )
            for idx, chat in enumerate(assistant_chats, start=1)
        )
        ai_body_parts.append(
            '<section aria-labelledby="assistant-chats-summary-heading">'
            '<h3 id="assistant-chats-summary-heading">Project assistant chats (latest path summary)</h3>'
            '<p class="scope-note">Each recorded project assistant chat appears below along its latest path; '
            'all edited and regenerated branches appear in full in the detailed appendix below.</p>'
            f'<ol class="conversation-list">{chat_summary_items}</ol>'
            '</section>'
        )
    if pending_work_notes:
        pending_items = '\n'.join(
            _render_html_work_note(
                note,
                index=idx,
                pending=True,
                entry_redactions=entry_redactions,
                withhold_content=withhold_content,
            )
            for idx, note in enumerate(pending_work_notes, start=1)
        )
        ai_body_parts.append(
            '<section aria-labelledby="pending-work-notes-heading">'
            '<h3 id="pending-work-notes-heading">Unconfirmed agent-dictated Work notes (pending author confirmation)</h3>'
            f'<ol class="entry-list">{pending_items}</ol>'
            '</section>'
        )
    if external_chat_attachments:
        ext_items = '\n'.join(
            _render_html_attachment(
                att,
                index=idx,
                entry_redactions=entry_redactions,
                att_redactions=att_redactions,
                withhold_content=withhold_content,
            )
            for idx, att in enumerate(external_chat_attachments, start=1)
        )
        ai_body_parts.append(
            '<section aria-labelledby="external-chat-attachments-heading">'
            '<h3 id="external-chat-attachments-heading">External-chat evidence attachments (AI assistance)</h3>'
            f'<ol class="entry-list">{ext_items}</ol>'
            '</section>'
        )
    if manual_ai_entries:
        manual_items = '\n'.join(
            _render_html_entry(
                e,
                heading_level=4,
                anchor_id=f'manual-ai-entry-{idx}',
                entry_redactions=entry_redactions,
                detail_redacted_ids=detail_redacted_ids,
                withhold_content=withhold_content,
            )
            for idx, e in enumerate(manual_ai_entries, start=1)
        )
        ai_body_parts.append(
            '<section aria-labelledby="manual-ai-heading">'
            '<h3 id="manual-ai-heading">Manual AI entries (attested by author)</h3>'
            f'<ol class="entry-list">{manual_items}</ol>'
            '</section>'
        )
    if agent_entries:
        agent_items = '\n'.join(
            _render_html_entry(
                e,
                heading_level=4,
                anchor_id=f'agent-entry-{idx}',
                entry_redactions=entry_redactions,
                detail_redacted_ids=detail_redacted_ids,
                withhold_content=withhold_content,
            )
            for idx, e in enumerate(agent_entries, start=1)
        )
        ai_body_parts.append(
            '<section aria-labelledby="agent-actions-heading">'
            '<h3 id="agent-actions-heading">Recorded agent actions</h3>'
            f'<ol class="entry-list">{agent_items}</ol>'
            '</section>'
        )
    if conversation_events:
        conv_event_items = '\n'.join(
            _render_html_entry(
                e,
                heading_level=4,
                anchor_id=f'conversation-event-{idx}',
                entry_redactions=entry_redactions,
                detail_redacted_ids=detail_redacted_ids,
                withhold_content=withhold_content,
            )
            for idx, e in enumerate(conversation_events, start=1)
        )
        ai_body_parts.append(
            '<section aria-labelledby="conversation-events-heading">'
            '<h3 id="conversation-events-heading">Conversation link and unlink records</h3>'
            f'<ol class="entry-list">{conv_event_items}</ol>'
            '</section>'
        )
    if not ai_body_parts:
        ai_body_parts.append('<p class="muted">No AI-assistance entries have been recorded in this chain.</p>')

    latest_seal_entry: WorkRecordEntry | None = None
    latest_disc_entry: WorkRecordEntry | None = None
    for entry in entries:
        if (
            entry.entry_type == 'submission_seal'
            and isinstance(entry.details, dict)
            and isinstance(entry.details.get('disclosure_text'), str)
            and entry.details['disclosure_text'].strip()
        ):
            latest_seal_entry = entry
        elif (
            entry.entry_type == 'ai_disclosure_finalized'
            and isinstance(entry.details, dict)
            and isinstance(entry.details.get('disclosure_text'), str)
            and entry.details['disclosure_text'].strip()
        ):
            latest_disc_entry = entry

    disclosure_nav_item = ''
    disclosure_summary_section = ''
    if latest_seal_entry is not None or latest_disc_entry is not None:
        disc_parts: list[str] = []
        if latest_seal_entry is not None:
            seal_meta: list[tuple[str, str | _TrustedHtml]] = [
                ('Recorded entry', f'seq #{latest_seal_entry.seq}'),
                ('Sealed (UTC)', _html_time(latest_seal_entry.timestamp)),
            ]
            if withhold_content:
                seal_meta.append(('Content', _TAMPERED_ENTRY_WITHHELD_NOTICE))
                disc_parts.append(
                    '<section aria-labelledby="sealed-disclosure-heading">'
                    '<h3 id="sealed-disclosure-heading">Sealed AI disclosure statement</h3>'
                    f'{_html_dl(seal_meta)}'
                    '</section>'
                )
            else:
                raw_sub_id = str(latest_seal_entry.details.get('submission_id') or '').strip()
                if raw_sub_id:
                    sub_id_segs = _entry_detail_segments(
                        latest_seal_entry, 'submission_id', raw_sub_id, entry_redactions
                    )
                    seal_meta.insert(0, ('Submission seal ID', _html_code_segments(sub_id_segs)))
                raw_seal_disc = str(latest_seal_entry.details.get('disclosure_text') or '').strip()
                seal_disc_segs = _entry_detail_segments(
                    latest_seal_entry, 'disclosure_text', raw_seal_disc, entry_redactions
                )
                disc_parts.append(
                    '<section aria-labelledby="sealed-disclosure-heading">'
                    '<h3 id="sealed-disclosure-heading">Sealed AI disclosure statement</h3>'
                    f'{_html_dl(seal_meta)}'
                    f'<blockquote class="turn-text"><p class="multiline">{_html_segments(seal_disc_segs).html}</p></blockquote>'
                    '</section>'
                )
        if latest_disc_entry is not None and (
            latest_seal_entry is None or latest_disc_entry.seq > latest_seal_entry.seq
        ):
            saved_html_heading = (
                'Saved AI disclosure statement (unsealed)'
                if latest_seal_entry is None
                else 'Newer saved AI disclosure statement (unsealed — saved after latest Submission seal)'
            )
            saved_html_note = (
                'Saved by the author in Finish and submit; no Submission seal has been recorded yet.'
                if latest_seal_entry is None
                else 'Saved by the author after the latest Submission seal above and not yet resealed.'
            )
            saved_meta: list[tuple[str, str | _TrustedHtml]] = [
                ('Recorded entry', f'seq #{latest_disc_entry.seq}'),
                ('Saved (UTC)', _html_time(latest_disc_entry.timestamp)),
            ]
            if withhold_content:
                saved_meta.append(('Content', _TAMPERED_ENTRY_WITHHELD_NOTICE))
                disc_parts.append(
                    '<section aria-labelledby="saved-disclosure-heading">'
                    f'<h3 id="saved-disclosure-heading">{_esc(saved_html_heading)}</h3>'
                    f'<p class="scope-note">{_esc(saved_html_note)}</p>'
                    f'{_html_dl(saved_meta)}'
                    '</section>'
                )
            else:
                raw_disc_text = str(latest_disc_entry.details.get('disclosure_text') or '').strip()
                disc_segs = _entry_detail_segments(
                    latest_disc_entry, 'disclosure_text', raw_disc_text, entry_redactions
                )
                disc_parts.append(
                    '<section aria-labelledby="saved-disclosure-heading">'
                    f'<h3 id="saved-disclosure-heading">{_esc(saved_html_heading)}</h3>'
                    f'<p class="scope-note">{_esc(saved_html_note)}</p>'
                    f'{_html_dl(saved_meta)}'
                    f'<blockquote class="turn-text"><p class="multiline">{_html_segments(disc_segs).html}</p></blockquote>'
                    '</section>'
                )
        disclosure_nav_item = '<li><a href="#finalized-ai-disclosure">Finalized AI disclosure statement</a></li>\n'
        disclosure_summary_section = (
            '<section id="finalized-ai-disclosure" aria-labelledby="finalized-ai-disclosure-heading">\n'
            '<h2 id="finalized-ai-disclosure-heading">Finalized AI disclosure statement</h2>\n'
            f'{"".join(disc_parts)}\n'
            '</section>\n'
        )

    assistant_chats_appendix_section = ''
    assistant_chats_nav_item = ''
    if assistant_chats:
        chat_appendix_items = '\n'.join(
            _render_html_assistant_chat(
                chat,
                index=idx,
                mode='all_branches',
                author_label=ctx.author_label,
                heading_level=3,
                anchor_prefix='assistant-chat-full',
                entry_redactions=entry_redactions,
                withhold_content=withhold_content,
            )
            for idx, chat in enumerate(assistant_chats, start=1)
        )
        assistant_chats_nav_item = '<li><a href="#project-assistant-chats">Project assistant chats (all branches)</a></li>\n'
        assistant_chats_appendix_section = (
            '<section id="project-assistant-chats" aria-labelledby="project-assistant-chats-heading">\n'
            '<h2 id="project-assistant-chats-heading">Project assistant chats (complete record, all branches)</h2>\n'
            '<p class="scope-note">Every project assistant chat recorded live in this work record appears in full below, '
            'preserving every edited prompt, regenerated response, outgoing-text check reference, and interrupted or failed request.</p>\n'
            f'<ol class="conversation-list">{chat_appendix_items}</ol>\n'
            '</section>\n'
        )

    # Section 3: Linked agent conversations IN FULL (THIRD).
    if conversations:
        conversations_html = '<ol class="conversation-list">' + '\n'.join(
            _render_html_conversation(
                conv,
                index=idx,
                author_label=ctx.author_label,
                entry_redactions=entry_redactions,
                turn_redactions=turn_redactions,
                withhold_content=withhold_content,
            )
            for idx, conv in enumerate(conversations, start=1)
        ) + '</ol>'
    elif conversation_events:
        conversations_html = (
            '<p class="muted">No agent conversations are currently linked to this project. '
            'Previously linked conversations remain preserved in private archive storage and appear in the Complete evidence timeline below.</p>'
        )
    else:
        conversations_html = '<p class="muted">No agent conversations are currently linked to this project.</p>'

    # Section 4: Complete evidence timeline (FOURTH).
    if entries:
        timeline_html = '<ol class="entry-list">' + '\n'.join(
            _render_html_entry(
                e,
                heading_level=3,
                anchor_id=f'entry-{idx}',
                include_hashes=True,
                entry_redactions=entry_redactions,
                detail_redacted_ids=detail_redacted_ids,
                withhold_content=withhold_content,
            )
            for idx, e in enumerate(entries, start=1)
        ) + '</ol>'
    else:
        timeline_html = '<p class="muted">No entries have been recorded in this chain yet.</p>'

    # Section 5: Integrity and verification (FIFTH).
    verify_pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('Status', _verification_label(verification)),
        ('Entry count', str(verification.entry_count)),
        ('Head sequence', f'#{verification.head_seq}'),
        ('Head SHA-256 hash', _html_code(verification.head_hash)),
        (
            'Chain method',
            'Append-only SHA-256 hash chain over canonical JSON with head checkpoint and archived conversation SHA-256 verification.',
        ),
    ]
    issues_html = ''
    if verification.issues:
        issue_lis = ''.join(
            f'<li><code>{_esc(issue.code)}</code>'
            + (f' (line {issue.line})' if issue.line is not None else '')
            + ': '
            + _esc(
                _scrub_tampered_diagnostic_message(issue.message, known_conv_ids)
                if withhold_content
                else issue.message
            )
            + '</li>'
            for issue in verification.issues
        )
        issues_html = (
            '<div class="alert-banner">'
            '<h3>Detected integrity issues</h3>'
            f'<ul>{issue_lis}</ul>'
            '</div>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Project work record: {_esc(title)}</title>
<style>
{_HTML_STYLES}
</style>
</head>
<body>
<a class="skip-link" href="#main-content">Skip to main content</a>
<header>
<h1>Project work record: {_esc(title)}</h1>
{_html_dl(header_pairs)}
{alert_html}
{redaction_notice_html}
{policy_html}
</header>
<nav aria-label="Work record sections">
<ul>
<li><a href="#authors-work">Process summary: Author’s work</a></li>
<li><a href="#ai-assistance">AI assistance</a></li>
{disclosure_nav_item}{assistant_chats_nav_item}<li><a href="#linked-conversations">Linked agent conversations</a></li>
<li><a href="#complete-timeline">Complete evidence timeline</a></li>
<li><a href="#chain-verification">Integrity and verification</a></li>
</ul>
</nav>
<main id="main-content" tabindex="-1">
<section id="authors-work" aria-labelledby="authors-work-heading">
<h2 id="authors-work-heading">Process summary: Author’s work</h2>
<p class="scope-note">This section summarizes recorded process steps attributed to the author before listing AI assistance. A work record evidences recorded process steps rather than complete authorship or the origin of ideas.</p>
{_html_dl(author_meta)}
{author_items_html}
</section>
<section id="ai-assistance" aria-labelledby="ai-assistance-heading">
<h2 id="ai-assistance-heading">AI assistance</h2>
<p class="scope-note">System-recorded agent actions, linked conversations, and author-attested Manual AI entries are kept distinct. A Manual AI entry is attested by the author, not verified by the library.</p>
{_html_dl(ai_meta)}
{''.join(ai_body_parts)}
</section>
{disclosure_summary_section}{assistant_chats_appendix_section}<section id="linked-conversations" aria-labelledby="linked-conversations-heading">
<h2 id="linked-conversations-heading">Linked agent conversations (full transcripts)</h2>
<p class="scope-note">Each currently linked conversation is included in full from its byte-identical private archive copy, with author prompts visually and structurally distinguished from assistant responses and tool/system events. Unlinking appends an unlink entry without deleting the archived copy.</p>
{conversations_html}
</section>
<section id="complete-timeline" aria-labelledby="complete-timeline-heading">
<h2 id="complete-timeline-heading">Complete evidence timeline</h2>
<p class="scope-note">Complete chronological log of all recorded entries in hash-chain sequence order.</p>
{timeline_html}
</section>
<section id="chain-verification" aria-labelledby="chain-verification-heading">
<h2 id="chain-verification-heading">Integrity and verification</h2>
{_html_dl(verify_pairs)}
{issues_html}
</section>
</main>
<footer>
<p>Generated locally from private project work-record state. Project work records are append-only and are never deleted automatically.</p>
</footer>
</body>
</html>
"""
