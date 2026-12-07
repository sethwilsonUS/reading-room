"""In-app proofreading pass engine for the Check & Proofread Studio (ADR 0015, ADR 0021).

Reuses the existing local proofreading machinery (private 0o600 draft snapshots,
structured AI revision records, local diff reconciliation, and author editorial
confirmation) with a new in-app AI producer:

1. Enforces code-enforced Project AI policy rules (``forbid_all_ai`` and
   ``forbid_proofreading``) before touching credentials, budgets, or providers,
   recording ``agent_policy_refusal`` when the project work record is enabled.
2. Requires an enabled, verified Project work record (ADR 0021: never enables
   recording implicitly).
3. Runs the local outgoing-text check (``outgoing_check.prepare_outgoing_text``)
   to replace matched ``Local only`` quotations with numbered placeholders
   (``[Quotation N, kept on this computer]``) with zero bypass, and restores
   placeholders cleanly in returned proposals.
4. Enforces deterministically that mechanics proposals never edit inside
   withheld quotations, inline quotations, or blockquotes.
5. Chunks long drafts within provider context limits without splitting or
   losing footnotes/endnotes.
6. Injects extensible data-driven citation style guidance (such as Chicago 18
   notes-bibliography) so style findings are emitted strictly as reviewable
   non-rewriting notes.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from typing import Any, Literal

from . import ai_permissions, exact_index, outgoing_check, quotation_check
from .agent_checkpoint import PolicyRefusalError, _override_instructions, _policy_source_phrase
from .ai_policy import RESTRICTION_DESCRIPTIONS
from .assistant.catalog import get_curated_model, get_provider_info
from .assistant.keychain import KeychainBackend
from .assistant.provider import (
    ChatMessage,
    CompletionRequest,
    CompletionResponse,
    ProviderAdapter,
    ProviderResponseError,
    StructuredOutputSchema,
    TokenUsage,
    loads_strict_json,
)
from .assistant.settings import (
    complete_assistant_request,
    require_assistant_allowed,
)
from .citation_styles import CitationStyleProfile, get_citation_style_profile
from .projects import _decorate_project, _require_project, load_store
from .storage import fsync_dir, now, stable, uid
from .studio import (
    DOWNLOADS_DRAFT_EXTENSIONS,
    DownloadsNotFoundError,
    DownloadsPermissionError,
    DraftChangedError,
    _extract_work_record_studio_state,
    _parse_optional_nonneg_int,
    _resolve_uploaded_draft,
    read_downloads_draft,
    validate_studio_filename,
)
from .work_record import (
    Actor,
    MAX_COMMENT_TEXT,
    MAX_EDIT_ANCHOR,
    MAX_EDIT_CONTEXT,
    MAX_EDIT_NOTE,
    MAX_EDIT_TEXT,
    MAX_PROOFREAD_COMMENTS,
    MAX_PROOFREAD_EDITS,
    PROOFREAD_CATEGORIES,
    SNAPSHOTS_DIRNAME,
    derive_proofreading_passes,
    extract_draft_text,
    validate_identifier,
    validate_line,
    validate_multiline,
    validate_producer,
)
from .work_record.models import _assert_utf8_encodable
from .work_record.proofreading import ExtractedDraft, _find_all_occurrences
from .work_records import (
    MAX_NOTE,
    _clip_line,
    _find_committed_entry_locked,
    _flush_pending_activities_locked,
    _flush_pending_delete_locked,
    _flush_pending_governance_locked,
    _preflight_project_activity_locked,
    _recheck_proofread_policy_locked,
    _work_records_writer,
    confirm_proofread_decisions,
    reconcile_proofread_pass_bytes,
    record_project_activity,
    work_record_store,
)

IN_APP_PROOFREAD_PRODUCER = 'reading_room_studio_ai'
IN_APP_PROOFREAD_ACTOR_NAME = 'reading-room-assistant'
PROOFREAD_INSTRUCTION_VERSION = 'proofread-v1'
DEFAULT_PROOFREAD_LEVEL = 'careful'
ALLOWED_PROOFREAD_LEVELS = ('careful', 'everyday', 'custom')
PROOFREAD_REVIEW_DECISIONS = ('accepted', 'rejected', 'rewrite')
DECISION_TO_CLASSIFICATION: dict[str, str] = {
    'accepted': 'adopted',
    'rejected': 'rejected',
    'rewrite': 'rewritten',
}

DEFAULT_MAX_CHUNK_TOKENS = 12_000
MIN_CHUNK_TOKENS = 200
_SYSTEM_OVERHEAD_RESERVE_TOKENS = 2_500
_FALLBACK_CUSTOM_CONTEXT_TOKENS = 32_000
_DEFAULT_PROOFREAD_MAX_OUTPUT_TOKENS = 4_096
PROOFREAD_CHECKPOINTS_DIRNAME = 'studio_proofread_checkpoints'
MAX_PERSISTED_PASS_WARNINGS = 20
MAX_PERSISTED_WARNING_CHARS = 500

_ACTIVE_PROOFREAD_LOCKS_GUARD = threading.Lock()
_ACTIVE_PROOFREAD_LOCKS: set[tuple[str, str]] = set()


class ProofreadInProgressError(RuntimeError):
    """Raised when an overlapping request tries to run the same proofreading pass concurrently."""

_MD_FOOTNOTE_REF_RE = re.compile(r'\[\^([^\s\]]+)\]')
_PLACEHOLDER_ANY_RE = re.compile(r'\[Quotation\s+[1-9][0-9]*,\s*kept on this computer\]')
_SENTENCE_SPLIT_RE = re.compile(r'[.!?]["\u201d\u2019)\]]*\s+')

PROOFREAD_RESPONSE_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'additionalProperties': False,
    'required': ['edits', 'substantive_notes', 'citation_style_notes'],
    'properties': {
        'edits': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'required': ['category', 'before', 'after', 'anchor', 'context', 'note'],
                'properties': {
                    'category': {
                        'type': 'string',
                        'enum': list(PROOFREAD_CATEGORIES),
                    },
                    'before': {'type': 'string'},
                    'after': {'type': 'string'},
                    'anchor': {'type': 'string'},
                    'context': {'type': 'string'},
                    'note': {'type': 'string'},
                },
            },
        },
        'substantive_notes': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'required': ['topic', 'anchor', 'comment'],
                'properties': {
                    'topic': {'type': 'string'},
                    'anchor': {'type': 'string'},
                    'comment': {'type': 'string'},
                },
            },
        },
        'citation_style_notes': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'required': ['rule_id', 'anchor', 'comment'],
                'properties': {
                    'rule_id': {'type': 'string'},
                    'anchor': {'type': 'string'},
                    'comment': {'type': 'string'},
                },
            },
        },
    },
}


@dataclass(frozen=True)
class _DraftUnit:
    unit_id: str
    kind: Literal['body', 'note']
    area: str
    index: int
    note_id: str | None
    draft_location: str
    formatted_text: str
    token_estimate: int
    referenced_note_keys: tuple[tuple[str, str], ...] = ()
    note_key: tuple[str, str] | None = None
    injected_callout_markers: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProofreadChunk:
    chunk_index: int
    total_chunks: int
    body_unit_ids: tuple[str, ...]
    note_keys: tuple[tuple[str, str], ...]
    text: str
    token_estimate: int
    injected_callout_markers: tuple[str, ...] = ()


def estimate_text_tokens(text: str) -> int:
    """Offline-safe conservative token estimate (zero network/tokenizer downloads)."""
    if not text:
        return 0
    utf8_len = len(text.encode('utf-8'))
    word_count = len(text.split())
    return max(1, (utf8_len + 2) // 3, int(word_count * 1.35))


def _normalize_proofread_level(level: str | None) -> Literal['careful', 'everyday', 'custom']:
    if level is None or not str(level).strip():
        return DEFAULT_PROOFREAD_LEVEL
    cleaned = str(level).strip().lower()
    if cleaned not in ALLOWED_PROOFREAD_LEVELS:
        raise ValueError('Choose Careful, Everyday, or Custom for the proofreading model level.')
    return cleaned  # type: ignore[return-value]


def _resolve_chunk_token_limit(
    provider_id: str,
    active_model: Mapping[str, Any],
    *,
    max_chunk_tokens: int | None = None,
) -> tuple[int, int]:
    """Return ``(chunk_input_token_limit, max_output_tokens)`` bounded by model limits."""
    context_window = _FALLBACK_CUSTOM_CONTEXT_TOKENS
    long_context_threshold: int | None = None
    max_output = _DEFAULT_PROOFREAD_MAX_OUTPUT_TOKENS

    level = str(active_model.get('level') or '')
    if not active_model.get('is_custom') and level in ('everyday', 'careful'):
        curated = get_curated_model(provider_id, level)
        context_window = curated.context_window_tokens
        long_context_threshold = curated.long_context_threshold_tokens
        max_output = min(curated.default_max_output_tokens, curated.max_output_tokens)

    effective_window = (
        min(context_window, long_context_threshold)
        if long_context_threshold is not None
        else context_window
    )
    safe_model_input = max(
        MIN_CHUNK_TOKENS,
        effective_window - max_output - _SYSTEM_OVERHEAD_RESERVE_TOKENS,
    )
    if max_chunk_tokens is not None:
        if type(max_chunk_tokens) is not int or max_chunk_tokens < MIN_CHUNK_TOKENS:
            raise ValueError(f'max_chunk_tokens must be an integer >= {MIN_CHUNK_TOKENS}.')
        return min(max_chunk_tokens, safe_model_input), max_output
    return min(DEFAULT_MAX_CHUNK_TOKENS, safe_model_input), max_output


def _map_original_span_to_withheld(
    orig_start: int,
    orig_end: int,
    restore_map: Mapping[str, Any] | None,
) -> tuple[int, int]:
    """Map an original extracted-text span ``[orig_start, orig_end]`` into ``prepared_text``."""
    if not isinstance(restore_map, Mapping):
        return orig_start, orig_end
    entries = restore_map.get('entries')
    if not isinstance(entries, list) or not entries:
        return orig_start, orig_end

    def _map_point(pos: int, *, side: Literal['start', 'end']) -> int:
        delta = 0
        for entry in entries:
            os_ = int(entry['original_span']['start'])
            oe = int(entry['original_span']['end'])
            ws = int(entry['withheld_span']['start'])
            we = int(entry['withheld_span']['end'])
            if pos < os_:
                return pos + delta
            if os_ <= pos <= oe:
                if side == 'start':
                    return ws if pos < oe else we
                return we if pos > os_ else ws
            delta += (we - ws) - (oe - os_)
        return pos + delta

    mapped_start = _map_point(orig_start, side='start')
    mapped_end = _map_point(orig_end, side='end')
    return mapped_start, max(mapped_start, mapped_end)


def _map_original_point_for_callout(
    orig_pos: int,
    restore_map: Mapping[str, Any] | None,
) -> int:
    """Map an original DOCX note-callout character offset into ``prepared_text``.

    Callouts sitting at the start of a withheld quotation map to ``ws``; callouts
    at the end (or inside) a withheld quotation map to ``we`` so placeholders are
    never split.
    """
    if not isinstance(restore_map, Mapping):
        return orig_pos
    entries = restore_map.get('entries')
    if not isinstance(entries, list) or not entries:
        return orig_pos
    delta = 0
    for entry in entries:
        os_ = int(entry['original_span']['start'])
        oe = int(entry['original_span']['end'])
        ws = int(entry['withheld_span']['start'])
        we = int(entry['withheld_span']['end'])
        if orig_pos < os_:
            return orig_pos + delta
        if os_ <= orig_pos <= oe:
            return ws if orig_pos == os_ else we
        delta += (we - ws) - (oe - os_)
    return orig_pos + delta


def _choose_docx_callout_marker(ntype: str, nid: str, collision_haystack: str) -> str:
    """Choose a lossless synthetic DOCX callout marker that does not collide with draft prose."""
    if ntype == 'footnote':
        candidates = (
            f'[^{nid}]',
            f'[Footnote callout {nid}]',
            f'[DOCX footnote callout {nid}]',
        )
    else:
        candidates = (
            f'[^endnote-{nid}]',
            f'[Endnote callout {nid}]',
            f'[DOCX endnote callout {nid}]',
        )
    for cand in candidates:
        if cand not in collision_haystack:
            return cand
    return f'[DOCX {ntype} callout {nid}:{stable("mk", ntype, nid)[-6:]}]'


def _extract_docx_body_note_refs(
    raw_bytes: bytes,
) -> dict[int, tuple[tuple[int, str, str], ...]]:
    """Map 1-based body-part ordinals (matching _extract_docx_outgoing order) to positioned note refs.

    Each entry is ``(rel_pos_in_stripped_paragraph, note_type, note_id)`` in document order.
    """
    refs_by_part: dict[int, tuple[tuple[int, str, str], ...]] = {}
    try:
        with quotation_check._SafeDocxPackage(raw_bytes) as pkg:
            if 'word/document.xml' not in pkg.names:
                return refs_by_part
            styles = quotation_check._docx_styles_map(pkg)
            doc_root = pkg.xml('word/document.xml')
            body = doc_root.find(quotation_check._W + 'body')
            if body is None:
                return refs_by_part
            doc_rels = pkg.relationships('word/document.xml')
            part_ordinal = 0

            def walk(node: Any) -> None:
                nonlocal part_ordinal
                for child in node:
                    if child.tag == quotation_check._W + 'p':
                        _lvl, _lbl, _is_q = quotation_check._docx_paragraph_style(child, styles)
                        raw_text, nrefs, _zot = quotation_check._extract_docx_paragraph_runs(child, doc_rels)
                        stripped = raw_text.strip()
                        if not stripped:
                            continue
                        part_ordinal += 1
                        lead_ws = len(raw_text) - len(raw_text.lstrip())
                        stripped_len = len(stripped)
                        positioned: list[tuple[int, str, str]] = []
                        for pos, ntype, nid in nrefs:
                            if ntype in ('footnote', 'endnote') and nid:
                                rel_pos = max(0, min(stripped_len, int(pos) - lead_ws))
                                positioned.append((rel_pos, ntype, str(nid)))
                        if positioned:
                            refs_by_part[part_ordinal] = tuple(positioned)
                    elif child.tag not in (
                        quotation_check._W + 'sectPr',
                        quotation_check._W + 'del',
                        quotation_check._W + 'moveFrom',
                        quotation_check._W + 'tblPr',
                        quotation_check._W + 'tblGrid',
                        quotation_check._W + 'trPr',
                        quotation_check._W + 'tcPr',
                    ):
                        walk(child)

            walk(body)
    except Exception:
        return {}
    return refs_by_part


def _find_inline_quotation_spans(text: str) -> list[tuple[int, int]]:
    """Find balanced double, guillemet, and single quotation spans ``(start_incl, end_excl)`` in text."""
    spans: list[tuple[int, int]] = []
    # 1. Curly double quotes “...”
    open_curly: int | None = None
    for idx, ch in enumerate(text):
        if ch == '\u201c':
            if open_curly is None:
                open_curly = idx
        elif ch == '\u201d':
            if open_curly is not None:
                if idx > open_curly + 1:
                    spans.append((open_curly, idx + 1))
                open_curly = None
    # 2. Straight ASCII double quotes "..." (within the same paragraph)
    open_ascii: int | None = None
    for idx, ch in enumerate(text):
        if ch == '\n' and idx + 1 < len(text) and text[idx + 1] == '\n':
            open_ascii = None
            continue
        if ch == '"':
            if open_ascii is None:
                open_ascii = idx
            else:
                if idx > open_ascii + 1:
                    spans.append((open_ascii, idx + 1))
                open_ascii = None
    # 3. Guillemets «...»
    open_guil: int | None = None
    for idx, ch in enumerate(text):
        if ch == '\u00ab':
            if open_guil is None:
                open_guil = idx
        elif ch == '\u00bb':
            if open_guil is not None:
                if idx > open_guil + 1:
                    spans.append((open_guil, idx + 1))
                open_guil = None
    # 4. Curly single quotes ‘...’ (within the same paragraph; ignore intra-word apostrophes)
    open_curly_single: int | None = None
    for idx, ch in enumerate(text):
        if ch == '\n' and idx + 1 < len(text) and text[idx + 1] == '\n':
            open_curly_single = None
            continue
        if ch == '\u2018':
            prev_ch = text[idx - 1] if idx > 0 else ''
            next_ch = text[idx + 1] if idx + 1 < len(text) else ''
            if open_curly_single is None and not prev_ch.isalnum() and next_ch and not next_ch.isspace():
                open_curly_single = idx
        elif ch == '\u2019':
            if open_curly_single is not None:
                prev_ch = text[idx - 1] if idx > 0 else ''
                next_ch = text[idx + 1] if idx + 1 < len(text) else ''
                # Skip interior apostrophes such as don’t or traveler’s.
                if prev_ch.isalnum() and next_ch.isalnum():
                    continue
                if idx > open_curly_single + 1 and not prev_ch.isspace():
                    spans.append((open_curly_single, idx + 1))
                open_curly_single = None
    # 5. Straight ASCII single quotes '...' (within the same paragraph; distinguish contractions/apostrophes)
    open_ascii_single: int | None = None
    for idx, ch in enumerate(text):
        if ch == '\n' and idx + 1 < len(text) and text[idx + 1] == '\n':
            open_ascii_single = None
            continue
        if ch == "'":
            prev_ch = text[idx - 1] if idx > 0 else ''
            next_ch = text[idx + 1] if idx + 1 < len(text) else ''
            if open_ascii_single is None:
                if not prev_ch.isalnum() and next_ch and not next_ch.isspace():
                    open_ascii_single = idx
            else:
                if prev_ch.isalnum() and next_ch.isalnum():
                    continue
                if not prev_ch.isspace() and not next_ch.isalnum():
                    if idx > open_ascii_single + 1:
                        spans.append((open_ascii_single, idx + 1))
                    open_ascii_single = None
    spans.sort()
    return spans


def _split_oversized_body_text(
    text: str,
    *,
    max_tokens: int,
    extra_protected_tokens: Sequence[str] = (),
) -> list[str]:
    """Split an oversized body paragraph safely without cutting placeholders, quotations, or callout markers."""
    if estimate_text_tokens(text) <= max_tokens:
        return [text]

    # Collect protected intervals (withheld placeholders, inline quotations, footnote callout markers).
    protected: list[tuple[int, int]] = [
        (m.start(), m.end()) for m in _PLACEHOLDER_ANY_RE.finditer(text)
    ]
    protected.extend(_find_inline_quotation_spans(text))
    protected.extend((m.start(), m.end()) for m in _MD_FOOTNOTE_REF_RE.finditer(text))
    for tok in extra_protected_tokens:
        if tok:
            protected.extend(_find_all_occurrences(text, tok))

    def _inside_protected(pos: int) -> bool:
        return any(s < pos < e for s, e in protected)

    # Collect both sentence boundaries and whitespace boundaries outside protected spans.
    # At each cursor, prefer fitting sentence boundaries first, then fall back to fitting
    # whitespace boundaries so an oversized sentence followed by a short sentence still splits cleanly.
    sentence_points: list[int] = [
        m.end() for m in _SENTENCE_SPLIT_RE.finditer(text) if not _inside_protected(m.end())
    ]
    whitespace_points: list[int] = [
        m.end() for m in re.finditer(r'\s+', text) if not _inside_protected(m.end())
    ]

    pieces: list[str] = []
    cursor = 0
    total_len = len(text)
    while cursor < total_len:
        remaining = text[cursor:]
        if estimate_text_tokens(remaining) <= max_tokens:
            tail = remaining.strip()
            if tail:
                pieces.append(tail)
            break
        best_cut: int | None = None
        for pt in sentence_points:
            if pt <= cursor:
                continue
            cand = text[cursor:pt]
            if estimate_text_tokens(cand) <= max_tokens:
                best_cut = pt
            else:
                break
        if best_cut is None:
            for pt in whitespace_points:
                if pt <= cursor:
                    continue
                cand = text[cursor:pt]
                if estimate_text_tokens(cand) <= max_tokens:
                    best_cut = pt
                else:
                    break
        if best_cut is None:
            # Unbreakable span (for example, one single giant quoted block or token).
            raise ValueError(
                'A single unbreakable paragraph or quotation exceeds the selected model’s chunk limit.'
            )
        piece = text[cursor:best_cut].strip()
        if piece:
            pieces.append(piece)
        cursor = best_cut
    return pieces


def plan_proofread_chunks(
    *,
    prepared_text: str,
    segments: Sequence[Mapping[str, Any]],
    restore_map: Mapping[str, Any] | None,
    draft_format: Literal['docx', 'md', 'txt'],
    raw_bytes: bytes | None = None,
    max_chunk_tokens: int = DEFAULT_MAX_CHUNK_TOKENS,
    original_extracted: str | None = None,
) -> list[ProofreadChunk]:
    """Chunk a prepared draft within token limits without splitting or losing footnotes."""
    if not prepared_text or not prepared_text.strip():
        raise ValueError('The draft has no readable text to proofread.')
    if max_chunk_tokens < MIN_CHUNK_TOKENS:
        raise ValueError(f'max_chunk_tokens must be at least {MIN_CHUNK_TOKENS}.')

    docx_refs = _extract_docx_body_note_refs(raw_bytes) if (draft_format == 'docx' and raw_bytes) else {}
    collision_haystack = (original_extracted or '') + '\n' + prepared_text

    body_units: list[_DraftUnit] = []
    note_units: list[_DraftUnit] = []
    note_lookup: dict[tuple[str, str], _DraftUnit] = {}
    note_id_only_lookup: dict[str, list[tuple[str, str]]] = {}

    body_part_ordinal = 0
    for seg_pos, seg in enumerate(segments, start=1):
        area = str(seg.get('area') or 'body')
        orig_start = int(seg.get('start', 0))
        orig_end = int(seg.get('end', 0))
        w_start, w_end = _map_original_span_to_withheld(orig_start, orig_end, restore_map)
        raw_slice = prepared_text[w_start:w_end]
        w_lead = len(raw_slice) - len(raw_slice.lstrip())
        seg_text = raw_slice.strip()
        if area not in ('footnote', 'endnote'):
            body_part_ordinal += 1
        if not seg_text:
            continue
        loc = str(seg.get('draft_location') or f'Section {seg_pos}')
        raw_nid = seg.get('note_id')
        note_id = str(raw_nid) if raw_nid is not None and str(raw_nid).strip() else None

        if area in ('footnote', 'endnote'):
            effective_nid = note_id or str(seg.get('index') or len(note_units) + 1)
            note_key = (area, effective_nid)
            # Ensure uniqueness if malformed input repeats a note key
            suffix_idx = 2
            while note_key in note_lookup:
                note_key = (area, f'{effective_nid}_{suffix_idx}')
                suffix_idx += 1
            if draft_format == 'md' and note_id:
                formatted_body = f'[^{note_id}]: {seg_text}'
            elif draft_format == 'docx':
                formatted_body = f'[{area.capitalize()} {effective_nid}] {seg_text}'
            else:
                formatted_body = seg_text
            formatted = f'--- {loc} ---\n{formatted_body}'
            tok = estimate_text_tokens(formatted)
            if tok > max_chunk_tokens:
                raise ValueError(
                    f'{loc} ({tok:,} estimated tokens) exceeds the per-chunk token limit ({max_chunk_tokens:,}) '
                    'and cannot be split without breaking footnote integrity.'
                )
            unit = _DraftUnit(
                unit_id=f'note_{len(note_units) + 1}',
                kind='note',
                area=area,
                index=int(seg.get('index') or len(note_units) + 1),
                note_id=effective_nid,
                draft_location=loc,
                formatted_text=formatted,
                token_estimate=tok,
                note_key=note_key,
            )
            note_units.append(unit)
            note_lookup[note_key] = unit
            note_id_only_lookup.setdefault(effective_nid, []).append(note_key)
        else:
            refs: list[tuple[str, str]] = []
            seg_injected_markers: tuple[str, ...] = ()
            marker_to_key: dict[str, tuple[str, str]] = {}
            marked_seg_text = seg_text

            if draft_format == 'docx' and body_part_ordinal in docx_refs:
                positioned_refs = docx_refs[body_part_ordinal]
                insertions: list[tuple[int, int, str, tuple[str, str]]] = []
                for order_idx, (rel_pos, ntype, nid) in enumerate(positioned_refs):
                    mapped_abs = _map_original_point_for_callout(orig_start + rel_pos, restore_map)
                    local_pos = max(0, min(len(seg_text), mapped_abs - (w_start + w_lead)))
                    marker = _choose_docx_callout_marker(ntype, nid, collision_haystack)
                    key = (ntype, nid)
                    insertions.append((local_pos, order_idx, marker, key))
                    if key not in refs:
                        refs.append(key)
                    marker_to_key[marker] = key
                insertions.sort(key=lambda item: (item[0], item[1]))
                out_parts: list[str] = []
                prev_pos = 0
                for ins_pos, _ord, marker, _key in insertions:
                    out_parts.append(seg_text[prev_pos:ins_pos])
                    out_parts.append(marker)
                    prev_pos = ins_pos
                out_parts.append(seg_text[prev_pos:])
                marked_seg_text = ''.join(out_parts)
                seg_injected_markers = tuple(dict.fromkeys(m for _, _, m, _ in insertions))
            elif draft_format == 'md':
                for m in _MD_FOOTNOTE_REF_RE.finditer(seg_text):
                    rid = m.group(1)
                    key = ('footnote', rid)
                    if key not in refs:
                        refs.append(key)
                    marker_to_key[m.group(0)] = key

            pieces = _split_oversized_body_text(
                marked_seg_text,
                max_tokens=max(MIN_CHUNK_TOKENS, max_chunk_tokens - 30),
                extra_protected_tokens=seg_injected_markers,
            )
            assigned_refs: set[tuple[str, str]] = set()
            for p_idx, piece in enumerate(pieces, start=1):
                piece_loc = loc if len(pieces) == 1 else f'{loc} (part {p_idx}/{len(pieces)})'
                formatted = f'--- {piece_loc} ---\n{piece}'
                tok = estimate_text_tokens(formatted)
                if tok > max_chunk_tokens:
                    raise ValueError(
                        f'{piece_loc} exceeds the per-chunk token limit ({max_chunk_tokens:,}).'
                    )
                piece_refs_list: list[tuple[str, str]] = []
                if marker_to_key:
                    for marker, key in marker_to_key.items():
                        if marker in piece and key not in piece_refs_list:
                            piece_refs_list.append(key)
                            assigned_refs.add(key)
                if p_idx == len(pieces):
                    for key in refs:
                        if key not in assigned_refs and key not in piece_refs_list:
                            piece_refs_list.append(key)
                piece_markers = tuple(m for m in seg_injected_markers if m in piece)
                body_units.append(
                    _DraftUnit(
                        unit_id=f'body_{len(body_units) + 1}',
                        kind='body',
                        area=area,
                        index=int(seg.get('index') or body_part_ordinal),
                        note_id=None,
                        draft_location=piece_loc,
                        formatted_text=formatted,
                        token_estimate=tok,
                        referenced_note_keys=tuple(piece_refs_list),
                        injected_callout_markers=piece_markers,
                    )
                )

    if not body_units and not note_units:
        # Fallback if a plain/markdown file had no segments extracted despite non-empty text
        fallback_pieces = _split_oversized_body_text(
            prepared_text.strip(),
            max_tokens=max(MIN_CHUNK_TOKENS, max_chunk_tokens - 30),
        )
        for idx, piece in enumerate(fallback_pieces, start=1):
            formatted = f'--- Body, section {idx} ---\n{piece}'
            body_units.append(
                _DraftUnit(
                    unit_id=f'body_{idx}',
                    kind='body',
                    area='body',
                    index=idx,
                    note_id=None,
                    draft_location=f'Body, section {idx}',
                    formatted_text=formatted,
                    token_estimate=estimate_text_tokens(formatted),
                )
            )

    # Fast single-chunk path when the whole draft (body + all footnotes) fits comfortably.
    total_tokens = sum(u.token_estimate for u in body_units) + sum(u.token_estimate for u in note_units)
    if total_tokens <= max_chunk_tokens:
        all_texts = [u.formatted_text for u in body_units] + [u.formatted_text for u in note_units]
        all_note_keys = tuple(u.note_key for u in note_units if u.note_key is not None)
        all_markers = tuple(dict.fromkeys(m for u in body_units for m in u.injected_callout_markers))
        return [
            ProofreadChunk(
                chunk_index=1,
                total_chunks=1,
                body_unit_ids=tuple(u.unit_id for u in body_units),
                note_keys=all_note_keys,
                text='\n\n'.join(all_texts),
                token_estimate=total_tokens,
                injected_callout_markers=all_markers,
            )
        ]

    # Multi-chunk path: pack body units sequentially, keeping referenced footnotes paired
    # with their referencing body chunk whenever they fit, and placing any remaining
    # footnotes intact in trailing footnote chunk(s). Never split or drop any footnote.
    placed_note_keys: set[tuple[str, str]] = set()
    raw_chunks: list[tuple[list[_DraftUnit], list[tuple[tuple[str, str], _DraftUnit]]]] = []

    cur_body: list[_DraftUnit] = []
    cur_notes: list[tuple[tuple[str, str], _DraftUnit]] = []
    cur_tokens = 0

    def _flush_chunk() -> None:
        nonlocal cur_body, cur_notes, cur_tokens
        if cur_body or cur_notes:
            raw_chunks.append((cur_body, cur_notes))
            cur_body = []
            cur_notes = []
            cur_tokens = 0

    def _resolve_unplaced_notes(keys: Sequence[tuple[str, str]]) -> list[tuple[tuple[str, str], _DraftUnit]]:
        resolved: list[tuple[tuple[str, str], _DraftUnit]] = []
        seen_local: set[tuple[str, str]] = set()
        for ntype, nid in keys:
            cand_keys: list[tuple[str, str]] = []
            if (ntype, nid) in note_lookup:
                cand_keys.append((ntype, nid))
            if nid in note_id_only_lookup:
                for alt_key in note_id_only_lookup[nid]:
                    if alt_key not in cand_keys and (alt_key[0] == ntype or (ntype, nid) not in note_lookup):
                        cand_keys.append(alt_key)
            for ck in cand_keys:
                if ck not in placed_note_keys and ck not in seen_local:
                    seen_local.add(ck)
                    resolved.append((ck, note_lookup[ck]))
        return resolved

    for b_unit in body_units:
        paired_notes = _resolve_unplaced_notes(b_unit.referenced_note_keys)
        paired_tokens = sum(n.token_estimate for _, n in paired_notes)
        needed_with_notes = b_unit.token_estimate + paired_tokens

        if cur_body and (cur_tokens + needed_with_notes > max_chunk_tokens):
            _flush_chunk()

        if cur_tokens + needed_with_notes <= max_chunk_tokens:
            cur_body.append(b_unit)
            cur_tokens += b_unit.token_estimate
            for nk, n_unit in paired_notes:
                cur_notes.append((nk, n_unit))
                placed_note_keys.add(nk)
                cur_tokens += n_unit.token_estimate
        else:
            # Body unit fits on its own; add as many whole paired notes as fit, deferring others to trailing note chunks.
            if cur_body and (cur_tokens + b_unit.token_estimate > max_chunk_tokens):
                _flush_chunk()
            cur_body.append(b_unit)
            cur_tokens += b_unit.token_estimate
            for nk, n_unit in paired_notes:
                if cur_tokens + n_unit.token_estimate <= max_chunk_tokens:
                    cur_notes.append((nk, n_unit))
                    placed_note_keys.add(nk)
                    cur_tokens += n_unit.token_estimate

    _flush_chunk()

    # Place any remaining unplaced footnotes intact in trailing footnote chunk(s).
    remaining_notes = [
        (u.note_key, note_lookup[u.note_key])
        for u in note_units
        if u.note_key is not None and u.note_key in note_lookup and u.note_key not in placed_note_keys
    ]
    if remaining_notes:
        for nk, n_unit in remaining_notes:
            if cur_notes and (cur_tokens + n_unit.token_estimate > max_chunk_tokens):
                _flush_chunk()
            cur_notes.append((nk, n_unit))
            placed_note_keys.add(nk)
            cur_tokens += n_unit.token_estimate
        _flush_chunk()

    # Strict post-condition: zero footnotes lost or duplicated.
    expected_note_keys = list(note_lookup.keys())
    emitted_note_keys = [nk for _, nlist in raw_chunks for nk, _ in nlist]
    if len(emitted_note_keys) != len(expected_note_keys) or set(emitted_note_keys) != set(expected_note_keys):
        raise RuntimeError('Chunk planner failed footnote preservation invariant.')

    total_chunks = len(raw_chunks)
    chunks: list[ProofreadChunk] = []
    for idx, (b_list, n_list) in enumerate(raw_chunks, start=1):
        parts = [u.formatted_text for u in b_list] + [n_unit.formatted_text for _, n_unit in n_list]
        tok_est = sum(u.token_estimate for u in b_list) + sum(n_unit.token_estimate for _, n_unit in n_list)
        chunk_markers = tuple(dict.fromkeys(m for u in b_list for m in u.injected_callout_markers))
        chunks.append(
            ProofreadChunk(
                chunk_index=idx,
                total_chunks=total_chunks,
                body_unit_ids=tuple(u.unit_id for u in b_list),
                note_keys=tuple(nk for nk, _ in n_list),
                text='\n\n'.join(parts),
                token_estimate=tok_est,
                injected_callout_markers=chunk_markers,
            )
        )
    return chunks


def _build_proofread_system_prompt(style_profile: CitationStyleProfile | None) -> str:
    lines = [
        f'You are the Reading Room in-app proofreading assistant (instruction_version={PROOFREAD_INSTRUCTION_VERSION}).',
        'Review the provided draft excerpt carefully and return STRICT JSON matching the required schema.',
        '',
        'Core rules:',
        '1. Mechanics edits (in "edits") cover ONLY spelling, grammar, punctuation, and Turabian/mechanical formatting in the author’s own prose. Never rewrite the author’s argument or voice.',
        '2. NEVER propose any mechanics edit that changes words or punctuation inside direct quotations, blockquotes, or withheld-quotation placeholders such as [Quotation 1, kept on this computer]. Preserve any [Quotation N, kept on this computer] placeholder verbatim if it appears in context or anchor.',
        '3. In every edit, copy "before" verbatim from the draft text (never include the "--- ... ---" section header lines), provide the minimal corrected "after", give a clear "anchor" (for example "Body, paragraph 2" or "Footnote 1"), short surrounding "context", and a brief "note" explaining the mechanical correction.',
        '4. Inline footnote/endnote callout markers such as [^1] or [^endnote-1] in .docx excerpts mark exact Word callout positions so you can check callout placement (in "citation_style_notes") and match notes to quotations; omit synthetic .docx callout markers from mechanics edit "before" and "after" strings.',
        '5. Put substantive observations (clarity, structure, argument flow, transitions) strictly in "substantive_notes" as non-rewriting notes, never in "edits".',
    ]
    if style_profile is not None:
        lines.extend([
            '',
            '6. Citation style review (non-rewriting notes ONLY):',
            style_profile.format_prompt_block(),
            'Place every citation-style observation in "citation_style_notes" with the matching rule_id, anchor, and clear reviewable guidance. Never silently rewrite citations inside "edits".',
        ])
    else:
        lines.append(
            '6. No citation style profile is active for this pass; return an empty list for "citation_style_notes".'
        )
    return '\n'.join(lines)


def _collect_protected_quotation_spans(
    original_extracted: str,
    segments: Sequence[Mapping[str, Any]],
    restore_map: Mapping[str, Any] | None,
) -> list[tuple[int, int, Literal['withheld', 'blockquote', 'inline']]]:
    """Build protected spans where mechanics edits must NEVER alter characters."""
    protected: list[tuple[int, int, Literal['withheld', 'blockquote', 'inline']]] = []

    raw_entries = restore_map.get('entries') if isinstance(restore_map, Mapping) else None
    if isinstance(raw_entries, list):
        for entry in raw_entries:
            if not isinstance(entry, Mapping):
                continue
            ospan = entry.get('original_span')
            if isinstance(ospan, Mapping):
                s = int(ospan.get('start', 0))
                e = int(ospan.get('end', 0))
                if 0 <= s < e:
                    protected.append((s, e, 'withheld'))

    for seg in segments:
        if str(seg.get('area') or '') == 'blockquote':
            s = int(seg.get('start', 0))
            e = int(seg.get('end', 0))
            if 0 <= s < e:
                protected.append((s, e, 'blockquote'))

    for qs, qe in _find_inline_quotation_spans(original_extracted):
        # Protect strictly the interior of the quotation marks (qs + 1 .. qe - 1)
        if qe - qs >= 3:
            protected.append((qs + 1, qe - 1, 'inline'))

    return protected


def _minimal_changed_slice(before: str, after: str) -> tuple[int, int]:
    """Return ``(prefix_len, len(before) - suffix_len)`` marking the changed span in ``before``."""
    lim = min(len(before), len(after))
    pre = 0
    while pre < lim and before[pre] == after[pre]:
        pre += 1
    rem = lim - pre
    suf = 0
    while suf < rem and before[len(before) - 1 - suf] == after[len(after) - 1 - suf]:
        suf += 1
    return pre, len(before) - suf


def _normalize_text_with_map(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Fold smart quotes/apostrophes, Markdown blockquote ``>`` markers, and whitespace runs."""
    out_chars: list[str] = []
    span_map: list[tuple[int, int]] = []
    idx = 0
    total = len(text)
    at_line_start = True
    while idx < total:
        ch = text[idx]
        if ch in ('\n', '\r'):
            ws_start = idx
            while idx < total and (text[idx].isspace() or text[idx] == '\u00a0'):
                idx += 1
            if out_chars and out_chars[-1] != ' ':
                out_chars.append(' ')
                span_map.append((ws_start, idx))
            at_line_start = True
            continue
        if at_line_start and ch == '>':
            idx += 1
            while idx < total and text[idx] in (' ', '\t', '>'):
                idx += 1
            at_line_start = False
            continue
        if ch.isspace() or ch == '\u00a0':
            ws_start = idx
            while idx < total and (text[idx].isspace() or text[idx] == '\u00a0'):
                if text[idx] in ('\n', '\r'):
                    at_line_start = True
                idx += 1
            if out_chars and out_chars[-1] != ' ':
                out_chars.append(' ')
                span_map.append((ws_start, idx))
            continue
        at_line_start = False
        if ch in ('\u2018', '\u2019', '\u2032'):
            mapped = "'"
        elif ch in ('\u201c', '\u201d', '\u2033'):
            mapped = '"'
        else:
            mapped = ch
        out_chars.append(mapped)
        span_map.append((idx, idx + 1))
        idx += 1
    if out_chars and out_chars[-1] == ' ':
        out_chars.pop()
        span_map.pop()
    return ''.join(out_chars), span_map


