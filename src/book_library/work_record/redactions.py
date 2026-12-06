"""Visible, append-only export redactions for tamper-evident project work records.

Redactions are recorded as hash-chained entries referencing exact character spans
on existing entries or archived conversation turns. Original bytes in the hash
chain and in archived transcripts are never edited or deleted; exports render
clear, screen-reader-accessible labelled markers over redacted spans.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from typing import Any, Literal, Sequence
import unicodedata

from .conversations import (
    ConversationTurn,
    _sanitize_utf8_text,
    derive_conversation_links,
    dumps_export_json,
    validate_conversation_id,
)
from .hybrid import decode_attachment_text, derive_evidence_attachments
from .models import (
    GLOBAL_EXPORT_SCOPE,
    INLINE_TEXT_ATTACHMENT_EXTENSIONS,
    MAX_REDACTION_REASON,
    WorkRecordEntry,
    is_strict_int,
    validate_attachment_extension,
    validate_attachment_field_name,
    validate_attachment_id,
    validate_entry_field_name,
    validate_export_scope,
    validate_identifier,
    validate_line,
    validate_turn_field_name,
)

_TOOL_CALL_ARGS_FIELD_RE = re.compile(r'^tool_call\.(0|[1-9][0-9]*)\.args$')
_UNREDACTABLE_ENTRY_TYPES: frozenset[str] = frozenset({'redaction', 'redaction_removed'})


def normalize_redactable_text(value: str) -> str:
    """Normalize line endings so span offsets match identically across validation and export."""
    return value.replace('\r\n', '\n').replace('\r', '\n')


def format_tool_call_args(args: Any) -> str:
    """Canonical text representation of tool-call arguments for offset validation and export."""
    if isinstance(args, str):
        return _sanitize_utf8_text(args)
    return dumps_export_json(args, indent=2)


def span_sha256(text: str) -> str:
    """Return a SHA-256 fingerprint of the exact redacted substring without storing plaintext.

    Uses ``surrogatepass`` so archived JSONL transcripts containing JSON-escaped
    lone UTF-16 surrogates still hash deterministically without raising
    ``UnicodeEncodeError``, while remaining byte-identical to UTF-8 on all valid
    Unicode text.
    """
    return hashlib.sha256(text.encode('utf-8', errors='surrogatepass')).hexdigest()


def validate_redaction_reason(value: Any) -> str:
    """Validate an optional single-line reason attached to a redaction or redaction removal."""
    if value is None:
        return ''
    return validate_line(value, 'Redaction reason', maximum=MAX_REDACTION_REASON, required=False)


def resolve_entry_field_text(entry: WorkRecordEntry, field: str) -> str:
    """Resolve and normalize the target text for an entry field, rejecting non-text or audit entries."""
    cleaned_field = validate_entry_field_name(field)
    if entry.entry_type in _UNREDACTABLE_ENTRY_TYPES:
        raise ValueError('Redaction audit entries cannot themselves be redacted.')
    if cleaned_field == 'summary':
        return normalize_redactable_text(entry.summary)
    key = cleaned_field[len('details.'):]
    if key not in entry.details:
        raise ValueError(f'Entry {entry.entry_id!r} does not have detail field {key!r}.')
    raw_val = entry.details[key]
    if not isinstance(raw_val, str):
        raise ValueError(f'Entry {entry.entry_id!r} detail field {key!r} is not a text field.')
    return normalize_redactable_text(raw_val)


def resolve_turn_field_text(turn: ConversationTurn, field: str) -> str:
    """Resolve and normalize the target text for an archived conversation turn field."""
    cleaned_field = validate_turn_field_name(field)
    if cleaned_field == 'text':
        return normalize_redactable_text(turn.text)
    if cleaned_field == 'thinking':
        return normalize_redactable_text(turn.thinking)
    match = _TOOL_CALL_ARGS_FIELD_RE.fullmatch(cleaned_field)
    assert match is not None
    idx = int(match.group(1))
    if idx < 0 or idx >= len(turn.tool_calls):
        raise ValueError(
            f'Turn {turn.index} does not have tool call index {idx} (found {len(turn.tool_calls)}).'
        )
    call = turn.tool_calls[idx]
    if 'args' not in call or call['args'] is None:
        raise ValueError(f'Turn {turn.index} tool call {idx} has no arguments text to redact.')
    return normalize_redactable_text(format_tool_call_args(call['args']))


def resolve_attachment_field_text(raw_bytes: bytes, extension: str, field: str = 'content') -> str:
    """Decode and normalize an inline-renderable ``.md`` or ``.txt`` attachment for redaction."""
    cleaned_ext = validate_attachment_extension(extension)
    if cleaned_ext not in INLINE_TEXT_ATTACHMENT_EXTENSIONS:
        raise ValueError('Only .md and .txt evidence attachments support inline content redactions.')
    validate_attachment_field_name(field)
    decoded, _ = decode_attachment_text(raw_bytes)
    return normalize_redactable_text(decoded)


def _is_extending_mark(ch: str) -> bool:
    """Return True for Unicode combining marks (including Mn/Mc/Me with combining class 0)."""
    return unicodedata.combining(ch) != 0 or unicodedata.category(ch).startswith('M')


def validate_char_range(start: Any, end: Any, text: str) -> tuple[int, int]:
    """Validate an exact half-open character range [start, end) against normalized target text."""
    if not is_strict_int(start) or not is_strict_int(end):
        raise ValueError('Redaction start and end offsets must be integers.')
    if not text:
        raise ValueError('Target field is empty and has no text span to redact.')
    if start < 0 or end <= start or end > len(text):
        raise ValueError(
            f'Redaction character range [{start}, {end}) is out of bounds for target text of length {len(text)}.'
        )
    if start > 0 and _is_extending_mark(text[start]):
        raise ValueError('Redaction start offset cannot split a Unicode combining character sequence.')
    if end < len(text) and _is_extending_mark(text[end]):
        raise ValueError('Redaction end offset cannot split a Unicode combining character sequence.')
    return start, end


@dataclass(frozen=True)
class ActiveRedaction:
    """Derived active redaction targeting one exact span in a work record."""

    redaction_id: str
    seq: int
    timestamp: str
    actor_kind: str
    actor_id: str
    actor_name: str
    target_kind: Literal['entry', 'conversation_turn', 'attachment']
    field: str
    start: int
    end: int
    span_length: int
    span_sha256: str
    reason: str = ''
    export_scope: str = GLOBAL_EXPORT_SCOPE
    entry_id: str = ''
    target_seq: int | None = None
    conversation_id: str = ''
    turn_index: int | None = None
    attachment_id: str = ''

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'redaction_id': self.redaction_id,
            'seq': self.seq,
            'timestamp': self.timestamp,
            'actor': {
                'kind': self.actor_kind,
                'id': self.actor_id,
                'name': self.actor_name,
            },
            'target_kind': self.target_kind,
            'field': self.field,
            'start': self.start,
            'end': self.end,
            'span_length': self.span_length,
            'span_sha256': self.span_sha256,
            'reason': self.reason,
            'export_scope': self.export_scope,
            'active': True,
        }
        if self.target_kind == 'entry':
            payload['entry_id'] = self.entry_id
            payload['target_seq'] = self.target_seq
        elif self.target_kind == 'conversation_turn':
            payload['conversation_id'] = self.conversation_id
            payload['turn_index'] = self.turn_index
        else:
            payload['attachment_id'] = self.attachment_id
        return payload


@dataclass(frozen=True)
class RedactedSegment:
    """Single plain-text or visible-redaction segment ready for HTML or Markdown rendering."""

    kind: Literal['text', 'redaction']
    text: str
    redaction_ids: tuple[str, ...] = ()


def _actor_parts(entry: WorkRecordEntry) -> tuple[str, str, str]:
    actor = getattr(entry, 'actor', None)
    if actor is not None:
        return str(actor.kind), str(actor.id), str(actor.name)
    return 'user', 'author', 'Author'


def _parse_active_redaction(entry: WorkRecordEntry) -> ActiveRedaction | None:
    if getattr(entry, 'category', '') != 'record_event':
        return None
    details = getattr(entry, 'details', None)
    if not isinstance(details, dict):
        return None
    target_kind = details.get('target_kind')
    if target_kind not in ('entry', 'conversation_turn', 'attachment'):
        return None
    raw_start = details.get('start')
    raw_end = details.get('end')
    if not is_strict_int(raw_start) or not is_strict_int(raw_end) or raw_start < 0 or raw_end <= raw_start:
        return None
    raw_field = details.get('field')
    try:
        if target_kind == 'entry':
            cleaned_field = validate_entry_field_name(raw_field)
        elif target_kind == 'conversation_turn':
            cleaned_field = validate_turn_field_name(raw_field)
        else:
            cleaned_field = validate_attachment_field_name(raw_field)
    except ValueError:
        return None

    if 'export_scope' in details:
        try:
            scope = validate_export_scope(details['export_scope'], allow_empty=False)
        except ValueError:
            return None
    else:
        scope = GLOBAL_EXPORT_SCOPE

    raw_reason = details.get('reason', '')
    reason = raw_reason.strip() if isinstance(raw_reason, str) else ''
    raw_digest = details.get('span_sha256', '')
    digest = raw_digest if isinstance(raw_digest, str) else ''
    expected_len = raw_end - raw_start
    if 'span_length' in details:
        raw_len = details['span_length']
        if not is_strict_int(raw_len) or raw_len != expected_len:
            return None
        length = raw_len
    else:
        length = expected_len
    actor_kind, actor_id, actor_name = _actor_parts(entry)

    if target_kind == 'entry':
        raw_entry_id = details.get('entry_id')
        try:
            entry_id = validate_identifier(raw_entry_id, 'entry')
        except ValueError:
            return None
        raw_tseq = details.get('target_seq')
        target_seq = raw_tseq if is_strict_int(raw_tseq) and raw_tseq >= 1 else None
        return ActiveRedaction(
            redaction_id=entry.entry_id,
            seq=entry.seq,
            timestamp=entry.timestamp,
            actor_kind=actor_kind,
            actor_id=actor_id,
            actor_name=actor_name,
            target_kind='entry',
            entry_id=entry_id,
            target_seq=target_seq,
            field=cleaned_field,
            start=raw_start,
            end=raw_end,
            span_length=length,
            span_sha256=digest,
            reason=reason,
            export_scope=scope,
        )

    if target_kind == 'conversation_turn':
        raw_cid = details.get('conversation_id')
        raw_turn = details.get('turn_index')
        try:
            cid = validate_conversation_id(raw_cid)
        except ValueError:
            return None
        if not is_strict_int(raw_turn) or raw_turn < 1:
            return None
        return ActiveRedaction(
            redaction_id=entry.entry_id,
            seq=entry.seq,
            timestamp=entry.timestamp,
            actor_kind=actor_kind,
            actor_id=actor_id,
            actor_name=actor_name,
            target_kind='conversation_turn',
            conversation_id=cid,
            turn_index=raw_turn,
            field=cleaned_field,
            start=raw_start,
            end=raw_end,
            span_length=length,
            span_sha256=digest,
            reason=reason,
            export_scope=scope,
        )

    raw_aid = details.get('attachment_id')
    try:
        aid = validate_attachment_id(raw_aid)
    except ValueError:
        return None
    return ActiveRedaction(
        redaction_id=entry.entry_id,
        seq=entry.seq,
        timestamp=entry.timestamp,
        actor_kind=actor_kind,
        actor_id=actor_id,
        actor_name=actor_name,
        target_kind='attachment',
        attachment_id=aid,
        field=cleaned_field,
        start=raw_start,
        end=raw_end,
        span_length=length,
        span_sha256=digest,
        reason=reason,
        export_scope=scope,
    )


def derive_redactions(entries: Sequence[WorkRecordEntry]) -> dict[str, Any]:
    """Derive active redactions, removed redactions, and full audit history from chained entries."""
    active_map: dict[str, ActiveRedaction] = {}
    removed_list: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []

    for entry in entries:
        entry_type = getattr(entry, 'entry_type', '')
        if getattr(entry, 'category', '') != 'record_event':
            continue
        if entry_type == 'redaction':
            parsed = _parse_active_redaction(entry)
            if parsed is None:
                continue
            active_map[parsed.redaction_id] = parsed
            history.append({
                'action': 'redacted',
                **parsed.to_dict(),
            })
        elif entry_type == 'redaction_removed':
            details = getattr(entry, 'details', None)
            if not isinstance(details, dict):
                continue
            raw_rid = details.get('redaction_id')
            if not isinstance(raw_rid, str) or not raw_rid.strip():
                continue
            rid = raw_rid.strip()
            previous = active_map.pop(rid, None)
            actor_kind, actor_id, actor_name = _actor_parts(entry)
            raw_reason = details.get('reason', '')
            removal_reason = raw_reason.strip() if isinstance(raw_reason, str) else ''
            removed_info = {
                **(previous.to_dict() if previous is not None else {'redaction_id': rid}),
                'active': False,
                'removed_seq': entry.seq,
                'removed_at': entry.timestamp,
                'removed_by': {'kind': actor_kind, 'id': actor_id, 'name': actor_name},
                'removal_reason': removal_reason,
            }
            removed_list.append(removed_info)
            history.append({
                'action': 'removed',
                'redaction_id': rid,
                'seq': entry.seq,
                'timestamp': entry.timestamp,
                'actor': {'kind': actor_kind, 'id': actor_id, 'name': actor_name},
                'reason': removal_reason,
                'target_kind': previous.target_kind if previous is not None else str(details.get('target_kind') or ''),
                'export_scope': previous.export_scope if previous is not None else str(details.get('export_scope') or ''),
            })

    active_objects = list(active_map.values())
    export_scopes = sorted({
        item.export_scope for item in active_objects if item.export_scope != GLOBAL_EXPORT_SCOPE
    })
    return {
        'active_objects': active_objects,
        'active': [item.to_dict() for item in active_objects],
        'active_ids': set(active_map.keys()),
        'removed': removed_list,
        'history': history,
        'export_scopes': export_scopes,
    }


def redactions_for_export(
    entries: Sequence[WorkRecordEntry],
    *,
    export_scope: str | None = None,
    linked_conversation_ids: Sequence[str] | set[str] | frozenset[str] | None = None,
    linked_attachment_ids: Sequence[str] | set[str] | frozenset[str] | None = None,
) -> tuple[str, list[ActiveRedaction]]:
    """Return the normalized export scope and active redactions that actually apply to this export.

    Conversation-turn and attachment redactions apply only while the target is
    currently linked; unlinked items are omitted from export sections and their
    redactions are not claimed as applied.
    """
    resolved_scope = validate_export_scope(export_scope, allow_empty=True)
    derived = derive_redactions(entries)
    linked_ids = (
        set(derive_conversation_links(entries)['linked_ids'])
        if linked_conversation_ids is None
        else set(linked_conversation_ids)
    )
    linked_att_ids = (
        set(derive_evidence_attachments(entries)['linked_ids'])
        if linked_attachment_ids is None
        else set(linked_attachment_ids)
    )
    matching = [
        item
        for item in derived['active_objects']
        if (
            item.export_scope == GLOBAL_EXPORT_SCOPE
            or (resolved_scope != GLOBAL_EXPORT_SCOPE and item.export_scope == resolved_scope)
        )
        and (
            item.target_kind == 'entry'
            or (item.target_kind == 'conversation_turn' and item.conversation_id in linked_ids)
            or (item.target_kind == 'attachment' and item.attachment_id in linked_att_ids)
        )
    ]
    return resolved_scope, matching


def format_redaction_marker(redactions: Sequence[ActiveRedaction]) -> str:
    """Format a clear, screen-reader-accessible visible redaction marker."""
    actors: list[str] = []
    reasons: list[str] = []
    for item in redactions:
        actor_label = (item.actor_name or '').strip() or 'author'
        if actor_label not in actors:
            actors.append(actor_label)
        reason_text = (item.reason or '').strip()
        if reason_text and reason_text not in reasons:
            reasons.append(reason_text)
    who = ', '.join(actors) if actors else 'author'
    if reasons:
        return f'[Redacted by {who}: {"; ".join(reasons)}]'
    return f'[Redacted by {who}]'


def apply_redactions_to_segments(
    text: str,
    redactions: Sequence[ActiveRedaction],
) -> tuple[list[RedactedSegment], list[ActiveRedaction]]:
    """Split text into plain-text and visible-redaction segments, merging overlapping spans safely."""
    normalized = normalize_redactable_text(text)
    if not normalized or not redactions:
        return ([RedactedSegment(kind='text', text=normalized)] if normalized else []), []

    valid_items = [
        item
        for item in redactions
        if 0 <= item.start < item.end <= len(normalized)
    ]
    if not valid_items:
        return [RedactedSegment(kind='text', text=normalized)], []

    ordered = sorted(valid_items, key=lambda item: (item.start, item.end, item.seq))
    merged: list[tuple[int, int, list[ActiveRedaction]]] = []
    for item in ordered:
        if merged and item.start < merged[-1][1]:
            prev_start, prev_end, group = merged[-1]
            group.append(item)
            merged[-1] = (prev_start, max(prev_end, item.end), group)
        else:
            merged.append((item.start, item.end, [item]))

    segments: list[RedactedSegment] = []
    applied: list[ActiveRedaction] = []
    cursor = 0
    for start, end, group in merged:
        if start > cursor:
            segments.append(RedactedSegment(kind='text', text=normalized[cursor:start]))
        chronological = sorted(group, key=lambda item: item.seq)
        segments.append(
            RedactedSegment(
                kind='redaction',
                text=format_redaction_marker(chronological),
                redaction_ids=tuple(item.redaction_id for item in chronological),
            )
        )
        applied.extend(chronological)
        cursor = end
    if cursor < len(normalized):
        segments.append(RedactedSegment(kind='text', text=normalized[cursor:]))
    return segments, applied


def apply_redactions_to_text(
    text: str,
    redactions: Sequence[ActiveRedaction],
) -> tuple[str, list[ActiveRedaction]]:
    """Return text with matching spans replaced by visible labelled markers."""
    segments, applied = apply_redactions_to_segments(text, redactions)
    return ''.join(seg.text for seg in segments), applied
