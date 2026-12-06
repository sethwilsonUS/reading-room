"""Pure-stdlib self-contained submission bundle builder, renderer, and verifier.

Produces and verifies offline, screen-reader-friendly submission bundles
containing:

1. ``index.html`` — self-contained semantic HTML (zero scripts, zero external
   URLs, strict CSP, light/dark/high-contrast/forced-colors/print CSS, 320px/200%
   reflow), ordered strictly as:
   - Part 1: 1-page Hybrid Process Summary (Author's own work first, then compact
     recorded AI tallies, then the finalized AI disclosure statement & seal).
   - Part 2: Full Evidence Appendix (submitted file/seal metadata, pre-submission
     check details, proofreading passes/diffs/decisions, evidence attachments,
     unexcerpted linked conversations, complete chronological timeline, and
     chain/redaction/bundle verification summary).
2. ``index.md`` — matching Markdown document in the exact same Part 1 -> Part 2 order.
3. ``attachments/<attachment_id>/<filename>`` — unredacted evidence attachment
   files referenced by relative path and SHA-256.
4. ``submitted/<submission_id>/<filename>`` — archived byte-identical copy of
   the sealed ``.docx`` or ``.pdf`` submission when attached and unredacted.
5. ``manifest.json`` — strictly data-only machine-readable manifest carrying
   unredacted chain entries and attachment/submission file records, plus
   hash-only withheld placeholders for any redacted entries or attachments so
   offline verification continues cleanly around redacted gaps.

This module intentionally uses Python stdlib only with zero imports from
``book_library`` internals.
"""
from __future__ import annotations

import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Callable, Mapping, Sequence
import zipfile

from .chain import build_head, compute_checkpoint_hash, compute_content_hash, parse_strict_json
from .conversations import LinkedConversationExport, conversation_format_label, derive_conversation_links
from .export import (
    _HTML_STYLES,
    _TrustedHtml,
    _apply_note_field_redactions,
    _author_work_entries,
    _build_attachment_redaction_index,
    _build_redaction_indexes,
    _esc,
    _export_scope_label,
    _format_tool_call_args,
    _html_code,
    _html_dl,
    _html_time,
    _md_blockquote,
    _md_code_span,
    _md_escaped_blockquote,
    _md_inline,
    _md_verbatim_block,
    _note_category_segments,
    _redaction_target_summary,
    _render_html_conversation,
    _render_html_entry,
    _render_html_work_note,
    _segments_to_text,
    _speaker_role_badge,
    _transcript_records_summary,
    _turn_heading_text,
    _user_prompt_counts,
    _verification_label,
    is_entry_chain_tampered,
    summarize_entries,
)
from .fingerprint import compute_record_tag, parse_record_fingerprint
from .hybrid import LinkedAttachmentExport, derive_evidence_attachments, derive_work_notes
from .models import (
    ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE,
    ATTACHMENT_KIND_LABELS,
    BUNDLE_FORMAT_VERSION,
    ExportContext,
    GENESIS_HASH,
    GLOBAL_EXPORT_SCOPE,
    INLINE_TEXT_ATTACHMENT_EXTENSIONS,
    REDACTED_BUNDLE_NOTICE,
    SCHEMA_VERSION,
    WORK_NOTE_CATEGORY_LABELS,
    VerificationResult,
    WorkRecordEntry,
    is_strict_int,
    utc_now,
    validate_hex64,
    validate_identifier,
)
from .pre_submission import compute_ai_activity_tallies
from .proofreading import derive_proofreading_passes
from .redactions import ActiveRedaction, apply_redactions_to_segments, redactions_for_export
from .submission import derive_submission_seals

BUNDLE_MANIFEST_FILENAME = 'manifest.json'
BUNDLE_HTML_FILENAME = 'index.html'
BUNDLE_MARKDOWN_FILENAME = 'index.md'
ATTACHMENTS_BUNDLE_DIR = 'attachments'
SUBMITTED_BUNDLE_DIR = 'submitted'
MAX_BUNDLE_FILE_BYTES = 100 * 1024 * 1024
MAX_MANIFEST_BYTES = 32 * 1024 * 1024

_FILENAME_SLUG_RE = re.compile(r'[^a-z0-9]+')
_SAFE_LEAF_RE = re.compile(r'[^A-Za-z0-9._-]+')
_SCRIPT_TAG_RE = re.compile(r'<\s*script\b', re.IGNORECASE)
_EXTERNAL_TAG_URL_RE = re.compile(r'''(?:href|src|action)\s*=\s*["']\s*(?:https?:|//)''', re.IGNORECASE)

_MEDIA_TYPES_BY_EXT: dict[str, str] = {
    '.html': 'text/html; charset=utf-8',
    '.md': 'text/markdown; charset=utf-8',
    '.txt': 'text/plain; charset=utf-8',
    '.json': 'application/json; charset=utf-8',
    '.pdf': 'application/pdf',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
}

_BUNDLE_EXTRA_CSS = """\
.summary-banner {
  margin: 0.9rem 0;
  padding: 0.9rem 1.05rem;
  background: var(--surface);
  border: 1px solid var(--line);
  border-left: 4px solid var(--accent);
}
.disclosure-box {
  margin: 0.85rem 0;
  padding: 0.95rem 1.1rem;
  background: var(--user-bg);
  border: 1px solid var(--user-border);
  border-left: 5px solid var(--user-border);
}
.fingerprint-box {
  margin: 0.85rem 0;
  padding: 0.85rem 1rem;
  background: var(--surface);
  border: 1px solid var(--line);
  border-left: 4px solid var(--accent);
}
.summary-table {
  width: 100%;
  border-collapse: collapse;
  margin: 0.75rem 0;
}
.summary-table th,
.summary-table td {
  border: 1px solid var(--line);
  padding: 0.45rem 0.65rem;
  text-align: left;
  vertical-align: top;
}
.summary-table th {
  background: var(--badge-bg);
  font-weight: 700;
}
.compact-list {
  margin: 0.5rem 0 0.75rem;
  padding-left: 1.25rem;
}
.compact-list li + li {
  margin-top: 0.35rem;
}
.withheld-box {
  margin: 0.6rem 0;
  padding: 0.75rem 0.9rem;
  background: var(--redact-bg);
  color: var(--redact-ink);
  border: 1px solid var(--redact-border);
  border-left: 4px solid var(--redact-border);
}
@media print {
  nav.bundle-toc { display: none; }
  section.appendix-section { break-before: page; page-break-before: always; }
  article.entry-card,
  article.conversation-card,
  .summary-banner,
  .disclosure-box,
  .fingerprint-box { break-inside: avoid; }
}
"""


def safe_bundle_filename(record_id: str, project_title: str, fmt: str = 'zip') -> str:
    """Return a clean ASCII filename for a submission bundle archive or directory."""
    slug = _FILENAME_SLUG_RE.sub('-', (project_title or '').lower()).strip('-')[:60]
    if not slug:
        slug = _FILENAME_SLUG_RE.sub('-', record_id.lower()).strip('-')[:60] or 'project'
    if fmt == 'dir':
        return f'submission-bundle-{slug}'
    return f'submission-bundle-{slug}.zip'


def _sanitize_bundle_leaf(raw_filename: str, fallback_stem: str, extension: str) -> str:
    ext = (extension or '').strip().lower()
    if ext and not ext.startswith('.'):
        ext = f'.{ext}'
    name = (raw_filename or '').strip()
    if '/' in name or '\\' in name:
        name = Path(name).name
    stem = Path(name).stem if name else ''
    safe_stem = _SAFE_LEAF_RE.sub('-', stem).strip('.-')[:80] or fallback_stem
    return f'{safe_stem}{ext}'


def _validate_relative_bundle_path(relpath: Any) -> str:
    if not isinstance(relpath, str) or not relpath or relpath.startswith('/'):
        raise ValueError(f'Invalid bundle file path: {relpath!r}')
    if '\\' in relpath or any(ord(ch) < 32 or ord(ch) == 127 for ch in relpath):
        raise ValueError(f'Invalid characters in bundle file path: {relpath!r}')
    parts = relpath.split('/')
    if any(not part or part in ('.', '..') for part in parts):
        raise ValueError(f'Bundle file path cannot contain traversal segments: {relpath!r}')
    return relpath


def _demote_headings(html_fragment: str, delta: int = 1) -> str:
    """Shift HTML heading levels down cleanly so imported cards obey page outline."""
    def _replace(match: re.Match[str]) -> str:
        slash = match.group(1)
        level = min(6, int(match.group(2)) + delta)
        return f'<{slash}h{level}'

    return re.sub(r'<(/?)h([1-5])\b', _replace, html_fragment)


def _html_trusted(raw: str) -> _TrustedHtml:
    return _TrustedHtml(raw)


def _normalize_entry_dict(entry: WorkRecordEntry) -> dict[str, Any]:
    return entry.to_dict()


def _assert_no_floats(value: Any, path: str = 'manifest') -> None:
    if isinstance(value, float):
        raise ValueError(f'Bundle manifest contains a disallowed float at {path}.')
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_no_floats(item, f'{path}.{key}')
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f'{path}[{idx}]')


def _build_redacted_entry_set(matching_redactions: Sequence[ActiveRedaction]) -> dict[str, list[str]]:
    by_entry: dict[str, list[str]] = {}
    for red in matching_redactions:
        if red.target_kind == 'entry' and red.entry_id:
            by_entry.setdefault(red.entry_id, [])
            if red.redaction_id not in by_entry[red.entry_id]:
                by_entry[red.entry_id].append(red.redaction_id)
    return by_entry


def _build_redacted_attachment_set(matching_redactions: Sequence[ActiveRedaction]) -> dict[str, list[str]]:
    by_att: dict[str, list[str]] = {}
    for red in matching_redactions:
        if red.target_kind == 'attachment' and red.attachment_id:
            by_att.setdefault(red.attachment_id, [])
            if red.redaction_id not in by_att[red.attachment_id]:
                by_att[red.attachment_id].append(red.redaction_id)
    return by_att


def _extract_latest_pre_submission(entries: Sequence[WorkRecordEntry]) -> dict[str, Any] | None:
    latest: WorkRecordEntry | None = None
    for entry in entries:
        if entry.entry_type == 'pre_submission_check':
            latest = entry
    if latest is None or not isinstance(latest.details, dict):
        return None
    return {
        'seq': latest.seq,
        'entry_id': latest.entry_id,
        'timestamp': latest.timestamp,
        'actor': latest.actor.to_dict(),
        'details': dict(latest.details),
    }


def _build_manifest_head(
    entries: Sequence[WorkRecordEntry],
    verification: VerificationResult,
    *,
    withhold_content: bool,
) -> dict[str, Any] | None:
    if withhold_content or verification.entry_count < 1 or not entries:
        return None
    last = entries[-1]
    return build_head(
        record_id=verification.record_id,
        entry_count=verification.entry_count,
        head_seq=verification.head_seq,
        head_hash=verification.head_hash,
        updated_at=last.timestamp,
    )


def _format_proofread_totals(passes: Sequence[dict[str, Any]]) -> dict[str, int]:
    totals = {
        'passes': len(passes),
        'proposed_edits': 0,
        'comments': 0,
        'adopted': 0,
        'rejected': 0,
        'rewritten': 0,
        'ambiguous': 0,
        'pending': 0,
        'clean_passes': 0,
    }
    for p in passes:
        edits = p.get('edits') or []
        comments = p.get('comments') or []
        totals['proposed_edits'] += len(edits)
        totals['comments'] += len(comments)
        if p.get('clean_pass'):
            totals['clean_passes'] += 1
        for ed in edits:
            cls = str(ed.get('classification') or 'pending')
            if cls in ('adopted', 'rejected', 'rewritten', 'ambiguous'):
                totals[cls] += 1
            else:
                totals['pending'] += 1
    return totals


def _note_has_redacted_entry(note: dict[str, Any], redacted_entry_ids: Mapping[str, list[str]]) -> bool:
    for key in ('created_entry_id', 'content_entry_id', 'latest_entry_id', 'entry_id'):
        val = str(note.get(key) or '').strip()
        if val and val in redacted_entry_ids:
            return True
    for rev in note.get('revisions') or ():
        if isinstance(rev, dict):
            val = str(rev.get('entry_id') or '').strip()
            if val and val in redacted_entry_ids:
                return True
    return False


def _redact_plain_if_entry_redacted(
    text: str,
    entry_id: str,
    redacted_entry_ids: Mapping[str, list[str]],
    *,
    withhold_content: bool,
) -> str:
    if withhold_content or (entry_id and entry_id in redacted_entry_ids):
        return REDACTED_BUNDLE_NOTICE
    return text