def _edit_targets_inside_quotation(
    *,
    before: str,
    after: str,
    original_extracted: str,
    protected_spans: Sequence[tuple[int, int, Literal['withheld', 'blockquote', 'inline']]],
) -> bool:
    """Return True if the edit's changed span falls inside any protected quotation or blockquote."""
    if _PLACEHOLDER_ANY_RE.search(before) or _PLACEHOLDER_ANY_RE.search(after):
        return True

    chg_rel_start, chg_rel_end = _minimal_changed_slice(before, after)

    # Check inline quotes directly within ``before`` itself (catches edits even if before was trimmed).
    for qs, qe in _find_inline_quotation_spans(before):
        inner_s = qs + 1
        inner_e = qe - 1
        if inner_s < inner_e:
            if chg_rel_start == chg_rel_end:
                if inner_s <= chg_rel_start <= inner_e:
                    return True
            elif max(chg_rel_start, inner_s) < min(chg_rel_end, inner_e):
                return True

    occurrences = _find_all_occurrences(original_extracted, before)
    if occurrences:
        for occ_start, _occ_end in occurrences:
            abs_chg_start = occ_start + chg_rel_start
            abs_chg_end = occ_start + chg_rel_end
            for ps, pe, _kind in protected_spans:
                if abs_chg_start == abs_chg_end:
                    # Pure insertion inside a protected quotation (inclusive of interior endpoints).
                    if ps <= abs_chg_start <= pe:
                        return True
                else:
                    if max(abs_chg_start, ps) < min(abs_chg_end, pe):
                        return True
        return False

    # Fallback check with normalized smart quotes/whitespace so providers normalizing apostrophes
    # or collapsing newlines inside a blockquote or quotation are still classified as quotation edits.
    norm_before, _ = _normalize_text_with_map(before)
    if not norm_before:
        return False
    norm_after, _ = _normalize_text_with_map(after)
    norm_chg_s, norm_chg_e = _minimal_changed_slice(norm_before, norm_after)
    norm_doc, doc_map = _normalize_text_with_map(original_extracted)
    norm_occurrences = _find_all_occurrences(norm_doc, norm_before)
    for n_occ_start, n_occ_end in norm_occurrences:
        if norm_chg_s == norm_chg_e:
            map_idx = min(len(doc_map) - 1, max(0, n_occ_start + norm_chg_s))
            abs_start = doc_map[map_idx][0]
            abs_end = abs_start
        else:
            s_idx = min(len(doc_map) - 1, max(0, n_occ_start + norm_chg_s))
            e_idx = min(len(doc_map) - 1, max(s_idx, n_occ_start + norm_chg_e - 1))
            abs_start = doc_map[s_idx][0]
            abs_end = doc_map[e_idx][1]
        for ps, pe, _kind in protected_spans:
            if abs_start == abs_end:
                if ps <= abs_start <= pe:
                    return True
            elif max(abs_start, ps) < min(abs_end, pe):
                return True
    return False


