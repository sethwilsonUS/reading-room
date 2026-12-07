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
from html.parser import HTMLParser
import io
import json
import math
import os
from pathlib import Path
import re
import stat
from typing import Any, Callable, Mapping, Sequence
import zipfile

from .assistant_chats import derive_assistant_chats, validate_assistant_chat_chain_references
from .chain import build_head, compute_checkpoint_hash, compute_content_hash, parse_strict_json
from .conversations import LinkedConversationExport, conversation_format_label, derive_conversation_links
from .export import (
    _HTML_STYLES,
    _TrustedHtml,
    _append_md_entry_details,
    _apply_note_field_redactions,
    _author_work_entries,
    _build_attachment_redaction_index,
    _build_redaction_indexes,
    _entry_summary_segments,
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
    _render_html_assistant_chat,
    _render_html_conversation,
    _render_html_entry,
    _render_html_work_note,
    _render_markdown_assistant_chat,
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
    validate_submission_id,
    validate_timestamp,
)
from .pre_submission import compute_ai_activity_tallies
from .proofreading import derive_proofreading_passes
from .redactions import ActiveRedaction, apply_redactions_to_segments, redactions_for_export
from .submission import derive_submission_seals

BUNDLE_MANIFEST_FILENAME = 'manifest.json'
BUNDLE_HTML_FILENAME = 'index.html'
BUNDLE_MARKDOWN_FILENAME = 'index.md'
BUNDLE_HOW_TO_CHECK_FILENAME = 'how-to-check.html'
ATTACHMENTS_BUNDLE_DIR = 'attachments'
SUBMITTED_BUNDLE_DIR = 'submitted'
MAX_BUNDLE_FILE_BYTES = 100 * 1024 * 1024
MAX_MANIFEST_BYTES = 32 * 1024 * 1024
FIXED_BUNDLE_LIMITATIONS_STATEMENT = (
    'A valid Record packet shows that its unredacted entries and included files match their recorded '
    'integrity checks—and, when matched against a previously shared Record stamp (work record reference), '
    'that the stamped entries existed in that state by the time the stamp was shared and still start this '
    'record. It does not prove that no AI was used outside the record, where ideas originated, that the '
    'record is complete, that entries added after a shared Record stamp were never replaced, or (without '
    'an externally timestamped Record stamp) when the record was created or that the entire record was '
    'not rebuilt from scratch.'
)
BUNDLE_FAILURE_CAUSES: tuple[str, ...] = ('altered', 'missing', 'rebuilt', 'not in this bundle')

_ISSUE_CAUSE_MAP: dict[str, str] = {
    'invalid_manifest': 'altered',
    'invalid_manifest_number': 'altered',
    'unsupported_bundle_version': 'altered',
    'unsupported_schema_version': 'altered',
    'invalid_record_id': 'altered',
    'missing_chain': 'missing',
    'invalid_chain_entries': 'altered',
    'invalid_genesis_hash': 'altered',
    'invalid_entry_item': 'altered',
    'sequence_gap': 'altered',
    'invalid_hash': 'altered',
    'chain_link_broken': 'altered',
    'redacted_content_leaked': 'altered',
    'missing_redaction_notice': 'altered',
    'invalid_redacted_flag': 'altered',
    'invalid_entry_payload': 'altered',
    'record_id_mismatch': 'altered',
    'entry_metadata_mismatch': 'altered',
    'invalid_entry_id': 'altered',
    'duplicate_entry_id': 'altered',
    'duplicate_chat_turn_id': 'altered',
    'invalid_chat_turn_reference': 'altered',
    'duplicate_chat_link': 'altered',
    'invalid_chat_link_reference': 'altered',
    'entry_hash_mismatch': 'altered',
    'head_count_mismatch': 'missing',
    'head_hash_mismatch': 'altered',
    'missing_head': 'missing',
    'checkpoint_hash_mismatch': 'altered',
    'head_timestamp_mismatch': 'altered',
    'invalid_head': 'altered',
    'invalid_files_list': 'altered',
    'invalid_file_entry': 'altered',
    'invalid_file_size': 'altered',
    'duplicate_file_entry': 'altered',
    'missing_bundled_file': 'missing',
    'bundled_file_size_mismatch': 'altered',
    'bundled_file_hash_mismatch': 'altered',
    'unsafe_bundle_html': 'altered',
    'missing_bundle_html': 'missing',
    'missing_bundle_markdown': 'missing',
    'unexpected_bundle_files': 'altered',
    'invalid_export_scope': 'altered',
    'unjustified_redaction_gap': 'altered',
    'redaction_ids_mismatch': 'altered',
    'unapplied_entry_redaction': 'altered',
    'unreadable_bundle': 'altered',
    'invalid_attachments_list': 'altered',
    'invalid_attachment_entry': 'altered',
    'duplicate_attachment_metadata': 'altered',
    'invalid_redacted_attachment': 'altered',
    'attachment_chain_mismatch': 'altered',
    'unapplied_attachment_redaction': 'altered',
    'unexpected_attachment_metadata': 'altered',
    'missing_attachment_in_files': 'missing',
    'attachment_manifest_mismatch': 'altered',
    'missing_attachment_metadata': 'missing',
    'invalid_submission_seals_list': 'altered',
    'invalid_submission_seal': 'altered',
    'duplicate_submission_seal': 'altered',
    'invalid_redacted_seal': 'altered',
    'unexpected_submission_seal': 'altered',
    'missing_submission_seal_metadata': 'missing',
    'seal_redacted_mismatch': 'altered',
    'invalid_submission_seal_chain_entry': 'altered',
    'submission_seal_chain_mismatch': 'altered',
    'unverified_submission_archive': 'missing',
    'missing_submitted_file_in_bundle': 'missing',
    'submitted_file_manifest_mismatch': 'altered',
    'unexpected_submitted_file_path': 'altered',
    'post_seal_fingerprint_mismatch': 'altered',
    'submission_seal_head_mismatch': 'altered',
    'record_tag_mismatch': 'not in this bundle',
    'fingerprint_seq_missing': 'missing',
    'fingerprint_hash_mismatch': 'rebuilt',
    'fingerprint_chain_tampered': 'altered',
    'invalid_fingerprint': 'altered',
    'source_record_tampered': 'altered',
    'missing_manifest': 'missing',
}

_CHAIN_ISSUE_CODES: frozenset[str] = frozenset({
    'invalid_manifest',
    'invalid_manifest_number',
    'unsupported_bundle_version',
    'unsupported_schema_version',
    'invalid_record_id',
    'missing_chain',
    'invalid_chain_entries',
    'invalid_genesis_hash',
    'invalid_entry_item',
    'sequence_gap',
    'invalid_hash',
    'chain_link_broken',
    'redacted_content_leaked',
    'missing_redaction_notice',
    'invalid_redacted_flag',
    'invalid_entry_payload',
    'record_id_mismatch',
    'entry_metadata_mismatch',
    'invalid_entry_id',
    'duplicate_entry_id',
    'duplicate_chat_turn_id',
    'invalid_chat_turn_reference',
    'duplicate_chat_link',
    'invalid_chat_link_reference',
    'entry_hash_mismatch',
    'head_count_mismatch',
    'head_hash_mismatch',
    'missing_head',
    'checkpoint_hash_mismatch',
    'head_timestamp_mismatch',
    'invalid_head',
    'invalid_export_scope',
    'unjustified_redaction_gap',
    'redaction_ids_mismatch',
    'unapplied_entry_redaction',
})

_FILENAME_SLUG_RE = re.compile(r'[^a-z0-9]+')
_SAFE_LEAF_RE = re.compile(r'[^A-Za-z0-9._-]+')
_SCRIPT_TAG_RE = re.compile(r'<\s*script\b', re.IGNORECASE)
_EXTERNAL_TAG_URL_RE = re.compile(r'''(?:href|src|action)\s*=\s*["']\s*(?:https?:|//)''', re.IGNORECASE)
_UNSAFE_CSS_RE = re.compile(
    r'(?<![a-z0-9-])(?:url\s*\(|@import\b|expression\s*\(|-moz-binding\s*:|behavior\s*:)',
    re.IGNORECASE,
)
_ALLOWED_BUNDLE_HTML_TAGS: frozenset[str] = frozenset({
    'html',
    'head',
    'meta',
    'title',
    'style',
    'body',
    'header',
    'nav',
    'main',
    'footer',
    'section',
    'article',
    'aside',
    'div',
    'h1',
    'h2',
    'h3',
    'h4',
    'h5',
    'h6',
    'p',
    'a',
    'ul',
    'ol',
    'li',
    'dl',
    'dt',
    'dd',
    'table',
    'thead',
    'tbody',
    'tr',
    'th',
    'td',
    'blockquote',
    'pre',
    'code',
    'strong',
    'em',
    'span',
    'del',
    'ins',
    'time',
})
_ALLOWED_BUNDLE_HTML_ATTRS: frozenset[str] = frozenset({
    'lang',
    'charset',
    'name',
    'content',
    'http-equiv',
    'class',
    'id',
    'href',
    'role',
    'aria-label',
    'aria-labelledby',
    'tabindex',
    'scope',
    'datetime',
    'data-redaction-ids',
    'data-speaker-role',
})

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


def _is_safe_bundle_href(href: str) -> bool:
    if not href or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in href):
        return False
    if href.startswith('#'):
        return len(href) > 1 and ':' not in href
    if ':' in href or '\\' in href or href.startswith('//'):
        return False
    try:
        _validate_relative_bundle_path(href)
    except ValueError:
        return False
    return True


def _has_required_csp_directives(content: str) -> bool:
    directives = {
        part.strip().lower()
        for part in content.split(';')
        if part.strip()
    }
    return {
        "default-src 'none'",
        "style-src 'unsafe-inline'",
        "base-uri 'none'",
        "form-action 'none'",
    }.issubset(directives)