def _build_bundle_seal_view(
    raw_seal: dict[str, Any],
    *,
    submission_files: Mapping[str, tuple[bytes, str]],
    redacted_entry_ids: Mapping[str, list[str]],
    withhold_content: bool,
) -> tuple[dict[str, Any], tuple[str, bytes, str, str] | None]:
    """Return manifest-safe seal dict plus optional bundled submitted file tuple."""
    sub_id = str(raw_seal['submission_id'])
    seal_entry_id = str(raw_seal['entry_id'])
    fp_info = raw_seal.get('post_seal_fingerprint')
    fp_view: dict[str, Any] | None = None
    if isinstance(fp_info, dict):
        fp_eid = str(fp_info.get('entry_id') or '')
        if withhold_content or (fp_eid and fp_eid in redacted_entry_ids):
            fp_view = {
                'entry_id': fp_eid,
                'seq': fp_info.get('seq'),
                'redacted': True,
                'redaction_notice': REDACTED_BUNDLE_NOTICE,
                'redaction_ids': list(redacted_entry_ids.get(fp_eid, [])),
            }
        else:
            fp_view = {
                'entry_id': fp_eid,
                'seq': fp_info.get('seq'),
                'timestamp': fp_info.get('timestamp'),
                'fingerprint': fp_info.get('fingerprint'),
                'spoken_summary': fp_info.get('spoken_summary'),
                'captured_at': fp_info.get('captured_at'),
                'record_tag': fp_info.get('record_tag'),
                'fingerprinted_seq': fp_info.get('fingerprinted_seq'),
                'fingerprinted_hash': fp_info.get('fingerprinted_hash'),
                'format_version': fp_info.get('format_version'),
                'redacted': False,
            }

    if withhold_content or seal_entry_id in redacted_entry_ids:
        return (
            {
                'submission_id': sub_id,
                'seal_seq': raw_seal['seq'],
                'seal_entry_id': seal_entry_id,
                'seal_hash': raw_seal['seal_hash'],
                'sealed_head_seq': raw_seal['sealed_head_seq'],
                'sealed_head_hash': raw_seal['sealed_head_hash'],
                'has_submitted_file': bool(raw_seal.get('has_submitted_file')),
                'submission_mode': raw_seal['submission_mode'],
                'file_sha256': raw_seal.get('file_sha256'),
                'byte_size': raw_seal.get('byte_size'),
                'bundle_path': None,
                'redacted': True,
                'redaction_notice': REDACTED_BUNDLE_NOTICE,
                'redaction_ids': list(redacted_entry_ids.get(seal_entry_id, [])),
                'post_seal_fingerprint': fp_view,
            },
            None,
        )

    has_file = bool(raw_seal.get('has_submitted_file'))
    bundled_file: tuple[str, bytes, str, str] | None = None
    bundle_path: str | None = None
    integrity_error = str(raw_seal.get('integrity_error') or '')

    if has_file and sub_id in submission_files and not integrity_error:
        raw_bytes, archived_fn = submission_files[sub_id]
        ext = str(raw_seal.get('extension') or Path(archived_fn).suffix or '')
        leaf = _sanitize_bundle_leaf(archived_fn or str(raw_seal.get('raw_filename') or ''), sub_id, ext)
        bundle_path = f'{SUBMITTED_BUNDLE_DIR}/{sub_id}/{leaf}'
        media_type = _MEDIA_TYPES_BY_EXT.get(ext.lower(), 'application/octet-stream')
        bundled_file = (bundle_path, raw_bytes, 'submitted_file', media_type)

    return (
        {
            'submission_id': sub_id,
            'seal_seq': raw_seal['seq'],
            'seal_entry_id': seal_entry_id,
            'seal_hash': raw_seal['seal_hash'],
            'timestamp': raw_seal['timestamp'],
            'sealed_head_seq': raw_seal['sealed_head_seq'],
            'sealed_head_hash': raw_seal['sealed_head_hash'],
            'has_submitted_file': has_file,
            'submission_mode': raw_seal['submission_mode'],
            'extension': raw_seal.get('extension') if has_file else None,
            'raw_filename': raw_seal.get('raw_filename') if has_file else None,
            'file_sha256': raw_seal.get('file_sha256') if has_file else None,
            'byte_size': raw_seal.get('byte_size') if has_file else None,
            'bundle_path': bundle_path,
            'disclosure_text': raw_seal.get('disclosure_text') or '',
            'note': raw_seal.get('note') or '',
            'actor': raw_seal.get('actor'),
            'archive_verified': bool(raw_seal.get('archive_verified', True)),
            'integrity_error': integrity_error,
            'redacted': False,
            'post_seal_fingerprint': fp_view,
        },
        bundled_file,
    )