def _enforce_studio_proofread_policy(
    lib: Any,
    project_id: str,
    *,
    producer: str = IN_APP_PROOFREAD_PRODUCER,
) -> dict[str, Any]:
    """Enforce ``forbid_all_ai`` and ``forbid_proofreading`` in code and record refusal plainly."""
    project = lib.project(project_id)
    eff = project.get('effective_ai_policy_restrictions') or {}
    sources = project.get('ai_policy_restriction_sources') or {}
    blocked_rule: str | None = None
    if eff.get('forbid_all_ai'):
        blocked_rule = 'forbid_all_ai'
    elif eff.get('forbid_proofreading'):
        blocked_rule = 'forbid_proofreading'
    if blocked_rule is None:
        return project

    source = str(sources.get(blocked_rule) or 'project')
    if source not in ('course', 'project', 'course_and_project'):
        source = 'project'
    rule_desc = RESTRICTION_DESCRIPTIONS.get(blocked_rule, f'Rule {blocked_rule} forbids this action.')
    explanation = (
        f"Blocked in-app AI proofreading because the {_policy_source_phrase(source)} "
        f"enforces '{blocked_rule}': {rule_desc}"
    )

    actor = Actor.agent(IN_APP_PROOFREAD_ACTOR_NAME)
    wr_store = work_record_store(lib)
    recorded_entry: dict[str, Any] | None = None
    with _work_records_writer(lib):
        from .usage_migration import recover_pending_migrations_if_needed_locked

        recover_pending_migrations_if_needed_locked(lib)
        store = load_store(lib)
        raw_proj = _require_project(store, project_id)
        if raw_proj.get('work_record_pending_delete'):
            _flush_pending_delete_locked(lib, store, raw_proj, wr_store)
        elif not raw_proj.get('archived') and raw_proj.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, raw_proj, wr_store)
        if not raw_proj.get('archived'):
            _flush_pending_activities_locked(lib, wr_store, project_id=project_id)
        decorated = _decorate_project(store, raw_proj)
        live_eff = decorated.get('effective_ai_policy_restrictions') or {}
        live_sources = decorated.get('ai_policy_restriction_sources') or {}
        live_rule: str | None = None
        if live_eff.get('forbid_all_ai'):
            live_rule = 'forbid_all_ai'
        elif live_eff.get('forbid_proofreading'):
            live_rule = 'forbid_proofreading'
        if live_rule is None:
            return decorated
        blocked_rule = live_rule
        source = str(live_sources.get(blocked_rule) or 'project')
        if source not in ('course', 'project', 'course_and_project'):
            source = 'project'
        rule_desc = RESTRICTION_DESCRIPTIONS.get(blocked_rule, f'Rule {blocked_rule} forbids this action.')
        explanation = (
            f"Blocked in-app AI proofreading because the {_policy_source_phrase(source)} "
            f"enforces '{blocked_rule}': {rule_desc}"
        )
        if decorated.get('work_record_enabled') and not decorated.get('archived'):
            recorded_entry = record_project_activity(
                lib,
                decorated['id'],
                actor=actor,
                entry_type='agent_policy_refusal',
                category='ai_assistance',
                producer=producer,
                attestation='system_recorded',
                summary=_clip_line(f'Refused studio-proofread under {blocked_rule}: {explanation}', 900),
                details={
                    'cli_command': 'studio-proofread',
                    'surface': 'check_and_proofread_studio',
                    'rule': blocked_rule,
                    'scope': 'project_policy',
                    'policy_source': source,
                    'override_allowed': True,
                },
                require_enabled=False,
                _writer_held=True,
            )

    raise PolicyRefusalError(
        command='studio-proofread',
        rule=blocked_rule,
        scope='project_policy',
        policy_source=source,
        explanation=explanation,
        override_allowed=True,
        override_instructions=_override_instructions(project['id'], blocked_rule, override_allowed=True),
        work_record_recorded=recorded_entry is not None,
        work_record_entry_id=str(recorded_entry['entry_id']) if recorded_entry is not None else None,
    )


def _recheck_live_proofread_chunk_eligibility(
    lib: Any,
    project_id: str,
    wr_store: Any,
    *,
    producer: str = IN_APP_PROOFREAD_PRODUCER,
) -> dict[str, Any]:
    """Re-verify live project policy, archive status, and enabled/verified work record before a chunk."""
    actor = Actor.agent(IN_APP_PROOFREAD_ACTOR_NAME)
    blocked_rule: str | None = None
    source = 'project'
    explanation = ''
    recorded_entry: dict[str, Any] | None = None
    with _work_records_writer(lib):
        from .usage_migration import recover_pending_migrations_if_needed_locked

        recover_pending_migrations_if_needed_locked(lib)
        store = load_store(lib)
        raw_proj = _require_project(store, project_id)
        if raw_proj.get('work_record_pending_delete'):
            _flush_pending_delete_locked(lib, store, raw_proj, wr_store)
        elif not raw_proj.get('archived') and raw_proj.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, raw_proj, wr_store)
        if not raw_proj.get('archived'):
            _flush_pending_activities_locked(lib, wr_store, project_id=project_id)
        decorated = _decorate_project(store, raw_proj)
        live_eff = decorated.get('effective_ai_policy_restrictions') or {}
        live_sources = decorated.get('ai_policy_restriction_sources') or {}
        if live_eff.get('forbid_all_ai'):
            blocked_rule = 'forbid_all_ai'
        elif live_eff.get('forbid_proofreading'):
            blocked_rule = 'forbid_proofreading'
        if blocked_rule is not None:
            source = str(live_sources.get(blocked_rule) or 'project')
            if source not in ('course', 'project', 'course_and_project'):
                source = 'project'
            rule_desc = RESTRICTION_DESCRIPTIONS.get(
                blocked_rule, f'Rule {blocked_rule} forbids this action.'
            )
            explanation = (
                f"Blocked in-app AI proofreading because the {_policy_source_phrase(source)} "
                f"enforces '{blocked_rule}': {rule_desc}"
            )
            if decorated.get('work_record_enabled') and not decorated.get('archived'):
                recorded_entry = record_project_activity(
                    lib,
                    decorated['id'],
                    actor=actor,
                    entry_type='agent_policy_refusal',
                    category='ai_assistance',
                    producer=producer,
                    attestation='system_recorded',
                    summary=_clip_line(f'Refused studio-proofread under {blocked_rule}: {explanation}', 900),
                    details={
                        'cli_command': 'studio-proofread',
                        'surface': 'check_and_proofread_studio',
                        'rule': blocked_rule,
                        'scope': 'project_policy',
                        'policy_source': source,
                        'override_allowed': True,
                    },
                    require_enabled=False,
                    _writer_held=True,
                )
        else:
            live_project = _preflight_project_activity_locked(
                lib,
                project_id,
                wr_store,
                require_enabled=True,
            )
            assert live_project is not None
            return live_project

    raise PolicyRefusalError(
        command='studio-proofread',
        rule=blocked_rule,
        scope='project_policy',
        policy_source=source,
        explanation=explanation,
        override_allowed=True,
        override_instructions=_override_instructions(project_id, blocked_rule, override_allowed=True),
        work_record_recorded=recorded_entry is not None,
        work_record_entry_id=str(recorded_entry['entry_id']) if recorded_entry is not None else None,
    )


def _clean_text_field(raw: Any, *, maximum: int, preserve_whitespace: bool = False) -> str:
    if not isinstance(raw, str):
        return ''
    try:
        _assert_utf8_encodable(raw, 'Provider output')
    except ValueError:
        return ''
    normalized = raw.replace('\r\n', '\n').replace('\r', '\n')
    filtered = ''.join(ch for ch in normalized if ch in ('\n', '\t') or (ord(ch) >= 32 and ord(ch) != 127))
    value = filtered if preserve_whitespace else filtered.strip()
    if len(value) > maximum:
        return value[:maximum]
    return value


