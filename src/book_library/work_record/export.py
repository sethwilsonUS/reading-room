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
from typing import Any

from .conversations import (
    ConversationTurn,
    LinkedConversationExport,
    ParsedConversation,
    UNCERTAIN_USER_HARNESS_LABEL,
    _sanitize_utf8_text,
    conversation_format_label,
    derive_conversation_links,
    dumps_export_json,
)
from .models import (
    ExportContext,
    VerificationResult,
    WorkRecordEntry,
    entry_type_label,
    utc_now,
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
        if e.entry_type not in ('manual_ai_entry', 'conversation_linked', 'conversation_unlinked')
    ]
    conversation_links = derive_conversation_links(entries)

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

    return {
        'total_entries': len(entries),
        'author_work_count': len(author_entries),
        'ai_assistance_count': len(ai_entries),
        'manual_ai_count': len(manual_ai_entries),
        'agent_action_count': len(agent_entries),
        'conversation_link_event_count': len(conversation_events),
        'linked_conversation_count': len(conversation_links['linked']),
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


_INTERNAL_DETAIL_KEYS: frozenset[str] = frozenset({'request_fingerprint'})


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
        'printed_page': 'Printed page',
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
        'source': 'Setting source',
        'reason': 'Reason',
        'retained': 'Existing entries retained',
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
    if isinstance(args, str):
        return _sanitize_utf8_text(args)
    return dumps_export_json(args, indent=2)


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
    if not value or not value.strip():
        out.append(f'- **{label}:** {fallback}')
    elif '\n' in value or '\r' in value:
        out.extend([f'- **{label}:**', '', _md_verbatim_block(value)])
    else:
        out.append(f'- **{label}:** {_md_literal_code_span(value)}')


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


def render_markdown(
    entries: list[WorkRecordEntry],
    verification: VerificationResult,
    *,
    context: ExportContext | None = None,
    linked_conversations: list[LinkedConversationExport] | None = None,
) -> str:
    """Render a readable, structured Markdown timeline with the author's work first."""
    ctx = context or ExportContext(project_id=verification.record_id)
    title = ctx.project_title.strip() or ctx.project_id
    generated_at = ctx.generated_at or utc_now()
    stats = summarize_entries(entries)
    author_entries = [e for e in entries if e.category == 'author_work']
    ai_entries = [e for e in entries if e.category == 'ai_assistance']
    manual_ai_entries = [e for e in ai_entries if e.entry_type == 'manual_ai_entry']
    conversation_events = [
        e for e in ai_entries if e.entry_type in ('conversation_linked', 'conversation_unlinked')
    ]
    agent_entries = [
        e
        for e in ai_entries
        if e.entry_type not in ('manual_ai_entry', 'conversation_linked', 'conversation_unlinked')
    ]
    conversations = list(linked_conversations or [])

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
        f'- **Head SHA-256 hash:** {_md_code_span(verification.head_hash)}',
        f'- **Exported (UTC):** {_md_inline(generated_at)}',
        '',
    ])

    if not verification.valid:
        out.extend([
            '> **Integrity warning:** Hash-chain verification failed for this project work record. '
            'The entries or archived transcripts below may have been altered, removed, inserted, or reordered.',
            '',
        ])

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
    ])
    if stats['author_first_date']:
        if stats['author_first_date'] == stats['author_last_date']:
            out.append(f'- **Recorded author activity date:** {stats["author_first_date"]}')
        else:
            out.append(f'- **Recorded author activity span:** {stats["author_first_date"]} to {stats["author_last_date"]}')
    if stats['author_type_counts']:
        breakdown = ', '.join(f'{entry_type_label(k)} ({v})' for k, v in stats['author_type_counts'].items())
        out.append(f'- **Activity breakdown:** {breakdown}')
    out.append('')

    if author_entries:
        for entry in author_entries:
            out.extend([
                f'### Entry {entry.seq}: {_md_inline(entry_type_label(entry.entry_type))} ({entry.timestamp})',
                '',
                f'- **Actor:** {_md_inline(_actor_display(entry))}',
                f'- **Producer:** {_md_code_span(entry.producer)}',
                f'- **Summary:** {_md_inline(entry.summary)}',
            ])
            for _, label, val in _detail_pairs(entry):
                if '\n' in val:
                    out.append(f'- **{label}:**')
                    out.append('')
                    out.append(_md_blockquote(val))
                else:
                    out.append(f'- **{label}:** {_md_inline(val)}')
            out.append('')
    else:
        out.extend([
            'No author-work entries have been recorded in this chain yet.',
            '',
        ])

    # Section 2: AI assistance SECOND.
    out.extend([
        '## AI assistance',
        '',
        'System-recorded agent actions, linked conversations, and author-attested Manual AI entries are kept distinct. '
        'A Manual AI entry is attested by the author, not verified by the library.',
        '',
        f'- **Total AI-assistance entries:** {stats["ai_assistance_count"]}',
        f'- **Manual AI entries (attested by author):** {stats["manual_ai_count"]}',
        f'- **Recorded agent actions:** {stats["agent_action_count"]}',
        f'- **Currently linked conversations:** {len(conversations)}',
    ])
    if stats['conversation_link_event_count']:
        out.append(f'- **Conversation link / unlink events:** {stats["conversation_link_event_count"]}')
    if stats['manual_tools']:
        out.append(f'- **Manual AI tools noted:** {", ".join(_md_inline(t) for t in stats["manual_tools"])}')
    if stats['named_agents']:
        out.append(f'- **Named agents recorded:** {", ".join(_md_inline(a) for a in stats["named_agents"])}')
    out.append('')

    if manual_ai_entries:
        out.extend(['### Manual AI entries (attested by author)', ''])
        for entry in manual_ai_entries:
            tool = _detail_str(entry.details, 'tool')
            event_date = _detail_str(entry.details, 'event_date')
            description = _detail_str(entry.details, 'description', entry.summary)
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
            out.extend([
                f'#### Entry {entry.seq}: {_md_inline(entry_type_label(entry.entry_type))} — {_md_inline(entry.actor.name)} ({entry.timestamp})',
                '',
                f'- **Actor:** {_md_inline(_actor_display(entry))}',
                f'- **Producer:** {_md_code_span(entry.producer)}',
                f'- **Attestation:** {ATTESTATION_LABELS[entry.attestation]}',
                f'- **Summary:** {_md_inline(entry.summary)}',
            ])
            for _, label, val in _detail_pairs(entry):
                if '\n' in val:
                    out.append(f'- **{label}:**')
                    out.append('')
                    out.append(_md_blockquote(val))
                else:
                    out.append(f'- **{label}:** {_md_inline(val)}')
            out.append('')

    if conversation_events:
        out.extend(['### Conversation link and unlink records', ''])
        for entry in conversation_events:
            out.extend([
                f'#### Entry {entry.seq}: {_md_inline(entry_type_label(entry.entry_type))} ({entry.timestamp})',
                '',
                f'- **Actor:** {_md_inline(_actor_display(entry))}',
                f'- **Producer:** {_md_code_span(entry.producer)}',
                f'- **Summary:** {_md_inline(entry.summary)}',
            ])
            for key, label, val in _detail_pairs(entry):
                if key == 'source_path':
                    _append_md_source_path(out, label, val)
                elif '\n' in val:
                    out.append(f'- **{label}:**')
                    out.append('')
                    out.append(_md_verbatim_block(val))
                else:
                    out.append(f'- **{label}:** {_md_inline(val)}')
            out.append('')

    if not ai_entries:
        out.extend([
            'No AI-assistance entries have been recorded in this chain.',
            '',
        ])

    # Section 3: Linked agent conversations IN FULL (unexcerpted).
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
            linked_entry_meta = (
                f'#{conv.linked_seq} ({_md_inline(conv.linked_at)}, {_md_inline(conv.linked_by)})'
                if conv.linked_at.strip()
                else f'#{conv.linked_seq} ({_md_inline(conv.linked_by)})'
            )
            out.extend([
                f'### Conversation {idx}: {_md_inline(conv.title)} ({_md_inline(fmt_label)})',
                '',
                f'- **Conversation ID:** {_md_code_span(conv.conversation_id)}',
                f'- **Transcript format:** {_md_inline(fmt_label)}',
            ])
            _append_md_source_path(out, 'Original source path', conv.source_path)
            out.extend([
                f'- **Content SHA-256:** {_md_code_span(conv.content_sha256) if conv.content_sha256 else "Not recorded"}',
                f'- **Byte size:** {conv.byte_size:,} bytes',
                f'- **Imported (UTC):** {_md_inline(conv.imported_at) if conv.imported_at else "Not recorded"}',
                f'- **Linked in entry:** {linked_entry_meta}',
            ])
            if conv.source_session_id:
                out.append(f'- **Source session ID:** {_md_code_span(conv.source_session_id)}')
            if conv.link_note:
                out.append('- **Link note:**')
                out.append('')
                out.append(_md_verbatim_block(conv.link_note))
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
                            out.extend(['', _md_verbatim_block(turn.text)])
                        if turn.thinking:
                            out.extend([
                                '',
                                '**Model reasoning / thinking:**',
                                '',
                                _md_verbatim_block(turn.thinking),
                            ])
                        if turn.tool_calls:
                            out.extend(['', '**Tool calls:**', ''])
                            for call in turn.tool_calls:
                                call_name = str(call.get('name') or 'tool')
                                call_id = str(call.get('call_id') or '')
                                id_part = f' ({_md_code_span(call_id)})' if call_id else ''
                                out.append(f'- {_md_code_span(call_name)}{id_part}')
                                if 'args' in call and call['args'] is not None:
                                    out.append('')
                                    out.append(_md_verbatim_block(_format_tool_call_args(call['args'])))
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
                f'- **Summary:** {_md_inline(entry.summary)}',
            ])
            is_conv_entry = entry.entry_type in ('conversation_linked', 'conversation_unlinked')
            for key, label, val in _detail_pairs(entry):
                if key == 'source_path' and is_conv_entry:
                    _append_md_source_path(out, label, val)
                elif '\n' in val:
                    out.append(f'- **{label}:**')
                    out.append('')
                    out.append(_md_verbatim_block(val) if is_conv_entry else _md_blockquote(val))
                else:
                    out.append(f'- **{label}:** {_md_inline(val)}')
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
            out.append(f'- {_md_code_span(issue.code)}{loc}: {_md_inline(issue.message)}')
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
.turn-tool-args {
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
  article.entry-card,
  article.conversation-card,
  article.transcript-turn,
  .alert-banner,
  .policy-box {
    border: 1px solid CanvasText;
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
  article.entry-card, .policy-box, .alert-banner {
    background: #ffffff;
    border: 1px solid #666666;
    break-inside: avoid;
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
) -> str:
    tag = f'h{heading_level}'
    heading_id = f'{anchor_id}-heading' if anchor_id else ''
    heading_attr = f' id="{_esc(heading_id)}"' if heading_id else ''
    article_attr = f' aria-labelledby="{_esc(heading_id)}"' if heading_id else ''
    li_attr = f' id="{_esc(anchor_id)}"' if anchor_id else ''

    if entry.entry_type == 'manual_ai_entry':
        tool = _detail_str(entry.details, 'tool', 'Manual AI entry')
        event_date = _detail_str(entry.details, 'event_date')
        heading_text = f'Entry {entry.seq}: {tool}' + (f' ({event_date})' if event_date else '')
    elif entry.actor.kind == 'agent':
        heading_text = f'Entry {entry.seq}: {entry_type_label(entry.entry_type)} — {entry.actor.name}'
    else:
        heading_text = f'Entry {entry.seq}: {entry_type_label(entry.entry_type)} — {_actor_display(entry)}'

    badges = [
        CATEGORY_LABELS[entry.category],
        _actor_display(entry),
    ]
    if entry.entry_type == 'manual_ai_entry':
        badges.append('Manual AI entry — attested by author')
    elif entry.attestation == 'user_attested':
        badges.append('Attested by author')

    pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('Sequence', f'#{entry.seq}'),
        ('Recorded (UTC)', _html_time(entry.timestamp)),
        ('Actor', _actor_display(entry)),
        ('Attestation', ATTESTATION_LABELS[entry.attestation]),
        ('Producer', _html_code(entry.producer)),
        ('Summary', entry.summary),
    ]

    code_detail_keys = {'conversation_id', 'content_sha256', 'source_path', 'archive_relpath', 'source_session_id'}
    time_detail_keys = {'event_date', 'imported_at'}
    for key, label, val in _detail_pairs(entry):
        raw_val = entry.details.get(key)
        if key in time_detail_keys and isinstance(raw_val, str) and raw_val.strip():
            pairs.append((label, _html_time(raw_val.strip())))
        elif key in code_detail_keys and isinstance(raw_val, str) and raw_val.strip():
            pairs.append((label, _html_code(raw_val if key == 'source_path' else raw_val.strip())))
        else:
            pairs.append((label, val))

    if include_hashes:
        pairs.append(('Entry ID', _html_code(entry.entry_id)))
        pairs.append(('Previous hash', _html_code(entry.prev_hash)))
        pairs.append(('Content hash', _html_code(entry.content_hash)))

    badge_html = ''.join(f'<span class="badge">{_esc(b)}</span>' for b in badges)
    return (
        f'<li{li_attr}><article class="entry-card"{article_attr}>'
        f'<{tag}{heading_attr}>{_esc(heading_text)}</{tag}>'
        f'<div class="badge-row">{badge_html}</div>'
        f'{_html_dl(pairs)}'
        '</article></li>'
    )


def _render_html_turn(
    turn: ConversationTurn,
    *,
    conv_index: int,
    author_label: str,
) -> str:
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
        normalized_text = turn.text.replace('\r\n', '\n').replace('\r', '\n')
        body_parts.append(f'<div class="turn-text">{_esc(normalized_text)}</div>')
    if turn.thinking:
        normalized_thinking = turn.thinking.replace('\r\n', '\n').replace('\r', '\n')
        body_parts.append(
            '<div class="turn-subblock">'
            '<p class="turn-sublabel"><strong>Model reasoning / thinking</strong></p>'
            f'<div class="turn-text">{_esc(normalized_thinking)}</div>'
            '</div>'
        )
    if turn.tool_calls:
        call_items: list[str] = []
        for call in turn.tool_calls:
            call_name = str(call.get('name') or 'tool')
            call_id = str(call.get('call_id') or '')
            id_html = f' (<code>{_esc(call_id)}</code>)' if call_id else ''
            args_html = ''
            if 'args' in call and call['args'] is not None:
                args_html = f'<pre class="turn-tool-args">{_esc(_format_tool_call_args(call["args"]))}</pre>'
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
) -> str:
    conv_anchor = f'linked-conversation-{index}'
    heading_id = f'{conv_anchor}-heading'
    fmt_label = conversation_format_label(conv.format)
    heading_text = f'Conversation {index}: {conv.title} ({fmt_label})'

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

    pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('Conversation ID', _html_code(conv.conversation_id)),
        ('Transcript format', fmt_label),
        ('Original source path', _html_code(conv.source_path) if conv.source_path.strip() else 'Not recorded'),
        ('Content SHA-256', _html_code(conv.content_sha256) if conv.content_sha256.strip() else 'Not recorded'),
        ('Byte size', f'{conv.byte_size:,} bytes'),
        ('Imported (UTC)', _html_time(conv.imported_at.strip()) if conv.imported_at.strip() else 'Not recorded'),
        ('Linked in entry', linked_display),
    ]
    if conv.source_session_id:
        pairs.append(('Source session ID', _html_code(conv.source_session_id)))
    if conv.link_note:
        pairs.append(('Link note', conv.link_note))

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
                _render_html_turn(turn, conv_index=index, author_label=author_label)
                for turn in parsed.turns
            )
            transcript_html = (
                f'<ol class="transcript-turns" aria-label="Full transcript for {_esc(conv.title)}">'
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
        f'<h3 id="{_esc(heading_id)}">{_esc(heading_text)}</h3>'
        f'<div class="badge-row">{badge_html}</div>'
        f'{_html_dl(pairs)}'
        f'{transcript_html}'
        '</article></li>'
    )


