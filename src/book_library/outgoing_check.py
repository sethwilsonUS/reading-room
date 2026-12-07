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

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import difflib
import hashlib
import json
import re
from pathlib import Path
import sqlite3
from typing import Any
import unicodedata

from . import ai_permissions, block_records, citations, quotation_check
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
_SUSPICIOUS_PLACEHOLDER_RE = re.compile(r'\[Quotation[^\]]{0,80}\]', re.I)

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
MAX_BRACKET_WORDS = 6
_BOUNDARY_TYPO_MIN_RATIO = 0.75
_INTERIOR_TYPO_MIN_RATIO = 0.72
_FTS_WINDOW_WORDS = 28
_FTS_WINDOW_STEP = 18
_FTS_PER_SHARD_LIMIT = 25
_CROSS_PASSAGE_LOOKAHEAD_BLOCKS = 6

SCOPE_NOTE = (
    'Checks indexed Local only sources only. Detects quotation-length exact and '
    'near-exact matches, not paraphrase or unindexed books. Withholding protects '
    'restricted text; it does not verify quotation accuracy.'
)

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
_PLAIN_NOTE_HEADER_RE = re.compile(r'^[ \t]*(?:footnotes|endnotes|notes)[ \t]*:?[ \t]*$', re.I)
_PLAIN_NOTE_DEF_RE = re.compile(r'^[ \t]*(?:\[\^?([A-Za-z0-9_-]+)\]|\^([A-Za-z0-9_-]+)[:.]?|(\d+)\.)[ \t]+(.+)$')


class OutgoingCheckError(ValueError):
    """Raised when outgoing-text check inputs, restore maps, or events are invalid."""


class OutgoingCheckBypassProhibitedError(OutgoingCheckError):
    """Raised when a caller attempts to bypass matched Local only text."""


class OutgoingCheckPermissionError(ExternalAIProhibitedError):
    """Raised when Local only source permissions cannot be verified safely."""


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
    cleaned = cleaned.replace('\u200b', '').replace('\ufeff', '')
    cleaned = unicodedata.normalize('NFKC', cleaned)
    if markdown:
        cleaned = _MD_ESCAPE_RE.sub(r'\1', cleaned)
        cleaned = cleaned.strip('*_`')
    cleaned = cleaned.translate(_DASH_TRANSLATION)
    # Strip outer edge punctuation consistently with quotation_check._strip_edge_punct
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
    char_start: int
    char_end: int
    prefix_bracket: str = ''
    suffix_bracket: str = ''
    base_fold: str = ''
    bracket_word_count: int = 0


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
    """Extract .docx headings, body paragraphs, tables, footnotes, and endnotes safely."""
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
            body_idx = 0
            heading_idx = 0

            def walk_body(node: Any) -> None:
                nonlocal body_idx, heading_idx
                for child in node:
                    if child.tag == quotation_check._W + 'p':
                        level, _label, is_quote = quotation_check._docx_paragraph_style(child, styles)
                        raw_text, _nrefs, _zot = quotation_check._extract_docx_paragraph_runs(child, doc_rels)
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
                    elif child.tag == quotation_check._W + 'tbl':
                        for para in child.iter(quotation_check._W + 'p'):
                            _level, _label, is_quote = quotation_check._docx_paragraph_style(para, styles)
                            raw_text, _nrefs, _zot = quotation_check._extract_docx_paragraph_runs(para, doc_rels)
                            cleaned = raw_text.strip()
                            if cleaned:
                                body_idx += 1
                                area = 'blockquote' if is_quote else 'body'
                                loc = f'Body, blockquote paragraph {body_idx}' if is_quote else f'Body, paragraph {body_idx}'
                                raw_parts.append((area, body_idx, None, loc, cleaned))
                    elif child.tag not in (
                        quotation_check._W + 'sectPr',
                        quotation_check._W + 'del',
                        quotation_check._W + 'moveFrom',
                    ):
                        walk_body(child)

            walk_body(body)

            notes_list: list[tuple[tuple[int, int, str], str, str, str]] = []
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
                    for para in note_el.findall('.//' + quotation_check._W + 'p'):
                        ptxt, _nrefs, _pzot = quotation_check._extract_docx_paragraph_runs(para, note_rels)
                        cleaned = ptxt.strip()
                        if cleaned:
                            chunks.append(cleaned)
                    note_text = '\n'.join(chunks).strip()
                    if note_text:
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
    """Return `(line_without_eol, start, end)` preserving exact offsets for LF/CRLF/CR."""
    lines: list[tuple[str, int, int]] = []
    n = len(text)
    pos = 0
    while pos < n:
        nl = text.find('\n', pos)
        cr = text.find('\r', pos)
        if cr != -1 and (nl == -1 or cr < nl):
            end = cr
            next_pos = cr + 2 if (cr + 1 < n and text[cr + 1] == '\n') else cr + 1
        elif nl != -1:
            end = nl
            next_pos = nl + 1
        else:
            end = n
            next_pos = n
        lines.append((text[pos:end], pos, end))
        pos = next_pos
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

    # For single-paragraph chat messages / work notes / plain text, keep the label crisp.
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

    # Parse trailing footnote/endnote lines with exact offsets
    cur_nid: str | None = None
    cur_start: int = 0
    cur_end: int = 0
    note_count = 0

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

    for line, lstart, lend in note_lines:
        if not line.strip():
            flush_note()
            continue
        if _PLAIN_NOTE_HEADER_RE.fullmatch(line):
            continue
        m = _PLAIN_NOTE_DEF_RE.match(line)
        if m:
            flush_note()
            cur_nid = m.group(1) or m.group(2) or m.group(3)
            cur_start = lstart + m.start(4)
            cur_end = lend
        elif cur_nid is not None:
            cur_end = lend
    flush_note()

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

    clean_filename = validate_line(filename, 'Draft filename', maximum=300, required=False) if filename else ''
    draft_name = clean_filename or (path_obj.name if path_obj is not None else (
        'Chat message' if input_kind == 'chat_message' else
        'Work note' if input_kind == 'work_note' else
        'Draft text' if input_kind == 'draft' else
        'Outgoing text'
    ))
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