class _BundleHtmlValidator(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.error: str | None = None
        self.csp_values: list[str] = []
        self._in_style = False
        self._style_chunks: list[str] = []

    def _set_error(self, message: str) -> None:
        if self.error is None:
            self.error = message

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._check_tag(tag.lower(), attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._check_tag(tag.lower(), attrs)

    def handle_endtag(self, tag: str) -> None:
        ltag = tag.lower()
        if ltag == 'style':
            self._in_style = False
            css_raw = ''.join(self._style_chunks)
            self._style_chunks.clear()
            css_no_comments = re.sub(r'/\*.*?\*/', '', css_raw, flags=re.DOTALL)
            if _UNSAFE_CSS_RE.search(css_no_comments):
                self._set_error('Bundle index.html stylesheet contains disallowed url(), @import, or expression rules.')

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self._style_chunks.append(data)

    def _check_tag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._in_style:
            self._set_error('Bundle index.html contains nested markup inside <style>.')
            return
        if tag not in _ALLOWED_BUNDLE_HTML_TAGS:
            self._set_error(f'Bundle index.html contains disallowed HTML tag <{tag}>.')
            return
        if tag == 'style':
            self._in_style = True
            self._style_chunks.clear()
        attr_map: dict[str, str] = {}
        for raw_key, raw_val in attrs:
            key = raw_key.lower()
            if key.startswith('on') or key not in _ALLOWED_BUNDLE_HTML_ATTRS:
                self._set_error(f'Bundle index.html contains disallowed HTML attribute {key!r} on <{tag}>.')
                return
            attr_map[key] = '' if raw_val is None else raw_val
        if 'href' in attr_map:
            if tag != 'a':
                self._set_error(f'Bundle index.html allows href only on <a>, not <{tag}>.')
                return
            href = attr_map['href'].strip()
            if not _is_safe_bundle_href(href):
                self._set_error(f'Bundle index.html contains disallowed href URL: {href!r}.')
                return
        if tag == 'meta':
            http_eq = attr_map.get('http-equiv', '').strip().lower()
            if http_eq == 'content-security-policy':
                self.csp_values.append(attr_map.get('content', ''))
            elif 'charset' not in attr_map and attr_map.get('name', '').strip().lower() != 'viewport':
                self._set_error('Bundle index.html contains a disallowed <meta> tag.')


def _validate_bundle_html(html_text: str) -> str | None:
    if _SCRIPT_TAG_RE.search(html_text):
        return 'Bundle index.html contains a disallowed <script> tag.'
    if _EXTERNAL_TAG_URL_RE.search(html_text):
        return 'Bundle index.html contains a disallowed external resource or link URL.'
    validator = _BundleHtmlValidator()
    try:
        validator.feed(html_text)
        validator.close()
    except Exception as exc:
        return f'Bundle index.html could not be parsed cleanly: {exc}'
    if validator._in_style:
        return 'Bundle index.html has an unclosed <style> block.'
    if validator.error is not None:
        return validator.error
    if not any(_has_required_csp_directives(val) for val in validator.csp_values):
        return 'Bundle index.html is missing the required offline Content-Security-Policy <meta> tag.'
    return None


def _assert_finite_numbers(value: Any, path: str) -> None:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f'Bundle manifest contains a non-finite float at {path}.')
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_finite_numbers(item, f'{path}.{key}')
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_finite_numbers(item, f'{path}[{idx}]')


def _assert_manifest_numbers(
    value: Any,
    path: str = 'manifest',
    *,
    allow_entry_details_floats: bool = True,
) -> None:
    if isinstance(value, float):
        raise ValueError(f'Bundle manifest contains a disallowed float at {path}.')
    if isinstance(value, dict):
        for key, item in value.items():
            child_path = f'{path}.{key}'
            if (
                allow_entry_details_floats
                and key == 'details'
                and path.startswith('manifest.chain.entries[')
                and path.endswith('].entry')
            ):
                _assert_finite_numbers(item, child_path)
            else:
                _assert_manifest_numbers(item, child_path, allow_entry_details_floats=allow_entry_details_floats)
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_manifest_numbers(item, f'{path}[{idx}]', allow_entry_details_floats=allow_entry_details_floats)


def _visible_manual_tools(
    entries: Sequence[WorkRecordEntry],
    *,
    redacted_entry_ids: Mapping[str, list[str]],
    entry_redactions: Mapping[tuple[str, str], list[ActiveRedaction]],
    withhold_content: bool,
) -> list[str]:
    if withhold_content:
        return []
    tools: set[str] = set()
    for entry in entries:
        if entry.category != 'ai_assistance' or entry.entry_type != 'manual_ai_entry':
            continue
        if entry.entry_id in redacted_entry_ids:
            continue
        if not isinstance(entry.details, dict):
            continue
        raw_tool = entry.details.get('tool')
        if not isinstance(raw_tool, str) or not raw_tool.strip():
            continue
        reds = entry_redactions.get((entry.entry_id, 'details.tool'), [])
        if reds:
            segs, _ = apply_redactions_to_segments(raw_tool, reds)
            rendered = _segments_to_text(segs).strip()
        else:
            rendered = raw_tool.strip()
        if rendered:
            tools.add(rendered)
    return sorted(tools)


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


def _apply_entry_field_text(
    entry_id: str,
    field_path: str,
    raw_val: str,
    entry_redactions: Mapping[tuple[str, str], list[ActiveRedaction]],
) -> str:
    if not entry_id or not raw_val:
        return raw_val
    reds = entry_redactions.get((entry_id, field_path), [])
    if not reds:
        return raw_val
    segs, _ = apply_redactions_to_segments(raw_val, reds)
    return _segments_to_text(segs)


def _assistive_technology_bundle_note(ctx: ExportContext) -> str:
    if ctx.include_assistive_technology_disclosure:
        return ASSISTIVE_TECHNOLOGY_DISCLOSURE_SENTENCE
    return (
        'Read-aloud and assistive-technology sessions are recorded as reading and '
        'accessibility activity, never as AI assistance.'
    )


def _compact_note_category_summary(confirmed_notes: Sequence[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for note in confirmed_notes:
        cat = str(note.get('note_category') or 'note')
        label = WORK_NOTE_CATEGORY_LABELS.get(cat, cat.replace('_', ' '))
        counts[label] = counts.get(label, 0) + 1
    return ', '.join(f'{count} {label}' for label, count in sorted(counts.items()))


def _build_bundle_seal_view(
    raw_seal: dict[str, Any],
    *,
    submission_files: Mapping[str, tuple[bytes, str]],
    submission_statuses: Mapping[str, tuple[bool, str]] | None = None,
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
    if submission_statuses is not None and sub_id in submission_statuses:
        archive_verified, status_err = submission_statuses[sub_id]
        if status_err:
            integrity_error = status_err
    elif has_file:
        if sub_id in submission_files and not integrity_error:
            archive_verified = True
        else:
            archive_verified = False
            if not integrity_error:
                integrity_error = 'Archived submission file is missing or unverified.'
    else:
        archive_verified = True

    if has_file and archive_verified and sub_id in submission_files and not integrity_error:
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
            'archive_verified': bool(archive_verified),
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
    detail_redacted_ids: frozenset[str],
    notes_state: dict[str, Any],
    assistant_chats_state: dict[str, Any],
    tallies: dict[str, Any],
    passes: Sequence[dict[str, Any]],
    latest_pre_sub: dict[str, Any] | None,
    latest_disclosure_entry: WorkRecordEntry | None = None,
    seal_views: Sequence[dict[str, Any]],
    attachment_views: Sequence[dict[str, Any]],
    linked_attachments: Sequence[LinkedAttachmentExport],
    linked_conversations: Sequence[LinkedConversationExport],
    known_conv_ids: set[str],
    planned_file_digests: Sequence[dict[str, Any]],
) -> str:
    title = ctx.project_title.strip() or ctx.project_id
    lines: list[str] = [
        f'# Record Packet: {_md_inline(title)}',
        '',
        f'- **Project ID:** {_md_code_span(ctx.project_id)}',
    ]
    if ctx.parent_label.strip():
        lines.append(f'- **Scope:** {_md_inline(ctx.parent_label.strip())}')
    lines.extend([
        f'- **Author:** {_md_inline(ctx.author_label.strip() or "Author")}',
        f'- **Generated (UTC):** {_md_inline(generated_at)}',
        f'- **Integrity status:** {_md_inline(_verification_label(verification))}',
        f'- **Packet format version:** `v{BUNDLE_FORMAT_VERSION}` (record `v{SCHEMA_VERSION}`)',
    ])
    if resolved_scope != GLOBAL_EXPORT_SCOPE or matching_redactions:
        lines.append(f'- **Export scope:** {_md_inline(_export_scope_label(resolved_scope))}')
    if matching_redactions:
        lines.append(
            f'- **Visible export redactions applied:** {len(matching_redactions)} '
            f'(redacted items carry only hashes and "{REDACTED_BUNDLE_NOTICE}")'
        )
    if ctx.ai_policy.strip():
        lines.extend(['', '**Course or project AI policy:**', '', _md_escaped_blockquote(ctx.ai_policy.strip())])

    # Part 1: 1-page Hybrid Process Summary (Author FIRST -> AI Tallies -> Disclosure & Seal)
    assistive_note = _assistive_technology_bundle_note(ctx)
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
        f'> **Assistive technology note:** {assistive_note}',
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

    notes_summary_line = str(len(confirmed_notes))
    if not withhold_content and confirmed_notes:
        cat_summary = _compact_note_category_summary(confirmed_notes)
        if cat_summary:
            notes_summary_line = f'{len(confirmed_notes)} ({cat_summary}; full text in Appendix 2.4)'
    elif withhold_content and confirmed_notes:
        notes_summary_line = f'{len(confirmed_notes)} ({REDACTED_BUNDLE_NOTICE})'

    lines.extend([
        f'- **Author-attributed entries:** {len(author_entries)}',
        f'- **Confirmed Work notes:** {notes_summary_line}',
        f'- **Library reading / selections / verifications:** {read_units_count} marked read, {reading_opened_count} opened, {selection_count} selection(s), {quotation_verifications_count} quotation/citation verification(s)',
        f'- **Process-evidence attachments:** {len(process_atts)}',
        f'- **Draft snapshots & author editorial decisions:** {snapshot_count} snapshot(s), {decision_count} editorial decision(s)',
        f'- **Assistive technology (read-aloud, never AI assistance):** {read_aloud_count}',
        '',
    ])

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
    if latest_pre_sub is not None:
        ps_eid = str(latest_pre_sub['entry_id'])
        if withhold_content or ps_eid in redacted_entry_ids:
            lines.append(f'- **Ready-to-submit quotation check:** {REDACTED_BUNDLE_NOTICE}')
        else:
            ps_det = latest_pre_sub['details']
            draft_fn = _apply_entry_field_text(
                ps_eid,
                'details.draft_filename',
                str(ps_det.get('draft_filename') or 'draft'),
                entry_redactions,
            )
            ready_text = 'Ready (soft gate)' if ps_det.get('ready') else f'{ps_det.get("blocking_count", 0)} unacknowledged blocking item(s)'
            lines.append(
                f'- **Ready-to-submit quotation check ({_md_inline(draft_fn)}):** '
                f'{ps_det.get("quotation_count", 0)} quotation(s) checked, '
                f'{ps_det.get("quotation_open_discrepancies", 0)} open discrepancy/ies, status: {_md_inline(ready_text)}'
            )
    else:
        lines.append('- **Ready-to-submit quotation check:** No recorded ready-to-submit check entry.')
    lines.extend([
        f'- **Proofreading passes:** {proof_totals["passes"]} pass(es), {proof_totals["proposed_edits"]} proposed edit(s) '
        f'(adopted: {proof_totals["adopted"]}, rejected: {proof_totals["rejected"]}, '
        f'rewritten: {proof_totals["rewritten"]}, ambiguous: {proof_totals["ambiguous"]}, '
        f'pending/unreconciled: {proof_totals["pending"]}), {proof_totals["comments"]} substantive comment(s)',
        f'- **Project assistant chats:** {assistant_chats_state["chat_count"]} chat(s)'
        + (
            f' ({assistant_chats_state["linked_chat_count"]} linked after the fact)'
            if assistant_chats_state.get('linked_chat_count')
            else ''
        )
        + f', {assistant_chats_state["total_turns"]} total turn(s) '
        f'({assistant_chats_state["branch_event_count"]} branch event(s), '
        f'{assistant_chats_state["interrupted_or_failed_count"]} stopped/failed/interrupted'
        + (
            f', {assistant_chats_state["policy_decline_count"]} policy decline(s)'
            if assistant_chats_state.get('policy_decline_count')
            else ''
        )
        + ')',
        *(
            [
                f'- **In-app assistant library tools:** {int(tallies.get("in_app_tool_action_count", 0))} '
                f'(search: {(tallies.get("in_app_tool_breakdown") or {}).get("search", 0)}, '
                f'read: {(tallies.get("in_app_tool_breakdown") or {}).get("read", 0)}, '
                f'citation: {(tallies.get("in_app_tool_breakdown") or {}).get("citation", 0)}, '
                f'suggested selection: {(tallies.get("in_app_tool_breakdown") or {}).get("selection_suggested", 0)})'
            ]
            if tallies.get('in_app_tool_action_count')
            else []
        ),
        *(
            [f'- **Policy refusals & activity-rule declines:** {tallies.get("agent_policy_refusal_count", 0)}']
            if tallies.get('agent_policy_refusal_count')
            else []
        ),
        f'- **Linked & attached AI chats:** {tallies.get("linked_conversation_count", 0)} linked conversation(s), '
        f'{tallies.get("external_chat_attachment_count", 0)} external chat attachment(s)',
        f'- **Manual AI entries:** {tallies.get("manual_ai_count", 0)}'
        + (f' ({", ".join(_md_inline(t) for t in tallies.get("manual_tools") or [])})' if tallies.get('manual_tools') else ''),
        f'- **Unconfirmed agent-dictated Work notes (pending):** {len(pending_notes)}',
        '',
    ])
    if assistant_chats_state['chats']:
        lines.extend([
            '#### Project Assistant Chats (Latest Path Summary)',
            '',
            'Latest path of each recorded project assistant chat. Complete chats including all edited and regenerated branches appear in Appendix 2.6.',
            '',
        ])
        for idx, chat in enumerate(assistant_chats_state['chats'], start=1):
            _render_markdown_assistant_chat(
                lines,
                chat,
                index=idx,
                mode='latest_path',
                author_label=ctx.author_label.strip() or 'Author',
                heading_level=5,
                entry_redactions=entry_redactions,
                redacted_entry_ids=redacted_entry_ids,
                withhold_content=withhold_content,
                withhold_notice=REDACTED_BUNDLE_NOTICE,
            )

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
                lines.append(f'- **Post-seal Record stamp (work record reference):** {REDACTED_BUNDLE_NOTICE}')
            else:
                lines.append(
                    f'- **Post-seal Record stamp (work record reference):** {_md_code_span(str(fp.get("fingerprint") or ""))}'
                )
        lines.extend(['', '**Finalized disclosure statement:**', '', _md_escaped_blockquote(str(latest_seal.get('disclosure_text') or ''))])

    show_saved_disclosure = latest_disclosure_entry is not None and (
        latest_seal is None or int(latest_disclosure_entry.seq) > int(latest_seal['seal_seq'])
    )
    if show_saved_disclosure and latest_disclosure_entry is not None:
        saved_heading = (
            'Saved AI disclosure statement (unsealed)'
            if latest_seal is None
            else 'Newer saved AI disclosure statement (saved after latest Submission seal — not yet resealed)'
        )
        saved_note = (
            'Saved by the author in Finish and submit; not yet sealed into a Submission seal.'
            if latest_seal is None
            else 'Updated by the author after the latest Submission seal above and not yet resealed.'
        )
        if withhold_content or latest_disclosure_entry.entry_id in redacted_entry_ids:
            lines.extend([
                '',
                f'- **{saved_heading}:** entry #{latest_disclosure_entry.seq} '
                f'(hash {_md_code_span(str(latest_disclosure_entry.content_hash))}): {REDACTED_BUNDLE_NOTICE}',
            ])
        else:
            saved_text = str(latest_disclosure_entry.details.get('disclosure_text') or '').strip()
            lines.extend([
                '',
                f'#### {saved_heading}',
                '',
                saved_note,
                '',
                f'- **Recorded entry:** sequence #{latest_disclosure_entry.seq} ({_md_code_span(latest_disclosure_entry.entry_id)})',
                f'- **Saved at (UTC):** {_md_inline(latest_disclosure_entry.timestamp)}',
                '',
                '**Saved AI disclosure wording (unsealed):**',
                '',
                _md_escaped_blockquote(saved_text),
            ])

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
                    lines.append(f'- **Post-seal Record stamp:** {REDACTED_BUNDLE_NOTICE}')
                else:
                    lines.append(f'- **Post-seal Record stamp (work record reference):** {_md_code_span(str(fp.get("fingerprint") or ""))}')
                    if fp.get('spoken_summary'):
                        lines.append(f'- **Spoken verification summary:** {_md_inline(str(fp["spoken_summary"]))}')
            lines.append('')
    lines.append('')

    # 2.2 Ready-to-submit check & quotation reports
    lines.extend([
        '### 2.2 Ready-to-Submit Check & Quotation Report Details',
        '',
    ])
    pre_sub_entries = [e for e in entries if e.entry_type == 'pre_submission_check']
    quotation_entries = [
        e for e in entries
        if e.entry_type in ('quotation_verified', 'citation_verified', 'quotation_check_acknowledged', 'pre_submission_acknowledged')
    ]
    if not pre_sub_entries and not quotation_entries:
        lines.append('No ready-to-submit check or quotation verification records present.')
    else:
        for e in pre_sub_entries:
            if withhold_content or e.entry_id in redacted_entry_ids:
                lines.append(f'- Ready-to-submit check #{e.seq} ({_md_code_span(e.entry_id)}): {REDACTED_BUNDLE_NOTICE}')
                continue
            det = e.details
            draft_fn = _apply_entry_field_text(
                e.entry_id,
                'details.draft_filename',
                str(det.get('draft_filename') or ''),
                entry_redactions,
            )
            lines.append(
                f'- **Check #{e.seq}** ({_md_inline(e.timestamp)}): checked `{_md_inline(draft_fn)}` '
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
            snap_eid = str(p.get('snapshot_entry_id') or '')
            snap_redacted = withhold_content or (bool(snap_eid) and snap_eid in redacted_entry_ids)
            if snap_redacted:
                lines.append(
                    f'#### Pass {_md_code_span(str(p.get("pass_id") or ""))} — {REDACTED_BUNDLE_NOTICE}'
                )
                lines.append('')
                if withhold_content:
                    lines.append(f'- **Snapshot metadata:** {REDACTED_BUNDLE_NOTICE}')
                else:
                    lines.append(
                        f'- **Snapshot SHA-256:** {_md_code_span(str(p.get("content_sha256") or ""))} '
                        f'({REDACTED_BUNDLE_NOTICE})'
                    )
            else:
                snap_fn = _apply_entry_field_text(
                    snap_eid,
                    'details.filename',
                    str(p.get('filename') or 'draft'),
                    entry_redactions,
                )
                snap_id = _apply_entry_field_text(
                    snap_eid,
                    'details.snapshot_id',
                    str(p.get('snapshot_id') or ''),
                    entry_redactions,
                )
                snap_date = _apply_entry_field_text(
                    snap_eid,
                    'details.snapshot_date',
                    str(p.get('snapshot_date') or ''),
                    entry_redactions,
                )
                lines.append(
                    f'#### Pass {_md_code_span(str(p.get("pass_id") or ""))} — {_md_inline(snap_fn)} '
                    f'({_md_inline(snap_date)})'
                )
                lines.append('')
                lines.append(
                    f'- **Snapshot ID / SHA-256:** {_md_code_span(snap_id)} / '
                    f'{_md_code_span(str(p.get("content_sha256") or ""))}'
                )
                if p.get('provider') or p.get('model'):
                    meta_bits = []
                    if p.get('provider'):
                        meta_bits.append(f'provider={_md_inline(str(p["provider"]))}')
                    if p.get('model'):
                        meta_bits.append(f'model={_md_inline(str(p["model"]))}')
                    if p.get('level'):
                        meta_bits.append(f'level={_md_inline(str(p["level"]))}')
                    if p.get('instruction_version'):
                        meta_bits.append(f'instructions={_md_inline(str(p["instruction_version"]))}')
                    lines.append(f'- **In-app AI proofreading:** {", ".join(meta_bits)}')
            edits = p.get('edits') or []
            if edits:
                lines.append('- **Proposed mechanics edits & decisions:**')
                for ed in edits:
                    eid = str(ed.get('entry_id') or '')
                    if withhold_content or (eid and eid in redacted_entry_ids):
                        lines.append(f'  - Edit {_md_code_span(str(ed.get("edit_id") or ""))}: {REDACTED_BUNDLE_NOTICE}')
                        continue
                    cat_txt = _apply_entry_field_text(eid, 'details.category', str(ed.get('category') or ''), entry_redactions)
                    before_txt = _apply_entry_field_text(eid, 'details.before', str(ed.get('before') or ''), entry_redactions)
                    after_txt = _apply_entry_field_text(eid, 'details.after', str(ed.get('after') or ''), entry_redactions)
                    rev_dec = str(ed.get('review_decision') or '').strip()
                    dec_eid = str(ed.get('review_decision_entry_id') or '')
                    if rev_dec:
                        if withhold_content or (dec_eid and dec_eid in redacted_entry_ids):
                            rev_dec_rendered = REDACTED_BUNDLE_NOTICE
                        else:
                            rev_dec_rendered = _apply_entry_field_text(
                                dec_eid, 'details.decision', rev_dec, entry_redactions
                            )
                        rev_suffix = f' (review: {_md_inline(rev_dec_rendered)})'
                    else:
                        rev_suffix = ''
                    lines.append(
                        f'  - `{_md_inline(cat_txt)}` [{_md_inline(str(ed.get("classification") or "pending"))}]{rev_suffix}: '
                        f'"{_md_inline(before_txt)}" -> "{_md_inline(after_txt)}"'
                    )
            comments = p.get('comments') or []
            if comments:
                lines.append('- **Substantive comments (not auto-applied):**')
                for cm in comments:
                    cid = str(cm.get('entry_id') or '')
                    if withhold_content or (cid and cid in redacted_entry_ids):
                        lines.append(f'  - Comment {_md_code_span(str(cm.get("comment_id") or ""))}: {REDACTED_BUNDLE_NOTICE}')
                        continue
                    topic_txt = _apply_entry_field_text(cid, 'details.topic', str(cm.get('topic') or 'comment'), entry_redactions)
                    comment_txt = _apply_entry_field_text(cid, 'details.comment', str(cm.get('comment') or ''), entry_redactions)
                    lines.append(f'  - ({_md_inline(topic_txt)}) {_md_inline(comment_txt)}')
            lines.append('')
    lines.append('')

    # 2.4 Author Work notes (Confirmed & Pending)
    lines.extend([
        '### 2.4 Author Work Notes (Confirmed & Pending)',
        '',
    ])
    if not confirmed_notes and not pending_notes:
        lines.append('No author Work notes recorded.')
    elif withhold_content:
        lines.append(f'Work notes withheld: {REDACTED_BUNDLE_NOTICE}')
    else:
        for note in confirmed_notes:
            if _note_has_redacted_entry(note, redacted_entry_ids):
                lines.append(f'- Confirmed Work note ({_md_code_span(str(note.get("note_id") or ""))}): {REDACTED_BUNDLE_NOTICE}')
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
            lines.append(f'- **[Confirmed] {_md_inline(cat_text)}** ({_md_inline(date_text)}){src_suffix}: {_md_inline(body_text)}')
        for note in pending_notes:
            if _note_has_redacted_entry(note, redacted_entry_ids):
                lines.append(f'- Pending Work note ({_md_code_span(str(note.get("note_id") or ""))}): {REDACTED_BUNDLE_NOTICE}')
                continue
            cat_text = _segments_to_text(_note_category_segments(note, entry_redactions))
            date_text = _apply_note_field_redactions(
                note, 'note_date', str(note.get('note_date') or ''), entry_redactions
            )
            body_text = _apply_note_field_redactions(
                note, 'text', str(note.get('text') or ''), entry_redactions
            )
            lines.append(f'- **[Pending confirmation] {_md_inline(cat_text)}** ({_md_inline(date_text)}): {_md_inline(body_text)}')
    lines.append('')

    # 2.5 Evidence attachments (included + inline)
    lines.extend([
        '### 2.5 Evidence Attachments (Inline & Included Files)',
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

    # 2.6 Project assistant chats & linked conversations
    lines.extend([
        '### 2.6 Project Assistant Chats & Linked Agent Conversations (Complete Transcripts)',
        '',
    ])
    if assistant_chats_state['chats']:
        lines.extend([
            '#### Project Assistant Chats (Complete Record — All Branches)',
            '',
            'Every project assistant chat recorded live in this work record is included whole below, preserving all edited prompts, regenerated responses, outgoing-text check references, and stopped/failed/interrupted requests.',
            '',
        ])
        for idx, chat in enumerate(assistant_chats_state['chats'], start=1):
            _render_markdown_assistant_chat(
                lines,
                chat,
                index=idx,
                mode='all_branches',
                author_label=ctx.author_label.strip() or 'Author',
                heading_level=5,
                entry_redactions=entry_redactions,
                redacted_entry_ids=redacted_entry_ids,
                withhold_content=withhold_content,
                withhold_notice=REDACTED_BUNDLE_NOTICE,
            )
    else:
        lines.append('No recorded project assistant chats.')
        lines.append('')
    if not linked_conversations:
        lines.append('No currently linked agent conversations.')
    else:
        lines.extend([
            '#### Linked Agent Conversations (Complete Transcripts)',
            '',
        ])
        for idx, conv in enumerate(linked_conversations, start=1):
            fmt_label = conversation_format_label(conv.format)
            if withhold_content:
                lines.extend([
                    f'##### Conversation {idx} ({_md_inline(fmt_label)})',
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
                f'##### Conversation {idx}: {_md_inline(title_txt)} ({_md_inline(fmt_label)})',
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
                    lines.append(f'###### {_md_inline(heading)}')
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

    # 2.7 Complete chronological timeline
    lines.extend([
        '### 2.7 Complete Chronological Work-Record Timeline',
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
            rendered_summary = _segments_to_text(
                _entry_summary_segments(entry, entry_redactions, detail_redacted_ids)
            )
            lines.extend([
                f'#### Entry #{entry.seq}: {_md_inline(rendered_summary)}',
                '',
                f'- **Entry ID:** {_md_code_span(entry.entry_id)}',
                f'- **Type:** {_md_code_span(entry.entry_type)} ({_md_inline(entry.category)}, {_md_inline(entry.attestation)})',
                f'- **Actor:** {_md_inline(entry.actor.name)} ({_md_inline(entry.actor.kind)})',
                f'- **Timestamp:** {_md_inline(entry.timestamp)}',
            ])
            is_conv_entry = entry.entry_type in ('conversation_linked', 'conversation_unlinked')
            _append_md_entry_details(
                lines,
                entry,
                entry_redactions,
                is_conv_entry=is_conv_entry,
                escape_multiline=True,
                redacted_entry_ids=redacted_entry_ids,
            )
            lines.extend([
                f'- **Previous hash:** {_md_code_span(entry.prev_hash)}',
                f'- **Entry hash:** {_md_code_span(entry.content_hash)}',
                '',
            ])

    # 2.8 Verification & Manifest summary
    lines.extend([
        '### 2.8 Integrity, Redaction & Record Packet Verification Summary',
        '',
        f'- **How to check this Record packet:** Open [`{BUNDLE_HOW_TO_CHECK_FILENAME}`]({BUNDLE_HOW_TO_CHECK_FILENAME}) for plain-language instructions on using the no-install offline checker and verifying a work record reference.',
        f'- **Verification status:** {_md_inline(_verification_label(verification))}',
        f'- **Entry count:** {verification.entry_count}',
        f'- **Head sequence:** #{verification.head_seq}',
        f'- **Head hash:** {_md_code_span(verification.head_hash)}',
        f'- **Included non-manifest files:** {len(planned_file_digests)} (listed with SHA-256 in `manifest.json`)',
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
    assistant_chats_state: dict[str, Any],
    tallies: dict[str, Any],
    passes: Sequence[dict[str, Any]],
    latest_pre_sub: dict[str, Any] | None,
    latest_disclosure_entry: WorkRecordEntry | None = None,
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
        ('Packet format', _html_code(f'v{BUNDLE_FORMAT_VERSION}')),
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

    notes_summary_val = str(len(confirmed_notes))
    if not withhold_content and confirmed_notes:
        cat_summary = _compact_note_category_summary(confirmed_notes)
        if cat_summary:
            notes_summary_val = f'{len(confirmed_notes)} ({cat_summary}; full text in Appendix 2.4)'
    elif withhold_content and confirmed_notes:
        notes_summary_val = f'{len(confirmed_notes)} ({REDACTED_BUNDLE_NOTICE})'

    author_meta_pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('Author-attributed entries', str(len(author_entries))),
        ('Confirmed Work notes', notes_summary_val),
        (
            'Library reading & verifications',
            f'{read_units_count} marked read, {reading_opened_count} opened, '
            f'{selection_count} selection(s), {quotation_verifications_count} quotation/citation verification(s)',
        ),
        ('Process-evidence attachments', str(len(process_atts))),
        ('Draft snapshots & decisions', f'{snapshot_count} snapshot(s), {decision_count} editorial decision(s)'),
        ('Assistive technology (read-aloud)', f'{read_aloud_count} session(s) — never AI assistance'),
    ]

    if not confirmed_notes and not pending_notes:
        part2_notes_html = '<p class="muted">No author Work notes recorded.</p>'
    elif withhold_content:
        part2_notes_html = f'<div class="withheld-box">{_esc(REDACTED_BUNDLE_NOTICE)}</div>'
    else:
        rendered_notes: list[str] = []
        note_idx = 0
        for note in confirmed_notes:
            note_idx += 1
            if _note_has_redacted_entry(note, redacted_entry_ids):
                rendered_notes.append(
                    f'<li><div class="withheld-box">Work note ({_html_code(str(note.get("note_id") or "")).html}): '
                    f'{_esc(REDACTED_BUNDLE_NOTICE)}</div></li>'
                )
            else:
                rendered_notes.append(
                    _render_html_work_note(
                        note,
                        index=note_idx,
                        pending=False,
                        entry_redactions=entry_redactions,
                        withhold_content=False,
                    )
                )
        for note in pending_notes:
            note_idx += 1
            if _note_has_redacted_entry(note, redacted_entry_ids):
                rendered_notes.append(
                    f'<li><div class="withheld-box">Pending Work note ({_html_code(str(note.get("note_id") or "")).html}): '
                    f'{_esc(REDACTED_BUNDLE_NOTICE)}</div></li>'
                )
            else:
                rendered_notes.append(
                    _render_html_work_note(
                        note,
                        index=note_idx,
                        pending=True,
                        entry_redactions=entry_redactions,
                        withhold_content=False,
                    )
                )
        part2_notes_html = f'<ol class="entry-list">{"".join(rendered_notes)}</ol>'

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
    pre_sub_summary = 'No recorded ready-to-submit check.'
    if latest_pre_sub is not None:
        ps_eid = str(latest_pre_sub['entry_id'])
        if withhold_content or ps_eid in redacted_entry_ids:
            pre_sub_summary = REDACTED_BUNDLE_NOTICE
        else:
            ps_det = latest_pre_sub['details']
            draft_fn = _apply_entry_field_text(
                ps_eid,
                'details.draft_filename',
                str(ps_det.get('draft_filename') or 'draft'),
                entry_redactions,
            )
            ready_word = 'Ready (soft gate)' if ps_det.get('ready') else f'{ps_det.get("blocking_count", 0)} unacknowledged blocking item(s)'
            pre_sub_summary = (
                f'{draft_fn}: '
                f'{ps_det.get("quotation_count", 0)} quotation(s) checked, '
                f'{ps_det.get("quotation_open_discrepancies", 0)} open discrepancy/ies — {ready_word}'
            )

    in_app_tool_count = int(tallies.get('in_app_tool_action_count', 0))
    in_app_bd = tallies.get('in_app_tool_breakdown') or {}
    ai_tally_rows = [
        (
            'Agent CLI source lookups & actions',
            f'{tallies.get("agent_cli_action_count", 0)} total '
            f'(search: {breakdown.get("search", 0)}, read: {breakdown.get("read", 0)}, '
            f'selection: {breakdown.get("selection", 0)}, citation: {breakdown.get("citation", 0)}, '
            f'action: {breakdown.get("action", 0)})',
        ),
        ('Ready-to-submit quotation check', pre_sub_summary),
        (
            'Proofreading edits (proposed vs. adopted)',
            f'{proof_totals["passes"]} pass(es), {proof_totals["proposed_edits"]} proposed '
            f'(adopted: {proof_totals["adopted"]}, rejected: {proof_totals["rejected"]}, '
            f'rewritten: {proof_totals["rewritten"]}, ambiguous: {proof_totals["ambiguous"]}, '
            f'pending: {proof_totals["pending"]})',
        ),
        (
            'Project assistant chats',
            f'{assistant_chats_state["chat_count"]} chat(s)'
            + (
                f' ({assistant_chats_state["linked_chat_count"]} linked after the fact)'
                if assistant_chats_state.get('linked_chat_count')
                else ''
            )
            + f', {assistant_chats_state["total_turns"]} total turn(s) '
            f'({assistant_chats_state["branch_event_count"]} branch event(s), '
            f'{assistant_chats_state["interrupted_or_failed_count"]} stopped/failed/interrupted'
            + (
                f', {assistant_chats_state["policy_decline_count"]} policy decline(s)'
                if assistant_chats_state.get('policy_decline_count')
                else ''
            )
            + ')',
        ),
        *(
            [(
                'In-app assistant library tools',
                f'{in_app_tool_count} total '
                f'(search: {in_app_bd.get("search", 0)}, read: {in_app_bd.get("read", 0)}, '
                f'citation: {in_app_bd.get("citation", 0)}, '
                f'suggested selection: {in_app_bd.get("selection_suggested", 0)})',
            )]
            if in_app_tool_count > 0
            else []
        ),
        *(
            [('Policy refusals & activity-rule declines', str(tallies.get('agent_policy_refusal_count', 0)))]
            if tallies.get('agent_policy_refusal_count')
            else []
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
    summary_assistant_chats_html = ''
    if assistant_chats_state['chats']:
        chat_summary_lis = [
            _render_html_assistant_chat(
                chat,
                index=idx,
                mode='latest_path',
                author_label=author_label,
                heading_level=5,
                anchor_prefix='summary-assistant-chat',
                entry_redactions=entry_redactions,
                redacted_entry_ids=redacted_entry_ids,
                withhold_content=withhold_content,
                withhold_notice=REDACTED_BUNDLE_NOTICE,
            )
            for idx, chat in enumerate(assistant_chats_state['chats'], start=1)
        ]
        summary_assistant_chats_html = (
            '<div class="summary-assistant-chats">'
            '<h4>Project Assistant Chats (Latest Path Summary)</h4>'
            '<p class="scope-note">Showing the latest path of each recorded project assistant chat. '
            'All edited and regenerated branches appear in full in Appendix 2.6.</p>'
            f'<ol class="conversation-list">{"".join(chat_summary_lis)}</ol>'
            '</div>'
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
                fp_html = f'<div class="withheld-box">Post-seal Record stamp: {_esc(REDACTED_BUNDLE_NOTICE)}</div>'
            else:
                fp_html = (
                    '<div class="fingerprint-box">'
                    '<p><strong>Post-seal Record stamp (work record reference):</strong></p>'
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

    show_saved_disclosure_html = latest_disclosure_entry is not None and (
        latest_seal is None or int(latest_disclosure_entry.seq) > int(latest_seal['seal_seq'])
    )
    if show_saved_disclosure_html and latest_disclosure_entry is not None:
        saved_heading = (
            'Saved AI disclosure statement (unsealed)'
            if latest_seal is None
            else 'Newer saved AI disclosure statement (saved after latest Submission seal — not yet resealed)'
        )
        saved_note = (
            'Saved by the author in Finish and submit; not yet sealed into a Submission seal.'
            if latest_seal is None
            else 'Updated by the author after the latest Submission seal above and not yet resealed.'
        )
        if withhold_content or latest_disclosure_entry.entry_id in redacted_entry_ids:
            saved_disc_html = (
                '<div class="withheld-box">'
                f'<strong>{_esc(saved_heading)}</strong> '
                f'(entry #{latest_disclosure_entry.seq}, hash {_html_code(str(latest_disclosure_entry.content_hash)).html}): '
                f'{_esc(REDACTED_BUNDLE_NOTICE)}'
                '</div>'
            )
        else:
            saved_text = str(latest_disclosure_entry.details.get('disclosure_text') or '').strip()
            saved_pairs: list[tuple[str, str | _TrustedHtml]] = [
                (
                    'Recorded entry',
                    _html_trusted(
                        f'seq #{latest_disclosure_entry.seq} ({_html_code(latest_disclosure_entry.entry_id).html})'
                    ),
                ),
                ('Saved at (UTC)', _html_time(latest_disclosure_entry.timestamp)),
            ]
            saved_disc_html = (
                '<div class="saved-disclosure-section">'
                f'<h4>{_esc(saved_heading)}</h4>'
                f'<p class="scope-note">{_esc(saved_note)}</p>'
                f'{_html_dl(saved_pairs)}'
                '<blockquote class="disclosure-box">'
                '<p><strong>Saved AI disclosure wording (unsealed):</strong></p>'
                f'<p class="multiline">{_esc(saved_text)}</p>'
                '</blockquote>'
                '</div>'
            )
        disclosure_section_html = f'{disclosure_section_html}\n{saved_disc_html}'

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
                    spairs.append(('Post-seal Record stamp', REDACTED_BUNDLE_NOTICE))
                else:
                    spairs.append(('Post-seal Record stamp (work record reference)', _html_code(str(fp.get('fingerprint') or ''))))
                    if fp.get('spoken_summary'):
                        spairs.append(('Spoken verification summary', str(fp['spoken_summary'])))
            seal_cards.append(
                f'<li><article class="entry-card"><h4>Submission seal #{seal["seal_seq"]}</h4>{_html_dl(spairs)}</article></li>'
            )
        part2_seals_html = f'<ol class="entry-list">{"".join(seal_cards)}</ol>'

    # Part 2.2 Ready-to-submit checks & quotations
    pre_sub_entries = [e for e in entries if e.entry_type == 'pre_submission_check']
    quotation_entries = [
        e for e in entries
        if e.entry_type in ('quotation_verified', 'citation_verified', 'quotation_check_acknowledged', 'pre_submission_acknowledged')
    ]
    if not pre_sub_entries and not quotation_entries:
        part2_presub_html = '<p class="muted">No ready-to-submit check or quotation verification records present.</p>'
    else:
        ps_items: list[str] = []
        for e in pre_sub_entries:
            if withhold_content or e.entry_id in redacted_entry_ids:
                ps_items.append(
                    f'<li><div class="withheld-box">Ready-to-submit check #{e.seq} ({_html_code(e.entry_id).html}): {_esc(REDACTED_BUNDLE_NOTICE)}</div></li>'
                )
            else:
                det = e.details
                draft_fn = _apply_entry_field_text(
                    e.entry_id,
                    'details.draft_filename',
                    str(det.get('draft_filename') or 'draft'),
                    entry_redactions,
                )
                ps_items.append(
                    f'<li><article class="entry-card"><h4>Ready-to-submit check #{e.seq}</h4>'
                    + _html_dl([
                        ('Checked draft', draft_fn),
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
            snap_eid = str(p.get('snapshot_entry_id') or '')
            snap_redacted = withhold_content or (bool(snap_eid) and snap_eid in redacted_entry_ids)
            edits_html_list: list[str] = []
            for ed in p.get('edits') or []:
                eid = str(ed.get('entry_id') or '')
                if withhold_content or (eid and eid in redacted_entry_ids):
                    edits_html_list.append(
                        f'<li>{_html_code(str(ed.get("edit_id") or "")).html}: {_esc(REDACTED_BUNDLE_NOTICE)}</li>'
                    )
                else:
                    cat_txt = _apply_entry_field_text(eid, 'details.category', str(ed.get('category') or ''), entry_redactions)
                    before_txt = _apply_entry_field_text(eid, 'details.before', str(ed.get('before') or ''), entry_redactions)
                    after_txt = _apply_entry_field_text(eid, 'details.after', str(ed.get('after') or ''), entry_redactions)
                    rev_dec = str(ed.get('review_decision') or '').strip()
                    dec_eid = str(ed.get('review_decision_entry_id') or '')
                    if rev_dec:
                        if withhold_content or (dec_eid and dec_eid in redacted_entry_ids):
                            rev_dec_rendered = REDACTED_BUNDLE_NOTICE
                        else:
                            rev_dec_rendered = _apply_entry_field_text(
                                dec_eid, 'details.decision', rev_dec, entry_redactions
                            )
                        rev_html = f' (review: {_esc(rev_dec_rendered)})'
                    else:
                        rev_html = ''
                    edits_html_list.append(
                        f'<li><strong>{_esc(cat_txt)}</strong> '
                        f'[{_esc(str(ed.get("classification") or "pending"))}]{rev_html}: '
                        f'<del>{_esc(before_txt)}</del> → <ins>{_esc(after_txt)}</ins></li>'
                    )
            comments_html_list: list[str] = []
            for cm in p.get('comments') or []:
                cid = str(cm.get('entry_id') or '')
                if withhold_content or (cid and cid in redacted_entry_ids):
                    comments_html_list.append(
                        f'<li>{_html_code(str(cm.get("comment_id") or "")).html}: {_esc(REDACTED_BUNDLE_NOTICE)}</li>'
                    )
                else:
                    topic_txt = _apply_entry_field_text(cid, 'details.topic', str(cm.get('topic') or 'comment'), entry_redactions)
                    comment_txt = _apply_entry_field_text(cid, 'details.comment', str(cm.get('comment') or ''), entry_redactions)
                    comments_html_list.append(
                        f'<li><strong>{_esc(topic_txt)}:</strong> {_esc(comment_txt)}</li>'
                    )
            edits_block = f'<ul class="compact-list">{"".join(edits_html_list)}</ul>' if edits_html_list else '<p class="muted">No proposed mechanics edits.</p>'
            comments_block = f'<ul class="compact-list">{"".join(comments_html_list)}</ul>' if comments_html_list else ''
            if snap_redacted:
                snap_dl_pairs: list[tuple[str, str | _TrustedHtml]] = (
                    [('Snapshot metadata', REDACTED_BUNDLE_NOTICE)]
                    if withhold_content
                    else [
                        ('Snapshot SHA-256', _html_code(str(p.get('content_sha256') or ''))),
                        ('Snapshot metadata', REDACTED_BUNDLE_NOTICE),
                    ]
                )
                pass_cards.append(
                    f'<li><article class="entry-card"><h4>Pass {_html_code(str(p.get("pass_id") or "")).html} — {_esc(REDACTED_BUNDLE_NOTICE)}</h4>'
                    + _html_dl(snap_dl_pairs)
                    + edits_block
                    + comments_block
                    + '</article></li>'
                )
            else:
                snap_fn = _apply_entry_field_text(snap_eid, 'details.filename', str(p.get('filename') or 'draft'), entry_redactions)
                snap_id = _apply_entry_field_text(snap_eid, 'details.snapshot_id', str(p.get('snapshot_id') or ''), entry_redactions)
                snap_date = _apply_entry_field_text(snap_eid, 'details.snapshot_date', str(p.get('snapshot_date') or ''), entry_redactions)
                meta_pairs: list[tuple[str, str | _TrustedHtml]] = [
                    ('Snapshot ID', _html_code(snap_id)),
                    ('Snapshot SHA-256', _html_code(str(p.get('content_sha256') or ''))),
                    ('Snapshot date', snap_date),
                ]
                if p.get('provider') or p.get('model'):
                    model_summary = ' · '.join(
                        bit
                        for bit in (
                            str(p.get('provider') or '').strip(),
                            str(p.get('model') or '').strip(),
                            str(p.get('level') or '').strip(),
                            str(p.get('instruction_version') or '').strip(),
                        )
                        if bit
                    )
                    if model_summary:
                        meta_pairs.append(('In-app AI pass', model_summary))
                pass_cards.append(
                    f'<li><article class="entry-card"><h4>Pass {_html_code(str(p.get("pass_id") or "")).html} — {_esc(snap_fn)}</h4>'
                    + _html_dl(meta_pairs)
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

    # Part 2.6 Project assistant chats & linked conversations
    if assistant_chats_state['chats']:
        project_chat_lis = [
            _render_html_assistant_chat(
                chat,
                index=idx,
                mode='all_branches',
                author_label=author_label,
                heading_level=5,
                anchor_prefix='appendix-assistant-chat',
                entry_redactions=entry_redactions,
                redacted_entry_ids=redacted_entry_ids,
                withhold_content=withhold_content,
                withhold_notice=REDACTED_BUNDLE_NOTICE,
            )
            for idx, chat in enumerate(assistant_chats_state['chats'], start=1)
        ]
        part2_project_chats_html = (
            '<h4>Project Assistant Chats (Complete Record — All Branches)</h4>'
            '<p class="scope-note">Every project assistant chat recorded live in this work record appears in full below, '
            'preserving every edited prompt, regenerated response, outgoing-text check reference, and stopped/failed/interrupted request.</p>'
            f'<ol class="conversation-list">{"".join(project_chat_lis)}</ol>'
        )
    else:
        part2_project_chats_html = '<p class="muted">No recorded project assistant chats.</p>'

    if not linked_conversations:
        part2_convs_html = (
            f'{part2_project_chats_html}'
            '<p class="muted">No currently linked agent conversations.</p>'
        )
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
                delta=2,
            )
            for idx, conv in enumerate(linked_conversations, start=1)
        ]
        part2_convs_html = (
            f'{part2_project_chats_html}'
            '<h4>Linked Agent Conversations (Complete Transcripts)</h4>'
            f'<ol class="conversation-list">{"".join(conv_lis)}</ol>'
        )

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
                        redacted_entry_ids=redacted_entry_ids,
                    )
                )
        part2_timeline_html = f'<ol class="entry-list">{"".join(timeline_lis)}</ol>'

    # Part 2.7 Verification & Manifest summary
    verify_pairs: list[tuple[str, str | _TrustedHtml]] = [
        ('How to check', _html_trusted(f'<a href="{BUNDLE_HOW_TO_CHECK_FILENAME}">Open the plain-language How to check page ({_html_code(BUNDLE_HOW_TO_CHECK_FILENAME).html})</a>')),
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
<title>Record Packet: {_esc(title)}</title>
<style>
{_HTML_STYLES}
{_BUNDLE_EXTRA_CSS}
</style>
</head>
<body>
<a class="skip-link" href="#main-content">Skip to main content</a>
<header>
<h1>Record Packet: {_esc(title)}</h1>
{_html_dl(header_pairs)}
{alert_html}
{redaction_notice_html}
{policy_html}
</header>
<nav class="bundle-toc" aria-label="Record packet sections">
<ul>
<li><a href="#part-1-summary">1. Hybrid Process Summary</a></li>
<li><a href="#part-2-appendix">2. Full Evidence Appendix</a></li>
<li><a href="#appendix-notes">Work notes</a></li>
<li><a href="#appendix-attachments">Attachments</a></li>
<li><a href="#appendix-conversations">Linked conversations</a></li>
<li><a href="#appendix-timeline">Full timeline</a></li>
<li><a href="#appendix-verification">Verification &amp; manifest</a></li>
<li><a href="how-to-check.html">How to check</a></li>
</ul>
</nav>
<main id="main-content" tabindex="-1">
<section id="part-1-summary" aria-labelledby="part-1-heading">
<h2 id="part-1-heading">1. Hybrid Process Summary</h2>
<p class="scope-note">Author-attributed research, reading, notes, and editorial work appear first, followed by compact recorded AI tallies and the finalized AI disclosure statement.</p>
<section id="summary-author-work" aria-labelledby="summary-author-heading">
<h3 id="summary-author-heading">1.1 Author’s own work</h3>
<p class="scope-note">{_esc(_assistive_technology_bundle_note(ctx))}</p>
{_html_dl(author_meta_pairs)}
{process_att_html}
</section>
<section id="summary-ai-tallies" aria-labelledby="summary-ai-heading">
<h3 id="summary-ai-heading">1.2 Recorded AI Assistance Tallies</h3>
{ai_table_html}
{summary_assistant_chats_html}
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
<h3 id="appendix-presub-heading">2.2 Ready-to-Submit Check &amp; Quotation Report Details</h3>
{part2_presub_html}
</section>
<section id="appendix-proofreading" aria-labelledby="appendix-proofreading-heading">
<h3 id="appendix-proofreading-heading">2.3 Proofreading Passes, Proposed Edits &amp; Editorial Decisions</h3>
{part2_proof_html}
</section>
<section id="appendix-notes" aria-labelledby="appendix-notes-heading">
<h3 id="appendix-notes-heading">2.4 Author Work Notes (Confirmed &amp; Pending)</h3>
{part2_notes_html}
</section>
<section id="appendix-attachments" aria-labelledby="appendix-attachments-heading">
<h3 id="appendix-attachments-heading">2.5 Evidence Attachments (Inline &amp; Included Files)</h3>
{part2_atts_html}
</section>
<section id="appendix-conversations" aria-labelledby="appendix-conversations-heading">
<h3 id="appendix-conversations-heading">2.6 Project Assistant Chats &amp; Linked Agent Conversations (Complete Transcripts)</h3>
{part2_convs_html}
</section>
<section id="appendix-timeline" aria-labelledby="appendix-timeline-heading">
<h3 id="appendix-timeline-heading">2.7 Complete Chronological Work-Record Timeline</h3>
{part2_timeline_html}
</section>
<section id="appendix-verification" aria-labelledby="appendix-verification-heading">
<h3 id="appendix-verification-heading">2.8 Integrity, Redaction &amp; Record Packet Verification Summary</h3>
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


def _render_bundle_how_to_check_html(*, title: str, withhold_content: bool) -> str:
    """Render the self-contained, script-free plain-language 'How to check' page for a Record packet."""
    display_title = 'this Record packet' if withhold_content or not title.strip() else title.strip()
    page_heading = (
        'How to check this Record packet'
        if withhold_content or not title.strip()
        else f'How to check: {display_title}'
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>How to Check — {_esc(display_title)}</title>
<style>
{_HTML_STYLES}
{_BUNDLE_EXTRA_CSS}
</style>
</head>
<body>
<a class="skip-link" href="#main-content">Skip to main content</a>
<header>
<h1>{_esc(page_heading)}</h1>
<p class="scope-note">Plain-language guide for readers and instructors checking a Reading Room Record packet offline.</p>
<p><a href="{BUNDLE_HTML_FILENAME}">Open the readable report ({BUNDLE_HTML_FILENAME})</a></p>
</header>
<main id="main-content" tabindex="-1">
<section aria-labelledby="what-is-here-heading">
<h2 id="what-is-here-heading">1. What is in this Record packet</h2>
<ul class="compact-list">
<li><strong><a href="{BUNDLE_HTML_FILENAME}">{BUNDLE_HTML_FILENAME}</a></strong> (and <code>{BUNDLE_MARKDOWN_FILENAME}</code>): the readable report. Part 1 is a one-page summary showing the author’s own work first, followed by recorded AI assistance tallies and the final AI disclosure statement. Part 2 is the full appendix of chats, proofreading decisions, work notes, attachments, and timeline entries.</li>
<li><strong><code>submitted/</code></strong>: an exact copy of the <code>.docx</code> or <code>.pdf</code> file sealed for submission, when a file was attached and not redacted.</li>
<li><strong><code>attachments/</code></strong>: any unredacted process evidence or external chat files attached to the project record.</li>
<li><strong><code>{BUNDLE_MANIFEST_FILENAME}</code></strong>: the structured data file used by the offline checker.</li>
</ul>
</section>

<section aria-labelledby="how-to-verify-heading">
<h2 id="how-to-verify-heading">2. How to check this packet without installing anything</h2>
<p>You do not need to install the Reading Room or Python to verify this Record packet. Use the standalone offline checker page (<code>work-record-verifier.html</code>), which runs locally in Safari, Chrome, or Firefox and sends nothing over the internet. The checker is kept outside this folder so this Record packet itself contains zero scripts.</p>
<ol class="compact-list">
<li>Unzip the Record packet <code>.zip</code> archive so you have an ordinary folder on your computer.</li>
<li>Open <code>work-record-verifier.html</code> in your web browser.</li>
<li>Choose the unzipped Record packet folder (or drop the folder onto the page).</li>
<li>If the paper or an email includes a <strong>work record reference</strong> (a Record stamp), paste the code starting with <code>RRFP1</code> into the optional box.</li>
<li>Choose <strong>Verify Record packet</strong> to view the plain-language results.</li>
</ol>
</section>

<section aria-labelledby="reference-heading">
<h2 id="reference-heading">3. What the work record reference means</h2>
<div class="summary-banner">
<p><strong>Instructors need do nothing with a work record reference</strong> unless a question about process or timing ever comes up.</p>
</div>
<p>A student’s paper disclosure or self-sent email may end with a single line that looks like this:</p>
<p><code>Work record reference: RRFP1 rec=... seq=... sha256=... utc=...</code></p>
<p>That line is a <strong>Record stamp</strong> taken from the project work record <em>before</em> the final file was exported and sealed. It reveals no private notes, chats, or book text inside the paper itself. Because the submitted paper (or sent email) carries an independent date and time from the system that received it, pasting the <code>RRFP1 ...</code> part into the offline checker confirms that the recorded entries up through that sequence existed in that exact state by then and were never rewritten afterwards.</p>
<p>If the author also sealed the exported file afterwards, the checker verifies that the submitted file copy in <code>submitted/</code> matches the Submission seal recorded in this packet. Any intentionally hidden material appears as a clearly marked gap labeled “{_esc(REDACTED_BUNDLE_NOTICE)}”.</p>
</section>

<section aria-labelledby="limits-heading">
<h2 id="limits-heading">4. What this Record packet cannot prove</h2>
<div class="summary-banner">
<p>{_esc(FIXED_BUNDLE_LIMITATIONS_STATEMENT)}</p>
</div>
</section>
</main>
<footer>
<p>Self-contained, script-free guide included with this Reading Room Record packet.</p>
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
    submission_statuses: Mapping[str, tuple[bool, str]] | None = None,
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
            submission_statuses=submission_statuses,
            redacted_entry_ids=redacted_entry_ids,
            withhold_content=withhold_content,
        )
        seal_views.append(seal_view)
        if bundled_sub is not None:
            bpath, sbytes, srole, smtype = bundled_sub
            file_entries_raw[bpath] = (sbytes, srole, smtype)

    notes_state = derive_work_notes(entries)
    assistant_chats_state = derive_assistant_chats(entries)
    tallies = compute_ai_activity_tallies(entries)
    tallies['manual_tools'] = _visible_manual_tools(
        entries,
        redacted_entry_ids=redacted_entry_ids,
        entry_redactions=entry_redactions,
        withhold_content=withhold_content,
    )
    passes = derive_proofreading_passes(entries)
    latest_pre_sub = _extract_latest_pre_submission(entries)
    latest_disclosure_entry: WorkRecordEntry | None = None
    for entry in entries:
        if (
            entry.entry_type == 'ai_disclosure_finalized'
            and isinstance(entry.details, dict)
            and isinstance(entry.details.get('disclosure_text'), str)
            and entry.details['disclosure_text'].strip()
        ):
            latest_disclosure_entry = entry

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
        detail_redacted_ids=frozenset(detail_redacted_ids),
        notes_state=notes_state,
        assistant_chats_state=assistant_chats_state,
        tallies=tallies,
        passes=passes,
        latest_pre_sub=latest_pre_sub,
        latest_disclosure_entry=latest_disclosure_entry,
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
        assistant_chats_state=assistant_chats_state,
        tallies=tallies,
        passes=passes,
        latest_pre_sub=latest_pre_sub,
        latest_disclosure_entry=latest_disclosure_entry,
        seal_views=seal_views,
        attachment_views=attachment_views,
        linked_attachments=attachments,
        linked_conversations=conversations,
        known_conv_ids=known_conv_ids,
        planned_file_digests=binary_digests,
    )
    html_err = _validate_bundle_html(html_text)
    if html_err is not None:
        raise ValueError(f'Refused to emit unsafe bundle HTML: {html_err}')

    how_to_check_html = _render_bundle_how_to_check_html(
        title=ctx.project_title,
        withhold_content=withhold_content,
    )
    how_to_check_err = _validate_bundle_html(how_to_check_html)
    if how_to_check_err is not None:
        raise ValueError(f'Refused to emit unsafe bundle how-to-check HTML: {how_to_check_err}')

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
    file_entries_raw[BUNDLE_HOW_TO_CHECK_FILENAME] = (
        how_to_check_html.encode('utf-8'),
        'how_to_check',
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
    _assert_manifest_numbers(manifest)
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
        'how_to_check_html': how_to_check_html,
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


def _issue_cause(code: str) -> str:
    return _ISSUE_CAUSE_MAP.get(code, 'altered')


def _attach_issue_causes(issues: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in issues:
        copy = dict(item)
        copy.setdefault('cause', _issue_cause(str(copy.get('code') or '')))
        out.append(copy)
    return out


def _display_cause(cause: str) -> str:
    return 'not in this Record packet' if cause == 'not in this bundle' else cause


def build_bundle_failure_result(
    code: str,
    cause: str,
    message: str,
    *,
    not_checked_items: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a structured 7-section FAIL verification result for missing or unreadable bundles."""
    issues = [{'code': code, 'cause': cause, 'message': message}]
    cause_label = _display_cause(cause)
    not_checked = (
        [dict(item) for item in not_checked_items]
        if not_checked_items is not None
        else [
            {
                'kind': 'unreadable_bundle' if cause != 'missing' else 'missing_file',
                'cause': cause,
                'reason': message,
            }
        ]
    )
    report = {
        'overall': {
            'verdict': 'FAIL',
            'headline': f'FAIL — Verification failed ({cause_label}): {message}',
            'causes': [cause],
            'has_redactions': False,
            'files_checked': False,
        },
        'chain': {
            'valid': False,
            'entry_count': 0,
            'verified_unredacted_count': 0,
            'redacted_entry_count': 0,
            'head_seq': 0,
            'head_hash': GENESIS_HASH,
            'summary': f'FAIL ({cause_label}) — {message}',
            'issues': list(issues),
        },
        'seals': [],
        'attachments': [],
        'fingerprint': {
            'provided': False,
            'valid': None,
            'append_only': None,
            'entries_added_since': None,
            'crossed_redacted_gaps': None,
            'crossed_redacted_count': None,
            'cause': None,
            'summary': 'No Record stamp was provided.',
        },
        'not_checked': not_checked,
        'cannot_prove': FIXED_BUNDLE_LIMITATIONS_STATEMENT,
    }
    return {
        'valid': False,
        'status': 'invalid',
        'bundle_integrity_valid': False,
        'source_record_valid': False,
        'record_id': '',
        'entry_count': 0,
        'verified_file_count': 0,
        'redacted_gaps': [],
        'fingerprint_verification': None,
        'issues': issues,
        'limitations_statement': FIXED_BUNDLE_LIMITATIONS_STATEMENT,
        'report': report,
    }


def _build_missing_manifest_result(message: str) -> dict[str, Any]:
    return build_bundle_failure_result(
        'missing_manifest',
        'missing',
        message,
        not_checked_items=[
            {
                'kind': 'missing_file',
                'path': BUNDLE_MANIFEST_FILENAME,
                'cause': 'missing',
                'reason': message,
            }
        ],
    )


def format_bundle_verification_text(result: Mapping[str, Any]) -> str:
    """Format a bundle verification result in the exact 7-section plain-language order."""
    report = result.get('report') if isinstance(result.get('report'), Mapping) else None
    if report is None:
        verdict = 'PASS' if result.get('valid') else 'FAIL'
        lines = [
            f'1. Overall result: {verdict}',
            '2. Record integrity: ' + ('Verified intact' if result.get('valid') else 'Verification failed'),
            '3. Seal and submitted file: Not available',
            '4. Each attachment: Not available',
            '5. Optional pasted Record stamp: Not checked',
            '6. What could not be checked: None',
            f'7. What this Record packet cannot prove: {FIXED_BUNDLE_LIMITATIONS_STATEMENT}',
        ]
        return '\n'.join(lines)

    overall = report.get('overall') or {}
    chain = report.get('chain') or {}
    seals = report.get('seals') or []
    attachments = report.get('attachments') or []
    fp = report.get('fingerprint') or {}
    not_checked = report.get('not_checked') or []
    cannot_prove = str(report.get('cannot_prove') or FIXED_BUNDLE_LIMITATIONS_STATEMENT)

    lines: list[str] = [
        '1. Overall result',
        f'   {overall.get("headline", "Unknown")}',
    ]
    raw_issues = result.get('issues')
    if isinstance(raw_issues, Sequence) and not isinstance(raw_issues, (str, bytes)) and raw_issues:
        lines.append('   Reported issues:')
        for iss in raw_issues:
            if isinstance(iss, Mapping):
                cause = _display_cause(str(iss.get('cause') or 'altered'))
                msg = str(iss.get('message') or '')
                lines.append(f'   - [{cause}] {msg}')
    lines.extend([
        '2. Record integrity',
        f'   {chain.get("summary", "")}',
        '3. Seal and submitted file',
    ])
    if not seals:
        lines.append('   No Submission seal is recorded in this Record packet.')
    else:
        for seal in seals:
            lines.append(f'   - {seal.get("summary", "")}')
    lines.append('4. Each attachment')
    if not attachments:
        lines.append('   No linked Evidence attachments are listed in this Record packet.')
    else:
        for att in attachments:
            lines.append(f'   - {att.get("summary", "")}')
    lines.extend([
        '5. Optional pasted Record stamp',
        f'   {fp.get("summary", "")}',
        '6. What could not be checked',
    ])
    if not not_checked:
        lines.append('   Nothing was withheld or missing inside this Record packet.')
    else:
        for item in not_checked:
            lines.append(f'   - {item.get("reason", "")}')
    lines.extend([
        '7. What this Record packet cannot prove',
        f'   {cannot_prove}',
    ])
    return '\n'.join(lines)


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
        _assert_manifest_numbers(manifest)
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
    ver_at_export = manifest.get('verification_at_export')
    source_tampered = content_withheld or (
        isinstance(ver_at_export, dict) and ver_at_export.get('valid') is False
    )
    entries_list = chain.get('entries')
    if not isinstance(entries_list, list):
        issues.append({'code': 'invalid_chain_entries', 'message': 'Manifest chain.entries must be a list.'})
        entries_list = []

    expected_prev = str(chain.get('genesis_hash') or GENESIS_HASH)
    if expected_prev != GENESIS_HASH:
        issues.append({'code': 'invalid_genesis_hash', 'message': 'Manifest chain genesis_hash mismatch.'})

    verified_by_seq: dict[int, str] = {}
    parsed_unredacted: list[WorkRecordEntry] = []
    verified_unredacted_count = 0
    seen_entry_ids: set[str] = set()
    redacted_chain_items: list[tuple[int, str, list[Any]]] = []
    redacted_chain_entry_ids: set[str] = set()
    redacted_seq_by_entry_id: dict[str, int] = {}
    max_redacted_seq = 0
    unredacted_seals: list[WorkRecordEntry] = []
    latest_attach_in_chain: dict[str, WorkRecordEntry] = {}
    unlinked_in_chain: set[str] = set()
    last_timestamp = ''
    last_entry_was_redacted = False
    for idx, item in enumerate(entries_list, start=1):
        if not isinstance(item, dict):
            issues.append({'code': 'invalid_entry_item', 'message': f'Chain item #{idx} must be an object.'})
            continue
        entry_verified = True
        raw_item_eid = item.get('entry_id') if isinstance(item.get('entry_id'), str) and item.get('entry_id') else ''
        seq = item.get('seq')
        if not is_strict_int(seq) or seq != idx:
            iss_seq: dict[str, Any] = {'code': 'sequence_gap', 'message': f'Expected sequence #{idx}, got {seq!r}.', 'seq': idx}
            if raw_item_eid:
                iss_seq['entry_id'] = raw_item_eid
            issues.append(iss_seq)
            entry_verified = False
        try:
            prev_hash = validate_hex64(item.get('prev_hash'), 'Entry prev_hash')
            content_hash = validate_hex64(item.get('content_hash'), 'Entry content_hash')
        except ValueError as exc:
            iss_h: dict[str, Any] = {'code': 'invalid_hash', 'message': f'Entry #{idx}: {exc}', 'seq': idx}
            if raw_item_eid:
                iss_h['entry_id'] = raw_item_eid
            issues.append(iss_h)
            continue

        if prev_hash != expected_prev:
            iss_link: dict[str, Any] = {
                'code': 'chain_link_broken',
                'message': f'Entry #{idx} prev_hash does not match preceding content_hash.',
                'seq': idx,
            }
            if raw_item_eid:
                iss_link['entry_id'] = raw_item_eid
            issues.append(iss_link)
            entry_verified = False

        is_redacted = item.get('redacted')
        if is_redacted is True:
            raw_red_eid = item.get('entry_id')
            red_eid = raw_red_eid if isinstance(raw_red_eid, str) and raw_red_eid.strip() else ''
            if item.get('entry') is not None:
                iss_leak: dict[str, Any] = {
                    'code': 'redacted_content_leaked',
                    'message': f'Redacted entry #{idx} must not contain raw entry content.',
                    'seq': idx,
                }
                if red_eid:
                    iss_leak['entry_id'] = red_eid
                issues.append(iss_leak)
            if item.get('redaction_notice') != REDACTED_BUNDLE_NOTICE:
                iss_notice: dict[str, Any] = {
                    'code': 'missing_redaction_notice',
                    'message': f'Redacted entry #{idx} is missing the required redaction notice label.',
                    'seq': idx,
                }
                if red_eid:
                    iss_notice['entry_id'] = red_eid
                issues.append(iss_notice)
            if not red_eid:
                issues.append({
                    'code': 'invalid_entry_id',
                    'message': f'Redacted entry #{idx} is missing a valid entry_id.',
                    'seq': idx,
                })
            elif red_eid in seen_entry_ids:
                issues.append({
                    'code': 'duplicate_entry_id',
                    'message': f'Redacted entry #{idx} repeats duplicate entry_id {red_eid!r}.',
                    'seq': idx,
                    'entry_id': red_eid,
                })
            else:
                seen_entry_ids.add(red_eid)
            claimed_rids = list(item.get('redaction_ids') or [])
            redacted_chain_items.append((idx, red_eid, claimed_rids))
            if red_eid:
                redacted_chain_entry_ids.add(red_eid)
                redacted_seq_by_entry_id[red_eid] = idx
            max_redacted_seq = max(max_redacted_seq, idx)
            redacted_gaps.append({
                'kind': 'entry',
                'seq': idx,
                'entry_id': red_eid,
                'prev_hash': prev_hash,
                'content_hash': content_hash,
                'notice': REDACTED_BUNDLE_NOTICE,
                'redaction_ids': claimed_rids,
            })
            verified_by_seq[idx] = content_hash
            expected_prev = content_hash
            last_entry_was_redacted = True
            continue

        if is_redacted is not False:
            iss_flag: dict[str, Any] = {'code': 'invalid_redacted_flag', 'message': f'Entry #{idx} has invalid redacted flag.', 'seq': idx}
            if raw_item_eid:
                iss_flag['entry_id'] = raw_item_eid
            issues.append(iss_flag)
            expected_prev = content_hash
            last_entry_was_redacted = False
            continue

        raw_entry = item.get('entry')
        try:
            parsed_entry = WorkRecordEntry.from_dict(raw_entry)
        except ValueError as exc:
            iss_pay: dict[str, Any] = {'code': 'invalid_entry_payload', 'message': f'Entry #{idx}: {exc}', 'seq': idx}
            if raw_item_eid:
                iss_pay['entry_id'] = raw_item_eid
            issues.append(iss_pay)
            expected_prev = content_hash
            last_entry_was_redacted = False
            continue

        if item.get('entry_id') != parsed_entry.entry_id:
            issues.append({
                'code': 'entry_metadata_mismatch',
                'message': f'Entry #{idx} wrapper entry_id disagrees with entry payload.',
                'seq': idx,
                'entry_id': parsed_entry.entry_id,
            })
            entry_verified = False
        if parsed_entry.entry_id in seen_entry_ids:
            issues.append({
                'code': 'duplicate_entry_id',
                'message': f'Entry #{idx} repeats duplicate entry_id {parsed_entry.entry_id!r}.',
                'seq': idx,
                'entry_id': parsed_entry.entry_id,
            })
            entry_verified = False
        else:
            seen_entry_ids.add(parsed_entry.entry_id)

        if parsed_entry.record_id != record_id:
            issues.append({'code': 'record_id_mismatch', 'message': f'Entry #{idx} belongs to another record.', 'seq': idx, 'entry_id': parsed_entry.entry_id})
            entry_verified = False
        if parsed_entry.seq != idx or parsed_entry.prev_hash != prev_hash or parsed_entry.content_hash != content_hash:
            issues.append({'code': 'entry_metadata_mismatch', 'message': f'Entry #{idx} header mismatch.', 'seq': idx, 'entry_id': parsed_entry.entry_id})
            entry_verified = False
        recomputed = compute_content_hash({k: v for k, v in raw_entry.items() if k != 'content_hash'})
        if recomputed != content_hash:
            issues.append({
                'code': 'entry_hash_mismatch',
                'message': f'Entry #{idx} failed integrity verification (altered).',
                'seq': idx,
                'entry_id': parsed_entry.entry_id,
            })
            entry_verified = False
        if entry_verified:
            verified_unredacted_count += 1
        parsed_unredacted.append(parsed_entry)
        if parsed_entry.entry_type == 'submission_seal':
            unredacted_seals.append(parsed_entry)
        elif parsed_entry.entry_type == 'evidence_attached':
            att_id = parsed_entry.details.get('attachment_id') if isinstance(parsed_entry.details, dict) else None
            if isinstance(att_id, str) and att_id:
                latest_attach_in_chain[att_id] = parsed_entry
                unlinked_in_chain.discard(att_id)
        elif parsed_entry.entry_type == 'evidence_unlinked':
            att_id = parsed_entry.details.get('attachment_id') if isinstance(parsed_entry.details, dict) else None
            if isinstance(att_id, str) and att_id:
                unlinked_in_chain.add(att_id)
        last_timestamp = parsed_entry.timestamp
        last_entry_was_redacted = False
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
                if not is_strict_int(head_obj.get('schema_version')) or head_obj.get('schema_version') != SCHEMA_VERSION:
                    issues.append({'code': 'invalid_head', 'message': 'Manifest chain head has unsupported schema_version.'})
                validate_timestamp(head_obj.get('updated_at'), 'Manifest head updated_at')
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
                if last_timestamp and not last_entry_was_redacted and head_obj.get('updated_at') != last_timestamp:
                    issues.append({'code': 'head_timestamp_mismatch', 'message': 'Manifest chain head updated_at mismatch.'})
            except Exception as exc:
                issues.append({'code': 'invalid_head', 'message': f'Invalid manifest head: {exc}'})

    # Files table check
    files_list = manifest.get('files')
    if not isinstance(files_list, list):
        issues.append({'code': 'invalid_files_list', 'message': 'Manifest files must be a list.'})
        files_list = []

    files_by_path: dict[str, dict[str, Any]] = {}
    file_statuses: dict[str, str] = {}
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
                file_statuses[rel] = 'missing'
                issues.append({'code': 'missing_bundled_file', 'message': f'Included file missing: {rel!r}.'})
                continue
            if len(raw_bytes) != bsize:
                file_statuses[rel] = 'altered'
                issues.append({'code': 'bundled_file_size_mismatch', 'message': f'Size mismatch for {rel!r}.'})
                continue
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            if actual_sha != expected_sha:
                file_statuses[rel] = 'altered'
                issues.append({'code': 'bundled_file_hash_mismatch', 'message': f'Integrity mismatch for {rel!r} (altered).'})
                continue
            if rel in (BUNDLE_HTML_FILENAME, BUNDLE_HOW_TO_CHECK_FILENAME):
                html_str = raw_bytes.decode('utf-8', errors='replace')
                html_err = _validate_bundle_html(html_str)
                if html_err is not None:
                    file_statuses[rel] = 'altered'
                    issues.append({'code': 'unsafe_bundle_html', 'message': html_err})
                    continue
            file_statuses[rel] = 'verified'
            verified_file_count += 1
        else:
            file_statuses[rel] = 'unchecked'

    if BUNDLE_HTML_FILENAME not in files_by_path:
        issues.append({'code': 'missing_bundle_html', 'message': f'Bundle manifest is missing required {BUNDLE_HTML_FILENAME!r}.'})
    if BUNDLE_MARKDOWN_FILENAME not in files_by_path:
        issues.append({'code': 'missing_bundle_markdown', 'message': f'Bundle manifest is missing required {BUNDLE_MARKDOWN_FILENAME!r}.'})

    if present_paths is not None:
        expected_set = set(files_by_path) | {BUNDLE_MANIFEST_FILENAME}
        actual_set = set(present_paths)
        stray = sorted(actual_set - expected_set)
        if stray:
            issues.append({'code': 'unexpected_bundle_files', 'message': f'Unexpected unindexed files in bundle: {", ".join(stray)}'})

    # Derive active in-scope redactions from verified chain entries when content was not withheld
    atts_list_raw = manifest.get('attachments')
    atts_list = atts_list_raw if isinstance(atts_list_raw, list) else []
    if atts_list_raw is not None and not isinstance(atts_list_raw, list):
        issues.append({'code': 'invalid_attachments_list', 'message': 'Manifest attachments must be a list.'})
    manifest_att_ids = {
        str(att.get('attachment_id'))
        for att in atts_list
        if isinstance(att, dict) and isinstance(att.get('attachment_id'), str) and att.get('attachment_id')
    }
    derived_active_redactions: list[ActiveRedaction] = []
    justified_entry_ids: dict[str, list[str]] = {}
    justified_att_ids: dict[str, list[str]] = {}
    if not content_withheld:
        for chat_iss in validate_assistant_chat_chain_references(
            parsed_unredacted,
            redacted_seqs=[seq_idx for seq_idx, _eid, _rids in redacted_chain_items],
        ):
            issues.append(chat_iss)
        try:
            _, derived_active_redactions = redactions_for_export(
                parsed_unredacted,
                export_scope=str(manifest.get('export_scope') or GLOBAL_EXPORT_SCOPE),
                linked_conversation_ids=set(),
                linked_attachment_ids=manifest_att_ids,
            )
            justified_entry_ids = _build_redacted_entry_set(derived_active_redactions)
            justified_att_ids = _build_redacted_attachment_set(derived_active_redactions)
        except ValueError as exc:
            issues.append({'code': 'invalid_export_scope', 'message': f'Invalid manifest export_scope: {exc}'})
        for seq_idx, red_eid, claimed_rids in redacted_chain_items:
            expected_rids = justified_entry_ids.get(red_eid)
            if not red_eid or not expected_rids:
                issues.append({
                    'code': 'unjustified_redaction_gap',
                    'message': f'Redacted chain entry #{seq_idx} ({red_eid!r}) has no active in-scope redaction in the verified chain.',
                    'seq': seq_idx,
                })
            elif not all(isinstance(r, str) for r in claimed_rids) or set(claimed_rids) != set(expected_rids):
                issues.append({
                    'code': 'redaction_ids_mismatch',
                    'message': f'Redacted chain entry #{seq_idx} redaction_ids do not match active chain redactions.',
                    'seq': seq_idx,
                })
        for parsed_entry in parsed_unredacted:
            if parsed_entry.entry_id in justified_entry_ids:
                issues.append({
                    'code': 'unapplied_entry_redaction',
                    'message': f'Chain entry #{parsed_entry.seq} ({parsed_entry.entry_id!r}) has an active redaction but is not redacted.',
                    'seq': parsed_entry.seq,
                })

    # Attachments & redaction gaps checked against verified chain entries
    manifest_atts_by_id: dict[str, dict[str, Any]] = {}
    for att in atts_list:
        if not isinstance(att, dict):
            issues.append({'code': 'invalid_attachment_entry', 'message': 'Manifest attachment record must be an object.'})
            continue
        aid = att.get('attachment_id')
        if not isinstance(aid, str) or not aid:
            issues.append({'code': 'invalid_attachment_entry', 'message': 'Manifest attachment missing attachment_id.'})
            continue
        if aid in manifest_atts_by_id:
            issues.append({'code': 'duplicate_attachment_metadata', 'message': f'Duplicate attachment record for {aid!r}.'})
            continue
        manifest_atts_by_id[aid] = att
        chain_att = latest_attach_in_chain.get(aid)
        if att.get('redacted') is True:
            if att.get('bundle_path') is not None or att.get('redaction_notice') != REDACTED_BUNDLE_NOTICE:
                issues.append({'code': 'invalid_redacted_attachment', 'message': f'Redacted attachment {aid!r} invalid.'})
            else:
                if not content_withheld:
                    att_claimed = att.get('redaction_ids')
                    valid_att_rids = set(justified_att_ids.get(aid, []))
                    if chain_att is not None and chain_att.entry_id in justified_entry_ids:
                        valid_att_rids.update(justified_entry_ids[chain_att.entry_id])
                    if not isinstance(att_claimed, list) or not att_claimed or not all(isinstance(r, str) for r in att_claimed):
                        issues.append({'code': 'unjustified_redaction_gap', 'message': f'Redacted attachment {aid!r} lacks active redaction_ids.'})
                    else:
                        active_by_rid = {r.redaction_id: r for r in derived_active_redactions}
                        justified_via_chain = all(
                            rid in active_by_rid
                            and (
                                (active_by_rid[rid].target_kind == 'attachment' and active_by_rid[rid].attachment_id == aid)
                                or (active_by_rid[rid].target_kind == 'entry' and active_by_rid[rid].entry_id in redacted_chain_entry_ids)
                            )
                            for rid in att_claimed
                        )
                        if not justified_via_chain:
                            issues.append({'code': 'unjustified_redaction_gap', 'message': f'Redacted attachment {aid!r} has no active in-scope redaction.'})
                    if chain_att is not None and aid not in unlinked_in_chain:
                        cdet = chain_att.details
                        if att.get('content_sha256') != cdet.get('content_sha256') or att.get('byte_size') != cdet.get('byte_size'):
                            issues.append({'code': 'attachment_chain_mismatch', 'message': f'Redacted attachment {aid!r} digest/size mismatch vs chain.'})
                redacted_gaps.append({
                    'kind': 'attachment',
                    'attachment_id': aid,
                    'content_sha256': str(att.get('content_sha256') or ''),
                    'notice': REDACTED_BUNDLE_NOTICE,
                    'redaction_ids': list(att.get('redaction_ids') or []),
                })
            continue
        if att.get('redacted') is not False:
            issues.append({'code': 'invalid_attachment_entry', 'message': f'Attachment {aid!r} must specify boolean redacted.'})
            continue
        if not content_withheld:
            if aid in justified_att_ids or (chain_att is not None and chain_att.entry_id in justified_entry_ids):
                issues.append({'code': 'unapplied_attachment_redaction', 'message': f'Attachment {aid!r} has an active redaction but is not redacted.'})
            if chain_att is None or aid in unlinked_in_chain:
                issues.append({'code': 'unexpected_attachment_metadata', 'message': f'Attachment {aid!r} does not match a linked entry in the verified chain.'})
            else:
                cdet = chain_att.details
                if (
                    att.get('content_sha256') != cdet.get('content_sha256')
                    or att.get('byte_size') != cdet.get('byte_size')
                    or att.get('attached_seq') != chain_att.seq
                    or att.get('kind') != cdet.get('kind')
                    or att.get('raw_filename') != cdet.get('raw_filename')
                    or str(att.get('source_label') or '') != str(cdet.get('source_label') or '')
                    or str(att.get('event_date') or '') != str(cdet.get('event_date') or '')
                    or att.get('extension') != cdet.get('extension')
                    or str(att.get('archived_at') or '') != str(cdet.get('archived_at') or '')
                ):
                    issues.append({'code': 'attachment_chain_mismatch', 'message': f'Attachment {aid!r} metadata disagrees with verified chain entry #{chain_att.seq}.'})
        bpath = att.get('bundle_path')
        if not isinstance(bpath, str) or not bpath:
            issues.append({'code': 'missing_attachment_in_files', 'message': f'Attachment {aid!r} has no bundled file path.'})
        elif not bpath.startswith(f'{ATTACHMENTS_BUNDLE_DIR}/{aid}/'):
            issues.append({'code': 'attachment_manifest_mismatch', 'message': f'Attachment {aid!r} bundle_path {bpath!r} must reside under {ATTACHMENTS_BUNDLE_DIR}/{aid}/.'})
        else:
            fmeta = files_by_path.get(bpath)
            if fmeta is None:
                issues.append({'code': 'missing_attachment_in_files', 'message': f'Attachment path {bpath!r} missing from files table.'})
            elif fmeta.get('sha256') != att.get('content_sha256') or fmeta.get('byte_size') != att.get('byte_size'):
                issues.append({'code': 'attachment_manifest_mismatch', 'message': f'Attachment metadata mismatch for {bpath!r}.'})

    if not content_withheld:
        for aid, chain_att in latest_attach_in_chain.items():
            if aid not in unlinked_in_chain and chain_att.seq > max_redacted_seq and aid not in manifest_atts_by_id:
                issues.append({
                    'code': 'missing_attachment_metadata',
                    'message': f'Linked attachment {aid!r} (seq #{chain_att.seq}) is missing from manifest attachments.',
                    'seq': chain_att.seq,
                })

    # Submission seals check against verified chain entries
    seals_raw = manifest.get('submission_seals')
    seals_list = seals_raw if isinstance(seals_raw, list) else []
    if seals_raw is not None and not isinstance(seals_raw, list):
        issues.append({'code': 'invalid_submission_seals_list', 'message': 'Manifest submission_seals must be a list.'})
    manifest_seals_by_entry_id: dict[str, dict[str, Any]] = {}
    unredacted_seal_entry_ids = {e.entry_id for e in unredacted_seals}
    for m_seal in seals_list:
        if not isinstance(m_seal, dict):
            issues.append({'code': 'invalid_submission_seal', 'message': 'Manifest submission_seals item must be an object.'})
            continue
        seid = m_seal.get('seal_entry_id')
        if not isinstance(seid, str) or not seid:
            issues.append({'code': 'invalid_submission_seal', 'message': 'Manifest submission seal missing seal_entry_id.'})
            continue
        if seid in manifest_seals_by_entry_id:
            issues.append({'code': 'duplicate_submission_seal', 'message': f'Duplicate submission seal {seid!r} in manifest.', 'seal_entry_id': seid})
            continue
        manifest_seals_by_entry_id[seid] = m_seal
        if m_seal.get('redacted') is True:
            if m_seal.get('bundle_path') is not None or m_seal.get('redaction_notice') != REDACTED_BUNDLE_NOTICE:
                issues.append({'code': 'invalid_redacted_seal', 'message': f'Redacted submission seal {seid!r} must withhold bundle_path and carry notice.', 'seal_entry_id': seid})
            if not content_withheld and (seid not in redacted_chain_entry_ids or seid not in justified_entry_ids):
                issues.append({'code': 'unjustified_redaction_gap', 'message': f'Redacted submission seal {seid!r} has no active redaction in verified chain.', 'seal_entry_id': seid})
        elif m_seal.get('redacted') is not False:
            issues.append({'code': 'invalid_submission_seal', 'message': f'Submission seal {seid!r} must specify boolean redacted.', 'seal_entry_id': seid})
        elif seid not in unredacted_seal_entry_ids:
            issues.append({'code': 'unexpected_submission_seal', 'message': f'Submission seal {seid!r} is not present as an unredacted entry in the verified chain.', 'seal_entry_id': seid})

    expected_seals_by_entry_id = {
        item['entry_id']: item for item in derive_submission_seals(parsed_unredacted)['submissions']
    }
    for seal_entry in unredacted_seals:
        m_seal = manifest_seals_by_entry_id.get(seal_entry.entry_id)
        if m_seal is None:
            issues.append({
                'code': 'missing_submission_seal_metadata',
                'message': f'Submission seal #{seal_entry.seq} ({seal_entry.entry_id}) is missing from manifest submission_seals.',
                'seq': seal_entry.seq,
                'seal_entry_id': seal_entry.entry_id,
            })
            continue
        if m_seal.get('redacted') is True:
            issues.append({
                'code': 'seal_redacted_mismatch',
                'message': f'Unredacted submission seal #{seal_entry.seq} is marked redacted in submission_seals.',
                'seq': seal_entry.seq,
                'seal_entry_id': seal_entry.entry_id,
            })
            continue
        sdet = seal_entry.details
        expected_seal = expected_seals_by_entry_id.get(seal_entry.entry_id)
        if expected_seal is None:
            issues.append({
                'code': 'invalid_submission_seal_chain_entry',
                'message': f'Submission seal #{seal_entry.seq} chain entry failed structural derivation.',
                'seq': seal_entry.seq,
                'seal_entry_id': seal_entry.entry_id,
            })
            continue
        sealed_head_seq = expected_seal.get('sealed_head_seq')
        if not is_strict_int(sealed_head_seq) or sealed_head_seq != seal_entry.seq - 1:
            issues.append({
                'code': 'submission_seal_chain_mismatch',
                'message': f'Submission seal #{seal_entry.seq} sealed_head_seq does not match preceding chain sequence.',
                'seq': seal_entry.seq,
                'seal_entry_id': seal_entry.entry_id,
            })
            continue
        if expected_seal.get('sealed_head_hash') != seal_entry.prev_hash:
            issues.append({
                'code': 'submission_seal_chain_mismatch',
                'message': f'Submission seal #{seal_entry.seq} sealed_head_hash does not match preceding chain hash.',
                'seq': seal_entry.seq,
                'seal_entry_id': seal_entry.entry_id,
            })
            continue
        expected_has_file = bool(expected_seal.get('has_submitted_file'))
        if (
            m_seal.get('submission_id') != expected_seal.get('submission_id')
            or m_seal.get('seal_seq') != expected_seal.get('seq')
            or m_seal.get('seal_hash') != expected_seal.get('seal_hash')
            or m_seal.get('timestamp') != expected_seal.get('timestamp')
            or m_seal.get('sealed_head_seq') != expected_seal.get('sealed_head_seq')
            or m_seal.get('sealed_head_hash') != expected_seal.get('sealed_head_hash')
            or bool(m_seal.get('has_submitted_file')) != expected_has_file
            or m_seal.get('submission_mode') != expected_seal.get('submission_mode')
            or m_seal.get('disclosure_text') != expected_seal.get('disclosure_text')
            or m_seal.get('note') != expected_seal.get('note')
            or m_seal.get('actor') != expected_seal.get('actor')
        ):
            issues.append({
                'code': 'submission_seal_chain_mismatch',
                'message': f'Submission seal #{seal_entry.seq} metadata disagrees with verified chain entry.',
                'seq': seal_entry.seq,
                'seal_entry_id': seal_entry.entry_id,
            })
            continue
        sub_id = str(expected_seal['submission_id'])
        if expected_has_file:
            if (
                m_seal.get('extension') != expected_seal.get('extension')
                or m_seal.get('raw_filename') != expected_seal.get('raw_filename')
                or m_seal.get('file_sha256') != expected_seal.get('file_sha256')
                or m_seal.get('byte_size') != expected_seal.get('byte_size')
            ):
                issues.append({
                    'code': 'submission_seal_chain_mismatch',
                    'message': f'Submission seal #{seal_entry.seq} file metadata disagrees with verified chain entry.',
                    'seq': seal_entry.seq,
                    'seal_entry_id': seal_entry.entry_id,
                })
                continue
            if m_seal.get('archive_verified') is not True:
                issues.append({
                    'code': 'unverified_submission_archive',
                    'message': str(m_seal.get('integrity_error') or f'Submitted file for seal #{seal_entry.seq} failed archive verification.'),
                    'seq': seal_entry.seq,
                    'seal_entry_id': seal_entry.entry_id,
                })
                continue
            bpath = m_seal.get('bundle_path')
            if (
                not isinstance(bpath, str)
                or not bpath.startswith(f'{SUBMITTED_BUNDLE_DIR}/{sub_id}/')
                or bpath not in files_by_path
            ):
                issues.append({
                    'code': 'missing_submitted_file_in_bundle',
                    'message': f'Sealed submitted file for seal #{seal_entry.seq} is missing from bundle files list.',
                    'seq': seal_entry.seq,
                    'seal_entry_id': seal_entry.entry_id,
                })
                continue
            fmeta = files_by_path[bpath]
            if fmeta.get('sha256') != sdet.get('file_sha256') or fmeta.get('byte_size') != sdet.get('byte_size'):
                issues.append({
                    'code': 'submitted_file_manifest_mismatch',
                    'message': f'Sealed submitted file SHA-256/size mismatch in files table for seal #{seal_entry.seq}.',
                    'seq': seal_entry.seq,
                    'seal_entry_id': seal_entry.entry_id,
                })
                continue
        else:
            if (
                m_seal.get('extension') is not None
                or m_seal.get('raw_filename') is not None
                or m_seal.get('file_sha256') is not None
                or m_seal.get('byte_size') is not None
                or m_seal.get('bundle_path') is not None
            ):
                issues.append({
                    'code': 'unexpected_submitted_file_path',
                    'message': f'No-file submission seal #{seal_entry.seq} must not carry file metadata or bundle_path.',
                    'seq': seal_entry.seq,
                    'seal_entry_id': seal_entry.entry_id,
                })
                continue

        expected_fp = expected_seal.get('post_seal_fingerprint')
        m_fp = m_seal.get('post_seal_fingerprint')
        if isinstance(expected_fp, dict):
            fp_keys = (
                'entry_id',
                'seq',
                'timestamp',
                'fingerprint',
                'spoken_summary',
                'captured_at',
                'record_tag',
                'fingerprinted_seq',
                'fingerprinted_hash',
                'format_version',
            )
            if (
                not isinstance(m_fp, dict)
                or m_fp.get('redacted') is not False
                or any(m_fp.get(k) != expected_fp.get(k) for k in fp_keys)
            ):
                issues.append({
                    'code': 'post_seal_fingerprint_mismatch',
                    'message': f'Submission seal #{seal_entry.seq} post_seal_fingerprint disagrees with verified chain entry.',
                    'seq': seal_entry.seq,
                    'seal_entry_id': seal_entry.entry_id,
                })
        elif m_fp is not None:
            if not isinstance(m_fp, dict) or m_fp.get('redacted') is not True:
                issues.append({
                    'code': 'post_seal_fingerprint_mismatch',
                    'message': f'Submission seal #{seal_entry.seq} post_seal_fingerprint has no matching unredacted chain entry.',
                    'seq': seal_entry.seq,
                    'seal_entry_id': seal_entry.entry_id,
                })
            else:
                fp_eid = m_fp.get('entry_id')
                fp_seq = m_fp.get('seq')
                if (
                    m_fp.get('redaction_notice') != REDACTED_BUNDLE_NOTICE
                    or not isinstance(fp_eid, str)
                    or fp_eid not in redacted_chain_entry_ids
                    or redacted_seq_by_entry_id.get(fp_eid) != fp_seq
                    or (not content_withheld and fp_eid not in justified_entry_ids)
                    or any(k in m_fp for k in ('fingerprint', 'spoken_summary', 'captured_at'))
                ):
                    issues.append({
                        'code': 'post_seal_fingerprint_mismatch',
                        'message': f'Redacted post_seal_fingerprint for seal #{seal_entry.seq} does not match a justified redacted chain entry.',
                        'seq': seal_entry.seq,
                        'seal_entry_id': seal_entry.entry_id,
                    })

    top_seal = manifest.get('submission_seal')
    if seals_list:
        if top_seal != seals_list[-1]:
            issues.append({'code': 'submission_seal_head_mismatch', 'message': 'Manifest submission_seal does not match latest entry in submission_seals.'})
    elif top_seal is not None:
        issues.append({'code': 'unexpected_submission_seal', 'message': 'Manifest submission_seal is present without submission_seals.'})

    # Optional Record fingerprint verification against bundled chain
    chain_failed = any(iss.get('code') in _CHAIN_ISSUE_CODES for iss in issues)
    fp_result: dict[str, Any] | None = None
    if fingerprint is not None:
        try:
            parsed_fp = parse_record_fingerprint(fingerprint)
            expected_tag = compute_record_tag(record_id) if record_id else ''
            recorded_hash = verified_by_seq.get(parsed_fp.head_seq)
            if expected_tag and parsed_fp.record_tag != expected_tag:
                fp_result = {
                    'valid': False,
                    'append_only': False,
                    'cause': 'not in this bundle',
                    'seq': parsed_fp.head_seq,
                    'record_tag': parsed_fp.record_tag,
                    'head_hash': parsed_fp.head_hash,
                    'utc_time': parsed_fp.utc_time,
                    'spoken_summary': parsed_fp.spoken_summary,
                    'entries_added_since': None,
                    'message': 'Record stamp belongs to a different work record (not in this Record packet).',
                }
                issues.append({'code': 'record_tag_mismatch', 'cause': 'not in this bundle', 'message': fp_result['message']})
            elif chain_failed or source_tampered:
                fp_result = {
                    'valid': False,
                    'append_only': False,
                    'cause': 'altered',
                    'seq': parsed_fp.head_seq,
                    'record_tag': parsed_fp.record_tag,
                    'head_hash': parsed_fp.head_hash,
                    'utc_time': parsed_fp.utc_time,
                    'spoken_summary': parsed_fp.spoken_summary,
                    'entries_added_since': None,
                    'message': 'Record integrity verification failed, so continuity since this Record stamp cannot be verified (altered).',
                }
                issues.append({'code': 'fingerprint_chain_tampered', 'cause': 'altered', 'message': fp_result['message']})
            elif recorded_hash is None:
                fp_result = {
                    'valid': False,
                    'append_only': False,
                    'cause': 'missing',
                    'seq': parsed_fp.head_seq,
                    'record_tag': parsed_fp.record_tag,
                    'head_hash': parsed_fp.head_hash,
                    'utc_time': parsed_fp.utc_time,
                    'spoken_summary': parsed_fp.spoken_summary,
                    'entries_added_since': None,
                    'message': f'Stamped sequence #{parsed_fp.head_seq} is missing from this Record packet (truncated or rebuilt).',
                }
                issues.append({'code': 'fingerprint_seq_missing', 'cause': 'missing', 'message': fp_result['message']})
            elif recorded_hash != parsed_fp.head_hash:
                fp_result = {
                    'valid': False,
                    'append_only': False,
                    'cause': 'rebuilt',
                    'seq': parsed_fp.head_seq,
                    'record_tag': parsed_fp.record_tag,
                    'head_hash': parsed_fp.head_hash,
                    'utc_time': parsed_fp.utc_time,
                    'spoken_summary': parsed_fp.spoken_summary,
                    'entries_added_since': None,
                    'message': f'Record stamp mismatch at sequence #{parsed_fp.head_seq}: the record was rebuilt or altered.',
                }
                issues.append({'code': 'fingerprint_hash_mismatch', 'cause': 'rebuilt', 'message': fp_result['message']})
            else:
                added_since = expected_count - parsed_fp.head_seq
                unit = 'entry' if added_since == 1 else 'entries'
                crossed_redacted_count = sum(
                    1 for seq_idx, _eid, _rids in redacted_chain_items if seq_idx <= parsed_fp.head_seq
                )
                crossed_redacted = crossed_redacted_count > 0
                if crossed_redacted:
                    gap_entry_word = 'entry' if crossed_redacted_count == 1 else 'entries'
                    fp_msg = (
                        f'Integrity links match sequence #{parsed_fp.head_seq} ({parsed_fp.utc_time}) '
                        f'across {crossed_redacted_count} redacted {gap_entry_word} whose payloads were withheld; '
                        f'{added_since} {unit} added since then.'
                    )
                else:
                    fp_msg = (
                        f'Append-only since sequence #{parsed_fp.head_seq} ({parsed_fp.utc_time}); '
                        f'{added_since} {unit} added since then.'
                    )
                fp_result = {
                    'valid': True,
                    'append_only': True,
                    'cause': None,
                    'seq': parsed_fp.head_seq,
                    'record_tag': parsed_fp.record_tag,
                    'head_hash': parsed_fp.head_hash,
                    'utc_time': parsed_fp.utc_time,
                    'spoken_summary': parsed_fp.spoken_summary,
                    'entries_added_since': added_since,
                    'crossed_redacted_gaps': crossed_redacted,
                    'crossed_redacted_count': crossed_redacted_count,
                    'message': fp_msg,
                }
        except ValueError as exc:
            fp_result = {
                'valid': False,
                'append_only': False,
                'cause': 'altered',
                'entries_added_since': None,
                'message': str(exc),
            }
            issues.append({'code': 'invalid_fingerprint', 'cause': 'altered', 'message': str(exc)})

    bundle_issues = _attach_issue_causes(issues)
    if source_tampered:
        issues.append({
            'code': 'source_record_tampered',
            'cause': 'altered',
            'message': 'Source work record failed integrity verification at export; Record packet content was withheld.',
        })
    issues = _attach_issue_causes(issues)

    if source_tampered and not bundle_issues:
        overall_status = 'source_record_tampered'
    elif not issues:
        overall_status = 'valid'
    else:
        overall_status = 'invalid'

    all_causes: list[str] = []
    for iss in issues:
        cause = str(iss.get('cause') or 'altered')
        if cause not in all_causes:
            all_causes.append(cause)

    # Build 7-section report aligned with the HTML verifier page
    chain_issues = [iss for iss in issues if iss.get('code') in _CHAIN_ISSUE_CODES or iss.get('code') == 'source_record_tampered']
    chain_valid = len(chain_issues) == 0
    if chain_valid:
        if expected_count == 0:
            chain_summary = 'PASS — Record verified intact (0 entries).'
        elif redacted_chain_items:
            u_count = verified_unredacted_count
            chain_summary = (
                f'PASS (with redacted gaps) — Verified {u_count} unredacted '
                f'{"entry" if u_count == 1 else "entries"} and integrity links across '
                f'{len(redacted_chain_items)} redacted {"entry" if len(redacted_chain_items) == 1 else "entries"} '
                f'(total {expected_count}, head #{expected_count}).'
            )
        else:
            chain_summary = f'PASS — Verified all {expected_count} {"entry" if expected_count == 1 else "entries"} from entry #1 to #{expected_count}.'
    else:
        chain_causes = ', '.join(sorted({_display_cause(str(i.get('cause') or 'altered')) for i in chain_issues}))
        chain_summary = f'FAIL ({chain_causes}) — {chain_issues[0]["message"]}'

    unredacted_seal_by_id = {e.entry_id: e for e in unredacted_seals}
    seal_reports: list[dict[str, Any]] = []
    for m_seal in seals_list:
        if not isinstance(m_seal, dict):
            continue
        sub_id = str(m_seal.get('submission_id') or '')
        seal_seq = m_seal.get('seal_seq')
        seid = str(m_seal.get('seal_entry_id') or '')
        backing_seal = unredacted_seal_by_id.get(seid) if seid else None
        backing_seal_seq = (
            backing_seal.seq
            if backing_seal is not None
            else (seal_seq if is_strict_int(seal_seq) else None)
        )
        seal_issues_for_item = [
            iss for iss in issues
            if (seid and (iss.get('seal_entry_id') == seid or iss.get('entry_id') == seid))
            or (backing_seal_seq is not None and iss.get('seq') == backing_seal_seq)
        ]
        if m_seal.get('redacted') is True:
            if seal_issues_for_item:
                item_cause = str(seal_issues_for_item[0].get('cause') or 'altered')
                item_status = 'fail'
                item_msg = f'FAIL ({_display_cause(item_cause)}) — {seal_issues_for_item[0]["message"]}'
            else:
                item_cause = 'not in this bundle'
                item_status = 'withheld'
                item_msg = f'WITHHELD — Submission seal {sub_id or seid} (#{seal_seq}): present in the record; content withheld in this Record packet; not checkable here.'
            seal_reports.append({
                'submission_id': sub_id,
                'seal_seq': seal_seq,
                'redacted': True,
                'status': item_status,
                'cause': item_cause,
                'has_submitted_file': bool(m_seal.get('has_submitted_file')),
                'submission_mode': m_seal.get('submission_mode'),
                'raw_filename': None,
                'file_sha256': m_seal.get('file_sha256'),
                'byte_size': m_seal.get('byte_size'),
                'bundle_path': None,
                'disclosure_text': '',
                'post_seal_fingerprint': m_seal.get('post_seal_fingerprint'),
                'summary': item_msg,
            })
            continue
        has_file = bool(m_seal.get('has_submitted_file'))
        bpath = m_seal.get('bundle_path')
        file_state = file_statuses.get(bpath) if isinstance(bpath, str) else None
        if isinstance(bpath, str) and file_state in ('missing', 'altered'):
            item_cause = file_state
            item_status = 'fail'
            item_msg = (
                f'FAIL ({item_cause}) — Submission seal {sub_id} (#{seal_seq}) submitted file '
                f'{m_seal.get("raw_filename") or bpath} is {item_cause}.'
            )
        elif seal_issues_for_item:
            item_cause = str(seal_issues_for_item[0].get('cause') or 'altered')
            item_status = 'fail'
            item_msg = f'FAIL ({_display_cause(item_cause)}) — {seal_issues_for_item[0]["message"]}'
        elif not has_file:
            item_cause = None
            item_status = 'pass'
            item_msg = f'PASS — Submission seal {sub_id} (#{seal_seq}): submitted without an attached file (no_file_attached).'
        elif file_state == 'verified':
            item_cause = None
            item_status = 'pass'
            item_msg = (
                f'PASS — Submission seal {sub_id} (#{seal_seq}): submitted file '
                f'{m_seal.get("raw_filename")} ({m_seal.get("byte_size")} bytes) verified.'
            )
        else:
            item_cause = None
            item_status = 'pass'
            item_msg = (
                f'PASS (metadata only) — Submission seal {sub_id} (#{seal_seq}): '
                f'{m_seal.get("raw_filename")}.'
            )
        seal_reports.append({
            'submission_id': sub_id,
            'seal_seq': seal_seq,
            'redacted': False,
            'status': item_status,
            'cause': item_cause,
            'has_submitted_file': has_file,
            'submission_mode': m_seal.get('submission_mode'),
            'raw_filename': m_seal.get('raw_filename'),
            'file_sha256': m_seal.get('file_sha256'),
            'byte_size': m_seal.get('byte_size'),
            'bundle_path': bpath,
            'disclosure_text': str(m_seal.get('disclosure_text') or ''),
            'post_seal_fingerprint': m_seal.get('post_seal_fingerprint'),
            'summary': item_msg,
        })

    att_reports: list[dict[str, Any]] = []
    for att in atts_list:
        if not isinstance(att, dict):
            continue
        aid = str(att.get('attachment_id') or '')
        chain_att = latest_attach_in_chain.get(aid) if aid else None
        backing_att_seq = (
            chain_att.seq
            if chain_att is not None
            else (att.get('attached_seq') if is_strict_int(att.get('attached_seq')) else None)
        )
        backing_att_eid = chain_att.entry_id if chain_att is not None else ''
        bpath = att.get('bundle_path')
        att_related_issues = [
            iss for iss in issues
            if (aid and (iss.get('attachment_id') == aid or aid in str(iss.get('message') or '')))
            or (isinstance(bpath, str) and bpath and bpath in str(iss.get('message') or ''))
            or (backing_att_eid and iss.get('entry_id') == backing_att_eid)
            or (backing_att_seq is not None and iss.get('seq') == backing_att_seq)
        ]
        if att.get('redacted') is True:
            if att_related_issues:
                att_cause = str(att_related_issues[0].get('cause') or 'altered')
                att_status = 'fail'
                att_msg = f'FAIL ({_display_cause(att_cause)}) — {att_related_issues[0]["message"]}'
            else:
                att_cause = 'not in this bundle'
                att_status = 'withheld'
                att_msg = f'WITHHELD — Attachment {aid}: present in the record; content withheld in this Record packet; not checkable here.'
            att_reports.append({
                'attachment_id': aid,
                'kind': att.get('kind'),
                'raw_filename': None,
                'source_label': None,
                'content_sha256': str(att.get('content_sha256') or ''),
                'byte_size': att.get('byte_size'),
                'bundle_path': None,
                'redacted': True,
                'status': att_status,
                'cause': att_cause,
                'summary': att_msg,
            })
            continue
        file_state = file_statuses.get(bpath) if isinstance(bpath, str) else None
        if file_state in ('missing', 'altered'):
            att_cause = file_state
            att_status = 'fail'
            att_msg = f'FAIL ({att_cause}) — Attachment {aid} ({att.get("raw_filename") or bpath}) is {att_cause}.'
        elif att_related_issues:
            att_cause = str(att_related_issues[0].get('cause') or 'altered')
            att_status = 'fail'
            att_msg = f'FAIL ({_display_cause(att_cause)}) — {att_related_issues[0]["message"]}'
        elif file_state == 'verified':
            att_cause = None
            att_status = 'pass'
            att_msg = f'PASS — Attachment {aid} ({att.get("raw_filename")}, {att.get("byte_size")} bytes) verified.'
        else:
            att_cause = None
            att_status = 'pass'
            att_msg = f'PASS (metadata only) — Attachment {aid} ({att.get("raw_filename")}).'
        att_reports.append({
            'attachment_id': aid,
            'kind': att.get('kind'),
            'raw_filename': att.get('raw_filename'),
            'source_label': att.get('source_label'),
            'content_sha256': str(att.get('content_sha256') or ''),
            'byte_size': att.get('byte_size'),
            'bundle_path': bpath,
            'redacted': False,
            'status': att_status,
            'cause': att_cause,
            'summary': att_msg,
        })

    if fp_result is None:
        fp_report = {
            'provided': False,
            'valid': None,
            'append_only': None,
            'entries_added_since': None,
            'cause': None,
            'summary': 'No Record stamp was provided. Paste a work record reference (Record stamp) to verify continuity.',
        }
    elif fp_result['valid']:
        crossed_count = int(fp_result.get('crossed_redacted_count') or 0)
        if crossed_count > 0:
            fp_summary = f'PASS (across {crossed_count} redacted {"gap" if crossed_count == 1 else "gaps"}) — {fp_result["message"]}'
        else:
            fp_summary = f'PASS — {fp_result["message"]}'
        fp_report = {
            'provided': True,
            'valid': True,
            'append_only': True,
            'entries_added_since': fp_result['entries_added_since'],
            'seq': fp_result['seq'],
            'utc_time': fp_result.get('utc_time'),
            'spoken_summary': fp_result.get('spoken_summary'),
            'crossed_redacted_gaps': bool(fp_result.get('crossed_redacted_gaps')),
            'crossed_redacted_count': crossed_count,
            'cause': None,
            'summary': fp_summary,
        }
    else:
        fp_cause = str(fp_result.get('cause') or 'altered')
        fp_report = {
            'provided': True,
            'valid': False,
            'append_only': False,
            'entries_added_since': None,
            'cause': fp_cause,
            'summary': f'FAIL ({_display_cause(fp_cause)}) — {fp_result["message"]}',
        }

    not_checked: list[dict[str, Any]] = []
    for gap in redacted_gaps:
        if gap.get('kind') == 'entry':
            not_checked.append({
                'kind': 'redacted_entry',
                'seq': gap.get('seq'),
                'entry_id': gap.get('entry_id'),
                'content_hash': gap.get('content_hash'),
                'cause': 'not in this bundle',
                'reason': f'Entry #{gap.get("seq")} ({gap.get("entry_id")}) — present in the record; content withheld in this Record packet; not checkable here.',
            })
        elif gap.get('kind') == 'attachment':
            not_checked.append({
                'kind': 'redacted_attachment',
                'attachment_id': gap.get('attachment_id'),
                'content_sha256': gap.get('content_sha256'),
                'cause': 'not in this bundle',
                'reason': f'Attachment {gap.get("attachment_id")} — present in the record; content withheld in this Record packet; not checkable here.',
            })
    for rel, state in sorted(file_statuses.items()):
        if state == 'missing':
            not_checked.append({
                'kind': 'missing_file',
                'path': rel,
                'cause': 'missing',
                'reason': f'Included file {rel} is missing from this Record packet and could not be checked.',
            })
        elif state == 'unchecked':
            not_checked.append({
                'kind': 'unchecked_file',
                'path': rel,
                'cause': 'not in this bundle',
                'reason': f'Included file {rel} bytes were not supplied to manifest-only verification.',
            })
    if fp_result is None:
        not_checked.append({
            'kind': 'no_external_fingerprint',
            'cause': 'not in this bundle',
            'reason': 'No pasted Record stamp was supplied, so continuity against an externally shared timestamp was not checked.',
        })

    files_checked = file_reader is not None and all(state == 'verified' for state in file_statuses.values())
    if not issues:
        e_word = 'entry' if expected_count == 1 else 'entries'
        if not files_checked:
            if redacted_gaps:
                headline = (
                    f'PASS (manifest and record only — included files not checked) — '
                    f'Manifest and record verified ({expected_count} {e_word}, '
                    f'{len(redacted_gaps)} redacted {"item" if len(redacted_gaps) == 1 else "items"} '
                    f'withheld and not checkable here; included file bytes were not supplied).'
                )
            else:
                headline = (
                    f'PASS (manifest and record only — included files not checked) — '
                    f'Manifest and record verified ({expected_count} {e_word}; included file bytes were not supplied).'
                )
        elif redacted_gaps:
            headline = (
                f'PASS — Record packet verified intact ({expected_count} {e_word}, '
                f'{len(redacted_gaps)} redacted {"item" if len(redacted_gaps) == 1 else "items"} withheld and not checkable here).'
            )
        else:
            headline = f'PASS — Record packet verified intact ({expected_count} {e_word}).'
    else:
        headline = f'FAIL — Verification failed ({", ".join(_display_cause(c) for c in all_causes)}): {issues[0]["message"]}'

    report = {
        'overall': {
            'verdict': 'PASS' if not issues else 'FAIL',
            'headline': headline,
            'causes': all_causes,
            'has_redactions': bool(redacted_gaps),
            'files_checked': files_checked,
        },
        'chain': {
            'valid': chain_valid,
            'entry_count': expected_count,
            'verified_unredacted_count': verified_unredacted_count,
            'redacted_entry_count': len(redacted_chain_items),
            'head_seq': expected_count,
            'head_hash': expected_head_hash,
            'summary': chain_summary,
            'issues': chain_issues,
        },
        'seals': seal_reports,
        'attachments': att_reports,
        'fingerprint': fp_report,
        'not_checked': not_checked,
        'cannot_prove': FIXED_BUNDLE_LIMITATIONS_STATEMENT,
    }

    return {
        'valid': len(issues) == 0,
        'status': overall_status,
        'bundle_integrity_valid': len(bundle_issues) == 0,
        'source_record_valid': not source_tampered,
        'record_id': record_id,
        'entry_count': expected_count,
        'verified_file_count': verified_file_count,
        'redacted_gaps': redacted_gaps,
        'fingerprint_verification': fp_result,
        'issues': issues,
        'limitations_statement': FIXED_BUNDLE_LIMITATIONS_STATEMENT,
        'report': report,
    }


def _read_regular_file_under(root: Path, relpath: str) -> bytes | None:
    parts = _validate_relative_bundle_path(relpath).split('/')
    cur_fd = os.open(root, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        for segment in parts[:-1]:
            try:
                st = os.lstat(segment, dir_fd=cur_fd)
            except FileNotFoundError:
                return None
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise ValueError(f'Bundle directory segment {segment!r} cannot be a symlink or non-directory.')
            try:
                next_fd = os.open(segment, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0), dir_fd=cur_fd)
            except FileNotFoundError:
                return None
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
        return _build_missing_manifest_result('Record packet folder is missing manifest.json.')
    if len(raw_manifest) > MAX_MANIFEST_BYTES:
        raise ValueError(f'Bundle manifest exceeds maximum supported size of {MAX_MANIFEST_BYTES:,} bytes.')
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
    seen_names: set[str] = set()
    names: list[str] = []
    info_by_name: dict[str, zipfile.ZipInfo] = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        clean_name = _validate_relative_bundle_path(info.filename)
        if clean_name != info.filename:
            raise ValueError(f'Bundle zip contains unsafe member path: {info.filename!r}')
        if clean_name in seen_names:
            raise ValueError(f'Bundle zip contains duplicate member entry: {clean_name!r}')
        seen_names.add(clean_name)
        if stat.S_ISLNK(info.external_attr >> 16):
            raise ValueError(f'Bundle zip cannot contain symbolic link entry: {info.filename!r}')
        names.append(clean_name)
        info_by_name[clean_name] = info
    if BUNDLE_MANIFEST_FILENAME not in info_by_name:
        return _build_missing_manifest_result('Record packet zip is missing manifest.json.')
    manifest_info = info_by_name[BUNDLE_MANIFEST_FILENAME]
    if manifest_info.file_size > MAX_MANIFEST_BYTES:
        raise ValueError(f'Bundle manifest exceeds maximum supported size of {MAX_MANIFEST_BYTES:,} bytes.')
    with zf.open(manifest_info, 'r') as manifest_stream:
        raw_manifest = manifest_stream.read(MAX_MANIFEST_BYTES + 1)
    if len(raw_manifest) > MAX_MANIFEST_BYTES:
        raise ValueError(f'Bundle manifest exceeds maximum supported size of {MAX_MANIFEST_BYTES:,} bytes.')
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
