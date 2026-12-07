"""Standalone data models and strict boundary validators for project work records.

This package intentionally has zero imports from ``book_library`` internals so
non-library producers (MCP servers, writing tools, scripts) can record into the
same tamper-evident work-record format.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import json
import re
from typing import Any, Literal

SCHEMA_VERSION = 1
GENESIS_HASH = '0' * 64

ACTOR_KINDS: tuple[str, ...] = ('user', 'agent')
CATEGORIES: tuple[str, ...] = ('author_work', 'ai_assistance', 'record_event')
ATTESTATIONS: tuple[str, ...] = ('system_recorded', 'user_attested')

# Well-known entry types used across the Reading Room and downstream producers.
# External producers may also supply custom snake_case entry types matching _ENTRY_TYPE_RE.
ENTRY_TYPES: dict[str, str] = {
    # Author's own work
    'author_note': 'Author note',
    'work_note': 'Work note',
    'work_note_confirmed': 'Work note confirmed',
    'work_note_edited': 'Work note revised',
    'evidence_attached': 'Evidence attachment',
    'reading_marked': 'Marked as read',
    'reading_opened': 'Reading session',
    'read_aloud': 'Read-aloud session',
    'selection_created': 'Selection created',
    'quotation_verified': 'Quotation verified',
    'quotation_check_acknowledged': 'Quotation-check discrepancy acknowledged',
    'quotation_check_acknowledgment_revoked': 'Quotation-check acknowledgment reopened',
    'pre_submission_check': 'Ready-to-submit check',
    'pre_submission_acknowledged': 'Ready-to-submit finding acknowledged',
    'pre_submission_acknowledgment_revoked': 'Ready-to-submit acknowledgment reopened',
    'citation_verified': 'Citation details verified',
    'draft_snapshot': 'Draft snapshot',
    'editorial_decision': 'Editorial decision',
    'ai_disclosure_finalized': 'Final AI disclosure wording',
    'policy_override_recorded': 'Project AI policy override recorded',
    'policy_override_revoked': 'Project AI policy override revoked',
    'author_action': 'Author action',
    # AI assistance
    'manual_ai_entry': 'Manual AI entry',
    'agent_search': 'Agent search',
    'agent_read': 'Agent reading',
    'agent_selection': 'Agent selection',
    'selection_suggested': 'Selection suggested by assistant',
    'agent_citation': 'Agent citation draft',
    'agent_policy_refusal': 'Agent policy refusal',
    'agent_action': 'Agent action',
    'conversation_linked': 'Linked agent conversation',
    'conversation_unlinked': 'Unlinked agent conversation',
    'assistant_chat_linked': 'Linked assistant chat',
    'assistant_chat_user_turn': 'Assistant chat turn (author)',
    'assistant_chat_assistant_turn': 'Assistant chat turn (assistant)',
    'ai_revision': 'AI revision',
    # Record governance events
    'work_record_enabled': 'Project work record enabled',
    'work_record_disabled': 'Project work record paused',
    'work_note_dismissed': 'Work note dismissed',
    'selection_suggestion_dismissed': 'Selection suggestion dismissed',
    'evidence_unlinked': 'Unlinked evidence attachment',
    'redaction': 'Visible export redaction',
    'redaction_removed': 'Visible export redaction removed',
    'submission_seal': 'Submission seal',
    'record_fingerprint_shared': 'Record stamp',
    'outgoing_check_match_found': 'Outgoing-text check match found',
    'outgoing_text_removed': 'Outgoing text removed',
    'outgoing_text_withheld': 'Outgoing text withheld',
    'record_event': 'Record event',
}

AUTHOR_ONLY_ENTRY_TYPES: frozenset[str] = frozenset({
    'author_note',
    'work_note_confirmed',
    'work_note_edited',
    'work_note_dismissed',
    'selection_suggestion_dismissed',
    'evidence_attached',
    'evidence_unlinked',
    'reading_marked',
    'reading_opened',
    'read_aloud',
    'selection_created',
    'quotation_verified',
    'quotation_check_acknowledged',
    'quotation_check_acknowledgment_revoked',
    'pre_submission_acknowledged',
    'pre_submission_acknowledgment_revoked',
    'citation_verified',
    'draft_snapshot',
    'editorial_decision',
    'ai_disclosure_finalized',
    'policy_override_recorded',
    'policy_override_revoked',
    'author_action',
    'submission_seal',
    'outgoing_check_match_found',
    'outgoing_text_removed',
    'outgoing_text_withheld',
    'assistant_chat_linked',
    'assistant_chat_user_turn',
})

EXPECTED_ENTRY_KEYS: frozenset[str] = frozenset({
    'schema_version',
    'record_id',
    'seq',
    'entry_id',
    'timestamp',
    'actor',
    'producer',
    'category',
    'entry_type',
    'attestation',
    'summary',
    'details',
    'prev_hash',
    'content_hash',
})

EXPECTED_HEAD_KEYS: frozenset[str] = frozenset({
    'schema_version',
    'record_id',
    'entry_count',
    'head_seq',
    'head_hash',
    'updated_at',
    'checkpoint_hash',
})

EXPECTED_PENDING_KEYS: frozenset[str] = frozenset({
    'schema_version',
    'record_id',
    'expected_entry_count',
    'expected_head_seq',
    'expected_head_hash',
    'entry',
    'entry_hash',
    'pending_hash',
})

MAX_ID = 160
MAX_ACTOR_NAME = 160
MAX_PRODUCER = 120
MAX_TOOL = 200
MAX_SUMMARY = 1_000
MAX_DESCRIPTION = 16_000
MAX_DETAILS_BYTES = 64_000
MAX_ASSISTANT_CHAT_DETAILS_BYTES = 262_144
MAX_ASSISTANT_CHAT_TITLE = 200
MAX_ASSISTANT_CHAT_CONTENT_CHARS = 100_000
MAX_ASSISTANT_CHAT_REASON = 1_000
MAX_DETAIL_DEPTH = 8
ASSISTANT_CHAT_ENTRY_TYPES: frozenset[str] = frozenset({
    'assistant_chat_user_turn',
    'assistant_chat_assistant_turn',
})
ASSISTANT_CHAT_LINK_ENTRY_TYPE = 'assistant_chat_linked'
ASSISTANT_CHAT_LARGE_DETAILS_ENTRY_TYPES: frozenset[str] = frozenset({
    'assistant_chat_user_turn',
    'assistant_chat_assistant_turn',
    'assistant_chat_linked',
})
ASSISTANT_CHAT_LINK_SOURCE_KINDS: tuple[str, ...] = ('course', 'private')
ASSISTANT_CHAT_LEVELS: tuple[str, ...] = ('everyday', 'careful', 'custom')
ASSISTANT_CHAT_ASSISTANT_STATUSES: tuple[str, ...] = ('completed', 'stopped', 'failed', 'interrupted')
MAX_DETAIL_KEY = 120
MAX_REDACTION_REASON = 1_000
MAX_EXPORT_SCOPE = 80
GLOBAL_EXPORT_SCOPE = 'all'
REDACTION_TARGET_KINDS: tuple[str, ...] = ('entry', 'conversation_turn', 'attachment')

WORK_NOTE_CATEGORIES: tuple[str, ...] = ('reading', 'drafting', 'research', 'discussion')
WORK_NOTE_CATEGORY_LABELS: dict[str, str] = {
    'reading': 'Reading',
    'drafting': 'Drafting',
    'research': 'Research',
    'discussion': 'Discussion',
}
WORK_NOTE_STATUSES: tuple[str, ...] = ('confirmed', 'pending_confirmation', 'dismissed')
WORK_NOTE_ATTRIBUTIONS: dict[str, str] = {
    'confirmed': 'attested by author',
    'pending_confirmation': 'recorded by agent, pending author confirmation',
    'dismissed': 'dismissed by author',
}
MAX_WORK_NOTE_TEXT = 8_000
MAX_WORK_NOTE_SOURCE = 200
MAX_WORK_NOTE_COMMENT = 1_000

ATTACHMENT_KINDS: tuple[str, ...] = ('external_chat', 'process_evidence')
ATTACHMENT_KIND_LABELS: dict[str, str] = {
    'external_chat': 'External chat',
    'process_evidence': 'Process evidence',
}
ALLOWED_ATTACHMENT_EXTENSIONS: frozenset[str] = frozenset({'.md', '.txt', '.json', '.html', '.pdf'})
INLINE_TEXT_ATTACHMENT_EXTENSIONS: frozenset[str] = frozenset({'.md', '.txt'})
MAX_ATTACHMENT_SOURCE_LABEL = 200
MAX_ATTACHMENT_NOTE = 2_000
MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
MAX_ATTACHMENT_META_BYTES = 1 * 1024 * 1024

ALLOWED_SUBMISSION_EXTENSIONS: frozenset[str] = frozenset({'.docx', '.pdf'})
SUBMISSION_MODES: tuple[str, ...] = ('file_attached', 'no_file_attached')
MAX_SUBMISSION_BYTES = 50 * 1024 * 1024
MAX_SUBMISSION_META_BYTES = 1 * 1024 * 1024
MAX_DISCLOSURE_TEXT = 8_000
MAX_SUBMISSION_NOTE = 2_000
BUNDLE_FORMAT_VERSION = 1
REDACTED_BUNDLE_NOTICE = 'present in the record; content withheld in this bundle; not checkable here'

PROOFREAD_CATEGORIES: tuple[str, ...] = ('spelling', 'grammar', 'punctuation', 'turabian')
PROOFREAD_CLASSIFICATIONS: tuple[str, ...] = ('adopted', 'rejected', 'rewritten', 'ambiguous')
DRAFT_FORMATS: tuple[str, ...] = ('docx', 'md', 'txt')
SNAPSHOTS_DIRNAME = '_snapshots'
MAX_DRAFT_BYTES = 50 * 1024 * 1024
MAX_PROOFREAD_EDITS = 100
MAX_PROOFREAD_COMMENTS = 100
MAX_EDIT_TEXT = 4_000
MAX_EDIT_ANCHOR = 400
MAX_EDIT_CONTEXT = 1_000
MAX_EDIT_NOTE = 1_000
MAX_COMMENT_TEXT = 4_000
MAX_JSON_DEPTH = 128

_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$')
_PRODUCER_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$')
_ENTRY_TYPE_RE = re.compile(r'^[a-z][a-z0-9_.-]{1,80}$')
_HEX64_RE = re.compile(r'^[a-f0-9]{64}$')
_ISO_DATE_RE = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$')
_SLUG_RE = re.compile(r'[^a-z0-9]+')
_EXPORT_SCOPE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$')
_TOOL_CALL_ARGS_FIELD_RE = re.compile(r'^tool_call\.(0|[1-9][0-9]*)\.args$')
_CONV_ID_RE = re.compile(r'^conv_[a-f0-9]{24}$')
_ATT_ID_RE = re.compile(r'^att_[a-f0-9]{24}$')
_SUB_ID_RE = re.compile(r'^sub_[a-f0-9]{24}$')
_ASSISTANT_CHAT_ID_RE = re.compile(r'^chat_[a-f0-9]{20}$')
_ASSISTANT_TURN_ID_RE = re.compile(r'^turn_[a-f0-9]{20}$')
RECORD_EVENT_ENTRY_TYPES: frozenset[str] = frozenset({
    'work_record_enabled',
    'work_record_disabled',
    'work_note_dismissed',
    'selection_suggestion_dismissed',
    'evidence_unlinked',
    'redaction',
    'redaction_removed',
    'submission_seal',
    'pre_submission_check',
    'outgoing_check_match_found',
    'outgoing_text_removed',
    'outgoing_text_withheld',
    'record_event',
})

OUTGOING_CHECK_INPUT_KINDS: tuple[str, ...] = ('chat_message', 'work_note', 'draft', 'text')
_OUTGOING_CHECK_FORBIDDEN_TEXT_KEYS: frozenset[str] = frozenset({
    'excerpt',
    'matched_source_text',
    'matched_text',
    'original_text',
    'passage_text',
    'quotation',
    'quote',
    'quote_text',
    'raw_text',
    'restored_text',
    'snippet',
    'source_text',
})
_OUTGOING_CHECK_ALLOWED_POINTER_KEYS: frozenset[str] = frozenset({
    'match_id',
    'work_id',
    'work_title',
    'section_id',
    'section_title',
    'passage_id',
    'locator',
    'locator_rung',
    'area',
    'draft_location',
    'match_kind',
    'span_start',
    'span_end',
    'matched_text_sha256',
    'action',
    'placeholder',
})
_OUTGOING_CHECK_PLACEHOLDER_RE = re.compile(r'^\[Quotation [1-9][0-9]*, kept on this computer\]$')

PRE_SUBMISSION_FINDING_KINDS: tuple[str, ...] = (
    'proofread_ambiguous_edit',
    'proofread_incomplete_batch',
    'proofread_missing_snapshot',
    'missing_ai_chat_evidence',
    'footnote_fact_mismatch',
    'footnote_match_uncertain',
    'footnote_not_in_library',
)
PRE_SUBMISSION_SEVERITY_ORDER: tuple[str, ...] = (
    'not_in_library',
    'embedded_quotation',
    'locator_mismatch',
    'footnote_fact_mismatch',
    'proofread_incomplete_batch',
    'proofread_missing_snapshot',
    'wording_drift',
    'proofread_ambiguous_edit',
    'pending_work_note',
    'footnote_match_uncertain',
    'missing_ai_chat_evidence',
    'quotation_coverage_truncated',
    'footnote_coverage_truncated',
    'footnote_not_in_library',
    'proofread_provisional_observation',
)
ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE = (
    'I used assistive technology to read and write; it did not generate content.'
)
SELECTION_SUGGESTED_ACCEPTED_PROVENANCE = 'suggested by the assistant, accepted by the author'


class WorkRecordIntegrityError(RuntimeError):
    """Raised when a project work record fails hash-chain or checkpoint verification."""

    def __init__(self, message: str, verification: VerificationResult | None = None):
        super().__init__(message)
        self.verification = verification


def is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def validate_identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(f'Invalid {label} identifier.')
    return value


def validate_producer(value: Any) -> str:
    if not isinstance(value, str) or not _PRODUCER_RE.fullmatch(value):
        raise ValueError('Producer must be a non-empty identifier (letters, digits, _, ., :, -).')
    return value


def validate_entry_type(value: Any) -> str:
    if not isinstance(value, str) or not _ENTRY_TYPE_RE.fullmatch(value):
        raise ValueError('Entry type must be a lowercase identifier (for example, manual_ai_entry).')
    return value


def validate_category(value: Any) -> Literal['author_work', 'ai_assistance', 'record_event']:
    if not isinstance(value, str) or value not in CATEGORIES:
        raise ValueError(f"Category must be one of: {', '.join(CATEGORIES)}.")
    return value  # type: ignore[return-value]


def validate_attestation(value: Any) -> Literal['system_recorded', 'user_attested']:
    if not isinstance(value, str) or value not in ATTESTATIONS:
        raise ValueError(f"Attestation must be one of: {', '.join(ATTESTATIONS)}.")
    return value  # type: ignore[return-value]


def validate_hex64(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise ValueError(f'{label} must be a 64-character lowercase hexadecimal SHA-256 digest.')
    return value


def _assert_utf8_encodable(value: str, label: str) -> None:
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError(f'{label} cannot contain unpaired Unicode surrogate characters.') from None


def validate_export_scope(value: Any, *, allow_empty: bool = True) -> str:
    """Validate an export scope identifier ('all' for global redactions, or a named export label)."""
    if value is None:
        if allow_empty:
            return GLOBAL_EXPORT_SCOPE
        raise ValueError('Export scope is required.')
    if not isinstance(value, str):
        raise ValueError('Export scope must be text.')
    _assert_utf8_encodable(value, 'Export scope')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError('Export scope cannot contain control characters or line breaks.')
    cleaned = value.strip()
    if not cleaned:
        if allow_empty:
            return GLOBAL_EXPORT_SCOPE
        raise ValueError('Export scope is required.')
    if cleaned.lower() == GLOBAL_EXPORT_SCOPE:
        return GLOBAL_EXPORT_SCOPE
    if len(cleaned) > MAX_EXPORT_SCOPE or not _EXPORT_SCOPE_RE.fullmatch(cleaned):
        raise ValueError(
            "Export scope must be 'all' or an identifier using letters, digits, '_', '.', ':', or '-' (max 80 chars)."
        )
    return cleaned


_STRUCTURED_REDACTION_KEYS: frozenset[str] = frozenset({
    'target_kind',
    'entry_id',
    'conversation_id',
    'attachment_id',
    'turn_index',
    'field',
    'start',
    'end',
    'span_length',
    'span_sha256',
    'export_scope',
})


def validate_work_note_category(
    value: Any,
) -> Literal['reading', 'drafting', 'research', 'discussion']:
    if not isinstance(value, str):
        raise ValueError(f"Work note category must be one of: {', '.join(WORK_NOTE_CATEGORIES)}.")
    cleaned = value.strip().lower()
    if cleaned not in WORK_NOTE_CATEGORIES:
        raise ValueError(f"Work note category must be one of: {', '.join(WORK_NOTE_CATEGORIES)}.")
    return cleaned  # type: ignore[return-value]


def validate_attachment_kind(value: Any) -> Literal['external_chat', 'process_evidence']:
    if not isinstance(value, str):
        raise ValueError(f"Evidence attachment kind must be one of: {', '.join(ATTACHMENT_KINDS)}.")
    cleaned = value.strip().lower()
    if cleaned not in ATTACHMENT_KINDS:
        raise ValueError(f"Evidence attachment kind must be one of: {', '.join(ATTACHMENT_KINDS)}.")
    return cleaned  # type: ignore[return-value]


def validate_attachment_extension(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError(
            'Evidence attachment must have a supported extension (.md, .txt, .json, .html, or .pdf).'
        )
    cleaned = value.strip().lower()
    if cleaned not in ALLOWED_ATTACHMENT_EXTENSIONS:
        raise ValueError(
            'Unsupported evidence attachment file type. Supported extensions: .md, .txt, .json, .html, .pdf.'
        )
    return cleaned


def validate_attachment_id(value: Any) -> str:
    if not isinstance(value, str) or not _ATT_ID_RE.fullmatch(value):
        raise ValueError('Invalid evidence attachment identifier (expected att_<24 hex chars>).')
    return value


def validate_submission_extension(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError('Submitted work must be a .docx or .pdf file.')
    cleaned = value.strip().lower()
    if cleaned not in ALLOWED_SUBMISSION_EXTENSIONS:
        raise ValueError('Unsupported submitted file type. Supported extensions: .docx, .pdf.')
    return cleaned


def validate_submission_id(value: Any) -> str:
    if not isinstance(value, str) or not _SUB_ID_RE.fullmatch(value):
        raise ValueError('Invalid submission seal identifier (expected sub_<24 hex chars>).')
    return value


def validate_assistant_chat_id(value: Any) -> str:
    if not isinstance(value, str) or not _ASSISTANT_CHAT_ID_RE.fullmatch(value):
        raise ValueError('Invalid assistant chat identifier (expected chat_<20 hex chars>).')
    return value


def validate_assistant_turn_id(value: Any, label: str = 'assistant chat turn') -> str:
    if not isinstance(value, str) or not _ASSISTANT_TURN_ID_RE.fullmatch(value):
        raise ValueError(f'Invalid {label} identifier (expected turn_<20 hex chars>).')
    return value


def _assert_no_forbidden_outgoing_text_keys(value: Any, label: str) -> None:
    """Reject any raw Local only wording keys anywhere inside outgoing-check turn metadata."""
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for k, v in current.items():
                if isinstance(k, str) and k.lower() in _OUTGOING_CHECK_FORBIDDEN_TEXT_KEYS:
                    raise ValueError(f'{label} cannot store raw text field {k!r}.')
                stack.append(v)
        elif isinstance(current, list):
            stack.extend(current)


def validate_attachment_field_name(field: Any) -> str:
    if not isinstance(field, str):
        raise ValueError("Evidence attachment redaction field must be 'content'.")
    _assert_utf8_encodable(field, 'Evidence attachment redaction field')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in field):
        raise ValueError('Evidence attachment redaction field cannot contain control characters or line breaks.')
    cleaned = field.strip()
    if cleaned == 'content':
        return 'content'
    raise ValueError("Evidence attachment redaction field must be 'content'.")


def validate_entry_field_name(field: Any) -> str:
    """Validate a target text field path on a work-record entry ('summary' or 'details.<key>')."""
    if not isinstance(field, str):
        raise ValueError("Entry redaction field must be 'summary' or 'details.<field>'.")
    _assert_utf8_encodable(field, 'Entry redaction field')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in field):
        raise ValueError('Entry redaction field cannot contain control characters or line breaks.')
    if field.startswith('details.'):
        key = field[len('details.'):]
        if not key or not key.strip() or len(key) > MAX_DETAIL_KEY:
            raise ValueError("Entry redaction field must be 'summary' or 'details.<field>'.")
        return field
    if field.strip() == 'summary':
        return 'summary'
    raise ValueError("Entry redaction field must be 'summary' or 'details.<field>'.")


def validate_turn_field_name(field: Any) -> str:
    """Validate a target text field on an archived conversation turn."""
    if not isinstance(field, str):
        raise ValueError("Conversation turn field must be 'text', 'thinking', or 'tool_call.<index>.args'.")
    _assert_utf8_encodable(field, 'Conversation turn field')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in field):
        raise ValueError('Conversation turn field cannot contain control characters or line breaks.')
    cleaned = field.strip()
    if cleaned in ('text', 'thinking'):
        return cleaned
    if _TOOL_CALL_ARGS_FIELD_RE.fullmatch(cleaned):
        return cleaned
    raise ValueError("Conversation turn field must be 'text', 'thinking', or 'tool_call.<index>.args'.")


_DELIVERY_CLAIM_KEYS: frozenset[str] = frozenset({
    'delivered',
    'delivered_to',
    'shared',
    'shared_with',
    'recipient',
    'delivery_confirmed',
    'delivery_claimed',
})


def validate_entry_semantics(
    *,
    actor: Actor,
    category: str,
    entry_type: str,
    attestation: str,
    details: dict[str, Any] | None = None,
    strict_author_types: bool = True,
) -> None:
    """Enforce domain attribution and governance invariants across builders and parsers.

    ``strict_author_types=True`` rejects agent actors for author-only entry types
    when constructing or recording new entries. Deserializing historical schema-v1
    records passes ``strict_author_types=False`` so previously accepted logs remain
    readable and verifiable without rewriting their bytes.
    """
    if actor.kind == 'agent' and category == 'author_work':
        raise ValueError("Agent-attributed entries cannot be recorded under category 'author_work'.")
    if strict_author_types and actor.kind == 'agent' and entry_type in AUTHOR_ONLY_ENTRY_TYPES:
        raise ValueError(
            f"Author-only entry type {entry_type!r} requires a user actor, not an agent."
        )
    if entry_type == 'manual_ai_entry':
        if actor.kind != 'user':
            raise ValueError('A Manual AI entry must be attributed to a user actor, not an agent.')
        if category != 'ai_assistance':
            raise ValueError("A Manual AI entry must belong to category 'ai_assistance'.")
        if attestation != 'user_attested':
            raise ValueError("A Manual AI entry must carry attestation 'user_attested'.")
    if strict_author_types and entry_type in ('conversation_linked', 'conversation_unlinked'):
        if category != 'ai_assistance':
            raise ValueError(f"A {entry_type} entry must belong to category 'ai_assistance'.")
        if attestation != 'system_recorded':
            raise ValueError(f"A {entry_type} entry must carry attestation 'system_recorded'.")
    if strict_author_types and entry_type in ('policy_override_recorded', 'policy_override_revoked'):
        if actor.kind != 'user':
            raise ValueError('Project AI policy override entries must be attributed to a user actor, not an agent.')
        if category != 'author_work':
            raise ValueError("Project AI policy override entries must belong to category 'author_work'.")
        if attestation != 'user_attested':
            raise ValueError("Project AI policy override entries must carry attestation 'user_attested'.")
    if strict_author_types and entry_type == 'work_note':
        payload = details if isinstance(details, dict) else {}
        validate_identifier(payload.get('note_id'), 'work note')
        validate_iso_date(payload.get('note_date'), 'Work note date')
        validate_work_note_category(payload.get('note_category'))
        validate_multiline(payload.get('text'), 'Work note text', maximum=MAX_WORK_NOTE_TEXT, required=True)
        if 'source' in payload and payload['source'] is not None:
            validate_line(payload['source'], 'Work note source', maximum=MAX_WORK_NOTE_SOURCE, required=False)
        if actor.kind == 'user':
            if category != 'author_work':
                raise ValueError("An author Work note must belong to category 'author_work'.")
            if attestation != 'user_attested':
                raise ValueError("An author Work note must carry attestation 'user_attested'.")
            if payload.get('confirmation_status') != 'confirmed':
                raise ValueError("An author Work note must carry confirmation_status 'confirmed'.")
        else:
            if category != 'ai_assistance':
                raise ValueError("An agent-dictated Work note must belong to category 'ai_assistance'.")
            if attestation != 'system_recorded':
                raise ValueError("An agent-dictated Work note must carry attestation 'system_recorded'.")
            if payload.get('confirmation_status') != 'pending_confirmation':
                raise ValueError("An agent-dictated Work note must carry confirmation_status 'pending_confirmation'.")
    if strict_author_types and entry_type == 'work_note_confirmed':
        if actor.kind != 'user':
            raise ValueError('Confirming a Work note requires a user actor, not an agent.')
        if category != 'author_work':
            raise ValueError("A work_note_confirmed entry must belong to category 'author_work'.")
        if attestation != 'user_attested':
            raise ValueError("A work_note_confirmed entry must carry attestation 'user_attested'.")
        payload = details if isinstance(details, dict) else {}
        validate_identifier(payload.get('note_id'), 'work note')
    if strict_author_types and entry_type == 'work_note_edited':
        if actor.kind != 'user':
            raise ValueError('Editing a Work note requires a user actor, not an agent.')
        if category != 'author_work':
            raise ValueError("A work_note_edited entry must belong to category 'author_work'.")
        if attestation != 'user_attested':
            raise ValueError("A work_note_edited entry must carry attestation 'user_attested'.")
        payload = details if isinstance(details, dict) else {}
        validate_identifier(payload.get('note_id'), 'work note')
        validate_iso_date(payload.get('note_date'), 'Work note date')
        validate_work_note_category(payload.get('note_category'))
        validate_multiline(payload['text'] if 'text' in payload else None, 'Work note text', maximum=MAX_WORK_NOTE_TEXT, required=True)
        if 'source' in payload and payload['source'] is not None:
            validate_line(payload['source'], 'Work note source', maximum=MAX_WORK_NOTE_SOURCE, required=False)
    if strict_author_types and entry_type == 'work_note_dismissed':
        if actor.kind != 'user':
            raise ValueError('Dismissing a Work note requires a user actor, not an agent.')
        if category != 'record_event':
            raise ValueError("A work_note_dismissed entry must belong to category 'record_event'.")
        if attestation != 'user_attested':
            raise ValueError("A work_note_dismissed entry must carry attestation 'user_attested'.")
        payload = details if isinstance(details, dict) else {}
        validate_identifier(payload.get('note_id'), 'work note')
    if strict_author_types and entry_type == 'selection_suggested':
        if actor.kind != 'agent':
            raise ValueError('A selection_suggested entry must be attributed to an agent actor.')
        if category != 'ai_assistance':
            raise ValueError("A selection_suggested entry must belong to category 'ai_assistance'.")
        if attestation != 'system_recorded':
            raise ValueError("A selection_suggested entry must carry attestation 'system_recorded'.")
        payload = details if isinstance(details, dict) else {}
        validate_identifier(payload.get('suggestion_id'), 'selection suggestion')
        validate_identifier(payload.get('work_id'), 'work')
        validate_identifier(payload.get('unit_id'), 'reading unit')
        _assert_no_forbidden_outgoing_text_keys(payload, 'Selection suggestion work-record entry')
    if strict_author_types and entry_type == 'selection_suggestion_dismissed':
        if actor.kind != 'user':
            raise ValueError('Dismissing a suggested selection requires a user actor, not an agent.')
        if category != 'record_event':
            raise ValueError(
                "A selection_suggestion_dismissed entry must belong to category 'record_event'."
            )
        if attestation != 'user_attested':
            raise ValueError(
                "A selection_suggestion_dismissed entry must carry attestation 'user_attested'."
            )
        payload = details if isinstance(details, dict) else {}
        validate_identifier(payload.get('suggestion_id'), 'selection suggestion')
        _assert_no_forbidden_outgoing_text_keys(payload, 'Selection suggestion dismissal entry')
    if strict_author_types and entry_type == 'evidence_attached':
        if actor.kind != 'user':
            raise ValueError('Attaching evidence requires a user actor, not an agent.')
        if attestation != 'user_attested':
            raise ValueError("An evidence_attached entry must carry attestation 'user_attested'.")
        payload = details if isinstance(details, dict) else {}
        validate_attachment_id(payload.get('attachment_id'))
        kind = validate_attachment_kind(payload.get('kind'))
        expected_cat = 'ai_assistance' if kind == 'external_chat' else 'author_work'
        if category != expected_cat:
            raise ValueError(f"An evidence_attached entry of kind {kind!r} must belong to category {expected_cat!r}.")
        validate_line(payload.get('source_label'), 'Evidence source label', maximum=MAX_ATTACHMENT_SOURCE_LABEL, required=True)
        validate_iso_date(payload.get('event_date'), 'Evidence attachment date')
        validate_attachment_extension(payload.get('extension'))
        validate_hex64(payload.get('content_sha256'), 'Evidence attachment SHA-256')
        raw_size = payload.get('byte_size')
        if not is_strict_int(raw_size) or raw_size < 1:
            raise ValueError('Evidence attachment byte_size must be a positive integer.')
        validate_preserved_line(payload.get('raw_filename'), 'Evidence filename', maximum=255, required=True)
    if strict_author_types and entry_type == 'evidence_unlinked':
        if actor.kind != 'user':
            raise ValueError('Unlinking evidence requires a user actor, not an agent.')
        if category != 'record_event':
            raise ValueError("An evidence_unlinked entry must belong to category 'record_event'.")
        if attestation != 'user_attested':
            raise ValueError("An evidence_unlinked entry must carry attestation 'user_attested'.")
        payload = details if isinstance(details, dict) else {}
        validate_attachment_id(payload.get('attachment_id'))
    if strict_author_types and entry_type == 'ai_revision':
        if category != 'ai_assistance':
            raise ValueError("An AI revision entry must belong to category 'ai_assistance'.")
    if strict_author_types and entry_type == 'draft_snapshot':
        if category != 'author_work':
            raise ValueError("A Draft snapshot entry must belong to category 'author_work'.")
    if strict_author_types and entry_type == 'editorial_decision':
        if category != 'author_work':
            raise ValueError("An Editorial decision entry must belong to category 'author_work'.")
    if strict_author_types and entry_type == 'ai_disclosure_finalized':
        if actor.kind != 'user':
            raise ValueError('Finalizing AI disclosure wording requires a user actor, not an agent.')
        if category != 'author_work':
            raise ValueError("An ai_disclosure_finalized entry must belong to category 'author_work'.")
        if attestation != 'user_attested':
            raise ValueError("An ai_disclosure_finalized entry must carry attestation 'user_attested'.")
        payload = details if isinstance(details, dict) else {}
        validate_multiline(
            payload.get('disclosure_text'),
            'Finalized AI disclosure statement',
            maximum=MAX_DISCLOSURE_TEXT,
            required=True,
        )
    if entry_type == 'redaction':
        payload = details if isinstance(details, dict) else {}
        if not strict_author_types and not (set(payload.keys()) & _STRUCTURED_REDACTION_KEYS):
            return
        if category != 'record_event':
            raise ValueError("A redaction entry must belong to category 'record_event'.")
        target_kind = payload.get('target_kind')
        if target_kind not in REDACTION_TARGET_KINDS:
            raise ValueError(
                "A redaction entry must specify details.target_kind as 'entry', 'conversation_turn', or 'attachment'."
            )
        raw_start = payload.get('start')
        raw_end = payload.get('end')
        if not is_strict_int(raw_start) or not is_strict_int(raw_end) or raw_start < 0 or raw_end <= raw_start:
            raise ValueError('A redaction entry must specify integer details.start and details.end with 0 <= start < end.')
        if target_kind == 'entry':
            validate_identifier(payload.get('entry_id'), 'entry')
            validate_entry_field_name(payload.get('field'))
            if 'target_seq' in payload and payload['target_seq'] is not None:
                if not is_strict_int(payload['target_seq']) or payload['target_seq'] < 1:
                    raise ValueError('Redaction details.target_seq must be a positive integer.')
        elif target_kind == 'conversation_turn':
            raw_cid = payload.get('conversation_id')
            if not isinstance(raw_cid, str) or not _CONV_ID_RE.fullmatch(raw_cid):
                raise ValueError('A conversation_turn redaction entry requires a valid details.conversation_id.')
            raw_turn = payload.get('turn_index')
            if not is_strict_int(raw_turn) or raw_turn < 1:
                raise ValueError('A conversation_turn redaction entry requires a positive integer details.turn_index.')
            validate_turn_field_name(payload.get('field'))
        else:
            validate_attachment_id(payload.get('attachment_id'))
            validate_attachment_field_name(payload.get('field'))
        if 'span_length' in payload:
            if not is_strict_int(payload['span_length']) or payload['span_length'] != raw_end - raw_start:
                raise ValueError('Redaction details.span_length must match end - start.')
        validate_hex64(payload.get('span_sha256'), 'Redacted span SHA-256')
        if 'export_scope' in payload:
            validate_export_scope(payload['export_scope'], allow_empty=False)
        if 'reason' in payload:
            validate_line(payload['reason'], 'Redaction reason', maximum=MAX_REDACTION_REASON, required=False)
    elif entry_type == 'redaction_removed':
        if category != 'record_event':
            raise ValueError("A redaction_removed entry must belong to category 'record_event'.")
        payload = details if isinstance(details, dict) else {}
        validate_identifier(payload.get('redaction_id'), 'redaction')
        if 'export_scope' in payload:
            validate_export_scope(payload['export_scope'], allow_empty=False)
        if 'reason' in payload:
            validate_line(payload['reason'], 'Redaction removal reason', maximum=MAX_REDACTION_REASON, required=False)
    elif strict_author_types and entry_type == 'record_fingerprint_shared':
        if attestation != 'system_recorded':
            raise ValueError("A record_fingerprint_shared entry must carry attestation 'system_recorded'.")
        if actor.kind == 'agent':
            if category != 'ai_assistance':
                raise ValueError(
                    "An agent-attributed record_fingerprint_shared entry must belong to category 'ai_assistance'."
                )
            payload = details if isinstance(details, dict) else {}
            for claim_key in sorted(_DELIVERY_CLAIM_KEYS):
                val = payload.get(claim_key)
                if val not in (None, False, ''):
                    raise ValueError('An agent-attributed record_fingerprint_shared entry cannot claim delivery.')
        elif category != 'record_event':
            raise ValueError(
                "An author-attributed record_fingerprint_shared entry must belong to category 'record_event'."
            )
    elif strict_author_types and entry_type == 'pre_submission_check':
        if attestation != 'system_recorded':
            raise ValueError("A pre_submission_check entry must carry attestation 'system_recorded'.")
        if actor.kind == 'agent':
            if category != 'ai_assistance':
                raise ValueError(
                    "An agent-attributed pre_submission_check entry must belong to category 'ai_assistance'."
                )
        elif category != 'record_event':
            raise ValueError(
                "An author-attributed pre_submission_check entry must belong to category 'record_event'."
            )
        payload = details if isinstance(details, dict) else {}
        validate_hex64(payload.get('draft_sha256'), 'Pre-submission draft SHA-256')
        if payload.get('draft_format') not in DRAFT_FORMATS:
            raise ValueError("Pre-submission draft_format must be 'docx', 'md', or 'txt'.")
        if not isinstance(payload.get('ready'), bool):
            raise ValueError('Pre-submission check entry requires a boolean ready flag.')
        validate_multiline(
            payload.get('disclosure_draft'),
            'AI disclosure draft',
            maximum=4_000,
            required=True,
        )
    elif strict_author_types and entry_type == 'pre_submission_acknowledged':
        if actor.kind != 'user':
            raise ValueError('Acknowledging a pre-submission finding requires a user actor, not an agent.')
        if category != 'author_work':
            raise ValueError("A pre_submission_acknowledged entry must belong to category 'author_work'.")
        if attestation != 'system_recorded':
            raise ValueError("A pre_submission_acknowledged entry must carry attestation 'system_recorded'.")
        payload = details if isinstance(details, dict) else {}
        validate_identifier(payload.get('acknowledgment_id'), 'pre-submission acknowledgment')
        validate_line(payload.get('finding_kind'), 'Finding kind', maximum=120, required=True)
        validate_hex64(payload.get('target_sha256'), 'Pre-submission finding target SHA-256')
        validate_multiline(payload.get('reason'), 'Acknowledgment reason', maximum=2_000, required=True)
    elif strict_author_types and entry_type == 'pre_submission_acknowledgment_revoked':
        if actor.kind != 'user':
            raise ValueError('Reopening a pre-submission acknowledgment requires a user actor, not an agent.')
        if category != 'author_work':
            raise ValueError("A pre_submission_acknowledgment_revoked entry must belong to category 'author_work'.")
        if attestation != 'system_recorded':
            raise ValueError("A pre_submission_acknowledgment_revoked entry must carry attestation 'system_recorded'.")
        payload = details if isinstance(details, dict) else {}
        validate_identifier(payload.get('acknowledgment_id'), 'pre-submission acknowledgment')
    elif strict_author_types and entry_type == 'submission_seal':
        if actor.kind != 'user':
            raise ValueError('Sealing a project submission requires a user actor, not an agent.')
        if category != 'record_event':
            raise ValueError("A submission_seal entry must belong to category 'record_event'.")
        if attestation != 'user_attested':
            raise ValueError("A submission_seal entry must carry attestation 'user_attested'.")
        payload = details if isinstance(details, dict) else {}
        validate_submission_id(payload.get('submission_id'))
        sealed_head_seq = payload.get('sealed_head_seq')
        if not is_strict_int(sealed_head_seq) or sealed_head_seq < 0:
            raise ValueError('Submission seal sealed_head_seq must be a non-negative integer.')
        validate_hex64(payload.get('sealed_head_hash'), 'Sealed work-record head SHA-256')
        has_file = payload.get('has_submitted_file')
        if not isinstance(has_file, bool):
            raise ValueError('Submission seal requires a boolean has_submitted_file flag.')
        expected_mode = 'file_attached' if has_file else 'no_file_attached'
        if payload.get('submission_mode') != expected_mode:
            raise ValueError(f'Submission seal submission_mode must be {expected_mode!r}.')
        validate_multiline(
            payload.get('disclosure_text'),
            'Finalized AI disclosure statement',
            maximum=MAX_DISCLOSURE_TEXT,
            required=True,
        )
        if 'note' in payload and payload['note'] is not None:
            validate_multiline(payload['note'], 'Submission note', maximum=MAX_SUBMISSION_NOTE, required=False)
        if has_file:
            validate_submission_extension(payload.get('extension'))
            validate_hex64(payload.get('file_sha256'), 'Submitted file SHA-256')
            raw_size = payload.get('byte_size')
            if not is_strict_int(raw_size) or raw_size < 1 or raw_size > MAX_SUBMISSION_BYTES:
                raise ValueError('Submitted file byte_size must be a valid positive integer.')
            validate_preserved_line(payload.get('raw_filename'), 'Submitted filename', maximum=255, required=True)
        else:
            for forbidden in ('extension', 'file_sha256', 'byte_size', 'raw_filename'):
                if payload.get(forbidden) is not None:
                    raise ValueError(f'Submission seal without an attached file cannot specify {forbidden}.')
    elif strict_author_types and entry_type in (
        'outgoing_check_match_found',
        'outgoing_text_removed',
        'outgoing_text_withheld',
    ):
        if actor.kind != 'user':
            raise ValueError(f'An {entry_type} entry requires a user actor, not an agent.')
        if category != 'record_event':
            raise ValueError(f"An {entry_type} entry must belong to category 'record_event'.")
        if attestation != 'system_recorded':
            raise ValueError(f"An {entry_type} entry must carry attestation 'system_recorded'.")
        payload = details if isinstance(details, dict) else {}
        validate_identifier(payload.get('check_id'), 'outgoing check')
        raw_input_kind = payload.get('input_kind')
        if raw_input_kind not in OUTGOING_CHECK_INPUT_KINDS:
            raise ValueError(
                f"Outgoing-check entry input_kind must be one of: {', '.join(OUTGOING_CHECK_INPUT_KINDS)}."
            )
        raw_match_count = payload.get('match_count')
        if not is_strict_int(raw_match_count) or raw_match_count < 1:
            raise ValueError('Outgoing-check entry requires a positive integer details.match_count.')
        for k in sorted(payload.keys(), key=str):
            if isinstance(k, str) and k.lower() in _OUTGOING_CHECK_FORBIDDEN_TEXT_KEYS:
                raise ValueError(f'Outgoing-check work-record entry cannot store raw text field {k!r}.')
        raw_decision = payload.get('decision')
        if entry_type == 'outgoing_check_match_found':
            if raw_decision is not None:
                raise ValueError('Outgoing-check match_found entry cannot specify details.decision.')
        elif entry_type == 'outgoing_text_removed':
            if raw_decision != 'remove':
                raise ValueError("An outgoing_text_removed entry must specify details.decision='remove'.")
            raw_handled = payload.get('handled_count')
            if not is_strict_int(raw_handled) or raw_handled < 1 or raw_handled > raw_match_count:
                raise ValueError(
                    'An outgoing_text_removed entry requires details.handled_count between 1 and details.match_count.'
                )
        elif entry_type == 'outgoing_text_withheld':
            if raw_decision != 'withhold':
                raise ValueError("An outgoing_text_withheld entry must specify details.decision='withhold'.")
            raw_handled = payload.get('handled_count')
            if not is_strict_int(raw_handled) or raw_handled < 1 or raw_handled > raw_match_count:
                raise ValueError(
                    'An outgoing_text_withheld entry requires details.handled_count between 1 and details.match_count.'
                )
        raw_matches = payload.get('matches')
        if not isinstance(raw_matches, list) or len(raw_matches) == 0:
            raise ValueError('Outgoing-check entry requires a non-empty details.matches pointer list.')
        expected_action = (
            'removed' if entry_type == 'outgoing_text_removed' else
            'withheld' if entry_type == 'outgoing_text_withheld' else
            None
        )
        for item in raw_matches:
            if not isinstance(item, dict):
                raise ValueError('Each outgoing-check match pointer must be a flat JSON object.')
            for k in sorted(item.keys(), key=str):
                if isinstance(k, str) and k.lower() in _OUTGOING_CHECK_FORBIDDEN_TEXT_KEYS:
                    raise ValueError(
                        f'Outgoing-check match pointer cannot store raw text field {k!r}.'
                    )
            unknown_keys = sorted(set(item.keys()) - _OUTGOING_CHECK_ALLOWED_POINTER_KEYS)
            if unknown_keys:
                raise ValueError(
                    f"Outgoing-check match pointer contains unsupported field(s): {', '.join(unknown_keys)}."
                )
            for k, v in item.items():
                if isinstance(v, (dict, list)):
                    raise ValueError(f'Outgoing-check match pointer field {k!r} cannot be nested.')
            validate_identifier(item.get('match_id'), 'match')
            validate_identifier(item.get('work_id'), 'work')
            validate_identifier(item.get('passage_id'), 'passage')
            if 'span_start' in item or 'span_end' in item:
                sp_s = item.get('span_start')
                sp_e = item.get('span_end')
                if not is_strict_int(sp_s) or not is_strict_int(sp_e) or sp_s < 0 or sp_e <= sp_s:
                    raise ValueError('Outgoing-check match pointer span_start/span_end must satisfy 0 <= start < end.')
            if 'matched_text_sha256' in item:
                validate_hex64(item.get('matched_text_sha256'), 'Matched span SHA-256')
            if expected_action is None:
                if item.get('action') is not None:
                    raise ValueError('Outgoing-check match_found pointer cannot specify action.')
            else:
                if item.get('action') != expected_action:
                    raise ValueError(f'Outgoing-check pointer action must be {expected_action!r}.')
            if 'placeholder' in item:
                ph_val = item.get('placeholder')
                if expected_action != 'withheld' or not isinstance(ph_val, str) or not _OUTGOING_CHECK_PLACEHOLDER_RE.fullmatch(ph_val):
                    raise ValueError('Outgoing-check pointer placeholder is only valid for withheld matches.')
    elif entry_type == ASSISTANT_CHAT_LINK_ENTRY_TYPE:
        payload = details if isinstance(details, dict) else {}
        if actor.kind != 'user':
            raise ValueError('An assistant_chat_linked entry must be attributed to a user actor, not an agent.')
        if category != 'ai_assistance':
            raise ValueError("An assistant_chat_linked entry must belong to category 'ai_assistance'.")
        if attestation != 'system_recorded':
            raise ValueError("An assistant_chat_linked entry must carry attestation 'system_recorded'.")
        validate_assistant_chat_id(payload.get('chat_id'))
        validate_line(payload.get('chat_title'), 'Assistant chat title', maximum=MAX_ASSISTANT_CHAT_TITLE, required=True)
        src_kind = payload.get('source_home_kind')
        if not isinstance(src_kind, str) or src_kind not in ASSISTANT_CHAT_LINK_SOURCE_KINDS:
            raise ValueError(
                f"Linked assistant chat details.source_home_kind must be one of: {', '.join(ASSISTANT_CHAT_LINK_SOURCE_KINDS)}."
            )
        if src_kind == 'course':
            validate_identifier(payload.get('source_course_id'), 'source course')
            if payload.get('source_course_title') is not None:
                validate_line(
                    payload.get('source_course_title'),
                    'Source course title',
                    maximum=240,
                    required=False,
                )
        else:
            if payload.get('source_course_id') is not None:
                raise ValueError("A private-chat link entry cannot set details.source_course_id.")
            if payload.get('source_course_title') is not None:
                raise ValueError("A private-chat link entry cannot set details.source_course_title.")
        validate_timestamp(payload.get('linked_at'), 'Linked chat timestamp')
        validate_timestamp(payload.get('chat_created_at'), 'Linked chat creation timestamp')
        raw_turn_count = payload.get('turn_count')
        if not is_strict_int(raw_turn_count) or raw_turn_count < 0:
            raise ValueError('Linked assistant chat details.turn_count must be a non-negative integer.')
        raw_turn_ids = payload.get('turn_ids')
        if not isinstance(raw_turn_ids, list) or len(raw_turn_ids) != raw_turn_count:
            raise ValueError('Linked assistant chat details.turn_ids must list every turn in the chat.')
        seen_tids: set[str] = set()
        for item_tid in raw_turn_ids:
            clean_tid = validate_assistant_turn_id(item_tid, 'linked turn')
            if clean_tid in seen_tids:
                raise ValueError('Linked assistant chat details.turn_ids cannot contain duplicate turn IDs.')
            seen_tids.add(clean_tid)
        if raw_turn_count > 0:
            validate_timestamp(payload.get('first_turn_timestamp'), 'Linked chat first turn timestamp')
            validate_timestamp(payload.get('last_turn_timestamp'), 'Linked chat last turn timestamp')
        else:
            if payload.get('first_turn_timestamp') is not None or payload.get('last_turn_timestamp') is not None:
                raise ValueError('Linked assistant chat with zero turns cannot set first/last turn timestamps.')
        if not isinstance(payload.get('started_project_from_chat'), bool):
            raise ValueError('Linked assistant chat details.started_project_from_chat must be a boolean.')
        validate_identifier(payload.get('request_id'), 'chat link request')
    elif entry_type in ASSISTANT_CHAT_ENTRY_TYPES:
        payload = details if isinstance(details, dict) else {}
        if category != 'ai_assistance':
            raise ValueError(f"An {entry_type} entry must belong to category 'ai_assistance'.")
        if attestation != 'system_recorded':
            raise ValueError(f"An {entry_type} entry must carry attestation 'system_recorded'.")
        validate_assistant_chat_id(payload.get('chat_id'))
        validate_line(payload.get('chat_title'), 'Assistant chat title', maximum=MAX_ASSISTANT_CHAT_TITLE, required=True)
        turn_id = validate_assistant_turn_id(payload.get('turn_id'))
        raw_turn_index = payload.get('turn_index')
        if not is_strict_int(raw_turn_index) or raw_turn_index < 1:
            raise ValueError('Assistant chat turn entry requires a positive integer details.turn_index.')
        validate_identifier(payload.get('provider'), 'provider')
        validate_line(payload.get('model'), 'Assistant model', maximum=200, required=True)
        validate_line(payload.get('requested_model'), 'Assistant requested_model', maximum=200, required=True)
        raw_level = payload.get('level')
        if not isinstance(raw_level, str) or raw_level not in ASSISTANT_CHAT_LEVELS:
            raise ValueError(
                f"Assistant chat turn details.level must be one of: {', '.join(ASSISTANT_CHAT_LEVELS)}."
            )
        validate_identifier(payload.get('instruction_version'), 'instruction version')
        validate_identifier(payload.get('request_id'), 'chat request')
        raw_linked_after = payload.get('linked_after_the_fact')
        if raw_linked_after is not None and not isinstance(raw_linked_after, bool):
            raise ValueError('Assistant chat turn details.linked_after_the_fact must be a boolean when provided.')
        if raw_linked_after is True:
            validate_timestamp(payload.get('linked_at'), 'Linked turn timestamp')
            validate_identifier(payload.get('link_entry_id'), 'chat link entry')
            turn_src_kind = payload.get('source_home_kind')
            if not isinstance(turn_src_kind, str) or turn_src_kind not in ASSISTANT_CHAT_LINK_SOURCE_KINDS:
                raise ValueError(
                    'Linked assistant chat turn details.source_home_kind must be one of: '
                    f"{', '.join(ASSISTANT_CHAT_LINK_SOURCE_KINDS)}."
                )
            if turn_src_kind == 'course':
                validate_identifier(payload.get('source_course_id'), 'source course')
            elif payload.get('source_course_id') is not None:
                raise ValueError('Linked private-chat turn cannot set details.source_course_id.')
        else:
            for link_only_key in ('linked_at', 'link_entry_id', 'source_home_kind', 'source_course_id'):
                if payload.get(link_only_key) is not None:
                    raise ValueError(
                        f'Live assistant chat turn cannot set {link_only_key} without linked_after_the_fact=true.'
                    )
        if 'outgoing_check' in payload and payload['outgoing_check'] is not None:
            if not isinstance(payload['outgoing_check'], dict):
                raise ValueError('Assistant chat turn details.outgoing_check must be an object when present.')
            _assert_no_forbidden_outgoing_text_keys(payload['outgoing_check'], 'Assistant chat turn outgoing_check')
        if entry_type == 'assistant_chat_user_turn':
            if actor.kind != 'user':
                raise ValueError('An assistant_chat_user_turn entry must be attributed to a user actor, not an agent.')
            if payload.get('role') != 'user':
                raise ValueError("An assistant_chat_user_turn entry must have details.role='user'.")
            if payload.get('status') != 'sent':
                raise ValueError("An assistant_chat_user_turn entry must have details.status='sent'.")
            validate_multiline(
                payload.get('content'),
                'Author turn content',
                maximum=MAX_ASSISTANT_CHAT_CONTENT_CHARS,
                required=True,
            )
            parent_id = payload.get('parent_turn_id')
            if parent_id is not None:
                validated_parent = validate_assistant_turn_id(parent_id, 'parent turn')
                if validated_parent == turn_id:
                    raise ValueError('Assistant chat turn parent_turn_id cannot reference itself.')
            replaces_id = payload.get('replaces_turn_id')
            if replaces_id is not None:
                validated_replaces = validate_assistant_turn_id(replaces_id, 'replaced turn')
                if validated_replaces == turn_id:
                    raise ValueError('Assistant chat turn replaces_turn_id cannot reference itself.')
            if payload.get('regenerates_turn_id') is not None:
                raise ValueError('An assistant_chat_user_turn entry cannot set details.regenerates_turn_id.')
        else:
            if actor.kind != 'agent':
                raise ValueError('An assistant_chat_assistant_turn entry must be attributed to an agent actor.')
            if payload.get('role') != 'assistant':
                raise ValueError("An assistant_chat_assistant_turn entry must have details.role='assistant'.")
            raw_status = payload.get('status')
            if not isinstance(raw_status, str) or raw_status not in ASSISTANT_CHAT_ASSISTANT_STATUSES:
                raise ValueError(
                    'An assistant_chat_assistant_turn entry must set details.status to '
                    f"one of: {', '.join(ASSISTANT_CHAT_ASSISTANT_STATUSES)}."
                )
            reply_received = payload.get('reply_received')
            if not isinstance(reply_received, bool):
                raise ValueError('An assistant_chat_assistant_turn entry requires a boolean details.reply_received.')
            if raw_status == 'completed' and not reply_received:
                raise ValueError('A completed assistant chat turn must set details.reply_received=true.')
            raw_content = payload.get('content')
            if not isinstance(raw_content, str):
                raise ValueError('Assistant turn content must be text.')
            cleaned_content = validate_multiline(
                raw_content,
                'Assistant turn content',
                maximum=MAX_ASSISTANT_CHAT_CONTENT_CHARS,
                required=(raw_status == 'completed' and reply_received),
            )
            if reply_received and not cleaned_content:
                raise ValueError('Assistant turn with reply_received=true must contain non-empty content.')
            if not reply_received and raw_content != '':
                raise ValueError('Assistant turn with reply_received=false must have empty content.')
            raw_reason = payload.get('status_reason')
            if raw_status != 'completed':
                validate_line(
                    raw_reason,
                    'Assistant turn status_reason',
                    maximum=MAX_ASSISTANT_CHAT_REASON,
                    required=True,
                )
            elif raw_reason is not None:
                validate_line(
                    raw_reason,
                    'Assistant turn status_reason',
                    maximum=MAX_ASSISTANT_CHAT_REASON,
                    required=False,
                )
            parent_id = validate_assistant_turn_id(payload.get('parent_turn_id'), 'parent turn')
            if parent_id == turn_id:
                raise ValueError('Assistant chat turn parent_turn_id cannot reference itself.')
            regen_id = payload.get('regenerates_turn_id')
            if regen_id is not None:
                validated_regen = validate_assistant_turn_id(regen_id, 'regenerated turn')
                if validated_regen in (turn_id, parent_id):
                    raise ValueError('Assistant chat turn regenerates_turn_id cannot reference itself or its parent.')
            if payload.get('replaces_turn_id') is not None:
                raise ValueError('An assistant_chat_assistant_turn entry cannot set details.replaces_turn_id.')


def validate_line(value: Any, label: str, *, maximum: int, required: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text.')
    _assert_utf8_encodable(value, label)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f'{label} cannot contain control characters or line breaks.')
    cleaned = value.strip()
    if required and not cleaned:
        raise ValueError(f'{label} is required.')
    if len(cleaned) > maximum:
        raise ValueError(f'{label} must be at most {maximum:,} characters.')
    return cleaned


def validate_preserved_line(value: Any, label: str, *, maximum: int, required: bool = False) -> str:
    """Validate single-line text without stripping leading or trailing whitespace."""
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text.')
    _assert_utf8_encodable(value, label)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f'{label} cannot contain control characters or line breaks.')
    if required and not value:
        raise ValueError(f'{label} is required.')
    if len(value) > maximum:
        raise ValueError(f'{label} must be at most {maximum:,} characters.')
    return value


def validate_multiline(value: Any, label: str, *, maximum: int, required: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text.')
    _assert_utf8_encodable(value, label)
    normalized = value.replace('\r\n', '\n').replace('\r', '\n')
    if any((ord(ch) < 32 and ch not in ('\n', '\t')) or ord(ch) == 127 for ch in normalized):
        raise ValueError(f'{label} cannot contain control characters.')
    cleaned = normalized.strip()
    if required and not cleaned:
        raise ValueError(f'{label} is required.')
    if len(cleaned) > maximum:
        raise ValueError(f'{label} must be at most {maximum:,} characters.')
    return cleaned


def validate_iso_date(value: Any, label: str = 'Date') -> str:
    if not isinstance(value, str):
        raise ValueError(f'{label} must be in YYYY-MM-DD format.')
    cleaned = value.strip()
    if not _ISO_DATE_RE.fullmatch(cleaned):
        raise ValueError(f'{label} must be in YYYY-MM-DD format.')
    try:
        dt.date.fromisoformat(cleaned)
    except ValueError:
        raise ValueError(f'{label} must be a valid calendar date in YYYY-MM-DD format.') from None
    return cleaned


def validate_timestamp(value: Any, label: str = 'Timestamp') -> str:
    if not isinstance(value, str):
        raise ValueError(f'{label} must be an ISO-8601 timestamp string.')
    _assert_utf8_encodable(value, label)
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f'{label} is required.')
    try:
        parsed = dt.datetime.fromisoformat(cleaned)
    except ValueError:
        raise ValueError(f'{label} must be a valid ISO-8601 timestamp.') from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f'{label} must include an explicit timezone offset (such as UTC).')
    return cleaned


def _validate_json_value(value: Any, *, depth: int) -> Any:
    if depth > MAX_DETAIL_DEPTH:
        raise ValueError(f'Entry details exceed maximum nesting depth of {MAX_DETAIL_DEPTH}.')
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float('inf'), float('-inf')):
            raise ValueError('Entry details cannot contain NaN or infinite numbers.')
        return value
    if isinstance(value, str):
        _assert_utf8_encodable(value, 'Entry details text')
        normalized = value.replace('\r\n', '\n').replace('\r', '\n')
        if any((ord(ch) < 32 and ch not in ('\n', '\t')) or ord(ch) == 127 for ch in normalized):
            raise ValueError('Entry details text cannot contain control characters.')
        return normalized
    if isinstance(value, list):
        return [_validate_json_value(item, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip() or len(key) > MAX_DETAIL_KEY:
                raise ValueError('Entry details keys must be non-empty strings.')
            _assert_utf8_encodable(key, 'Entry details keys')
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in key):
                raise ValueError('Entry details keys cannot contain control characters.')
            result[key] = _validate_json_value(item, depth=depth + 1)
        return result
    raise ValueError(f'Entry details contain an unsupported value type ({type(value).__name__}).')


def validate_details(value: Any, *, max_bytes: int = MAX_DETAILS_BYTES) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError('Entry details must be a JSON object.')
    cleaned = _validate_json_value(value, depth=0)
    encoded = json.dumps(cleaned, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8')
    if len(encoded) > max_bytes:
        raise ValueError(f'Entry details must be at most {max_bytes:,} bytes.')
    return cleaned


def _slug_id(name: str, fallback: str) -> str:
    slug = _SLUG_RE.sub('-', name.lower()).strip('-')[:80]
    return slug or fallback


@dataclass(frozen=True)
class Actor:
    """Explicit actor attribution for a project work-record entry."""

    kind: Literal['user', 'agent']
    id: str
    name: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or self.kind not in ACTOR_KINDS:
            raise ValueError("Actor kind must be 'user' or 'agent'.")
        cleaned_id = validate_identifier(self.id, 'actor')
        cleaned_name = validate_line(self.name, 'Actor name', maximum=MAX_ACTOR_NAME, required=True)
        object.__setattr__(self, 'id', cleaned_id)
        object.__setattr__(self, 'name', cleaned_name)

    @classmethod
    def user(cls, name: str = 'Author', actor_id: str = 'author') -> Actor:
        return cls(kind='user', id=actor_id, name=name)

    @classmethod
    def agent(cls, name: str, actor_id: str | None = None) -> Actor:
        cleaned_name = validate_line(name, 'Agent name', maximum=MAX_ACTOR_NAME, required=True)
        resolved_id = actor_id if actor_id is not None else f'agent_{_slug_id(cleaned_name, "named")}'
        return cls(kind='agent', id=resolved_id, name=cleaned_name)

    @classmethod
    def from_dict(cls, raw: Any) -> Actor:
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, dict):
            raise ValueError('Actor must be an object with kind, id, and name.')
        if set(raw.keys()) != {'kind', 'id', 'name'}:
            raise ValueError('Actor must contain exactly kind, id, and name.')
        return cls(kind=raw['kind'], id=raw['id'], name=raw['name'])

    def to_dict(self) -> dict[str, str]:
        return {'kind': self.kind, 'id': self.id, 'name': self.name}


@dataclass(frozen=True)
class WorkRecordEntry:
    """Immutable append-only work-record entry bound into a SHA-256 hash chain."""

    schema_version: int
    record_id: str
    seq: int
    entry_id: str
    timestamp: str
    actor: Actor
    producer: str
    category: Literal['author_work', 'ai_assistance', 'record_event']
    entry_type: str
    attestation: Literal['system_recorded', 'user_attested']
    summary: str
    details: dict[str, Any]
    prev_hash: str
    content_hash: str

    def __post_init__(self) -> None:
        validate_entry_semantics(
            actor=self.actor,
            category=self.category,
            entry_type=self.entry_type,
            attestation=self.attestation,
            details=self.details,
            strict_author_types=False,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            'schema_version': self.schema_version,
            'record_id': self.record_id,
            'seq': self.seq,
            'entry_id': self.entry_id,
            'timestamp': self.timestamp,
            'actor': self.actor.to_dict(),
            'producer': self.producer,
            'category': self.category,
            'entry_type': self.entry_type,
            'attestation': self.attestation,
            'summary': self.summary,
            'details': json.loads(json.dumps(self.details, ensure_ascii=False, allow_nan=False)),
            'prev_hash': self.prev_hash,
            'content_hash': self.content_hash,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> WorkRecordEntry:
        if not isinstance(raw, dict):
            raise ValueError('Work-record entry must be a JSON object.')
        if set(raw.keys()) != EXPECTED_ENTRY_KEYS:
            raise ValueError('Work-record entry has missing or unexpected fields.')
        if not is_strict_int(raw['schema_version']) or raw['schema_version'] != SCHEMA_VERSION:
            raise ValueError('Unsupported work-record schema version.')
        if not is_strict_int(raw['seq']) or raw['seq'] < 1:
            raise ValueError('Entry sequence number must be a positive integer.')
        actor = Actor.from_dict(raw['actor'])
        category = validate_category(raw['category'])
        entry_type = validate_entry_type(raw['entry_type'])
        attestation = validate_attestation(raw['attestation'])
        max_det = (
            MAX_ASSISTANT_CHAT_DETAILS_BYTES
            if entry_type in ASSISTANT_CHAT_LARGE_DETAILS_ENTRY_TYPES
            else MAX_DETAILS_BYTES
        )
        details = validate_details(raw['details'], max_bytes=max_det)
        validate_entry_semantics(
            actor=actor,
            category=category,
            entry_type=entry_type,
            attestation=attestation,
            details=details,
            strict_author_types=False,
        )
        return cls(
            schema_version=raw['schema_version'],
            record_id=validate_identifier(raw['record_id'], 'record'),
            seq=raw['seq'],
            entry_id=validate_identifier(raw['entry_id'], 'entry'),
            timestamp=validate_timestamp(raw['timestamp'], 'Entry timestamp'),
            actor=actor,
            producer=validate_producer(raw['producer']),
            category=category,
            entry_type=entry_type,
            attestation=attestation,
            summary=validate_line(raw['summary'], 'Entry summary', maximum=MAX_SUMMARY, required=True),
            details=details,
            prev_hash=validate_hex64(raw['prev_hash'], 'Previous hash'),
            content_hash=validate_hex64(raw['content_hash'], 'Content hash'),
        )


@dataclass(frozen=True)
class VerificationIssue:
    """Single integrity discrepancy detected while verifying a work record."""

    code: str
    message: str
    seq: int | None = None
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            'code': self.code,
            'message': self.message,
            'seq': self.seq,
            'line': self.line,
        }


@dataclass(frozen=True)
class VerificationResult:
    """Complete result of verifying a work record's hash chain and checkpoint."""

    record_id: str
    valid: bool
    status: Literal['valid', 'empty', 'tampered']
    entry_count: int
    head_seq: int
    head_hash: str
    issues: tuple[VerificationIssue, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            'record_id': self.record_id,
            'valid': self.valid,
            'status': self.status,
            'entry_count': self.entry_count,
            'head_seq': self.head_seq,
            'head_hash': self.head_hash,
            'issues': [issue.to_dict() for issue in self.issues],
        }


@dataclass(frozen=True)
class ExportContext:
    """Optional descriptive context provided by a producer when rendering an export."""

    project_id: str
    project_title: str = ''
    parent_label: str = ''
    ai_policy: str = ''
    author_label: str = 'Author'
    generated_at: str | None = None
    export_scope: str = GLOBAL_EXPORT_SCOPE
    include_assistive_technology_disclosure: bool = False


def entry_type_label(entry_type: str) -> str:
    if entry_type in ENTRY_TYPES:
        return ENTRY_TYPES[entry_type]
    return entry_type.replace('_', ' ').replace('.', ' ').replace('-', ' ').strip().capitalize() or 'Entry'