def _render_bundle_markdown(
    *,
    entries: Sequence[WorkRecordEntry],
    verification: VerificationResult,
    ctx: ExportContext,
    generated_at: str,
    resolved_scope: str,
    matching_redactions: Sequence[ActiveRedaction],
    withhold_content: bool,
    redacted_entry_ids: Mapping[str, list[str]],
    redacted_att_ids: Mapping[str, list[str]],
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    turn_redactions: dict[tuple[str, int, str], list[ActiveRedaction]],
    att_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    notes_state: dict[str, Any],
    tallies: dict[str, Any],
    passes: Sequence[dict[str, Any]],
    latest_pre_sub: dict[str, Any] | None,
    seal_views: Sequence[dict[str, Any]],
    attachment_views: Sequence[dict[str, Any]],
    linked_attachments: Sequence[LinkedAttachmentExport],
    linked_conversations: Sequence[LinkedConversationExport],
    known_conv_ids: set[str],
    planned_file_digests: Sequence[dict[str, Any]],
) -> str:
    title = ctx.project_title.strip() or ctx.project_id
    lines: list[str] = [
        f'# Submission Process & Evidence Bundle: {_md_inline(title)}',
        '',
        f'- **Project ID:** {_md_code_span(ctx.project_id)}',
    ]
    if ctx.parent_label.strip():
        lines.append(f'- **Scope:** {_md_inline(ctx.parent_label.strip())}')
    lines.extend([
        f'- **Author:** {_md_inline(ctx.author_label.strip() or "Author")}',
        f'- **Generated (UTC):** {_md_inline(generated_at)}',
        f'- **Integrity status:** {_md_inline(_verification_label(verification))}',
        f'- **Bundle schema / format version:** `v{BUNDLE_FORMAT_VERSION}` (chain `v{SCHEMA_VERSION}`)',
    ])
    if resolved_scope != GLOBAL_EXPORT_SCOPE or matching_redactions:
        lines.append(f'- **Export scope:** {_md_inline(_export_scope_label(resolved_scope))}')
    if matching_redactions:
        lines.append(
            f'- **Visible export redactions applied:** {len(matching_redactions)} '
            f'(redacted items carry only hashes and "{REDACTED_BUNDLE_NOTICE}")'
        )
    if ctx.ai_policy.strip():
        lines.extend(['', '**Course or project AI policy:**', '', _md_blockquote(ctx.ai_policy.strip())])

    # Part 1: 1-page Hybrid Process Summary (Author FIRST -> AI Tallies -> Disclosure & Seal)
    lines.extend([
        '',
        '---',
        '',
        '## 1. Hybrid Process Summary',
        '',
        '> Scope note: This summary presents author-attributed research, reading, notes, and editorial work first, followed by compact recorded AI tallies and the finalized AI disclosure statement.',
        '',
        '### 1.1 Author’s own work',
        '',
        f'> **Assistive technology note:** {ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE}',
        '',
    ])
    author_entries = _author_work_entries(list(entries), notes_state)
    confirmed_notes = notes_state.get('confirmed') or []
    pending_notes = notes_state.get('pending') or []
    process_atts = [att for att in attachment_views if att.get('kind') == 'process_evidence']
    read_units_count = sum(1 for e in entries if e.entry_type == 'reading_marked')
    reading_opened_count = sum(1 for e in entries if e.entry_type == 'reading_opened')
    quotation_verifications_count = sum(1 for e in entries if e.entry_type in ('quotation_verified', 'citation_verified'))
    selection_count = sum(1 for e in entries if e.entry_type == 'selection_created')
    snapshot_count = sum(1 for e in entries if e.entry_type == 'draft_snapshot')
    decision_count = sum(1 for e in entries if e.entry_type == 'editorial_decision')
    read_aloud_count = sum(1 for e in entries if e.entry_type == 'read_aloud')

    lines.extend([
        f'- **Author-attributed entries:** {len(author_entries)}',
        f'- **Confirmed Work notes:** {len(confirmed_notes)}',
        f'- **Library reading / selections / verifications:** {read_units_count} marked read, {reading_opened_count} opened, {selection_count} selection(s), {quotation_verifications_count} quotation/citation verification(s)',
        f'- **Process-evidence attachments:** {len(process_atts)}',
        f'- **Draft snapshots & author editorial decisions:** {snapshot_count} snapshot(s), {decision_count} editorial decision(s)',
        f'- **Assistive technology (read-aloud, never AI assistance):** {read_aloud_count}',
        '',
    ])

    if not withhold_content and confirmed_notes:
        lines.append('**Confirmed Work notes (attested by author):**')
        lines.append('')
        for note in confirmed_notes:
            if _note_has_redacted_entry(note, redacted_entry_ids):
                lines.append(f'- Work note ({_md_code_span(str(note.get("note_id") or ""))}): {REDACTED_BUNDLE_NOTICE}')
                continue
            cat_text = _segments_to_text(_note_category_segments(note, entry_redactions))
            date_text = _apply_note_field_redactions(
                note, 'note_date', str(note.get('note_date') or ''), entry_redactions
            )
            body_text = _apply_note_field_redactions(
                note, 'text', str(note.get('text') or ''), entry_redactions
            )
            src = str(note.get('source') or '').strip()
            src_suffix = ''
            if src:
                src_text = _apply_note_field_redactions(note, 'source', src, entry_redactions)
                src_suffix = f' [Source: {_md_inline(src_text)}]'
            lines.append(f'- **{_md_inline(cat_text)}** ({_md_inline(date_text)}){src_suffix}: {_md_inline(body_text)}')
        lines.append('')

    if process_atts:
        lines.append('**Process-evidence attachments:**')
        lines.append('')
        for att in process_atts:
            if att.get('redacted'):
                lines.append(
                    f'- {_md_code_span(str(att["attachment_id"]))} (SHA-256 {_md_code_span(str(att["content_sha256"]))}): {REDACTED_BUNDLE_NOTICE}'
                )
            else:
                bpath = att.get('bundle_path')
                path_part = f' -> [{_md_inline(str(att["raw_filename"]))}]({bpath})' if bpath else ''
                lines.append(
                    f'- **{_md_inline(str(att.get("source_label") or ""))}**{path_part} ({_md_code_span(str(att["attachment_id"]))}, SHA-256 {_md_code_span(str(att["content_sha256"]))})'
                )
        lines.append('')

    # 1.2 AI Tallies
    lines.extend([
        '### 1.2 Recorded AI Assistance Tallies',
        '',
    ])
    breakdown = tallies.get('agent_cli_breakdown') or {}
    proof_totals = _format_proofread_totals(passes)
    lines.extend([
        f'- **Agent CLI source lookups & actions:** {tallies.get("agent_cli_action_count", 0)} '
        f'(search: {breakdown.get("search", 0)}, read: {breakdown.get("read", 0)}, '
        f'selection: {breakdown.get("selection", 0)}, citation: {breakdown.get("citation", 0)}, '
        f'action: {breakdown.get("action", 0)})',
    ])
    if latest_pre_sub is not None and not withhold_content:
        ps_eid = str(latest_pre_sub['entry_id'])
        if ps_eid in redacted_entry_ids:
            lines.append(f'- **Pre-submission quotation check:** {REDACTED_BUNDLE_NOTICE}')
        else:
            ps_det = latest_pre_sub['details']
            ready_text = 'Ready (soft gate)' if ps_det.get('ready') else f'{ps_det.get("blocking_count", 0)} unacknowledged blocking item(s)'
            lines.append(
                f'- **Pre-submission quotation check ({_md_inline(str(ps_det.get("draft_filename") or "draft"))}):** '
                f'{ps_det.get("quotation_count", 0)} quotation(s) checked, '
                f'{ps_det.get("quotation_open_discrepancies", 0)} open discrepancy/ies, status: {_md_inline(ready_text)}'
            )
    else:
        lines.append('- **Pre-submission quotation check:** No recorded pre-submission check entry.')
    lines.extend([
        f'- **Proofreading passes:** {proof_totals["passes"]} pass(es), {proof_totals["proposed_edits"]} proposed edit(s) '
        f'(adopted: {proof_totals["adopted"]}, rejected: {proof_totals["rejected"]}, '
        f'rewritten: {proof_totals["rewritten"]}, ambiguous: {proof_totals["ambiguous"]}, '
        f'pending/unreconciled: {proof_totals["pending"]}), {proof_totals["comments"]} substantive comment(s)',
        f'- **Linked & attached AI chats:** {tallies.get("linked_conversation_count", 0)} linked conversation(s), '
        f'{tallies.get("external_chat_attachment_count", 0)} external chat attachment(s)',
        f'- **Manual AI entries:** {tallies.get("manual_ai_count", 0)}'
        + (f' ({", ".join(_md_inline(t) for t in tallies.get("manual_tools") or [])})' if tallies.get('manual_tools') else ''),
        f'- **Unconfirmed agent-dictated Work notes (pending):** {len(pending_notes)}',
        '',
    ])

    # 1.3 Finalized AI Disclosure Statement & Seal
    lines.extend([
        '### 1.3 Finalized AI Disclosure Statement',
        '',
    ])
    latest_seal = seal_views[-1] if seal_views else None
    if latest_seal is None:
        lines.append('No Submission seal has been recorded yet for this project.')
    elif latest_seal.get('redacted'):
        lines.append(
            f'- **Submission seal:** {_md_code_span(str(latest_seal["submission_id"]))} '
            f'(seq #{latest_seal["seal_seq"]}, hash {_md_code_span(str(latest_seal["seal_hash"]))}): {REDACTED_BUNDLE_NOTICE}'
        )
    else:
        lines.append(f'- **Submission seal ID:** {_md_code_span(str(latest_seal["submission_id"]))}')
        lines.append(f'- **Sealed at (UTC):** {_md_inline(str(latest_seal.get("timestamp") or ""))}')
        lines.append(
            f'- **Pre-seal chain head:** sequence #{latest_seal["sealed_head_seq"]} '
            f'({_md_code_span(str(latest_seal["sealed_head_hash"]))})'
        )
        if latest_seal.get('has_submitted_file'):
            bpath = latest_seal.get('bundle_path')
            file_label = _md_inline(str(latest_seal.get('raw_filename') or 'submitted file'))
            link_text = f'[{file_label}]({bpath})' if bpath else file_label
            lines.append(
                f'- **Submitted file:** {link_text} ({int(latest_seal.get("byte_size") or 0):,} bytes, '
                f'SHA-256 {_md_code_span(str(latest_seal.get("file_sha256") or ""))})'
            )
        else:
            lines.append('- **Submitted file:** Submitted without an attached file (`no_file_attached`)')
        fp = latest_seal.get('post_seal_fingerprint')
        if isinstance(fp, dict):
            if fp.get('redacted'):
                lines.append(f'- **Post-seal Record fingerprint:** {REDACTED_BUNDLE_NOTICE}')
            else:
                lines.append(
                    f'- **Post-seal Record fingerprint (for LMS submission comment):** {_md_code_span(str(fp.get("fingerprint") or ""))}'
                )
        lines.extend(['', '**Finalized disclosure statement:**', '', _md_blockquote(str(latest_seal.get('disclosure_text') or ''))])

    # Part 2: Full Evidence Appendix
    lines.extend([
        '',
        '---',
        '',
        '## 2. Full Evidence Appendix',
        '',
        '### 2.1 Submission Seal & Archived File Metadata',
        '',
    ])
    if not seal_views:
        lines.append('No Submission seal entries recorded.')
    else:
        for seal in seal_views:
            if seal.get('redacted'):
                lines.append(
                    f'- **Seal #{seal["seal_seq"]} ({_md_code_span(str(seal["submission_id"]))}):** {REDACTED_BUNDLE_NOTICE} '
                    f'(seal hash {_md_code_span(str(seal["seal_hash"]))})'
                )
                continue
            lines.append(f'#### Submission seal #{seal["seal_seq"]}: {_md_code_span(str(seal["submission_id"]))}')
            lines.append('')
            lines.append(f'- **Sealed (UTC):** {_md_inline(str(seal.get("timestamp") or ""))}')
            lines.append(f'- **Seal entry hash:** {_md_code_span(str(seal["seal_hash"]))}')
            lines.append(f'- **Sealed pre-seal head:** seq #{seal["sealed_head_seq"]} ({_md_code_span(str(seal["sealed_head_hash"]))})')
            if seal.get('has_submitted_file'):
                bpath = seal.get('bundle_path')
                fn = _md_inline(str(seal.get('raw_filename') or 'submitted'))
                lines.append(f'- **Submitted copy:** {f"[{fn}]({bpath})" if bpath else fn}')
                lines.append(f'- **Submitted SHA-256:** {_md_code_span(str(seal.get("file_sha256") or ""))}')
                lines.append(f'- **Submitted byte size:** {int(seal.get("byte_size") or 0):,} bytes')
            else:
                lines.append('- **Submitted copy:** Submitted without an attached file (`no_file_attached`)')
            if seal.get('note'):
                lines.append(f'- **Submission note:** {_md_inline(str(seal["note"]))}')
            fp = seal.get('post_seal_fingerprint')
            if isinstance(fp, dict):
                if fp.get('redacted'):
                    lines.append(f'- **Post-seal Record fingerprint:** {REDACTED_BUNDLE_NOTICE}')
                else:
                    lines.append(f'- **Post-seal Record fingerprint:** {_md_code_span(str(fp.get("fingerprint") or ""))}')
                    if fp.get('spoken_summary'):
                        lines.append(f'- **Spoken verification summary:** {_md_inline(str(fp["spoken_summary"]))}')
            lines.append('')
    lines.append('')

    # 2.2 Pre-submission check & quotation reports
    lines.extend([
        '### 2.2 Pre-Submission Check & Quotation Report Details',
        '',
    ])
    pre_sub_entries = [e for e in entries if e.entry_type == 'pre_submission_check']
    quotation_entries = [
        e for e in entries
        if e.entry_type in ('quotation_verified', 'citation_verified', 'quotation_check_acknowledged', 'pre_submission_acknowledged')
    ]
    if not pre_sub_entries and not quotation_entries:
        lines.append('No pre-submission check or quotation verification records present.')
    else:
        for e in pre_sub_entries:
            if withhold_content or e.entry_id in redacted_entry_ids:
                lines.append(f'- Pre-submission check #{e.seq} ({_md_code_span(e.entry_id)}): {REDACTED_BUNDLE_NOTICE}')
                continue
            det = e.details
            lines.append(
                f'- **Check #{e.seq}** ({_md_inline(e.timestamp)}): checked `{_md_inline(str(det.get("draft_filename") or ""))}` '
                f'(SHA-256 {_md_code_span(str(det.get("draft_sha256") or ""))}), '
                f'quotations checked={det.get("quotation_count", 0)}, open discrepancies={det.get("quotation_open_discrepancies", 0)}, '
                f'blocking={det.get("blocking_count", 0)}, acknowledged={det.get("acknowledged_count", 0)}'
            )
        for e in quotation_entries:
            if withhold_content or e.entry_id in redacted_entry_ids:
                lines.append(f'- Quotation record #{e.seq} ({_md_code_span(e.entry_id)}): {REDACTED_BUNDLE_NOTICE}')
                continue
            lines.append(f'- **#{e.seq} ({_md_inline(e.entry_type)})**: {_md_inline(e.summary)} ({_md_inline(e.timestamp)})')
    lines.append('')

    # 2.3 Proofreading passes & diffs
    lines.extend([
        '### 2.3 Proofreading Passes, Proposed Edits & Editorial Decisions',
        '',
    ])
    if not passes:
        lines.append('No proofreading passes recorded.')
    else:
        for p in passes:
            lines.append(
                f'#### Pass {_md_code_span(str(p.get("pass_id") or ""))} — {_md_inline(str(p.get("filename") or "draft"))} '
                f'({_md_inline(str(p.get("snapshot_date") or ""))})'
            )
            lines.append('')
            lines.append(f'- **Snapshot ID / SHA-256:** {_md_code_span(str(p.get("snapshot_id") or ""))} / {_md_code_span(str(p.get("snapshot_sha256") or ""))}')
            edits = p.get('edits') or []
            if edits:
                lines.append('- **Proposed mechanics edits & decisions:**')
                for ed in edits:
                    eid = str(ed.get('entry_id') or '')
                    if withhold_content or (eid and eid in redacted_entry_ids):
                        lines.append(f'  - Edit {_md_code_span(str(ed.get("edit_id") or ""))}: {REDACTED_BUNDLE_NOTICE}')
                        continue
                    lines.append(
                        f'  - `{_md_inline(str(ed.get("category") or ""))}` [{_md_inline(str(ed.get("classification") or "pending"))}]: '
                        f'"{_md_inline(str(ed.get("before") or ""))}" -> "{_md_inline(str(ed.get("after") or ""))}"'
                    )
            comments = p.get('comments') or []
            if comments:
                lines.append('- **Substantive comments (not auto-applied):**')
                for cm in comments:
                    cid = str(cm.get('entry_id') or '')
                    if withhold_content or (cid and cid in redacted_entry_ids):
                        lines.append(f'  - Comment {_md_code_span(str(cm.get("comment_id") or ""))}: {REDACTED_BUNDLE_NOTICE}')
                        continue
                    lines.append(f'  - ({_md_inline(str(cm.get("topic") or "comment"))}) {_md_inline(str(cm.get("comment") or ""))}')
            lines.append('')
    lines.append('')

    # 2.4 Evidence attachments (bundled + inline)
    lines.extend([
        '### 2.4 Evidence Attachments (Inline & Bundled Files)',
        '',
    ])
    att_by_id = {att.attachment_id: att for att in linked_attachments}
    if not attachment_views:
        lines.append('No linked evidence attachments present.')
    else:
        for att_view in attachment_views:
            aid = str(att_view['attachment_id'])
            if att_view.get('redacted'):
                lines.extend([
                    f'#### Evidence attachment {_md_code_span(aid)}',
                    '',
                    f'- **Content SHA-256:** {_md_code_span(str(att_view["content_sha256"]))}',
                    f'- **Byte size:** {int(att_view.get("byte_size") or 0):,} bytes',
                    f'- **Status:** {REDACTED_BUNDLE_NOTICE}',
                    '',
                ])
                continue
            att_obj = att_by_id.get(aid)
            bpath = att_view.get('bundle_path')
            kind_label = ATTACHMENT_KIND_LABELS.get(str(att_view.get('kind') or ''), str(att_view.get('kind') or ''))
            lines.extend([
                f'#### Evidence attachment: {_md_inline(str(att_view.get("source_label") or ""))} — {_md_inline(str(att_view.get("raw_filename") or ""))}',
                '',
                f'- **Attachment ID:** {_md_code_span(aid)}',
                f'- **Kind:** {_md_inline(kind_label)}',
                f'- **Byte size:** {int(att_view.get("byte_size") or 0):,} bytes',
                f'- **Content SHA-256:** {_md_code_span(str(att_view["content_sha256"]))}',
            ])
            if bpath:
                lines.append(f'- **Bundled file path:** [{_md_inline(str(att_view.get("raw_filename") or bpath))}]({bpath})')
            if att_obj is not None and att_obj.extension in INLINE_TEXT_ATTACHMENT_EXTENSIONS and att_obj.inline_text is not None:
                segs, _ = apply_redactions_to_segments(att_obj.inline_text, att_redactions.get((aid, 'content'), []))
                lines.append('- **Inline archived text:**')
                lines.append('')
                lines.append(_md_escaped_blockquote(_segments_to_text(segs)))
            lines.append('')

    # 2.5 Linked conversations
    lines.extend([
        '### 2.5 Linked Agent Conversations (Complete Transcripts)',
        '',
    ])
    if not linked_conversations:
        lines.append('No currently linked agent conversations.')
    else:
        for idx, conv in enumerate(linked_conversations, start=1):
            fmt_label = conversation_format_label(conv.format)
            if withhold_content:
                lines.extend([
                    f'#### Conversation {idx} ({_md_inline(fmt_label)})',
                    '',
                    f'- **Linked in entry:** #{conv.linked_seq}',
                    f'- **Transcript:** {REDACTED_BUNDLE_NOTICE}',
                    '',
                ])
                continue
            title_segs, _ = apply_redactions_to_segments(
                conv.title,
                entry_redactions.get((conv.linked_entry_id, 'details.title'), []) if conv.linked_entry_id else [],
            )
            title_txt = _segments_to_text(title_segs) or conv.title
            lines.extend([
                f'#### Conversation {idx}: {_md_inline(title_txt)} ({_md_inline(fmt_label)})',
                '',
                f'- **Conversation ID:** {_md_code_span(conv.conversation_id)}',
                f'- **Content SHA-256:** {_md_code_span(conv.content_sha256)}',
                f'- **Byte size:** {conv.byte_size:,} bytes',
                f'- **Linked in entry:** #{conv.linked_seq} ({_md_inline(conv.linked_at)})',
                '',
            ])
            if conv.integrity_error:
                lines.append(f'> **Archive integrity warning:** {_md_inline(conv.integrity_error)}')
                lines.append('')
            elif conv.parsed is not None and conv.parsed.turns:
                for turn in conv.parsed.turns:
                    heading = _turn_heading_text(turn, author_label=ctx.author_label.strip() or 'Author')
                    lines.append(f'##### {_md_inline(heading)}')
                    lines.append('')
                    text_segs, _ = apply_redactions_to_segments(
                        turn.text,
                        turn_redactions.get((conv.conversation_id, turn.index, 'text'), []),
                    )
                    if text_segs:
                        lines.append(_md_escaped_blockquote(_segments_to_text(text_segs)))
                    else:
                        lines.append('_No message text._')
                    if turn.thinking:
                        think_segs, _ = apply_redactions_to_segments(
                            turn.thinking,
                            turn_redactions.get((conv.conversation_id, turn.index, 'thinking'), []),
                        )
                        lines.append('**Reasoning / thinking text:**')
                        lines.append(_md_escaped_blockquote(_segments_to_text(think_segs)))
                    for tc_idx, tc in enumerate(turn.tool_calls):
                        tc_name = str(tc.get('name') or 'tool')
                        lines.append(f'- Tool call `{_md_inline(tc_name)}`')
                        if 'args' in tc and tc['args'] is not None:
                            raw_args = _format_tool_call_args(tc['args'])
                            arg_segs, _ = apply_redactions_to_segments(
                                raw_args,
                                turn_redactions.get((conv.conversation_id, turn.index, f'tool_call.{tc_idx}.args'), []),
                            )
                            lines.append(_md_verbatim_block(_segments_to_text(arg_segs)))
                    lines.append('')

    # 2.6 Complete chronological timeline
    lines.extend([
        '### 2.6 Complete Chronological Work-Record Timeline',
        '',
    ])
    if not entries:
        lines.append('No entries recorded yet.')
    else:
        for entry in entries:
            if withhold_content or entry.entry_id in redacted_entry_ids:
                lines.extend([
                    f'#### Entry #{entry.seq} ({_md_code_span(entry.entry_id)})',
                    '',
                    f'- **Status:** {REDACTED_BUNDLE_NOTICE}',
                    f'- **Previous hash:** {_md_code_span(entry.prev_hash)}',
                    f'- **Entry hash:** {_md_code_span(entry.content_hash)}',
                    '',
                ])
                continue
            lines.extend([
                f'#### Entry #{entry.seq}: {_md_inline(entry.summary)}',
                '',
                f'- **Entry ID:** {_md_code_span(entry.entry_id)}',
                f'- **Type:** {_md_code_span(entry.entry_type)} ({_md_inline(entry.category)}, {_md_inline(entry.attestation)})',
                f'- **Actor:** {_md_inline(entry.actor.name)} ({_md_inline(entry.actor.kind)})',
                f'- **Timestamp:** {_md_inline(entry.timestamp)}',
                f'- **Previous hash:** {_md_code_span(entry.prev_hash)}',
                f'- **Entry hash:** {_md_code_span(entry.content_hash)}',
                '',
            ])

    # 2.7 Verification & Manifest summary
    lines.extend([
        '### 2.7 Chain, Redaction & Bundle Verification Summary',
        '',
        f'- **Verification status:** {_md_inline(_verification_label(verification))}',
        f'- **Entry count:** {verification.entry_count}',
        f'- **Head sequence:** #{verification.head_seq}',
        f'- **Head hash:** {_md_code_span(verification.head_hash)}',
        f'- **Bundled non-manifest files:** {len(planned_file_digests)} (listed with SHA-256 in `manifest.json`)',
        '',
    ])
    if planned_file_digests:
        for fmeta in planned_file_digests:
            lines.append(
                f'- `{fmeta["path"]}` — {int(fmeta["byte_size"]):,} bytes, SHA-256 {_md_code_span(str(fmeta["sha256"]))}'
            )
        lines.append('')
    if verification.issues:
        lines.append('**Detected integrity issues:**')
        lines.append('')
        for iss in verification.issues:
            lines.append(f'- `{iss.code}`: {_md_inline(iss.message)}')
        lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