def _tokenize_input_segment(seg_text: str, *, markdown: bool = False) -> list[_InputToken]:
    """Tokenize an outgoing segment while keeping exact character spans in `seg_text`."""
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
                    char_start=cstart,
                    char_end=e_end,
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
                    char_start=cstart,
                    char_end=cend,
                )
            )
            i += 1
            continue

        # Bracketed scholarly alterations: [C]opper, [the river], [sic]
        if chunk.startswith('[') and chunk.endswith(']'):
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
                    ts, te = _trim_token_span(combined_raw, cstart, nend, markdown=markdown)
                    tokens.append(
                        _InputToken(
                            kind='affix_bracket',
                            raw=combined_raw,
                            norm=norm,
                            fold=fold,
                            is_content=_is_content_word(fold),
                            char_start=ts,
                            char_end=te,
                            prefix_bracket=inner,
                        )
                    )
                    i += 2
                    continue
            inner_words = [
                _normalize_word_token(w, markdown=markdown)
                for w in chunk[1:-1].split()
            ]
            inner_words = [w for w in inner_words if w]
            norm = ' '.join(inner_words)
            tokens.append(
                _InputToken(
                    kind='bracket',
                    raw=chunk,
                    norm=norm,
                    fold=norm.casefold(),
                    is_content=False,
                    char_start=cstart,
                    char_end=cend,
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
            if base_norm and full_norm:
                combined_raw = seg_text[cstart:nend]
                ts, te = _trim_token_span(combined_raw, cstart, nend, markdown=markdown)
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
                ts, te = _trim_token_span(word_part, cstart, cend - ell_len, markdown=markdown)
                tokens.append(
                    _InputToken(
                        kind='word',
                        raw=word_part,
                        norm=w_norm,
                        fold=fold,
                        is_content=_is_content_word(fold),
                        char_start=ts,
                        char_end=te,
                    )
                )
            tokens.append(
                _InputToken(
                    kind='ellipsis',
                    raw=chunk[-ell_len:],
                    norm='...',
                    fold='...',
                    is_content=False,
                    char_start=cend - ell_len,
                    char_end=cend,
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
                    char_start=cstart,
                    char_end=cstart + ell_len,
                )
            )
            w_norm = _normalize_word_token(word_part, markdown=markdown)
            if w_norm:
                fold = w_norm.casefold()
                ts, te = _trim_token_span(word_part, cstart + ell_len, cend, markdown=markdown)
                tokens.append(
                    _InputToken(
                        kind='word',
                        raw=word_part,
                        norm=w_norm,
                        fold=fold,
                        is_content=_is_content_word(fold),
                        char_start=ts,
                        char_end=te,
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
                        ts, te = _trim_token_span(part, cstart + sub_pos, cstart + sub_pos + part_len, markdown=markdown)
                        tokens.append(
                            _InputToken(
                                kind='word',
                                raw=part,
                                norm=w_norm,
                                fold=fold,
                                is_content=_is_content_word(fold),
                                char_start=ts,
                                char_end=te,
                            )
                        )
                sub_pos += part_len
            i += 1
            continue

        w_norm = _normalize_word_token(chunk, markdown=markdown)
        if w_norm:
            fold = w_norm.casefold()
            ts, te = _trim_token_span(chunk, cstart, cend, markdown=markdown)
            tokens.append(
                _InputToken(
                    kind='word',
                    raw=chunk,
                    norm=w_norm,
                    fold=fold,
                    is_content=_is_content_word(fold),
                    char_start=ts,
                    char_end=te,
                )
            )
        i += 1

    return tokens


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
    extended_tail: bool = False


def _build_passage_index(row: Any, blocks: list[dict[str, Any]], *, extended_tail: bool = False) -> _PassageIndex:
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
        extended_tail=extended_tail,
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
    in_tokens: Sequence[_InputToken],
    seg_text: str,
    pindex: _PassageIndex,
    in_content_set: frozenset[str],
) -> list[dict[str, Any]]:
    """Find all quotation-length exact and near-exact matches of `in_tokens` inside `pindex`."""
    if not in_tokens or not pindex.tokens:
        return []
    # Microsecond pre-filter before running any seed/alignment work
    if len(in_content_set & pindex.content_set) < MIN_EXACT_CONTENT_WORDS:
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
        # Require at least one second matching token shortly ahead (or across an ellipsis)
        # so isolated common words never start wasted extensions.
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

            # Optional 1-token left boundary check for a leading typo or leading bracketed pronoun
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

            # Extend right from (i0, s0)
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
                    # Must bridge to a following matching word inside this span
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
                    # Require at least 2 words matching after the ellipsis within gap limit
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

                # Near-exact single-edit bridging (bounded so paraphrases cannot chain through)
                max_allowed_edits = max(2, (exact_word_matches + 1) // 4)
                if edit_count >= max_allowed_edits or exact_word_matches < 1:
                    break

                # 1. Single-word substitution (or typo)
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

                # 2. Single omitted word from source (deletion in draft)
                if s + 1 < m and two_ahead_match(i, s + 1):
                    segments_src[-1].append(src_tokens[s].fold)
                    edit_count += 1
                    current_run = 0
                    s += 1
                    continue

                # 3. Single inserted word in draft
                if i + 1 < n and two_ahead_match(i + 1, s):
                    segments_in[-1].append(itok.fold)
                    edit_count += 1
                    current_run = 0
                    i += 1
                    continue

                # 4. Adjacent 2-word substitution only on longer already-anchored quotes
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

            # Compute unrounded similarity and content overlap across aligned segments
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

            span_start = in_tokens[i_start].char_start
            span_end = in_tokens[last_matched_i].char_end
            if span_end <= span_start:
                continue
            matched_author_slice = seg_text[span_start:span_end]

            # Cross-check exact scholarly alterations consistently with quotation_check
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
                'seg_start': span_start,
                'seg_end': span_end,
                'is_exact': is_exact,
                'match_kind': 'exact' if is_exact else 'near_exact',
                'matched_word_count': exact_word_matches,
                'matched_content_word_count': matched_content_words,
                'similarity': similarity,
                'content_overlap': content_overlap,
                'alterations_tolerated': list(dict.fromkeys(alterations)),
                'block_lo': b_lo,
                'block_hi': b_hi,
                'reached_passage_tail': (last_matched_s >= m - 3) and (last_matched_i < n - 1),
            })

    return found


# ---------------------------------------------------------------------------
# Candidate retrieval scoped strictly to indexed Local only works
# ---------------------------------------------------------------------------


def _query_terms_from_tokens(in_tokens: Sequence[_InputToken]) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for tok in in_tokens:
        if tok.kind not in ('word', 'affix_bracket'):
            continue
        if not tok.is_content:
            continue
        # Preserve Unicode letters/digits (diacritics, Greek, Hebrew, etc.) for FTS5 unicode61
        pieces = re.findall(r'[^\W_]+', tok.fold)
        for piece in pieces:
            if len(piece) >= 3 and piece not in _COMMON_FUNCTION_WORDS and piece not in seen:
                seen.add(piece)
                terms.append(piece)
    return terms


def _fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _collect_local_only_candidates(
    db: Any,
    indexed_local_only_work_ids: Sequence[str],
    all_window_term_groups: Sequence[list[str]],
    *,
    db_works: dict[str, dict[str, Any]],
    lib: Any,
) -> list[Any]:
    """Query FTS5 strictly within indexed Local only works using shard-level pre-filtering."""
    if not indexed_local_only_work_ids or not all_window_term_groups:
        return []

    # Build deduplicated shard-probe chunks (up to 48 terms per probe) so unrelated
    # Local only shards are skipped in a single fast FTS5 existence check.
    all_unique_terms: list[str] = []
    seen_terms: set[str] = set()
    for group in all_window_term_groups:
        for term in group:
            if term not in seen_terms:
                seen_terms.add(term)
                all_unique_terms.append(term)
    if not all_unique_terms:
        return []

    probe_exprs = [
        ' OR '.join(_fts_quote(t) for t in all_unique_terms[i : i + 48])
        for i in range(0, len(all_unique_terms), 48)
    ]
    window_exprs: list[str] = []
    seen_exprs: set[str] = set()
    for group in all_window_term_groups:
        if not group:
            continue
        expr = ' OR '.join(_fts_quote(t) for t in group[:16])
        if expr not in seen_exprs:
            seen_exprs.add(expr)
            window_exprs.append(expr)

    candidate_rows: list[Any] = []
    seen_pids: set[str] = set()
    is_sharded = getattr(db, 'is_sharded', False)

    if is_sharded:
        for wid, sdb in db.iter_work_shards(indexed_local_only_work_ids):
            db_work = db_works.get(wid)
            if db_work is None:
                continue
            # Fast shard-level skip when none of the draft's content words appear in this work
            if not any(
                sdb.execute(
                    'SELECT 1 FROM passage_fts WHERE passage_fts MATCH ? LIMIT 1',
                    (probe,),
                ).fetchone()
                is not None
                for probe in probe_exprs
            ):
                continue
            for expr in window_exprs:
                rows = sdb.execute(
                    'SELECT p.*, bm25(passage_fts, 1, 2, 1) AS rank '
                    'FROM passage_fts JOIN passages p ON p.rowid = passage_fts.rowid '
                    'WHERE passage_fts MATCH ? AND p.boilerplate = 0 '
                    'ORDER BY rank LIMIT ?',
                    (expr, _FTS_PER_SHARD_LIMIT),
                ).fetchall()
                for row in rows:
                    pid = row['id']
                    if pid in seen_pids:
                        continue
                    try:
                        row_data = json.loads(row['data'])
                    except ValueError:
                        continue
                    if not lib._current_files(row_data, db_work):
                        continue
                    seen_pids.add(pid)
                    candidate_rows.append(row)
    else:
        for wid_start in range(0, len(indexed_local_only_work_ids), 400):
            wid_chunk = tuple(indexed_local_only_work_ids[wid_start : wid_start + 400])
            placeholders = ','.join('?' for _ in wid_chunk)
            for expr in window_exprs:
                rows = db.execute(
                    'SELECT p.*, bm25(passage_fts, 1, 2, 1) AS rank '
                    'FROM passage_fts JOIN passages p ON p.rowid = passage_fts.rowid '
                    f'WHERE passage_fts MATCH ? AND p.boilerplate = 0 AND p.work_id IN ({placeholders}) '
                    'ORDER BY rank LIMIT ?',
                    (expr, *wid_chunk, _FTS_PER_SHARD_LIMIT * max(1, min(len(wid_chunk), 6))),
                ).fetchall()
                for row in rows:
                    pid = row['id']
                    if pid in seen_pids:
                        continue
                    db_work = db_works.get(row['work_id'])
                    if db_work is None:
                        continue
                    try:
                        row_data = json.loads(row['data'])
                    except ValueError:
                        continue
                    if not lib._current_files(row_data, db_work):
                        continue
                    seen_pids.add(pid)
                    candidate_rows.append(row)

    return candidate_rows


def _resolve_match_locator(
    lib: Any,
    *,
    work: dict[str, Any],
    section: dict[str, Any],
    passage_row: Any,
    matched_blocks: Sequence[dict[str, Any]],
    catalog: dict[str, Any],
    edits: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Resolve the citation locator ladder for a matched Local only passage (no source wording)."""
    passage_id = str(passage_row['id'])
    section_event, sb = citations._annotation(edits, section['id'], section.get('source_bibliography'))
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
        section,
        bib_locator=sb.get('locator'),
        bib_standard_reference=sb.get('standard_reference'),
        bib_standard_reference_verified=citations._verified(section_event, 'standard_reference'),
        bib_standard_reference_evidence=std_ref_event.get('evidence', ''),
        warnings=ladder_warnings,
        work_id=work['id'],
        edition_id=work.get('edition_id'),
        source_hashes=source_hashes,
        witness_targets=[('passage', passage_id), ('section', section['id'])],
        work=work,
        edits=edits,
    )
    rung = str(resolved.get('rung') or 'unavailable')
    origin = str(resolved.get('origin') or 'unavailable')
    display = str(resolved.get('display') or resolved.get('value') or '').strip()
    value = str(resolved.get('value') or '').strip()
    return {
        'rung': rung,
        'display': display,
        'value': value,
        'origin': origin,
        'origin_label': str(resolved.get('origin_label') or rung.replace('_', ' ').capitalize()),
        'uses_page_witness': origin == 'page_witness',
        'verified': resolved.get('verified') if isinstance(resolved.get('verified'), bool) else None,
    }


def _resolve_non_overlapping_candidates(candidates: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Select the strongest non-overlapping matches, then sort strictly in reading order."""
    if not candidates:
        return []
    ranked = sorted(
        candidates,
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
    selected: list[dict[str, Any]] = []
    for cand in ranked:
        cs = int(cand['global_start'])
        ce = int(cand['global_end'])
        if any(not (ce <= int(kept['global_start']) or cs >= int(kept['global_end'])) for kept in selected):
            continue
        selected.append(cand)
    selected.sort(key=lambda c: (int(c['global_start']), int(c['global_end'])))
    return selected


def _next_safe_placeholder_start(text: str) -> int:
    existing = [int(m.group(1)) for m in PLACEHOLDER_RE.finditer(text)]
    return (max(existing) + 1) if existing else 1


# ---------------------------------------------------------------------------
# Public check, prepare (withhold/remove), restore, and event recording APIs
# ---------------------------------------------------------------------------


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
) -> dict[str, Any]:
    """Compare outgoing text or draft locally against indexed Local only source text."""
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
    index_available = True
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
            # Tokenize each segment once and collect overlapping FTS5 query windows
            tokenized_segments: list[tuple[_OutgoingSegment, list[_InputToken], frozenset[str]]] = []
            window_term_groups: list[list[str]] = []
            for seg in doc.segments:
                in_tokens = _tokenize_input_segment(seg.text, markdown=doc.markdown_mode)
                content_set = frozenset(t.fold for t in in_tokens if t.is_content)
                if len(content_set) < MIN_EXACT_CONTENT_WORDS:
                    continue
                tokenized_segments.append((seg, in_tokens, content_set))
                word_tokens = [t for t in in_tokens if t.kind in ('word', 'affix_bracket')]
                if len(word_tokens) <= _FTS_WINDOW_WORDS:
                    terms = _query_terms_from_tokens(word_tokens)
                    if terms:
                        window_term_groups.append(terms)
                else:
                    for w_start in range(0, len(word_tokens), _FTS_WINDOW_STEP):
                        win = word_tokens[w_start : w_start + _FTS_WINDOW_WORDS]
                        terms = _query_terms_from_tokens(win)
                        if terms:
                            window_term_groups.append(terms)
                        if w_start + _FTS_WINDOW_WORDS >= len(word_tokens):
                            break

            try:
                db_ctx = lib._db()
            except (OSError, ValueError, sqlite3.Error) as exc:
                raise OutgoingCheckPermissionError(
                    f'Cannot open local text index to verify Local only sources: {_safe_error_detail(exc)}'
                ) from None

            with db_ctx as db:
                db_works = {r['id']: json.loads(r['data']) for r in db.execute('SELECT id, data FROM works')}
                indexed_local_only_ids = [wid for wid in sorted(restricted_work_ids) if wid in db_works]
                unindexed_local_only_count = local_only_count - len(indexed_local_only_ids)
                if unindexed_local_only_count > 0:
                    warnings.append(
                        f'{unindexed_local_only_count} Local only '
                        f'{"source is" if unindexed_local_only_count == 1 else "sources are"} '
                        'not yet in the local text index and cannot be checked until indexed.'
                    )

                if indexed_local_only_ids and tokenized_segments and window_term_groups:
                    candidate_rows = _collect_local_only_candidates(
                        db,
                        indexed_local_only_ids,
                        window_term_groups,
                        db_works=db_works,
                        lib=lib,
                    )
                    passage_cache: dict[str, _PassageIndex] = {}
                    sections_cache: dict[str, dict[str, Any]] = {}
                    perm_cache: dict[str, dict[str, Any]] = {}
                    raw_candidates: list[dict[str, Any]] = []

                    for row in candidate_rows:
                        pid = row['id']
                        wid = row['work_id']
                        if wid not in works:
                            continue
                        pindex = passage_cache.get(pid)
                        if pindex is None:
                            blocks = block_records.blocks_in_range(
                                db, wid, row['first_ordinal'], row['last_ordinal']
                            )
                            pindex = _build_passage_index(row, blocks)
                            passage_cache[pid] = pindex
                        if not pindex.tokens:
                            continue

                        for seg, in_tokens, in_content_set in tokenized_segments:
                            hits = _find_spans_in_passage(in_tokens, seg.text, pindex, in_content_set)
                            if not hits:
                                continue
                            # Handle quotations crossing the end of a passage into adjacent blocks
                            if any(h['reached_passage_tail'] for h in hits) and not pindex.extended_tail:
                                extra_blocks = block_records.blocks_in_range(
                                    db,
                                    wid,
                                    row['first_ordinal'],
                                    row['last_ordinal'] + _CROSS_PASSAGE_LOOKAHEAD_BLOCKS,
                                )
                                if len(extra_blocks) > len(pindex.blocks):
                                    pindex = _build_passage_index(row, extra_blocks, extended_tail=True)
                                    passage_cache[pid] = pindex
                                    hits = _find_spans_in_passage(in_tokens, seg.text, pindex, in_content_set)

                            for hit in hits:
                                raw_candidates.append({
                                    **hit,
                                    'work_id': wid,
                                    'passage_id': pid,
                                    'row': row,
                                    'pindex': pindex,
                                    'segment': seg,
                                    'global_start': seg.start + hit['seg_start'],
                                    'global_end': seg.start + hit['seg_end'],
                                })

                    chosen = _resolve_non_overlapping_candidates(raw_candidates)
                    if len(chosen) > MAX_OUTGOING_MATCHES:
                        truncated = True
                        warnings.append(
                            f'Found {len(chosen)} matches; reporting the first {MAX_OUTGOING_MATCHES}. '
                            'Split this text before sending so every match is handled.'
                        )
                        chosen = chosen[:MAX_OUTGOING_MATCHES]

                    placeholder_start = _next_safe_placeholder_start(checked_text)
                    for offset_idx, cand in enumerate(chosen):
                        number = placeholder_start + offset_idx
                        wid = cand['work_id']
                        work = works[wid]
                        row = cand['row']
                        pindex = cand['pindex']
                        seg = cand['segment']

                        sid = str(row['section_id'])
                        section = sections_cache.get(sid)
                        if section is None:
                            srow = db.execute('SELECT data FROM sections WHERE id = ?', (sid,)).fetchone()
                            section = json.loads(srow['data']) if srow else {'id': sid, 'title': row['section_title']}
                            sections_cache[sid] = section

                        b_lo = max(0, min(cand['block_lo'], len(pindex.blocks) - 1))
                        b_hi = max(b_lo, min(cand['block_hi'], len(pindex.blocks) - 1))
                        matched_blocks = pindex.blocks[b_lo : b_hi + 1]

                        locator = _resolve_match_locator(
                            lib,
                            work=work,
                            section=section,
                            passage_row=row,
                            matched_blocks=matched_blocks,
                            catalog=catalog,
                            edits=edits,
                        )
                        scoped_writers, _scope_kind = quotation_check._resolve_scoped_writers(
                            work=work,
                            section=section,
                            passage_row=row,
                            passage_blocks=pindex.blocks,
                            matched_blocks=matched_blocks,
                            edits=edits,
                        )
                        perm = perm_cache.get(wid)
                        if perm is None:
                            perm = ai_permissions.work_permission(lib, wid, catalog=catalog)
                            perm_cache[wid] = perm

                        g_start = int(cand['global_start'])
                        g_end = int(cand['global_end'])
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
                            'source': {
                                'work_id': wid,
                                'work_title': str(work.get('title') or ''),
                                'author': '; '.join(scoped_writers),
                                'section_id': str(section.get('id') or sid),
                                'section_title': str(section.get('title') or row['section_title'] or ''),
                                'passage_id': str(row['id']),
                                'ai_permission': 'local_only',
                                'permission_origin': str(perm.get('origin') or ''),
                                'permission_reason': str(perm.get('reason') or ''),
                            },
                            'locator': locator,
                            'span': {
                                'start': g_start,
                                'end': g_end,
                                'length': g_end - g_start,
                                'area': seg.area,
                                'paragraph_index': seg.index,
                                'note_id': seg.note_id,
                                'draft_location': seg.draft_location,
                                'segment_start': int(cand['seg_start']),
                                'segment_end': int(cand['seg_end']),
                                'matched_text': author_slice,
                                'matched_text_sha256': author_slice_sha,
                            },
                        })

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
                matches=ev['details']['matches'],
                total_match_count=ev['details']['match_count'],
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
            'index_available': index_available,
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
) -> dict[str, Any]:
    """Apply explicit `withhold` and/or `remove` choices to matched Local only spans."""
    _check_text_utf8_no_nul(checked_text, 'Outgoing text')
    validate_identifier(check_id, 'outgoing check')

    if not matches:
        return {
            'ready_to_send': True,
            'action_required': False,
            'decision': 'clear',
            'prepared_text': checked_text,
            'withheld_count': 0,
            'removed_count': 0,
            'withheld_matches': [],
            'removed_matches': [],
            'restore_map': None,
        }

    # Resolve per-match action strictly in {'withhold', 'remove'} — never allow send_anyway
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
            'withheld_count': 0,
            'removed_count': 0,
            'withheld_matches': [],
            'removed_matches': [],
            'restore_map': None,
        }

    # Validate non-overlapping ascending spans
    ordered = sorted(matches, key=lambda m: (int(m['span']['start']), int(m['span']['end'])))
    prev_end = 0
    for m in ordered:
        s = int(m['span']['start'])
        e = int(m['span']['end'])
        if s < 0 or e <= s or e > len(checked_text) or s < prev_end:
            raise OutgoingCheckError('Matched spans must be valid, ascending, and non-overlapping.')
        prev_end = e

    # Step 1: Apply removals first so restore_map's original coordinates match the exact
    # post-removal baseline (which equals checked_text when zero spans were removed).
    removed_matches: list[dict[str, Any]] = []
    withheld_matches: list[dict[str, Any]] = []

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
            # Collapse redundant horizontal space at the removal seam without altering newlines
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
            withheld_matches.append(dict(m))

    baseline_parts.append(checked_text[orig_cursor:])
    baseline_text = ''.join(baseline_parts)

    # Step 2: Replace every withheld span in baseline_text with its numbered placeholder
    # and build the exact local restore_map.
    if not withheld_plan:
        return {
            'ready_to_send': True,
            'action_required': False,
            'decision': 'remove',
            'prepared_text': baseline_text,
            'withheld_count': 0,
            'removed_count': len(removed_matches),
            'withheld_matches': [],
            'removed_matches': removed_matches,
            'restore_map': None,
        }

    placeholder_start = _next_safe_placeholder_start(baseline_text)
    used_numbers: set[int] = set()
    prepared_parts: list[str] = []
    b_cursor = 0
    w_cursor = 0
    restore_entries: list[dict[str, Any]] = []
    final_withheld_matches: list[dict[str, Any]] = []

    for idx, (m, b_start, b_end, orig_slice) in enumerate(withheld_plan):
        # Preserve original match number when unique and collision-free, else allocate next safe number
        raw_num = m.get('number')
        preferred_num = raw_num if is_strict_int(raw_num) and raw_num >= 1 else (placeholder_start + idx)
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
) -> dict[str, Any]:
    """Check outgoing text and apply explicit `withhold` / `remove` choices (never send anyway)."""
    # Validate any supplied decision upfront so forbidden choices like 'send_anyway' fail immediately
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
    )

    if check_result['truncated'] and (decision is not None or match_decisions is not None):
        raise OutgoingCheckError(
            'This text exceeded the per-check match limit and cannot be prepared safely as one payload. '
            'Split the text into smaller parts and re-run the outgoing-text check.'
        )

    applied = apply_outgoing_decisions(
        check_result['extracted_text'],
        check_result['matches'],
        check_id=check_result['check_id'],
        decision=decision,
        match_decisions=match_decisions,
    )

    events: list[dict[str, Any]] = list(check_result['events'])
    if applied['removed_matches']:
        events.append(
            build_outgoing_event(
                event_type=EVENT_TEXT_REMOVED,
                check_id=check_result['check_id'],
                input_kind=check_result['input_kind'],
                draft_name=check_result['draft_name'],
                matches=applied['removed_matches'],
                total_match_count=check_result['match_count'],
            )
        )
    if applied['withheld_matches']:
        events.append(
            build_outgoing_event(
                event_type=EVENT_TEXT_WITHHELD,
                check_id=check_result['check_id'],
                input_kind=check_result['input_kind'],
                draft_name=check_result['draft_name'],
                matches=applied['withheld_matches'],
                total_match_count=check_result['match_count'],
            )
        )

    recorded_entries: list[dict[str, Any]] = []
    if record_events and project_id is not None and str(project_id).strip() and events:
        cleaned_pid = _clean_id(project_id, 'project')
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
                cleaned_pid,
                event_type=ev['event_type'],
                check_id=ev['details']['check_id'],
                input_kind=ev['details']['input_kind'],
                matches=ev['details']['matches'],
                total_match_count=ev['details']['match_count'],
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
        'withheld_count': applied['withheld_count'],
        'removed_count': applied['removed_count'],
        'restore_map': applied['restore_map'],
        'check': check_result,
        'events': events,
        'recorded_entries': recorded_entries,
    }