def _extract_structured_chunk_output(response: CompletionResponse) -> dict[str, Any]:
    if isinstance(response.structured_data, dict):
        parsed = response.structured_data
    elif response.text and response.text.strip():
        try:
            loaded = loads_strict_json(response.text)
        except ValueError as exc:
            raise ProviderResponseError(
                'The AI provider returned malformed proofreading JSON.',
                provider=response.provider,
                model=response.model,
                usage=response.usage,
            ) from exc
        if not isinstance(loaded, dict):
            raise ProviderResponseError(
                'The AI provider did not return a structured proofreading JSON object.',
                provider=response.provider,
                model=response.model,
                usage=response.usage,
            )
        parsed = loaded
    else:
        raise ProviderResponseError(
            'The AI provider returned an empty proofreading response.',
            provider=response.provider,
            model=response.model,
            usage=response.usage,
        )
    required_top_keys = ('edits', 'substantive_notes', 'citation_style_notes')
    if not all(k in parsed for k in required_top_keys):
        raise ProviderResponseError(
            'The AI provider omitted required proofreading sections (edits, substantive_notes, citation_style_notes).',
            provider=response.provider,
            model=response.model,
            usage=response.usage,
        )
    raw_edits = parsed['edits']
    raw_substantive = parsed['substantive_notes']
    raw_style = parsed['citation_style_notes']
    if not isinstance(raw_edits, list) or not isinstance(raw_substantive, list) or not isinstance(raw_style, list):
        raise ProviderResponseError(
            'The AI provider returned an unexpected proofreading proposal layout.',
            provider=response.provider,
            model=response.model,
            usage=response.usage,
        )
    for item in raw_edits:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get('category'), str)
            or not isinstance(item.get('before'), str)
            or not isinstance(item.get('after'), str)
            or any(k in item and not isinstance(item[k], str) for k in ('anchor', 'context', 'note'))
        ):
            raise ProviderResponseError(
                'The AI provider returned a malformed mechanics edit item.',
                provider=response.provider,
                model=response.model,
                usage=response.usage,
            )
    for item in raw_substantive:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get('comment'), str)
            or any(k in item and not isinstance(item[k], str) for k in ('topic', 'anchor'))
        ):
            raise ProviderResponseError(
                'The AI provider returned a malformed substantive note item.',
                provider=response.provider,
                model=response.model,
                usage=response.usage,
            )
    for item in raw_style:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get('comment'), str)
            or any(k in item and not isinstance(item[k], str) for k in ('rule_id', 'anchor'))
        ):
            raise ProviderResponseError(
                'The AI provider returned a malformed citation-style note item.',
                provider=response.provider,
                model=response.model,
                usage=response.usage,
            )
    return {
        'edits': raw_edits,
        'substantive_notes': raw_substantive,
        'citation_style_notes': raw_style,
    }


def _strip_synthetic_markers(text: str, markers: Sequence[str]) -> str:
    if not markers or not text:
        return text
    result = text
    for marker in sorted(markers, key=len, reverse=True):
        if marker and marker in result:
            result = result.replace(marker, '')
    return result


def _restore_and_filter_proposals(
    *,
    raw_edits: Sequence[Any],
    raw_substantive_notes: Sequence[Any],
    raw_citation_style_notes: Sequence[Any],
    restore_map: Mapping[str, Any] | None,
    original_extracted: str,
    segments: Sequence[Mapping[str, Any]],
    style_profile: CitationStyleProfile | None,
    injected_docx_markers: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, list[str]]:
    """Restore withheld quotations cleanly and drop any edit touching a quotation or ungrounded prose."""
    protected_spans = _collect_protected_quotation_spans(original_extracted, segments, restore_map)
    warnings: list[str] = []
    dropped_quotation_edits = 0
    dropped_unmatched_edits = 0

    def _restore_single_proposal(proposal_obj: dict[str, Any]) -> dict[str, Any]:
        if isinstance(restore_map, Mapping):
            return outgoing_check.restore_withheld_quotations(
                restore_map=restore_map,
                proposals=[proposal_obj],
            )
        return {
            'restored_proposals': [proposal_obj],
            'touches_withheld_quotations': False,
            'altered_placeholders': [],
            'unmatched_placeholders': [],
        }

    final_edits: list[dict[str, Any]] = []
    seen_edit_keys: set[tuple[str, str, str, str]] = set()
    for item in raw_edits:
        if not isinstance(item, Mapping):
            continue
        raw_cat = item.get('category')
        if not isinstance(raw_cat, str) or raw_cat.strip().lower() not in PROOFREAD_CATEGORIES:
            continue
        if not isinstance(item.get('before'), str) or not isinstance(item.get('after'), str):
            continue
        category = raw_cat.strip().lower()
        raw_before = _clean_text_field(item.get('before'), maximum=MAX_EDIT_TEXT, preserve_whitespace=True)
        raw_after = _clean_text_field(item.get('after'), maximum=MAX_EDIT_TEXT, preserve_whitespace=True)
        if not raw_before or raw_before == raw_after:
            continue
        raw_anchor = _clean_text_field(item.get('anchor'), maximum=MAX_EDIT_ANCHOR)
        raw_context = _clean_text_field(item.get('context'), maximum=MAX_EDIT_CONTEXT)
        raw_note = _clean_text_field(item.get('note'), maximum=MAX_EDIT_NOTE)

        candidate = {
            'before': raw_before,
            'after': raw_after,
            'anchor': raw_anchor,
            'context': raw_context,
            'note': raw_note,
        }
        restored = _restore_single_proposal(candidate)
        if (
            restored['touches_withheld_quotations']
            or restored['altered_placeholders']
            or restored['unmatched_placeholders']
        ):
            dropped_quotation_edits += 1
            continue
        restored_item = restored['restored_proposals'][0]
        before = _clean_text_field(restored_item.get('before'), maximum=MAX_EDIT_TEXT, preserve_whitespace=True)
        after = _clean_text_field(restored_item.get('after'), maximum=MAX_EDIT_TEXT, preserve_whitespace=True)
        if injected_docx_markers:
            before = _strip_synthetic_markers(before, injected_docx_markers)
            after = _strip_synthetic_markers(after, injected_docx_markers)
        if not before or before == after:
            continue
        if _edit_targets_inside_quotation(
            before=before,
            after=after,
            original_extracted=original_extracted,
            protected_spans=protected_spans,
        ):
            dropped_quotation_edits += 1
            continue
        if not _find_all_occurrences(original_extracted, before):
            dropped_unmatched_edits += 1
            continue

        anchor = _clean_text_field(restored_item.get('anchor'), maximum=MAX_EDIT_ANCHOR)
        context = _clean_text_field(restored_item.get('context'), maximum=MAX_EDIT_CONTEXT)
        if injected_docx_markers:
            context = _strip_synthetic_markers(context, injected_docx_markers)
        note = _clean_text_field(restored_item.get('note'), maximum=MAX_EDIT_NOTE)

        dedup_key = (category, before, after, anchor)
        if dedup_key in seen_edit_keys:
            continue
        seen_edit_keys.add(dedup_key)
        if len(final_edits) >= MAX_PROOFREAD_EDITS:
            warnings.append(
                f'Mechanics edits were capped at {MAX_PROOFREAD_EDITS}; review and run a follow-up pass for remaining suggestions.'
            )
            break
        final_edits.append({
            'edit_id': f'edit_{len(final_edits) + 1:03d}',
            'category': category,
            'before': before,
            'after': after,
            'anchor': anchor,
            'context': context,
            'note': note,
        })

    if dropped_quotation_edits > 0:
        word = 'proposal' if dropped_quotation_edits == 1 else 'proposals'
        warnings.append(
            f'Filtered {dropped_quotation_edits} AI {word} that attempted to edit inside a quotation or withheld-quotation placeholder.'
        )
    if dropped_unmatched_edits > 0:
        word = 'proposal' if dropped_unmatched_edits == 1 else 'proposals'
        warnings.append(
            f'Filtered {dropped_unmatched_edits} AI {word} whose original wording did not appear verbatim in the draft.'
        )

    final_comments: list[dict[str, Any]] = []
    seen_comment_keys: set[tuple[str, str, str]] = set()

    def _add_comment(
        *,
        comment_text: str,
        anchor_text: str,
        topic_text: str,
        note_kind: Literal['substantive', 'citation_style'],
        style_id: str = '',
        rule_id: str = '',
        rule_title: str = '',
        rule_url: str = '',
    ) -> None:
        if not comment_text:
            return
        dedup = (note_kind, anchor_text, comment_text)
        if dedup in seen_comment_keys:
            return
        seen_comment_keys.add(dedup)
        if len(final_comments) >= MAX_PROOFREAD_COMMENTS:
            return
        entry: dict[str, Any] = {
            'comment_id': f'comment_{len(final_comments) + 1:03d}',
            'comment': comment_text,
            'anchor': anchor_text,
            'topic': topic_text[:120],
            'note_kind': note_kind,
        }
        if style_id:
            entry['style_id'] = style_id
        if rule_id:
            entry['rule_id'] = rule_id
        if rule_title:
            entry['rule_title'] = rule_title
        if rule_url:
            entry['rule_url'] = rule_url
        final_comments.append(entry)

    # Restore citation-style notes first when a style profile is active (always reviewable notes, never silent rewrites).
    if style_profile is not None:
        default_rule_url = (
            style_profile.official_rule_links[0].url
            if style_profile.official_rule_links
            else ''
        )
        for item in raw_citation_style_notes:
            if not isinstance(item, Mapping):
                continue
            raw_comment = _clean_text_field(item.get('comment'), maximum=MAX_COMMENT_TEXT)
            if not raw_comment:
                continue
            raw_anchor = _clean_text_field(item.get('anchor'), maximum=MAX_EDIT_ANCHOR)
            raw_rule_id = _clean_text_field(item.get('rule_id'), maximum=64)
            restored = _restore_single_proposal({'comment': raw_comment, 'anchor': raw_anchor})
            r_obj = restored['restored_proposals'][0]
            comment_body = _clean_text_field(r_obj.get('comment'), maximum=MAX_COMMENT_TEXT)
            anchor_val = _clean_text_field(r_obj.get('anchor'), maximum=MAX_EDIT_ANCHOR)
            rule = style_profile.rule_by_id(raw_rule_id)
            if rule is not None:
                topic = f'{style_profile.short_name}: {rule.title}'
                rule_id = rule.rule_id
                rule_title = rule.title
                rule_url = rule.rule_url or default_rule_url
            else:
                topic = style_profile.name
                rule_id = ''
                rule_title = ''
                rule_url = default_rule_url
            _add_comment(
                comment_text=comment_body,
                anchor_text=anchor_val,
                topic_text=topic,
                note_kind='citation_style',
                style_id=style_profile.id,
                rule_id=rule_id,
                rule_title=rule_title,
                rule_url=rule_url,
            )

    for item in raw_substantive_notes:
        if not isinstance(item, Mapping):
            continue
        raw_comment = _clean_text_field(item.get('comment'), maximum=MAX_COMMENT_TEXT)
        if not raw_comment:
            continue
        raw_anchor = _clean_text_field(item.get('anchor'), maximum=MAX_EDIT_ANCHOR)
        raw_topic = _clean_text_field(item.get('topic'), maximum=120) or 'Substantive note'
        restored = _restore_single_proposal(
            {'comment': raw_comment, 'anchor': raw_anchor, 'topic': raw_topic}
        )
        r_obj = restored['restored_proposals'][0]
        _add_comment(
            comment_text=_clean_text_field(r_obj.get('comment'), maximum=MAX_COMMENT_TEXT),
            anchor_text=_clean_text_field(r_obj.get('anchor'), maximum=MAX_EDIT_ANCHOR),
            topic_text=_clean_text_field(r_obj.get('topic'), maximum=120) or 'Substantive note',
            note_kind='substantive',
        )

    if len(raw_citation_style_notes) + len(raw_substantive_notes) > MAX_PROOFREAD_COMMENTS and len(final_comments) >= MAX_PROOFREAD_COMMENTS:
        warnings.append(f'Reviewable notes were capped at {MAX_PROOFREAD_COMMENTS}.')

    return final_edits, final_comments, dropped_quotation_edits, list(dict.fromkeys(warnings))