def _render_bundle_html(
    *,
    entries: Sequence[WorkRecordEntry],
    verification: VerificationResult,
    ctx: ExportContext,
    generated_at: str,
    resolved_scope: str,
    matching_redactions: Sequence[ActiveRedaction],
    withhold_content: bool,
    redacted_entry_ids: Mapping[str, list[str]],
    redacted_att_ids: Mapping[str, list[str]],
    entry_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    turn_redactions: dict[tuple[str, int, str], list[ActiveRedaction]],
    att_redactions: dict[tuple[str, str], list[ActiveRedaction]],
    detail_redacted_ids: set[str],
    notes_state: dict[str, Any],
    tallies: dict[str, Any],
    passes: Sequence[dict[str, Any]],
    latest_pre_sub: dict[str, Any] | None,
    seal_views: Sequence[dict[str, Any]],
    attachment_views: Sequence[dict[str, Any]],
    linked_attachments: Sequence[LinkedAttachmentExport],
    linked_conversations: Sequence[LinkedConversationExport],
    known_conv_ids: set[str],
    planned_file_digests: Sequence[dict[str, Any]],
) -> str:
    title = ctx.project_title.strip() or ctx.project_id
    author_label = ctx.author_label.strip() or 'Author'

    header_pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('Project ID', _html_code(ctx.project_id)),
    ]
    if ctx.parent_label.strip():
        header_pairs.append(('Scope', ctx.parent_label.strip()))
    header_pairs.extend([
        ('Author', author_label),
        ('Generated (UTC)', _html_time(generated_at)),
        ('Integrity status', _verification_label(verification)),
        ('Recorded entries', str(verification.entry_count)),
        ('Bundle format', _html_code(f'v{BUNDLE_FORMAT_VERSION}')),
    ])
    if resolved_scope != GLOBAL_EXPORT_SCOPE or matching_redactions:
        header_pairs.append(('Export scope', _export_scope_label(resolved_scope)))
    if matching_redactions:
        unit = 'redaction' if len(matching_redactions) == 1 else 'redactions'
        header_pairs.append((
            'Visible export redactions',
            f'{len(matching_redactions)} active {unit} applied (redacted entries/attachments carry hashes only)',
        ))

    alert_html = ''
    if not verification.valid:
        if withhold_content:
            alert_html = (
                '<div class="alert-banner" role="alert">'
                '<strong>Integrity warning:</strong> Work-record hash-chain verification failed. '
                'Active redactions cannot be cryptographically verified; all entry and attachment content is withheld.'
                '</div>'
            )
        else:
            alert_html = (
                '<div class="alert-banner" role="alert">'
                '<strong>Archive integrity warning:</strong> The hash chain is intact, '
                'but one or more archived attachment, conversation, or submission files reported integrity warnings.'
                '</div>'
            )

    policy_html = ''
    if ctx.ai_policy.strip():
        policy_html = (
            '<div class="policy-box">'
            '<strong>Course or project AI policy:</strong>'
            f'<p class="multiline">{_esc(ctx.ai_policy.strip())}</p>'
            '</div>'
        )

    redaction_notice_html = ''
    if matching_redactions:
        items_html = ''.join(f'<li>{_esc(_redaction_target_summary(r))}</li>' for r in matching_redactions)
        redaction_notice_html = (
            '<div class="redaction-notice" role="region" aria-label="Visible export redactions">'
            f'<strong>Visible export redactions ({len(matching_redactions)}):</strong> '
            f'Withheld items are represented only by their hashes and labeled “{_esc(REDACTED_BUNDLE_NOTICE)}”.'
            f'<ul>{items_html}</ul>'
            '</div>'
        )

    # Part 1: Hybrid Process Summary
    author_entries = _author_work_entries(list(entries), notes_state)
    confirmed_notes = notes_state.get('confirmed') or []
    pending_notes = notes_state.get('pending') or []
    process_atts = [att for att in attachment_views if att.get('kind') == 'process_evidence']
    read_units_count = sum(1 for e in entries if e.entry_type == 'reading_marked')
    reading_opened_count = sum(1 for e in entries if e.entry_type == 'reading_opened')
    quotation_verifications_count = sum(1 for e in entries if e.entry_type in ('quotation_verified', 'citation_verified'))
    selection_count = sum(1 for e in entries if e.entry_type == 'selection_created')
    snapshot_count = sum(1 for e in entries if e.entry_type == 'draft_snapshot')
    decision_count = sum(1 for e in entries if e.entry_type == 'editorial_decision')
    read_aloud_count = sum(1 for e in entries if e.entry_type == 'read_aloud')

    author_meta_pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('Author-attributed entries', str(len(author_entries))),
        ('Confirmed Work notes', str(len(confirmed_notes))),
        (
            'Library reading & verifications',
            f'{read_units_count} marked read, {reading_opened_count} opened, '
            f'{selection_count} selection(s), {quotation_verifications_count} quotation/citation verification(s)',
        ),
        ('Process-evidence attachments', str(len(process_atts))),
        ('Draft snapshots & decisions', f'{snapshot_count} snapshot(s), {decision_count} editorial decision(s)'),
        ('Assistive technology (read-aloud)', f'{read_aloud_count} session(s) — never AI assistance'),
    ]

    notes_cards_html = ''
    if not withhold_content and confirmed_notes:
        rendered_notes: list[str] = []
        for idx, note in enumerate(confirmed_notes, start=1):
            if _note_has_redacted_entry(note, redacted_entry_ids):
                rendered_notes.append(
                    f'<li><div class="withheld-box">Work note ({_html_code(str(note.get("note_id") or "")).html}): '
                    f'{_esc(REDACTED_BUNDLE_NOTICE)}</div></li>'
                )
            else:
                rendered_notes.append(
                    _render_html_work_note(
                        note,
                        index=idx,
                        pending=False,
                        entry_redactions=entry_redactions,
                        withhold_content=False,
                    )
                )
        notes_cards_html = f'<ol class="entry-list">{"".join(rendered_notes)}</ol>'

    process_att_html = ''
    if process_atts:
        att_lis: list[str] = []
        for att in process_atts:
            aid = str(att['attachment_id'])
            if att.get('redacted'):
                att_lis.append(
                    f'<li>{_html_code(aid).html} (SHA-256 {_html_code(str(att["content_sha256"])).html}): '
                    f'<strong>{_esc(REDACTED_BUNDLE_NOTICE)}</strong></li>'
                )
            else:
                bpath = att.get('bundle_path')
                fn_label = _esc(str(att.get('raw_filename') or 'attachment'))
                link = f'<a href="{_esc(str(bpath))}">{fn_label}</a>' if bpath else fn_label
                att_lis.append(
                    f'<li><strong>{_esc(str(att.get("source_label") or ""))}</strong> — {link} '
                    f'({_html_code(aid).html}, SHA-256 {_html_code(str(att["content_sha256"])).html})</li>'
                )
        process_att_html = f'<ul class="compact-list">{"".join(att_lis)}</ul>'

    # 1.2 Compact AI tallies
    breakdown = tallies.get('agent_cli_breakdown') or {}
    proof_totals = _format_proofread_totals(passes)
    pre_sub_summary = 'No recorded pre-submission check.'
    if latest_pre_sub is not None and not withhold_content:
        ps_eid = str(latest_pre_sub['entry_id'])
        if ps_eid in redacted_entry_ids:
            pre_sub_summary = REDACTED_BUNDLE_NOTICE
        else:
            ps_det = latest_pre_sub['details']
            ready_word = 'Ready (soft gate)' if ps_det.get('ready') else f'{ps_det.get("blocking_count", 0)} unacknowledged blocking item(s)'
            pre_sub_summary = (
                f'{ps_det.get("draft_filename") or "draft"}: '
                f'{ps_det.get("quotation_count", 0)} quotation(s) checked, '
                f'{ps_det.get("quotation_open_discrepancies", 0)} open discrepancy/ies — {ready_word}'
            )

    ai_tally_rows = [
        (
            'Agent CLI source lookups & actions',
            f'{tallies.get("agent_cli_action_count", 0)} total '
            f'(search: {breakdown.get("search", 0)}, read: {breakdown.get("read", 0)}, '
            f'selection: {breakdown.get("selection", 0)}, citation: {breakdown.get("citation", 0)}, '
            f'action: {breakdown.get("action", 0)})',
        ),
        ('Pre-submission quotation check', pre_sub_summary),
        (
            'Proofreading edits (proposed vs. adopted)',
            f'{proof_totals["passes"]} pass(es), {proof_totals["proposed_edits"]} proposed '
            f'(adopted: {proof_totals["adopted"]}, rejected: {proof_totals["rejected"]}, '
            f'rewritten: {proof_totals["rewritten"]}, ambiguous: {proof_totals["ambiguous"]}, '
            f'pending: {proof_totals["pending"]})',
        ),
        (
            'Linked conversations & attached external chats',
            f'{tallies.get("linked_conversation_count", 0)} linked conversation(s), '
            f'{tallies.get("external_chat_attachment_count", 0)} external chat attachment(s)',
        ),
        (
            'Manual AI entries',
            f'{tallies.get("manual_ai_count", 0)}'
            + (f' ({", ".join(tallies.get("manual_tools") or [])})' if tallies.get('manual_tools') else ''),
        ),
        ('Unconfirmed agent-dictated Work notes', f'{len(pending_notes)} pending'),
    ]
    ai_table_rows = ''.join(
        f'<tr><th scope="row">{_esc(label)}</th><td>{_esc(val)}</td></tr>'
        for label, val in ai_tally_rows
    )
    ai_table_html = (
        '<table class="summary-table">'
        '<thead><tr><th scope="col">Recorded category</th><th scope="col">Summary</th></tr></thead>'
        f'<tbody>{ai_table_rows}</tbody>'
        '</table>'
    )

    # 1.3 Finalized disclosure statement
    latest_seal = seal_views[-1] if seal_views else None
    if latest_seal is None:
        disclosure_section_html = '<p class="muted">No Submission seal has been recorded yet for this project.</p>'
    elif latest_seal.get('redacted'):
        disclosure_section_html = (
            '<div class="withheld-box">'
            f'<strong>Submission seal {_html_code(str(latest_seal["submission_id"])).html}</strong> '
            f'(seq #{latest_seal["seal_seq"]}, hash {_html_code(str(latest_seal["seal_hash"])).html}): '
            f'{_esc(REDACTED_BUNDLE_NOTICE)}'
            '</div>'
        )
    else:
        seal_pairs: list[tuple[str, str | _TrustedHtml]] = [
            ('Submission seal ID', _html_code(str(latest_seal['submission_id']))),
            ('Sealed at (UTC)', _html_time(str(latest_seal.get('timestamp') or ''))),
            (
                'Pre-seal chain head',
                _html_trusted(f'seq #{latest_seal["sealed_head_seq"]} ({_html_code(str(latest_seal["sealed_head_hash"])).html})'),
            ),
        ]
        if latest_seal.get('has_submitted_file'):
            bpath = latest_seal.get('bundle_path')
            fn_esc = _esc(str(latest_seal.get('raw_filename') or 'submitted file'))
            file_cell = _html_trusted(
                f'{f"<a href=\"{_esc(str(bpath))}\">{fn_esc}</a>" if bpath else fn_esc} '
                f'({int(latest_seal.get("byte_size") or 0):,} bytes, SHA-256 {_html_code(str(latest_seal.get("file_sha256") or "")).html})'
            )
            seal_pairs.append(('Submitted file', file_cell))
        else:
            seal_pairs.append(('Submitted file', 'Submitted without an attached file'))
        fp_html = ''
        fp = latest_seal.get('post_seal_fingerprint')
        if isinstance(fp, dict):
            if fp.get('redacted'):
                fp_html = f'<div class="withheld-box">Post-seal Record fingerprint: {_esc(REDACTED_BUNDLE_NOTICE)}</div>'
            else:
                fp_html = (
                    '<div class="fingerprint-box">'
                    '<p><strong>Post-seal Record fingerprint (for LMS submission comment):</strong></p>'
                    f'<p>{_html_code(str(fp.get("fingerprint") or "")).html}</p>'
                    '</div>'
                )
        disclosure_section_html = (
            f'{_html_dl(seal_pairs)}'
            '<blockquote class="disclosure-box">'
            '<p><strong>Finalized AI disclosure statement:</strong></p>'
            f'<p class="multiline">{_esc(str(latest_seal.get("disclosure_text") or ""))}</p>'
            '</blockquote>'
            f'{fp_html}'
        )

    # Part 2.1 Seals
    if not seal_views:
        part2_seals_html = '<p class="muted">No Submission seal entries recorded.</p>'
    else:
        seal_cards: list[str] = []
        for seal in seal_views:
            if seal.get('redacted'):
                seal_cards.append(
                    f'<li><article class="entry-card"><h4>Submission seal #{seal["seal_seq"]}</h4>'
                    f'<p class="withheld-box">{_esc(REDACTED_BUNDLE_NOTICE)}</p>'
                    f'{_html_dl([("Submission seal ID", _html_code(str(seal["submission_id"]))), ("Seal entry hash", _html_code(str(seal["seal_hash"])))])}'
                    '</article></li>'
                )
                continue
            spairs: list[tuple[str, str | _TrustedHtml]] = [
                ('Submission seal ID', _html_code(str(seal['submission_id']))),
                ('Sealed (UTC)', _html_time(str(seal.get('timestamp') or ''))),
                ('Seal entry hash', _html_code(str(seal['seal_hash']))),
                ('Sealed pre-seal head', _html_trusted(f'seq #{seal["sealed_head_seq"]} ({_html_code(str(seal["sealed_head_hash"])).html})')),
            ]
            if seal.get('has_submitted_file'):
                bpath = seal.get('bundle_path')
                fn_esc = _esc(str(seal.get('raw_filename') or 'submitted'))
                spairs.append(('Submitted file', _html_trusted(f'<a href="{_esc(str(bpath))}">{fn_esc}</a>' if bpath else fn_esc)))
                spairs.append(('Submitted file SHA-256', _html_code(str(seal.get('file_sha256') or ''))))
                spairs.append(('Submitted byte size', f'{int(seal.get("byte_size") or 0):,} bytes'))
            else:
                spairs.append(('Submitted file', 'Submitted without an attached file'))
            if seal.get('note'):
                spairs.append(('Submission note', str(seal['note'])))
            fp = seal.get('post_seal_fingerprint')
            if isinstance(fp, dict):
                if fp.get('redacted'):
                    spairs.append(('Post-seal Record fingerprint', REDACTED_BUNDLE_NOTICE))
                else:
                    spairs.append(('Post-seal Record fingerprint', _html_code(str(fp.get('fingerprint') or ''))))
                    if fp.get('spoken_summary'):
                        spairs.append(('Spoken verification summary', str(fp['spoken_summary'])))
            seal_cards.append(
                f'<li><article class="entry-card"><h4>Submission seal #{seal["seal_seq"]}</h4>{_html_dl(spairs)}</article></li>'
            )
        part2_seals_html = f'<ol class="entry-list">{"".join(seal_cards)}</ol>'

    # Part 2.2 Pre-submission checks & quotations
    pre_sub_entries = [e for e in entries if e.entry_type == 'pre_submission_check']
    quotation_entries = [
        e for e in entries
        if e.entry_type in ('quotation_verified', 'citation_verified', 'quotation_check_acknowledged', 'pre_submission_acknowledged')
    ]
    if not pre_sub_entries and not quotation_entries:
        part2_presub_html = '<p class="muted">No pre-submission check or quotation verification records present.</p>'
    else:
        ps_items: list[str] = []
        for e in pre_sub_entries:
            if withhold_content or e.entry_id in redacted_entry_ids:
                ps_items.append(
                    f'<li><div class="withheld-box">Pre-submission check #{e.seq} ({_html_code(e.entry_id).html}): {_esc(REDACTED_BUNDLE_NOTICE)}</div></li>'
                )
            else:
                det = e.details
                ps_items.append(
                    f'<li><article class="entry-card"><h4>Pre-submission check #{e.seq}</h4>'
                    + _html_dl([
                        ('Checked draft', str(det.get('draft_filename') or 'draft')),
                        ('Draft SHA-256', _html_code(str(det.get('draft_sha256') or ''))),
                        ('Timestamp (UTC)', _html_time(e.timestamp)),
                        ('Quotations checked', str(det.get('quotation_count', 0))),
                        ('Open quotation discrepancies', str(det.get('quotation_open_discrepancies', 0))),
                        ('Unacknowledged blocking items', str(det.get('blocking_count', 0))),
                        ('Acknowledged items', str(det.get('acknowledged_count', 0))),
                    ])
                    + '</article></li>'
                )
        for e in quotation_entries:
            if withhold_content or e.entry_id in redacted_entry_ids:
                ps_items.append(
                    f'<li><div class="withheld-box">Quotation record #{e.seq} ({_html_code(e.entry_id).html}): {_esc(REDACTED_BUNDLE_NOTICE)}</div></li>'
                )
            else:
                ps_items.append(
                    f'<li><article class="entry-card"><h4>#{e.seq}: {_esc(e.summary)}</h4>'
                    + _html_dl([
                        ('Entry type', _html_code(e.entry_type)),
                        ('Recorded (UTC)', _html_time(e.timestamp)),
                        ('Actor', f'{e.actor.name} ({e.actor.kind})'),
                    ])
                    + '</article></li>'
                )
        part2_presub_html = f'<ol class="entry-list">{"".join(ps_items)}</ol>'

    # Part 2.3 Proofreading passes & diffs
    if not passes:
        part2_proof_html = '<p class="muted">No proofreading passes recorded.</p>'
    else:
        pass_cards: list[str] = []
        for p in passes:
            edits_html_list: list[str] = []
            for ed in p.get('edits') or []:
                eid = str(ed.get('entry_id') or '')
                if withhold_content or (eid and eid in redacted_entry_ids):
                    edits_html_list.append(
                        f'<li>{_html_code(str(ed.get("edit_id") or "")).html}: {_esc(REDACTED_BUNDLE_NOTICE)}</li>'
                    )
                else:
                    edits_html_list.append(
                        f'<li><strong>{_esc(str(ed.get("category") or ""))}</strong> '
                        f'[{_esc(str(ed.get("classification") or "pending"))}]: '
                        f'<del>{_esc(str(ed.get("before") or ""))}</del> → <ins>{_esc(str(ed.get("after") or ""))}</ins></li>'
                    )
            comments_html_list: list[str] = []
            for cm in p.get('comments') or []:
                cid = str(cm.get('entry_id') or '')
                if withhold_content or (cid and cid in redacted_entry_ids):
                    comments_html_list.append(
                        f'<li>{_html_code(str(cm.get("comment_id") or "")).html}: {_esc(REDACTED_BUNDLE_NOTICE)}</li>'
                    )
                else:
                    comments_html_list.append(
                        f'<li><strong>{_esc(str(cm.get("topic") or "comment"))}:</strong> {_esc(str(cm.get("comment") or ""))}</li>'
                    )
            edits_block = f'<ul class="compact-list">{"".join(edits_html_list)}</ul>' if edits_html_list else '<p class="muted">No proposed mechanics edits.</p>'
            comments_block = f'<ul class="compact-list">{"".join(comments_html_list)}</ul>' if comments_html_list else ''
            pass_cards.append(
                f'<li><article class="entry-card"><h4>Pass {_html_code(str(p.get("pass_id") or "")).html} — {_esc(str(p.get("filename") or "draft"))}</h4>'
                + _html_dl([
                    ('Snapshot ID', _html_code(str(p.get('snapshot_id') or ''))),
                    ('Snapshot SHA-256', _html_code(str(p.get('snapshot_sha256') or ''))),
                    ('Snapshot date', str(p.get('snapshot_date') or '')),
                ])
                + edits_block
                + comments_block
                + '</article></li>'
            )
        part2_proof_html = f'<ol class="entry-list">{"".join(pass_cards)}</ol>'

    # Part 2.4 Evidence attachments
    att_by_id = {att.attachment_id: att for att in linked_attachments}
    if not attachment_views:
        part2_atts_html = '<p class="muted">No linked evidence attachments present.</p>'
    else:
        att_cards: list[str] = []
        for att_view in attachment_views:
            aid = str(att_view['attachment_id'])
            if att_view.get('redacted'):
                att_cards.append(
                    '<li><article class="entry-card">'
                    f'<h4>Evidence attachment {_html_code(aid).html}</h4>'
                    f'<p class="withheld-box">{_esc(REDACTED_BUNDLE_NOTICE)}</p>'
                    + _html_dl([
                        ('Attachment ID', _html_code(aid)),
                        ('Content SHA-256', _html_code(str(att_view['content_sha256']))),
                        ('Byte size', f'{int(att_view.get("byte_size") or 0):,} bytes'),
                    ])
                    + '</article></li>'
                )
                continue
            att_obj = att_by_id.get(aid)
            bpath = att_view.get('bundle_path')
            fn_label = _esc(str(att_view.get('raw_filename') or 'attachment'))
            kind_label = ATTACHMENT_KIND_LABELS.get(str(att_view.get('kind') or ''), str(att_view.get('kind') or ''))
            apairs: list[tuple[str, str | _TrustedHtml]] = [
                ('Attachment ID', _html_code(aid)),
                ('Kind', kind_label),
                ('Byte size', f'{int(att_view.get("byte_size") or 0):,} bytes'),
                ('Content SHA-256', _html_code(str(att_view['content_sha256']))),
            ]
            if bpath:
                apairs.append(('Bundled file', _html_trusted(f'<a href="{_esc(str(bpath))}">{fn_label}</a> ({_html_code(str(bpath)).html})')))
            inline_html = ''
            if att_obj is not None and att_obj.extension in INLINE_TEXT_ATTACHMENT_EXTENSIONS and att_obj.inline_text is not None:
                segs, _ = apply_redactions_to_segments(att_obj.inline_text, att_redactions.get((aid, 'content'), []))
                inline_html = f'<div class="attachment-content">{_esc(_segments_to_text(segs))}</div>'
            att_cards.append(
                '<li><article class="entry-card">'
                f'<h4>Evidence attachment: {_esc(str(att_view.get("source_label") or ""))} — {fn_label}</h4>'
                f'{_html_dl(apairs)}{inline_html}'
                '</article></li>'
            )
        part2_atts_html = f'<ol class="entry-list">{"".join(att_cards)}</ol>'

    # Part 2.5 Linked conversations (reusing export.py renderer shifted down cleanly to h4/h5)
    if not linked_conversations:
        part2_convs_html = '<p class="muted">No currently linked agent conversations.</p>'
    else:
        conv_lis = [
            _demote_headings(
                _render_html_conversation(
                    conv,
                    index=idx,
                    author_label=author_label,
                    entry_redactions=entry_redactions,
                    turn_redactions=turn_redactions,
                    withhold_content=withhold_content,
                ),
                delta=1,
            )
            for idx, conv in enumerate(linked_conversations, start=1)
        ]
        part2_convs_html = f'<ol class="conversation-list">{"".join(conv_lis)}</ol>'

    # Part 2.6 Complete chronological timeline
    if not entries:
        part2_timeline_html = '<p class="muted">No work-record entries have been recorded yet.</p>'
    else:
        timeline_lis: list[str] = []
        for entry in entries:
            if withhold_content or entry.entry_id in redacted_entry_ids:
                timeline_lis.append(
                    f'<li id="entry-{entry.seq}"><article class="entry-card">'
                    f'<h4>Entry #{entry.seq}</h4>'
                    f'<div class="withheld-box">{_esc(REDACTED_BUNDLE_NOTICE)}</div>'
                    + _html_dl([
                        ('Entry ID', _html_code(entry.entry_id)),
                        ('Previous hash', _html_code(entry.prev_hash)),
                        ('Entry hash', _html_code(entry.content_hash)),
                    ])
                    + '</article></li>'
                )
            else:
                timeline_lis.append(
                    _render_html_entry(
                        entry,
                        heading_level=4,
                        anchor_id=f'entry-{entry.seq}',
                        include_hashes=True,
                        entry_redactions=entry_redactions,
                        detail_redacted_ids=frozenset(detail_redacted_ids),
                        withhold_content=False,
                    )
                )
        part2_timeline_html = f'<ol class="entry-list">{"".join(timeline_lis)}</ol>'

    # Part 2.7 Verification & Manifest summary
    verify_pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('Verification status', _verification_label(verification)),
        ('Entry count', str(verification.entry_count)),
        ('Head sequence', f'#{verification.head_seq}'),
        ('Head hash', _html_code(verification.head_hash)),
        ('Manifest file', _html_trusted(f'<a href="{BUNDLE_MANIFEST_FILENAME}">{_html_code(BUNDLE_MANIFEST_FILENAME).html}</a>')),
    ]
    manifest_rows = ''.join(
        f'<tr><td>{_html_code(str(fmeta["path"])).html}</td><td>{_esc(str(fmeta["role"]))}</td>'
        f'<td>{int(fmeta["byte_size"]):,} bytes</td><td>{_html_code(str(fmeta["sha256"])).html}</td></tr>'
        for fmeta in planned_file_digests
    )
    manifest_table_html = (
        '<table class="summary-table">'
        '<thead><tr><th scope="col">Relative path</th><th scope="col">Role</th><th scope="col">Size</th><th scope="col">SHA-256</th></tr></thead>'
        f'<tbody>{manifest_rows}</tbody>'
        '</table>'
    ) if planned_file_digests else ''

    issues_html = ''
    if verification.issues:
        issue_lis = ''.join(
            f'<li>{_html_code(iss.code).html}: {_esc(iss.message)}</li>'
            for iss in verification.issues
        )
        issues_html = f'<div class="alert-banner" role="alert"><strong>Detected integrity issues:</strong><ul>{issue_lis}</ul></div>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Submission Process &amp; Evidence Bundle: {_esc(title)}</title>