def render_html(
    entries: list[WorkRecordEntry],
    verification: VerificationResult,
    *,
    context: ExportContext | None = None,
    linked_conversations: list[LinkedConversationExport] | None = None,
) -> str:
    """Render a standalone, self-contained, screen-reader-friendly semantic HTML timeline."""
    ctx = context or ExportContext(project_id=verification.record_id)
    title = ctx.project_title.strip() or ctx.project_id
    generated_at = ctx.generated_at or utc_now()
    stats = summarize_entries(entries)
    author_entries = [e for e in entries if e.category == 'author_work']
    ai_entries = [e for e in entries if e.category == 'ai_assistance']
    manual_ai_entries = [e for e in ai_entries if e.entry_type == 'manual_ai_entry']
    conversation_events = [
        e for e in ai_entries if e.entry_type in ('conversation_linked', 'conversation_unlinked')
    ]
    agent_entries = [
        e
        for e in ai_entries
        if e.entry_type not in ('manual_ai_entry', 'conversation_linked', 'conversation_unlinked')
    ]
    conversations = list(linked_conversations or [])

    header_pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('Project ID', _html_code(ctx.project_id)),
    ]
    if ctx.parent_label.strip():
        header_pairs.append(('Scope', ctx.parent_label.strip()))
    header_pairs.extend([
        ('Integrity status', _verification_label(verification)),
        ('Recorded entries', str(stats['total_entries'])),
        ('Currently linked conversations', str(len(conversations))),
        ('Head SHA-256 hash', _html_code(verification.head_hash)),
        ('Exported (UTC)', _html_time(generated_at)),
    ])

    alert_html = ''
    if not verification.valid:
        alert_html = (
            '<div class="alert-banner" role="alert">'
            '<strong>Integrity warning:</strong> Hash-chain verification failed for this project work record. '
            'The entries or archived transcripts below may have been altered, removed, inserted, or reordered. '
            'Review the Integrity and verification section for exact details.'
            '</div>'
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
    ]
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

    if author_entries:
        author_items_html = '<ol class="entry-list">' + '\n'.join(
            _render_html_entry(e, heading_level=3, anchor_id=f'author-entry-{idx}')
            for idx, e in enumerate(author_entries, start=1)
        ) + '</ol>'
    else:
        author_items_html = '<p class="muted">No author-work entries have been recorded in this chain yet.</p>'

    # Section 2: AI assistance (SECOND).
    ai_meta: list[tuple[str, str | _TrustedHtml]] = [
        ('Total AI-assistance entries', str(stats['ai_assistance_count'])),
        ('Manual AI entries (attested by author)', str(stats['manual_ai_count'])),
        ('Recorded agent actions', str(stats['agent_action_count'])),
        ('Currently linked conversations', str(len(conversations))),
    ]
    if stats['conversation_link_event_count']:
        ai_meta.append(('Conversation link / unlink events', str(stats['conversation_link_event_count'])))
    if stats['manual_tools']:
        ai_meta.append(('Manual AI tools noted', ', '.join(stats['manual_tools'])))
    if stats['named_agents']:
        ai_meta.append(('Named agents recorded', ', '.join(stats['named_agents'])))

    ai_body_parts: list[str] = []
    if manual_ai_entries:
        manual_items = '\n'.join(
            _render_html_entry(e, heading_level=4, anchor_id=f'manual-ai-entry-{idx}')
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
            _render_html_entry(e, heading_level=4, anchor_id=f'agent-entry-{idx}')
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
            _render_html_entry(e, heading_level=4, anchor_id=f'conversation-event-{idx}')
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

    # Section 3: Linked agent conversations IN FULL (THIRD).
    if conversations:
        conversations_html = '<ol class="conversation-list">' + '\n'.join(
            _render_html_conversation(conv, index=idx, author_label=ctx.author_label)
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
            _render_html_entry(e, heading_level=3, anchor_id=f'entry-{idx}', include_hashes=True)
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
            + f': {_esc(issue.message)}</li>'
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
{policy_html}
</header>
<nav aria-label="Work record sections">
<ul>
<li><a href="#authors-work">Process summary: Author’s work</a></li>
<li><a href="#ai-assistance">AI assistance</a></li>
<li><a href="#linked-conversations">Linked agent conversations</a></li>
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
<section id="linked-conversations" aria-labelledby="linked-conversations-heading">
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