# ---------------------------------------------------------------------------
# Restore map validation, exact text restore, and structured proposal restore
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
    """Map a character offset in `withheld_text` back to `original_text`.

    Returns `(original_offset, interior_placeholder_number_or_None)`. When `pos`
    lies strictly inside a placeholder, snaps cleanly to the enclosing original
    boundary (`orig_start` for `side='start'`, `orig_end` for `side='end'`) and
    reports the touched placeholder number so callers can flag it.
    """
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
) -> tuple[str, int]:
    """Replace all known placeholders in `value` in a single non-reentrant pass."""
    _check_text_utf8_no_nul(value, 'Text to restore')
    count = 0

    # Detect any unknown placeholder-shaped tokens before replacing
    for m in PLACEHOLDER_RE.finditer(value):
        token = m.group(0)
        if token not in ph_to_entry and token not in unmatched_placeholders:
            unmatched_placeholders.append(token)

    if pattern is None:
        return value, 0

    def repl(match: re.Match[str]) -> str:
        nonlocal count
        token = match.group(0)
        entry = ph_to_entry[token]
        count += 1
        restored_numbers.add(int(entry['number']))
        return str(entry['original_text'])

    restored = pattern.sub(repl, value)
    return restored, count


def _check_proposal_placeholder_integrity(
    obj: Mapping[str, Any],
    *,
    ph_to_entry: Mapping[str, Mapping[str, Any]],
    path_label: str,
    altered_placeholders: list[dict[str, Any]],
    warnings: list[str],
) -> None:
    """Flag structured edit proposals that drop, corrupt, or alter a withheld placeholder."""
    before = obj.get('before')
    after = obj.get('after')
    if not isinstance(before, str) or not isinstance(after, str):
        return

    before_counts: dict[str, int] = {}
    for m in PLACEHOLDER_RE.finditer(before):
        tok = m.group(0)
        if tok in ph_to_entry:
            before_counts[tok] = before_counts.get(tok, 0) + 1

    after_counts: dict[str, int] = {}
    for m in PLACEHOLDER_RE.finditer(after):
        tok = m.group(0)
        if tok in ph_to_entry:
            after_counts[tok] = after_counts.get(tok, 0) + 1

    for tok, cnt in before_counts.items():
        if after_counts.get(tok, 0) != cnt:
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

    # Also detect malformed partial placeholder text introduced in `after`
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

    restored_text: str | None = None
    if text is not None:
        restored_text, text_count = _restore_string_single_pass(
            text,
            pattern=pattern,
            ph_to_entry=ph_to_entry,
            restored_numbers=restored_numbers,
            unmatched_placeholders=unmatched_placeholders,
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
                    _check_text_utf8_no_nul(str(key), 'Proposal key')
                    out_dict[key] = transform(val, f'{path_label}.{key}')

                # Remap structured position fields referencing withheld_text coordinates
                if entries:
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
                            altered_placeholders.append({
                                'path': path_label,
                                'number': touched,
                                'placeholder': format_placeholder(touched),
                                'reason': 'offset_inside_withheld_placeholder',
                            })
                            warnings.append(
                                f'Proposal at {path_label} references an offset inside {format_placeholder(touched)}.'
                            )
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
                            altered_placeholders.append({
                                'path': path_label,
                                'number': touched,
                                'placeholder': format_placeholder(touched),
                                'reason': 'offset_inside_withheld_placeholder',
                            })
                            warnings.append(
                                f'Proposal at {path_label} references an offset inside {format_placeholder(touched)}.'
                            )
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
                            altered_placeholders.append({
                                'path': path_label,
                                'number': touched,
                                'placeholder': format_placeholder(touched),
                                'reason': 'offset_inside_withheld_placeholder',
                            })
                            warnings.append(
                                f'Proposal at {path_label} references an offset inside {format_placeholder(touched)}.'
                            )
                    if is_strict_int(out_dict.get('position')) and not (
                        is_strict_int(out_dict.get('start')) and is_strict_int(out_dict.get('end'))
                    ):
                        new_p, inside_p = map_withheld_offset_to_original(int(out_dict['position']), validated_map, side='start')
                        out_dict['position'] = new_p
                        if inside_p is not None:
                            altered_placeholders.append({
                                'path': path_label,
                                'number': inside_p,
                                'placeholder': format_placeholder(inside_p),
                                'reason': 'offset_inside_withheld_placeholder',
                            })
                            warnings.append(
                                f'Proposal at {path_label} references a position inside {format_placeholder(inside_p)}.'
                            )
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
# Project work-record event builders & idempotent recorder
# ---------------------------------------------------------------------------


def _sanitize_match_pointer(raw: Mapping[str, Any], *, action: str | None) -> dict[str, Any]:
    """Convert a match (full or pointer form) into a zero-source-text work-record pointer."""
    if not isinstance(raw, Mapping):
        raise OutgoingCheckError('Each match pointer must be a JSON object.')
    source = raw.get('source') if isinstance(raw.get('source'), Mapping) else {}
    locator = raw.get('locator') if isinstance(raw.get('locator'), Mapping) else {}
    span = raw.get('span') if isinstance(raw.get('span'), Mapping) else {}

    work_id = str(source.get('work_id') or raw.get('work_id') or '').strip()
    work_title = str(source.get('work_title') or raw.get('work_title') or '').strip()[:240]
    section_id = str(source.get('section_id') or raw.get('section_id') or '').strip()
    section_title = str(source.get('section_title') or raw.get('section_title') or '').strip()[:240]
    passage_id = str(source.get('passage_id') or raw.get('passage_id') or '').strip()
    locator_display = str(locator.get('display') or raw.get('locator') or '').strip()[:240]
    locator_rung = str(locator.get('rung') or raw.get('locator_rung') or 'unavailable').strip()[:60]
    match_id = str(raw.get('match_id') or '').strip()[:80]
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
    draft_name: str = '',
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

    clean_draft_name = validate_line(draft_name, 'Draft name', maximum=240, required=False) if draft_name else ''
    match_count = int(total_match_count) if is_strict_int(total_match_count) and total_match_count >= len(matches) else len(matches)
    action_label = (
        'withheld' if event_type == EVENT_TEXT_WITHHELD else
        'removed' if event_type == EVENT_TEXT_REMOVED else
        None
    )
    pointers = [_sanitize_match_pointer(m, action=action_label) for m in matches[:MAX_EVENT_MATCH_POINTERS]]
    truncated_pointers = len(matches) > MAX_EVENT_MATCH_POINTERS

    kind_label = input_kind.replace('_', ' ')
    n_handled = len(matches)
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

    # Ensure serialized details fit comfortably inside MAX_DETAILS_BYTES
    while len(json.dumps(details, ensure_ascii=False).encode('utf-8')) > MAX_DETAILS_BYTES - 1024 and len(details['matches']) > 1:
        details['matches'] = details['matches'][: len(details['matches']) // 2]
        details['matches_truncated'] = True

    return {
        'event_type': event_type,
        'category': 'record_event',
        'attestation': 'system_recorded',
        'summary': summary,
        'details': details,
    }


def record_outgoing_check_event(
    lib: Any,
    project_id: str,
    *,
    event_type: str,
    check_id: str,
    input_kind: str = 'text',
    matches: Sequence[Mapping[str, Any]],
    total_match_count: int | None = None,
    draft_name: str = '',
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
        draft_name=draft_name,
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
