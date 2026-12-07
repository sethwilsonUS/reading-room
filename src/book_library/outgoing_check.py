"""Outgoing-text check and Withheld quotations (ADR 0018).

Before author-supplied text (chat messages, work notes supplied as context, or
.docx / .md / .txt drafts) leaves the computer for an external AI provider,
this module compares it locally against indexed **Local only** source text
using the quotation-matching engine's normalization, extraction, scholarly
alignment, and citation locator ladder.

Scope (stated plainly in docs and API coverage metadata):
- Checks indexed **Local only** sources only. Sources outside the library, not
  yet indexed in the local exact index, or permitted for external AI are not
  flagged.
- Matches quotation-length exact and near-exact passages (with typographic
  normalization and scholarly alteration support), not paraphrase.
- Match results include source metadata, resolved citation locators, and spans
  in the author's own supplied text—zero wording from Local only sources beyond
  what the author already supplied.
- On a match, the author chooses ``withhold`` (replace with numbered
  placeholders such as ``[Quotation 1, kept on this computer]`` plus a local
  restore map) or ``remove``. There is no ``send anyway`` bypass.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import difflib
import hashlib
import hmac
import itertools
import json
from pathlib import Path
import re
import secrets
import sqlite3
import threading
from typing import Any
import unicodedata

from . import ai_permissions, block_records, citations, exact_index, quotation_check
from .ai_permissions import ExternalAIProhibitedError, _safe_error_detail
from .ai_policy import (
    MAX_JSON_DEPTH,
    PolicyConfigurationError,
    validate_json_depth,
)
from .projects import _clean_id, _require_project, load_store
from .storage import stable
from .work_record.models import (
    Actor,
    MAX_DETAILS_BYTES,
    OUTGOING_CHECK_INPUT_KINDS,
    is_strict_int,
    validate_identifier,
    validate_line,
    validate_producer,
)
from .work_records import record_project_activity

OUTGOING_INPUT_KINDS: tuple[str, ...] = OUTGOING_CHECK_INPUT_KINDS
OUTGOING_DECISIONS: tuple[str, ...] = ('withhold', 'remove')
OUTGOING_EVENT_TYPES: tuple[str, ...] = (
    'outgoing_check_match_found',
    'outgoing_text_removed',
    'outgoing_text_withheld',
)

EVENT_MATCH_FOUND = 'outgoing_check_match_found'
EVENT_TEXT_REMOVED = 'outgoing_text_removed'
EVENT_TEXT_WITHHELD = 'outgoing_text_withheld'

PLACEHOLDER_RE = re.compile(r'\[Quotation (\d+), kept on this computer\]')
_SUSPICIOUS_PLACEHOLDER_RE = re.compile(r'\[Quotation\s+\d+[^\]\n]{0,80}(?:\]|$)|\[Quotation[^\]\n]{1,80}\]', re.I)

# Tuned quotation-length thresholds so ordinary phrases and paraphrases do not
# false-trigger while exact and near-exact quotations are reliably caught.
MIN_EXACT_WORDS = 6
MIN_EXACT_CONTENT_WORDS = 4
MIN_EXACT_WORD_CHARS = 24

MIN_NEAR_EXACT_WORDS = 7
MIN_NEAR_EXACT_CONTENT_WORDS = 5
MIN_NEAR_EXACT_WORD_CHARS = 30
MIN_NEAR_EXACT_SIMILARITY = 0.80
MIN_NEAR_EXACT_CONTENT_OVERLAP = 0.75
MIN_NEAR_EXACT_CONTIGUOUS_RUN = 3

MAX_OUTGOING_MATCHES = 2_000
MAX_EVENT_MATCH_POINTERS = 100
MAX_OUTGOING_DRAFT_NAME = 300
MAX_BRACKET_WORDS = 4
MAX_RESTORED_OUTPUT_CHARS = 10 * 1024 * 1024
_BOUNDARY_TYPO_MIN_RATIO = 0.75
_INTERIOR_TYPO_MIN_RATIO = 0.72
_FTS_PHRASE_BATCH_SIZE = 16
_FTS_PROBE_BATCH_SIZE = 48
_FTS_MAX_CANDIDATES_PER_SHARD = 5_000
_FTS_MAX_TOTAL_CANDIDATES = 20_000
_DIVERGENT_SHARD_CACHE_MAX = 256
_FTS_IGNORABLE_CHARS: tuple[str, ...] = ('\u00ad', '\u200b', '\u2060', '\ufeff')
_CROSS_PASSAGE_LOOKBACK_BLOCKS = 3
_CROSS_PASSAGE_LOOKAHEAD_BLOCKS = 6

# Bounded thread-safe cache of normalization-divergent passages per immutable shard
# keyed by (shard_path, st_mtime_ns, st_size).
_DIVERGENT_SHARD_CACHE: OrderedDict[
    tuple[str, int, int],
    tuple[tuple[str, frozenset[tuple[str, str]], frozenset[str]], ...],
] = OrderedDict()
_DIVERGENT_SHARD_CACHE_LOCK = threading.Lock()

SCOPE_NOTE = (
    'Checks indexed Local only sources only. Detects quotation-length exact and '
    'near-exact matches, not paraphrase or unindexed books. Withholding protects '
    'restricted text; it does not verify quotation accuracy.'
)

# Process-scoped HMAC key binding server-emitted outgoing-check event receipts to
# actual check/prepare executions on a library without mutating disk during checks.
_EVENT_RECEIPT_KEY = secrets.token_bytes(32)
_RECEIPT_PREFIX = 'ogcr1.'
_RECEIPT_RE = re.compile(r'^ogcr1\.[a-f0-9]{64}$')

# Expanded function-word set used strictly for the distinctive-content-word
# threshold so common English and academic boilerplate phrases do not trigger.
_COMMON_FUNCTION_WORDS: frozenset[str] = frozenset(quotation_check._STOPWORDS) | frozenset({
    'about', 'above', 'after', 'again', 'against', 'all', 'also', 'although',
    'always', 'among', 'another', 'any', 'because', 'before', 'being', 'below',
    'between', 'both', 'can', 'cannot', 'could', 'did', 'do', 'does', 'doing',
    'done', 'down', 'during', 'each', 'either', 'even', 'every', 'few', 'first',
    'further', 'get', 'here', 'him', 'himself', 'herself', 'however', 'if',
    'itself', 'just', 'least', 'less', 'like', 'made', 'make', 'many', 'may',
    'me', 'might', 'more', 'most', 'much', 'must', 'my', 'myself', 'neither',
    'never', 'no', 'nor', 'now', 'off', 'often', 'once', 'one', 'only', 'other',
    'others', 'ours', 'ourselves', 'out', 'over', 'own', 'perhaps', 'rather',
    'same', 'see', 'several', 'shall', 'should', 'since', 'some', 'still',
    'such', 'than', 'that', 'theirs', 'themselves', 'therefore', 'though',
    'through', 'thus', 'too', 'two', 'under', 'until', 'up', 'upon', 'us',
    'used', 'very', 'way', 'well', 'where', 'whether', 'while', 'whom', 'whose',
    'why', 'within', 'without', 'would', 'yet', 'yours', 'yourself',
})

_OUTER_QUOTE_CHARS: frozenset[str] = frozenset({'"', '“', '”', '«', '»'})
_MD_INLINE_DELIMS: frozenset[str] = frozenset({'*', '_', '`'})
_DASH_TRANSLATION = str.maketrans({
    '\u2010': '-',
    '\u2011': '-',
    '\u2012': '-',
    '\u2013': '-',
    '\u2014': '-',
    '\u2015': '-',
    '\u2212': '-',
})
_LIGATURE_SUBS: tuple[tuple[str, str], ...] = (
    ('ffi', '\ufb03'),
    ('ffl', '\ufb04'),
    ('fi', '\ufb01'),
    ('fl', '\ufb02'),
    ('ff', '\ufb00'),
)
_EOL_RE = re.compile(r'\r\n|\r|\n')
_INPUT_CHUNK_RE = re.compile(
    r'\[\^[A-Za-z0-9_-]+\]'
    r'|\[\s*(?:\.\s*\.\s*\.|…)\s*\]'
    r'|\[[^\[\]\n]{1,300}\]'
    r'|\.\s*\.\s*\.|…'
    r'|[^\s\[\]—–]+'
)
_SRC_CHUNK_RE = re.compile(r'[^\s—–]+')
_MD_LINE_QUOTE_PREFIX_RE = re.compile(r'^[ \t]*(?:>[ \t]?)+')
_MD_FOOTNOTE_DEF_RE = re.compile(r'^\[\^([A-Za-z0-9_-]+)\]:[ \t]*')
_MD_FENCE_RE = re.compile(r'^[ \t]*(```+|~~~+)')
_MD_HEADING_RE = re.compile(r'^[ \t]*#{1,6}[ \t]+')
_MD_ESCAPE_RE = re.compile(r'\\([\\`*_{}\[\]()#+\-.!>])')
_MD_LINK_TARGET_RE = re.compile(r'\([^\s()]*\)')
_MD_LINK_REF_RE = re.compile(r'\[[^\[\]\n]{0,120}\]')
_PLAIN_NOTE_HEADER_RE = re.compile(r'^[ \t]*(?:footnotes|endnotes|notes)[ \t]*:?[ \t]*$', re.I)
_PLAIN_NOTE_DEF_RE = re.compile(r'^[ \t]*(?:\[\^?([A-Za-z0-9_-]+)\]|\^([A-Za-z0-9_-]+)[:.]?|(\d+)\.)[ \t]+(.+)$')
_STRUCTURAL_HEADING_PREFIX_RE = re.compile(
    r'^(?:chapter|chap\.?|part|section|sec\.?|book|appendix|introduction|preface|'
    r'foreword|afterword|conclusion|epilogue|prologue|act|scene|canto|psalm|'
    r'letter|sermon|homily|unit|lesson|week|lecture|essay|article|notes|bibliography)\b',
    re.I,
)
_STRUCTURAL_PREFIX_STRIP_RE = re.compile(
    r'^(?:chapter|chap\.?|part|section|sec\.?|book|appendix|introduction|preface|'
    r'foreword|afterword|conclusion|epilogue|prologue|act|scene|canto|psalm|'
    r'letter|sermon|homily|unit|lesson|week|lecture|essay|article|notes|bibliography)'
    r'(?:\s+(?:[ivxlcdm]+|\d+|[a-z]))?\s*[:.\-–—]?\s*',
    re.I,
)
_BODY_FLOW_AREAS: frozenset[str] = frozenset({'text', 'heading', 'body', 'blockquote'})


class OutgoingCheckError(ValueError):
    """Raised when outgoing-text check inputs, restore maps, or events are invalid."""


class OutgoingCheckBypassProhibitedError(OutgoingCheckError):
    """Raised when a caller attempts to bypass matched Local only text."""


class OutgoingCheckPermissionError(ExternalAIProhibitedError):
    """Raised when Local only source permissions or local index cannot be verified safely."""


def format_placeholder(number: int) -> str:
    """Format a numbered Withheld quotation placeholder."""
    if not is_strict_int(number) or number < 1:
        raise OutgoingCheckError('Placeholder number must be a positive integer.')
    return f'[Quotation {number}, kept on this computer]'


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _check_text_utf8_no_nul(value: str, label: str) -> None:
    if not isinstance(value, str):
        raise OutgoingCheckError(f'{label} must be text.')
    if '\x00' in value:
        raise OutgoingCheckError(f'{label} cannot contain NUL bytes.')
    try:
        quotation_check._check_utf8(value, label)
    except quotation_check.QuotationCheckError as exc:
        raise OutgoingCheckError(str(exc)) from None


def _normalize_word_token(raw: str, *, markdown: bool = False) -> str:
    """Normalize a raw word token consistently with quotation_check plus NFKC/dash folding."""
    cleaned = quotation_check._normalize_smart(raw)
    cleaned = cleaned.replace('\u200b', '').replace('\u2060', '').replace('\ufeff', '')
    cleaned = unicodedata.normalize('NFKC', cleaned)
    if markdown:
        cleaned = _MD_ESCAPE_RE.sub(r'\1', cleaned)
        cleaned = cleaned.strip('*_`')
    cleaned = cleaned.translate(_DASH_TRANSLATION)
    cleaned = quotation_check._strip_edge_punct(cleaned).strip('*_`~<>[]{}')
    return cleaned


def _is_content_word(fold: str) -> bool:
    if not fold or fold in _COMMON_FUNCTION_WORDS:
        return False
    alnum = [ch for ch in fold if ch.isalnum()]
    return len(alnum) >= 3


def _alnum_len(fold: str) -> int:
    return sum(1 for ch in fold if ch.isalnum())


def _trim_token_span(raw: str, start: int, end: int, *, markdown: bool = False) -> tuple[int, int]:
    """Trim unmatched outer quotation marks and asymmetric markdown wrappers, keeping combining marks intact."""
    s = start
    e = end
    text = raw
    changed = True
    while changed and s < e:
        changed = False
        while s < e and text[s - start] in _OUTER_QUOTE_CHARS:
            s += 1
            changed = True
        while e > s and text[e - 1 - start] in _OUTER_QUOTE_CHARS:
            e -= 1
            changed = True
        if markdown and s < e:
            inner = text[s - start : e - start]
            lead = 0
            while lead < len(inner) and inner[lead] in _MD_INLINE_DELIMS:
                lead += 1
            trail = 0
            while trail < len(inner) - lead and inner[len(inner) - 1 - trail] in _MD_INLINE_DELIMS:
                trail += 1
            if lead > 0 and trail == 0:
                s += lead
                changed = True
            elif trail > 0 and lead == 0:
                e -= trail
                changed = True
    if s >= e:
        return start, end
    return s, e


def _row_str(row: Any, key: str, default: str = '') -> str:
    try:
        val = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return str(val or '')


@dataclass(frozen=True)
class _OutgoingSegment:
    area: str  # 'text' | 'heading' | 'body' | 'blockquote' | 'footnote' | 'endnote'
    index: int
    note_id: str | None
    draft_location: str
    text: str
    start: int
    end: int


@dataclass(frozen=True)
class _ExtractedOutgoingDoc:
    input_kind: str
    draft_format: str
    draft_name: str
    extracted_text: str
    segments: tuple[_OutgoingSegment, ...]
    markdown_mode: bool


@dataclass(frozen=True)
class _InputToken:
    kind: str  # 'word' | 'ellipsis' | 'bracket' | 'affix_bracket'
    raw: str
    norm: str
    fold: str
    is_content: bool
    char_start: int  # Global offset in extracted_text
    char_end: int  # Global offset in extracted_text
    segment_idx: int = 0
    prefix_bracket: str = ''
    suffix_bracket: str = ''
    base_fold: str = ''
    bracket_word_count: int = 0


@dataclass(frozen=True)
class _ScanRun:
    tokens: tuple[_InputToken, ...]
    content_set: frozenset[str]
    has_brackets: bool


@dataclass(frozen=True)
class _SourceToken:
    raw: str
    norm: str
    fold: str
    is_content: bool
    block_idx: int


# ---------------------------------------------------------------------------
# Draft & text extraction (reusing quotation_check.py for .docx / .md / .txt)
# ---------------------------------------------------------------------------


def _detect_format(
    *,
    file_path: Path | None,
    raw_bytes: bytes | None,
    text: str | None,
    fmt: str | None,
    filename: str,
    input_kind: str,
) -> str:
    cleaned = (fmt or '').strip().lower()
    if cleaned in ('', 'auto'):
        if file_path is None and raw_bytes is None and input_kind in ('chat_message', 'work_note'):
            return 'plain'
        suffix = (file_path.suffix if file_path is not None else Path(filename).suffix).lower() if (file_path or filename) else ''
        if suffix == '.docx':
            return 'docx'
        if suffix in ('.md', '.markdown'):
            return 'markdown'
        if suffix == '.txt':
            return 'txt'
        if raw_bytes is not None and raw_bytes.startswith(b'PK\x03\x04'):
            return 'docx'
        if text is not None:
            if input_kind == 'draft' and re.search(r'(?m)^(?:#{1,6}\s|>\s|\[\^[A-Za-z0-9_-]+\]:)', text):
                return 'markdown'
            return 'plain' if input_kind != 'draft' else 'txt'
        raise OutgoingCheckError('Specify text or a .docx, Markdown, or plain-text draft.')
    if cleaned in ('md', 'markdown'):
        return 'markdown'
    if cleaned in ('plain', 'plain_text'):
        return 'plain'
    if cleaned in ('txt', 'text'):
        return 'txt'
    if cleaned == 'docx':
        return 'docx'
    raise OutgoingCheckError('Unsupported format; choose auto, plain, txt, markdown, or docx.')


def _extract_docx_outgoing(raw_bytes: bytes, *, draft_name: str, input_kind: str) -> _ExtractedOutgoingDoc:
    """Extract .docx headings, body paragraphs, tables, and referenced footnotes/endnotes safely."""
    try:
        with quotation_check._SafeDocxPackage(raw_bytes) as pkg:
            quotation_check._require('word/document.xml' in pkg.names, 'Missing word/document.xml in DOCX draft.')
            styles = quotation_check._docx_styles_map(pkg)
            doc_root = pkg.xml('word/document.xml')
            quotation_check._require(doc_root.tag == quotation_check._W + 'document', 'Invalid Word document root.')
            body = doc_root.find(quotation_check._W + 'body')
            quotation_check._require(body is not None, 'Missing Word document body.')
            assert body is not None
            doc_rels = pkg.relationships('word/document.xml')

            raw_parts: list[tuple[str, int, str | None, str, str]] = []
            referenced_notes: set[tuple[str, str]] = set()
            body_idx = 0
            heading_idx = 0

            def record_refs(nrefs: Sequence[tuple[int, str, str]]) -> None:
                for _pos, ntype, nid in nrefs:
                    if ntype in ('footnote', 'endnote') and nid:
                        referenced_notes.add((ntype, nid))

            def walk_body(node: Any) -> None:
                nonlocal body_idx, heading_idx
                for child in node:
                    if child.tag == quotation_check._W + 'p':
                        level, _label, is_quote = quotation_check._docx_paragraph_style(child, styles)
                        raw_text, nrefs, _zot = quotation_check._extract_docx_paragraph_runs(child, doc_rels)
                        record_refs(nrefs)
                        cleaned = raw_text.strip()
                        if not cleaned:
                            continue
                        if level is not None:
                            heading_idx += 1
                            raw_parts.append(('heading', heading_idx, None, f'Body, heading {heading_idx}', cleaned))
                        else:
                            body_idx += 1
                            area = 'blockquote' if is_quote else 'body'
                            loc = f'Body, blockquote paragraph {body_idx}' if is_quote else f'Body, paragraph {body_idx}'
                            raw_parts.append((area, body_idx, None, loc, cleaned))
                    elif child.tag not in (
                        quotation_check._W + 'sectPr',
                        quotation_check._W + 'del',
                        quotation_check._W + 'moveFrom',
                        quotation_check._W + 'tblPr',
                        quotation_check._W + 'tblGrid',
                        quotation_check._W + 'trPr',
                        quotation_check._W + 'tcPr',
                    ):
                        walk_body(child)

            walk_body(body)

            # Parse all normal notes, then retain strictly those reachable from visible body refs
            parsed_notes: dict[tuple[str, str], tuple[str, list[tuple[str, str]]]] = {}
            for note_type in ('footnote', 'endnote'):
                member = f'word/{note_type}s.xml'
                if member not in pkg.names:
                    continue
                note_rels = pkg.relationships(member)
                root = pkg.xml(member)
                for note_el in root:
                    if note_el.get(quotation_check._W + 'type', 'normal') != 'normal':
                        continue
                    nid = (note_el.get(quotation_check._W + 'id') or '').strip()
                    if not nid:
                        continue
                    chunks: list[str] = []
                    nested_refs: list[tuple[str, str]] = []

                    def walk_note(el: Any) -> None:
                        for nchild in el:
                            if nchild.tag in (quotation_check._W + 'del', quotation_check._W + 'moveFrom'):
                                continue
                            if nchild.tag == quotation_check._W + 'p':
                                ptxt, p_nrefs, _pzot = quotation_check._extract_docx_paragraph_runs(nchild, note_rels)
                                for _p, nt, ref_id in p_nrefs:
                                    if nt in ('footnote', 'endnote') and ref_id:
                                        nested_refs.append((nt, ref_id))
                                cleaned = ptxt.strip()
                                if cleaned:
                                    chunks.append(cleaned)
                            else:
                                walk_note(nchild)

                    walk_note(note_el)
                    note_text = '\n'.join(chunks).strip()
                    if note_text:
                        parsed_notes[(note_type, nid)] = (note_text, nested_refs)

            # Transitively include only notes reachable from visible body references
            included_keys: set[tuple[str, str]] = set()
            frontier = list(referenced_notes)
            while frontier:
                key = frontier.pop()
                if key in included_keys or key not in parsed_notes:
                    continue
                included_keys.add(key)
                for nested in parsed_notes[key][1]:
                    if nested not in included_keys:
                        frontier.append(nested)

            notes_list: list[tuple[tuple[int, int, str], str, str, str]] = []
            for note_type, nid in included_keys:
                note_text = parsed_notes[(note_type, nid)][0]
                sort_key = (0 if note_type == 'footnote' else 1, int(nid) if nid.isdigit() else 999999, nid)
                notes_list.append((sort_key, note_type, nid, note_text))
            notes_list.sort(key=lambda item: item[0])
    except quotation_check.QuotationCheckError as exc:
        raise OutgoingCheckError(str(exc)) from None

    assembled_chunks: list[str] = []
    segments: list[_OutgoingSegment] = []
    cursor = 0

    for area, idx, nid, loc, seg_text in raw_parts:
        if assembled_chunks:
            assembled_chunks.append('\n\n')
            cursor += 2
        start = cursor
        assembled_chunks.append(seg_text)
        cursor += len(seg_text)
        segments.append(
            _OutgoingSegment(
                area=area,
                index=idx,
                note_id=nid,
                draft_location=loc,
                text=seg_text,
                start=start,
                end=cursor,
            )
        )

    for note_pos, (_sk, note_type, nid, note_text) in enumerate(notes_list, start=1):
        if assembled_chunks:
            assembled_chunks.append('\n\n')
            cursor += 2
        prefix = f'[{note_type.capitalize()} {nid}] '
        assembled_chunks.append(prefix)
        cursor += len(prefix)
        start = cursor
        assembled_chunks.append(note_text)
        cursor += len(note_text)
        segments.append(
            _OutgoingSegment(
                area=note_type,
                index=int(nid) if nid.isdigit() else note_pos,
                note_id=nid,
                draft_location=f'{note_type.capitalize()} {nid}',
                text=note_text,
                start=start,
                end=cursor,
            )
        )

    extracted = ''.join(assembled_chunks)
    return _ExtractedOutgoingDoc(
        input_kind=input_kind,
        draft_format='docx',
        draft_name=draft_name,
        extracted_text=extracted,
        segments=tuple(segments),
        markdown_mode=False,
    )


def _iter_lines_with_offsets(text: str) -> list[tuple[str, int, int]]:
    """Return `(line_without_eol, start, end)` in a single O(N) pass preserving exact LF/CRLF/CR offsets."""
    if not text:
        return []
    lines: list[tuple[str, int, int]] = []
    if '\r' not in text:
        pos = 0
        for part in text.split('\n'):
            end = pos + len(part)
            lines.append((part, pos, end))
            pos = end + 1
        if text.endswith('\n'):
            lines.pop()
        return lines
    pos = 0
    for m in _EOL_RE.finditer(text):
        end = m.start()
        lines.append((text[pos:end], pos, end))
        pos = m.end()
    if pos < len(text):
        lines.append((text[pos:], pos, len(text)))
    return lines


def _extract_markdown_outgoing(raw_text: str, *, draft_name: str, input_kind: str) -> _ExtractedOutgoingDoc:
    """Segment Markdown text into body, blockquotes, headings, and footnotes with exact offsets."""
    _check_text_utf8_no_nul(raw_text, 'Markdown draft')
    line_spans = _iter_lines_with_offsets(raw_text)

    segments: list[_OutgoingSegment] = []
    in_fence = False
    fence_char = ''
    fence_len = 0
    active_note_id: str | None = None
    active_note_start: int = 0
    active_note_end: int = 0

    buf_area: str | None = None
    buf_start: int = 0
    buf_end: int = 0
    body_idx = 0
    heading_idx = 0
    note_idx = 0

    def flush_note() -> None:
        nonlocal active_note_id, active_note_start, active_note_end, note_idx
        if active_note_id is not None and active_note_end > active_note_start:
            slice_text = raw_text[active_note_start:active_note_end]
            if slice_text.strip():
                note_idx += 1
                segments.append(
                    _OutgoingSegment(
                        area='footnote',
                        index=int(active_note_id) if active_note_id.isdigit() else note_idx,
                        note_id=active_note_id,
                        draft_location=f'Footnote {active_note_id}',
                        text=slice_text,
                        start=active_note_start,
                        end=active_note_end,
                    )
                )
        active_note_id = None
        active_note_start = 0
        active_note_end = 0

    def flush_buf() -> None:
        nonlocal buf_area, buf_start, buf_end, body_idx
        if buf_area is not None and buf_end > buf_start:
            slice_text = raw_text[buf_start:buf_end]
            if slice_text.strip():
                body_idx += 1
                loc = f'Body, blockquote paragraph {body_idx}' if buf_area == 'blockquote' else f'Body, paragraph {body_idx}'
                segments.append(
                    _OutgoingSegment(
                        area=buf_area,
                        index=body_idx,
                        note_id=None,
                        draft_location=loc,
                        text=slice_text,
                        start=buf_start,
                        end=buf_end,
                    )
                )
        buf_area = None
        buf_start = 0
        buf_end = 0

    for line, lstart, lend in line_spans:
        fence_match = _MD_FENCE_RE.match(line)
        if fence_match:
            marker_str = fence_match.group(1)
            marker = marker_str[0]
            if not in_fence:
                flush_buf()
                flush_note()
                in_fence = True
                fence_char = marker
                fence_len = len(marker_str)
                continue
            if marker == fence_char and len(marker_str) >= fence_len and not line[fence_match.end():].strip():
                flush_buf()
                in_fence = False
                fence_char = ''
                fence_len = 0
                continue
        if in_fence:
            if line.strip():
                if buf_area is None:
                    buf_area = 'body'
                    buf_start = lstart
                buf_end = lend
            else:
                flush_buf()
            continue

        note_def = _MD_FOOTNOTE_DEF_RE.match(line)
        if note_def:
            flush_buf()
            flush_note()
            active_note_id = note_def.group(1)
            active_note_start = lstart + note_def.end()
            active_note_end = lend
            continue

        if active_note_id is not None:
            if not line.strip():
                continue
            if line.startswith(('    ', '\t')):
                if active_note_end == active_note_start:
                    active_note_start = lstart + (len(line) - len(line.lstrip(' \t')))
                active_note_end = lend
                continue
            flush_note()

        stripped = line.strip()
        if not stripped:
            flush_buf()
            continue

        heading_match = _MD_HEADING_RE.match(line)
        if heading_match:
            flush_buf()
            h_start = lstart + heading_match.end()
            h_text = raw_text[h_start:lend]
            if h_text.strip():
                heading_idx += 1
                segments.append(
                    _OutgoingSegment(
                        area='heading',
                        index=heading_idx,
                        note_id=None,
                        draft_location=f'Body, heading {heading_idx}',
                        text=h_text,
                        start=h_start,
                        end=lend,
                    )
                )
            continue

        if stripped.startswith('>'):
            if buf_area != 'blockquote':
                flush_buf()
                buf_area = 'blockquote'
                buf_start = lstart
            buf_end = lend
            continue

        if buf_area == 'blockquote':
            flush_buf()
        if buf_area is None:
            buf_area = 'body'
            buf_start = lstart
        buf_end = lend

    flush_buf()
    flush_note()

    return _ExtractedOutgoingDoc(
        input_kind=input_kind,
        draft_format='markdown',
        draft_name=draft_name,
        extracted_text=raw_text,
        segments=tuple(segments),
        markdown_mode=True,
    )


def _extract_plain_outgoing(
    raw_text: str,
    *,
    draft_name: str,
    draft_format: str,
    input_kind: str,
) -> _ExtractedOutgoingDoc:
    """Segment plain text, chat messages, work notes, or .txt drafts preserving exact offsets."""
    _check_text_utf8_no_nul(raw_text, 'Outgoing text')
    line_spans = _iter_lines_with_offsets(raw_text)

    notes_start_idx: int | None = None
    if draft_format == 'txt' or input_kind == 'draft':
        for idx, (line, _s, _e) in enumerate(line_spans):
            if _PLAIN_NOTE_HEADER_RE.fullmatch(line):
                notes_start_idx = idx
                break
        if notes_start_idx is None and line_spans:
            tail_idx = len(line_spans)
            saw_note = False
            idx = len(line_spans) - 1
            while idx >= 0:
                s = line_spans[idx][0].strip()
                if not s:
                    idx -= 1
                    continue
                if _PLAIN_NOTE_DEF_RE.match(line_spans[idx][0]):
                    saw_note = True
                    tail_idx = idx
                    idx -= 1
                    continue
                break
            if saw_note and tail_idx > 0:
                notes_start_idx = tail_idx

    body_lines = line_spans[:notes_start_idx] if notes_start_idx is not None else line_spans
    note_lines = line_spans[notes_start_idx:] if notes_start_idx is not None else []

    if input_kind == 'chat_message':
        base_label = 'Message'
        default_area = 'text'
    elif input_kind == 'work_note':
        base_label = 'Work note'
        default_area = 'text'
    elif input_kind == 'draft':
        base_label = 'Body'
        default_area = 'body'
    else:
        base_label = 'Text'
        default_area = 'text'

    segments: list[_OutgoingSegment] = []
    para_idx = 0
    buf_start: int | None = None
    buf_end: int = 0
    buf_indented = False

    def flush_para() -> None:
        nonlocal para_idx, buf_start, buf_end, buf_indented
        if buf_start is not None and buf_end > buf_start:
            slice_text = raw_text[buf_start:buf_end]
            if slice_text.strip():
                para_idx += 1
                is_bq = (draft_format == 'txt' or input_kind == 'draft') and buf_indented
                area = 'blockquote' if is_bq else default_area
                loc = (
                    f'{base_label}, blockquote paragraph {para_idx}'
                    if is_bq
                    else f'{base_label}, paragraph {para_idx}'
                )
                segments.append(
                    _OutgoingSegment(
                        area=area,
                        index=para_idx,
                        note_id=None,
                        draft_location=loc,
                        text=slice_text,
                        start=buf_start,
                        end=buf_end,
                    )
                )
        buf_start = None
        buf_end = 0
        buf_indented = False

    for line, lstart, lend in body_lines:
        if not line.strip():
            flush_para()
            continue
        indented = line.startswith(('    ', '\t'))
        if buf_start is not None and (draft_format == 'txt' or input_kind == 'draft') and indented != buf_indented:
            flush_para()
        if buf_start is None:
            buf_start = lstart
            buf_indented = indented
        buf_end = lend
    flush_para()

    if len(segments) == 1 and not note_lines and default_area == 'text':
        only = segments[0]
        segments[0] = _OutgoingSegment(
            area=only.area,
            index=only.index,
            note_id=only.note_id,
            draft_location=base_label,
            text=only.text,
            start=only.start,
            end=only.end,
        )

    # Parse trailing footnote/endnote lines with exact offsets, ALSO scanning any
    # unnumbered prose lines after a Notes/Footnotes/Endnotes heading so nothing is dropped.
    cur_nid: str | None = None
    cur_start: int = 0
    cur_end: int = 0
    note_count = 0
    unnumbered_start: int | None = None
    unnumbered_end: int = 0
    unnumbered_idx = 0

    def flush_note() -> None:
        nonlocal cur_nid, cur_start, cur_end, note_count
        if cur_nid is not None and cur_end > cur_start:
            slice_text = raw_text[cur_start:cur_end]
            if slice_text.strip():
                note_count += 1
                segments.append(
                    _OutgoingSegment(
                        area='footnote',
                        index=int(cur_nid) if cur_nid.isdigit() else note_count,
                        note_id=cur_nid,
                        draft_location=f'Footnote {cur_nid}',
                        text=slice_text,
                        start=cur_start,
                        end=cur_end,
                    )
                )
        cur_nid = None
        cur_start = 0
        cur_end = 0

    def flush_unnumbered() -> None:
        nonlocal unnumbered_start, unnumbered_end, unnumbered_idx
        if unnumbered_start is not None and unnumbered_end > unnumbered_start:
            slice_text = raw_text[unnumbered_start:unnumbered_end]
            if slice_text.strip():
                unnumbered_idx += 1
                segments.append(
                    _OutgoingSegment(
                        area='footnote',
                        index=unnumbered_idx,
                        note_id=None,
                        draft_location=f'Notes, paragraph {unnumbered_idx}',
                        text=slice_text,
                        start=unnumbered_start,
                        end=unnumbered_end,
                    )
                )
        unnumbered_start = None
        unnumbered_end = 0

    for line, lstart, lend in note_lines:
        if not line.strip():
            flush_note()
            flush_unnumbered()
            continue
        if _PLAIN_NOTE_HEADER_RE.fullmatch(line):
            flush_note()
            flush_unnumbered()
            continue
        m = _PLAIN_NOTE_DEF_RE.match(line)
        if m:
            flush_note()
            flush_unnumbered()
            cur_nid = m.group(1) or m.group(2) or m.group(3)
            cur_start = lstart + m.start(4)
            cur_end = lend
        elif cur_nid is not None:
            cur_end = lend
        else:
            if unnumbered_start is None:
                unnumbered_start = lstart
            unnumbered_end = lend
    flush_note()
    flush_unnumbered()

    return _ExtractedOutgoingDoc(
        input_kind=input_kind,
        draft_format=draft_format,
        draft_name=draft_name,
        extracted_text=raw_text,
        segments=tuple(segments),
        markdown_mode=False,
    )


def extract_outgoing_document(
    *,
    file_path: Path | str | None = None,
    raw_bytes: bytes | None = None,
    text: str | None = None,
    fmt: str | None = None,
    filename: str = '',
    input_kind: str = 'text',
) -> _ExtractedOutgoingDoc:
    """Extract checkable text and location segments from text, work notes, or drafts."""
    if not isinstance(input_kind, str) or input_kind not in OUTGOING_INPUT_KINDS:
        raise OutgoingCheckError(
            f"Unsupported input_kind; choose one of: {', '.join(OUTGOING_INPUT_KINDS)}."
        )
    path_obj = Path(file_path) if file_path is not None else None
    sources_provided = sum(1 for item in (path_obj, raw_bytes, text) if item is not None)
    if sources_provided == 0:
        raise OutgoingCheckError('Provide text, raw_bytes, or file_path to check.')
    if sources_provided > 1:
        raise OutgoingCheckError('Provide only one of text, raw_bytes, or file_path.')

    clean_filename = (
        validate_line(filename, 'Draft filename', maximum=MAX_OUTGOING_DRAFT_NAME, required=False)
        if filename
        else ''
    )
    fallback_path_name = path_obj.name[:MAX_OUTGOING_DRAFT_NAME] if path_obj is not None else ''
    draft_name = clean_filename or fallback_path_name or (
        'Chat message' if input_kind == 'chat_message' else
        'Work note' if input_kind == 'work_note' else
        'Draft text' if input_kind == 'draft' else
        'Outgoing text'
    )
    detected_fmt = _detect_format(
        file_path=path_obj,
        raw_bytes=raw_bytes,
        text=text,
        fmt=fmt,
        filename=clean_filename,
        input_kind=input_kind,
    )

    if detected_fmt == 'docx':
        if raw_bytes is None:
            if path_obj is None:
                raise OutgoingCheckError('A .docx draft requires a .docx file or binary upload.')
            try:
                raw_bytes = quotation_check.read_strict_draft_bytes(
                    path_obj,
                    label='DOCX draft',
                    max_bytes=quotation_check.MAX_DOCX_BYTES,
                )
            except quotation_check.QuotationCheckError as exc:
                raise OutgoingCheckError(str(exc)) from None
        elif len(raw_bytes) > quotation_check.MAX_DOCX_BYTES:
            raise OutgoingCheckError(
                f'DOCX draft exceeds the {quotation_check.MAX_DOCX_BYTES:,}-byte safety limit.'
            )
        return _extract_docx_outgoing(raw_bytes, draft_name=draft_name, input_kind='draft' if input_kind == 'text' else input_kind)

    if text is None:
        if raw_bytes is not None:
            if len(raw_bytes) > quotation_check.MAX_TEXT_DRAFT_BYTES:
                raise OutgoingCheckError(
                    f'Outgoing text exceeds the {quotation_check.MAX_TEXT_DRAFT_BYTES:,}-byte safety limit.'
                )
            try:
                text = raw_bytes.decode('utf-8')
            except UnicodeDecodeError:
                raise OutgoingCheckError('Draft text must be valid UTF-8.') from None
        else:
            assert path_obj is not None
            try:
                text_bytes = quotation_check.read_strict_draft_bytes(
                    path_obj,
                    label='Draft file',
                    max_bytes=quotation_check.MAX_TEXT_DRAFT_BYTES,
                )
            except quotation_check.QuotationCheckError as exc:
                raise OutgoingCheckError(str(exc)) from None
            try:
                text = text_bytes.decode('utf-8')
            except UnicodeDecodeError:
                raise OutgoingCheckError('Draft text must be valid UTF-8.') from None
    else:
        _check_text_utf8_no_nul(text, 'Outgoing text')
        if len(text.encode('utf-8')) > quotation_check.MAX_TEXT_DRAFT_BYTES:
            raise OutgoingCheckError(
                f'Outgoing text exceeds the {quotation_check.MAX_TEXT_DRAFT_BYTES:,}-byte safety limit.'
            )

    if detected_fmt == 'markdown':
        return _extract_markdown_outgoing(text, draft_name=draft_name, input_kind=input_kind)
    return _extract_plain_outgoing(text, draft_name=draft_name, draft_format=detected_fmt, input_kind=input_kind)


# ---------------------------------------------------------------------------
# Span-preserving tokenization & alignment against Local only source blocks
# ---------------------------------------------------------------------------


def _iter_input_chunks(seg_text: str, *, markdown: bool) -> list[tuple[str, int, int]]:
    """Find raw token chunks with exact offsets in `seg_text`, skipping Markdown quote prefixes."""
    chunks: list[tuple[str, int, int]] = []
    if markdown:
        for line, lstart, _lend in _iter_lines_with_offsets(seg_text):
            prefix_match = _MD_LINE_QUOTE_PREFIX_RE.match(line)
            scan_offset = prefix_match.end() if prefix_match else 0
            for m in _INPUT_CHUNK_RE.finditer(line, pos=scan_offset):
                chunks.append((m.group(0), lstart + m.start(), lstart + m.end()))
    else:
        for m in _INPUT_CHUNK_RE.finditer(seg_text):
            chunks.append((m.group(0), m.start(), m.end()))
    return chunks


def _emit_prose_word_tokens(
    raw_text: str,
    *,
    base_offset: int,
    segment_idx: int,
    markdown: bool,
    out: list[_InputToken],
) -> None:
    """Tokenize plain prose (such as Markdown link labels or long bracketed text) into word tokens."""
    for m in _SRC_CHUNK_RE.finditer(raw_text):
        chunk = m.group(0)
        cstart = base_offset + m.start()
        cend = base_offset + m.end()
        if '--' in chunk:
            sub_pos = 0
            for part in re.split(r'(--+)', chunk):
                part_len = len(part)
                if part and not part.startswith('-'):
                    w_norm = _normalize_word_token(part, markdown=markdown)
                    if w_norm:
                        fold = w_norm.casefold()
                        ts, te = _trim_token_span(part, cstart + sub_pos, cstart + sub_pos + part_len, markdown=markdown)
                        out.append(
                            _InputToken(
                                kind='word',
                                raw=part,
                                norm=w_norm,
                                fold=fold,
                                is_content=_is_content_word(fold),
                                char_start=ts,
                                char_end=te,
                                segment_idx=segment_idx,
                            )
                        )
                sub_pos += part_len
            continue
        w_norm = _normalize_word_token(chunk, markdown=markdown)
        if w_norm:
            fold = w_norm.casefold()
            ts, te = _trim_token_span(chunk, cstart, cend, markdown=markdown)
            out.append(
                _InputToken(
                    kind='word',
                    raw=chunk,
                    norm=w_norm,
                    fold=fold,
                    is_content=_is_content_word(fold),
                    char_start=ts,
                    char_end=te,
                    segment_idx=segment_idx,
                )
            )


def _tokenize_input_segment(
    seg_text: str,
    *,
    base_offset: int = 0,
    segment_idx: int = 0,
    markdown: bool = False,
) -> list[_InputToken]:
    """Tokenize an outgoing segment while keeping exact global character spans."""
    raw_chunks = _iter_input_chunks(seg_text, markdown=markdown)
    tokens: list[_InputToken] = []
    i = 0
    n = len(raw_chunks)

    while i < n:
        chunk, cstart, cend = raw_chunks[i]
        # Skip Markdown footnote reference markers like [^1]
        if markdown and chunk.startswith('[^') and chunk.endswith(']'):
            i += 1
            continue

        # Collapse spaced three-dot ellipses ". . ." when tokenized as 3 separate chunks
        if (
            chunk == '.'
            and i + 2 < n
            and raw_chunks[i + 1][0] == '.'
            and raw_chunks[i + 2][0] == '.'
            and seg_text[cend : raw_chunks[i + 1][1]].strip() == ''
            and seg_text[raw_chunks[i + 1][2] : raw_chunks[i + 2][1]].strip() == ''
        ):
            e_end = raw_chunks[i + 2][2]
            tokens.append(
                _InputToken(
                    kind='ellipsis',
                    raw=seg_text[cstart:e_end],
                    norm='...',
                    fold='...',
                    is_content=False,
                    char_start=base_offset + cstart,
                    char_end=base_offset + e_end,
                    segment_idx=segment_idx,
                )
            )
            i += 3
            continue

        if quotation_check._ELLIPSIS_TOKEN_RE.fullmatch(chunk):
            tokens.append(
                _InputToken(
                    kind='ellipsis',
                    raw=chunk,
                    norm='...',
                    fold='...',
                    is_content=False,
                    char_start=base_offset + cstart,
                    char_end=base_offset + cend,
                    segment_idx=segment_idx,
                )
            )
            i += 1
            continue

        # Square-bracket spans: Markdown links [label](url) / [label][ref] and long [...]
        # (> MAX_BRACKET_WORDS) are tokenized as prose words so they never hide quotations;
        # short scholarly brackets ([C]opper, [the], [sic]) remain scholarly alterations.
        if chunk.startswith('[') and chunk.endswith(']'):
            is_md_inline_link = (
                markdown
                and i + 1 < n
                and raw_chunks[i + 1][1] == cend
                and bool(_MD_LINK_TARGET_RE.match(raw_chunks[i + 1][0]))
            )
            is_md_ref_link = (
                markdown
                and i + 1 < n
                and raw_chunks[i + 1][1] == cend
                and bool(_MD_LINK_REF_RE.fullmatch(raw_chunks[i + 1][0]))
            )
            if is_md_inline_link or is_md_ref_link:
                _emit_prose_word_tokens(
                    seg_text[cstart + 1 : cend - 1],
                    base_offset=base_offset + cstart + 1,
                    segment_idx=segment_idx,
                    markdown=markdown,
                    out=tokens,
                )
                if is_md_inline_link:
                    # Skip the URL target (...) while preserving any trailing punctuation after ')'
                    nxt_chunk, nxt_start, nxt_end = raw_chunks[i + 1]
                    m_url = _MD_LINK_TARGET_RE.match(nxt_chunk)
                    assert m_url is not None
                    tail = nxt_chunk[m_url.end():]
                    if tail:
                        _emit_prose_word_tokens(
                            tail,
                            base_offset=base_offset + nxt_start + m_url.end(),
                            segment_idx=segment_idx,
                            markdown=markdown,
                            out=tokens,
                        )
                    i += 2
                else:
                    i += 2
                continue

            if (
                i + 1 < n
                and raw_chunks[i + 1][1] == cend
                and not raw_chunks[i + 1][0].startswith('[')
                and not quotation_check._ELLIPSIS_TOKEN_RE.fullmatch(raw_chunks[i + 1][0])
                and len(chunk) <= 8
            ):
                nxt_chunk, _ns, nend = raw_chunks[i + 1]
                combined_raw = seg_text[cstart:nend]
                inner = chunk[1:-1]
                norm = _normalize_word_token(inner + nxt_chunk, markdown=markdown)
                if norm:
                    fold = norm.casefold()
                    ts, te = _trim_token_span(combined_raw, base_offset + cstart, base_offset + nend, markdown=markdown)
                    tokens.append(
                        _InputToken(
                            kind='affix_bracket',
                            raw=combined_raw,
                            norm=norm,
                            fold=fold,
                            is_content=_is_content_word(fold),
                            char_start=ts,
                            char_end=te,
                            segment_idx=segment_idx,
                            prefix_bracket=inner,
                        )
                    )
                    i += 2
                    continue

            inner_text = seg_text[cstart + 1 : cend - 1]
            inner_words = [
                _normalize_word_token(w, markdown=markdown)
                for w in inner_text.split()
            ]
            inner_words = [w for w in inner_words if w]
            if len(inner_words) > MAX_BRACKET_WORDS:
                _emit_prose_word_tokens(
                    inner_text,
                    base_offset=base_offset + cstart + 1,
                    segment_idx=segment_idx,
                    markdown=markdown,
                    out=tokens,
                )
                i += 1
                continue

            norm = ' '.join(inner_words)
            tokens.append(
                _InputToken(
                    kind='bracket',
                    raw=chunk,
                    norm=norm,
                    fold=norm.casefold(),
                    is_content=False,
                    char_start=base_offset + cstart,
                    char_end=base_offset + cend,
                    segment_idx=segment_idx,
                    bracket_word_count=len(inner_words),
                )
            )
            i += 1
            continue

        # Trailing affix bracket attached to a word, e.g. walk[ing]
        if (
            i + 1 < n
            and raw_chunks[i + 1][1] == cend
            and raw_chunks[i + 1][0].startswith('[')
            and raw_chunks[i + 1][0].endswith(']')
            and not quotation_check._ELLIPSIS_TOKEN_RE.fullmatch(raw_chunks[i + 1][0])
            and not (markdown and raw_chunks[i + 1][0].startswith('[^'))
        ):
            nxt_chunk, _ns, nend = raw_chunks[i + 1]
            suffix = nxt_chunk[1:-1]
            base_norm = _normalize_word_token(chunk, markdown=markdown)
            full_norm = _normalize_word_token(chunk + suffix, markdown=markdown)
            if base_norm and full_norm and len(suffix) <= 12:
                combined_raw = seg_text[cstart:nend]
                ts, te = _trim_token_span(combined_raw, base_offset + cstart, base_offset + nend, markdown=markdown)
                fold = full_norm.casefold()
                base_fold = base_norm.casefold()
                tokens.append(
                    _InputToken(
                        kind='affix_bracket',
                        raw=combined_raw,
                        norm=base_norm,
                        fold=fold,
                        is_content=_is_content_word(fold) or _is_content_word(base_fold),
                        char_start=ts,
                        char_end=te,
                        segment_idx=segment_idx,
                        suffix_bracket=suffix,
                        base_fold=base_fold,
                    )
                )
                i += 2
                continue

        # Attached trailing ellipsis, e.g. "word..." or "word…"
        if (chunk.endswith('...') and len(chunk) > 3) or (chunk.endswith('…') and len(chunk) > 1):
            ell_len = 3 if chunk.endswith('...') else 1
            word_part = chunk[:-ell_len]
            w_norm = _normalize_word_token(word_part, markdown=markdown)
            if w_norm:
                fold = w_norm.casefold()
                ts, te = _trim_token_span(word_part, base_offset + cstart, base_offset + cend - ell_len, markdown=markdown)
                tokens.append(
                    _InputToken(
                        kind='word',
                        raw=word_part,
                        norm=w_norm,
                        fold=fold,
                        is_content=_is_content_word(fold),
                        char_start=ts,
                        char_end=te,
                        segment_idx=segment_idx,
                    )
                )
            tokens.append(
                _InputToken(
                    kind='ellipsis',
                    raw=chunk[-ell_len:],
                    norm='...',
                    fold='...',
                    is_content=False,
                    char_start=base_offset + cend - ell_len,
                    char_end=base_offset + cend,
                    segment_idx=segment_idx,
                )
            )
            i += 1
            continue

        # Attached leading ellipsis, e.g. "...word" or "…word"
        if (chunk.startswith('...') and len(chunk) > 3) or (chunk.startswith('…') and len(chunk) > 1):
            ell_len = 3 if chunk.startswith('...') else 1
            word_part = chunk[ell_len:]
            tokens.append(
                _InputToken(
                    kind='ellipsis',
                    raw=chunk[:ell_len],
                    norm='...',
                    fold='...',
                    is_content=False,
                    char_start=base_offset + cstart,
                    char_end=base_offset + cstart + ell_len,
                    segment_idx=segment_idx,
                )
            )
            w_norm = _normalize_word_token(word_part, markdown=markdown)
            if w_norm:
                fold = w_norm.casefold()
                ts, te = _trim_token_span(word_part, base_offset + cstart + ell_len, base_offset + cend, markdown=markdown)
                tokens.append(
                    _InputToken(
                        kind='word',
                        raw=word_part,
                        norm=w_norm,
                        fold=fold,
                        is_content=_is_content_word(fold),
                        char_start=ts,
                        char_end=te,
                        segment_idx=segment_idx,
                    )
                )
            i += 1
            continue

        # Split double-hyphen "--" embedded inside a token while keeping single hyphen intact
        if '--' in chunk:
            sub_pos = 0
            for part in re.split(r'(--+)', chunk):
                part_len = len(part)
                if part and not part.startswith('-'):
                    w_norm = _normalize_word_token(part, markdown=markdown)
                    if w_norm:
                        fold = w_norm.casefold()
                        ts, te = _trim_token_span(
                            part,
                            base_offset + cstart + sub_pos,
                            base_offset + cstart + sub_pos + part_len,
                            markdown=markdown,
                        )
                        tokens.append(
                            _InputToken(
                                kind='word',
                                raw=part,
                                norm=w_norm,
                                fold=fold,
                                is_content=_is_content_word(fold),
                                char_start=ts,
                                char_end=te,
                                segment_idx=segment_idx,
                            )
                        )
                sub_pos += part_len
            i += 1
            continue

        w_norm = _normalize_word_token(chunk, markdown=markdown)
        if w_norm:
            fold = w_norm.casefold()
            ts, te = _trim_token_span(chunk, base_offset + cstart, base_offset + cend, markdown=markdown)
            tokens.append(
                _InputToken(
                    kind='word',
                    raw=chunk,
                    norm=w_norm,
                    fold=fold,
                    is_content=_is_content_word(fold),
                    char_start=ts,
                    char_end=te,
                    segment_idx=segment_idx,
                )
            )
        i += 1

    return tokens


def _build_scan_runs(doc: _ExtractedOutgoingDoc) -> list[_ScanRun]:
    """Group contiguous body/blockquote segments into continuous runs so quotes split across
    short paragraphs or verse lines are caught, while keeping footnotes/endnotes separate.
    """
    runs: list[_ScanRun] = []
    body_tokens: list[_InputToken] = []

    def make_content_set(toks: Sequence[_InputToken]) -> frozenset[str]:
        words: set[str] = set()
        for t in toks:
            if t.is_content:
                words.add(t.fold)
                if t.base_fold and _is_content_word(t.base_fold):
                    words.add(t.base_fold)
        return frozenset(words)

    def flush_body() -> None:
        nonlocal body_tokens
        if body_tokens:
            if sum(1 for t in body_tokens if t.is_content) >= MIN_EXACT_CONTENT_WORDS:
                runs.append(
                    _ScanRun(
                        tokens=tuple(body_tokens),
                        content_set=make_content_set(body_tokens),
                        has_brackets=any(t.kind == 'bracket' for t in body_tokens),
                    )
                )
            body_tokens = []

    for seg_idx, seg in enumerate(doc.segments):
        seg_tokens = _tokenize_input_segment(
            seg.text,
            base_offset=seg.start,
            segment_idx=seg_idx,
            markdown=doc.markdown_mode,
        )
        if seg.area in _BODY_FLOW_AREAS:
            body_tokens.extend(seg_tokens)
        else:
            flush_body()
            if sum(1 for t in seg_tokens if t.is_content) >= MIN_EXACT_CONTENT_WORDS:
                runs.append(
                    _ScanRun(
                        tokens=tuple(seg_tokens),
                        content_set=make_content_set(seg_tokens),
                        has_brackets=any(t.kind == 'bracket' for t in seg_tokens),
                    )
                )
    flush_body()
    return runs


def _tokenize_source_blocks_outgoing(blocks: Sequence[dict[str, Any]]) -> list[_SourceToken]:
    """Tokenize source blocks into the same normalized word space as outgoing input tokens."""
    tokens: list[_SourceToken] = []
    for b_idx, block in enumerate(blocks):
        if block.get('is_boilerplate') or block.get('kind') in ('pagebreak', 'page_break', 'layout_marker'):
            continue
        raw_text = quotation_check._normalize_smart(str(block.get('text') or ''))
        for m in _SRC_CHUNK_RE.finditer(raw_text):
            chunk = m.group(0)
            if '--' in chunk:
                for part in re.split(r'--+', chunk):
                    w_norm = _normalize_word_token(part, markdown=False)
                    if w_norm:
                        fold = w_norm.casefold()
                        tokens.append(
                            _SourceToken(
                                raw=part,
                                norm=w_norm,
                                fold=fold,
                                is_content=_is_content_word(fold),
                                block_idx=b_idx,
                            )
                        )
                continue
            w_norm = _normalize_word_token(chunk, markdown=False)
            if w_norm:
                fold = w_norm.casefold()
                tokens.append(
                    _SourceToken(
                        raw=chunk,
                        norm=w_norm,
                        fold=fold,
                        is_content=_is_content_word(fold),
                        block_idx=b_idx,
                    )
                )
    return tokens


def _token_matches_source(itok: _InputToken, stok: _SourceToken) -> bool:
    if itok.kind == 'word':
        return itok.fold == stok.fold
    if itok.kind == 'affix_bracket':
        if itok.prefix_bracket:
            return itok.fold == stok.fold
        if itok.suffix_bracket:
            return stok.fold == itok.base_fold or stok.fold == itok.fold
    return False


def _char_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if abs(len(a) - len(b)) > max(3, max(len(a), len(b)) // 2):
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


@dataclass
class _PassageIndex:
    row: Any
    blocks: list[dict[str, Any]]
    tokens: list[_SourceToken]
    content_set: frozenset[str]
    positions: dict[str, list[int]]


def _build_passage_index(row: Any, blocks: list[dict[str, Any]]) -> _PassageIndex:
    src_tokens = _tokenize_source_blocks_outgoing(blocks)
    positions: dict[str, list[int]] = {}
    content_words: set[str] = set()
    for idx, tok in enumerate(src_tokens):
        positions.setdefault(tok.fold, []).append(idx)
        if tok.is_content:
            content_words.add(tok.fold)
    return _PassageIndex(
        row=row,
        blocks=blocks,
        tokens=src_tokens,
        content_set=frozenset(content_words),
        positions=positions,
    )


def _source_positions_for_input_token(itok: _InputToken, pindex: _PassageIndex) -> list[int]:
    if itok.kind == 'word':
        return pindex.positions.get(itok.fold, [])
    if itok.kind == 'affix_bracket':
        hits = list(pindex.positions.get(itok.fold, []))
        if itok.base_fold and itok.base_fold != itok.fold:
            hits.extend(pindex.positions.get(itok.base_fold, []))
            hits.sort()
        return hits
    return []


def _find_spans_in_passage(
    run: _ScanRun,
    extracted_text: str,
    pindex: _PassageIndex,
) -> list[dict[str, Any]]:
    """Find all quotation-length exact and near-exact matches of `run` inside `pindex`."""
    in_tokens = run.tokens
    if not in_tokens or not pindex.tokens:
        return []
    if not (run.content_set & pindex.content_set):
        return []
    matched_content_occ = sum(
        1
        for t in in_tokens
        if t.is_content and (t.fold in pindex.content_set or (t.base_fold and t.base_fold in pindex.content_set))
    )
    if matched_content_occ < MIN_EXACT_CONTENT_WORDS:
        return []

    src_tokens = pindex.tokens
    n = len(in_tokens)
    m = len(src_tokens)
    visited_pairs: set[tuple[int, int]] = set()
    found: list[dict[str, Any]] = []

    def two_ahead_match(ii: int, ss: int) -> bool:
        return (
            ii + 1 < n
            and ss + 1 < m
            and in_tokens[ii].kind in ('word', 'affix_bracket')
            and in_tokens[ii + 1].kind in ('word', 'affix_bracket')
            and _token_matches_source(in_tokens[ii], src_tokens[ss])
            and _token_matches_source(in_tokens[ii + 1], src_tokens[ss + 1])
        )

    def three_ahead_match(ii: int, ss: int) -> bool:
        return (
            ii + 2 < n
            and ss + 2 < m
            and two_ahead_match(ii, ss)
            and in_tokens[ii + 2].kind in ('word', 'affix_bracket')
            and _token_matches_source(in_tokens[ii + 2], src_tokens[ss + 2])
        )

    def one_ahead_match(ii: int, ss: int) -> bool:
        return (
            ii < n
            and ss < m
            and in_tokens[ii].kind in ('word', 'affix_bracket')
            and _token_matches_source(in_tokens[ii], src_tokens[ss])
        )

    def has_nearby_corroboration(i0: int, s0: int) -> bool:
        max_i = min(n, i0 + 7)
        saw_ellipsis = False
        for ii in range(i0 + 1, max_i):
            tk = in_tokens[ii]
            if tk.kind == 'ellipsis':
                saw_ellipsis = True
                continue
            if tk.kind == 'bracket':
                continue
            window_end = min(m, s0 + (quotation_check.MAX_ELLIPSIS_GAP_WORDS if saw_ellipsis else 9))
            for ss in _source_positions_for_input_token(tk, pindex):
                if s0 < ss < window_end:
                    return True
        return False

    for i0 in range(n):
        tok0 = in_tokens[i0]
        if tok0.kind not in ('word', 'affix_bracket'):
            continue
        cand_s = _source_positions_for_input_token(tok0, pindex)
        if not cand_s:
            continue

        for s0 in cand_s:
            if (i0, s0) in visited_pairs:
                continue
            if not has_nearby_corroboration(i0, s0):
                continue

            i_start = i0
            s_start = s0
            leading_typo = False
            leading_bracket = False
            if i0 > 0 and s0 > 0 and (i0 - 1, s0 - 1) not in visited_pairs:
                prev_in = in_tokens[i0 - 1]
                prev_src = src_tokens[s0 - 1]
                if prev_in.kind == 'word' and len(prev_in.fold) >= 4 and len(prev_src.fold) >= 4:
                    if _char_similarity(prev_in.fold, prev_src.fold) >= _BOUNDARY_TYPO_MIN_RATIO:
                        i_start = i0 - 1
                        s_start = s0 - 1
                        leading_typo = True
                elif (
                    prev_in.kind == 'bracket'
                    and prev_in.bracket_word_count <= MAX_BRACKET_WORDS
                    and prev_src.fold in quotation_check._PRONOUN_SUBSTITUTES
                ):
                    i_start = i0 - 1
                    s_start = s0 - 1
                    leading_bracket = True

            i = i0
            s = s0
            segments_in: list[list[str]] = [[]]
            segments_src: list[list[str]] = [[]]
            if leading_typo:
                segments_in[0].append(in_tokens[i_start].fold)
                segments_src[0].append(src_tokens[s_start].fold)

            exact_word_matches = 0
            matched_content_words = 0
            matched_word_chars = 0
            edit_count = 1 if leading_typo else 0
            current_run = 0
            longest_run = 0
            last_matched_i = i0
            last_matched_s = s0
            alterations: list[str] = []
            if leading_bracket:
                alterations.append('bracketed_insertions')
            pair_trace: list[tuple[int, int]] = []
            has_typography_diff = False

            while i < n:
                itok = in_tokens[i]

                if itok.kind == 'bracket':
                    if itok.bracket_word_count > MAX_BRACKET_WORDS:
                        break
                    nxt_i = i + 1
                    if nxt_i >= n:
                        break
                    nxt_tok = in_tokens[nxt_i]
                    if nxt_tok.kind in ('word', 'affix_bracket'):
                        if s < m and _token_matches_source(nxt_tok, src_tokens[s]):
                            alterations.append('bracketed_insertions')
                            i += 1
                            continue
                        if (
                            s + 1 < m
                            and src_tokens[s].fold in quotation_check._PRONOUN_SUBSTITUTES
                            and _token_matches_source(nxt_tok, src_tokens[s + 1])
                        ):
                            alterations.append('bracketed_insertions')
                            s += 1
                            i += 1
                            continue
                    break

                if itok.kind == 'ellipsis':
                    nxt_i = i + 1
                    while nxt_i < n and in_tokens[nxt_i].kind == 'ellipsis':
                        nxt_i += 1
                    if nxt_i >= n or in_tokens[nxt_i].kind not in ('word', 'affix_bracket'):
                        break
                    gap_limit = min(m, s + quotation_check.MAX_ELLIPSIS_GAP_WORDS)
                    jump_s: int | None = None
                    for cand_next in _source_positions_for_input_token(in_tokens[nxt_i], pindex):
                        if cand_next < s or cand_next >= gap_limit:
                            continue
                        if two_ahead_match(nxt_i, cand_next) or (
                            nxt_i + 1 < n
                            and in_tokens[nxt_i + 1].kind == 'bracket'
                            and nxt_i + 2 < n
                            and cand_next + 1 < m
                            and one_ahead_match(nxt_i + 2, cand_next + 1)
                        ):
                            jump_s = cand_next
                            break
                    if jump_s is None:
                        break
                    alterations.append('ellipses')
                    segments_in.append([])
                    segments_src.append([])
                    current_run = 0
                    i = nxt_i
                    s = jump_s
                    continue

                if s < m and _token_matches_source(itok, src_tokens[s]):
                    stok = src_tokens[s]
                    exact_word_matches += 1
                    if itok.is_content:
                        matched_content_words += 1
                    matched_word_chars += _alnum_len(stok.fold)
                    current_run += 1
                    if current_run > longest_run:
                        longest_run = current_run
                    segments_in[-1].append(stok.fold)
                    segments_src[-1].append(stok.fold)
                    if itok.kind == 'affix_bracket':
                        alterations.append('bracketed_insertions')
                    if itok.raw != stok.raw:
                        has_typography_diff = True
                    pair_trace.append((i, s))
                    last_matched_i = i
                    last_matched_s = s
                    i += 1
                    s += 1
                    continue

                max_allowed_edits = max(2, (exact_word_matches + 1) // 4)
                if edit_count >= max_allowed_edits or exact_word_matches < 1:
                    break

                if i + 1 < n and s + 1 < m and (
                    two_ahead_match(i + 1, s + 1)
                    or (
                        len(itok.fold) >= 4
                        and len(src_tokens[s].fold) >= 4
                        and _char_similarity(itok.fold, src_tokens[s].fold) >= _INTERIOR_TYPO_MIN_RATIO
                        and one_ahead_match(i + 1, s + 1)
                    )
                ):
                    segments_in[-1].append(itok.fold)
                    segments_src[-1].append(src_tokens[s].fold)
                    edit_count += 1
                    current_run = 0
                    i += 1
                    s += 1
                    continue

                if s + 1 < m and two_ahead_match(i, s + 1):
                    segments_src[-1].append(src_tokens[s].fold)
                    edit_count += 1
                    current_run = 0
                    s += 1
                    continue

                if i + 1 < n and two_ahead_match(i + 1, s):
                    segments_in[-1].append(itok.fold)
                    edit_count += 1
                    current_run = 0
                    i += 1
                    continue

                if (
                    exact_word_matches >= 5
                    and edit_count + 2 <= max_allowed_edits
                    and three_ahead_match(i + 2, s + 2)
                ):
                    segments_in[-1].extend((in_tokens[i].fold, in_tokens[i + 1].fold))
                    segments_src[-1].extend((src_tokens[s].fold, src_tokens[s + 1].fold))
                    edit_count += 2
                    current_run = 0
                    i += 2
                    s += 2
                    continue

                break

            if not pair_trace:
                continue

            in_total = sum(len(seg) for seg in segments_in)
            src_total = sum(len(seg) for seg in segments_src)
            if in_total == 0 or src_total == 0:
                continue

            seg_match_total = 0
            for s_in, s_src in zip(segments_in, segments_src, strict=True):
                if not s_in and not s_src:
                    continue
                sm = difflib.SequenceMatcher(None, s_in, s_src, autojunk=False)
                seg_match_total += sum(blk.size for blk in sm.get_matching_blocks())
            similarity = (2.0 * seg_match_total) / (in_total + src_total)

            span_in_content = [w for seg in segments_in for w in seg if _is_content_word(w)]
            content_overlap = (
                matched_content_words / len(span_in_content)
                if span_in_content
                else 0.0
            )
            is_exact = edit_count == 0

            # Evaluate all thresholds strictly on UNROUNDED values before rounding
            if is_exact:
                passes = (
                    exact_word_matches >= MIN_EXACT_WORDS
                    and matched_content_words >= MIN_EXACT_CONTENT_WORDS
                    and matched_word_chars >= MIN_EXACT_WORD_CHARS
                )
            else:
                passes = (
                    exact_word_matches >= MIN_NEAR_EXACT_WORDS
                    and matched_content_words >= MIN_NEAR_EXACT_CONTENT_WORDS
                    and matched_word_chars >= MIN_NEAR_EXACT_WORD_CHARS
                    and similarity >= MIN_NEAR_EXACT_SIMILARITY
                    and content_overlap >= MIN_NEAR_EXACT_CONTENT_OVERLAP
                    and longest_run >= MIN_NEAR_EXACT_CONTIGUOUS_RUN
                )

            if not passes:
                continue

            for pair in pair_trace:
                visited_pairs.add(pair)

            g_start = in_tokens[i_start].char_start
            g_end = in_tokens[last_matched_i].char_end
            if g_end <= g_start:
                continue
            matched_author_slice = extracted_text[g_start:g_end]

            if any(ch in matched_author_slice for ch in ('“', '”', '‘', '’', '«', '»')):
                alterations.append('smart_quotes')
            if has_typography_diff and 'smart_quotes' not in alterations:
                alterations.append('typography')

            qc_align = quotation_check._best_scholarly_alignment(
                matched_author_slice,
                pindex.blocks,
            )
            if qc_align is not None and qc_align.get('exact'):
                is_exact = True
                similarity = 1.0
                for alt in qc_align.get('alterations_tolerated', []):
                    alterations.append(str(alt))

            matched_b_indices = [
                src_tokens[s_idx].block_idx
                for s_idx in range(s_start, min(last_matched_s + 1, m))
            ]
            b_lo = min(matched_b_indices) if matched_b_indices else 0
            b_hi = max(matched_b_indices) if matched_b_indices else 0

            found.append({
                'global_start': g_start,
                'global_end': g_end,
                'start_segment_idx': in_tokens[i_start].segment_idx,
                'end_segment_idx': in_tokens[last_matched_i].segment_idx,
                'is_exact': is_exact,
                'match_kind': 'exact' if is_exact else 'near_exact',
                'matched_word_count': exact_word_matches,
                'matched_content_word_count': matched_content_words,
                'similarity': similarity,
                'content_overlap': content_overlap,
                'alterations_tolerated': list(dict.fromkeys(alterations)),
                'block_lo': b_lo,
                'block_hi': b_hi,
            })

    return found


# ---------------------------------------------------------------------------
# Selective FTS5 candidate retrieval (phrase-based, zero silent eviction)
# ---------------------------------------------------------------------------


def _fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _ligature_variant(piece: str) -> str | None:
    replaced = piece
    for ascii_pair, lig in _LIGATURE_SUBS:
        if ascii_pair in replaced:
            replaced = replaced.replace(ascii_pair, lig)
    return replaced if replaced != piece else None


def _build_fts_queries(runs: Sequence[_ScanRun]) -> tuple[list[str], list[str]]:
    """Build `(shard_probe_terms, selective_fts_expressions)` without dropping tail terms.

    Every exact (>= 6 words) and near-exact (longest_exact_run >= 3) quotation
    shares at least one contiguous 3-word phrase (or a 2-word/content-AND probe
    around scholarly brackets or ligatures), so querying selective FTS5 phrases
    achieves full recall without BM25 top-K eviction on common domain words.
    """
    unique_probe_terms: list[str] = []
    seen_probe: set[str] = set()
    selective_exprs: list[str] = []
    seen_exprs: set[str] = set()

    def add_probe(piece: str) -> None:
        if len(piece) >= 3 and piece not in _COMMON_FUNCTION_WORDS and piece not in seen_probe:
            seen_probe.add(piece)
            unique_probe_terms.append(piece)
            lig = _ligature_variant(piece)
            if lig is not None and lig not in seen_probe:
                seen_probe.add(lig)
                unique_probe_terms.append(lig)

    def add_expr(expr: str) -> None:
        if expr not in seen_exprs:
            seen_exprs.add(expr)
            selective_exprs.append(expr)

    for run in runs:
        # Split run on ellipsis/bracket boundaries into contiguous word sub-runs
        sub_runs: list[list[_InputToken]] = []
        cur: list[_InputToken] = []
        for tok in run.tokens:
            if tok.kind in ('word', 'affix_bracket'):
                cur.append(tok)
                for p in re.findall(r'[^\W_]+', tok.fold):
                    add_probe(p)
                if tok.base_fold and tok.base_fold != tok.fold:
                    for p in re.findall(r'[^\W_]+', tok.base_fold):
                        add_probe(p)
            else:
                if cur:
                    sub_runs.append(cur)
                    cur = []
        if cur:
            sub_runs.append(cur)

        for sub in sub_runs:
            # Flatten each token into its FTS5 word pieces (supporting affix_bracket alternates)
            stream: list[tuple[str, bool, list[str]]] = []
            for tok in sub:
                pieces = re.findall(r'[^\W_]+', tok.fold)
                alt_pieces = re.findall(r'[^\W_]+', tok.base_fold) if (tok.base_fold and tok.base_fold != tok.fold) else []
                for idx_p, p in enumerate(pieces):
                    is_c = len(p) >= 3 and p not in _COMMON_FUNCTION_WORDS
                    alts: list[str] = []
                    lig = _ligature_variant(p)
                    if lig is not None:
                        alts.append(lig)
                    if idx_p == 0 and len(pieces) == 1 and len(alt_pieces) == 1 and alt_pieces[0] != p:
                        alts.append(alt_pieces[0])
                    stream.append((p, is_c, alts))

            slen = len(stream)
            if slen >= 3:
                for i in range(slen - 2):
                    w0, c0, a0 = stream[i]
                    w1, c1, a1 = stream[i + 1]
                    w2, c2, a2 = stream[i + 2]
                    if not (c0 or c1 or c2):
                        continue
                    opts0 = [w0, *a0]
                    opts1 = [w1, *a1]
                    opts2 = [w2, *a2]
                    for p0, p1, p2 in itertools.product(opts0, opts1, opts2):
                        add_expr(_fts_quote(f'{p0} {p1} {p2}'))
            elif slen == 2 and (len(sub_runs) > 1):
                w0, c0, a0 = stream[0]
                w1, c1, a1 = stream[1]
                if c0 or c1:
                    for p0, p1 in itertools.product([w0, *a0], [w1, *a1]):
                        add_expr(_fts_quote(f'{p0} {p1}'))

        # If a run uses brackets that could break every 3-word run (e.g. w1 [x] w2 [y] w3 ...),
        # emit selective content-word AND pairs across consecutive content words in the run.
        if run.has_brackets:
            content_pieces: list[str] = []
            for tok in run.tokens:
                if tok.kind in ('word', 'affix_bracket') and tok.is_content:
                    pcs = [p for p in re.findall(r'[^\W_]+', tok.fold) if len(p) >= 3 and p not in _COMMON_FUNCTION_WORDS]
                    if pcs:
                        content_pieces.append(pcs[0])
            for i in range(len(content_pieces) - 1):
                add_expr(f'({_fts_quote(content_pieces[i])} AND {_fts_quote(content_pieces[i + 1])})')

    return unique_probe_terms, selective_exprs


def _text_diverges_from_fts_unicode61(text: str) -> bool:
    """Return True when `text` contains characters where FTS5 `unicode61` diverges from
    `_normalize_word_token(...).casefold()` (soft hyphens, zero-width word splitters,
    NFKC compatibility letters/digits/ligatures/fullwidth forms, or multi-char casefold).
    """
    if not text or text.isascii():
        return False
    for ch in _FTS_IGNORABLE_CHARS:
        if ch in text:
            return True
    if text.casefold() != text.lower():
        return True
    if unicodedata.is_normalized('NFKC', text):
        return False
    for ch in text:
        nfkc = unicodedata.normalize('NFKC', ch)
        if nfkc != ch and any(c.isalnum() for c in nfkc):
            return True
    return False


def _normalize_text_words_for_fallback(text: str) -> tuple[frozenset[tuple[str, str]], frozenset[str]]:
    """Build normalized word bigrams and content-word set matching `_tokenize_source_blocks_outgoing`."""
    raw_text = quotation_check._normalize_smart(str(text or ''))
    words: list[str] = []
    content: set[str] = set()
    for m in _SRC_CHUNK_RE.finditer(raw_text):
        chunk = m.group(0)
        parts = re.split(r'--+', chunk) if '--' in chunk else [chunk]
        for part in parts:
            w_norm = _normalize_word_token(part, markdown=False)
            if w_norm:
                fold = w_norm.casefold()
                words.append(fold)
                if _is_content_word(fold):
                    content.add(fold)
    bigrams: set[tuple[str, str]] = set()
    for i in range(len(words) - 1):
        w0 = words[i]
        w1 = words[i + 1]
        if w0 in content or w1 in content:
            bigrams.add((w0, w1))
    return frozenset(bigrams), frozenset(content)


def _build_normalized_fallback_probes(runs: Sequence[_ScanRun]) -> tuple[set[tuple[str, str]], set[str]]:
    """Build normalized bigrams (and bracket-run content words) for the Unicode/NFKC fallback."""
    bigrams: set[tuple[str, str]] = set()
    bracket_content: set[str] = set()
    for run in runs:
        sub_runs: list[list[_InputToken]] = []
        cur: list[_InputToken] = []
        for tok in run.tokens:
            if tok.kind in ('word', 'affix_bracket'):
                cur.append(tok)
                if run.has_brackets and tok.is_content:
                    bracket_content.add(tok.fold)
                    if tok.base_fold and _is_content_word(tok.base_fold):
                        bracket_content.add(tok.base_fold)
            else:
                if cur:
                    sub_runs.append(cur)
                    cur = []
        if cur:
            sub_runs.append(cur)
        for sub in sub_runs:
            for i in range(len(sub) - 1):
                t0 = sub[i]
                t1 = sub[i + 1]
                if not (t0.is_content or t1.is_content):
                    continue
                opts0 = [t0.fold] + ([t0.base_fold] if t0.base_fold and t0.base_fold != t0.fold else [])
                opts1 = [t1.fold] + ([t1.base_fold] if t1.base_fold and t1.base_fold != t1.fold else [])
                for w0 in opts0:
                    for w1 in opts1:
                        bigrams.add((w0, w1))
    return bigrams, bracket_content


def _shard_cache_key(db: Any, lib: Any, work_id: str) -> tuple[str, int, int] | None:
    manifest = getattr(db, 'manifest', None)
    if not isinstance(manifest, Mapping):
        return None
    works_map = manifest.get('works')
    if not isinstance(works_map, Mapping):
        return None
    entry = works_map.get(work_id)
    if not isinstance(entry, Mapping):
        return None
    rel_file = entry.get('shard_file')
    if not isinstance(rel_file, str) or not rel_file:
        return None
    shard_path = exact_index.generations_root(lib) / rel_file
    try:
        st = shard_path.stat()
    except OSError:
        return None
    return (str(shard_path), st.st_mtime_ns, st.st_size)


def _divergent_passages_for_shard(
    sdb: Any,
    cache_key: tuple[str, int, int] | None,
) -> tuple[tuple[str, frozenset[tuple[str, str]], frozenset[str]], ...]:
    """Return cached `(passage_id, norm_bigrams, norm_content)` entries for shard passages
    whose raw text diverges from FTS5 `unicode61` normalization.
    """
    if cache_key is not None:
        with _DIVERGENT_SHARD_CACHE_LOCK:
            cached = _DIVERGENT_SHARD_CACHE.get(cache_key)
            if cached is not None:
                _DIVERGENT_SHARD_CACHE.move_to_end(cache_key)
                return cached

    entries: list[tuple[str, frozenset[tuple[str, str]], frozenset[str]]] = []
    for pid, raw_text in sdb.execute('SELECT id, text FROM passages WHERE boilerplate = 0'):
        if isinstance(raw_text, str) and _text_diverges_from_fts_unicode61(raw_text):
            bigrams, content = _normalize_text_words_for_fallback(raw_text)
            if bigrams or content:
                entries.append((str(pid), bigrams, content))
    result = tuple(entries)

    if cache_key is not None:
        with _DIVERGENT_SHARD_CACHE_LOCK:
            _DIVERGENT_SHARD_CACHE[cache_key] = result
            _DIVERGENT_SHARD_CACHE.move_to_end(cache_key)
            while len(_DIVERGENT_SHARD_CACHE) > _DIVERGENT_SHARD_CACHE_MAX:
                _DIVERGENT_SHARD_CACHE.popitem(last=False)
    return result


def _collect_local_only_candidates(
    db: Any,
    indexed_local_only_work_ids: Sequence[str],
    runs: Sequence[_ScanRun],
    *,
    db_works: dict[str, dict[str, Any]],
    lib: Any,
) -> tuple[list[Any], set[str], bool]:
    """Query FTS5 strictly within indexed Local only works with zero silent eviction,
    plus a normalized fallback for passages containing characters where `unicode61`
    diverges from final matching (e.g., fullwidth Latin, soft hyphens, ligatures, `ß`).

    Returns `(candidate_rows, stale_work_ids, candidate_limit_hit)`.
    Never skips indexed Local only passages when a file's mtime changed on disk;
    instead tracks stale works so coverage warns honestly while still protecting text.
    """
    if not indexed_local_only_work_ids or not runs:
        return [], set(), False

    probe_terms, selective_exprs = _build_fts_queries(runs)
    fallback_bigrams, fallback_bracket_content = _build_normalized_fallback_probes(runs)
    if not probe_terms and not fallback_bigrams and not fallback_bracket_content:
        return [], set(), False

    probe_batches = [
        ' OR '.join(_fts_quote(t) for t in probe_terms[i : i + _FTS_PROBE_BATCH_SIZE])
        for i in range(0, len(probe_terms), _FTS_PROBE_BATCH_SIZE)
    ]
    query_batches = [
        ' OR '.join(selective_exprs[i : i + _FTS_PHRASE_BATCH_SIZE])
        for i in range(0, len(selective_exprs), _FTS_PHRASE_BATCH_SIZE)
    ]

    candidate_rows: list[Any] = []
    seen_pids: set[str] = set()
    stale_work_ids: set[str] = set()
    limit_hit = False
    is_sharded = getattr(db, 'is_sharded', False)

    # Check work-level index currency across all indexed Local only works so stale
    # files are surfaced even when a check finds zero matches.
    for wid in indexed_local_only_work_ids:
        db_work = db_works.get(wid)
        if not isinstance(db_work, dict):
            continue
        raw_files = db_work.get('files')
        file_ids = [f['id'] for f in raw_files if isinstance(f, dict) and isinstance(f.get('id'), str)] if isinstance(raw_files, list) else []
        if file_ids and not lib._current_files({'file_ids': file_ids}, db_work):
            stale_work_ids.add(wid)

    def _accept_row(row: Any, wid: str, db_work: dict[str, Any], shard_pids: set[str] | None) -> bool:
        nonlocal limit_hit
        pid = row['id']
        if pid in seen_pids:
            return True
        try:
            row_data = json.loads(row['data'])
        except ValueError:
            row_data = {}
        if not lib._current_files(row_data, db_work):
            stale_work_ids.add(wid)
        if (shard_pids is not None and len(shard_pids) >= _FTS_MAX_CANDIDATES_PER_SHARD) or len(candidate_rows) >= _FTS_MAX_TOTAL_CANDIDATES:
            limit_hit = True
            return False
        seen_pids.add(pid)
        if shard_pids is not None:
            shard_pids.add(pid)
        candidate_rows.append(row)
        return True

    if is_sharded:
        for wid, sdb in db.iter_work_shards(indexed_local_only_work_ids):
            db_work = db_works.get(wid)
            if db_work is None:
                continue

            shard_pids: set[str] = set()
            fts_probe_hit = bool(probe_batches and query_batches) and any(
                sdb.execute(
                    'SELECT 1 FROM passage_fts WHERE passage_fts MATCH ? LIMIT 1',
                    (probe,),
                ).fetchone()
                is not None
                for probe in probe_batches
            )
            if fts_probe_hit:
                for expr in query_batches:
                    rows = sdb.execute(
                        'SELECT p.* '
                        'FROM passage_fts JOIN passages p ON p.rowid = passage_fts.rowid '
                        'WHERE passage_fts MATCH ? AND p.boilerplate = 0 '
                        'LIMIT ?',
                        (expr, _FTS_MAX_CANDIDATES_PER_SHARD + 1),
                    ).fetchall()
                    if len(rows) > _FTS_MAX_CANDIDATES_PER_SHARD:
                        limit_hit = True
                        rows = rows[:_FTS_MAX_CANDIDATES_PER_SHARD]
                    for row in rows:
                        if not _accept_row(row, wid, db_work, shard_pids):
                            break
                    if limit_hit:
                        break

            # Always check normalization-divergent passages in this shard (cached per immutable shard)
            # even when FTS5 probe missed (e.g. fullwidth Latin or soft-hyphenated Local only prose).
            if not limit_hit and (fallback_bigrams or fallback_bracket_content):
                divergent = _divergent_passages_for_shard(sdb, _shard_cache_key(db, lib, wid))
                matched_div_pids: list[str] = []
                for pid, p_bigrams, p_content in divergent:
                    if pid in seen_pids:
                        continue
                    if (fallback_bigrams and not p_bigrams.isdisjoint(fallback_bigrams)) or (
                        fallback_bracket_content and len(p_content & fallback_bracket_content) >= 2
                    ):
                        matched_div_pids.append(pid)
                for pid_start in range(0, len(matched_div_pids), 200):
                    pid_chunk = tuple(matched_div_pids[pid_start : pid_start + 200])
                    ph = ','.join('?' for _ in pid_chunk)
                    div_rows = sdb.execute(
                        f'SELECT * FROM passages WHERE id IN ({ph}) AND boilerplate = 0',
                        pid_chunk,
                    ).fetchall()
                    for row in div_rows:
                        if not _accept_row(row, wid, db_work, shard_pids):
                            break
                    if limit_hit:
                        break

            if len(candidate_rows) >= _FTS_MAX_TOTAL_CANDIDATES:
                limit_hit = True
                break
    else:
        for wid_start in range(0, len(indexed_local_only_work_ids), 400):
            wid_chunk = tuple(indexed_local_only_work_ids[wid_start : wid_start + 400])
            placeholders = ','.join('?' for _ in wid_chunk)
            for expr in query_batches:
                rows = db.execute(
                    'SELECT p.* '
                    'FROM passage_fts JOIN passages p ON p.rowid = passage_fts.rowid '
                    f'WHERE passage_fts MATCH ? AND p.boilerplate = 0 AND p.work_id IN ({placeholders}) '
                    'LIMIT ?',
                    (expr, *wid_chunk, _FTS_MAX_TOTAL_CANDIDATES + 1),
                ).fetchall()
                if len(rows) > _FTS_MAX_TOTAL_CANDIDATES:
                    limit_hit = True
                    rows = rows[:_FTS_MAX_TOTAL_CANDIDATES]
                for row in rows:
                    wid = row['work_id']
                    db_work = db_works.get(wid)
                    if db_work is None:
                        continue
                    if not _accept_row(row, wid, db_work, None):
                        break
                if limit_hit:
                    break
            if not limit_hit and (fallback_bigrams or fallback_bracket_content):
                matched_legacy_pids: list[str] = []
                for pid, raw_text in db.execute(
                    f'SELECT id, text FROM passages WHERE boilerplate = 0 AND work_id IN ({placeholders})',
                    wid_chunk,
                ):
                    pid_s = str(pid)
                    if pid_s in seen_pids or not isinstance(raw_text, str):
                        continue
                    if not _text_diverges_from_fts_unicode61(raw_text):
                        continue
                    p_bigrams, p_content = _normalize_text_words_for_fallback(raw_text)
                    if (fallback_bigrams and not p_bigrams.isdisjoint(fallback_bigrams)) or (
                        fallback_bracket_content and len(p_content & fallback_bracket_content) >= 2
                    ):
                        matched_legacy_pids.append(pid_s)
                for pid_start in range(0, len(matched_legacy_pids), 200):
                    pid_chunk = tuple(matched_legacy_pids[pid_start : pid_start + 200])
                    ph = ','.join('?' for _ in pid_chunk)
                    div_rows = db.execute(
                        f'SELECT * FROM passages WHERE id IN ({ph}) AND boilerplate = 0',
                        pid_chunk,
                    ).fetchall()
                    for row in div_rows:
                        wid = row['work_id']
                        db_work = db_works.get(wid)
                        if db_work is None:
                            continue
                        if not _accept_row(row, wid, db_work, None):
                            break
                    if limit_hit:
                        break
            if limit_hit:
                break

    return candidate_rows, stale_work_ids, limit_hit


# ---------------------------------------------------------------------------
# Non-structural / body-derived heading sanitization & locator resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _WorkBodyIndex:
    """Normalized full-work body index used to prevent body-derived headings from leaking."""

    shingles_3: frozenset[str]
    shingles_4: frozenset[str]
    short_lines: frozenset[str]
    block_count: int


def _build_work_body_index(db: Any, work_id: str) -> _WorkBodyIndex | None:
    """Build a full-work body shingle/line index across all non-heading blocks of `work_id`.

    Returns `None` when body evidence cannot be loaded or no non-heading body blocks exist,
    so callers fail closed to safe structural labels (`Section N` / `Section`).
    """
    shingles_3: set[str] = set()
    shingles_4: set[str] = set()
    short_lines: set[str] = set()
    block_count = 0
    try:
        for blk in block_records.iter_blocks_for_work(db, work_id):
            if blk.get('kind') == 'heading' or blk.get('is_boilerplate'):
                continue
            raw_text = str(blk.get('text') or '')
            if not raw_text.strip():
                continue
            block_count += 1
            for line in raw_text.splitlines():
                l_words = [
                    _normalize_word_token(w, markdown=False).casefold()
                    for w in line.split()
                ]
                l_words = [w for w in l_words if w]
                if 2 <= len(l_words) <= 12:
                    short_lines.add(' '.join(l_words))
            b_words = [
                _normalize_word_token(w, markdown=False).casefold()
                for w in raw_text.split()
            ]
            b_words = [w for w in b_words if w]
            n_w = len(b_words)
            if 2 <= n_w <= 12:
                short_lines.add(' '.join(b_words))
            if n_w >= 3:
                for k in range(n_w - 2):
                    shingles_3.add(' '.join(b_words[k : k + 3]))
            if n_w >= 4:
                for k in range(n_w - 3):
                    shingles_4.add(' '.join(b_words[k : k + 4]))
    except (OSError, ValueError, sqlite3.Error):
        return None
    if block_count == 0:
        return None
    return _WorkBodyIndex(
        shingles_3=frozenset(shingles_3),
        shingles_4=frozenset(shingles_4),
        short_lines=frozenset(short_lines),
        block_count=block_count,
    )


def _heading_is_structural(raw_heading: str, work_body_index: _WorkBodyIndex | None) -> bool:
    """Return False when a heading appears to carry quoted or verbatim body/poem wording
    anywhere in the work, or when full-work body evidence is unavailable (ADR 0018).
    """
    if work_body_index is None:
        return False
    cleaned = re.sub(r'\s+', ' ', str(raw_heading or '')).strip()
    if not cleaned:
        return False
    # Headings with quotation marks may embed source or secondary quotes
    if any(ch in cleaned for ch in ('"', '“', '”', '«', '»')):
        return False
    if len(cleaned) > 80:
        return False
    words = [
        _normalize_word_token(w, markdown=False).casefold()
        for w in cleaned.split()
    ]
    words = [w for w in words if w]
    if not words or len(words) > 10:
        return False
    # Sentence-like prose lines (ending with terminal punctuation and >= 6 words) without structural prefix
    has_struct_prefix = bool(_STRUCTURAL_HEADING_PREFIX_RE.match(cleaned))
    if len(words) >= 6 and cleaned[-1] in '.!?' and not has_struct_prefix:
        return False
    # Check overlap against all non-heading body blocks across the full work so a heading
    # repeating an opening poem/body line cannot leak even when the match occurs far below.
    heading_phrase = ' '.join(words)
    if not has_struct_prefix:
        if heading_phrase in work_body_index.short_lines:
            return False
        if len(words) >= 3:
            for k in range(len(words) - 2):
                if ' '.join(words[k : k + 3]) in work_body_index.shingles_3:
                    return False
    else:
        if len(words) >= 4:
            for k in range(len(words) - 3):
                if ' '.join(words[k : k + 4]) in work_body_index.shingles_4:
                    return False
        remainder = _STRUCTURAL_PREFIX_STRIP_RE.sub('', cleaned, count=1).strip()
        if remainder:
            rem_words = [
                _normalize_word_token(w, markdown=False).casefold()
                for w in remainder.split()
            ]
            rem_words = [w for w in rem_words if w]
            if len(rem_words) >= 2 and ' '.join(rem_words) in work_body_index.short_lines:
                return False
            if len(rem_words) >= 3:
                for k in range(len(rem_words) - 2):
                    if ' '.join(rem_words[k : k + 3]) in work_body_index.shingles_3:
                        return False
    return True


def _sanitize_section_for_pointer(
    section: Mapping[str, Any],
    *,
    work_body_index: _WorkBodyIndex | None,
    fallback_heading: str = '',
    section_ordinal: int | None = None,
) -> tuple[dict[str, Any], str]:
    """Return `(sanitized_section_copy, safe_section_title)` withholding body-derived headings."""
    raw_title = str(section.get('title') or fallback_heading or '').strip()
    sec_num = section_ordinal if is_strict_int(section_ordinal) and section_ordinal > 0 else (section.get('ordinal') or section.get('number'))
    fallback_label = f'Section {sec_num}' if is_strict_int(sec_num) and sec_num > 0 else 'Section'
    if _heading_is_structural(raw_title, work_body_index):
        safe_title = raw_title
    else:
        safe_title = fallback_label
    sanitized = dict(section)
    sanitized['title'] = safe_title
    sanitized.pop('heading_path', None)
    return sanitized, safe_title


def _resolve_match_locator(
    lib: Any,
    *,
    work: dict[str, Any],
    section: dict[str, Any],
    passage_row: Any,
    matched_blocks: Sequence[dict[str, Any]],
    work_body_index: _WorkBodyIndex | None,
    catalog: dict[str, Any],
    edits: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Resolve the citation locator ladder for a matched Local only passage (zero body wording)."""
    passage_id = str(passage_row['id'])
    sanitized_section, safe_section_title = _sanitize_section_for_pointer(
        section,
        work_body_index=work_body_index,
        fallback_heading=_row_str(passage_row, 'heading'),
    )
    section_event, sb = citations._annotation(edits, sanitized_section['id'], sanitized_section.get('source_bibliography'))
    if edits.get((passage_id, 'bibliography')):
        section_event, sb = citations._annotation(edits, passage_id, section_event)

    try:
        file_ids = json.loads(passage_row['data']).get('file_ids', [])
    except ValueError:
        file_ids = []
    files = [catalog['files'][fid] for fid in file_ids if fid in catalog.get('files', {})]
    source_hashes = {f['id']: f.get('sha256') for f in files if f.get('sha256')}
    std_ref_event = section_event.get('field_events', {}).get('standard_reference', section_event)
    ladder_warnings: list[str] = []

    resolved = citations.resolve_locator_ladder(
        lib,
        list(matched_blocks),
        sanitized_section,
        bib_locator=sb.get('locator'),
        bib_standard_reference=sb.get('standard_reference'),
        bib_standard_reference_verified=citations._verified(section_event, 'standard_reference'),
        bib_standard_reference_evidence=std_ref_event.get('evidence', ''),
        warnings=ladder_warnings,
        work_id=work['id'],
        edition_id=work.get('edition_id'),
        source_hashes=source_hashes,
        witness_targets=[('passage', passage_id), ('section', sanitized_section['id'])],
        work=work,
        edits=edits,
    )
    rung = str(resolved.get('rung') or 'unavailable')
    origin = str(resolved.get('origin') or 'unavailable')
    display = str(resolved.get('display') or resolved.get('value') or '').strip()
    value = str(resolved.get('value') or '').strip()

    # Defense in depth: ensure chapter/section fallbacks never leak non-structural heading text
    if rung == 'chapter_or_section' and value and not _heading_is_structural(value, work_body_index):
        value = safe_section_title
        display = safe_section_title

    return {
        'rung': rung,
        'display': display,
        'value': value,
        'origin': origin,
        'origin_label': str(resolved.get('origin_label') or rung.replace('_', ' ').capitalize()),
        'uses_page_witness': origin == 'page_witness',
        'verified': resolved.get('verified') if isinstance(resolved.get('verified'), bool) else None,
    }