def _proofread_pass_fingerprint(
    *,
    filename: str,
    draft_format: str,
    content_sha256: str,
    byte_size: int,
    source_origin: str,
    source_mtime_ns: str,
    level: str,
    citation_style: str,
    note: str,
) -> str:
    payload = json.dumps(
        {
            'filename': filename,
            'draft_format': draft_format,
            'content_sha256': content_sha256,
            'byte_size': byte_size,
            'source_origin': source_origin,
            'source_mtime_ns': source_mtime_ns,
            'level': level,
            'citation_style': citation_style,
            'note': note,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _proofread_checkpoint_key(
    *,
    project_id: str,
    content_sha256: str,
    draft_format: str,
    provider_id: str,
    requested_model: str,
    level: str,
    instruction_version: str,
    citation_style: str,
    prepared_text: str,
    chunks: Sequence[ProofreadChunk],
) -> str:
    payload = json.dumps(
        {
            'v': 1,
            'project_id': project_id,
            'content_sha256': content_sha256,
            'draft_format': draft_format,
            'provider': provider_id,
            'requested_model': requested_model,
            'level': level,
            'instruction_version': instruction_version,
            'citation_style': citation_style,
            'withheld_text_sha256': hashlib.sha256(prepared_text.encode('utf-8')).hexdigest(),
            'chunk_hashes': [
                hashlib.sha256(c.text.encode('utf-8')).hexdigest() for c in chunks
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _checkpoint_paths(lib: Any, checkpoint_key: str) -> tuple[Path, Path]:
    state_dir = Path(lib.state)
    if state_dir.is_symlink():
        raise ValueError('Library state directory must not be a symlink.')
    cp_dir = state_dir / PROOFREAD_CHECKPOINTS_DIRNAME
    if cp_dir.is_symlink():
        raise ValueError('Proofreading checkpoint directory must not be a symlink.')
    cp_path = cp_dir / f'{checkpoint_key}.json'
    if cp_path.is_symlink():
        raise ValueError('Proofreading checkpoint file must not be a symlink.')
    return cp_dir, cp_path


def _empty_proofread_checkpoint(checkpoint_key: str, project_id: str) -> dict[str, Any]:
    return {
        'schema_version': 1,
        'checkpoint_key': checkpoint_key,
        'project_id': project_id,
        'updated_at': now(),
        'outgoing_events_recorded': False,
        'attempts': {},
        'completed_chunks': {},
    }


def _load_proofread_checkpoint(lib: Any, checkpoint_key: str, project_id: str) -> dict[str, Any]:
    """Load private 0o600 partial-chunk checkpoint state if present and valid."""
    _, cp_path = _checkpoint_paths(lib, checkpoint_key)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(cp_path, flags)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT:
            return _empty_proofread_checkpoint(checkpoint_key, project_id)
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise ValueError('Proofreading checkpoint file must not be a symlink.') from None
        return _empty_proofread_checkpoint(checkpoint_key, project_id)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return _empty_proofread_checkpoint(checkpoint_key, project_id)
        with os.fdopen(fd, 'r', encoding='utf-8') as f:
            fd = -1
            raw = json.load(f)
    except (OSError, ValueError):
        return _empty_proofread_checkpoint(checkpoint_key, project_id)
    finally:
        if fd >= 0:
            os.close(fd)
    if (
        not isinstance(raw, dict)
        or raw.get('schema_version') != 1
        or raw.get('checkpoint_key') != checkpoint_key
        or raw.get('project_id') != project_id
        or not isinstance(raw.get('attempts'), dict)
        or not isinstance(raw.get('completed_chunks'), dict)
    ):
        return _empty_proofread_checkpoint(checkpoint_key, project_id)
    return raw


def _save_proofread_checkpoint(lib: Any, checkpoint_key: str, state: dict[str, Any]) -> None:
    """Atomically write private 0o600 partial-chunk checkpoint state inside .library."""
    cp_dir, cp_path = _checkpoint_paths(lib, checkpoint_key)
    cp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if cp_dir.is_symlink():
        raise ValueError('Proofreading checkpoint directory must not be a symlink.')
    os.chmod(cp_dir, 0o700)
    state['updated_at'] = now()
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{checkpoint_key}.', suffix='.tmp', dir=cp_dir)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            fd = -1
            json.dump(state, f, ensure_ascii=False, separators=(',', ':'))
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        if cp_path.is_symlink():
            raise ValueError('Proofreading checkpoint file must not be a symlink.')
        os.replace(tmp_name, cp_path)
        fsync_dir(cp_dir)
    finally:
        if fd >= 0:
            os.close(fd)
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _clear_proofread_checkpoint(lib: Any, checkpoint_key: str) -> None:
    """Remove private partial-chunk checkpoint once the pass commits to the work record."""
    try:
        _, cp_path = _checkpoint_paths(lib, checkpoint_key)
        cp_path.unlink(missing_ok=True)
    except OSError:
        pass


@contextlib.contextmanager
def _acquire_proofread_execution_lock(
    lib: Any,
    checkpoint_key: str,
    *,
    project_id: str,
    request_id: str | None = None,
) -> Iterator[None]:
    """Acquire non-blocking exclusive in-process + cross-process locks for one proofreading pass.

    Lock order is strictly outer-to-inner: optional ``req_*.lock`` -> ``<checkpoint_key>.lock``
    (and only inside this context may callers acquire ``writer(lib.state)``). Raises
    ``ProofreadInProgressError`` (mapped to HTTP 409) immediately if an overlapping request is
    already running so retries can never concurrently execute or double-charge the same chunk.
    """
    state_dir = Path(lib.state)
    if state_dir.is_symlink():
        raise ValueError('Library state directory must not be a symlink.')
    cp_dir = state_dir / PROOFREAD_CHECKPOINTS_DIRNAME
    if cp_dir.is_symlink():
        raise ValueError('Proofreading checkpoint directory must not be a symlink.')
    cp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if cp_dir.is_symlink():
        raise ValueError('Proofreading checkpoint directory must not be a symlink.')
    os.chmod(cp_dir, 0o700)

    resolved_state = str(state_dir.resolve())
    lock_names: list[str] = []
    if request_id is not None:
        lock_names.append(f'req_{stable("prlck", project_id, request_id)}.lock')
    lock_names.append(f'{checkpoint_key}.lock')

    claimed_keys: list[tuple[str, str]] = []
    open_fds: list[int] = []
    try:
        with _ACTIVE_PROOFREAD_LOCKS_GUARD:
            for lname in lock_names:
                key = (resolved_state, lname)
                if key in _ACTIVE_PROOFREAD_LOCKS:
                    raise ProofreadInProgressError(
                        'An in-app proofreading pass for this draft is already running. '
                        'Wait for it to finish before retrying.'
                    )
            for lname in lock_names:
                key = (resolved_state, lname)
                _ACTIVE_PROOFREAD_LOCKS.add(key)
                claimed_keys.append(key)

        open_flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
        for lname in lock_names:
            lpath = cp_dir / lname
            if lpath.is_symlink():
                raise ValueError('Proofreading lock file must not be a symlink.')
            try:
                fd = os.open(lpath, open_flags, 0o600)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.EMLINK):
                    raise ValueError('Proofreading lock file must not be a symlink.') from None
                raise
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError('Proofreading lock file must be an ordinary file.')
                os.fchmod(fd, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise ProofreadInProgressError(
                    'An in-app proofreading pass for this draft is already running. '
                    'Wait for it to finish before retrying.'
                ) from None
            except OSError as exc:
                os.close(fd)
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    raise ProofreadInProgressError(
                        'An in-app proofreading pass for this draft is already running. '
                        'Wait for it to finish before retrying.'
                    ) from None
                raise
            except BaseException:
                os.close(fd)
                raise
            open_fds.append(fd)

        yield
    finally:
        for fd in reversed(open_fds):
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        if claimed_keys:
            with _ACTIVE_PROOFREAD_LOCKS_GUARD:
                for key in claimed_keys:
                    _ACTIVE_PROOFREAD_LOCKS.discard(key)


def _lstat_token(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    return (st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns)


def _stat_token(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def _is_uncacheable_outgoing_state_token(token: tuple[Any, ...]) -> bool:
    index_artifact = token[6] if len(token) > 6 else None
    return isinstance(index_artifact, tuple) and bool(index_artifact) and index_artifact[0] == 'sharded_error'


def _outgoing_permission_and_index_state_token(lib: Any) -> tuple[Any, ...]:
    """Capture a lightweight live fingerprint of AI permissions, active index, and Local only files.

    Always evaluates live Local only permissions fail-closed (via ``ai_permissions.local_only_work_ids``)
    and inspects active index generation metadata plus on-disk source stats without opening SQLite
    or repeating full quotation matching. When this token stays unchanged across chunks in the same
    pass, the prepared draft can be reused safely without re-running ``prepare_outgoing_text``.
    """
    state_dir = Path(lib.state)
    try:
        catalog = lib._catalog()
        restricted_work_ids = ai_permissions.local_only_work_ids(lib, catalog=catalog)
        active = lib._active()
    except (OSError, ValueError) as exc:
        raise outgoing_check.OutgoingCheckPermissionError(
            f'Cannot verify Local only source permissions before sending: {ai_permissions._safe_error_detail(exc)}'
        ) from None

    sorted_restricted = tuple(sorted(restricted_work_ids))
    perm_store_stat = _lstat_token(ai_permissions._store_path(state_dir))
    catalog_stat = _lstat_token(state_dir / 'catalog.json')
    curation_stat = _lstat_token(state_dir / 'curation.jsonl')
    current_stat = _lstat_token(state_dir / 'current.json')

    active_json = json.dumps(active, sort_keys=True) if isinstance(active, Mapping) and active else ''
    index_artifact: Any = None
    if isinstance(active, Mapping) and active:
        gen_root = exact_index.generations_root(lib)
        if exact_index.is_sharded_active(active):
            manifest_rel = active.get('manifest')
            manifest_stat = (
                _lstat_token(gen_root / manifest_rel)
                if isinstance(manifest_rel, str) and manifest_rel
                else None
            )
            try:
                manifest = exact_index.load_active_manifest(lib, active)
                works_map = manifest.get('works') if isinstance(manifest.get('works'), Mapping) else {}
                shard_entries: list[tuple[str, str, tuple[int, int, int, int] | None]] = []
                for wid in sorted_restricted:
                    entry = works_map.get(wid) if isinstance(works_map, Mapping) else None
                    if isinstance(entry, Mapping):
                        shard_rel = entry.get('shard_file')
                        work_sig = str(entry.get('work_signature') or '')
                        shard_stat = (
                            _lstat_token(gen_root / shard_rel)
                            if isinstance(shard_rel, str) and shard_rel
                            else None
                        )
                        shard_entries.append((wid, work_sig, shard_stat))
                    else:
                        shard_entries.append((wid, '', None))
                index_artifact = ('sharded', manifest_stat, tuple(shard_entries))
            except (OSError, ValueError) as exc:
                index_artifact = ('sharded_error', manifest_stat, type(exc).__name__)
        else:
            db_rel = active.get('database')
            if isinstance(db_rel, str) and db_rel:
                db_path = gen_root / db_rel
                index_artifact = (
                    'monolithic',
                    _lstat_token(db_path),
                    _lstat_token(Path(f'{db_path}-wal')),
                )
            else:
                index_artifact = ('monolithic_missing', None, None)

    restricted_set = frozenset(sorted_restricted)
    restricted_files: list[tuple[str, str, str, tuple[int, int, int] | None]] = []
    raw_files = catalog.get('files') if isinstance(catalog, Mapping) else None
    if isinstance(raw_files, Mapping) and restricted_set:
        for fid, frec in raw_files.items():
            if not isinstance(frec, Mapping):
                continue
            wid = frec.get('work_id')
            if not isinstance(wid, str) or wid not in restricted_set:
                continue
            fpath = frec.get('path')
            fpath_str = str(fpath) if isinstance(fpath, str) else ''
            fstat = _stat_token(Path(fpath_str)) if fpath_str else None
            restricted_files.append((wid, str(fid), fpath_str, fstat))
    restricted_files.sort()

    return (
        sorted_restricted,
        perm_store_stat,
        catalog_stat,
        curation_stat,
        current_stat,
        active_json,
        index_artifact,
        tuple(restricted_files),
    )


def _recheck_live_outgoing_permissions(
    lib: Any,
    *,
    raw_bytes: bytes,
    ogc_fmt: str,
    clean_name: str,
    project_id: str,
    initial_withheld_sha256: str,
    initial_unindexed_local_only: int,
    initial_stale_local_only: int,
    initial_index_available: bool,
    initial_incomplete: bool,
    verified_state_token: tuple[Any, ...] | None = None,
) -> tuple[list[str], tuple[Any, ...] | None]:
    """Re-verify live Local only permissions and outgoing withholding right before sending a chunk.

    Always evaluates live Local only permissions and active index/source metadata first. Reuses
    the already-prepared draft when permissions and index state are unchanged; repeats full
    ``prepare_outgoing_text`` and fails closed with ``OutgoingCheckPermissionError`` (HTTP 409)
    whenever permissions or index coverage changed in a way that alters the sanitized draft text
    or leaves a newly restricted Local only source unchecked.
    """
    live_token = _outgoing_permission_and_index_state_token(lib)
    if (
        verified_state_token is not None
        and not _is_uncacheable_outgoing_state_token(live_token)
        and live_token == verified_state_token
    ):
        return [], verified_state_token

    live_prepared = outgoing_check.prepare_outgoing_text(
        lib,
        raw_bytes=raw_bytes,
        fmt=ogc_fmt,
        filename=clean_name,
        input_kind='draft',
        decision='withhold',
        project_id=project_id,
        record_events=False,
        request_id=None,
        producer=IN_APP_PROOFREAD_PRODUCER,
    )
    if not live_prepared.get('ready_to_send') or live_prepared.get('allow_send_anyway') is not False:
        raise outgoing_check.OutgoingCheckPermissionError(
            'Source AI processing permissions or local index coverage changed while this proofreading '
            'pass was running. Retry the proofreading pass so updated Local only protections apply.'
        )
    live_text = str(live_prepared.get('prepared_text') or '')
    live_sha = hashlib.sha256(live_text.encode('utf-8')).hexdigest()
    live_check = live_prepared.get('check') if isinstance(live_prepared.get('check'), Mapping) else {}
    live_cov = live_check.get('coverage') if isinstance(live_check.get('coverage'), Mapping) else {}
    live_unindexed = int(live_cov.get('unindexed_local_only_work_count') or 0)
    live_stale = int(live_cov.get('stale_local_only_work_count') or 0)
    live_index_avail = bool(live_cov.get('index_available', True))
    live_incomplete = bool(live_cov.get('incomplete', False))
    if (
        live_sha != initial_withheld_sha256
        or live_unindexed > initial_unindexed_local_only
        or live_stale > initial_stale_local_only
        or (initial_index_available and not live_index_avail)
        or (not initial_incomplete and live_incomplete)
    ):
        raise outgoing_check.OutgoingCheckPermissionError(
            'Source AI processing permissions changed while this proofreading pass was running. '
            'Retry the proofreading pass so the updated Local only protections apply across the draft.'
        )
    extra_warnings: list[str] = []
    for raw_w in list(live_cov.get('warnings') or []) + list(live_check.get('warnings') or []):
        if isinstance(raw_w, str) and raw_w.strip() and raw_w not in extra_warnings:
            extra_warnings.append(raw_w)
    token_after = _outgoing_permission_and_index_state_token(lib)
    next_verified = (
        token_after
        if token_after == live_token and not _is_uncacheable_outgoing_state_token(token_after)
        else None
    )
    return extra_warnings, next_verified


def _sanitize_persisted_pass_warnings(warnings: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    for raw_w in warnings:
        if not isinstance(raw_w, str):
            continue
        item = _clip_line(raw_w, MAX_PERSISTED_WARNING_CHARS)
        if item and item not in cleaned:
            cleaned.append(item)
            if len(cleaned) >= MAX_PERSISTED_PASS_WARNINGS:
                break
    return cleaned


def _resolve_optional_gate_override(
    lib: Any,
    explicit_gate: Callable[
        [dict[str, Any], dict[str, Any], CompletionRequest, Callable[[], CompletionResponse]],
        CompletionResponse,
    ]
    | None,
) -> Callable[
    [dict[str, Any], dict[str, Any], CompletionRequest, Callable[[], CompletionResponse]],
    CompletionResponse,
] | None:
    """Return an explicit or test-injected budget gate override, or None for default AssistantBudget."""
    if explicit_gate is not None:
        return explicit_gate
    injected = getattr(lib, '_assistant_budget_gate', None)
    if callable(injected):
        return injected
    return None


def run_studio_proofread_pass(
    lib: Any,
    project_id: str,
    *,
    draft_source: str = 'upload',
    raw_bytes: bytes | None = None,
    filename: str = '',
    draft_format: str | None = None,
    download_filename: str | None = None,
    expected_mtime_ns: int | str | None = None,
    expected_size: int | str | None = None,
    level: str | None = DEFAULT_PROOFREAD_LEVEL,
    note: str = '',
    request_id: str | None = None,
    keychain: KeychainBackend | None = None,
    adapter: ProviderAdapter | None = None,
    budget_gate: Callable[
        [dict[str, Any], dict[str, Any], CompletionRequest, Callable[[], CompletionResponse]],
        CompletionResponse,
    ]
    | None = None,
    max_chunk_tokens: int | None = None,
) -> dict[str, Any]:
    """Run an in-app AI proofreading pass from Check & Proofread Studio."""
    clean_pid = validate_identifier(project_id, 'project')
    resolved_level = _normalize_proofread_level(level)
    cleaned_note = validate_multiline(
        '' if note is None else note,
        'Proofreading pass note',
        maximum=MAX_NOTE,
        required=False,
    )
    cleaned_req_id: str | None = None
    if request_id is not None and str(request_id).strip():
        cleaned_req_id = validate_identifier(str(request_id).strip(), 'request')
    if draft_source not in ('upload', 'downloads'):
        raise ValueError('Choose a valid draft source (upload or downloads).')

    # 1. Code-enforced policy check FIRST (forbid_all_ai / forbid_proofreading).
    project = _enforce_studio_proofread_policy(lib, clean_pid, producer=IN_APP_PROOFREAD_PRODUCER)
    if project.get('archived'):
        raise ValueError('In-app proofreading cannot run on an archived project.')

    active_style_id = str(project.get('effective_citation_style') or project.get('citation_style') or '').strip()
    style_profile = get_citation_style_profile(active_style_id) if active_style_id else None

    # 2. Validate draft metadata and load bytes outside the writer lock.
    snap_entry_id = (
        stable('wre_prsnap', clean_pid, cleaned_req_id)
        if cleaned_req_id is not None
        else None
    )
    payload_bytes: bytes | None = None
    sha256_hex: str | None = None
    extracted_draft: ExtractedDraft | None = None
    resolved_mtime_ns_str = ''
    file_fmt: Literal['docx', 'md', 'txt']
    clean_name: str
    deferred_downloads_error: Exception | None = None
    parsed_expected_mtime_ns = _parse_optional_nonneg_int(expected_mtime_ns, 'expected_mtime_ns')
    parsed_expected_size = _parse_optional_nonneg_int(expected_size, 'expected_size')

    if draft_source == 'downloads':
        if not isinstance(download_filename, str) or not download_filename.strip():
            raise ValueError('Select a draft from Downloads before proofreading.')
        clean_name, file_fmt = validate_studio_filename(
            download_filename,
            allowed_extensions=DOWNLOADS_DRAFT_EXTENSIONS,
            preserve_whitespace=True,
        )
        try:
            payload_bytes, sha256_hex, dl_fmt, clean_name, _, resolved_mtime_ns_str = read_downloads_draft(
                lib,
                clean_name,
                expected_mtime_ns=expected_mtime_ns,
                expected_size=expected_size,
            )
            file_fmt = dl_fmt
            extracted_draft = extract_draft_text(payload_bytes, file_fmt)
        except (DownloadsNotFoundError, DraftChangedError, DownloadsPermissionError) as exc:
            if snap_entry_id is None:
                raise
            deferred_downloads_error = exc
    else:
        payload_bytes, sha256_hex, file_fmt, clean_name = _resolve_uploaded_draft(
            raw_bytes=raw_bytes,
            filename=filename,
            draft_format=draft_format,
        )
        extracted_draft = extract_draft_text(payload_bytes, file_fmt)

    request_fingerprint: str | None = None
    if cleaned_req_id is not None and payload_bytes is not None and sha256_hex is not None:
        request_fingerprint = _proofread_pass_fingerprint(
            filename=clean_name,
            draft_format=file_fmt,
            content_sha256=sha256_hex,
            byte_size=len(payload_bytes),
            source_origin=draft_source,
            source_mtime_ns=resolved_mtime_ns_str if draft_source == 'downloads' else '',
            level=resolved_level,
            citation_style=active_style_id,
            note=cleaned_note,
        )

    wr_store = work_record_store(lib)

    def _lookup_replayed_pass_if_committed() -> dict[str, Any] | None:
        if snap_entry_id is None:
            return None
        with _work_records_writer(lib):
            from .usage_migration import recover_pending_migrations_if_needed_locked

            recover_pending_migrations_if_needed_locked(lib)
            store = load_store(lib)
            raw_project = _require_project(store, clean_pid)
            if raw_project.get('work_record_pending_delete'):
                _flush_pending_delete_locked(lib, store, raw_project, wr_store)
            elif not raw_project.get('archived') and raw_project.get('work_record_pending_event'):
                _flush_pending_governance_locked(lib, store, raw_project, wr_store)
            if not raw_project.get('archived'):
                _flush_pending_activities_locked(lib, wr_store, project_id=clean_pid)
            existing_entry = _find_committed_entry_locked(wr_store, clean_pid, snap_entry_id)
            if existing_entry is None:
                return None
            existing_details = existing_entry.get('details')
            if (
                existing_entry.get('entry_type') != 'draft_snapshot'
                or not isinstance(existing_details, dict)
                or not isinstance(existing_details.get('pass_id'), str)
            ):
                raise ValueError('That request_id was already used for a different proofreading pass.')
            if (
                draft_source == 'downloads'
                and parsed_expected_mtime_ns is not None
                and existing_details.get('source_mtime_ns') != str(parsed_expected_mtime_ns)
            ):
                raise ValueError('That request_id was already used for a different proofreading pass.')
            saved_fp = existing_details.get('request_fingerprint')
            if request_fingerprint is not None and isinstance(saved_fp, str) and saved_fp:
                if saved_fp != request_fingerprint:
                    raise ValueError('That request_id was already used for a different proofreading pass.')
            elif (
                existing_details.get('filename') != clean_name
                or existing_details.get('draft_format') != file_fmt
                or existing_details.get('source_origin', '') != draft_source
                or existing_details.get('level', '') != resolved_level
                or (parsed_expected_size is not None and existing_details.get('byte_size') != parsed_expected_size)
                or (sha256_hex is not None and existing_details.get('content_sha256') != sha256_hex)
            ):
                raise ValueError('That request_id was already used for a different proofreading pass.')
            replayed_pass_id = existing_details['pass_id']
            wr_state = _extract_work_record_studio_state(lib, clean_pid)
            replayed_pass = next(
                (p for p in wr_state['proofreading_passes'] if p.get('pass_id') == replayed_pass_id),
                None,
            )
            if replayed_pass is None:
                raise ValueError('Could not reload the previously recorded proofreading pass.')
            persisted_warnings = [
                str(w) for w in (replayed_pass.get('warnings') or []) if isinstance(w, str) and w.strip()
            ]
            return {
                'ok': True,
                'replayed': True,
                'refresh_failed': False,
                'message': f'Proofreading pass {replayed_pass_id} for “{clean_name}” was already recorded.',
                'pass_id': replayed_pass_id,
                'proofread_pass': replayed_pass,
                'withheld_quotation_count': int(replayed_pass.get('withheld_quotation_count') or 0),
                'dropped_quotation_edits_count': int(replayed_pass.get('dropped_quotation_edits_count') or 0),
                'chunk_count': int(replayed_pass.get('chunk_count') or 1),
                'warnings': persisted_warnings,
                'token_usage': replayed_pass.get('token_usage') or TokenUsage().to_dict(),
                'cost_usd': str(replayed_pass.get('cost_usd') or ''),
                'draft_snapshots': wr_state['draft_snapshots'],
                'proofreading_passes': wr_state['proofreading_passes'],
            }

    # 3. Check idempotent replay & require enabled, verified Project work record (ADR 0021)
    # BEFORE touching provider credentials, outgoing-check events, or spending budget.
    replayed_result = _lookup_replayed_pass_if_committed()
    if replayed_result is not None:
        return replayed_result

    with _work_records_writer(lib):
        from .usage_migration import recover_pending_migrations_if_needed_locked

        recover_pending_migrations_if_needed_locked(lib)
        if deferred_downloads_error is not None:
            raise deferred_downloads_error
        _preflight_project_activity_locked(
            lib,
            clean_pid,
            wr_store,
            require_enabled=True,
        )

    assert payload_bytes is not None
    assert sha256_hex is not None
    assert extracted_draft is not None

    # 4. Verify assistant consent, credentials, and model for the requested level (Careful default).
    cfg, active_model, _secret = require_assistant_allowed(
        lib,
        keychain=keychain,
        level=resolved_level,
    )
    provider_id = str(cfg['provider'])
    requested_model = str(active_model['model_id'])
    chunk_token_limit, max_output_tokens = _resolve_chunk_token_limit(
        provider_id,
        active_model,
        max_chunk_tokens=max_chunk_tokens,
    )

    # 5. Run local outgoing-text check and automatically apply Withheld quotations.
    # Never allows a "send anyway" bypass; fails closed on corrupt permissions or safety limits.
    # Defer recording outgoing_text_withheld events until at least one chunk is actually
    # dispatched so pre-send budget/consent refusals never leave spurious "before sending" rows.
    ogc_fmt = 'markdown' if file_fmt == 'md' else file_fmt
    ogc_req_id = stable('stogc', clean_pid, cleaned_req_id) if cleaned_req_id else None
    initial_state_before = _outgoing_permission_and_index_state_token(lib)
    prepared = outgoing_check.prepare_outgoing_text(
        lib,
        raw_bytes=payload_bytes,
        fmt=ogc_fmt,
        filename=clean_name,
        input_kind='draft',
        decision='withhold',
        project_id=clean_pid,
        record_events=False,
        request_id=ogc_req_id,
        producer=IN_APP_PROOFREAD_PRODUCER,
    )
    initial_state_after = _outgoing_permission_and_index_state_token(lib)
    verified_outgoing_state_token: tuple[Any, ...] | None = (
        initial_state_after
        if initial_state_after == initial_state_before
        and not _is_uncacheable_outgoing_state_token(initial_state_after)
        else None
    )
    if not prepared.get('ready_to_send') or prepared.get('allow_send_anyway') is not False:
        raise outgoing_check.OutgoingCheckError(
            'Outgoing-text check could not safely prepare this draft for external proofreading.'
        )
    prepared_text = str(prepared['prepared_text'] or '')
    restore_map = prepared['restore_map']
    withheld_count = int(prepared.get('withheld_count') or 0)
    check_info = prepared['check']
    original_extracted = str(check_info.get('extracted_text') or '')
    outgoing_segments = list(check_info.get('segments') or [])
    outgoing_matches = list(check_info.get('matches') or [])
    outgoing_events = list(prepared.get('events') or [])
    coverage_info = check_info.get('coverage') if isinstance(check_info.get('coverage'), Mapping) else {}
    initial_withheld_sha256 = hashlib.sha256(prepared_text.encode('utf-8')).hexdigest()
    initial_unindexed_local_only = int(coverage_info.get('unindexed_local_only_work_count') or 0)
    initial_stale_local_only = int(coverage_info.get('stale_local_only_work_count') or 0)
    initial_index_available = bool(coverage_info.get('index_available', True))
    initial_incomplete = bool(coverage_info.get('incomplete', False))
    warnings: list[str] = []
    for raw_w in list(coverage_info.get('warnings') or []) + list(check_info.get('warnings') or []):
        if isinstance(raw_w, str) and raw_w.strip() and raw_w not in warnings:
            warnings.append(raw_w)

    # 6. Plan chunks preserving every footnote intact (zero split/dropped footnotes).
    chunks = plan_proofread_chunks(
        prepared_text=prepared_text,
        segments=outgoing_segments,
        restore_map=restore_map,
        draft_format=file_fmt,
        raw_bytes=payload_bytes,
        max_chunk_tokens=chunk_token_limit,
        original_extracted=original_extracted,
    )
    all_injected_docx_markers = tuple(
        dict.fromkeys(m for c in chunks for m in c.injected_callout_markers)
    )

    # 7. Dispatch each chunk under an exclusive per-pass/per-request execution lock,
    # persisting completed chunk results privately (0o600) so retries never run concurrently
    # or double-charge, and re-verifying live policy + Local only permissions before every chunk.
    system_prompt = _build_proofread_system_prompt(style_profile)
    schema = StructuredOutputSchema(
        name='reading_room_proofread_pass',
        schema=PROOFREAD_RESPONSE_SCHEMA,
        description='Structured mechanics edits, substantive notes, and citation-style notes.',
    )

    checkpoint_key = _proofread_checkpoint_key(
        project_id=clean_pid,
        content_sha256=sha256_hex,
        draft_format=file_fmt,
        provider_id=provider_id,
        requested_model=requested_model,
        level=resolved_level,
        instruction_version=PROOFREAD_INSTRUCTION_VERSION,
        citation_style=active_style_id,
        prepared_text=prepared_text,
        chunks=chunks,
    )

    with _acquire_proofread_execution_lock(
        lib,
        checkpoint_key,
        project_id=clean_pid,
        request_id=cleaned_req_id,
    ):
        # Re-check committed replay once the exclusive execution lock is held so a retry
        # arriving immediately after a sibling commits replays cleanly with zero charges.
        replayed_under_lock = _lookup_replayed_pass_if_committed()
        if replayed_under_lock is not None:
            return replayed_under_lock

        checkpoint_state = _load_proofread_checkpoint(lib, checkpoint_key, clean_pid)

        all_raw_edits: list[Any] = []
        all_raw_substantive: list[Any] = []
        all_raw_style_notes: list[Any] = []
        total_in = 0
        total_out = 0
        total_tok = 0
        total_cached = 0
        total_reasoning = 0
        usage_complete = True
        reported_model = requested_model
        base_req_key = cleaned_req_id or uid('prreq')
        dispatched_any_chunk = False
        resumed_chunk_count = 0
        settled_cost_total = Decimal('0')
        saw_settled_cost = False
        gate_override = _resolve_optional_gate_override(lib, budget_gate)

        def _record_outgoing_events_if_needed() -> None:
            if checkpoint_state.get('outgoing_events_recorded'):
                return
            if not outgoing_events or not outgoing_matches:
                return
            for ev in outgoing_events:
                ev_type = str(ev.get('event_type') or '')
                ev_details = ev.get('details') if isinstance(ev.get('details'), dict) else {}
                ev_req_id = (
                    stable('ogcreq', ogc_req_id, ev_type)
                    if ogc_req_id is not None
                    else None
                )
                outgoing_check.record_outgoing_check_event(
                    lib,
                    clean_pid,
                    event_type=ev_type,
                    check_id=str(ev_details.get('check_id') or check_info.get('check_id') or ''),
                    input_kind=str(ev_details.get('input_kind') or 'draft'),
                    matches=outgoing_matches,
                    total_match_count=int(ev_details.get('match_count') or len(outgoing_matches)),
                    handled_count=ev_details.get('handled_count'),
                    matches_truncated=bool(ev_details.get('matches_truncated', False)),
                    draft_name=str(check_info.get('draft_name') or clean_name),
                    request_id=ev_req_id,
                    producer=IN_APP_PROOFREAD_PRODUCER,
                    _fingerprint_extra={'resolution_mode': 'withhold'},
                )
            checkpoint_state['outgoing_events_recorded'] = True

        try:
            for chunk in chunks:
                c_key = str(chunk.chunk_index)
                cached = checkpoint_state['completed_chunks'].get(c_key)
                if isinstance(cached, dict) and isinstance(cached.get('edits'), list):
                    all_raw_edits.extend(cached.get('edits') or [])
                    all_raw_substantive.extend(cached.get('substantive_notes') or [])
                    all_raw_style_notes.extend(cached.get('citation_style_notes') or [])
                    c_model = str(cached.get('reported_model') or '').strip()
                    if c_model:
                        reported_model = c_model
                    c_usage = cached.get('usage') if isinstance(cached.get('usage'), dict) else {}
                    total_in += int(c_usage.get('input_tokens') or 0)
                    total_out += int(c_usage.get('output_tokens') or 0)
                    total_tok += int(c_usage.get('total_tokens') or 0)
                    total_cached += int(c_usage.get('cached_input_tokens') or 0)
                    total_reasoning += int(c_usage.get('reasoning_tokens') or 0)
                    if c_usage.get('complete') is False:
                        usage_complete = False
                    c_cost = str(cached.get('cost_usd') or '').strip()
                    if c_cost:
                        try:
                            settled_cost_total += Decimal(c_cost)
                            saw_settled_cost = True
                        except (InvalidOperation, ValueError):
                            pass
                    dispatched_any_chunk = True
                    resumed_chunk_count += 1
                    continue

                # Re-verify live project policy, archive status, and enabled/verified work record
                # AND live source AI processing permissions before every paid chunk dispatch.
                _recheck_live_proofread_chunk_eligibility(
                    lib,
                    clean_pid,
                    wr_store,
                    producer=IN_APP_PROOFREAD_PRODUCER,
                )
                live_perm_warnings, verified_outgoing_state_token = _recheck_live_outgoing_permissions(
                    lib,
                    raw_bytes=payload_bytes,
                    ogc_fmt=ogc_fmt,
                    clean_name=clean_name,
                    project_id=clean_pid,
                    initial_withheld_sha256=initial_withheld_sha256,
                    initial_unindexed_local_only=initial_unindexed_local_only,
                    initial_stale_local_only=initial_stale_local_only,
                    initial_index_available=initial_index_available,
                    initial_incomplete=initial_incomplete,
                    verified_state_token=verified_outgoing_state_token,
                )
                for lw in live_perm_warnings:
                    if lw not in warnings:
                        warnings.append(lw)

                attempt_num = int(checkpoint_state['attempts'].get(c_key, 0)) + 1
                checkpoint_state['attempts'][c_key] = attempt_num
                _save_proofread_checkpoint(lib, checkpoint_key, checkpoint_state)

                chunk_req_id = stable(
                    'prchk',
                    clean_pid,
                    checkpoint_key[:24],
                    base_req_key,
                    c_key,
                    str(attempt_num),
                )
                chunk_settled_cost = Decimal('0')
                chunk_saw_settled = False

                def _on_chunk_budget_event(ev: dict[str, Any]) -> None:
                    nonlocal dispatched_any_chunk, settled_cost_total, saw_settled_cost
                    nonlocal chunk_settled_cost, chunk_saw_settled
                    kind = ev.get('event')
                    if kind in ('settled', 'uncertain'):
                        dispatched_any_chunk = True
                    if kind == 'settled':
                        sett = ev.get('settlement')
                        if isinstance(sett, dict) and isinstance(sett.get('dollars'), str):
                            try:
                                amt = Decimal(sett['dollars'])
                                settled_cost_total += amt
                                chunk_settled_cost += amt
                                saw_settled_cost = True
                                chunk_saw_settled = True
                            except (InvalidOperation, ValueError):
                                pass

                # Never send unchecked local filenames to the external provider; keep clean_name local only.
                user_header = (
                    f'Draft excerpt (chunk {chunk.chunk_index} of {chunk.total_chunks}, .{file_fmt} format).\n'
                    f'Withheld Local only quotations in draft: {withheld_count}.\n'
                    'Review the following draft text carefully and return structured JSON proposals.\n\n'
                )
                completion_req = CompletionRequest(
                    model=requested_model,
                    messages=(ChatMessage(role='user', content=user_header + chunk.text),),
                    system_prompt=system_prompt,
                    tools=(),
                    structured_output=schema,
                    max_output_tokens=max_output_tokens,
                )
                response = complete_assistant_request(
                    lib,
                    completion_req,
                    keychain=keychain,
                    adapter=adapter,
                    budget_gate=gate_override,
                    request_id=chunk_req_id,
                    on_budget_event=_on_chunk_budget_event,
                    level=resolved_level,
                )
                dispatched_any_chunk = True
                chunk_reported_model = reported_model
                if response.model and response.model.strip():
                    reported_model = response.model.strip()
                    chunk_reported_model = reported_model
                if response.refusal:
                    raise ProviderResponseError(
                        f'The AI provider declined to proofread this draft: {response.refusal}',
                        provider=response.provider,
                        model=reported_model,
                        usage=response.usage,
                    )
                chunk_data = _extract_structured_chunk_output(response)
                all_raw_edits.extend(chunk_data['edits'])
                all_raw_substantive.extend(chunk_data['substantive_notes'])
                all_raw_style_notes.extend(chunk_data['citation_style_notes'])

                u = response.usage
                total_in += u.input_tokens
                total_out += u.output_tokens
                total_tok += u.total_tokens
                total_cached += u.cached_input_tokens
                total_reasoning += u.reasoning_tokens
                if not u.complete:
                    usage_complete = False

                _record_outgoing_events_if_needed()
                checkpoint_state['completed_chunks'][c_key] = {
                    'edits': chunk_data['edits'],
                    'substantive_notes': chunk_data['substantive_notes'],
                    'citation_style_notes': chunk_data['citation_style_notes'],
                    'usage': u.to_dict(),
                    'reported_model': chunk_reported_model,
                    'cost_usd': format(chunk_settled_cost, 'f') if chunk_saw_settled else '',
                }
                _save_proofread_checkpoint(lib, checkpoint_key, checkpoint_state)
        except Exception:
            if dispatched_any_chunk and not checkpoint_state.get('outgoing_events_recorded'):
                try:
                    _record_outgoing_events_if_needed()
                    _save_proofread_checkpoint(lib, checkpoint_key, checkpoint_state)
                except Exception:
                    pass
            raise

        if dispatched_any_chunk:
            _record_outgoing_events_if_needed()
        if resumed_chunk_count > 0:
            word = 'chunk' if resumed_chunk_count == 1 else 'chunks'
            warnings.append(
                f'Resumed {resumed_chunk_count} previously completed {word} from saved local progress without re-charging.'
            )

        aggregate_usage = TokenUsage(
            input_tokens=total_in,
            output_tokens=total_out,
            total_tokens=max(total_tok, total_in + total_out),
            cached_input_tokens=total_cached,
            reasoning_tokens=total_reasoning,
            complete=usage_complete,
        ).to_dict()
        settled_cost_usd = (
            format(settled_cost_total.quantize(Decimal('0.0001')), 'f')
            if saw_settled_cost
            else ''
        )

        # 8. Restore withheld quotation placeholders & deterministically filter edits inside quotations.
        edits, comments, dropped_quotation_edits, filter_warnings = _restore_and_filter_proposals(
            raw_edits=all_raw_edits,
            raw_substantive_notes=all_raw_substantive,
            raw_citation_style_notes=all_raw_style_notes,
            restore_map=restore_map,
            original_extracted=original_extracted,
            segments=outgoing_segments,
            style_profile=style_profile,
            injected_docx_markers=all_injected_docx_markers,
        )
        warnings.extend(filter_warnings)
        warnings = _sanitize_persisted_pass_warnings(warnings)

        # 9. Persist draft snapshot + AI revision entries atomically inside the work record.
        pass_id = (
            stable('prpass', clean_pid, cleaned_req_id)
            if cleaned_req_id is not None
            else uid('prpass')
        )
        author_actor = Actor.user()
        assistant_actor = Actor.agent(IN_APP_PROOFREAD_ACTOR_NAME)

        with _work_records_writer(lib):
            from .usage_migration import recover_pending_migrations_if_needed_locked

            recover_pending_migrations_if_needed_locked(lib)
            live_project = _preflight_project_activity_locked(
                lib,
                clean_pid,
                wr_store,
                require_enabled=True,
            )
            assert live_project is not None
            _recheck_proofread_policy_locked(
                lib,
                live_project,
                actor=assistant_actor,
                command_name='studio-proofread',
                producer=IN_APP_PROOFREAD_PRODUCER,
            )

            archived = wr_store.archive_draft_snapshot_bytes(
                payload_bytes,
                draft_format=file_fmt,
                filename=clean_name,
                source_path=f'studio:{draft_source}',
                extracted=extracted_draft,
            )
            snap = archived['snapshot']
            wr_store.record_draft_capture(live_project['id'], snap)

            captured_at = str(snap['archived_at'])
            snapshot_date = captured_at[:10]
            archive_relpath = f"{SNAPSHOTS_DIRNAME}/{snap['snapshot_id']}/{snap['archive_filename']}"
            expected_revision_count = max(1, len(edits) + len(comments))

            pass_ai_meta: dict[str, Any] = {
                'provider': provider_id,
                'model': reported_model,
                'requested_model': requested_model,
                'level': resolved_level,
                'instruction_version': PROOFREAD_INSTRUCTION_VERSION,
                'withheld_quotation_count': withheld_count,
                'dropped_quotation_edits_count': dropped_quotation_edits,
                'chunk_count': len(chunks),
            }
            if style_profile is not None:
                pass_ai_meta['citation_style'] = style_profile.id
                pass_ai_meta['citation_style_profile_version'] = style_profile.profile_version
            if settled_cost_usd:
                pass_ai_meta['cost_usd'] = settled_cost_usd

            snap_details: dict[str, Any] = {
                'pass_id': pass_id,
                'snapshot_id': snap['snapshot_id'],
                'snapshot_date': snapshot_date,
                'captured_at': captured_at,
                'draft_format': snap['draft_format'],
                'filename': snap['raw_filename'],
                'source_origin': draft_source,
                'source_path': snap['source_path'],
                'content_sha256': snap['content_sha256'],
                'byte_size': snap['byte_size'],
                'archive_relpath': archive_relpath,
                'managed_snapshot_archive': True,
                'expected_revision_count': expected_revision_count,
                'extracted_text_sha256': snap['extracted_text_sha256'],
                'body_paragraph_count': snap['body_paragraph_count'],
                'footnote_count': snap['footnote_count'],
                'char_count': snap['char_count'],
                'token_usage': aggregate_usage,
                **pass_ai_meta,
            }
            if warnings:
                snap_details['warnings'] = list(warnings)
            if draft_source == 'downloads' and resolved_mtime_ns_str:
                snap_details['source_mtime_ns'] = resolved_mtime_ns_str
            if cleaned_note:
                snap_details['note'] = cleaned_note
            if request_fingerprint is not None:
                snap_details['request_fingerprint'] = request_fingerprint

            specs: list[dict[str, Any]] = [
                {
                    'actor': author_actor,
                    'entry_type': 'draft_snapshot',
                    'category': 'author_work',
                    'attestation': 'system_recorded',
                    'producer': IN_APP_PROOFREAD_PRODUCER,
                    'summary': _clip_line(
                        f"Captured .{snap['draft_format']} draft snapshot ({snap['byte_size']:,} bytes) "
                        f'before in-app proofreading pass {pass_id}.'
                    ),
                    'details': snap_details,
                    **({'entry_id': snap_entry_id} if snap_entry_id is not None else {}),
                }
            ]

            for edit in edits:
                edit_details: dict[str, Any] = {
                    'pass_id': pass_id,
                    'snapshot_id': snap['snapshot_id'],
                    'revision_kind': 'mechanics_edit',
                    'edit_id': edit['edit_id'],
                    'category': edit['category'],
                    'before': edit['before'],
                    'after': edit['after'],
                    **pass_ai_meta,
                }
                if edit['anchor']:
                    edit_details['anchor'] = edit['anchor']
                if edit['context']:
                    edit_details['context'] = edit['context']
                if edit['note']:
                    edit_details['note'] = edit['note']
                specs.append({
                    'actor': assistant_actor,
                    'entry_type': 'ai_revision',
                    'category': 'ai_assistance',
                    'attestation': 'system_recorded',
                    'producer': IN_APP_PROOFREAD_PRODUCER,
                    'summary': _clip_line(
                        f"Proposed {edit['category']} revision ({edit['edit_id']}) in in-app pass {pass_id}."
                    ),
                    'details': edit_details,
                })

            for comment in comments:
                comment_details: dict[str, Any] = {
                    'pass_id': pass_id,
                    'snapshot_id': snap['snapshot_id'],
                    'revision_kind': 'substantive_comment',
                    'comment_id': comment['comment_id'],
                    'comment': comment['comment'],
                    'note_kind': comment.get('note_kind', 'substantive'),
                    **pass_ai_meta,
                }
                if comment.get('anchor'):
                    comment_details['anchor'] = comment['anchor']
                if comment.get('topic'):
                    comment_details['topic'] = comment['topic']
                for extra_key in ('style_id', 'rule_id', 'rule_title', 'rule_url'):
                    if comment.get(extra_key):
                        comment_details[extra_key] = comment[extra_key]
                kind_desc = (
                    f'{style_profile.short_name} style note'
                    if comment.get('note_kind') == 'citation_style' and style_profile is not None
                    else 'Substantive proofreading note'
                )
                specs.append({
                    'actor': assistant_actor,
                    'entry_type': 'ai_revision',
                    'category': 'ai_assistance',
                    'attestation': 'system_recorded',
                    'producer': IN_APP_PROOFREAD_PRODUCER,
                    'summary': _clip_line(
                        f"{kind_desc} ({comment['comment_id']}) in in-app pass {pass_id}."
                    ),
                    'details': comment_details,
                })

            if not edits and not comments:
                specs.append({
                    'actor': assistant_actor,
                    'entry_type': 'ai_revision',
                    'category': 'ai_assistance',
                    'attestation': 'system_recorded',
                    'producer': IN_APP_PROOFREAD_PRODUCER,
                    'summary': _clip_line(
                        f'Completed in-app proofreading pass {pass_id} with no proposed edits or notes.'
                    ),
                    'details': {
                        'pass_id': pass_id,
                        'snapshot_id': snap['snapshot_id'],
                        'revision_kind': 'clean_pass',
                        **pass_ai_meta,
                    },
                })

            wr_store.append_batch(live_project['id'], specs)

        _clear_proofread_checkpoint(lib, checkpoint_key)

    refresh_failed = False
    draft_snapshots: list[dict[str, Any]] = []
    proofreading_passes: list[dict[str, Any]] = []
    created_pass: dict[str, Any] | None = None
    try:
        wr_state = _extract_work_record_studio_state(lib, clean_pid)
        if wr_state['work_record_verification_unavailable']:
            refresh_failed = True
        else:
            draft_snapshots = wr_state['draft_snapshots']
            proofreading_passes = wr_state['proofreading_passes']
            created_pass = next((p for p in proofreading_passes if p.get('pass_id') == pass_id), None)
    except (OSError, ValueError):
        refresh_failed = True

    if created_pass is None:
        created_pass = {
            'pass_id': pass_id,
            'snapshot_id': snap['snapshot_id'],
            'snapshot_date': snapshot_date,
            'captured_at': captured_at,
            'draft_format': snap['draft_format'],
            'filename': snap['raw_filename'],
            'provider': provider_id,
            'model': reported_model,
            'requested_model': requested_model,
            'level': resolved_level,
            'instruction_version': PROOFREAD_INSTRUCTION_VERSION,
            'citation_style': style_profile.id if style_profile is not None else '',
            'withheld_quotation_count': withheld_count,
            'dropped_quotation_edits_count': dropped_quotation_edits,
            'chunk_count': len(chunks),
            'warnings': list(warnings),
            'token_usage': aggregate_usage,
            'cost_usd': settled_cost_usd,
            'edits': edits,
            'comments': comments,
            'reconciliations': [],
            'latest_reconciliation': None,
            'clean_pass': not edits and not comments,
        }

    provider_label = get_provider_info(provider_id).display_name
    edit_word = 'mechanics edit' if len(edits) == 1 else 'mechanics edits'
    note_word = 'reviewable note' if len(comments) == 1 else 'reviewable notes'
    withheld_clause = (
        f' Withheld {withheld_count} Local only '
        f'{"quotation" if withheld_count == 1 else "quotations"} before sending and restored locally.'
        if withheld_count > 0
        else ''
    )
    summary_msg = (
        f'Completed in-app proofreading pass {pass_id} with {provider_label} ({reported_model}, '
        f'{resolved_level} level): {len(edits)} {edit_word}, {len(comments)} {note_word}.{withheld_clause}'
    )
    if refresh_failed:
        summary_msg += ' Reload the page if the passes list did not refresh.'

    return {
        'ok': True,
        'replayed': False,
        'refresh_failed': refresh_failed,
        'message': summary_msg,
        'pass_id': pass_id,
        'proofread_pass': created_pass,
        'withheld_quotation_count': withheld_count,
        'dropped_quotation_edits_count': dropped_quotation_edits,
        'chunk_count': len(chunks),
        'warnings': warnings,
        'token_usage': aggregate_usage,
        'cost_usd': settled_cost_usd,
        'draft_snapshots': draft_snapshots,
        'proofreading_passes': proofreading_passes,
    }


def record_studio_proofread_decision(
    lib: Any,
    project_id: str,
    *,
    pass_id: str,
    edit_id: str | None = None,
    comment_id: str | None = None,
    decision: str,
    note: str = '',
    request_id: str | None = None,
    producer: str = 'reading_room_ui',
) -> dict[str, Any]:
    """Record an explicit author review decision on one proposal or note (append-only, resumable)."""
    clean_pid = validate_identifier(project_id, 'project')
    clean_pass_id = validate_identifier(pass_id, 'proofread pass')
    cleaned_producer = validate_producer(producer)
    cleaned_note = validate_multiline(
        '' if note is None else note,
        'Review decision note',
        maximum=MAX_NOTE,
        required=False,
    )
    cleaned_req_id: str | None = None
    if request_id is not None and str(request_id).strip():
        cleaned_req_id = validate_identifier(str(request_id).strip(), 'request')

    has_edit = isinstance(edit_id, str) and bool(edit_id.strip())
    has_comment = isinstance(comment_id, str) and bool(comment_id.strip())
    if has_edit == has_comment:
        raise ValueError('Specify either edit_id or comment_id, not both.')
    cleaned_edit_id = validate_identifier(edit_id.strip(), 'edit') if has_edit and edit_id else None
    cleaned_comment_id = validate_identifier(comment_id.strip(), 'comment') if has_comment and comment_id else None

    if not isinstance(decision, str):
        raise ValueError('Choose a valid review decision.')
    clean_decision = decision.strip().lower()
    if cleaned_edit_id is not None:
        if clean_decision not in PROOFREAD_REVIEW_DECISIONS:
            raise ValueError('Choose accepted, rejected, or rewrite for a mechanics edit proposal.')
    else:
        if clean_decision != 'reviewed':
            raise ValueError("Choose 'reviewed' when marking a style or substantive note reviewed.")

    author_actor = Actor.user()
    entry_id = (
        stable('wre_prdec', clean_pid, cleaned_req_id)
        if cleaned_req_id is not None
        else None
    )
    req_fp = (
        hashlib.sha256(
            json.dumps(
                {
                    'pass_id': clean_pass_id,
                    'edit_id': cleaned_edit_id or '',
                    'comment_id': cleaned_comment_id or '',
                    'decision': clean_decision,
                    'note': cleaned_note,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(',', ':'),
            ).encode('utf-8')
        ).hexdigest()
        if cleaned_req_id is not None
        else None
    )

    wr_store = work_record_store(lib)
    replayed = False

    with _work_records_writer(lib):
        from .usage_migration import recover_pending_migrations_if_needed_locked

        recover_pending_migrations_if_needed_locked(lib)
        if entry_id is not None:
            store = load_store(lib)
            raw_project = _require_project(store, clean_pid)
            if raw_project.get('work_record_pending_delete'):
                _flush_pending_delete_locked(lib, store, raw_project, wr_store)
            elif not raw_project.get('archived') and raw_project.get('work_record_pending_event'):
                _flush_pending_governance_locked(lib, store, raw_project, wr_store)
            if not raw_project.get('archived'):
                _flush_pending_activities_locked(lib, wr_store, project_id=clean_pid)
            existing = _find_committed_entry_locked(wr_store, clean_pid, entry_id)
            if existing is not None:
                ex_details = existing.get('details')
                if (
                    existing.get('entry_type') != 'editorial_decision'
                    or not isinstance(ex_details, dict)
                    or ex_details.get('request_fingerprint') != req_fp
                ):
                    raise ValueError('That request_id was already used for a different review decision.')
                replayed = True
                committed_entry = existing

        if not replayed:
            project = _preflight_project_activity_locked(
                lib,
                clean_pid,
                wr_store,
                require_enabled=True,
            )
            assert project is not None
            entries = wr_store.entries(project['id'])
            passes = derive_proofreading_passes(entries)
            target_pass = next((p for p in passes if p['pass_id'] == clean_pass_id), None)
            if target_pass is None:
                raise ValueError(f'Proofreading pass {clean_pass_id!r} was not found in this project work record.')
            if target_pass.get('incomplete_batch'):
                raise ValueError(f'Proofreading pass {clean_pass_id!r} is incomplete and cannot be reviewed.')

            details: dict[str, Any] = {
                'pass_id': clean_pass_id,
                'snapshot_id': str(target_pass.get('snapshot_id') or ''),
                'decision_kind': 'proofread_proposal_decision',
                'decision': clean_decision,
            }
            if req_fp is not None:
                details['request_fingerprint'] = req_fp
            if cleaned_note:
                details['note'] = cleaned_note

            if cleaned_edit_id is not None:
                target_edit = next(
                    (e for e in target_pass['edits'] if e['edit_id'] == cleaned_edit_id),
                    None,
                )
                if target_edit is None:
                    raise ValueError(f'Unknown edit {cleaned_edit_id!r} in proofreading pass {clean_pass_id!r}.')
                details['edit_id'] = cleaned_edit_id
                details['ai_revision_entry_id'] = str(target_edit.get('entry_id') or '')
                details['category'] = str(target_edit.get('category') or '')
                details['before'] = str(target_edit.get('before') or '')
                details['after'] = str(target_edit.get('after') or '')
                details['mapped_classification'] = DECISION_TO_CLASSIFICATION[clean_decision]
                decision_label = {
                    'accepted': 'Accept',
                    'rejected': 'Reject',
                    'rewrite': "I'll rewrite it",
                }[clean_decision]
                summary = _clip_line(
                    f'Marked proposal {cleaned_edit_id} in pass {clean_pass_id} as {decision_label}.'
                )
            else:
                assert cleaned_comment_id is not None
                target_comment = next(
                    (c for c in target_pass['comments'] if c['comment_id'] == cleaned_comment_id),
                    None,
                )
                if target_comment is None:
                    raise ValueError(f'Unknown note {cleaned_comment_id!r} in proofreading pass {clean_pass_id!r}.')
                details['comment_id'] = cleaned_comment_id
                details['ai_revision_entry_id'] = str(target_comment.get('entry_id') or '')
                details['note_kind'] = str(target_comment.get('note_kind') or 'substantive')
                summary = _clip_line(
                    f'Marked reviewable note {cleaned_comment_id} in pass {clean_pass_id} as reviewed.'
                )

            written = wr_store.append(
                project['id'],
                actor=author_actor,
                entry_type='editorial_decision',
                category='author_work',
                attestation='system_recorded',
                producer=cleaned_producer,
                summary=summary,
                details=details,
                entry_id=entry_id,
            )
            committed_entry = written.to_dict()

    refresh_failed = False
    proofreading_passes: list[dict[str, Any]] = []
    updated_pass: dict[str, Any] | None = None
    try:
        wr_state = _extract_work_record_studio_state(lib, clean_pid)
        if wr_state['work_record_verification_unavailable']:
            refresh_failed = True
        else:
            proofreading_passes = wr_state['proofreading_passes']
            updated_pass = next((p for p in proofreading_passes if p.get('pass_id') == clean_pass_id), None)
    except (OSError, ValueError):
        refresh_failed = True

    decision_phrase = {
        'accepted': 'Accept',
        'rejected': 'Reject',
        'rewrite': "I'll rewrite it",
        'reviewed': 'Reviewed',
    }[clean_decision]
    target_label = cleaned_edit_id or cleaned_comment_id or 'proposal'
    msg = (
        f'Recorded {decision_phrase} for {target_label} in pass {clean_pass_id}.'
        if not replayed
        else f'Decision {decision_phrase} for {target_label} in pass {clean_pass_id} was already recorded.'
    )
    return {
        'ok': True,
        'replayed': replayed,
        'refresh_failed': refresh_failed,
        'message': msg,
        'pass_id': clean_pass_id,
        'proofread_pass': updated_pass or {},
        'entry': committed_entry,
        'proofreading_passes': proofreading_passes,
    }


def _reconcile_request_fingerprint(
    *,
    pass_id: str,
    filename: str,
    draft_format: str,
    current_sha256: str,
    byte_size: int,
    source_origin: str,
    source_mtime_ns: str,
) -> str:
    payload = json.dumps(
        {
            'pass_id': pass_id,
            'filename': filename,
            'draft_format': draft_format,
            'current_sha256': current_sha256,
            'byte_size': byte_size,
            'source_origin': source_origin,
            'source_mtime_ns': source_mtime_ns,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def reconcile_studio_proofread(
    lib: Any,
    project_id: str,
    *,
    pass_id: str,
    draft_source: str = 'upload',
    raw_bytes: bytes | None = None,
    filename: str = '',
    draft_format: str | None = None,
    download_filename: str | None = None,
    expected_mtime_ns: int | str | None = None,
    expected_size: int | str | None = None,
    request_id: str | None = None,
    producer: str = 'reading_room_ui',
) -> dict[str, Any]:
    """Reconcile a final exported draft brought into Studio against a recorded proofreading pass."""
    clean_pid = validate_identifier(project_id, 'project')
    clean_pass_id = validate_identifier(pass_id, 'proofread pass')
    cleaned_req_id: str | None = None
    if request_id is not None and str(request_id).strip():
        cleaned_req_id = validate_identifier(str(request_id).strip(), 'request')
    if draft_source not in ('upload', 'downloads'):
        raise ValueError('Choose a valid draft source (upload or downloads).')

    entry_id = (
        stable('wre_prrec', clean_pid, cleaned_req_id)
        if cleaned_req_id is not None
        else None
    )
    payload_bytes: bytes | None = None
    sha256_hex: str | None = None
    resolved_mtime_ns_str = ''
    file_fmt: Literal['docx', 'md', 'txt']
    clean_name: str
    deferred_downloads_error: Exception | None = None
    parsed_expected_mtime_ns = _parse_optional_nonneg_int(expected_mtime_ns, 'expected_mtime_ns')
    parsed_expected_size = _parse_optional_nonneg_int(expected_size, 'expected_size')

    if draft_source == 'downloads':
        if not isinstance(download_filename, str) or not download_filename.strip():
            raise ValueError('Select a draft from Downloads before reconciling.')
        clean_name, file_fmt = validate_studio_filename(
            download_filename,
            allowed_extensions=DOWNLOADS_DRAFT_EXTENSIONS,
            preserve_whitespace=True,
        )
        try:
            payload_bytes, sha256_hex, dl_fmt, clean_name, _, resolved_mtime_ns_str = read_downloads_draft(
                lib,
                clean_name,
                expected_mtime_ns=expected_mtime_ns,
                expected_size=expected_size,
            )
            file_fmt = dl_fmt
        except (DownloadsNotFoundError, DraftChangedError, DownloadsPermissionError) as exc:
            if entry_id is None:
                raise
            deferred_downloads_error = exc
    else:
        payload_bytes, sha256_hex, file_fmt, clean_name = _resolve_uploaded_draft(
            raw_bytes=raw_bytes,
            filename=filename,
            draft_format=draft_format,
        )

    request_fingerprint: str | None = None
    if cleaned_req_id is not None and payload_bytes is not None and sha256_hex is not None:
        request_fingerprint = _reconcile_request_fingerprint(
            pass_id=clean_pass_id,
            filename=clean_name,
            draft_format=file_fmt,
            current_sha256=sha256_hex,
            byte_size=len(payload_bytes),
            source_origin=draft_source,
            source_mtime_ns=resolved_mtime_ns_str if draft_source == 'downloads' else '',
        )

    replayed = False
    reconciled: dict[str, Any] | None = None
    wr_store = work_record_store(lib)
    if entry_id is not None:
        with _work_records_writer(lib):
            from .usage_migration import recover_pending_migrations_if_needed_locked

            recover_pending_migrations_if_needed_locked(lib)
            store = load_store(lib)
            raw_project = _require_project(store, clean_pid)
            if raw_project.get('work_record_pending_delete'):
                _flush_pending_delete_locked(lib, store, raw_project, wr_store)
            elif not raw_project.get('archived') and raw_project.get('work_record_pending_event'):
                _flush_pending_governance_locked(lib, store, raw_project, wr_store)
            if not raw_project.get('archived'):
                _flush_pending_activities_locked(lib, wr_store, project_id=clean_pid)
            existing = _find_committed_entry_locked(wr_store, clean_pid, entry_id)
            if existing is not None:
                ex_details = existing.get('details')
                if (
                    existing.get('entry_type') != 'editorial_decision'
                    or not isinstance(ex_details, dict)
                    or ex_details.get('decision_kind') != 'proofread_reconciliation'
                    or ex_details.get('pass_id') != clean_pass_id
                ):
                    raise ValueError('That request_id was already used for a different draft reconciliation.')
                if (
                    draft_source == 'downloads'
                    and parsed_expected_mtime_ns is not None
                    and ex_details.get('source_mtime_ns') != str(parsed_expected_mtime_ns)
                ):
                    raise ValueError('That request_id was already used for a different draft reconciliation.')
                saved_fp = ex_details.get('request_fingerprint')
                if request_fingerprint is not None and isinstance(saved_fp, str) and saved_fp:
                    if saved_fp != request_fingerprint:
                        raise ValueError('That request_id was already used for a different draft reconciliation.')
                elif (
                    ex_details.get('current_filename') != clean_name
                    or ex_details.get('current_format') != file_fmt
                    or ex_details.get('source_origin', '') != draft_source
                    or (parsed_expected_size is not None and ex_details.get('current_byte_size') != parsed_expected_size)
                    or (sha256_hex is not None and ex_details.get('current_sha256') != sha256_hex)
                ):
                    raise ValueError('That request_id was already used for a different draft reconciliation.')
                replayed = True
                decorated = _decorate_project(store, raw_project)
                reconciled = {
                    'project_id': decorated['id'],
                    'project_title': decorated['title'],
                    'pass_id': clean_pass_id,
                    'snapshot_id': str(ex_details.get('snapshot_id') or ''),
                    'current_filename': str(ex_details.get('current_filename') or clean_name),
                    'current_format': str(ex_details.get('current_format') or file_fmt),
                    'current_sha256': str(ex_details.get('current_sha256') or ''),
                    'current_byte_size': int(ex_details.get('current_byte_size') or 0),
                    'total_edits': int(ex_details.get('total_edits') or 0),
                    'adopted_count': int(ex_details.get('adopted_count') or 0),
                    'rejected_count': int(ex_details.get('rejected_count') or 0),
                    'rewritten_count': int(ex_details.get('rewritten_count') or 0),
                    'ambiguous_count': int(ex_details.get('ambiguous_count') or 0),
                    'unresolved_count': int(ex_details.get('unresolved_count') or 0),
                    'provisional': bool(ex_details.get('provisional', False)),
                    'confirmed': bool(ex_details.get('confirmed', False)),
                    'ambiguity_notice': str(ex_details.get('ambiguity_notice') or ''),
                    'outcomes': list(ex_details.get('outcomes') or []),
                    'replayed': True,
                    'entry': existing,
                }

    if not replayed:
        if deferred_downloads_error is not None:
            raise deferred_downloads_error
        assert payload_bytes is not None
        cur_extracted = extract_draft_text(payload_bytes, file_fmt)
        reconciled = reconcile_proofread_pass_bytes(
            lib,
            clean_pid,
            raw_bytes=payload_bytes,
            draft_format=file_fmt,
            filename=clean_name,
            pass_id=clean_pass_id,
            agent_name=None,
            producer=producer,
            extracted=cur_extracted,
            source_origin=draft_source,
            entry_id=entry_id,
            request_fingerprint=request_fingerprint,
            source_mtime_ns=resolved_mtime_ns_str if draft_source == 'downloads' else '',
        )
        replayed = bool(reconciled.get('replayed', False))

    assert reconciled is not None
    refresh_failed = False
    proofreading_passes: list[dict[str, Any]] = []
    updated_pass: dict[str, Any] | None = None
    try:
        wr_state = _extract_work_record_studio_state(lib, clean_pid)
        if wr_state['work_record_verification_unavailable']:
            refresh_failed = True
        else:
            proofreading_passes = wr_state['proofreading_passes']
            updated_pass = next((p for p in proofreading_passes if p.get('pass_id') == clean_pass_id), None)
    except (OSError, ValueError):
        refresh_failed = True

    ambiguous_count = int(reconciled.get('ambiguous_count') or 0)
    ambig_note = (
        f' {ambiguous_count} ambiguous {"match remains" if ambiguous_count == 1 else "matches remain"} '
        'provisional until you confirm.'
        if ambiguous_count > 0
        else ''
    )
    msg = (
        f'Reconciliation for “{clean_name}” against pass {clean_pass_id} was already recorded: '
        f"{reconciled['adopted_count']} adopted, {reconciled['rejected_count']} rejected, "
        f"{reconciled['rewritten_count']} rewritten, {ambiguous_count} ambiguous.{ambig_note}"
        if replayed
        else f'Reconciled “{clean_name}” against pass {clean_pass_id}: '
        f"{reconciled['adopted_count']} adopted, {reconciled['rejected_count']} rejected, "
        f"{reconciled['rewritten_count']} rewritten, {ambiguous_count} ambiguous.{ambig_note}"
    )
    return {
        'ok': True,
        'replayed': replayed,
        'refresh_failed': refresh_failed,
        'message': msg,
        'pass_id': clean_pass_id,
        'reconciliation': reconciled,
        'proofread_pass': updated_pass or {},
        'entry': reconciled['entry'],
        'proofreading_passes': proofreading_passes,
    }


def confirm_studio_proofread(
    lib: Any,
    project_id: str,
    *,
    pass_id: str,
    decisions: dict[str, str],
    note: str = '',
    checked_draft_sha256: str | None = None,
    request_id: str | None = None,
    producer: str = 'reading_room_ui',
) -> dict[str, Any]:
    """Confirm ambiguous or provisional reconciliation outcomes directly in Studio."""
    clean_pid = validate_identifier(project_id, 'project')
    clean_pass_id = validate_identifier(pass_id, 'proofread pass')
    result = confirm_proofread_decisions(
        lib,
        clean_pid,
        pass_id=clean_pass_id,
        decisions=decisions,
        note=note,
        producer=producer,
        checked_draft_sha256=checked_draft_sha256,
        request_id=request_id,
        require_matching_reconciliation_sha256=True,
    )
    replayed = bool(result.get('replayed', False))
    refresh_failed = False
    proofreading_passes: list[dict[str, Any]] = []
    updated_pass: dict[str, Any] | None = None
    try:
        wr_state = _extract_work_record_studio_state(lib, clean_pid)
        if wr_state['work_record_verification_unavailable']:
            refresh_failed = True
        else:
            proofreading_passes = wr_state['proofreading_passes']
            updated_pass = next((p for p in proofreading_passes if p.get('pass_id') == clean_pass_id), None)
    except (OSError, ValueError):
        refresh_failed = True

    confirmed_count = int(result['confirmed_count'])
    unresolved_count = int(result['unresolved_count'])
    msg = (
        f'Editorial confirmation for pass {clean_pass_id} was already recorded '
        f'({confirmed_count} {"decision" if confirmed_count == 1 else "decisions"} confirmed; '
        f'{unresolved_count} unresolved remaining).'
        if replayed
        else f'Confirmed {confirmed_count} editorial '
        f'{"decision" if confirmed_count == 1 else "decisions"} for pass {clean_pass_id} '
        f'({unresolved_count} unresolved remaining).'
    )
    return {
        'ok': True,
        'replayed': replayed,
        'refresh_failed': refresh_failed,
        'message': msg,
        'pass_id': clean_pass_id,
        'confirmed_count': confirmed_count,
        'unresolved_count': unresolved_count,
        'proofread_pass': updated_pass or {},
        'entry': result['entry'],
        'proofreading_passes': proofreading_passes,
    }


__all__ = [
    'ALLOWED_PROOFREAD_LEVELS',
    'DEFAULT_MAX_CHUNK_TOKENS',
    'DEFAULT_PROOFREAD_LEVEL',
    'IN_APP_PROOFREAD_ACTOR_NAME',
    'IN_APP_PROOFREAD_PRODUCER',
    'MIN_CHUNK_TOKENS',
    'PROOFREAD_INSTRUCTION_VERSION',
    'PROOFREAD_RESPONSE_SCHEMA',
    'PROOFREAD_REVIEW_DECISIONS',
    'ProofreadChunk',
    'ProofreadInProgressError',
    'confirm_studio_proofread',
    'estimate_text_tokens',
    'plan_proofread_chunks',
    'reconcile_studio_proofread',
    'record_studio_proofread_decision',
    'run_studio_proofread_pass',
]