<style>
{_HTML_STYLES}
{_BUNDLE_EXTRA_CSS}
</style>
</head>
<body>
<a class="skip-link" href="#main-content">Skip to main content</a>
<header>
<h1>Submission Process &amp; Evidence Bundle: {_esc(title)}</h1>
{_html_dl(header_pairs)}
{alert_html}
{redaction_notice_html}
{policy_html}
</header>
<nav class="bundle-toc" aria-label="Bundle sections">
<ul>
<li><a href="#part-1-summary">1. Hybrid Process Summary</a></li>
<li><a href="#part-2-appendix">2. Full Evidence Appendix</a></li>
<li><a href="#appendix-attachments">Attachments</a></li>
<li><a href="#appendix-conversations">Linked conversations</a></li>
<li><a href="#appendix-timeline">Full timeline</a></li>
<li><a href="#appendix-verification">Verification &amp; manifest</a></li>
</ul>
</nav>
<main id="main-content" tabindex="-1">
<section id="part-1-summary" aria-labelledby="part-1-heading">
<h2 id="part-1-heading">1. Hybrid Process Summary</h2>
<p class="scope-note">Author-attributed research, reading, notes, and editorial work appear first, followed by compact recorded AI tallies and the finalized AI disclosure statement.</p>
<section id="summary-author-work" aria-labelledby="summary-author-heading">
<h3 id="summary-author-heading">1.1 Author’s own work</h3>
<p class="scope-note">{_esc(ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE)}</p>
{_html_dl(author_meta_pairs)}
{notes_cards_html}
{process_att_html}
</section>
<section id="summary-ai-tallies" aria-labelledby="summary-ai-heading">
<h3 id="summary-ai-heading">1.2 Recorded AI Assistance Tallies</h3>
{ai_table_html}
</section>
<section id="summary-disclosure" aria-labelledby="summary-disclosure-heading">
<h3 id="summary-disclosure-heading">1.3 Finalized AI Disclosure Statement</h3>
{disclosure_section_html}
</section>
</section>