def _resolve_owner_passage_row(db: Any, work_id: str, target_ordinal: int | None, fallback_row: Any) -> Any:
    """Resolve the true owning passage row when a lookback/lookahead match starts outside fallback_row."""
    if not is_strict_int(target_ordinal):
        return fallback_row
    first_ord = fallback_row['first_ordinal']
    last_ord = fallback_row['last_ordinal']
    if first_ord <= target_ordinal <= last_ord:
        return fallback_row
    work_db = exact_index.resolve_work_db(db, work_id)
    if work_db is None:
        return fallback_row
    owner = work_db.execute(
        'SELECT * FROM passages WHERE work_id = ? AND first_ordinal <= ? AND last_ordinal >= ? '
        'ORDER BY first_ordinal LIMIT 1',
        (work_id, target_ordinal, target_ordinal),
    ).fetchone()
    return owner if owner is not None else fallback_row


def _merge_overlapping_candidates(candidates: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge overlapping matched spans into full protected union spans, preserving all source pointers."""
    if not candidates:
        return []
    ordered = sorted(
        candidates,
        key=lambda c: (int(c['global_start']), -int(c['global_end']), str(c['work_id']), str(c['passage_id'])),
    )

    clusters: list[list[dict[str, Any]]] = []
    cur_cluster: list[dict[str, Any]] = []
    cur_end = -1
    for cand in ordered:
        cs = int(cand['global_start'])
        ce = int(cand['global_end'])
        if not cur_cluster:
            cur_cluster = [cand]
            cur_end = ce
        elif cs < cur_end:
            cur_cluster.append(cand)
            if ce > cur_end:
                cur_end = ce
        else:
            clusters.append(cur_cluster)
            cur_cluster = [cand]
            cur_end = ce
    if cur_cluster:
        clusters.append(cur_cluster)

    merged: list[dict[str, Any]] = []
    for cluster in clusters:
        union_start = min(int(c['global_start']) for c in cluster)
        union_end = max(int(c['global_end']) for c in cluster)
        start_seg_idx = min(int(c['start_segment_idx']) for c in cluster)
        end_seg_idx = max(int(c['end_segment_idx']) for c in cluster)
        ranked = sorted(
            cluster,
            key=lambda c: (
                -int(c['matched_word_count']),
                0 if c['is_exact'] else 1,
                -float(c['similarity']),
                -int(c['matched_content_word_count']),
                -(int(c['global_end']) - int(c['global_start'])),
                int(c['global_start']),
                str(c['work_id']),
                str(c['passage_id']),
            ),
        )
        primary = dict(ranked[0])
        primary['global_start'] = union_start
        primary['global_end'] = union_end
        primary['start_segment_idx'] = start_seg_idx
        primary['end_segment_idx'] = end_seg_idx
        primary['merged_candidates'] = ranked[1:]
        merged.append(primary)

    merged.sort(key=lambda c: (int(c['global_start']), int(c['global_end'])))
    return merged


def _next_safe_placeholder_start(text: str) -> int:
    existing = [int(m.group(1)) for m in PLACEHOLDER_RE.finditer(text)]
    return (max(existing) + 1) if existing else 1


# ---------------------------------------------------------------------------
# Server-issued HMAC event receipts
# ---------------------------------------------------------------------------


def _library_receipt_scope(lib: Any) -> str:
    state = getattr(lib, 'state', None)
    if isinstance(state, Path):
        return str(state.resolve())
    return str(state or '')


def _sign_outgoing_event_receipt(lib: Any, *, event_type: str, details: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        {
            'scope': _library_receipt_scope(lib),
            'event_type': event_type,
            'check_id': details.get('check_id'),
            'input_kind': details.get('input_kind'),
            'draft_name': details.get('draft_name', ''),
            'decision': details.get('decision'),
            'match_count': details.get('match_count'),
            'handled_count': details.get('handled_count'),
            'matches_truncated': bool(details.get('matches_truncated', False)),
            'matches': details.get('matches', []),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    ).encode('utf-8')
    mac = hmac.new(_EVENT_RECEIPT_KEY, canonical, hashlib.sha256).hexdigest()
    return f'{_RECEIPT_PREFIX}{mac}'


def verify_outgoing_event_receipt(
    lib: Any,
    *,
    receipt: Any,
    event_type: str,
    details: Mapping[str, Any],
) -> bool:
    """Verify a server-issued outgoing-check event receipt."""
    if not isinstance(receipt, str) or not _RECEIPT_RE.fullmatch(receipt):
        return False
    expected = _sign_outgoing_event_receipt(lib, event_type=event_type, details=details)
    return hmac.compare_digest(receipt, expected)


# ---------------------------------------------------------------------------
# Public check, prepare (withhold/remove), restore, and event recording APIs
# ---------------------------------------------------------------------------


def _build_source_and_locator_for_cand(
    lib: Any,
    *,
    cand: Mapping[str, Any],
    works: Mapping[str, dict[str, Any]],
    catalog: dict[str, Any],
    edits: dict[tuple[str, str], dict[str, Any]],
    db: Any,
    sections_cache: dict[str, dict[str, Any]],
    perm_cache: dict[str, dict[str, Any]],
    work_body_cache: dict[str, _WorkBodyIndex | None],
) -> tuple[dict[str, Any], dict[str, Any]]:
    wid = str(cand['work_id'])
    work = works[wid]
    row = cand['owner_row']
    pindex = cand['pindex']
    b_lo = max(0, min(int(cand['block_lo']), len(pindex.blocks) - 1))
    b_hi = max(b_lo, min(int(cand['block_hi']), len(pindex.blocks) - 1))
    matched_blocks = pindex.blocks[b_lo : b_hi + 1]

    sid = str(row['section_id'])
    section = sections_cache.get(sid)
    if section is None:
        work_db = exact_index.resolve_work_db(db, wid)
        srow = work_db.execute('SELECT ordinal, data FROM sections WHERE id = ?', (sid,)).fetchone() if work_db is not None else None
        if srow:
            section = json.loads(srow['data'])
            sec_ord = srow['ordinal']
            if is_strict_int(sec_ord) and sec_ord > 0 and 'ordinal' not in section:
                section['ordinal'] = sec_ord
        else:
            section = {'id': sid, 'title': _row_str(row, 'heading')}
        sections_cache[sid] = section

    # Scope passage_blocks cleanly to owner_row when lookback/lookahead shifted ownership
    owner_blocks = pindex.blocks
    if str(row['id']) != str(pindex.row['id']):
        loaded_owner = block_records.blocks_in_range(
            db,
            wid,
            int(row['first_ordinal']),
            int(row['last_ordinal']),
        )
        if loaded_owner:
            owner_blocks = loaded_owner

    if wid not in work_body_cache:
        work_body_cache[wid] = _build_work_body_index(db, wid)
    work_body_index = work_body_cache[wid]

    sanitized_section, safe_section_title = _sanitize_section_for_pointer(
        section,
        work_body_index=work_body_index,
        fallback_heading=_row_str(row, 'heading'),
    )
    locator = _resolve_match_locator(
        lib,
        work=work,
        section=sanitized_section,
        passage_row=row,
        matched_blocks=matched_blocks,
        work_body_index=work_body_index,
        catalog=catalog,
        edits=edits,
    )
    scoped_writers, scope_kind = quotation_check._resolve_scoped_writers(
        work=work,
        section=section,
        passage_row=row,
        passage_blocks=owner_blocks,
        matched_blocks=matched_blocks,
        edits=edits,
    )
    if scope_kind == 'work editors' and scoped_writers:
        author_str = ''
        editors_str = '; '.join(scoped_writers)
        contributor_role = 'editor'
    elif scoped_writers:
        author_str = '; '.join(scoped_writers)
        editors_str = ''
        contributor_role = 'author'
    else:
        author_str = ''
        editors_str = ''
        contributor_role = 'unknown'

    perm = perm_cache.get(wid)
    if perm is None:
        perm = ai_permissions.work_permission(lib, wid, catalog=catalog)
        perm_cache[wid] = perm

    source_dict = {
        'work_id': wid,
        'work_title': str(work.get('title') or ''),
        'author': author_str,
        'editors': editors_str,
        'contributor_role': contributor_role,
        'section_id': str(sanitized_section.get('id') or sid),
        'section_title': safe_section_title,
        'passage_id': str(row['id']),
        'ai_permission': 'local_only',
        'permission_origin': str(perm.get('origin') or ''),
        'permission_reason': str(perm.get('reason') or ''),
    }
    return source_dict, locator


def check_outgoing_text(
    lib: Any,
    *,
    file_path: Path | str | None = None,
    raw_bytes: bytes | None = None,
    text: str | None = None,
    fmt: str | None = None,
    filename: str = '',
    input_kind: str = 'text',
    project_id: str | None = None,
    record_events: bool = False,
    request_id: str | None = None,
    producer: str = 'reading_room',
    include_all_works: bool = False,
) -> dict[str, Any]:
    """Compare outgoing text or draft locally against indexed Local only source text.

    When ``include_all_works=True`` (for example, under a Project AI policy enforcing
    ``require_local_only``), every work in the library is treated as restricted for
    this outgoing check so verbatim quotations from any library work are withheld.
    """
    doc = extract_outgoing_document(
        file_path=file_path,
        raw_bytes=raw_bytes,
        text=text,
        fmt=fmt,
        filename=filename,
        input_kind=input_kind,
    )
    cleaned_project_id: str | None = None
    if project_id is not None and str(project_id).strip():
        cleaned_project_id = _clean_id(project_id, 'project')
        store = load_store(lib)
        _require_project(store, cleaned_project_id)
    elif record_events:
        raise OutgoingCheckError('Provide project_id when record_events is true.')

    # Resolve Local only permissions fail-closed BEFORE inspecting index or allowing clear result
    catalog = lib._catalog()
    works, edits = lib._effective(catalog)
    try:
        restricted_work_ids = ai_permissions.local_only_work_ids(lib, catalog=catalog)
    except (OSError, ValueError) as exc:
        raise OutgoingCheckPermissionError(
            f'Cannot verify Local only source permissions before sending: {_safe_error_detail(exc)}'
        ) from None
    if include_all_works:
        all_catalog_wids = {str(wid) for wid in works} | {
            str(wid) for wid in (catalog.get('works') or {}) if isinstance(wid, str) and wid.strip()
        }
        restricted_work_ids = set(restricted_work_ids) | all_catalog_wids

    checked_text = doc.extracted_text
    checked_text_sha256 = _sha256_text(checked_text)
    checked_word_count = len(re.findall(r'\S+', checked_text))
    segments_summary = [
        {
            'area': seg.area,
            'index': seg.index,
            'note_id': seg.note_id,
            'draft_location': seg.draft_location,
            'start': seg.start,
            'end': seg.end,
        }
        for seg in doc.segments
    ]

    warnings: list[str] = []
    local_only_count = len(restricted_work_ids)
    indexed_local_only_ids: list[str] = []
    unindexed_local_only_count = 0
    stale_local_only_work_count = 0
    index_available = True
    incomplete = False
    matches: list[dict[str, Any]] = []
    truncated = False

    if not restricted_work_ids:
        active = lib._active()
        index_available = bool(active)
    else:
        active = lib._active()
        if not active:
            index_available = False
            unindexed_local_only_count = local_only_count
            warnings.append(
                'The local text index has not been built yet; indexed Local only sources cannot be checked until you run sync.'
            )
        else:
            scan_runs = _build_scan_runs(doc)
            try:
                with lib._db() as db:
                    db_works = {r['id']: json.loads(r['data']) for r in db.execute('SELECT id, data FROM works')}
                    indexed_local_only_ids = [wid for wid in sorted(restricted_work_ids) if wid in db_works]
                    unindexed_local_only_count = local_only_count - len(indexed_local_only_ids)
                    if unindexed_local_only_count > 0:
                        warnings.append(
                            f'{unindexed_local_only_count} Local only '
                            f'{"source is" if unindexed_local_only_count == 1 else "sources are"} '
                            'not yet in the local text index and cannot be checked until indexed.'
                        )

                    if indexed_local_only_ids and scan_runs:
                        candidate_rows, stale_work_ids, candidate_limit_hit = _collect_local_only_candidates(
                            db,
                            indexed_local_only_ids,
                            scan_runs,
                            db_works=db_works,
                            lib=lib,
                        )
                        stale_local_only_work_count = len(stale_work_ids)
                        if stale_local_only_work_count > 0:
                            warnings.append(
                                f'{stale_local_only_work_count} Local only '
                                f'{"source changed" if stale_local_only_work_count == 1 else "sources changed"} '
                                'on disk since the last sync; checked using the last indexed text—run sync to update coverage.'
                            )
                        if candidate_limit_hit:
                            incomplete = True
                            warnings.append(
                                'Candidate search reached the per-check safety limit; split this text before sending so every passage is checked.'
                            )

                        passage_cache: dict[str, _PassageIndex] = {}
                        sections_cache: dict[str, dict[str, Any]] = {}
                        perm_cache: dict[str, dict[str, Any]] = {}
                        work_body_cache: dict[str, _WorkBodyIndex | None] = {}
                        raw_candidates: list[dict[str, Any]] = []

                        for row in candidate_rows:
                            pid = row['id']
                            wid = row['work_id']
                            if wid not in works:
                                continue
                            pindex = passage_cache.get(pid)
                            if pindex is None:
                                # Include boundary context BEFORE thresholding so quotes split across
                                # passage boundaries (e.g. 4+4 words) are caught on the first pass.
                                ext_blocks = block_records.blocks_in_range(
                                    db,
                                    wid,
                                    max(0, int(row['first_ordinal']) - _CROSS_PASSAGE_LOOKBACK_BLOCKS),
                                    int(row['last_ordinal']) + _CROSS_PASSAGE_LOOKAHEAD_BLOCKS,
                                )
                                pindex = _build_passage_index(row, ext_blocks)
                                passage_cache[pid] = pindex
                            if not pindex.tokens:
                                continue

                            for run in scan_runs:
                                hits = _find_spans_in_passage(run, checked_text, pindex)
                                for hit in hits:
                                    b_lo = max(0, min(int(hit['block_lo']), len(pindex.blocks) - 1))
                                    first_blk = pindex.blocks[b_lo] if pindex.blocks else {}
                                    first_matched_ord = first_blk.get('global_ordinal')
                                    if not is_strict_int(first_matched_ord):
                                        first_matched_ord = first_blk.get('ordinal')
                                    owner_row = _resolve_owner_passage_row(db, wid, first_matched_ord, row)
                                    raw_candidates.append({
                                        **hit,
                                        'work_id': wid,
                                        'passage_id': str(owner_row['id']),
                                        'owner_row': owner_row,
                                        'pindex': pindex,
                                    })

                        chosen = _merge_overlapping_candidates(raw_candidates)
                        if len(chosen) > MAX_OUTGOING_MATCHES:
                            truncated = True
                            incomplete = True
                            warnings.append(
                                f'Found {len(chosen)} matches; reporting the first {MAX_OUTGOING_MATCHES}. '
                                'Split this text before sending so every match is handled.'
                            )
                            chosen = chosen[:MAX_OUTGOING_MATCHES]

                        placeholder_start = _next_safe_placeholder_start(checked_text)
                        for offset_idx, cand in enumerate(chosen):
                            number = placeholder_start + offset_idx
                            source_dict, locator = _build_source_and_locator_for_cand(
                                lib,
                                cand=cand,
                                works=works,
                                catalog=catalog,
                                edits=edits,
                                db=db,
                                sections_cache=sections_cache,
                                perm_cache=perm_cache,
                                work_body_cache=work_body_cache,
                            )

                            # Preserve distinct overlapping source pointers on merged union spans
                            additional_sources: list[dict[str, Any]] = []
                            seen_src_keys = {(source_dict['work_id'], source_dict['passage_id'])}
                            for extra_cand in cand.get('merged_candidates', []):
                                ekey = (str(extra_cand['work_id']), str(extra_cand['passage_id']))
                                if ekey in seen_src_keys:
                                    continue
                                seen_src_keys.add(ekey)
                                extra_src, extra_loc = _build_source_and_locator_for_cand(
                                    lib,
                                    cand=extra_cand,
                                    works=works,
                                    catalog=catalog,
                                    edits=edits,
                                    db=db,
                                    sections_cache=sections_cache,
                                    perm_cache=perm_cache,
                                    work_body_cache=work_body_cache,
                                )
                                additional_sources.append({
                                    'source': extra_src,
                                    'locator': extra_loc,
                                    'span_start': int(extra_cand['global_start']),
                                    'span_end': int(extra_cand['global_end']),
                                })

                            start_seg = doc.segments[int(cand['start_segment_idx'])]
                            end_seg = doc.segments[int(cand['end_segment_idx'])]
                            g_start = int(cand['global_start'])
                            g_end = int(cand['global_end'])
                            if start_seg is end_seg:
                                draft_loc = start_seg.draft_location
                                seg_start = g_start - start_seg.start
                                seg_end = g_end - start_seg.start
                            else:
                                draft_loc = f'{start_seg.draft_location} – {end_seg.draft_location}'
                                seg_start = max(0, g_start - start_seg.start)
                                seg_end = max(seg_start, g_end - start_seg.start)

                            # Strictly the author's own supplied text slice — zero source wording.
                            author_slice = checked_text[g_start:g_end]
                            author_slice_sha = _sha256_text(author_slice)

                            matches.append({
                                'match_id': f'match_{number}',
                                'number': number,
                                'placeholder': format_placeholder(number),
                                'match_kind': cand['match_kind'],
                                'matched_word_count': int(cand['matched_word_count']),
                                'similarity': round(float(cand['similarity']), 4),
                                'alterations_tolerated': list(cand['alterations_tolerated']),
                                'source': source_dict,
                                'locator': locator,
                                'additional_sources': additional_sources,
                                'span': {
                                    'start': g_start,
                                    'end': g_end,
                                    'length': g_end - g_start,
                                    'area': start_seg.area,
                                    'paragraph_index': start_seg.index,
                                    'note_id': start_seg.note_id,
                                    'draft_location': draft_loc,
                                    'segment_start': seg_start,
                                    'segment_end': seg_end,
                                    'matched_text': author_slice,
                                    'matched_text_sha256': author_slice_sha,
                                },
                            })
                    elif indexed_local_only_ids:
                        # Still check work-level staleness even on short/no-run messages
                        for wid in indexed_local_only_ids:
                            db_work = db_works.get(wid)
                            if not isinstance(db_work, dict):
                                continue
                            raw_files = db_work.get('files')
                            file_ids = (
                                [f['id'] for f in raw_files if isinstance(f, dict) and isinstance(f.get('id'), str)]
                                if isinstance(raw_files, list)
                                else []
                            )
                            if file_ids and not lib._current_files({'file_ids': file_ids}, db_work):
                                stale_local_only_work_count += 1
                        if stale_local_only_work_count > 0:
                            warnings.append(
                                f'{stale_local_only_work_count} Local only '
                                f'{"source changed" if stale_local_only_work_count == 1 else "sources changed"} '
                                'on disk since the last sync; checked using the last indexed text—run sync to update coverage.'
                            )
            except (OutgoingCheckError, OutgoingCheckPermissionError):
                raise
            except (OSError, ValueError, sqlite3.Error) as exc:
                raise OutgoingCheckPermissionError(
                    f'Cannot read local text index to verify Local only sources: {_safe_error_detail(exc)}'
                ) from None

    match_sig = [
        (
            m['source']['work_id'],
            m['source']['passage_id'],
            m['span']['start'],
            m['span']['end'],
            m['span']['matched_text_sha256'],
        )
        for m in matches
    ]
    check_id = stable(
        'ogc',
        doc.input_kind,
        doc.draft_format,
        checked_text_sha256,
        json.dumps(match_sig, separators=(',', ':')),
    )

    has_matches = len(matches) > 0
    events: list[dict[str, Any]] = []
    if has_matches:
        events.append(
            build_outgoing_event(
                event_type=EVENT_MATCH_FOUND,
                check_id=check_id,
                input_kind=doc.input_kind,
                draft_name=doc.draft_name,
                matches=matches,
                total_match_count=len(matches),
                receipt_lib=lib,
            )
        )

    recorded_entries: list[dict[str, Any]] = []
    if record_events and cleaned_project_id is not None and events:
        cleaned_req = (
            validate_identifier(request_id, 'request')
            if request_id is not None and str(request_id).strip()
            else None
        )
        for ev in events:
            ev_req_id = (
                stable('ogcreq', cleaned_req, ev['event_type'])
                if cleaned_req is not None
                else None
            )
            rec = record_outgoing_check_event(
                lib,
                cleaned_project_id,
                event_type=ev['event_type'],
                check_id=ev['details']['check_id'],
                input_kind=ev['details']['input_kind'],
                matches=matches,
                total_match_count=len(matches),
                draft_name=doc.draft_name,
                request_id=ev_req_id,
                producer=producer,
            )
            if rec['entry'] is not None:
                recorded_entries.append(rec['entry'])

    return {
        'check_id': check_id,
        'input_kind': doc.input_kind,
        'draft_format': doc.draft_format,
        'draft_name': doc.draft_name,
        'checked_text_sha256': checked_text_sha256,
        'checked_char_count': len(checked_text),
        'checked_word_count': checked_word_count,
        'extracted_text': checked_text,
        'segments': segments_summary,
        'has_matches': has_matches,
        'match_count': len(matches),
        'truncated': truncated,
        'matches': matches,
        'allowed_decisions': list(OUTGOING_DECISIONS) if has_matches else [],
        'allow_send_anyway': False,
        'coverage': {
            'scope': 'indexed_local_only_quotations',
            'local_only_work_count': local_only_count,
            'indexed_local_only_work_count': len(indexed_local_only_ids),
            'unindexed_local_only_work_count': unindexed_local_only_count,
            'stale_local_only_work_count': stale_local_only_work_count,
            'index_available': index_available,
            'incomplete': incomplete,
            'matches_paraphrase': False,
            'scope_note': SCOPE_NOTE,
            'warnings': warnings,
        },
        'events': events,
        'recorded_entries': recorded_entries,
    }


def _validate_decision(value: Any) -> str:
    if not isinstance(value, str):
        raise OutgoingCheckBypassProhibitedError(
            "Matched Local only text cannot be sent as-is. Choose 'withhold' or 'remove'."
        )
    cleaned = value.strip().lower()
    if cleaned not in OUTGOING_DECISIONS:
        raise OutgoingCheckBypassProhibitedError(
            "Matched Local only text cannot be sent as-is. Choose 'withhold' to replace "
            "matched quotations with placeholders, or 'remove' to remove the matched text before sending."
        )
    return cleaned


def _expand_removal_quotes(text: str, start: int, end: int) -> tuple[int, int]:
    """If removing `[start, end)` leaves an immediately enclosing empty quote pair, remove it too."""
    if start > 0 and end < len(text):
        left = text[start - 1]
        right = text[end]
        if (left == '"' and right == '"') or (left == '“' and right == '”') or (left == '«' and right == '»'):
            return start - 1, end + 1
    return start, end


def apply_outgoing_decisions(
    checked_text: str,
    matches: Sequence[Mapping[str, Any]],
    *,
    check_id: str,
    decision: str | None = None,
    match_decisions: Mapping[str, str] | None = None,
    min_placeholder_number: int = 1,
) -> dict[str, Any]:
    """Apply explicit `withhold` and/or `remove` choices to matched Local only spans."""
    _check_text_utf8_no_nul(checked_text, 'Outgoing text')
    validate_identifier(check_id, 'outgoing check')
    if not is_strict_int(min_placeholder_number) or min_placeholder_number < 1:
        raise OutgoingCheckError('min_placeholder_number must be a positive integer.')

    if not matches:
        return {
            'ready_to_send': True,
            'action_required': False,
            'decision': 'clear',
            'prepared_text': checked_text,
            'baseline_text': checked_text,
            'withheld_count': 0,
            'removed_count': 0,
            'withheld_matches': [],
            'removed_matches': [],
            'restore_map': None,
        }

    resolved_actions: dict[str, str] = {}
    if match_decisions is not None:
        if not isinstance(match_decisions, Mapping):
            raise OutgoingCheckError('match_decisions must be a mapping from match_id to withhold or remove.')
        known_ids = {str(m['match_id']) for m in matches}
        unknown_ids = sorted(set(str(k) for k in match_decisions) - known_ids)
        if unknown_ids:
            raise OutgoingCheckError(f"Unknown match_id(s) in match_decisions: {', '.join(unknown_ids)}.")
        for mid, raw_act in match_decisions.items():
            resolved_actions[str(mid)] = _validate_decision(raw_act)
        if decision is not None:
            default_act = _validate_decision(decision)
            for m in matches:
                resolved_actions.setdefault(str(m['match_id']), default_act)
        missing_ids = [str(m['match_id']) for m in matches if str(m['match_id']) not in resolved_actions]
        if missing_ids:
            raise OutgoingCheckBypassProhibitedError(
                'Every matched Local only span must be either withheld or removed '
                f"(unhandled: {', '.join(missing_ids)})."
            )
    elif decision is not None:
        chosen_act = _validate_decision(decision)
        for m in matches:
            resolved_actions[str(m['match_id'])] = chosen_act
    else:
        return {
            'ready_to_send': False,
            'action_required': True,
            'decision': 'pending',
            'prepared_text': None,
            'baseline_text': None,
            'withheld_count': 0,
            'removed_count': 0,
            'withheld_matches': [],
            'removed_matches': [],
            'restore_map': None,
        }

    ordered = sorted(matches, key=lambda m: (int(m['span']['start']), int(m['span']['end'])))
    prev_end = 0
    for m in ordered:
        s = int(m['span']['start'])
        e = int(m['span']['end'])
        if s < 0 or e <= s or e > len(checked_text) or s < prev_end:
            raise OutgoingCheckError('Matched spans must be valid, ascending, and non-overlapping.')
        prev_end = e

    removed_matches: list[dict[str, Any]] = []
    baseline_parts: list[str] = []
    baseline_cursor = 0
    orig_cursor = 0
    withheld_plan: list[tuple[Mapping[str, Any], int, int, str]] = []

    for m in ordered:
        mid = str(m['match_id'])
        action = resolved_actions[mid]
        s = int(m['span']['start'])
        e = int(m['span']['end'])
        if action == 'remove':
            rem_s, rem_e = _expand_removal_quotes(checked_text, s, e)
            rem_s = max(orig_cursor, rem_s)
            prefix = checked_text[orig_cursor:rem_s]
            if prefix.endswith(' ') and (
                rem_e == len(checked_text)
                or checked_text[rem_e] in (' ', '\n', '\r', '.', ',', ';', ':', '!', '?')
            ):
                prefix = prefix[:-1]
            baseline_parts.append(prefix)
            baseline_cursor += len(prefix)
            orig_cursor = rem_e
            removed_matches.append(dict(m))
        else:
            prefix = checked_text[orig_cursor:s]
            baseline_parts.append(prefix)
            baseline_cursor += len(prefix)
            orig_slice = checked_text[s:e]
            b_start = baseline_cursor
            baseline_parts.append(orig_slice)
            baseline_cursor += len(orig_slice)
            orig_cursor = e
            withheld_plan.append((m, b_start, baseline_cursor, orig_slice))

    baseline_parts.append(checked_text[orig_cursor:])
    baseline_text = ''.join(baseline_parts)

    if not withheld_plan:
        return {
            'ready_to_send': True,
            'action_required': False,
            'decision': 'remove',
            'prepared_text': baseline_text,
            'baseline_text': baseline_text,
            'withheld_count': 0,
            'removed_count': len(removed_matches),
            'withheld_matches': [],
            'removed_matches': removed_matches,
            'restore_map': None,
        }

    placeholder_start = max(_next_safe_placeholder_start(baseline_text), min_placeholder_number)
    used_numbers: set[int] = set()
    prepared_parts: list[str] = []
    b_cursor = 0
    w_cursor = 0
    restore_entries: list[dict[str, Any]] = []
    final_withheld_matches: list[dict[str, Any]] = []

    for idx, (m, b_start, b_end, orig_slice) in enumerate(withheld_plan):
        raw_num = m.get('number')
        preferred_num = (
            raw_num
            if is_strict_int(raw_num) and raw_num >= placeholder_start
            else (placeholder_start + idx)
        )
        placeholder = format_placeholder(preferred_num)
        if (
            preferred_num in used_numbers
            or placeholder in baseline_text[:b_start]
            or placeholder in baseline_text[b_end:]
        ):
            preferred_num = max(placeholder_start, max(used_numbers, default=0) + 1)
            placeholder = format_placeholder(preferred_num)
            while placeholder in baseline_text[:b_start] or placeholder in baseline_text[b_end:]:
                preferred_num += 1
                placeholder = format_placeholder(preferred_num)
        used_numbers.add(preferred_num)

        prefix = baseline_text[b_cursor:b_start]
        prepared_parts.append(prefix)
        w_cursor += len(prefix)

        wh_start = w_cursor
        prepared_parts.append(placeholder)
        w_cursor += len(placeholder)
        wh_end = w_cursor
        b_cursor = b_end

        restore_entries.append({
            'number': preferred_num,
            'placeholder': placeholder,
            'original_text': orig_slice,
            'original_sha256': _sha256_text(orig_slice),
            'original_span': {'start': b_start, 'end': b_end},
            'withheld_span': {'start': wh_start, 'end': wh_end},
            'area': str(m['span'].get('area') or 'text'),
            'draft_location': str(m['span'].get('draft_location') or ''),
            'source_work_id': str(m['source'].get('work_id') or ''),
            'source_passage_id': str(m['source'].get('passage_id') or ''),
        })
        final_withheld_matches.append({
            **dict(m),
            'number': preferred_num,
            'placeholder': placeholder,
        })

    prepared_parts.append(baseline_text[b_cursor:])
    prepared_text = ''.join(prepared_parts)

    restore_map: dict[str, Any] = {
        'schema_version': 1,
        'check_id': check_id,
        'original_sha256': _sha256_text(baseline_text),
        'withheld_sha256': _sha256_text(prepared_text),
        'original_length': len(baseline_text),
        'withheld_length': len(prepared_text),
        'entries': restore_entries,
    }

    overall_decision = 'mixed' if removed_matches and final_withheld_matches else 'withhold'
    return {
        'ready_to_send': True,
        'action_required': False,
        'decision': overall_decision,
        'prepared_text': prepared_text,
        'baseline_text': baseline_text,
        'withheld_count': len(final_withheld_matches),
        'removed_count': len(removed_matches),
        'withheld_matches': final_withheld_matches,
        'removed_matches': removed_matches,
        'restore_map': restore_map,
    }


def prepare_outgoing_text(
    lib: Any,
    *,
    file_path: Path | str | None = None,
    raw_bytes: bytes | None = None,
    text: str | None = None,
    fmt: str | None = None,
    filename: str = '',
    input_kind: str = 'text',
    decision: str | None = None,
    match_decisions: Mapping[str, str] | None = None,
    project_id: str | None = None,
    record_events: bool = False,
    request_id: str | None = None,
    producer: str = 'reading_room',
    min_placeholder_number: int = 1,
    include_all_works: bool = False,
) -> dict[str, Any]:
    """Check outgoing text and apply explicit `withhold` / `remove` choices (never send anyway)."""
    if decision is not None:
        _validate_decision(decision)
    if match_decisions is not None:
        if not isinstance(match_decisions, Mapping):
            raise OutgoingCheckError('match_decisions must be a mapping from match_id to withhold or remove.')
        for _mid, raw_act in match_decisions.items():
            _validate_decision(raw_act)
    if record_events and not (project_id is not None and str(project_id).strip()):
        raise OutgoingCheckError('Provide project_id when record_events is true.')

    check_result = check_outgoing_text(
        lib,
        file_path=file_path,
        raw_bytes=raw_bytes,
        text=text,
        fmt=fmt,
        filename=filename,
        input_kind=input_kind,
        project_id=project_id,
        record_events=False,
        producer=producer,
        include_all_works=include_all_works,
    )

    if check_result['coverage'].get('incomplete') or check_result['truncated']:
        raise OutgoingCheckError(
            'This outgoing-text check hit a safety limit and could not verify every candidate passage. '
            'Split the text into smaller parts and re-run the check before sending.'
        )

    applied = apply_outgoing_decisions(
        check_result['extracted_text'],
        check_result['matches'],
        check_id=check_result['check_id'],
        decision=decision,
        match_decisions=match_decisions,
        min_placeholder_number=min_placeholder_number,
    )

    events_with_raw: list[tuple[dict[str, Any], Sequence[Mapping[str, Any]]]] = []
    if check_result['events']:
        events_with_raw.append((check_result['events'][0], check_result['matches']))
    if applied['removed_matches']:
        ev_rem = build_outgoing_event(
            event_type=EVENT_TEXT_REMOVED,
            check_id=check_result['check_id'],
            input_kind=check_result['input_kind'],
            draft_name=check_result['draft_name'],
            matches=applied['removed_matches'],
            total_match_count=check_result['match_count'],
            handled_count=len(applied['removed_matches']),
            receipt_lib=lib,
        )
        events_with_raw.append((ev_rem, applied['removed_matches']))
    if applied['withheld_matches']:
        ev_wh = build_outgoing_event(
            event_type=EVENT_TEXT_WITHHELD,
            check_id=check_result['check_id'],
            input_kind=check_result['input_kind'],
            draft_name=check_result['draft_name'],
            matches=applied['withheld_matches'],
            total_match_count=check_result['match_count'],
            handled_count=len(applied['withheld_matches']),
            receipt_lib=lib,
        )
        events_with_raw.append((ev_wh, applied['withheld_matches']))

    events = [ev for ev, _ in events_with_raw]

    recorded_entries: list[dict[str, Any]] = []
    if record_events and project_id is not None and str(project_id).strip() and events_with_raw:
        cleaned_pid = _clean_id(project_id, 'project')
        cleaned_req = (
            validate_identifier(request_id, 'request')
            if request_id is not None and str(request_id).strip()
            else None
        )
        for ev, raw_match_list in events_with_raw:
            ev_req_id = (
                stable('ogcreq', cleaned_req, ev['event_type'])
                if cleaned_req is not None
                else None
            )
            rec = record_outgoing_check_event(
                lib,
                cleaned_pid,
                event_type=ev['event_type'],
                check_id=ev['details']['check_id'],
                input_kind=ev['details']['input_kind'],
                matches=raw_match_list,
                total_match_count=ev['details']['match_count'],
                handled_count=ev['details'].get('handled_count'),
                matches_truncated=bool(ev['details'].get('matches_truncated', False)),
                draft_name=check_result['draft_name'],
                request_id=ev_req_id,
                producer=producer,
                _fingerprint_extra={'resolution_mode': applied['decision']},
            )
            if rec['entry'] is not None:
                recorded_entries.append(rec['entry'])

    return {
        'ready_to_send': applied['ready_to_send'],
        'action_required': applied['action_required'],
        'decision': applied['decision'],
        'allow_send_anyway': False,
        'prepared_text': applied['prepared_text'],
        'baseline_text': applied['baseline_text'],
        'withheld_count': applied['withheld_count'],
        'removed_count': applied['removed_count'],
        'restore_map': applied['restore_map'],
        'check': check_result,
        'events': events,
        'recorded_entries': recorded_entries,
    }


# ---------------------------------------------------------------------------
# Restore map validation, bounded exact text restore, and proposal restore
# ---------------------------------------------------------------------------


def _validate_span_dict(raw: Any, label: str, *, max_len: int) -> tuple[int, int]:
    if not isinstance(raw, Mapping):
        raise OutgoingCheckError(f'{label} must be an object with start and end.')
    s = raw.get('start')
    e = raw.get('end')
    if not is_strict_int(s) or not is_strict_int(e) or s < 0 or e <= s or e > max_len:
        raise OutgoingCheckError(f'{label} must have valid integer offsets within [0, {max_len}].')
    return s, e


def validate_restore_map(restore_map: Any) -> dict[str, Any]:
    """Validate a local restore map strictly before restoring text or proposals."""
    try:
        validate_json_depth(restore_map, 'Restore map', max_depth=MAX_JSON_DEPTH)
    except PolicyConfigurationError as exc:
        raise OutgoingCheckError(str(exc)) from None
    if not isinstance(restore_map, Mapping):
        raise OutgoingCheckError('Restore map must be a JSON object.')
    if restore_map.get('schema_version') != 1:
        raise OutgoingCheckError('Unsupported restore map schema_version (expected 1).')
    check_id = validate_identifier(restore_map.get('check_id'), 'outgoing check')

    orig_len = restore_map.get('original_length')
    wh_len = restore_map.get('withheld_length')
    if not is_strict_int(orig_len) or orig_len < 0:
        raise OutgoingCheckError('Restore map original_length must be a non-negative integer.')
    if not is_strict_int(wh_len) or wh_len < 0:
        raise OutgoingCheckError('Restore map withheld_length must be a non-negative integer.')

    raw_entries = restore_map.get('entries')
    if not isinstance(raw_entries, list):
        raise OutgoingCheckError('Restore map entries must be a list.')

    validated_entries: list[dict[str, Any]] = []
    seen_numbers: set[int] = set()
    prev_orig_end = 0
    prev_wh_end = 0
    cum_delta = 0

    for idx, entry in enumerate(raw_entries, start=1):
        if not isinstance(entry, Mapping):
            raise OutgoingCheckError(f'Restore map entry #{idx} must be a JSON object.')
        num = entry.get('number')
        if not is_strict_int(num) or num < 1 or num in seen_numbers:
            raise OutgoingCheckError(f'Restore map entry #{idx} has a missing or duplicate number.')
        seen_numbers.add(num)

        expected_ph = format_placeholder(num)
        ph = entry.get('placeholder')
        if not isinstance(ph, str) or ph != expected_ph:
            raise OutgoingCheckError(f'Restore map entry #{idx} placeholder must be {expected_ph!r}.')

        orig_text = entry.get('original_text')
        _check_text_utf8_no_nul(orig_text, f'Restore map entry #{idx} original_text')
        if not orig_text:
            raise OutgoingCheckError(f'Restore map entry #{idx} original_text cannot be empty.')

        expected_sha = entry.get('original_sha256')
        if expected_sha is not None:
            if not isinstance(expected_sha, str) or expected_sha != _sha256_text(orig_text):
                raise OutgoingCheckError(f'Restore map entry #{idx} original_sha256 does not match original_text.')

        os_, oe = _validate_span_dict(entry.get('original_span'), f'Restore map entry #{idx} original_span', max_len=orig_len)
        ws, we = _validate_span_dict(entry.get('withheld_span'), f'Restore map entry #{idx} withheld_span', max_len=wh_len)
        if oe - os_ != len(orig_text):
            raise OutgoingCheckError(f'Restore map entry #{idx} original_span length does not match original_text.')
        if we - ws != len(ph):
            raise OutgoingCheckError(f'Restore map entry #{idx} withheld_span length does not match placeholder.')
        if os_ < prev_orig_end or ws < prev_wh_end:
            raise OutgoingCheckError('Restore map entries must be ordered and non-overlapping.')
        if ws - prev_wh_end != os_ - prev_orig_end:
            raise OutgoingCheckError(f'Restore map entry #{idx} spans are inconsistent with prior offsets.')

        prev_orig_end = oe
        prev_wh_end = we
        cum_delta += (oe - os_) - (we - ws)
        validated_entries.append({
            'number': num,
            'placeholder': ph,
            'original_text': orig_text,
            'original_sha256': _sha256_text(orig_text),
            'original_span': {'start': os_, 'end': oe},
            'withheld_span': {'start': ws, 'end': we},
        })

    if wh_len + cum_delta != orig_len:
        raise OutgoingCheckError('Restore map original_length and withheld_length are inconsistent with entry spans.')

    return {
        'schema_version': 1,
        'check_id': check_id,
        'original_length': orig_len,
        'withheld_length': wh_len,
        'entries': validated_entries,
    }


def map_withheld_offset_to_original(
    pos: int,
    validated_map: Mapping[str, Any],
    *,
    side: str = 'start',
) -> tuple[int, int | None]:
    """Map a character offset in `withheld_text` back to `original_text`."""
    wh_len = int(validated_map['withheld_length'])
    if not is_strict_int(pos) or pos < 0 or pos > wh_len:
        raise OutgoingCheckError(f'Proposal offset {pos!r} is outside withheld text bounds [0, {wh_len}].')

    cum_delta = 0
    for entry in validated_map['entries']:
        ws = int(entry['withheld_span']['start'])
        we = int(entry['withheld_span']['end'])
        os_ = int(entry['original_span']['start'])
        oe = int(entry['original_span']['end'])
        if pos < ws:
            return pos + cum_delta, None
        if pos == ws:
            return os_, None
        if pos == we:
            return oe, None
        if ws < pos < we:
            return (os_ if side == 'start' else oe), int(entry['number'])
        cum_delta += (oe - os_) - (we - ws)
    return pos + cum_delta, None


def _restore_string_single_pass(
    value: str,
    *,
    pattern: re.Pattern[str] | None,
    ph_to_entry: Mapping[str, Mapping[str, Any]],
    restored_numbers: set[int],
    unmatched_placeholders: list[str],
    budget_used: list[int],
) -> tuple[str, int]:
    """Replace all known placeholders in `value` in a single bounded, non-reentrant pass."""
    _check_text_utf8_no_nul(value, 'Text to restore')

    for m in PLACEHOLDER_RE.finditer(value):
        token = m.group(0)
        if token not in ph_to_entry and token not in unmatched_placeholders:
            unmatched_placeholders.append(token)

    if pattern is None:
        budget_used[0] += len(value)
        if budget_used[0] > MAX_RESTORED_OUTPUT_CHARS:
            raise OutgoingCheckError(
                f'Restored output exceeds the {MAX_RESTORED_OUTPUT_CHARS:,}-character safety limit.'
            )
        return value, 0

    # Pre-calculate exact expanded output length BEFORE allocating the replaced string
    projected_len = len(value)
    match_count = 0
    for m in pattern.finditer(value):
        token = m.group(0)
        entry = ph_to_entry[token]
        projected_len += len(str(entry['original_text'])) - len(token)
        match_count += 1
        if budget_used[0] + projected_len > MAX_RESTORED_OUTPUT_CHARS:
            raise OutgoingCheckError(
                f'Restored output exceeds the {MAX_RESTORED_OUTPUT_CHARS:,}-character safety limit.'
            )

    budget_used[0] += projected_len
    if budget_used[0] > MAX_RESTORED_OUTPUT_CHARS:
        raise OutgoingCheckError(
            f'Restored output exceeds the {MAX_RESTORED_OUTPUT_CHARS:,}-character safety limit.'
        )
    if match_count == 0:
        return value, 0

    count = 0

    def repl(match: re.Match[str]) -> str:
        nonlocal count
        token = match.group(0)
        entry = ph_to_entry[token]
        count += 1
        restored_numbers.add(int(entry['number']))
        return str(entry['original_text'])

    restored = pattern.sub(repl, value)
    return restored, count


def _check_returned_text_placeholder_integrity(
    value: str,
    *,
    entries: Sequence[Mapping[str, Any]],
    ph_to_entry: Mapping[str, Mapping[str, Any]],
    altered_placeholders: list[dict[str, Any]],
    warnings: list[str],
) -> None:
    """Validate returned text for missing, duplicated, reordered, or malformed placeholders."""
    if not entries:
        return

    observed_seq: list[str] = []
    observed_counts: dict[str, int] = {}
    for m in PLACEHOLDER_RE.finditer(value):
        tok = m.group(0)
        if tok in ph_to_entry:
            observed_seq.append(tok)
            observed_counts[tok] = observed_counts.get(tok, 0) + 1

    expected_seq = [str(e['placeholder']) for e in entries]
    for entry in entries:
        tok = str(entry['placeholder'])
        cnt = observed_counts.get(tok, 0)
        if cnt == 0:
            altered_placeholders.append({
                'path': 'text',
                'number': int(entry['number']),
                'placeholder': tok,
                'reason': 'placeholder_missing_in_text',
            })
            warnings.append(f'Returned text is missing withheld placeholder {tok}.')
        elif cnt > 1:
            altered_placeholders.append({
                'path': 'text',
                'number': int(entry['number']),
                'placeholder': tok,
                'reason': 'placeholder_duplicated_in_text',
            })
            warnings.append(f'Returned text duplicated withheld placeholder {tok} ({cnt} times).')

    if len(observed_seq) == len(expected_seq) and all(observed_counts.get(tok, 0) == 1 for tok in expected_seq):
        if observed_seq != expected_seq:
            altered_placeholders.append({
                'path': 'text',
                'number': None,
                'placeholder': ', '.join(observed_seq),
                'reason': 'placeholder_order_changed_in_text',
            })
            warnings.append('Returned text reordered withheld quotation placeholders.')

    for m in _SUSPICIOUS_PLACEHOLDER_RE.finditer(value):
        tok = m.group(0)
        if tok not in ph_to_entry and PLACEHOLDER_RE.fullmatch(tok) is None:
            altered_placeholders.append({
                'path': 'text',
                'number': None,
                'placeholder': tok,
                'reason': 'malformed_placeholder_in_text',
            })
            warnings.append(f'Returned text contains a malformed quotation placeholder ({tok}).')


def _check_proposal_placeholder_integrity(
    obj: Mapping[str, Any],
    *,
    ph_to_entry: Mapping[str, Mapping[str, Any]],
    path_label: str,
    altered_placeholders: list[dict[str, Any]],
    warnings: list[str],
) -> None:
    """Flag structured edit proposals that drop, corrupt, insert, or reorder withheld placeholders."""
    before = obj.get('before')
    after = obj.get('after')
    if not isinstance(before, str) or not isinstance(after, str):
        return

    before_seq: list[str] = []
    before_counts: dict[str, int] = {}
    for m in PLACEHOLDER_RE.finditer(before):
        tok = m.group(0)
        if tok in ph_to_entry:
            before_seq.append(tok)
            before_counts[tok] = before_counts.get(tok, 0) + 1

    after_seq: list[str] = []
    after_counts: dict[str, int] = {}
    for m in PLACEHOLDER_RE.finditer(after):
        tok = m.group(0)
        if tok in ph_to_entry:
            after_seq.append(tok)
            after_counts[tok] = after_counts.get(tok, 0) + 1

    count_mismatch = False
    for tok, cnt in before_counts.items():
        if after_counts.get(tok, 0) != cnt:
            count_mismatch = True
            entry = ph_to_entry[tok]
            altered_placeholders.append({
                'path': path_label,
                'number': int(entry['number']),
                'placeholder': tok,
                'reason': 'placeholder_modified_or_removed_in_after',
            })
            warnings.append(
                f'Proposal at {path_label} altered or removed {tok}; proposals must not edit inside withheld quotations.'
            )

    for tok, cnt in after_counts.items():
        if tok not in before_counts and cnt > 0:
            count_mismatch = True
            entry = ph_to_entry[tok]
            altered_placeholders.append({
                'path': path_label,
                'number': int(entry['number']),
                'placeholder': tok,
                'reason': 'placeholder_inserted_in_after',
            })
            warnings.append(
                f'Proposal at {path_label} inserted {tok} in after where it did not appear in before.'
            )

    if not count_mismatch and before_seq != after_seq:
        altered_placeholders.append({
            'path': path_label,
            'number': None,
            'placeholder': ', '.join(after_seq),
            'reason': 'placeholder_order_changed_in_after',
        })
        warnings.append(
            f'Proposal at {path_label} reordered withheld quotation placeholders between before and after.'
        )

    for m in _SUSPICIOUS_PLACEHOLDER_RE.finditer(after):
        tok = m.group(0)
        if tok not in ph_to_entry and PLACEHOLDER_RE.fullmatch(tok) is None:
            altered_placeholders.append({
                'path': path_label,
                'number': None,
                'placeholder': tok,
                'reason': 'malformed_placeholder_in_after',
            })
            warnings.append(
                f'Proposal at {path_label} contains a malformed quotation placeholder ({tok}).'
            )


def restore_withheld_quotations(
    *,
    restore_map: Mapping[str, Any],
    text: str | None = None,
    proposals: Any = None,
) -> dict[str, Any]:
    """Restore withheld quotations locally in returned text and/or structured proposals."""
    if text is None and proposals is None:
        raise OutgoingCheckError('Provide text and/or proposals to restore.')

    validated_map = validate_restore_map(restore_map)
    entries = validated_map['entries']
    ph_to_entry = {str(e['placeholder']): e for e in entries}
    pattern = (
        re.compile('|'.join(re.escape(ph) for ph in ph_to_entry))
        if ph_to_entry
        else None
    )

    restored_numbers: set[int] = set()
    unmatched_placeholders: list[str] = []
    altered_placeholders: list[dict[str, Any]] = []
    warnings: list[str] = []
    total_restored = 0
    budget_used = [0]

    restored_text: str | None = None
    if text is not None:
        _check_text_utf8_no_nul(text, 'Text to restore')
        _check_returned_text_placeholder_integrity(
            text,
            entries=entries,
            ph_to_entry=ph_to_entry,
            altered_placeholders=altered_placeholders,
            warnings=warnings,
        )
        restored_text, text_count = _restore_string_single_pass(
            text,
            pattern=pattern,
            ph_to_entry=ph_to_entry,
            restored_numbers=restored_numbers,
            unmatched_placeholders=unmatched_placeholders,
            budget_used=budget_used,
        )
        total_restored += text_count

    restored_proposals: Any = None
    if proposals is not None:
        try:
            validate_json_depth(proposals, 'Structured proposals', max_depth=MAX_JSON_DEPTH)
        except PolicyConfigurationError as exc:
            raise OutgoingCheckError(str(exc)) from None

        def transform(node: Any, path_label: str) -> Any:
            nonlocal total_restored
            if isinstance(node, str):
                out_str, cnt = _restore_string_single_pass(
                    node,
                    pattern=pattern,
                    ph_to_entry=ph_to_entry,
                    restored_numbers=restored_numbers,
                    unmatched_placeholders=unmatched_placeholders,
                    budget_used=budget_used,
                )
                total_restored += cnt
                return out_str
            if isinstance(node, list):
                return [transform(item, f'{path_label}[{idx}]') for idx, item in enumerate(node)]
            if isinstance(node, dict):
                _check_proposal_placeholder_integrity(
                    node,
                    ph_to_entry=ph_to_entry,
                    path_label=path_label,
                    altered_placeholders=altered_placeholders,
                    warnings=warnings,
                )
                out_dict: dict[str, Any] = {}
                for key, val in node.items():
                    key_str = str(key)
                    _check_text_utf8_no_nul(key_str, 'Proposal key')
                    budget_used[0] += len(key_str)
                    if budget_used[0] > MAX_RESTORED_OUTPUT_CHARS:
                        raise OutgoingCheckError(
                            f'Restored output exceeds the {MAX_RESTORED_OUTPUT_CHARS:,}-character safety limit.'
                        )
                    out_dict[key] = transform(val, f'{path_label}.{key}')

                if entries:
                    recorded_inside: set[int] = set()

                    def _record_inside(touched_num: int, label_word: str) -> None:
                        if touched_num not in recorded_inside:
                            recorded_inside.add(touched_num)
                            altered_placeholders.append({
                                'path': path_label,
                                'number': touched_num,
                                'placeholder': format_placeholder(touched_num),
                                'reason': 'offset_inside_withheld_placeholder',
                            })
                        warnings.append(
                            f'Proposal at {path_label} references {label_word} inside {format_placeholder(touched_num)}.'
                        )

                    if is_strict_int(out_dict.get('start')) and is_strict_int(out_dict.get('end')):
                        raw_s = int(out_dict['start'])
                        raw_e = int(out_dict['end'])
                        if raw_e < raw_s:
                            raise OutgoingCheckError(f'Proposal at {path_label} has end < start.')
                        new_s, inside_s = map_withheld_offset_to_original(raw_s, validated_map, side='start')
                        new_e, inside_e = map_withheld_offset_to_original(raw_e, validated_map, side='end')
                        out_dict['start'] = new_s
                        out_dict['end'] = new_e
                        for touched in {n for n in (inside_s, inside_e) if n is not None}:
                            _record_inside(touched, 'an offset')
                    if is_strict_int(out_dict.get('start_offset')) and is_strict_int(out_dict.get('end_offset')):
                        raw_s = int(out_dict['start_offset'])
                        raw_e = int(out_dict['end_offset'])
                        if raw_e < raw_s:
                            raise OutgoingCheckError(f'Proposal at {path_label} has end_offset < start_offset.')
                        new_s, inside_s = map_withheld_offset_to_original(raw_s, validated_map, side='start')
                        new_e, inside_e = map_withheld_offset_to_original(raw_e, validated_map, side='end')
                        out_dict['start_offset'] = new_s
                        out_dict['end_offset'] = new_e
                        for touched in {n for n in (inside_s, inside_e) if n is not None}:
                            _record_inside(touched, 'an offset')
                    if is_strict_int(out_dict.get('offset')) and is_strict_int(out_dict.get('length')):
                        raw_off = int(out_dict['offset'])
                        raw_len = int(out_dict['length'])
                        if raw_len < 0:
                            raise OutgoingCheckError(f'Proposal at {path_label} has negative length.')
                        new_s, inside_s = map_withheld_offset_to_original(raw_off, validated_map, side='start')
                        new_e, inside_e = map_withheld_offset_to_original(raw_off + raw_len, validated_map, side='end')
                        out_dict['offset'] = new_s
                        out_dict['length'] = new_e - new_s
                        for touched in {n for n in (inside_s, inside_e) if n is not None}:
                            _record_inside(touched, 'an offset')
                    if is_strict_int(out_dict.get('position')):
                        new_p, inside_p = map_withheld_offset_to_original(int(out_dict['position']), validated_map, side='start')
                        out_dict['position'] = new_p
                        if inside_p is not None:
                            _record_inside(inside_p, 'a position')
                return out_dict
            return node

        restored_proposals = transform(proposals, 'proposals')

    if unmatched_placeholders:
        warnings.append(
            f"Unrecognized quotation placeholder(s) left unrestored: {', '.join(unmatched_placeholders)}."
        )

    return {
        'restored_text': restored_text,
        'restored_proposals': restored_proposals,
        'restored_count': total_restored,
        'restored_numbers': sorted(restored_numbers),
        'unmatched_placeholders': unmatched_placeholders,
        'altered_placeholders': altered_placeholders,
        'touches_withheld_quotations': bool(altered_placeholders),
        'warnings': list(dict.fromkeys(warnings)),
    }


# ---------------------------------------------------------------------------
# Project work-record event builders & verified idempotent recorder
# ---------------------------------------------------------------------------


def _sanitize_match_pointer(raw: Mapping[str, Any], *, action: str | None) -> dict[str, Any]:
    """Convert a match (full or pointer form) into a strict flat zero-source-text pointer."""
    if not isinstance(raw, Mapping):
        raise OutgoingCheckError('Each match pointer must be a JSON object.')
    source = raw.get('source') if isinstance(raw.get('source'), Mapping) else {}
    locator = raw.get('locator') if isinstance(raw.get('locator'), Mapping) else {}
    span = raw.get('span') if isinstance(raw.get('span'), Mapping) else {}

    match_id = validate_identifier(raw.get('match_id'), 'match')
    work_id = validate_identifier(source.get('work_id') or raw.get('work_id'), 'work')
    passage_id = validate_identifier(source.get('passage_id') or raw.get('passage_id'), 'passage')

    work_title = str(source.get('work_title') or raw.get('work_title') or '').strip()[:240]
    section_id = str(source.get('section_id') or raw.get('section_id') or '').strip()[:160]
    section_title = str(source.get('section_title') or raw.get('section_title') or '').strip()[:240]
    locator_display = str(locator.get('display') or raw.get('locator') or '').strip()[:240]
    locator_rung = str(locator.get('rung') or raw.get('locator_rung') or 'unavailable').strip()[:60]
    match_kind = str(raw.get('match_kind') or 'exact').strip()[:40]
    area = str(span.get('area') or raw.get('area') or 'text').strip()[:40]
    draft_location = str(span.get('draft_location') or raw.get('draft_location') or '').strip()[:160]
    span_start = span.get('start', raw.get('span_start'))
    span_end = span.get('end', raw.get('span_end'))
    matched_sha = str(span.get('matched_text_sha256') or raw.get('matched_text_sha256') or '').strip()

    pointer: dict[str, Any] = {
        'match_id': match_id,
        'work_id': work_id,
        'work_title': work_title,
        'section_id': section_id,
        'section_title': section_title,
        'passage_id': passage_id,
        'locator': locator_display,
        'locator_rung': locator_rung,
        'area': area,
        'draft_location': draft_location,
        'match_kind': match_kind,
    }
    if is_strict_int(span_start) and is_strict_int(span_end) and span_start >= 0 and span_end > span_start:
        pointer['span_start'] = span_start
        pointer['span_end'] = span_end
    if re.fullmatch(r'[a-f0-9]{64}', matched_sha):
        pointer['matched_text_sha256'] = matched_sha
    if action is not None:
        pointer['action'] = action
    if action == 'withheld':
        ph = raw.get('placeholder')
        if isinstance(ph, str) and PLACEHOLDER_RE.fullmatch(ph):
            pointer['placeholder'] = ph
    return pointer


def build_outgoing_event(
    *,
    event_type: str,
    check_id: str,
    input_kind: str,
    matches: Sequence[Mapping[str, Any]],
    total_match_count: int | None = None,
    handled_count: int | None = None,
    matches_truncated: bool = False,
    draft_name: str = '',
    receipt_lib: Any | None = None,
) -> dict[str, Any]:
    """Build a ready-to-record, zero-source-text outgoing-check event payload."""
    if event_type not in OUTGOING_EVENT_TYPES:
        raise OutgoingCheckError(
            f"Unsupported outgoing-check event type {event_type!r}. "
            f"Expected one of: {', '.join(OUTGOING_EVENT_TYPES)}."
        )
    cleaned_check_id = validate_identifier(check_id, 'outgoing check')
    if input_kind not in OUTGOING_INPUT_KINDS:
        raise OutgoingCheckError(
            f"Unsupported input_kind; choose one of: {', '.join(OUTGOING_INPUT_KINDS)}."
        )
    if not isinstance(matches, Sequence) or isinstance(matches, (str, bytes)) or len(matches) == 0:
        raise OutgoingCheckError('Outgoing-check event requires at least one matched Local only passage.')

    clean_draft_name = (
        validate_line(draft_name, 'Draft name', maximum=MAX_OUTGOING_DRAFT_NAME, required=False)
        if draft_name
        else ''
    )
    if handled_count is not None:
        if not is_strict_int(handled_count) or handled_count < len(matches):
            raise OutgoingCheckError('handled_count must be an integer >= len(matches).')
        n_handled = int(handled_count)
    else:
        n_handled = len(matches)
    if total_match_count is not None:
        if not is_strict_int(total_match_count) or total_match_count < max(len(matches), n_handled):
            raise OutgoingCheckError('total_match_count must be an integer >= handled_count.')
        match_count = int(total_match_count)
    else:
        match_count = max(len(matches), n_handled)
    action_label = (
        'withheld' if event_type == EVENT_TEXT_WITHHELD else
        'removed' if event_type == EVENT_TEXT_REMOVED else
        None
    )
    pointers = [_sanitize_match_pointer(m, action=action_label) for m in matches[:MAX_EVENT_MATCH_POINTERS]]
    truncated_pointers = bool(
        matches_truncated or len(matches) > MAX_EVENT_MATCH_POINTERS or n_handled > len(pointers)
    )

    kind_label = input_kind.replace('_', ' ')
    plural_m = 'match' if match_count == 1 else 'matches'
    plural_h = 'quotation' if n_handled == 1 else 'quotations'

    details: dict[str, Any] = {
        'check_id': cleaned_check_id,
        'input_kind': input_kind,
        'match_count': match_count,
        'matches': pointers,
        'matches_truncated': truncated_pointers,
    }
    if clean_draft_name:
        details['draft_name'] = clean_draft_name

    if event_type == EVENT_MATCH_FOUND:
        summary = (
            f'Outgoing-text check found {match_count} Local only {plural_m} in {kind_label}.'
        )
    elif event_type == EVENT_TEXT_REMOVED:
        details['decision'] = 'remove'
        details['handled_count'] = n_handled
        summary = (
            f'Removed {n_handled} matched Local only {plural_h} from {kind_label} before sending.'
        )
    else:
        details['decision'] = 'withhold'
        details['handled_count'] = n_handled
        summary = (
            f'Withheld {n_handled} matched Local only {plural_h} from {kind_label} with placeholders before sending.'
        )

    while len(json.dumps(details, ensure_ascii=False).encode('utf-8')) > MAX_DETAILS_BYTES - 1024 and len(details['matches']) > 1:
        details['matches'] = details['matches'][: len(details['matches']) // 2]
        details['matches_truncated'] = True

    event_payload: dict[str, Any] = {
        'event_type': event_type,
        'category': 'record_event',
        'attestation': 'system_recorded',
        'summary': summary,
        'details': details,
    }
    if receipt_lib is not None:
        event_payload['receipt'] = _sign_outgoing_event_receipt(
            receipt_lib,
            event_type=event_type,
            details=details,
        )
    return event_payload


def record_outgoing_check_event(
    lib: Any,
    project_id: str,
    *,
    event_type: str,
    check_id: str,
    input_kind: str = 'text',
    matches: Sequence[Mapping[str, Any]],
    total_match_count: int | None = None,
    handled_count: int | None = None,
    matches_truncated: bool = False,
    draft_name: str = '',
    receipt: str | None = None,
    require_receipt: bool = False,
    request_id: str | None = None,
    producer: str = 'reading_room',
    require_enabled: bool = False,
    _fingerprint_extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Record an outgoing-check event into a Project's tamper-evident work record."""
    cleaned_pid = _clean_id(project_id, 'project')
    cleaned_producer = validate_producer(producer)
    cleaned_request_id = validate_identifier(request_id, 'request') if request_id is not None and str(request_id).strip() else None

    event = build_outgoing_event(
        event_type=event_type,
        check_id=check_id,
        input_kind=input_kind,
        matches=matches,
        total_match_count=total_match_count,
        handled_count=handled_count,
        matches_truncated=matches_truncated,
        draft_name=draft_name,
    )

    if require_receipt or receipt is not None:
        if not verify_outgoing_event_receipt(
            lib,
            receipt=receipt,
            event_type=event['event_type'],
            details=event['details'],
        ):
            raise OutgoingCheckError(
                'Outgoing-check event requires a valid server-issued receipt from check or prepare.'
            )

    store = load_store(lib)
    project = _require_project(store, cleaned_pid)

    entry_id: str | None = None
    conflict_check = None
    details = dict(event['details'])
    if cleaned_request_id is not None:
        fp_payload: dict[str, Any] = {
            'event_type': event['event_type'],
            'check_id': details['check_id'],
            'input_kind': details['input_kind'],
            'decision': details.get('decision'),
            'match_count': details['match_count'],
            'handled_count': details.get('handled_count'),
            'matches_truncated': bool(details.get('matches_truncated', False)),
            'draft_name': details.get('draft_name', ''),
            'matches': details['matches'],
        }
        if _fingerprint_extra:
            fp_payload['extra'] = dict(_fingerprint_extra)
        fingerprint = stable(
            'ogcfp',
            json.dumps(fp_payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
        )
        details['request_id'] = cleaned_request_id
        details['request_fingerprint'] = fingerprint
        entry_id = stable('ogcevt', cleaned_pid, cleaned_request_id)

        def _check_conflict(existing: dict[str, Any]) -> None:
            existing_details = existing.get('details') if isinstance(existing.get('details'), dict) else {}
            if (
                existing.get('entry_type') != event['event_type']
                or existing_details.get('request_fingerprint') != fingerprint
            ):
                raise OutgoingCheckError(
                    'This request_id was already used to record a different outgoing-check event.'
                )

        conflict_check = _check_conflict

    entry = record_project_activity(
        lib,
        cleaned_pid,
        actor=Actor.user(),
        entry_type=event['event_type'],
        summary=event['summary'],
        details=details,
        producer=cleaned_producer,
        category='record_event',
        attestation='system_recorded',
        require_enabled=require_enabled,
        entry_id=entry_id,
        _idempotent=cleaned_request_id is not None,
        _idempotent_conflict_check=conflict_check,
    )

    recorded = entry is not None
    return {
        'recorded': recorded,
        'project_id': project['id'],
        'project_title': str(project.get('title') or ''),
        'work_record_enabled': bool(project.get('work_record_enabled')),
        'event_type': event['event_type'],
        'message': (
            event['summary']
            if recorded
            else 'Project work record is not enabled; outgoing-check event was not recorded.'
        ),
        'entry': entry,
    }