<section id="part-2-appendix" class="appendix-section" aria-labelledby="part-2-heading">
<h2 id="part-2-heading">2. Full Evidence Appendix</h2>
<section id="appendix-seals" aria-labelledby="appendix-seals-heading">
<h3 id="appendix-seals-heading">2.1 Submission Seal &amp; Archived File Metadata</h3>
{part2_seals_html}
</section>
<section id="appendix-presub" aria-labelledby="appendix-presub-heading">
<h3 id="appendix-presub-heading">2.2 Pre-Submission Check &amp; Quotation Report Details</h3>
{part2_presub_html}
</section>
<section id="appendix-proofreading" aria-labelledby="appendix-proofreading-heading">
<h3 id="appendix-proofreading-heading">2.3 Proofreading Passes, Proposed Edits &amp; Editorial Decisions</h3>
{part2_proof_html}
</section>
<section id="appendix-attachments" aria-labelledby="appendix-attachments-heading">
<h3 id="appendix-attachments-heading">2.4 Evidence Attachments (Inline &amp; Bundled Files)</h3>
{part2_atts_html}
</section>
<section id="appendix-conversations" aria-labelledby="appendix-conversations-heading">
<h3 id="appendix-conversations-heading">2.5 Linked Agent Conversations (Complete Transcripts)</h3>
{part2_convs_html}
</section>
<section id="appendix-timeline" aria-labelledby="appendix-timeline-heading">
<h3 id="appendix-timeline-heading">2.6 Complete Chronological Work-Record Timeline</h3>
{part2_timeline_html}
</section>
<section id="appendix-verification" aria-labelledby="appendix-verification-heading">
<h3 id="appendix-verification-heading">2.7 Chain, Redaction &amp; Bundle Verification Summary</h3>
{_html_dl(verify_pairs)}
{manifest_table_html}
{issues_html}
</section>
</section>
</main>
<footer>
<p>Generated locally and offline from private project work-record storage. Redacted items preserve hashes without disclosing withheld content.</p>
</footer>
</body>
</html>
"""


def build_bundle_contents(
    entries: list[WorkRecordEntry],
    verification: VerificationResult,
    *,
    context: ExportContext | None = None,
    linked_conversations: list[LinkedConversationExport] | None = None,
    linked_attachments: list[LinkedAttachmentExport] | None = None,
    attachment_files: Mapping[str, tuple[bytes, str]] | None = None,
    submission_files: Mapping[str, tuple[bytes, str]] | None = None,
    export_scope: str | None = None,
) -> dict[str, Any]:
    """Assemble ``index.html``, ``index.md``, bundled binaries, and ``manifest.json``."""
    ctx = context or ExportContext(project_id=verification.record_id)
    conversations = list(linked_conversations or [])
    attachments = list(linked_attachments or [])
    att_blobs = dict(attachment_files or {})
    sub_blobs = dict(submission_files or {})
    generated_at = ctx.generated_at or utc_now()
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

    entry_redactions, turn_redactions, detail_redacted_ids = _build_redaction_indexes(matching_redactions)
    att_redactions = _build_attachment_redaction_index(matching_redactions)
    redacted_entry_ids = _build_redacted_entry_set(matching_redactions)
    redacted_att_ids = _build_redacted_attachment_set(matching_redactions)
    known_conv_ids = (
        {c.conversation_id for c in conversations} if withhold_content else set()
    )

    # Collect unredacted binary payloads first so HTML/MD & manifest share exact paths + hashes.
    # tuple of (relpath, raw_bytes, role, media_type)
    file_entries_raw: dict[str, tuple[bytes, str, str]] = {}

    attachment_views: list[dict[str, Any]] = []
    for att in attachments:
        aid = att.attachment_id
        is_redacted = withhold_content or aid in redacted_att_ids or (
            bool(att.attached_entry_id) and att.attached_entry_id in redacted_entry_ids
        )
        if is_redacted:
            combined_rids = sorted(
                set(redacted_att_ids.get(aid, []))
                | set(redacted_entry_ids.get(att.attached_entry_id or '', []))
            )
            attachment_views.append({
                'attachment_id': aid,
                'kind': att.kind,
                'content_sha256': att.content_sha256,
                'byte_size': int(att.byte_size),
                'bundle_path': None,
                'redacted': True,
                'redaction_notice': REDACTED_BUNDLE_NOTICE,
                'redaction_ids': combined_rids,
            })
            continue

        bpath: str | None = None
        if not att.integrity_error and aid in att_blobs:
            raw_bytes, archived_fn = att_blobs[aid]
            leaf = _sanitize_bundle_leaf(archived_fn or att.raw_filename, aid, att.extension)
            bpath = f'{ATTACHMENTS_BUNDLE_DIR}/{aid}/{leaf}'
            mtype = _MEDIA_TYPES_BY_EXT.get(att.extension.lower(), 'application/octet-stream')
            file_entries_raw[bpath] = (raw_bytes, 'evidence_attachment', mtype)

        attachment_views.append({
            'attachment_id': aid,
            'kind': att.kind,
            'source_label': att.source_label,
            'event_date': att.event_date,
            'extension': att.extension,
            'raw_filename': att.raw_filename,
            'content_sha256': att.content_sha256,
            'byte_size': int(att.byte_size),
            'archived_at': att.archived_at,
            'attached_seq': int(att.attached_seq),
            'bundle_path': bpath,
            'integrity_error': att.integrity_error,
            'redacted': False,
        })

    sub_state = derive_submission_seals(entries)
    seal_views: list[dict[str, Any]] = []
    for raw_seal in sub_state['submissions']:
        seal_view, bundled_sub = _build_bundle_seal_view(
            raw_seal,
            submission_files=sub_blobs,
            redacted_entry_ids=redacted_entry_ids,
            withhold_content=withhold_content,
        )
        seal_views.append(seal_view)
        if bundled_sub is not None:
            bpath, sbytes, srole, smtype = bundled_sub
            file_entries_raw[bpath] = (sbytes, srole, smtype)

    notes_state = derive_work_notes(entries)
    tallies = compute_ai_activity_tallies(entries)
    passes = derive_proofreading_passes(entries)
    latest_pre_sub = _extract_latest_pre_submission(entries)

    # Pre-build placeholder digest metadata for non-text files so HTML/MD verification table
    # includes them; then finalize index.md and index.html and compute final file_digests.
    binary_digests = [
        {
            'path': _validate_relative_bundle_path(path),
            'role': role,
            'media_type': mtype,
            'byte_size': len(raw_b),
            'sha256': hashlib.sha256(raw_b).hexdigest(),
        }
        for path, (raw_b, role, mtype) in sorted(file_entries_raw.items())
    ]

    md_text = _render_bundle_markdown(
        entries=entries,
        verification=verification,
        ctx=ctx,
        generated_at=generated_at,
        resolved_scope=resolved_scope,
        matching_redactions=matching_redactions,
        withhold_content=withhold_content,
        redacted_entry_ids=redacted_entry_ids,
        redacted_att_ids=redacted_att_ids,
        entry_redactions=entry_redactions,
        turn_redactions=turn_redactions,
        att_redactions=att_redactions,
        notes_state=notes_state,
        tallies=tallies,
        passes=passes,
        latest_pre_sub=latest_pre_sub,
        seal_views=seal_views,
        attachment_views=attachment_views,
        linked_attachments=attachments,
        linked_conversations=conversations,
        known_conv_ids=known_conv_ids,
        planned_file_digests=binary_digests,
    )
    html_text = _render_bundle_html(
        entries=entries,
        verification=verification,
        ctx=ctx,
        generated_at=generated_at,
        resolved_scope=resolved_scope,
        matching_redactions=matching_redactions,
        withhold_content=withhold_content,
        redacted_entry_ids=redacted_entry_ids,
        redacted_att_ids=redacted_att_ids,
        entry_redactions=entry_redactions,
        turn_redactions=turn_redactions,
        att_redactions=att_redactions,
        detail_redacted_ids=detail_redacted_ids,
        notes_state=notes_state,
        tallies=tallies,
        passes=passes,
        latest_pre_sub=latest_pre_sub,
        seal_views=seal_views,
        attachment_views=attachment_views,
        linked_attachments=attachments,
        linked_conversations=conversations,
        known_conv_ids=known_conv_ids,
        planned_file_digests=binary_digests,
    )
    if _SCRIPT_TAG_RE.search(html_text):
        raise ValueError('Refused to emit bundle HTML containing a <script> tag.')
    if _EXTERNAL_TAG_URL_RE.search(html_text):
        raise ValueError('Refused to emit bundle HTML containing an external resource or link URL.')

    file_entries_raw[BUNDLE_MARKDOWN_FILENAME] = (
        md_text.encode('utf-8'),
        'bundle_markdown',
        _MEDIA_TYPES_BY_EXT['.md'],
    )
    file_entries_raw[BUNDLE_HTML_FILENAME] = (
        html_text.encode('utf-8'),
        'bundle_html',
        _MEDIA_TYPES_BY_EXT['.html'],
    )

    all_file_digests = [
        {
            'path': _validate_relative_bundle_path(path),
            'role': role,
            'media_type': mtype,
            'byte_size': len(raw_b),
            'sha256': hashlib.sha256(raw_b).hexdigest(),
        }
        for path, (raw_b, role, mtype) in sorted(file_entries_raw.items())
    ]

    chain_entries_manifest: list[dict[str, Any]] = []
    redacted_entry_count = 0
    for entry in entries:
        if withhold_content or entry.entry_id in redacted_entry_ids:
            redacted_entry_count += 1
            chain_entries_manifest.append({
                'seq': int(entry.seq),
                'entry_id': entry.entry_id,
                'redacted': True,
                'prev_hash': entry.prev_hash,
                'content_hash': entry.content_hash,
                'redaction_notice': REDACTED_BUNDLE_NOTICE,
                'redaction_ids': list(redacted_entry_ids.get(entry.entry_id, [])),
            })
        else:
            chain_entries_manifest.append({
                'seq': int(entry.seq),
                'entry_id': entry.entry_id,
                'redacted': False,
                'prev_hash': entry.prev_hash,
                'content_hash': entry.content_hash,
                'entry': _normalize_entry_dict(entry),
            })

    manifest_redactions = [
        {
            'redaction_id': r.redaction_id,
            'target_kind': r.target_kind,
            'entry_id': r.entry_id,
            'attachment_id': r.attachment_id,
            'conversation_id': r.conversation_id,
            'turn_index': r.turn_index,
            'field': r.field,
            'export_scope': r.export_scope,
            'reason': r.reason,
        }
        for r in matching_redactions
    ]

    manifest: dict[str, Any] = {
        'schema_version': SCHEMA_VERSION,
        'bundle_format_version': BUNDLE_FORMAT_VERSION,
        'record_id': verification.record_id,
        'project_id': ctx.project_id,
        'project_title': ctx.project_title,
        'parent_label': ctx.parent_label,
        'author_label': ctx.author_label,
        'ai_policy': ctx.ai_policy,
        'generated_at': generated_at,
        'export_scope': resolved_scope,
        'redaction_notice_label': REDACTED_BUNDLE_NOTICE,
        'content_withheld': withhold_content,
        'redacted_entry_count': redacted_entry_count,
        'redacted_attachment_count': sum(1 for item in attachment_views if item.get('redacted')),
        'verification_at_export': verification.to_dict(),
        'chain': {
            'genesis_hash': GENESIS_HASH,
            'entry_count': int(verification.entry_count),
            'head_seq': int(verification.head_seq),
            'head_hash': verification.head_hash,
            'head': _build_manifest_head(entries, verification, withhold_content=withhold_content),
            'entries': chain_entries_manifest,
        },
        'submission_seal': seal_views[-1] if seal_views else None,
        'submission_seals': seal_views,
        'attachments': attachment_views,
        'redactions': manifest_redactions,
        'files': all_file_digests,
    }
    _assert_no_floats(manifest)
    manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError(f'Bundle manifest exceeds maximum supported size of {MAX_MANIFEST_BYTES:,} bytes.')

    bundle_files: dict[str, bytes] = {
        path: raw_b for path, (raw_b, _role, _mtype) in sorted(file_entries_raw.items())
    }
    bundle_files[BUNDLE_MANIFEST_FILENAME] = manifest_bytes

    return {
        'record_id': verification.record_id,
        'project_id': ctx.project_id,
        'export_scope': resolved_scope,
        'active_redaction_count': len(matching_redactions),
        'redacted_entry_count': redacted_entry_count,
        'redacted_attachment_count': manifest['redacted_attachment_count'],
        'content_withheld': withhold_content,
        'html': html_text,
        'markdown': md_text,
        'manifest': manifest,
        'manifest_bytes': manifest_bytes,
        'files': bundle_files,
        'verification': verification.to_dict(),
    }


def _zip_datetime_tuple(timestamp: str | None) -> tuple[int, int, int, int, int, int]:
    if isinstance(timestamp, str) and len(timestamp) >= 19:
        m = re.match(r'^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})', timestamp)
        if m:
            year, month, day, hour, minute, second = (int(g) for g in m.groups())
            if year >= 1980:
                return (year, month, day, hour, minute, second)
    return (2026, 1, 1, 0, 0, 0)


def build_bundle_zip_bytes(
    bundle_files: Mapping[str, bytes],
    *,
    timestamp: str | None = None,
) -> bytes:
    """Package bundle files into a deterministic, symlink-free ``.zip`` archive."""
    dt_tuple = _zip_datetime_tuple(timestamp)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode='w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for relpath in sorted(bundle_files):
            clean_path = _validate_relative_bundle_path(relpath)
            info = zipfile.ZipInfo(filename=clean_path, date_time=dt_tuple)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, bundle_files[relpath])
    return buf.getvalue()


def verify_bundle_manifest(
    manifest: Any,
    *,
    file_reader: Callable[[str], bytes | None] | None = None,
    present_paths: Sequence[str] | None = None,
    fingerprint: str | None = None,
) -> dict[str, Any]:
    """Independently verify a submission bundle manifest and optional files/fingerprint offline.

    Continues cleanly across redacted chain gaps (represented only by hashes
    and ``REDACTED_BUNDLE_NOTICE``) and reports every gap explicitly.
    """
    issues: list[dict[str, Any]] = []
    redacted_gaps: list[dict[str, Any]] = []

    if not isinstance(manifest, dict):
        return {
            'valid': False,
            'status': 'invalid',
            'issues': [{'code': 'invalid_manifest', 'message': 'Bundle manifest must be a JSON object.'}],
            'redacted_gaps': [],
            'verified_file_count': 0,
        }

    try:
        _assert_no_floats(manifest)
    except ValueError as exc:
        issues.append({'code': 'invalid_manifest_number', 'message': str(exc)})

    if not is_strict_int(manifest.get('bundle_format_version')) or manifest['bundle_format_version'] != BUNDLE_FORMAT_VERSION:
        issues.append({'code': 'unsupported_bundle_version', 'message': 'Unsupported bundle_format_version.'})
    if not is_strict_int(manifest.get('schema_version')) or manifest['schema_version'] != SCHEMA_VERSION:
        issues.append({'code': 'unsupported_schema_version', 'message': 'Unsupported schema_version.'})

    raw_rec_id = manifest.get('record_id')
    try:
        record_id = validate_identifier(raw_rec_id, 'record')
    except ValueError as exc:
        record_id = str(raw_rec_id or '')
        issues.append({'code': 'invalid_record_id', 'message': f'Invalid manifest record_id: {exc}'})

    chain = manifest.get('chain')
    if not isinstance(chain, dict):
        issues.append({'code': 'missing_chain', 'message': 'Bundle manifest is missing the chain section.'})
        chain = {}

    content_withheld = bool(manifest.get('content_withheld'))
    entries_list = chain.get('entries')
    if not isinstance(entries_list, list):
        issues.append({'code': 'invalid_chain_entries', 'message': 'Manifest chain.entries must be a list.'})
        entries_list = []

    expected_prev = str(chain.get('genesis_hash') or GENESIS_HASH)
    if expected_prev != GENESIS_HASH:
        issues.append({'code': 'invalid_genesis_hash', 'message': 'Manifest chain genesis_hash mismatch.'})

    verified_by_seq: dict[int, str] = {}
    last_timestamp = ''
    for idx, item in enumerate(entries_list, start=1):
        if not isinstance(item, dict):
            issues.append({'code': 'invalid_entry_item', 'message': f'Chain item #{idx} must be an object.'})
            continue
        seq = item.get('seq')
        if not is_strict_int(seq) or seq != idx:
            issues.append({'code': 'sequence_gap', 'message': f'Expected sequence #{idx}, got {seq!r}.', 'seq': idx})
        try:
            prev_hash = validate_hex64(item.get('prev_hash'), 'Entry prev_hash')
            content_hash = validate_hex64(item.get('content_hash'), 'Entry content_hash')
        except ValueError as exc:
            issues.append({'code': 'invalid_hash', 'message': f'Entry #{idx}: {exc}', 'seq': idx})
            continue

        if prev_hash != expected_prev:
            issues.append({
                'code': 'chain_link_broken',
                'message': f'Entry #{idx} prev_hash does not match preceding content_hash.',
                'seq': idx,
            })

        is_redacted = item.get('redacted')
        if is_redacted is True:
            if item.get('entry') is not None:
                issues.append({
                    'code': 'redacted_content_leaked',
                    'message': f'Redacted entry #{idx} must not contain raw entry content.',
                    'seq': idx,
                })
            if item.get('redaction_notice') != REDACTED_BUNDLE_NOTICE:
                issues.append({
                    'code': 'missing_redaction_notice',
                    'message': f'Redacted entry #{idx} is missing the required redaction notice label.',
                    'seq': idx,
                })
            redacted_gaps.append({
                'kind': 'entry',
                'seq': idx,
                'entry_id': str(item.get('entry_id') or ''),
                'prev_hash': prev_hash,
                'content_hash': content_hash,
                'notice': REDACTED_BUNDLE_NOTICE,
                'redaction_ids': list(item.get('redaction_ids') or []),
            })
            verified_by_seq[idx] = content_hash
            expected_prev = content_hash
            continue

        if is_redacted is not False:
            issues.append({'code': 'invalid_redacted_flag', 'message': f'Entry #{idx} has invalid redacted flag.', 'seq': idx})
            expected_prev = content_hash
            continue

        raw_entry = item.get('entry')
        try:
            parsed_entry = WorkRecordEntry.from_dict(raw_entry)
        except ValueError as exc:
            issues.append({'code': 'invalid_entry_payload', 'message': f'Entry #{idx}: {exc}', 'seq': idx})
            expected_prev = content_hash
            continue

        if parsed_entry.record_id != record_id:
            issues.append({'code': 'record_id_mismatch', 'message': f'Entry #{idx} belongs to another record.', 'seq': idx})
        if parsed_entry.seq != idx or parsed_entry.prev_hash != prev_hash or parsed_entry.content_hash != content_hash:
            issues.append({'code': 'entry_metadata_mismatch', 'message': f'Entry #{idx} header mismatch.', 'seq': idx})
        recomputed = compute_content_hash({k: v for k, v in raw_entry.items() if k != 'content_hash'})
        if recomputed != content_hash:
            issues.append({
                'code': 'entry_hash_mismatch',
                'message': f'Entry #{idx} content_hash failed SHA-256 recomputation.',
                'seq': idx,
            })
        last_timestamp = parsed_entry.timestamp
        verified_by_seq[idx] = content_hash
        expected_prev = content_hash

    expected_count = len(entries_list)
    if chain.get('entry_count') != expected_count or chain.get('head_seq') != expected_count:
        issues.append({'code': 'head_count_mismatch', 'message': 'Manifest chain entry_count/head_seq mismatch.'})
    expected_head_hash = GENESIS_HASH if expected_count == 0 else expected_prev
    if chain.get('head_hash') != expected_head_hash:
        issues.append({'code': 'head_hash_mismatch', 'message': 'Manifest chain head_hash does not match chain tip.'})

    head_obj = chain.get('head')
    if expected_count > 0 and not content_withheld:
        if not isinstance(head_obj, dict):
            issues.append({'code': 'missing_head', 'message': 'Manifest chain.head is missing for non-empty bundle.'})
        else:
            try:
                expected_cp = compute_checkpoint_hash(
                    {k: v for k, v in head_obj.items() if k != 'checkpoint_hash'}
                )
                if (
                    head_obj.get('record_id') != record_id
                    or head_obj.get('entry_count') != expected_count
                    or head_obj.get('head_seq') != expected_count
                    or head_obj.get('head_hash') != expected_head_hash
                    or head_obj.get('checkpoint_hash') != expected_cp
                ):
                    issues.append({'code': 'checkpoint_hash_mismatch', 'message': 'Manifest chain head checkpoint_hash mismatch.'})
                if last_timestamp and head_obj.get('updated_at') != last_timestamp:
                    issues.append({'code': 'head_timestamp_mismatch', 'message': 'Manifest chain head updated_at mismatch.'})
            except Exception as exc:
                issues.append({'code': 'invalid_head', 'message': f'Invalid manifest head: {exc}'})

    # Files table check
    files_list = manifest.get('files')
    if not isinstance(files_list, list):
        issues.append({'code': 'invalid_files_list', 'message': 'Manifest files must be a list.'})
        files_list = []

    files_by_path: dict[str, dict[str, Any]] = {}
    verified_file_count = 0
    for fitem in files_list:
        if not isinstance(fitem, dict):
            issues.append({'code': 'invalid_file_entry', 'message': 'Manifest file record must be an object.'})
            continue
        try:
            rel = _validate_relative_bundle_path(fitem.get('path'))
            expected_sha = validate_hex64(fitem.get('sha256'), 'Bundled file SHA-256')
        except ValueError as exc:
            issues.append({'code': 'invalid_file_entry', 'message': str(exc)})
            continue
        bsize = fitem.get('byte_size')
        if not is_strict_int(bsize) or bsize < 0:
            issues.append({'code': 'invalid_file_size', 'message': f'File {rel!r} has invalid byte_size.'})
            continue
        if rel in files_by_path:
            issues.append({'code': 'duplicate_file_entry', 'message': f'Duplicate manifest entry for {rel!r}.'})
            continue
        files_by_path[rel] = fitem
        if file_reader is not None:
            raw_bytes = file_reader(rel)
            if raw_bytes is None:
                issues.append({'code': 'missing_bundled_file', 'message': f'Bundled file missing: {rel!r}.'})
                continue
            if len(raw_bytes) != bsize:
                issues.append({'code': 'bundled_file_size_mismatch', 'message': f'Size mismatch for {rel!r}.'})
                continue
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            if actual_sha != expected_sha:
                issues.append({'code': 'bundled_file_hash_mismatch', 'message': f'SHA-256 mismatch for {rel!r}.'})
                continue
            if rel == BUNDLE_HTML_FILENAME:
                html_str = raw_bytes.decode('utf-8', errors='replace')
                if _SCRIPT_TAG_RE.search(html_str) or _EXTERNAL_TAG_URL_RE.search(html_str):
                    issues.append({'code': 'unsafe_bundle_html', 'message': 'Bundle index.html contains disallowed active or external content.'})
                    continue
            verified_file_count += 1

    if present_paths is not None:
        expected_set = set(files_by_path) | {BUNDLE_MANIFEST_FILENAME}
        actual_set = set(present_paths)
        stray = sorted(actual_set - expected_set)
        if stray:
            issues.append({'code': 'unexpected_bundle_files', 'message': f'Unexpected unindexed files in bundle: {", ".join(stray)}'})

    # Attachments & redaction gaps
    atts_list = manifest.get('attachments')
    if isinstance(atts_list, list):
        for att in atts_list:
            if not isinstance(att, dict):
                continue
            if att.get('redacted') is True:
                if att.get('bundle_path') is not None or att.get('redaction_notice') != REDACTED_BUNDLE_NOTICE:
                    issues.append({'code': 'invalid_redacted_attachment', 'message': f'Redacted attachment {att.get("attachment_id")!r} invalid.'})
                else:
                    redacted_gaps.append({
                        'kind': 'attachment',
                        'attachment_id': str(att.get('attachment_id') or ''),
                        'content_sha256': str(att.get('content_sha256') or ''),
                        'notice': REDACTED_BUNDLE_NOTICE,
                        'redaction_ids': list(att.get('redaction_ids') or []),
                    })
                continue
            bpath = att.get('bundle_path')
            if isinstance(bpath, str) and bpath:
                fmeta = files_by_path.get(bpath)
                if fmeta is None:
                    issues.append({'code': 'missing_attachment_in_files', 'message': f'Attachment path {bpath!r} missing from files table.'})
                elif fmeta.get('sha256') != att.get('content_sha256') or fmeta.get('byte_size') != att.get('byte_size'):
                    issues.append({'code': 'attachment_manifest_mismatch', 'message': f'Attachment metadata mismatch for {bpath!r}.'})

    # Submission seal check
    seal = manifest.get('submission_seal')
    if isinstance(seal, dict):
        if seal.get('redacted') is True:
            if seal.get('bundle_path') is not None or seal.get('redaction_notice') != REDACTED_BUNDLE_NOTICE:
                issues.append({'code': 'invalid_redacted_seal', 'message': 'Redacted submission_seal must withhold bundle_path and carry notice.'})
        elif seal.get('has_submitted_file'):
            bpath = seal.get('bundle_path')
            if not isinstance(bpath, str) or bpath not in files_by_path:
                issues.append({'code': 'missing_submitted_file_in_bundle', 'message': 'Sealed submitted file is missing from bundle files list.'})
            else:
                fmeta = files_by_path[bpath]
                if fmeta.get('sha256') != seal.get('file_sha256') or fmeta.get('byte_size') != seal.get('byte_size'):
                    issues.append({'code': 'submitted_file_manifest_mismatch', 'message': 'Sealed submitted file SHA-256/size mismatch in files table.'})

    # Optional Record fingerprint verification against bundled chain
    fp_result: dict[str, Any] | None = None
    if fingerprint is not None:
        try:
            parsed_fp = parse_record_fingerprint(fingerprint)
            expected_tag = compute_record_tag(record_id) if record_id else ''
            recorded_hash = verified_by_seq.get(parsed_fp.head_seq)
            if expected_tag and parsed_fp.record_tag != expected_tag:
                fp_result = {'valid': False, 'message': 'Record fingerprint belongs to a different work record.'}
                issues.append({'code': 'record_tag_mismatch', 'message': fp_result['message']})
            elif recorded_hash is None:
                fp_result = {'valid': False, 'message': f'Fingerprinted sequence #{parsed_fp.head_seq} is not present in bundle.'}
                issues.append({'code': 'fingerprint_seq_missing', 'message': fp_result['message']})
            elif recorded_hash != parsed_fp.head_hash:
                fp_result = {'valid': False, 'message': f'Fingerprint hash mismatch at sequence #{parsed_fp.head_seq}.'}
                issues.append({'code': 'fingerprint_hash_mismatch', 'message': fp_result['message']})
            else:
                fp_result = {
                    'valid': True,
                    'seq': parsed_fp.head_seq,
                    'record_tag': parsed_fp.record_tag,
                    'head_hash': parsed_fp.head_hash,
                }
        except ValueError as exc:
            fp_result = {'valid': False, 'message': str(exc)}
            issues.append({'code': 'invalid_fingerprint', 'message': str(exc)})

    return {
        'valid': len(issues) == 0,
        'status': 'valid' if len(issues) == 0 else 'invalid',
        'record_id': record_id,
        'entry_count': expected_count,
        'verified_file_count': verified_file_count,
        'redacted_gaps': redacted_gaps,
        'fingerprint_verification': fp_result,
        'issues': issues,
    }


def _read_regular_file_under(root: Path, relpath: str) -> bytes | None:
    parts = _validate_relative_bundle_path(relpath).split('/')
    cur_fd = os.open(root, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        for segment in parts[:-1]:
            st = os.lstat(segment, dir_fd=cur_fd)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise ValueError(f'Bundle directory segment {segment!r} cannot be a symlink or non-directory.')
            next_fd = os.open(segment, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0), dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
        leaf = parts[-1]
        try:
            leaf_st = os.lstat(leaf, dir_fd=cur_fd)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(leaf_st.st_mode) or not stat.S_ISREG(leaf_st.st_mode):
            raise ValueError(f'Bundle file {relpath!r} must be an ordinary regular file.')
        if leaf_st.st_size > MAX_BUNDLE_FILE_BYTES:
            raise ValueError(f'Bundle file {relpath!r} exceeds maximum supported size.')
        file_fd = os.open(leaf, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0), dir_fd=cur_fd)
        try:
            stream = os.fdopen(file_fd, 'rb')
        except BaseException:
            os.close(file_fd)
            raise
        with stream:
            data = stream.read(MAX_BUNDLE_FILE_BYTES + 1)
            if len(data) > MAX_BUNDLE_FILE_BYTES:
                raise ValueError(f'Bundle file {relpath!r} exceeds maximum supported size.')
            return data
    finally:
        os.close(cur_fd)


def _walk_bundle_files(root: Path) -> list[str]:
    found: list[str] = []

    def _walk(dir_fd: int, prefix: str) -> None:
        with os.scandir(dir_fd) as it:
            for entry in it:
                rel = f'{prefix}/{entry.name}' if prefix else entry.name
                st = os.lstat(entry.name, dir_fd=dir_fd)
                if stat.S_ISLNK(st.st_mode):
                    raise ValueError(f'Bundle directory cannot contain symbolic link: {rel!r}')
                if stat.S_ISDIR(st.st_mode):
                    sub_fd = os.open(entry.name, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0), dir_fd=dir_fd)
                    try:
                        _walk(sub_fd, rel)
                    finally:
                        os.close(sub_fd)
                elif stat.S_ISREG(st.st_mode):
                    found.append(rel)
                else:
                    raise ValueError(f'Bundle directory contains non-regular entry: {rel!r}')

    root_st = os.lstat(root)
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise ValueError('Bundle directory must be an ordinary directory.')
    root_fd = os.open(root, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        _walk(root_fd, '')
    finally:
        os.close(root_fd)
    return sorted(found)


def verify_bundle_directory(
    bundle_dir: Path | str,
    *,
    fingerprint: str | None = None,
) -> dict[str, Any]:
    """Verify an exported submission bundle directory offline."""
    root = Path(bundle_dir)
    present_paths = _walk_bundle_files(root)
    raw_manifest = _read_regular_file_under(root, BUNDLE_MANIFEST_FILENAME)
    if raw_manifest is None:
        return {
            'valid': False,
            'status': 'invalid',
            'issues': [{'code': 'missing_manifest', 'message': 'Bundle directory is missing manifest.json.'}],
            'redacted_gaps': [],
            'verified_file_count': 0,
        }
    manifest_obj = parse_strict_json(raw_manifest.decode('utf-8'))
    return verify_bundle_manifest(
        manifest_obj,
        file_reader=lambda rel: _read_regular_file_under(root, rel),
        present_paths=present_paths,
        fingerprint=fingerprint,
    )


def verify_bundle_zip(
    zip_data: Path | str | bytes,
    *,
    fingerprint: str | None = None,
) -> dict[str, Any]:
    """Verify an exported ``.zip`` submission bundle offline."""
    if isinstance(zip_data, (bytes, bytearray)):
        stream: Any = io.BytesIO(bytes(zip_data))
        with zipfile.ZipFile(stream, 'r') as zf:
            return _verify_open_zipfile(zf, fingerprint=fingerprint)
    path = Path(zip_data)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError('Bundle zip must be an ordinary file, not a symlink.')
    with zipfile.ZipFile(path, 'r') as zf:
        return _verify_open_zipfile(zf, fingerprint=fingerprint)


def _verify_open_zipfile(zf: zipfile.ZipFile, *, fingerprint: str | None = None) -> dict[str, Any]:
    names: list[str] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        _validate_relative_bundle_path(info.filename)
        if stat.S_ISLNK(info.external_attr >> 16):
            raise ValueError(f'Bundle zip cannot contain symbolic link entry: {info.filename!r}')
        names.append(info.filename)
    if BUNDLE_MANIFEST_FILENAME not in names:
        return {
            'valid': False,
            'status': 'invalid',
            'issues': [{'code': 'missing_manifest', 'message': 'Bundle zip is missing manifest.json.'}],
            'redacted_gaps': [],
            'verified_file_count': 0,
        }
    raw_manifest = zf.read(BUNDLE_MANIFEST_FILENAME)
    manifest_obj = parse_strict_json(raw_manifest.decode('utf-8'))

    def _zip_reader(rel: str) -> bytes | None:
        try:
            info = zf.getinfo(rel)
        except KeyError:
            return None
        if info.file_size > MAX_BUNDLE_FILE_BYTES:
            raise ValueError(f'Bundled zip entry {rel!r} exceeds safety size limit.')
        with zf.open(info, 'r') as entry_stream:
            data = entry_stream.read(MAX_BUNDLE_FILE_BYTES + 1)
            if len(data) > MAX_BUNDLE_FILE_BYTES:
                raise ValueError(f'Bundled zip entry {rel!r} exceeds safety size limit.')
            return data

    return verify_bundle_manifest(
        manifest_obj,
        file_reader=_zip_reader,
        present_paths=sorted(names),
        fingerprint=fingerprint,
    )
