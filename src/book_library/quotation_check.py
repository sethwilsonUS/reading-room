"""Quotation check engine for .docx, Markdown, and plain-text drafts.

Compares draft quotations and citation locators against matched library sources
using the citation locator ladder (printed page -> standard reference ->
chapter/section, plus distinctly labelled same-edition page witnesses), detects
embedded quotations from source quotation and attribution evidence ("quoted in"
cases), and stores durable, project-scoped discrepancy acknowledgments that
expire automatically whenever the quoted text or cited locator changes.

All draft parsing and library matching run strictly locally with bounded reads,
safe ZIP/XML parsing, and symlink/FIFO refusal.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import datetime as dt
import difflib
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import re
import stat
from typing import Any
from urllib.parse import unquote, urlsplit
import zipfile

from lxml import etree as LET

from . import block_records, citations
from .ai_policy import (
    MAX_JSON_DEPTH,
    PolicyConfigurationError,
    _fsync_dir,
    _safe_os_error,
    assert_ordinary_path,
    reject_json_constant,
    validate_json_depth,
)
from .local_server import local_base_url
from .passage_curation import passage_credit
from .passage_segments import segments_for_passage
from .projects import ProjectNotFoundError, _clean_id, _require_project, load_store
from .storage import digest, now, stable, uid
from .work_record.models import (
    Actor,
    MAX_ID,
    WorkRecordIntegrityError,
    validate_identifier,
    validate_line,
    validate_multiline,
    validate_producer,
)
from .work_records import (
    _find_committed_entry_locked,
    _flush_pending_activities_locked,
    _flush_pending_delete_locked,
    _flush_pending_governance_locked,
    _preflight_project_activity_locked,
    _work_records_writer,
    project_work_record_generation_locked,
    record_project_activity,
    work_record_store,
)

ACKNOWLEDGMENTS_FILENAME = 'quotation-check-acknowledgments.jsonl'
MAX_DOCX_BYTES = 20 * 1024 * 1024
MAX_TEXT_DRAFT_BYTES = 5 * 1024 * 1024
MAX_DOCX_XML_BYTES = 32 * 1024 * 1024
MAX_DOCX_MEMBERS = 10_000
MAX_DOCX_EXPANDED_BYTES = 100 * 1024 * 1024
MAX_ACK_STORE_BYTES = 16 * 1024 * 1024
MAX_DRAFT_ITEMS = 500
MAX_QUOTE_CHARS = 20_000
MAX_REASON_CHARS = 2_000
MAX_DRAFT_LABEL_CHARS = 300
MAX_ELLIPSIS_GAP_WORDS = 250

SEVERITY_ORDER: tuple[str, ...] = (
    'not_in_library',
    'embedded_quotation',
    'locator_mismatch',
    'wording_drift',
    'verified',
)
SEVERITY_RANK: dict[str, int] = {status: idx for idx, status in enumerate(SEVERITY_ORDER)}
DISCREPANCY_STATUSES: frozenset[str] = frozenset({
    'not_in_library',
    'embedded_quotation',
    'locator_mismatch',
    'wording_drift',
})

STATUS_LABELS: dict[str, str] = {
    'not_in_library': 'Not in library',
    'embedded_quotation': 'Embedded quotation (“quoted in”)',
    'locator_mismatch': 'Locator mismatch',
    'wording_drift': 'Wording drift',
    'verified': 'Verified',
}

_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)

_W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
_R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
_REL = '{http://schemas.openxmlformats.org/package/2006/relationships}'
_MATH_T = '{http://schemas.openxmlformats.org/officeDocument/2006/math}t'

_XML_FORBIDDEN_DECL_RE = re.compile(rb'<!(?:DOCTYPE|ENTITY)\b', re.I)

_STOPWORDS: frozenset[str] = frozenset({
    'a', 'an', 'and', 'are', 'as', 'at', 'be', 'been', 'but', 'by', 'for', 'from',
    'had', 'has', 'have', 'he', 'her', 'his', 'i', 'in', 'into', 'is', 'it', 'its',
    'not', 'of', 'on', 'or', 'our', 'she', 'so', 'that', 'the', 'their', 'them',
    'then', 'there', 'these', 'they', 'this', 'to', 'was', 'we', 'were', 'what',
    'when', 'which', 'who', 'will', 'with', 'you', 'your',
})

_PRONOUN_SUBSTITUTES: frozenset[str] = frozenset({
    'he', 'she', 'it', 'they', 'him', 'her', 'them', 'his', 'their', 'its',
    'this', 'that', 'these', 'those', 'who', 'whom', 'which', 'there', 'here',
    'we', 'us', 'our', 'i', 'me', 'my', 'you', 'your',
})

_SUPERSCRIPT_DIGITS = str.maketrans('⁰¹²³⁴⁵⁶⁷⁸⁹', '0123456789')
_QUOTE_OPEN_CHARS = frozenset({'"', '“'})
_QUOTE_CLOSE_CHARS = frozenset({'"', '”'})

_FORBIDDEN_LOCATOR_RE = re.compile(
    r'\b(?:'
    r'(?:blocks?|paragraphs?|positions?|locations?|offsets?)\s*[-_./:#]*\s*\d+'
    r'|rendered(?:\s+page)?\s*[-_./:#]*\s*\d+'
    r'|pdf\s*(?:page|pg\.?|p\.?|index|num(?:ber)?)\s*[-_./:#]*\s*\d+'
    r'|word\s*(?:page|layout\s+page)\s*[-_./:#]*\s*\d+'
    r')\b',
    re.I,
)

_SCRIPTURE_BOOK_RE = re.compile(
    r'\b((?:[123]\s+)?(?:Genesis|Exodus|Leviticus|Numbers|Deuteronomy|Joshua|Judges|Ruth|'
    r'Samuel|Kings|Chronicles|Ezra|Nehemiah|Esther|Job|Psalms?|Proverbs|Ecclesiastes|'
    r'Song\s+of\s+(?:Songs|Solomon)|Isaiah|Jeremiah|Lamentations|Ezekiel|Daniel|Hosea|'
    r'Joel|Amos|Obadiah|Jonah|Micah|Nahum|Habakkuk|Zephaniah|Haggai|Zechariah|Malachi|'
    r'Matthew|Matt\.?|Mark|Luke|John|Acts|Romans|Corinthians|Cor\.?|Galatians|Gal\.?|'
    r'Ephesians|Eph\.?|Philippians|Phil\.?|Colossians|Col\.?|Thessalonians|Thess\.?|'
    r'Timothy|Tim\.?|Titus|Philemon|Hebrews|Heb\.?|James|Jas\.?|Peter|Pet\.?|Jude|'
    r'Revelation|Rev\.?)\s+\d+:\d+(?:\s*[–-]\s*\d+)?)\b',
    re.I,
)

_QUOTE_INTRO_VERB_RE = re.compile(
    r'(?:'
    r':\s*$'
    r'|\b(?:writes|wrote|argues|argued|notes|noted|observes|observed|says|said|'
    r'asks|asked|states|stated|explains|explained|adds|added|declares|declared|'
    r'remarks|remarked|continues|continued|quotes|quoted|reads|read)\s*,?\s*$'
    r')',
    re.I,
)

_SOURCE_ATTR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r'(?:As|In the words of|According to)\s+([A-Z][A-Za-z.\'’\- ]{1,80}?)\s+'
        r'(?:writes|wrote|argues|argued|notes|noted|observes|observed|says|said|'
        r'asks|asked|puts it|explains|explained|reminds us|declares|declared|comments)',
    ),
    re.compile(
        r'([A-Z][A-Za-z.\'’\- ]{1,80}?)\s+'
        r'(?:writes|wrote|argues|argued|notes|noted|observes|observed|says|said|'
        r'asks|asked|explains|explained|declares|declared)\s*[:,]',
    ),
    re.compile(r'(?:quoted|cited|excerpted)\s+(?:from|in)\s+([^.;\n]{2,120})', re.I),
    re.compile(r'[—–]\s*([A-Z][A-Za-z.\'’\- ]{1,80})\s*$'),
)

_QUOTED_IN_DRAFT_RE = re.compile(r'\b(?:quoted|qtd\.?|cited)\s+in\b', re.I)


class QuotationCheckError(ValueError):
    """Raised when a draft cannot be safely read or parsed."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise QuotationCheckError(message)


def _check_utf8(value: str, label: str) -> None:
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise QuotationCheckError(f'{label} contains invalid Unicode characters.')


def _normalize_smart(text: str) -> str:
    return (
        text.replace('\r\n', '\n')
        .replace('\r', '\n')
        .replace('\u00a0', ' ')
        .replace('\u00ad', '')
        .replace('\u2011', '-')
        .replace('“', '"')
        .replace('”', '"')
        .replace('«', '"')
        .replace('»', '"')
        .replace('‘', "'")
        .replace('’', "'")
    )


def _collapse_ws(text: str) -> str:
    return re.sub(r'\s+', ' ', _normalize_smart(text)).strip()


def normalize_quote_key(text: str) -> str:
    """Canonical representation of quoted text for fingerprint binding."""
    return re.sub(r'\s+', ' ', str(text or '').replace('\r\n', '\n').replace('\r', '\n')).strip()


_CANONICAL_LOCATOR_TYPES = frozenset({
    'page',
    'standard_reference',
    'verse',
    'chapter',
    'section',
    'paragraph',
    'forbidden_ordinal',
})


def _canonicalize_typed_locator(loc_type: str, loc_val: str) -> str:
    cleaned_type = loc_type.strip().lower()
    cleaned_val = _collapse_ws(loc_val)
    if cleaned_type == 'page':
        cleaned_val = re.sub(r'^(?:pp?|pages?)\.?\s*', '', cleaned_val, flags=re.I)
        cleaned_val = re.sub(r'\s*[–-]\s*', '–', cleaned_val).strip()
    elif cleaned_type == 'standard_reference':
        cleaned_val = re.sub(r'\s*[–-]\s*', '-', cleaned_val)
        cleaned_val = re.sub(r'\s*:\s*', ':', cleaned_val)
    elif cleaned_type == 'chapter':
        cleaned_val = re.sub(r'^chap(?:ter)?\.?\s*', '', cleaned_val, flags=re.I).strip('“”"\' ')
    elif cleaned_type == 'section':
        cleaned_val = re.sub(r'^sec(?:tion)?\.?\s*', '', cleaned_val, flags=re.I).strip('“”"\' ')
    if not cleaned_type and not cleaned_val:
        return ''
    return f'{cleaned_type}:{cleaned_val}' if cleaned_type else cleaned_val


def normalize_locator_key(cited_locator: str | dict[str, Any] | None) -> str:
    """Canonical representation of a cited locator for fingerprint binding."""
    if cited_locator is None:
        return ''
    if isinstance(cited_locator, dict):
        loc_type = str(cited_locator.get('type') or '').strip().lower()
        loc_val = str(cited_locator.get('value') or cited_locator.get('raw') or '')
        return _canonicalize_typed_locator(loc_type, loc_val)
    raw_str = _collapse_ws(str(cited_locator))
    if not raw_str:
        return ''
    if ':' in raw_str:
        prefix, rest = raw_str.split(':', 1)
        if prefix.strip().lower() in _CANONICAL_LOCATOR_TYPES:
            return _canonicalize_typed_locator(prefix, rest)
    parsed = parse_draft_locator(raw_str)
    if parsed is not None:
        return _canonicalize_typed_locator(str(parsed.get('type') or ''), str(parsed.get('value') or parsed.get('raw') or ''))
    bare_page = re.fullmatch(
        r'(?:pp?\.?\s*)?(\d+(?:\s*[–-]\s*\d+)?|[ivxlcdm]{1,8}(?:\s*[–-]\s*[ivxlcdm]{1,8})?)',
        raw_str,
        re.I,
    )
    if bare_page:
        return _canonicalize_typed_locator('page', bare_page.group(1))
    return raw_str


def compute_quote_sha256(quote_text: str) -> str:
    return hashlib.sha256(normalize_quote_key(quote_text).encode('utf-8')).hexdigest()


def compute_locator_sha256(cited_locator: str | dict[str, Any] | None) -> str:
    return hashlib.sha256(normalize_locator_key(cited_locator).encode('utf-8')).hexdigest()


# ---------------------------------------------------------------------------
# Safe bounded file & .docx ZIP/XML reading
# ---------------------------------------------------------------------------


def read_strict_draft_bytes(path: Path, *, label: str = 'Draft file', max_bytes: int = MAX_DOCX_BYTES) -> bytes:
    """Read a regular draft file safely without following symlinks or blocking on FIFOs."""
    file_path = Path(path)
    try:
        st = os.lstat(file_path)
    except FileNotFoundError:
        raise QuotationCheckError(f'{label} does not exist.') from None
    except OSError as exc:
        raise QuotationCheckError(f'{label} could not be accessed safely: {_safe_os_error(exc)}') from None
    if stat.S_ISLNK(st.st_mode):
        raise QuotationCheckError(f'{label} must be an ordinary file, not a symlink.')
    if not stat.S_ISREG(st.st_mode):
        raise QuotationCheckError(f'{label} must be an ordinary file.')

    flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK
    try:
        fd = os.open(file_path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise QuotationCheckError(f'{label} must be an ordinary file, not a symlink.') from None
        raise QuotationCheckError(f'{label} could not be opened safely: {_safe_os_error(exc)}') from None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise QuotationCheckError(f'{label} must be an ordinary file.')
        if fst.st_size > max_bytes:
            raise QuotationCheckError(f'{label} exceeds the {max_bytes:,}-byte safety limit.')
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise QuotationCheckError(f'{label} exceeds the {max_bytes:,}-byte safety limit.')
            chunks.append(chunk)
        return b''.join(chunks)
    finally:
        os.close(fd)


def _safe_zip_member_name(name: str) -> None:
    _require(bool(name) and len(name) < 4096, 'Invalid ZIP member name.')
    _require(not name.startswith('/') and not re.match(r'^[A-Za-z]:', name), 'Unsafe absolute ZIP member path.')
    _require('\\' not in name and '\x00' not in name, 'Unsafe ZIP member path.')
    _require(all(part not in ('', '.', '..') for part in name.rstrip('/').split('/')), 'Unsafe ZIP member path traversal.')


def _resolve_zip_rel(member: str, href: str) -> dict[str, Any] | None:
    uri = urlsplit(href)
    if uri.scheme or uri.netloc:
        return None
    path = unquote(uri.path, errors='strict')
    _require(not path.startswith('/') and '\\' not in path and '\x00' not in path, 'Unsafe DOCX relationship reference.')
    target = posixpath.normpath(posixpath.join(posixpath.dirname(member), path)) if path else member
    _safe_zip_member_name(target)
    result: dict[str, Any] = {'member': target}
    if uri.fragment:
        result['element_id'] = unquote(uri.fragment, errors='strict')
    return result


class _SafeDocxPackage:
    def __init__(self, data: bytes) -> None:
        try:
            self.zip = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise QuotationCheckError(f'Invalid .docx archive: {exc}') from None
        try:
            infos = self.zip.infolist()
            _require(len(infos) <= MAX_DOCX_MEMBERS, 'DOCX archive member limit exceeded.')
            names = [info.filename for info in infos]
            _require(len(names) == len(set(names)), 'Duplicate DOCX member names are not allowed.')
            _require(sum(info.file_size for info in infos) <= MAX_DOCX_EXPANDED_BYTES, 'DOCX expanded-size limit exceeded.')
            for info in infos:
                _safe_zip_member_name(info.filename)
                _require(not info.flag_bits & 1, 'Encrypted DOCX members are unsupported.')
                _require(not stat.S_ISLNK(info.external_attr >> 16), 'DOCX symlink members are unsupported.')
            self.names = set(names)
        except Exception:
            self.zip.close()
            raise

    def __enter__(self) -> _SafeDocxPackage:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.zip.close()

    def xml(self, member: str) -> LET._Element:
        _safe_zip_member_name(member)
        _require(member in self.names, f'Missing DOCX member: {member}')
        info = self.zip.getinfo(member)
        _require(info.file_size <= MAX_DOCX_XML_BYTES, f'DOCX XML member exceeds size limit: {member}')
        chunks: list[bytes] = []
        total = 0
        with self.zip.open(member, 'r') as stream:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                _require(total <= MAX_DOCX_XML_BYTES, f'DOCX XML member exceeds expanded size limit: {member}')
                chunks.append(chunk)
        raw = b''.join(chunks)
        _require(not _XML_FORBIDDEN_DECL_RE.search(raw), 'XML DOCTYPE and ENTITY declarations are forbidden.')
        parser = LET.XMLParser(
            resolve_entities=False,
            no_network=True,
            dtd_validation=False,
            load_dtd=False,
            huge_tree=False,
        )
        try:
            root = LET.fromstring(raw, parser=parser)
        except LET.XMLSyntaxError as exc:
            raise QuotationCheckError(f'Invalid XML in {member}: {exc}') from None
        return root

    def relationships(self, member: str) -> dict[str, dict[str, Any]]:
        rel_path = posixpath.join(posixpath.dirname(member), '_rels', posixpath.basename(member) + '.rels')
        if rel_path not in self.names:
            return {}
        result: dict[str, dict[str, Any]] = {}
        for rel in self.xml(rel_path).findall(_REL + 'Relationship'):
            key = rel.get('Id')
            _require(bool(key) and key not in result, 'Missing or duplicate DOCX relationship ID.')
            assert key is not None
            href = rel.get('Target', '')
            target = None if rel.get('TargetMode') == 'External' else _resolve_zip_rel(member, href)
            result[key] = {'href': href, 'target': target, 'type': rel.get('Type', '')}
        return result


# ---------------------------------------------------------------------------
# Draft intermediate representation & .docx / .md / .txt parsers
# ---------------------------------------------------------------------------


@dataclass
class _DraftParagraph:
    area: str  # 'body' | 'blockquote' | 'footnote' | 'endnote'
    index: int
    text: str
    note_refs: list[tuple[int, str, str]]  # (char_offset_in_text, note_type, note_id)
    zotero_spans: list[tuple[int, int, dict[str, Any] | None]]  # (start, end, csl_data)
    note_type: str | None = None
    note_id: str | None = None
    heading: str = ''


@dataclass
class _DraftNote:
    note_type: str  # 'footnote' | 'endnote'
    note_id: str
    text: str
    zotero_spans: list[tuple[int, int, dict[str, Any] | None]]
    italic_spans: list[str] = field(default_factory=list)


@dataclass
class DraftQuotation:
    index: int
    area: str  # 'body' | 'blockquote' | 'footnote' | 'endnote'
    paragraph_index: int
    note_id: str | None
    draft_location: str
    quote_text: str
    citation_text: str
    cited_author: str
    cited_title: str
    cited_locator: dict[str, Any] | None
    draft_mentions_quoted_in: bool
    zotero_detected: bool
    quote_sha256: str
    locator_sha256: str
    had_outer_smart_quotes: bool = False
    note_type: str | None = None


def _parse_zotero_csl_instr(instr_text: str) -> dict[str, Any] | None:
    if 'ZOTERO_ITEM' not in instr_text and 'CSL_CITATION' not in instr_text:
        return None
    idx = instr_text.find('{')
    if idx < 0:
        return None
    raw_json = instr_text[idx:].strip()
    try:
        parsed = json.loads(raw_json, parse_constant=reject_json_constant)
        validate_json_depth(parsed, 'Zotero CSL citation', max_depth=MAX_JSON_DEPTH)
    except (ValueError, PolicyConfigurationError, RecursionError):
        return None
    if isinstance(parsed, dict):
        return parsed
    return None


def _docx_styles_map(pkg: _SafeDocxPackage) -> dict[str, LET._Element]:
    if 'word/styles.xml' not in pkg.names:
        return {}
    root = pkg.xml('word/styles.xml')
    styles: dict[str, LET._Element] = {}
    for node in root.findall(_W + 'style'):
        sid = node.get(_W + 'styleId')
        if sid:
            styles[sid] = node
    return styles


def _docx_paragraph_style(paragraph: LET._Element, styles: dict[str, LET._Element]) -> tuple[int | None, str, bool]:
    ppr = paragraph.find(_W + 'pPr')
    style_el = ppr.find(_W + 'pStyle') if ppr is not None else None
    style_id = style_el.get(_W + 'val', '') if style_el is not None else ''
    outline = ppr.find(_W + 'outlineLvl') if ppr is not None else None
    label = style_id
    seen: set[str] = set()
    current = style_id
    while current in styles and current not in seen:
        seen.add(current)
        node = styles[current]
        name = node.find(_W + 'name')
        if current == style_id and name is not None:
            label = name.get(_W + 'val', label)
        if outline is None:
            nppr = node.find(_W + 'pPr')
            if nppr is not None:
                outline = nppr.find(_W + 'outlineLvl')
        based = node.find(_W + 'basedOn')
        current = based.get(_W + 'val', '') if based is not None else ''

    level: int | None = None
    if outline is not None:
        try:
            val = int(outline.get(_W + 'val', '9'))
            if 0 <= val < 9:
                level = val + 1
        except ValueError:
            pass
    if level is None:
        m = re.search(r'heading\s*([1-9])', label, re.I)
        if m:
            level = int(m.group(1))
        elif label.casefold() == 'title':
            level = 1

    is_quote = bool(re.search(r'quote|blockquote|extract', label, re.I))
    if not is_quote and level is None and ppr is not None:
        ind = ppr.find(_W + 'ind')
        if ind is not None:
            for attr in (_W + 'left', _W + 'start'):
                raw_ind = ind.get(attr)
                if raw_ind is not None:
                    try:
                        if int(raw_ind) >= 360:
                            is_quote = True
                            break
                    except ValueError:
                        pass
    return level, label, is_quote


def _extract_docx_paragraph_runs(
    paragraph: LET._Element,
    rels: dict[str, dict[str, Any]],
) -> tuple[str, list[tuple[int, str, str]], list[tuple[int, int, dict[str, Any] | None]]]:
    parts: list[str] = []
    pos = 0
    note_refs: list[tuple[int, str, str]] = []
    zotero_spans: list[tuple[int, int, dict[str, Any] | None]] = []

    field_state: str | None = None  # None | 'instr' | 'display'
    field_instr: list[str] = []
    field_display_start = 0
    field_csl: dict[str, Any] | None = None
    in_zotero_link = False
    link_start = 0

    def append_text(txt: str) -> None:
        nonlocal pos
        if txt:
            _check_utf8(txt, 'DOCX draft text')
            parts.append(txt)
            pos += len(txt)

    def visit(el: LET._Element) -> None:
        nonlocal field_state, field_instr, field_display_start, field_csl, in_zotero_link, link_start
        tag = el.tag
        if tag in (_W + 'del', _W + 'moveFrom'):
            return
        if tag == _W + 'fldSimple':
            instr = el.get(_W + 'instr', '')
            csl = _parse_zotero_csl_instr(instr)
            start = pos
            for child in el:
                visit(child)
            if csl is not None or 'ZOTERO' in instr.upper():
                zotero_spans.append((start, pos, csl))
            return
        if tag == _W + 'fldChar':
            ftype = el.get(_W + 'fldCharType', '')
            if ftype == 'begin':
                field_state = 'instr'
                field_instr = []
                field_csl = None
            elif ftype == 'separate':
                field_csl = _parse_zotero_csl_instr(''.join(field_instr))
                field_state = 'display'
                field_display_start = pos
            elif ftype == 'end':
                if field_state == 'display' and (
                    field_csl is not None or 'ZOTERO' in ''.join(field_instr).upper()
                ):
                    zotero_spans.append((field_display_start, pos, field_csl))
                field_state = None
                field_instr = []
                field_csl = None
            return
        if tag == _W + 'instrText':
            if field_state == 'instr' and el.text:
                field_instr.append(el.text)
            return
        if tag == _W + 'hyperlink':
            rel = rels.get(el.get(_R + 'id', ''), {})
            href = str(rel.get('href') or '')
            is_zot = 'zotero.org/' in href.lower()
            prev = in_zotero_link
            prev_start = link_start
            if is_zot:
                in_zotero_link = True
                link_start = pos
            for child in el:
                visit(child)
            if is_zot:
                zotero_spans.append((link_start, pos, None))
                in_zotero_link = prev
                link_start = prev_start
            return
        if tag in (_W + 't', _MATH_T):
            if field_state != 'instr' and el.text:
                append_text(el.text)
            return
        if tag == _W + 'tab':
            if field_state != 'instr':
                append_text(' ')
            return
        if tag in (_W + 'br', _W + 'cr'):
            if field_state != 'instr' and el.get(_W + 'type') != 'page':
                append_text('\n')
            return
        if tag == _W + 'noBreakHyphen':
            if field_state != 'instr':
                append_text('-')
            return
        if tag == _W + 'softHyphen':
            return
        if tag in (_W + 'footnoteReference', _W + 'endnoteReference'):
            if field_state != 'instr':
                ntype = 'footnote' if tag == _W + 'footnoteReference' else 'endnote'
                nid = el.get(_W + 'id', '').strip()
                if nid:
                    note_refs.append((pos, ntype, nid))
            return
        if tag in (_W + 'footnoteRef', _W + 'endnoteRef'):
            return
        for child in el:
            visit(child)

    visit(paragraph)
    return ''.join(parts), note_refs, zotero_spans


def _extract_docx_italic_spans(paragraph: LET._Element) -> list[str]:
    """Collect contiguous italic text spans from runs in a DOCX paragraph (e.g. book titles)."""
    spans: list[str] = []
    cur: list[str] = []
    field_state: str | None = None

    def flush() -> None:
        nonlocal cur
        if cur:
            joined = re.sub(r'\s+', ' ', ''.join(cur)).strip()
            if joined:
                spans.append(joined)
            cur = []

    def run_is_italic(run_el: LET._Element) -> bool:
        rpr = run_el.find(_W + 'rPr')
        if rpr is None:
            return False
        ital = rpr.find(_W + 'i')
        if ital is None:
            return False
        raw_val = (ital.get(_W + 'val') or '').strip().lower()
        return raw_val not in ('0', 'false', 'off')

    def visit(el: LET._Element, inherited_italic: bool = False) -> None:
        nonlocal field_state
        tag = el.tag
        if tag in (_W + 'del', _W + 'moveFrom'):
            return
        if tag == _W + 'fldChar':
            ftype = el.get(_W + 'fldCharType', '')
            if ftype == 'begin':
                field_state = 'instr'
            elif ftype == 'separate':
                field_state = 'display'
            elif ftype == 'end':
                field_state = None
            return
        if tag == _W + 'instrText':
            return
        if tag == _W + 'r':
            is_it = run_is_italic(el)
            if not is_it:
                flush()
            for child in el:
                visit(child, is_it)
            return
        if tag in (_W + 't', _MATH_T):
            if field_state != 'instr' and el.text:
                if inherited_italic:
                    cur.append(el.text)
                else:
                    flush()
            return
        if tag == _W + 'tab':
            if field_state != 'instr':
                if inherited_italic:
                    cur.append(' ')
                else:
                    flush()
            return
        if tag in (_W + 'br', _W + 'cr'):
            flush()
            return
        for child in el:
            visit(child, inherited_italic)

    visit(paragraph, False)
    flush()
    return spans


def _extract_markdown_italic_spans(raw_text: str) -> list[str]:
    """Extract *italic* and _italic_ spans from Markdown note text before stripping inline syntax."""
    spans: list[str] = []
    # Match single *...* (not **...**) and word-bounded _..._ (not __...__)
    for m in re.finditer(
        r'(?<![\\*])\*([^*\n]+?)\*(?!\*)|(?<![\\A-Za-z0-9_])_([^_\n]+?)_(?![A-Za-z0-9_])',
        raw_text,
    ):
        raw_val = m.group(1) if m.group(1) is not None else m.group(2)
        if raw_val:
            cleaned = re.sub(r'\\([\\`*_{}\[\]()#+\-.!>])', r'\1', raw_val)
            cleaned = re.sub(r'\s+', ' ', cleaned).strip()
            if cleaned and cleaned not in spans:
                spans.append(cleaned)
    return spans


def _parse_docx_bytes(data: bytes) -> tuple[list[_DraftParagraph], dict[tuple[str, str], _DraftNote]]:
    with _SafeDocxPackage(data) as pkg:
        _require('word/document.xml' in pkg.names, 'Missing word/document.xml in DOCX draft.')
        styles = _docx_styles_map(pkg)
        doc_root = pkg.xml('word/document.xml')
        _require(doc_root.tag == _W + 'document', 'Invalid Word document root.')
        body = doc_root.find(_W + 'body')
        _require(body is not None, 'Missing Word document body.')
        assert body is not None
        doc_rels = pkg.relationships('word/document.xml')

        body_items: list[_DraftParagraph] = []
        current_heading = ''
        para_idx = 0

        def walk_body(node: LET._Element) -> None:
            nonlocal current_heading, para_idx
            for child in node:
                if child.tag == _W + 'p':
                    level, _style_label, is_quote = _docx_paragraph_style(child, styles)
                    raw_text, note_refs, zot_spans = _extract_docx_paragraph_runs(child, doc_rels)
                    stripped = raw_text.strip()
                    if not stripped:
                        continue
                    if level is not None:
                        current_heading = stripped
                        continue
                    para_idx += 1
                    body_items.append(
                        _DraftParagraph(
                            area='blockquote' if is_quote else 'body',
                            index=para_idx,
                            text=raw_text,
                            note_refs=note_refs,
                            zotero_spans=zot_spans,
                            heading=current_heading,
                        )
                    )
                elif child.tag == _W + 'tbl':
                    for p in child.iter(_W + 'p'):
                        level, _style_label, is_quote = _docx_paragraph_style(p, styles)
                        raw_text, note_refs, zot_spans = _extract_docx_paragraph_runs(p, doc_rels)
                        if raw_text.strip():
                            para_idx += 1
                            body_items.append(
                                _DraftParagraph(
                                    area='blockquote' if is_quote else 'body',
                                    index=para_idx,
                                    text=raw_text,
                                    note_refs=note_refs,
                                    zotero_spans=zot_spans,
                                    heading=current_heading,
                                )
                            )
                elif child.tag not in (_W + 'sectPr', _W + 'del', _W + 'moveFrom'):
                    walk_body(child)

        walk_body(body)

        notes: dict[tuple[str, str], _DraftNote] = {}
        for note_type in ('footnote', 'endnote'):
            member = f'word/{note_type}s.xml'
            if member not in pkg.names:
                continue
            note_rels = pkg.relationships(member)
            root = pkg.xml(member)
            for note_el in root:
                if note_el.get(_W + 'type', 'normal') != 'normal':
                    continue
                nid = (note_el.get(_W + 'id') or '').strip()
                if not nid:
                    continue
                chunks: list[str] = []
                zot_spans: list[tuple[int, int, dict[str, Any] | None]] = []
                ital_spans: list[str] = []
                offset = 0
                for p in note_el.findall('.//' + _W + 'p'):
                    ptxt, _nrefs, p_zot = _extract_docx_paragraph_runs(p, note_rels)
                    cleaned = ptxt.strip()
                    if not cleaned:
                        continue
                    for span in _extract_docx_italic_spans(p):
                        if span not in ital_spans:
                            ital_spans.append(span)
                    if chunks:
                        chunks.append('\n')
                        offset += 1
                    lead_trim = len(ptxt) - len(ptxt.lstrip())
                    for zs, ze, zc in p_zot:
                        adj_s = max(0, zs - lead_trim)
                        adj_e = max(adj_s, min(len(cleaned), ze - lead_trim))
                        zot_spans.append((offset + adj_s, offset + adj_e, zc))
                    chunks.append(cleaned)
                    offset += len(cleaned)
                note_text = ''.join(chunks).strip()
                if note_text:
                    notes[(note_type, nid)] = _DraftNote(
                        note_type=note_type,
                        note_id=nid,
                        text=note_text,
                        zotero_spans=zot_spans,
                        italic_spans=ital_spans,
                    )
        return body_items, notes


def _strip_markdown_inline(text: str) -> str:
    # Remove markdown emphasis markers (*word*, _word_, **word**) and escaped punctuation
    out = re.sub(r'\\([\\`*_{}\[\]()#+\-.!>])', r'\1', text)
    out = re.sub(r'\*\*([^*]+)\*\*', r'\1', out)
    out = re.sub(r'(?<!\*)\*([^*\n]+)\*(?!\*)', r'\1', out)
    out = re.sub(r'__([^_]+)__', r'\1', out)
    out = re.sub(r'(?<![A-Za-z0-9])_([^_\n]+)_(?![A-Za-z0-9])', r'\1', out)
    out = re.sub(r'`([^`]+)`', r'\1', out)
    return out


def _replace_md_note_refs(text: str, defined_ids: set[str]) -> tuple[str, list[tuple[int, str, str]]]:
    refs: list[tuple[int, str, str]] = []
    out: list[str] = []
    pos = 0
    last = 0
    for m in re.finditer(r'\[\^([A-Za-z0-9_-]+)\]', text):
        nid = m.group(1)
        chunk = text[last:m.start()]
        out.append(chunk)
        pos += len(chunk)
        if nid in defined_ids or defined_ids == set():
            refs.append((pos, 'footnote', nid))
        else:
            out.append(m.group(0))
            pos += len(m.group(0))
        last = m.end()
    out.append(text[last:])
    return ''.join(out), refs


def _parse_markdown_text(raw_text: str) -> tuple[list[_DraftParagraph], dict[tuple[str, str], _DraftNote]]:
    _check_utf8(raw_text, 'Markdown draft')
    lines = raw_text.replace('\r\n', '\n').replace('\r', '\n').split('\n')

    # First pass: collect footnote definitions [^id]: ... (excluding fenced code blocks)
    notes_raw: dict[str, list[str]] = {}
    body_lines: list[str] = []
    in_fence = False
    fence_char = ''
    active_note_id: str | None = None

    for line in lines:
        fence_match = re.match(r'^\s*(```+|~~~+)', line)
        if fence_match:
            marker = fence_match.group(1)[0]
            if not in_fence:
                in_fence = True
                fence_char = marker
                active_note_id = None
                continue
            elif marker == fence_char:
                in_fence = False
                fence_char = ''
                continue
        if in_fence:
            continue

        note_def = re.match(r'^\[\^([A-Za-z0-9_-]+)\]:\s*(.*)$', line)
        if note_def:
            active_note_id = note_def.group(1)
            notes_raw[active_note_id] = [note_def.group(2).strip()]
            continue
        if active_note_id is not None:
            if not line.strip():
                notes_raw[active_note_id].append('')
                continue
            if line.startswith(('    ', '\t')):
                notes_raw[active_note_id].append(line.strip())
                continue
            active_note_id = None
        body_lines.append(line)

    notes: dict[tuple[str, str], _DraftNote] = {}
    for nid, nlines in notes_raw.items():
        raw_joined = '\n'.join(part for part in nlines if part).strip()
        ital_spans = _extract_markdown_italic_spans(raw_joined) if raw_joined else []
        cleaned = _strip_markdown_inline(raw_joined)
        if cleaned:
            notes[('footnote', nid)] = _DraftNote(
                note_type='footnote',
                note_id=nid,
                text=cleaned,
                zotero_spans=[],
                italic_spans=ital_spans,
            )
    defined_ids = {nid for _, nid in notes}

    # Second pass: group body lines into headings, blockquotes, and paragraphs
    body_items: list[_DraftParagraph] = []
    current_heading = ''
    para_idx = 0
    buf: list[str] = []
    buf_kind: str | None = None  # 'body' | 'blockquote'

    def flush_buf() -> None:
        nonlocal para_idx, buf, buf_kind
        if not buf:
            buf_kind = None
            return
        joined = ' '.join(part.strip() for part in buf if part.strip())
        stripped_md = _strip_markdown_inline(joined)
        clean_text, nrefs = _replace_md_note_refs(stripped_md, defined_ids)
        if clean_text.strip():
            para_idx += 1
            body_items.append(
                _DraftParagraph(
                    area=buf_kind or 'body',
                    index=para_idx,
                    text=clean_text,
                    note_refs=nrefs,
                    zotero_spans=[],
                    heading=current_heading,
                )
            )
        buf = []
        buf_kind = None

    for line in body_lines:
        stripped = line.strip()
        if not stripped:
            flush_buf()
            continue
        heading_match = re.match(r'^#{1,6}\s+(.+?)\s*#*$', stripped)
        if heading_match:
            flush_buf()
            current_heading = _strip_markdown_inline(heading_match.group(1)).strip()
            continue
        if stripped.startswith('>'):
            content = re.sub(r'^>+\s?', '', stripped)
            if buf_kind != 'blockquote':
                flush_buf()
                buf_kind = 'blockquote'
            if content:
                buf.append(content)
            continue
        if buf_kind == 'blockquote':
            flush_buf()
        buf_kind = 'body'
        buf.append(stripped)
    flush_buf()
    return body_items, notes


def _replace_txt_note_refs(text: str, defined_ids: set[str]) -> tuple[str, list[tuple[int, str, str]]]:
    if not defined_ids:
        return text, []
    refs: list[tuple[int, str, str]] = []
    out: list[str] = []
    pos = 0
    last = 0
    # Match [1], ^1, or trailing superscript digits ¹²³ when matching a defined note ID
    pattern = re.compile(r'(?:\[\^?([A-Za-z0-9_-]+)\]|\^([A-Za-z0-9_-]+)|([⁰¹²³⁴⁵⁶⁷⁸⁹]+))')
    for m in pattern.finditer(text):
        raw_id = m.group(1) or m.group(2) or (m.group(3).translate(_SUPERSCRIPT_DIGITS) if m.group(3) else '')
        chunk = text[last:m.start()]
        out.append(chunk)
        pos += len(chunk)
        if raw_id in defined_ids:
            refs.append((pos, 'footnote', raw_id))
        else:
            out.append(m.group(0))
            pos += len(m.group(0))
        last = m.end()
    out.append(text[last:])
    return ''.join(out), refs


def _parse_plain_text(raw_text: str) -> tuple[list[_DraftParagraph], dict[tuple[str, str], _DraftNote]]:
    _check_utf8(raw_text, 'Plain-text draft')
    normalized = raw_text.replace('\r\n', '\n').replace('\r', '\n')
    lines = normalized.split('\n')

    # Split optional trailing Footnotes / Endnotes / Notes block, or trailing numbered notes block
    notes_start: int | None = None
    for idx, line in enumerate(lines):
        if re.fullmatch(r'\s*(?:footnotes|endnotes|notes)\s*:?\s*', line, re.I):
            notes_start = idx
            break
    if notes_start is None:
        # Detect trailing block of note definitions at the bottom of the file: [1] ..., ^1: ..., or 1. ...
        tail_idx = len(lines)
        saw_note = False
        idx = len(lines) - 1
        while idx >= 0:
            s = lines[idx].strip()
            if not s:
                idx -= 1
                continue
            if re.match(r'^(?:\[\^?[A-Za-z0-9_-]+\]|\^[A-Za-z0-9_-]+[:.]|\d+\.\s+\S)', s):
                saw_note = True
                tail_idx = idx
                idx -= 1
                continue
            break
        if saw_note and tail_idx > 0:
            notes_start = tail_idx

    body_lines = lines[:notes_start] if notes_start is not None else lines
    note_lines = lines[notes_start:] if notes_start is not None else []

    notes: dict[tuple[str, str], _DraftNote] = {}
    cur_nid: str | None = None
    cur_buf: list[str] = []

    def flush_note() -> None:
        nonlocal cur_nid, cur_buf
        if cur_nid is not None and cur_buf:
            notes[('footnote', cur_nid)] = _DraftNote(
                note_type='footnote',
                note_id=cur_nid,
                text=' '.join(cur_buf).strip(),
                zotero_spans=[],
            )
        cur_nid = None
        cur_buf = []

    for line in note_lines:
        s = line.strip()
        if not s:
            flush_note()
            continue
        if re.fullmatch(r'(?:footnotes|endnotes|notes)\s*:?', s, re.I):
            continue
        m = re.match(r'^(?:\[\^?([A-Za-z0-9_-]+)\]|\^([A-Za-z0-9_-]+)[:.]?|(\d+)\.)\s*(.+)$', s)
        if m:
            flush_note()
            cur_nid = m.group(1) or m.group(2) or m.group(3)
            cur_buf = [m.group(4).strip()]
        elif cur_nid is not None:
            cur_buf.append(s)
    flush_note()
    defined_ids = {nid for _, nid in notes}

    # Group body lines into paragraphs (blank-line separated; 4-space/tab indent = blockquote)
    body_items: list[_DraftParagraph] = []
    para_idx = 0
    buf: list[str] = []
    buf_indented = False

    def flush_para() -> None:
        nonlocal para_idx, buf, buf_indented
        if not buf:
            buf_indented = False
            return
        joined = ' '.join(part.strip() for part in buf if part.strip())
        clean_text, nrefs = _replace_txt_note_refs(joined, defined_ids)
        if clean_text.strip():
            para_idx += 1
            body_items.append(
                _DraftParagraph(
                    area='blockquote' if buf_indented else 'body',
                    index=para_idx,
                    text=clean_text,
                    note_refs=nrefs,
                    zotero_spans=[],
                )
            )
        buf = []
        buf_indented = False

    for line in body_lines:
        if not line.strip():
            flush_para()
            continue
        indented = line.startswith(('    ', '\t'))
        if buf and indented != buf_indented:
            flush_para()
        buf_indented = indented
        buf.append(line)
    flush_para()
    return body_items, notes


# ---------------------------------------------------------------------------
# Citation & Zotero recognition + locator parser
# ---------------------------------------------------------------------------


def parse_draft_locator(citation_text: str) -> dict[str, Any] | None:
    """Parse a reader-facing citation locator (or forbidden ordinal) from citation text."""
    text = _collapse_ws(citation_text)
    if not text:
        return None

    # 1. Explicitly detect forbidden extraction ordinals / PDF / Word layout indices first
    forbidden_match = _FORBIDDEN_LOCATOR_RE.search(text)
    if forbidden_match:
        return {
            'type': 'forbidden_ordinal',
            'value': forbidden_match.group(0).strip(),
            'raw': forbidden_match.group(0).strip(),
            'rung': 'forbidden_ordinal',
        }

    # 2. Scripture reference (rung 2: standard_reference / verse)
    scripture_match = _SCRIPTURE_BOOK_RE.search(text)
    if scripture_match:
        val = re.sub(r'\s+', ' ', scripture_match.group(1)).strip()
        return {'type': 'verse', 'value': val, 'raw': val, 'rung': 'standard_reference'}

    # 3. Printed page (rung 1: printed_page)
    # Explicit p. / pp. / page(s)
    page_explicit = re.search(
        r'\bpp?\.?\s*(\d+(?:\s*[–-]\s*\d+)?|[ivxlcdm]+(?:\s*[–-]\s*[ivxlcdm]+)?)\b',
        text,
        re.I,
    )
    if page_explicit:
        val = re.sub(r'\s*([–-])\s*', '–', page_explicit.group(1).strip())
        return {'type': 'page', 'value': val, 'raw': page_explicit.group(0).strip(), 'rung': 'printed_page'}

    # Chapter or section (rung 3: chapter_or_section) — check before bare trailing numbers
    chap_match = re.search(
        r'\bchap(?:ter)?\.?\s*(?:"([^"]{1,200})"|([ivxlcdm]+|\d+))\b',
        text,
        re.I,
    )
    if chap_match:
        val = (chap_match.group(1) or chap_match.group(2) or '').strip()
        return {'type': 'chapter', 'value': val, 'raw': chap_match.group(0).strip(), 'rung': 'chapter_or_section'}

    sec_match = re.search(
        r'\bsec(?:tion)?\.?\s*(?:"([^"]{1,200})"|([A-Za-z0-9][A-Za-z0-9.\-]{0,80}))',
        text,
        re.I,
    )
    if sec_match:
        val = (sec_match.group(1) or sec_match.group(2) or '').strip().rstrip('.,;)')
        # Dotted numeric sec. 3.21.5 is a standard reference
        if re.fullmatch(r'\d+(?:\.\d+){1,4}', val):
            return {'type': 'standard_reference', 'value': val, 'raw': sec_match.group(0).strip(), 'rung': 'standard_reference'}
        return {'type': 'section', 'value': val, 'raw': sec_match.group(0).strip(), 'rung': 'chapter_or_section'}

    para_match = re.search(r'\bpara\.?\s*(\d+)\b', text, re.I)
    if para_match:
        val = para_match.group(1)
        return {'type': 'paragraph', 'value': val, 'raw': para_match.group(0).strip(), 'rung': 'chapter_or_section'}

    # Dotted standard reference (e.g. 3.21.5, 1.1.1) or § 14
    std_match = re.search(r'(?:§\s*(\d+(?:\.\d+)*)|\b(\d+(?:\.\d+){1,4})\b)', text)
    if std_match:
        val = (std_match.group(1) or std_match.group(2) or '').strip()
        return {'type': 'standard_reference', 'value': val, 'raw': std_match.group(0).strip(), 'rung': 'standard_reference'}

    # Chicago trailing page number after comma/colon/paren: e.g. "(Example Press, 2024), 42." or "(Doe 2024, 42)" or "Ibid., 42."
    trailing_page = re.search(
        r'(?:\),\s*|,\s*["”\']?\s*|:\s*)(\d+(?:\s*[–-]\s*\d+)?|[ivxlcdm]{1,8}(?:\s*[–-]\s*[ivxlcdm]{1,8})?)\s*[.)]*\s*$',
        text,
        re.I,
    )
    if trailing_page:
        candidate = re.sub(r'\s*([–-])\s*', '–', trailing_page.group(1).strip())
        # Avoid confusing a bare 4-digit publication year inside "(2024)" with a page number
        prefix_before = text[:trailing_page.start()]
        if not (re.fullmatch(r'(?:1[4-9]\d{2}|20\d{2})', candidate) and '(' in prefix_before and ')' not in prefix_before):
            return {'type': 'page', 'value': candidate, 'raw': candidate, 'rung': 'printed_page'}

    return None


def _looks_like_rendered_citation(text: str) -> bool:
    """Detect rendered/unlinked Zotero & Chicago/Turabian/MLA/APA citations."""
    norm = _collapse_ws(text)
    if not norm:
        return False
    if re.match(r'^(?:See\s+(?:also\s+)?|Cf\.\s+)?Ibid\.?\b', norm, re.I):
        return True
    # Chicago/Turabian full note: Author, ... (Publisher, 2024), 42.
    if re.search(r'\([^()]{2,120}\b(?:1[4-9]\d{2}|20\d{2})\b[^()]{0,40}\)', norm):
        return True
    # Journal citation: (2024): 42
    if re.search(r'\(\s*(?:1[4-9]\d{2}|20\d{2})\s*\)\s*:\s*\d+', norm):
        return True
    # Short note: Author, "Title," 42. or Author, Title, p. 42.
    if re.search(r'^[^"\n“”]{2,80},\s*(?:"[^"]{2,160}"|[^,\n]{2,120}),\s*(?:pp?\.?\s*)?\d+', norm):
        return True
    # Only treat as rendered citation if it does not begin with a quoted sentence followed by a parenthetical citation
    if not norm.startswith(('"', '“', '«')) and parse_draft_locator(norm) is not None and len(norm) < 260 and ',' in norm:
        return True
    return False


def _extract_citation_metadata(citation_text: str, csl_data: dict[str, Any] | None = None) -> tuple[str, str, dict[str, Any] | None, bool]:
    """Return (cited_author, cited_title, cited_locator, draft_mentions_quoted_in)."""
    norm = _collapse_ws(citation_text)
    mentions_quoted_in = bool(_QUOTED_IN_DRAFT_RE.search(norm))
    locator = parse_draft_locator(norm)

    author = ''
    title = ''
    if isinstance(csl_data, dict):
        items = csl_data.get('citationItems')
        if isinstance(items, list) and items and isinstance(items[0], dict):
            item0 = items[0]
            item_data = item0.get('itemData') if isinstance(item0.get('itemData'), dict) else {}
            if isinstance(item_data, dict):
                raw_title = item_data.get('title')
                if isinstance(raw_title, str):
                    title = raw_title.strip()
                raw_authors = item_data.get('author')
                if isinstance(raw_authors, list) and raw_authors and isinstance(raw_authors[0], dict):
                    a0 = raw_authors[0]
                    author = ' '.join(
                        str(a0.get(k) or '').strip() for k in ('given', 'family', 'literal') if a0.get(k)
                    ).strip()
            raw_loc = item0.get('locator')
            if isinstance(raw_loc, str) and raw_loc.strip() and locator is None:
                loc_label = str(item0.get('label') or 'page').strip().lower()
                if loc_label in ('page', 'chapter', 'section', 'paragraph', 'verse'):
                    locator = {'type': loc_label, 'value': raw_loc.strip(), 'raw': raw_loc.strip(), 'rung': citations.locator_rung(loc_label)}

    # Strip leading signal words like "See ", "Cf. ", "Quoted in "
    cleaned = re.sub(r'^(?:See\s+(?:also\s+)?|Cf\.\s+)', '', norm, flags=re.I).strip()
    if not author:
        # "Author, ..." or "(Author 2024, 42)"
        paren = re.fullmatch(r'\(([^()]+)\)', cleaned)
        if paren:
            inner = paren.group(1)
            m_paren = re.match(r'^([A-Z][^,;()\d]{1,80}?)(?:\s+\d{4}|\s*,)', inner)
            if m_paren:
                author = m_paren.group(1).strip()
            m_quoted_title = re.search(r'"([^"]{2,160})"', inner)
            if m_quoted_title:
                title = m_quoted_title.group(1).strip().rstrip('.,;')
        else:
            # Handle "Original, quoted in Enclosing Author, Title..."
            if mentions_quoted_in:
                m_qi = re.search(r'\b(?:quoted|qtd\.?|cited)\s+in\s+([^,()]{2,80}),\s*(.+)$', cleaned, re.I)
                if m_qi:
                    author = m_qi.group(1).strip()
                    rest = m_qi.group(2).strip()
                    m_t = re.match(r'^(?:"([^"]{2,160})"|([^,(]{2,160}))', rest)
                    if m_t:
                        title = (m_t.group(1) or m_t.group(2) or '').strip().rstrip('.,;')
            if not author:
                m_note = re.match(r'^([^,()]{2,80}),\s*(.+)$', cleaned)
                if m_note and not re.match(r'^ibid\b', m_note.group(1), re.I):
                    author = m_note.group(1).strip()
                    rest = m_note.group(2).strip()
                    # Check for "Contribution," in Container (Pub, Year)
                    m_in = re.match(r'^"([^"]{2,160})",?\s+in\s+([^,(]{2,160})', rest, re.I)
                    if m_in:
                        title = m_in.group(2).strip().rstrip('.,;')
                    else:
                        m_title = re.match(r'^(?:"([^"]{2,160})"|([^,(]{2,160}))', rest)
                        if m_title:
                            title = (m_title.group(1) or m_title.group(2) or '').strip().rstrip('.,;')
    return author, title, locator, mentions_quoted_in


def _find_quoted_spans(text: str) -> list[tuple[int, int, str]]:
    """Find outer double-quoted spans (supporting straight and smart quotes)."""
    spans: list[tuple[int, int, str]] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in _QUOTE_OPEN_CHARS:
            start = i
            i += 1
            buf: list[str] = []
            found_close = False
            while i < n:
                cur = text[i]
                if cur in _QUOTE_CLOSE_CHARS:
                    # Handle straight quote inside? Only if not preceded by space?
                    found_close = True
                    i += 1
                    break
                buf.append(cur)
                i += 1
            if found_close:
                inner = ''.join(buf).strip()
                if inner:
                    spans.append((start, i, inner))
                continue
            break
        i += 1
    return spans


def _is_citation_title_span(
    text: str,
    span_start: int,
    span_end: int,
    zotero_spans: Sequence[tuple[int, int, Any]],
    *,
    in_citation_context: bool = False,
) -> bool:
    """Return True when a quoted span is a cited work/article title inside a citation, not a quotation."""
    for zs, ze, _ in zotero_spans:
        if span_start >= zs and span_end <= ze:
            return True
    before = text[:span_start]
    after = text[span_end:]
    if _QUOTE_INTRO_VERB_RE.search(before):
        return False
    # In Chicago/MLA/Zotero citations, a title is preceded by an author credit ("Author, ") and followed
    # by "in <Container>", a publication year parenthesis "(Publisher, 2024)", or a comma/page (", 42").
    has_author_lead = bool(re.search(r'(?:^|[.;:]\s*|[A-Za-z]\s+)[A-Z][^.!?\n]{1,80},\s*$', before))
    if not has_author_lead:
        return False
    if re.match(r'^\s*,?\s*(?:in\b|\([^()]*\b(?:1[4-9]\d{2}|20\d{2})\b)', after, re.I):
        return True
    if in_citation_context and _looks_like_rendered_citation(text):
        if re.match(r'^\s*,?\s*(?:\([^()]*\)|(?:pp?\.?\s*)?\d+\s*[.)]?\s*$)', after, re.I):
            return True
    return False


def _extract_parenthetical_citation_after(text: str, pos: int) -> tuple[str, int] | None:
    """Look for a parenthetical citation immediately after a quotation (before/around punctuation)."""
    tail = text[pos:]
    m = re.match(r'^\s*[.,;:]?\s*(\([^()]{3,200}\))', tail)
    if not m:
        return None
    cand = m.group(1)
    inner = cand[1:-1].strip()
    if parse_draft_locator(inner) is not None or re.search(r'\b(?:1[4-9]\d{2}|20\d{2})\b', inner):
        return cand, pos + m.end()
    return None


def _extract_quotations_from_parsed(
    body_items: list[_DraftParagraph],
    notes: dict[tuple[str, str], _DraftNote],
) -> tuple[list[DraftQuotation], int]:
    """Convert normalized body/blockquote/footnote items into `(items[:MAX_DRAFT_ITEMS], total_found)`."""
    items: list[DraftQuotation] = []
    total_found = 0
    last_cited_author = ''
    last_cited_title = ''

    def note_citation_info(note_type: str, note_id: str) -> tuple[str, str, str, dict[str, Any] | None, bool, bool]:
        nonlocal last_cited_author, last_cited_title
        note = notes.get((note_type, note_id))
        if note is None:
            return '', '', '', None, False, False
        # Citation header is the text before any colon/verb introducing an inline quote inside the note
        ntext = note.text
        csl_data = note.zotero_spans[0][2] if note.zotero_spans else None
        zot_flag = bool(note.zotero_spans) or _looks_like_rendered_citation(ntext)
        # Split citation portion from any trailing quoted sentence inside the footnote
        citation_part = ntext
        for qs, qe, _qtxt in _find_quoted_spans(ntext):
            if not _is_citation_title_span(ntext, qs, qe, note.zotero_spans, in_citation_context=True):
                citation_part = ntext[:qs].strip().rstrip(':').strip()
                break
        author, title, loc, mentions_qi = _extract_citation_metadata(citation_part, csl_data)
        if re.match(r'^(?:See\s+(?:also\s+)?|Cf\.\s+)?Ibid\b', _collapse_ws(citation_part), re.I):
            author = author or last_cited_author
            title = title or last_cited_title
        if author:
            last_cited_author = author
        if title:
            last_cited_title = title
        return ntext, author, title, loc, mentions_qi, zot_flag

    def add_item(factory) -> None:
        nonlocal total_found
        total_found += 1
        if len(items) < MAX_DRAFT_ITEMS:
            items.append(factory(len(items) + 1))

    # 1. Body & blockquote paragraphs
    for para in body_items:
        text = para.text
        nrefs = sorted(para.note_refs, key=lambda r: r[0])

        if para.area == 'blockquote':
            raw_bq = text.strip()
            citation_text = ''
            cited_author = ''
            cited_title = ''
            cited_locator: dict[str, Any] | None = None
            mentions_qi = False
            zot_flag = bool(para.zotero_spans)

            if nrefs:
                _off, ntype, nid = nrefs[-1]
                citation_text, cited_author, cited_title, cited_locator, mentions_qi, zot_flag = note_citation_info(ntype, nid)
                note_label = f' ({ntype} {nid})'
            else:
                note_label = ''
                # Check trailing parenthetical citation
                m_trail = re.search(r'\s*(\([^()]{3,200}\))\s*\.?\s*$', raw_bq)
                if m_trail:
                    cand = m_trail.group(1)
                    if parse_draft_locator(cand) is not None or re.search(r'\b(?:1[4-9]\d{2}|20\d{2})\b', cand):
                        citation_text = cand
                        raw_bq = raw_bq[:m_trail.start()].strip()
                        cited_author, cited_title, cited_locator, mentions_qi = _extract_citation_metadata(cand)

            # Strip outer quotation marks if author wrapped a blockquote in quotes
            outer_smart = False
            if len(raw_bq) >= 2 and raw_bq[0] in _QUOTE_OPEN_CHARS and raw_bq[-1] in _QUOTE_CLOSE_CHARS:
                outer_smart = raw_bq[0] == '“' or raw_bq[-1] == '”'
                raw_bq = raw_bq[1:-1].strip()
            if raw_bq:
                add_item(
                    lambda idx, raw_bq=raw_bq, para=para, note_label=note_label, nrefs=nrefs, citation_text=citation_text, cited_author=cited_author, cited_title=cited_title, cited_locator=cited_locator, mentions_qi=mentions_qi, zot_flag=zot_flag, outer_smart=outer_smart: DraftQuotation(
                        index=idx,
                        area='blockquote',
                        paragraph_index=para.index,
                        note_id=nrefs[-1][2] if nrefs else None,
                        draft_location=f'Body, blockquote paragraph {para.index}{note_label}',
                        quote_text=raw_bq,
                        citation_text=citation_text,
                        cited_author=cited_author,
                        cited_title=cited_title,
                        cited_locator=cited_locator,
                        draft_mentions_quoted_in=mentions_qi,
                        zotero_detected=zot_flag,
                        quote_sha256=compute_quote_sha256(raw_bq),
                        locator_sha256=compute_locator_sha256(cited_locator),
                        had_outer_smart_quotes=outer_smart,
                        note_type=nrefs[-1][1] if nrefs else None,
                    )
                )
            continue

        # Regular body paragraph: find quoted spans
        spans = _find_quoted_spans(text)
        for idx, (qstart, qend, qtext) in enumerate(spans):
            if _is_citation_title_span(text, qstart, qend, para.zotero_spans, in_citation_context=False):
                continue
            next_qstart = spans[idx + 1][0] if idx + 1 < len(spans) else len(text)
            # Check immediate parenthetical citation or adjacent footnote marker
            paren_cit = _extract_parenthetical_citation_after(text, qend)
            attached_ref = next(
                (
                    ref
                    for ref in nrefs
                    if qend <= ref[0] <= next_qstart
                    and re.fullmatch(r'[\s"”\'’.,;:!?)]*', text[qend:ref[0]])
                ),
                None,
            )
            word_count = len(qtext.split())
            if word_count < 3 and paren_cit is None and attached_ref is None:
                continue

            citation_text = ''
            cited_author = ''
            cited_title = ''
            cited_locator = None
            mentions_qi = False
            zot_flag = False
            note_id: str | None = None
            note_type: str | None = None
            loc_suffix = ''

            if attached_ref is not None and (paren_cit is None or attached_ref[0] <= paren_cit[1]):
                _off, ntype, nid = attached_ref
                note_id = nid
                note_type = ntype
                loc_suffix = f' ({ntype} {nid})'
                citation_text, cited_author, cited_title, cited_locator, mentions_qi, zot_flag = note_citation_info(ntype, nid)
            elif paren_cit is not None:
                citation_text = paren_cit[0]
                cit_end = paren_cit[1]
                matching_zot = next(
                    (zs for zs in para.zotero_spans if zs[0] <= cit_end and zs[1] >= qend),
                    None,
                )
                zot_csl = matching_zot[2] if matching_zot is not None else None
                zot_flag = matching_zot is not None
                cited_author, cited_title, cited_locator, mentions_qi = _extract_citation_metadata(citation_text, zot_csl)

            outer_smart = text[qstart] == '“' or text[qend - 1] == '”'
            add_item(
                lambda d_idx, para=para, loc_suffix=loc_suffix, note_id=note_id, note_type=note_type, qtext=qtext, citation_text=citation_text, cited_author=cited_author, cited_title=cited_title, cited_locator=cited_locator, mentions_qi=mentions_qi, zot_flag=zot_flag, outer_smart=outer_smart: DraftQuotation(
                    index=d_idx,
                    area='body',
                    paragraph_index=para.index,
                    note_id=note_id,
                    draft_location=f'Body, paragraph {para.index}{loc_suffix}',
                    quote_text=qtext,
                    citation_text=citation_text,
                    cited_author=cited_author,
                    cited_title=cited_title,
                    cited_locator=cited_locator,
                    draft_mentions_quoted_in=mentions_qi,
                    zotero_detected=zot_flag,
                    quote_sha256=compute_quote_sha256(qtext),
                    locator_sha256=compute_locator_sha256(cited_locator),
                    had_outer_smart_quotes=outer_smart,
                    note_type=note_type,
                )
            )

    # 2. Footnotes & endnotes: extract genuine quotations inside notes while ignoring Zotero cited titles
    def _note_sort_key(item: tuple[tuple[str, str], _DraftNote]) -> tuple[int, int, str]:
        (ntype, nid), _ = item
        return (0 if ntype == 'footnote' else 1, int(nid) if nid.isdigit() else 999999, nid)

    for (ntype, nid), note in sorted(notes.items(), key=_note_sort_key):
        ntext = note.text
        csl_data = note.zotero_spans[0][2] if note.zotero_spans else None
        spans = _find_quoted_spans(ntext)
        for qstart, qend, qtext in spans:
            if _is_citation_title_span(ntext, qstart, qend, note.zotero_spans, in_citation_context=True):
                continue
            if len(qtext.split()) < 3:
                continue
            # Use the citation part of this footnote (before the quote, or after if the quote came first)
            cit_part = ntext[:qstart].strip().rstrip(':').strip()
            if not _looks_like_rendered_citation(cit_part):
                after_part = ntext[qend:].strip()
                if _looks_like_rendered_citation(after_part):
                    cit_part = after_part
            author, title, loc, mentions_qi = _extract_citation_metadata(cit_part, csl_data)
            if re.match(r'^(?:See\s+(?:also\s+)?|Cf\.\s+)?Ibid\b', _collapse_ws(cit_part), re.I):
                author = author or last_cited_author
                title = title or last_cited_title
            outer_smart = ntext[qstart] == '“' or ntext[qend - 1] == '”'
            add_item(
                lambda d_idx, ntype=ntype, nid=nid, qtext=qtext, cit_part=cit_part, author=author, title=title, loc=loc, mentions_qi=mentions_qi, zot=(bool(note.zotero_spans) or _looks_like_rendered_citation(cit_part)), outer_smart=outer_smart: DraftQuotation(
                    index=d_idx,
                    area=ntype,
                    paragraph_index=int(nid) if nid.isdigit() else 0,
                    note_id=nid,
                    draft_location=f'{ntype.capitalize()} {nid}',
                    quote_text=qtext,
                    citation_text=cit_part,
                    cited_author=author,
                    cited_title=title,
                    cited_locator=loc,
                    draft_mentions_quoted_in=mentions_qi,
                    zotero_detected=zot,
                    quote_sha256=compute_quote_sha256(qtext),
                    locator_sha256=compute_locator_sha256(loc),
                    had_outer_smart_quotes=outer_smart,
                    note_type=ntype,
                )
            )

    return items, total_found


def _parse_draft_document(
    *,
    file_path: Path | None = None,
    raw_bytes: bytes | None = None,
    text: str | None = None,
    fmt: str | None = None,
    filename: str = '',
) -> tuple[list[_DraftParagraph], dict[tuple[str, str], _DraftNote], str]:
    """Parse a .docx, Markdown, or plain-text draft into `(body_items, notes, detected_fmt)`."""
    detected_fmt = (fmt or '').strip().lower()
    if detected_fmt in ('', 'auto'):
        suffix = (file_path.suffix if file_path is not None else Path(filename).suffix).lower()
        if suffix == '.docx':
            detected_fmt = 'docx'
        elif suffix in ('.md', '.markdown'):
            detected_fmt = 'markdown'
        elif suffix == '.txt':
            detected_fmt = 'txt'
        elif raw_bytes is not None and raw_bytes.startswith(b'PK\x03\x04'):
            detected_fmt = 'docx'
        elif text is not None:
            detected_fmt = 'markdown' if re.search(r'(?m)^(?:#{1,6}\s|>\s|\[\^[A-Za-z0-9_-]+\]:)', text) else 'txt'
        else:
            raise QuotationCheckError('Specify draft format (.docx, markdown, or txt).')
    if detected_fmt in ('md', 'markdown'):
        detected_fmt = 'markdown'
    elif detected_fmt in ('text', 'plain', 'plain_text', 'txt'):
        detected_fmt = 'txt'
    elif detected_fmt != 'docx':
        raise QuotationCheckError('Unsupported draft format; choose docx, markdown, or txt.')

    if detected_fmt == 'docx':
        if raw_bytes is None:
            if file_path is None:
                raise QuotationCheckError('A .docx draft requires a .docx file or binary upload.')
            raw_bytes = read_strict_draft_bytes(file_path, label='DOCX draft', max_bytes=MAX_DOCX_BYTES)
        elif len(raw_bytes) > MAX_DOCX_BYTES:
            raise QuotationCheckError(f'DOCX draft exceeds the {MAX_DOCX_BYTES:,}-byte safety limit.')
        body_items, notes = _parse_docx_bytes(raw_bytes)
        return body_items, notes, detected_fmt

    if text is None:
        if raw_bytes is not None:
            if len(raw_bytes) > MAX_TEXT_DRAFT_BYTES:
                raise QuotationCheckError(f'Draft exceeds the {MAX_TEXT_DRAFT_BYTES:,}-byte safety limit.')
            try:
                text = raw_bytes.decode('utf-8')
            except UnicodeDecodeError as exc:
                raise QuotationCheckError('Draft text must be valid UTF-8.') from exc
        elif file_path is not None:
            text_bytes = read_strict_draft_bytes(file_path, label='Draft file', max_bytes=MAX_TEXT_DRAFT_BYTES)
            try:
                text = text_bytes.decode('utf-8')
            except UnicodeDecodeError as exc:
                raise QuotationCheckError('Draft text must be valid UTF-8.') from exc
        else:
            raise QuotationCheckError('Provide a draft file or draft text.')
    elif len(text.encode('utf-8', errors='replace')) > MAX_TEXT_DRAFT_BYTES:
        raise QuotationCheckError(f'Draft exceeds the {MAX_TEXT_DRAFT_BYTES:,}-byte safety limit.')

    if detected_fmt == 'markdown':
        body_items, notes = _parse_markdown_text(text)
    else:
        body_items, notes = _parse_plain_text(text)
    return body_items, notes, detected_fmt


def _parse_draft_with_counts(
    *,
    file_path: Path | None = None,
    raw_bytes: bytes | None = None,
    text: str | None = None,
    fmt: str | None = None,
    filename: str = '',
) -> tuple[list[DraftQuotation], int]:
    """Parse a .docx, Markdown, or plain-text draft into `(items[:MAX_DRAFT_ITEMS], total_found)`."""
    body_items, notes, _detected_fmt = _parse_draft_document(
        file_path=file_path,
        raw_bytes=raw_bytes,
        text=text,
        fmt=fmt,
        filename=filename,
    )
    return _extract_quotations_from_parsed(body_items, notes)


def parse_draft(
    *,
    file_path: Path | None = None,
    raw_bytes: bytes | None = None,
    text: str | None = None,
    fmt: str | None = None,
    filename: str = '',
) -> list[DraftQuotation]:
    """Parse a .docx, Markdown, or plain-text draft into canonical DraftQuotation items."""
    items, _total = _parse_draft_with_counts(
        file_path=file_path,
        raw_bytes=raw_bytes,
        text=text,
        fmt=fmt,
        filename=filename,
    )
    return items


# ---------------------------------------------------------------------------
# Scholarly alteration tokenizer, source matcher, and exact diff builder
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _DraftToken:
    kind: str  # 'word' | 'ellipsis' | 'bracket' | 'affix_bracket'
    raw: str
    norm: str
    prefix_bracket: str = ''
    suffix_bracket: str = ''


@dataclass(frozen=True)
class _SourceToken:
    raw: str
    norm: str
    block_idx: int
    char_start: int
    char_end: int


_ELLIPSIS_TOKEN_RE = re.compile(r'^(?:\[\s*(?:\.\s*\.\s*\.|…)\s*\]|\.\s*\.\s*\.|…)\.?$')
_BRACKET_CHUNK_RE = re.compile(r'\[[^\[\]\n]{1,300}\]|\[\s*(?:\.\s*\.\s*\.|…)\s*\]|\.\s*\.\s*\.|…|[^\s\[\]]+')


def _token_trailing_punct(raw: str) -> str:
    s = _normalize_smart(raw).strip().rstrip('"\'”’»)]')
    if s.endswith(('...', '…')):
        return ''
    m = re.search(r'([.,;:!?]+)$', s)
    return m.group(1) if m else ''


def _token_leading_punct(raw: str) -> str:
    s = _normalize_smart(raw).strip().lstrip('"\'“‘«[')
    m = re.match(r'^([.,;:!?]+)', s)
    return m.group(1) if m else ''


def _interior_punct_matches(
    dtok: _DraftToken,
    stok: _SourceToken,
    *,
    is_first: bool,
    is_last: bool,
    before_ellipsis: bool,
    after_ellipsis: bool,
) -> bool:
    if not after_ellipsis and not is_first:
        if _token_leading_punct(dtok.raw) != _token_leading_punct(stok.raw):
            return False
    if not before_ellipsis and not is_last:
        if _token_trailing_punct(dtok.raw) != _token_trailing_punct(stok.raw):
            return False
    return True


def _tokenize_draft(quote_text: str) -> list[_DraftToken]:
    """Tokenize a draft quotation while preserving ellipses, brackets, and standalone punctuation."""
    cleaned = _normalize_smart(quote_text).strip()
    # Collapse ". . ." spaced ellipses into "..."
    cleaned = re.sub(r'\.\s+\.\s+\.', '...', cleaned)
    matches = list(_BRACKET_CHUNK_RE.finditer(cleaned))
    tokens: list[_DraftToken] = []

    i = 0
    while i < len(matches):
        m_cur = matches[i]
        chunk = m_cur.group(0)
        if _ELLIPSIS_TOKEN_RE.fullmatch(chunk):
            tokens.append(_DraftToken(kind='ellipsis', raw=chunk, norm='...'))
            i += 1
            continue
        if chunk.startswith('[') and chunk.endswith(']'):
            # Check if attached inside/prefix of the next word, e.g. [C]opper or [c]opper
            if (
                i + 1 < len(matches)
                and matches[i + 1].start() == m_cur.end()
                and not matches[i + 1].group(0).startswith('[')
                and not _ELLIPSIS_TOKEN_RE.fullmatch(matches[i + 1].group(0))
                and len(chunk) <= 8
            ):
                nxt = matches[i + 1].group(0)
                combined_raw = chunk + nxt
                inner = chunk[1:-1]
                word_norm = _strip_edge_punct(inner + nxt)
                tokens.append(
                    _DraftToken(
                        kind='affix_bracket',
                        raw=combined_raw,
                        norm=word_norm,
                        prefix_bracket=inner,
                    )
                )
                i += 2
                continue
            tokens.append(_DraftToken(kind='bracket', raw=chunk, norm=_strip_edge_punct(chunk[1:-1])))
            i += 1
            continue

        # Check for trailing bracket suffix attached directly to this chunk, e.g. walk[ing]
        if (
            i + 1 < len(matches)
            and matches[i + 1].start() == m_cur.end()
            and matches[i + 1].group(0).startswith('[')
            and matches[i + 1].group(0).endswith(']')
            and not _ELLIPSIS_TOKEN_RE.fullmatch(matches[i + 1].group(0))
        ):
            nxt = matches[i + 1].group(0)
            combined_raw = chunk + nxt
            base_word = _strip_edge_punct(chunk)
            if base_word:
                tokens.append(
                    _DraftToken(
                        kind='affix_bracket',
                        raw=combined_raw,
                        norm=base_word,
                        suffix_bracket=nxt[1:-1],
                    )
                )
                i += 2
                continue

        # Handle embedded punctuation or ellipses attached to a word, e.g. "word..." or "word,"
        if chunk.endswith(('...', '…')) and len(chunk) > 3:
            word_part = chunk[:-3] if chunk.endswith('...') else chunk[:-1]
            w = _strip_edge_punct(word_part)
            if w:
                tokens.append(_DraftToken(kind='word', raw=word_part, norm=w))
            tokens.append(_DraftToken(kind='ellipsis', raw='...', norm='...'))
            i += 1
            continue
        if chunk.startswith(('...', '…')) and len(chunk) > 3:
            ell = '...' if chunk.startswith('...') else '…'
            word_part = chunk[len(ell):]
            tokens.append(_DraftToken(kind='ellipsis', raw=ell, norm='...'))
            w = _strip_edge_punct(word_part)
            if w:
                tokens.append(_DraftToken(kind='word', raw=word_part, norm=w))
            i += 1
            continue

        w = _strip_edge_punct(chunk)
        if w:
            tokens.append(_DraftToken(kind='word', raw=chunk, norm=w))
        elif tokens and tokens[-1].kind != 'ellipsis' and re.search(r'[.,;:!?]', chunk):
            prev = tokens[-1]
            tokens[-1] = _DraftToken(
                kind=prev.kind,
                raw=prev.raw + chunk,
                norm=prev.norm,
                prefix_bracket=prev.prefix_bracket,
                suffix_bracket=prev.suffix_bracket,
            )
        i += 1

    return tokens


def _strip_edge_punct(token: str) -> str:
    return token.strip('.,;:!?()"“”\'‘’—–-')


def _tokenize_source_blocks(blocks: Sequence[dict[str, Any]]) -> tuple[list[_SourceToken], list[int]]:
    tokens: list[_SourceToken] = []
    block_word_starts: list[int] = []
    for b_idx, block in enumerate(blocks):
        block_word_starts.append(len(tokens))
        if block.get('is_boilerplate') or block.get('kind') in ('pagebreak', 'page_break', 'layout_marker'):
            continue
        raw_text = _normalize_smart(str(block.get('text') or ''))
        for m in re.finditer(r'\S+', raw_text):
            chunk = m.group(0)
            w = _strip_edge_punct(chunk)
            if w:
                tokens.append(
                    _SourceToken(
                        raw=chunk,
                        norm=w,
                        block_idx=b_idx,
                        char_start=m.start(),
                        char_end=m.end(),
                    )
                )
            elif tokens and tokens[-1].block_idx == b_idx and re.search(r'[.,;:!?]', chunk):
                prev = tokens[-1]
                tokens[-1] = _SourceToken(
                    raw=prev.raw + chunk,
                    norm=prev.norm,
                    block_idx=prev.block_idx,
                    char_start=prev.char_start,
                    char_end=m.end(),
                )
    return tokens, block_word_starts


def _affix_matches(dtok: _DraftToken, stok: _SourceToken) -> bool:
    if dtok.prefix_bracket:
        # e.g. [C]opper matches copper or Copper (case-insensitive on the bracketed prefix)
        tail = _strip_edge_punct(dtok.raw.split(']', 1)[1])
        prefix = dtok.prefix_bracket
        return stok.norm.casefold() == (prefix + tail).casefold() and (
            not tail or stok.norm.endswith(tail)
        )
    if dtok.suffix_bracket:
        # e.g. walk[ing] matches walk or walking
        base = _strip_edge_punct(dtok.raw.split('[', 1)[0])
        suffix = dtok.suffix_bracket
        return stok.norm == base or stok.norm.casefold() == (base + suffix).casefold()
    return dtok.norm == stok.norm


def _match_segment_at(
    seg: Sequence[_DraftToken],
    src_tokens: Sequence[_SourceToken],
    start_idx: int,
    *,
    is_first_segment: bool = True,
    is_last_segment: bool = True,
) -> tuple[bool, int, list[str]]:
    """Try exact scholarly alignment of a non-ellipsis segment starting at `start_idx`."""
    alterations: list[str] = []
    si = start_idx
    di = 0
    word_indices = [idx for idx, t in enumerate(seg) if t.kind in ('word', 'affix_bracket')]
    first_word_pos = word_indices[0] if word_indices else 0
    last_word_pos = word_indices[-1] if word_indices else len(seg) - 1
    while di < len(seg):
        dtok = seg[di]
        if dtok.kind == 'bracket':
            alterations.append('bracketed_insertions')
            # Pure insertion (0 source tokens) if next draft word matches current source token
            if di + 1 < len(seg):
                nxt = seg[di + 1]
                if si < len(src_tokens) and (
                    (nxt.kind == 'word' and nxt.norm == src_tokens[si].norm)
                    or (nxt.kind == 'affix_bracket' and _affix_matches(nxt, src_tokens[si]))
                ):
                    di += 1
                    continue
                # Or pronoun/referent replacement (1 source pronoun/determiner skipped)
                if (
                    si + 1 < len(src_tokens)
                    and src_tokens[si].norm.casefold() in _PRONOUN_SUBSTITUTES
                    and (
                        (nxt.kind == 'word' and nxt.norm == src_tokens[si + 1].norm)
                        or (nxt.kind == 'affix_bracket' and _affix_matches(nxt, src_tokens[si + 1]))
                    )
                ):
                    si += 1
                    di += 1
                    continue
                return False, si, alterations
            # Trailing bracket (e.g. "[sic]" or "[emphasis added]" at end of quote)
            if si < len(src_tokens) and src_tokens[si].norm.casefold() in _PRONOUN_SUBSTITUTES and di == len(seg) - 1:
                pass
            di += 1
            continue

        if si >= len(src_tokens):
            return False, si, alterations
        if dtok.kind == 'affix_bracket':
            if not _affix_matches(dtok, src_tokens[si]):
                return False, si, alterations
            alterations.append('bracketed_insertions')
        elif dtok.norm != src_tokens[si].norm:
            return False, si, alterations
        if not _interior_punct_matches(
            dtok,
            src_tokens[si],
            is_first=(is_first_segment and di == first_word_pos),
            is_last=(is_last_segment and di == last_word_pos),
            before_ellipsis=(not is_last_segment and di == last_word_pos),
            after_ellipsis=(not is_first_segment and di == first_word_pos),
        ):
            return False, si, alterations
        si += 1
        di += 1
    return True, si, alterations


def _best_scholarly_alignment(
    quote_text: str,
    blocks: Sequence[dict[str, Any]],
    *,
    has_outer_smart_quotes: bool = False,
) -> dict[str, Any] | None:
    """Align `quote_text` against `blocks`, tolerating smart quotes, ellipses, and brackets."""
    draft_tokens = _tokenize_draft(quote_text)
    if not draft_tokens:
        return None
    src_tokens, _ = _tokenize_source_blocks(blocks)
    if not src_tokens:
        return None

    has_smart = has_outer_smart_quotes or any(ch in quote_text for ch in ('“', '”', '‘', '’'))
    has_ellipsis = any(t.kind == 'ellipsis' for t in draft_tokens)
    has_brackets = any(t.kind in ('bracket', 'affix_bracket') for t in draft_tokens)

    # Split draft tokens on ellipses into contiguous segments
    segments: list[list[_DraftToken]] = []
    cur: list[_DraftToken] = []
    for tok in draft_tokens:
        if tok.kind == 'ellipsis':
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)
    if not segments:
        return None

    # 1. Try exact scholarly alignment (0 wording differences outside permitted alterations)
    if all(len(seg) > 0 for seg in segments):
        first_seg = segments[0]
        first_word = next((t for t in first_seg if t.kind in ('word', 'affix_bracket')), None)
        candidate_starts: list[int] = []
        if first_word is not None:
            leading_pronoun_slot = first_seg[0].kind == 'bracket'
            for s_idx, stok in enumerate(src_tokens):
                matched_fw = (
                    _affix_matches(first_word, stok)
                    if first_word.kind == 'affix_bracket'
                    else first_word.norm == stok.norm
                )
                if matched_fw:
                    if first_seg[0].kind == 'bracket':
                        candidate_starts.append(s_idx)
                        if leading_pronoun_slot and s_idx > 0 and src_tokens[s_idx - 1].norm.casefold() in _PRONOUN_SUBSTITUTES:
                            candidate_starts.append(s_idx - 1)
                    else:
                        candidate_starts.append(s_idx)
        else:
            candidate_starts = [0]

        for start_idx in candidate_starts:
            ok, end_idx, seg_alts = _match_segment_at(
                first_seg,
                src_tokens,
                start_idx,
                is_first_segment=True,
                is_last_segment=(len(segments) == 1),
            )
            if not ok:
                continue
            pos = end_idx
            all_alts = list(seg_alts)
            all_ok = True
            for seg_pos, seg in enumerate(segments[1:], start=1):
                seg_fw = next((t for t in seg if t.kind in ('word', 'affix_bracket')), None)
                found_next = False
                limit = min(len(src_tokens), pos + MAX_ELLIPSIS_GAP_WORDS)
                for cand in range(pos, limit):
                    if seg_fw is not None:
                        if seg[0].kind != 'bracket':
                            matched_fw = (
                                _affix_matches(seg_fw, src_tokens[cand])
                                if seg_fw.kind == 'affix_bracket'
                                else seg_fw.norm == src_tokens[cand].norm
                            )
                            if not matched_fw:
                                continue
                    ok_s, next_end, next_alts = _match_segment_at(
                        seg,
                        src_tokens,
                        cand,
                        is_first_segment=False,
                        is_last_segment=(seg_pos == len(segments) - 1),
                    )
                    if ok_s:
                        pos = next_end
                        all_alts.extend(next_alts)
                        found_next = True
                        break
                if not found_next:
                    all_ok = False
                    break
            if all_ok:
                alterations: list[str] = []
                if has_smart:
                    alterations.append('smart_quotes')
                if has_ellipsis:
                    alterations.append('ellipses')
                if has_brackets or 'bracketed_insertions' in all_alts:
                    alterations.append('bracketed_insertions')
                matched_slice = src_tokens[start_idx:pos]
                return {
                    'matched': True,
                    'exact': True,
                    'score': 1.0,
                    'content_overlap': 1.0,
                    'start_token': start_idx,
                    'end_token': pos,
                    'matched_source_text': ' '.join(t.raw for t in matched_slice),
                    'alterations_tolerated': list(dict.fromkeys(alterations)),
                    'differences': [],
                    'diff_summary': '',
                }

    # 2. Approximate alignment for wording drift detection
    # Use non-bracket draft word tokens to locate best span in source tokens
    draft_cmp_tokens: list[_DraftToken] = [t for t in draft_tokens if t.kind in ('word', 'affix_bracket')]
    if not draft_cmp_tokens:
        return None
    draft_words = [
        _strip_edge_punct(t.prefix_bracket + t.raw.split(']', 1)[1]) if t.prefix_bracket else t.norm
        for t in draft_cmp_tokens
    ]
    draft_lower = [w.casefold() for w in draft_words]
    src_lower = [t.norm.casefold() for t in src_tokens]

    # Find anchor windows in src_tokens matching any draft content word
    draft_set = set(draft_lower)
    anchor_positions = [i for i, w in enumerate(src_lower) if w in anchor_filter(draft_set)]
    if not anchor_positions:
        anchor_positions = [i for i, w in enumerate(src_lower) if w in draft_set]
    if not anchor_positions:
        return None

    win_len = max(len(draft_words) + 8, int(len(draft_words) * 1.6))
    best_ratio = -1.0
    best_span: tuple[int, int] = (0, 0)
    checked_windows: set[tuple[int, int]] = set()
    for anchor in anchor_positions[:60]:
        for offset in (0, max(1, len(draft_words) // 2)):
            w_start = max(0, anchor - offset)
            w_end = min(len(src_tokens), w_start + win_len)
            if (w_start, w_end) in checked_windows:
                continue
            checked_windows.add((w_start, w_end))
            sm = difflib.SequenceMatcher(None, draft_lower, src_lower[w_start:w_end], autojunk=False)
            ratio = sm.ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                # Trim leading/trailing unmatched source tokens
                blocks_m = [b for b in sm.get_matching_blocks() if b.size > 0]
                if blocks_m:
                    s0 = max(w_start, w_start + blocks_m[0].b - blocks_m[0].a)
                    last_b = blocks_m[-1]
                    rem = max(0, len(draft_lower) - (last_b.a + last_b.size))
                    s1 = min(w_end, w_start + last_b.b + last_b.size + rem)
                else:
                    s0, s1 = w_start, w_end
                best_span = (s0, s1)

    s0, s1 = best_span
    if s1 <= s0:
        return None

    # Re-evaluate segment-aware diff on the best span [s0:s1]
    span_src = src_tokens[s0:s1]
    differences, tolerated = _compute_precise_differences(draft_tokens, span_src, has_smart=has_smart)
    if not differences:
        return {
            'matched': True,
            'exact': True,
            'score': 1.0,
            'content_overlap': 1.0,
            'start_token': s0,
            'end_token': s1,
            'matched_source_text': ' '.join(t.raw for t in span_src),
            'alterations_tolerated': tolerated,
            'differences': [],
            'diff_summary': '',
        }

    # Content word overlap check to avoid false matches on unrelated passages
    draft_content = [w for w in draft_lower if w not in _STOPWORDS and len(w) >= 2]
    span_set = {t.norm.casefold() for t in span_src}
    if draft_content:
        overlap = sum(1 for w in draft_content if w in span_set) / len(draft_content)
    else:
        overlap = sum(1 for w in draft_lower if w in span_set) / max(1, len(draft_lower))
    exact_ratio = difflib.SequenceMatcher(
        None,
        [w for w in draft_words],
        [t.norm for t in span_src],
        autojunk=False,
    ).ratio()
    if overlap < 0.50 or exact_ratio < 0.45:
        return None
    if len(draft_words) <= 3 and overlap < 0.67:
        return None

    return {
        'matched': True,
        'exact': False,
        'score': round(exact_ratio, 4),
        'content_overlap': round(overlap, 4),
        'start_token': s0,
        'end_token': s1,
        'matched_source_text': ' '.join(t.raw for t in span_src),
        'alterations_tolerated': tolerated,
        'differences': differences,
        'diff_summary': _format_diff_summary(differences),
    }


def anchor_filter(words: set[str]) -> set[str]:
    content = {w for w in words if w not in _STOPWORDS and len(w) >= 3}
    return content or words


def _compute_precise_differences(
    draft_tokens: Sequence[_DraftToken],
    span_src: Sequence[_SourceToken],
    *,
    has_smart: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Compare draft tokens against matched source span, ignoring ellipses & valid brackets."""
    tolerated: list[str] = []
    if has_smart:
        tolerated.append('smart_quotes')

    # Split on ellipses and align each segment independently within span_src
    segments: list[list[_DraftToken]] = []
    cur: list[_DraftToken] = []
    has_ellipsis = False
    for tok in draft_tokens:
        if tok.kind == 'ellipsis':
            has_ellipsis = True
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)
    if has_ellipsis:
        tolerated.append('ellipses')

    if len(segments) > 1:
        # Align each segment sequentially inside span_src
        diffs: list[dict[str, Any]] = []
        cursor = 0
        for seg_idx, seg in enumerate(segments):
            seg_words = [
                _strip_edge_punct(t.prefix_bracket + t.raw.split(']', 1)[1]) if t.prefix_bracket else t.norm
                for t in seg
                if t.kind in ('word', 'affix_bracket')
            ]
            if not seg_words:
                continue
            seg_lower = [w.casefold() for w in seg_words]
            best_sub = (cursor, min(len(span_src), cursor + len(seg_words) + 4))
            best_r = -1.0
            for st in range(cursor, max(cursor + 1, len(span_src) - len(seg_words) + 4)):
                ed = min(len(span_src), st + len(seg_words) + 4)
                r = difflib.SequenceMatcher(
                    None, seg_lower, [t.norm.casefold() for t in span_src[st:ed]], autojunk=False
                ).ratio()
                if r > best_r:
                    best_r = r
                    best_sub = (st, ed)
            # Trim excess leading/trailing source tokens on first/last segment
            st, ed = best_sub
            sm = difflib.SequenceMatcher(None, seg_lower, [t.norm.casefold() for t in span_src[st:ed]], autojunk=False)
            mblocks = [b for b in sm.get_matching_blocks() if b.size > 0]
            if mblocks:
                st_trim = st + max(0, mblocks[0].b - mblocks[0].a)
                ed_trim = min(ed, st + mblocks[-1].b + mblocks[-1].size + max(0, len(seg_lower) - (mblocks[-1].a + mblocks[-1].size)))
            else:
                st_trim, ed_trim = st, ed
            sub_diffs, sub_tol = _diff_single_segment(
                seg,
                span_src[st_trim:ed_trim],
                is_first_segment=(seg_idx == 0),
                is_last_segment=(seg_idx == len(segments) - 1),
            )
            diffs.extend(sub_diffs)
            tolerated.extend(sub_tol)
            cursor = ed_trim
        return diffs, list(dict.fromkeys(tolerated))

    seg = segments[0] if segments else []
    sub_diffs, sub_tol = _diff_single_segment(seg, span_src, is_first_segment=True, is_last_segment=True)
    tolerated.extend(sub_tol)
    return sub_diffs, list(dict.fromkeys(tolerated))


def _diff_single_segment(
    seg: Sequence[_DraftToken],
    src_slice: Sequence[_SourceToken],
    *,
    is_first_segment: bool = True,
    is_last_segment: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    tolerated: list[str] = []
    # Keep track of bracket tokens at their draft positions so pure bracketed insertions are tolerated
    non_bracket_draft: list[tuple[int, _DraftToken]] = []
    bracket_positions: set[int] = set()
    for idx, tok in enumerate(seg):
        if tok.kind == 'bracket':
            bracket_positions.add(idx)
            tolerated.append('bracketed_insertions')
        else:
            if tok.kind == 'affix_bracket':
                tolerated.append('bracketed_insertions')
            non_bracket_draft.append((idx, tok))

    d_norms: list[str] = []
    for _orig_idx, tok in non_bracket_draft:
        if tok.kind == 'affix_bracket' and tok.prefix_bracket:
            tail = _strip_edge_punct(tok.raw.split(']', 1)[1])
            d_norms.append(tok.prefix_bracket + tail)
        else:
            d_norms.append(tok.norm)
    s_norms = [t.norm for t in src_slice]

    # Case-insensitive alignment first, then check exact word, case, and interior punctuation match
    sm = difflib.SequenceMatcher(None, [w.casefold() for w in d_norms], [w.casefold() for w in s_norms], autojunk=False)
    differences: list[dict[str, Any]] = []
    last_nb_idx = len(non_bracket_draft) - 1
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == 'equal':
            for k in range(i2 - i1):
                nb_pos = i1 + k
                _orig_idx, dtok = non_bracket_draft[nb_pos]
                stok = src_slice[j1 + k]
                if dtok.kind == 'affix_bracket':
                    if not _affix_matches(dtok, stok):
                        differences.append({
                            'kind': 'replace',
                            'draft': dtok.raw,
                            'source': stok.norm,
                            'position': nb_pos,
                        })
                elif dtok.norm != stok.norm:
                    differences.append({
                        'kind': 'replace',
                        'draft': dtok.norm,
                        'source': stok.norm,
                        'position': nb_pos,
                    })
                elif not _interior_punct_matches(
                    dtok,
                    stok,
                    is_first=(is_first_segment and nb_pos == 0),
                    is_last=(is_last_segment and nb_pos == last_nb_idx),
                    before_ellipsis=(not is_last_segment and nb_pos == last_nb_idx),
                    after_ellipsis=(not is_first_segment and nb_pos == 0),
                ):
                    differences.append({
                        'kind': 'replace',
                        'draft': _normalize_smart(dtok.raw).strip('"\'”’»“‘«'),
                        'source': _normalize_smart(stok.raw).strip('"\'”’»“‘«'),
                        'position': nb_pos,
                    })
        elif tag == 'replace':
            # Check if a single source pronoun was replaced by an adjacent standalone bracket insertion:
            # account ONLY for that single pronoun and still report any unbracketed extra draft words.
            if (j2 - j1) == 1 and s_norms[j1].casefold() in _PRONOUN_SUBSTITUTES:
                bracket_adjacent = (
                    (i1 < len(non_bracket_draft) and (non_bracket_draft[i1][0] - 1 in bracket_positions))
                    or (i2 > i1 and (non_bracket_draft[i2 - 1][0] + 1 in bracket_positions))
                )
                if bracket_adjacent:
                    if i2 > i1:
                        differences.append({
                            'kind': 'insert',
                            'draft': ' '.join(d_norms[i1:i2]),
                            'source': '',
                            'position': i1,
                        })
                    continue
            draft_phrase = ' '.join(d_norms[i1:i2])
            source_phrase = ' '.join(s_norms[j1:j2])
            differences.append({
                'kind': 'replace',
                'draft': draft_phrase,
                'source': source_phrase,
                'position': i1,
            })
        elif tag == 'delete':
            draft_phrase = ' '.join(d_norms[i1:i2])
            differences.append({
                'kind': 'insert',
                'draft': draft_phrase,
                'source': '',
                'position': i1,
            })
        elif tag == 'insert':
            # Check if omitted source token was a pronoun adjacent to a standalone bracket
            if (j2 - j1) == 1 and s_norms[j1].casefold() in _PRONOUN_SUBSTITUTES:
                anchor_seg_idx = non_bracket_draft[i1][0] if i1 < len(non_bracket_draft) else len(seg)
                if (anchor_seg_idx - 1) in bracket_positions or anchor_seg_idx in bracket_positions:
                    continue
            source_phrase = ' '.join(s_norms[j1:j2])
            differences.append({
                'kind': 'delete',
                'draft': '',
                'source': source_phrase,
                'position': i1,
            })

    return differences, list(dict.fromkeys(tolerated))


def _format_diff_summary(differences: Sequence[dict[str, Any]]) -> str:
    parts: list[str] = []
    for diff in differences[:6]:
        kind = diff['kind']
        if kind == 'replace':
            parts.append(f'Replaced “{diff["source"]}” with “{diff["draft"]}”')
        elif kind == 'insert':
            parts.append(f'Inserted “{diff["draft"]}” not in source')
        elif kind == 'delete':
            parts.append(f'Omitted “{diff["source"]}” without ellipsis')
    if len(differences) > 6:
        parts.append(f'and {len(differences) - 6} more difference(s)')
    return '; '.join(parts) + ('.' if parts else '')


# ---------------------------------------------------------------------------
# Embedded quotation detection ("quoted in")
# ---------------------------------------------------------------------------


def _detect_embedded_quotation(
    *,
    db: Any,
    work: dict[str, Any],
    section: dict[str, Any],
    passage_row: Any,
    passage_blocks: Sequence[dict[str, Any]],
    matched_blocks: Sequence[dict[str, Any]],
    matched_source_text: str,
    edits: dict[tuple[str, str], dict[str, Any]],
    draft_mentions_quoted_in: bool,
) -> dict[str, Any] | None:
    """Detect embedded quotations from the source's own quotation and attribution evidence."""
    work_author = str(work.get('author') or '').strip()
    work_title = str(work.get('title') or '').strip()
    enclosing_source = f'{work_author}, {work_title}'.strip(', ') if work_author else work_title

    matched_ids = {b['id'] for b in matched_blocks}
    segments = segments_for_passage(passage_row['id'], edits, passage_blocks)

    # 1. Explicit segment or passage curation evidence (only when curated as a quotation or explicit secondary quote)
    for seg in segments:
        seg_blocks = [b for b in seg.get('blocks', []) if b.get('id') in matched_ids]
        if not seg_blocks:
            continue
        seg_type = str(seg.get('text_type') or '')
        seg_attr = str(seg.get('attribution') or '').strip()
        block_has_quote_mark = any(
            str(b.get('text_type') or '') == 'quotation' or str(b.get('kind') or '') in ('quotation', 'blockquote')
            for b in seg_blocks
        )
        if seg_type == 'quotation' or seg.get('is_quotation') or (
            block_has_quote_mark
            and seg_attr
            and seg_type != 'scripture'
            and seg_attr.casefold() != work_author.casefold()
            and 'unverified' not in seg_attr.casefold()
            and not seg_attr.lower().startswith('scripture')
        ):
            orig = seg_attr or 'Quoted source'
            return {
                'is_embedded': True,
                'original_source': orig,
                'enclosing_source': enclosing_source,
                'evidence': f'Source segment is curated as {seg_type or "embedded material"} attributed to {orig}.',
                'recommended_citation': f'{orig}, quoted in {enclosing_source}',
                'draft_mentions_quoted_in': draft_mentions_quoted_in,
            }

    # Check block/passage-level text_type or kind
    for blk in matched_blocks:
        btype = str(blk.get('text_type') or '')
        bkind = str(blk.get('kind') or '')
        battr = str(blk.get('attribution') or '').strip()
        if btype == 'quotation' or bkind in ('quotation', 'blockquote'):
            orig = (
                battr
                if battr and battr.casefold() != work_author.casefold() and 'unverified' not in battr.casefold()
                else _extract_attribution_name_from_blocks(db, work['id'], passage_blocks, blk) or 'Quoted source'
            )
            return {
                'is_embedded': True,
                'original_source': orig,
                'enclosing_source': enclosing_source,
                'evidence': f'Source block is marked as a {bkind or btype} with attribution evidence ({orig}).',
                'recommended_citation': f'{orig}, quoted in {enclosing_source}',
                'draft_mentions_quoted_in': draft_mentions_quoted_in,
            }

    # 2. Source's own textual quotation marks + attribution evidence
    matched_words = [w.casefold() for w in re.findall(r'\w+', _normalize_smart(matched_source_text))]
    if len(matched_words) < 3:
        return None
    matched_probe = ' '.join(matched_words[:min(6, len(matched_words))])

    for blk in matched_blocks:
        raw_blk_text = str(blk.get('text') or '')
        q_spans = _find_quoted_spans(raw_blk_text)
        for qs, qe, qinner in q_spans:
            qinner_words = ' '.join(w.casefold() for w in re.findall(r'\w+', _normalize_smart(qinner)))
            if matched_probe in qinner_words or qinner_words in ' '.join(matched_words):
                before_text = raw_blk_text[:qs]
                after_text = raw_blk_text[qe:]
                orig = _extract_attribution_phrase(before_text + ' ' + after_text)
                if not orig:
                    orig = _extract_attribution_name_from_blocks(db, work['id'], passage_blocks, blk)
                if orig:
                    return {
                        'is_embedded': True,
                        'original_source': orig,
                        'enclosing_source': enclosing_source,
                        'evidence': f'Matched text appears inside quotation marks in the source with attribution to {orig}.',
                        'recommended_citation': f'{orig}, quoted in {enclosing_source}',
                        'draft_mentions_quoted_in': draft_mentions_quoted_in,
                    }

    # Also check passage-level attribution override
    credit = passage_credit(passage_row['id'], edits)
    if credit:
        cattr = str(credit.get('attribution') or '').strip()
        if (
            cattr
            and work_author
            and cattr.casefold() != work_author.casefold()
            and 'unverified' not in cattr.casefold()
            and not cattr.lower().startswith('scripture')
            and ('quoted' in cattr.lower() or edits.get((passage_row['id'], 'text_type'), {}).get('value') == 'quotation')
        ):
            return {
                'is_embedded': True,
                'original_source': cattr,
                'enclosing_source': enclosing_source,
                'evidence': f'Source passage carries explicit quotation attribution ({cattr}).',
                'recommended_citation': f'{cattr}, quoted in {enclosing_source}',
                'draft_mentions_quoted_in': draft_mentions_quoted_in,
            }
    return None


def _extract_attribution_phrase(text: str) -> str:
    norm = _collapse_ws(text)
    for pat in _SOURCE_ATTR_PATTERNS:
        m = pat.search(norm)
        if m:
            candidate = m.group(1).strip().rstrip('.,;:')
            if candidate:
                return candidate
    # Parenthetical citation in source prose, e.g. "(Augustine, Confessions 1.1.1)"
    m_paren = re.search(r'\(([A-Z][A-Za-z.\'’\- ]{1,60}(?:,\s*[^)]{1,80})?)\)', norm)
    if m_paren:
        return m_paren.group(1).strip()
    return ''


def _note_block_anchors(blk: dict[str, Any]) -> set[str]:
    loc = blk.get('locator') or {}
    anchors: list[Any] = []
    for key in ('note_id', 'element_id', 'bookmark'):
        val = loc.get(key)
        anchors.extend(val if isinstance(val, list) else [val])
    anchors.extend(blk.get('bookmarks') or [])
    return {str(v) for v in anchors if v is not None and str(v)}


def _extract_attribution_name_from_blocks(
    db: Any,
    work_id: str,
    passage_blocks: Sequence[dict[str, Any]],
    target_block: dict[str, Any],
) -> str:
    # Check preceding block in the same passage
    target_idx = next((i for i, b in enumerate(passage_blocks) if b.get('id') == target_block.get('id')), None)
    if target_idx is not None and target_idx > 0:
        prev_text = str(passage_blocks[target_idx - 1].get('text') or '')
        attr = _extract_attribution_phrase(prev_text)
        if attr:
            return attr
    # Check trailing block in the same passage
    if target_idx is not None and target_idx + 1 < len(passage_blocks):
        next_text = str(passage_blocks[target_idx + 1].get('text') or '')
        attr = _extract_attribution_phrase(next_text)
        if attr:
            return attr
    # Check linked note_refs using (file_id, member, anchor) matching native_notes
    note_refs = target_block.get('note_refs') or []
    src_file_id = target_block.get('file_id')
    src_member = (target_block.get('locator') or {}).get('member')
    ref_targets: list[tuple[str | None, str | None, str]] = []
    for ref in note_refs:
        if not isinstance(ref, dict):
            continue
        target = ref.get('target') or {}
        if not isinstance(target, dict):
            target = {}
        if target.get('external_href'):
            continue
        anchor = target.get('note_id') or target.get('element_id') or target.get('bookmark')
        if anchor is None or not isinstance(anchor, (str, int)):
            anchor = ref.get('id')
        if anchor is None or not str(anchor).strip():
            continue
        ref_member = target.get('member') or src_member
        ref_targets.append((src_file_id, ref_member, str(anchor).strip()))
    if ref_targets:
        notes_by_key: dict[tuple[str | None, str | None, str], list[dict[str, Any]]] = {}
        for blk in block_records.iter_blocks_for_work(db, work_id):
            loc = blk.get('locator') or {}
            is_note = blk.get('kind') == 'note' or loc.get('note_id') is not None
            if not is_note:
                continue
            b_file = blk.get('file_id')
            b_member = loc.get('member')
            for anc in _note_block_anchors(blk):
                notes_by_key.setdefault((b_file, b_member, anc), []).append(blk)
        matched_notes: list[dict[str, Any]] = []
        seen_bids: set[str] = set()
        for tkey in ref_targets:
            cands = notes_by_key.get(tkey, [])
            if len(cands) != 1:
                # Ambiguous or unresolved within (file_id, member, anchor): do not guess across files/chapters
                continue
            cand = cands[0]
            cid = str(cand.get('id') or f"{cand.get('file_id')}:{cand.get('ordinal')}")
            if cid not in seen_bids:
                seen_bids.add(cid)
                matched_notes.append(cand)
        if len(matched_notes) == 1:
            note_txt = _collapse_ws(str(matched_notes[0].get('text') or ''))
            if note_txt:
                return note_txt[:160]
    return ''


# ---------------------------------------------------------------------------
# Locator ladder comparison
# ---------------------------------------------------------------------------


def _norm_page_range(val: str) -> str:
    cleaned = _collapse_ws(val).casefold()
    cleaned = re.sub(r'^(?:pp?|pages?)\.?\s*', '', cleaned)
    cleaned = re.sub(r'\s*[–-]\s*', '-', cleaned)
    return cleaned.strip()


def _parse_int_range(norm_val: str) -> tuple[int, int] | None:
    m = re.fullmatch(r'(\d+)(?:-(\d+))?', norm_val)
    if not m:
        return None
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else start
    return (min(start, end), max(start, end))


def _norm_heading_or_chapter(val: str) -> str:
    cleaned = _collapse_ws(val).casefold()
    cleaned = re.sub(r'^(?:chap(?:ter)?|sec(?:tion)?|ch)\.?\s*', '', cleaned)
    cleaned = cleaned.strip('“”"\' ')
    return cleaned


def _norm_std_ref(val: str) -> str:
    cleaned = _collapse_ws(val).casefold()
    cleaned = re.sub(r'\s*[–-]\s*', '-', cleaned)
    cleaned = re.sub(r'\s*:\s*', ':', cleaned)
    return cleaned


def _roman_to_int(token: str) -> int | None:
    vals = {'i': 1, 'v': 5, 'x': 10, 'l': 50, 'c': 100, 'd': 500, 'm': 1000}
    s = token.casefold().strip()
    if not s or not all(ch in vals for ch in s):
        return None
    total = 0
    prev = 0
    for ch in reversed(s):
        v = vals[ch]
        total = total - v if v < prev else total + v
        prev = v
    return total


def _parse_ref_parts(part: str) -> tuple[str, tuple[tuple[int, int] | int | str, ...]]:
    cleaned = _norm_std_ref(part)
    m = re.match(r'^([a-z][a-z\s.]{0,40}?)\s+(\d.+)$', cleaned)
    if m:
        prefix = re.sub(r'\s+', ' ', m.group(1).strip().rstrip('.'))
        rest = m.group(2).strip()
    else:
        prefix = ''
        rest = cleaned
    comps: list[tuple[int, int] | int | str] = []
    for raw_c in re.split(r'[.:]+', rest):
        c = raw_c.strip()
        if not c:
            continue
        rm = re.fullmatch(r'(\d+)-(\d+)', c)
        if rm:
            a, b = int(rm.group(1)), int(rm.group(2))
            comps.append((min(a, b), max(a, b)))
        elif c.isdigit():
            comps.append(int(c))
        else:
            rval = _roman_to_int(c)
            comps.append(rval if rval is not None else c)
    return prefix, tuple(comps)


def _std_ref_single_matches(draft_val: str, source_val: str) -> bool:
    d_norm = _norm_std_ref(draft_val)
    s_norm = _norm_std_ref(source_val)
    if not d_norm or not s_norm:
        return False
    if d_norm == s_norm:
        return True
    # Handle hyphenated full reference range on source, e.g. "1.2.1-1.2.5" vs "1.2.3"
    if '-' in s_norm and re.fullmatch(r'[^-]+-[^-]+', s_norm):
        s_lo_raw, s_hi_raw = s_norm.split('-', 1)
        p_lo, c_lo = _parse_ref_parts(s_lo_raw)
        p_hi, c_hi = _parse_ref_parts(s_hi_raw)
        p_d, c_d = _parse_ref_parts(d_norm)
        if c_lo and c_hi and len(c_lo) == len(c_hi) == len(c_d):
            if (not p_d or not p_lo or p_d == p_lo) and all(isinstance(x, int) for x in (*c_lo, *c_hi, *c_d)):
                if c_lo <= c_d <= c_hi:
                    return True
    d_prefix, d_comps = _parse_ref_parts(d_norm)
    s_prefix, s_comps = _parse_ref_parts(s_norm)
    if not d_comps or not s_comps:
        return d_norm == s_norm
    if d_prefix and s_prefix and d_prefix != s_prefix:
        return False
    if d_prefix != s_prefix and (d_prefix or s_prefix):
        return False
    if len(d_comps) != len(s_comps):
        return False
    for dc, sc in zip(d_comps, s_comps, strict=True):
        if isinstance(sc, tuple):
            if isinstance(dc, tuple):
                if not (sc[0] <= dc[0] and dc[1] <= sc[1]):
                    return False
            elif isinstance(dc, int):
                if not (sc[0] <= dc <= sc[1]):
                    return False
            else:
                return False
        elif isinstance(dc, tuple):
            return False
        elif dc != sc:
            return False
    return True


def _std_ref_matches(draft_val: str, source_val: str) -> bool:
    source_parts = [p.strip() for p in re.split(r'\s*[,;]\s*', source_val) if p.strip()]
    return any(_std_ref_single_matches(draft_val, sp) for sp in (source_parts or [source_val]))


def _section_locator_matches(draft_val: str, source_val: str) -> bool:
    d_sec = _norm_heading_or_chapter(draft_val)
    s_sec = _norm_heading_or_chapter(source_val)
    if not d_sec or not s_sec:
        return False
    if d_sec == s_sec:
        return True
    # Pure numeric or Roman chapter/section numbers must match whole leading number boundaries, never 1 in 10
    if re.fullmatch(r'(?:\d+(?:\.\d+)*|[ivxlcdm]+)', d_sec):
        if d_sec.isdigit():
            pattern = rf'^(?:chapter|section|part|book)?\s*0*{re.escape(d_sec)}(?!\d|\.\d)(?=$|[\s:.,;–-])'
            return bool(re.match(pattern, s_sec, re.I))
        pattern = rf'^(?:chapter|section|part|book)?\s*{re.escape(d_sec)}(?=$|[\s:.,;–-])'
        return bool(re.match(pattern, s_sec, re.I))
    # Phrase heading match on word boundaries (with numeric boundary safety for "part 1" vs "part 10")
    if len(d_sec) >= 3:
        return bool(re.search(rf'(?<![A-Za-z0-9]){re.escape(d_sec)}(?![A-Za-z0-9])', s_sec))
    return False


def _check_locator_against_ladder(
    lib: Any,
    *,
    work: dict[str, Any],
    section: dict[str, Any],
    passage_row: Any,
    matched_blocks: Sequence[dict[str, Any]],
    catalog: dict[str, Any],
    edits: dict[tuple[str, str], dict[str, Any]],
    draft_locator: dict[str, Any] | None,
) -> dict[str, Any]:
    """Check the draft's cited locator against the work's resolved citation locator ladder."""
    passage_id = passage_row['id']
    work_event, _wb = citations._annotation(edits, work['id'])
    section_event, sb = citations._annotation(edits, section['id'], section.get('source_bibliography'))
    passage_bib = edits.get((passage_id, 'bibliography'))
    if passage_bib:
        section_event, sb = citations._annotation(edits, passage_id, section_event)

    file_ids = json.loads(passage_row['data']).get('file_ids', [])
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
    uses_witness = origin == 'page_witness'
    expected_display = str(resolved.get('display') or resolved.get('value') or '').strip()
    source_value = str(resolved.get('value') or '').strip()
    is_pending = (
        resolved.get('status') == 'pending_verification'
        or bool(resolved.get('partial_coverage'))
        or bool(resolved.get('has_conflict'))
    )
    ladder_reason = str(resolved.get('ladder_reason') or resolved.get('evidence') or '').strip()

    def build_result(matched: bool, reason: str) -> dict[str, Any]:
        return {
            'matched': matched,
            'reason': reason,
            'ladder_rung': rung,
            'uses_page_witness': uses_witness,
            'pending_verification': is_pending or (rung == 'printed_page' and resolved.get('verified') is False),
            'partial_coverage': bool(resolved.get('partial_coverage')),
            'has_conflict': bool(resolved.get('has_conflict')),
            'locator_source': origin,
            'locator_source_label': str(resolved.get('origin_label') or rung.replace('_', ' ').capitalize()),
            'draft_locator': draft_locator,
            'source_locator': resolved,
            'warnings': list(dict.fromkeys(ladder_warnings))[:10],
        }

    # 1. Forbidden ordinals / layout / PDF index always fail
    if draft_locator is not None and draft_locator.get('type') == 'forbidden_ordinal':
        return build_result(
            False,
            f'Draft cites “{draft_locator["raw"]}”, which is an extraction ordinal, PDF page index, or layout position (never a valid citation locator). '
            + (f'Expected {rung.replace("_", " ")} locator: {expected_display}.' if expected_display else ''),
        )

    # 2. Missing draft locator
    if draft_locator is None:
        if rung == 'unavailable':
            return build_result(
                False,
                'Draft omits a citation locator and this source copy has no printed page, page witness, standard reference, or chapter/section locator.',
            )
        return build_result(
            False,
            f'Draft omits a citation locator; matched source resolves on the locator ladder ({rung.replace("_", " ")}) to {expected_display}.',
        )

    draft_type = str(draft_locator.get('type') or '')
    draft_val = str(draft_locator.get('value') or '')

    if rung == 'printed_page':
        if draft_type != 'page':
            label_prefix = 'same-edition page witness' if uses_witness else 'printed page'
            return build_result(
                False,
                f'Source resolves to {label_prefix} {expected_display} (ladder rung 1), but draft cited {draft_locator.get("raw", draft_val)}.',
            )
        d_norm = _norm_page_range(draft_val)
        s_norm = _norm_page_range(source_value)
        d_rng = _parse_int_range(d_norm)
        s_rng = _parse_int_range(s_norm)
        values_match = (d_norm == s_norm) or (
            d_rng is not None and s_rng is not None and d_rng[0] <= s_rng[0] and s_rng[1] <= d_rng[1]
        )
        if is_pending or resolved.get('verified') is not True:
            detail = ladder_reason or 'Printed page candidate on the source copy requires verification.'
            if values_match:
                return build_result(
                    False,
                    f'Draft cites page {draft_val}, matching candidate {source_value}, which is unverified or incomplete ({detail}).',
                )
            return build_result(
                False,
                f'Draft cites page {draft_val}, while the unverified source page candidate is {source_value} ({detail}).',
            )
        if values_match:
            if d_norm == s_norm:
                reason = (
                    f'Matches same-edition page witness “{resolved["witness"]["witness_identity"]}” (printed page {source_value}).'
                    if uses_witness and isinstance(resolved.get('witness'), dict)
                    else f'Matches source printed page {source_value}.'
                )
            else:
                reason = (
                    f'Covers same-edition page witness (printed page {source_value}).'
                    if uses_witness
                    else f'Covers source printed page range {source_value}.'
                )
            return build_result(True, reason)
        label_prefix = 'same-edition page witness' if uses_witness else 'source printed page'
        return build_result(
            False,
            f'Draft cites page {draft_val}, but matched source resolves to {label_prefix} {source_value}.',
        )

    if rung == 'standard_reference':
        if draft_type not in ('standard_reference', 'verse'):
            return build_result(
                False,
                f'Source has no printed page and resolves to standard reference {expected_display} (ladder rung 2), but draft cited {draft_locator.get("raw", draft_val)}.',
            )
        if is_pending:
            detail = ladder_reason or 'Standard reference on the source copy requires verification.'
            return build_result(
                False,
                f'Draft cites standard reference “{draft_val}”, which matches an unverified/pending standard reference ({detail}).',
            )
        if _std_ref_matches(draft_val, source_value):
            return build_result(True, f'Matches standard reference {expected_display}.')
        return build_result(
            False,
            f'Draft cites standard reference “{draft_val}”, but matched source resolves to “{source_value}”.',
        )

    if rung == 'chapter_or_section':
        if draft_type == 'page':
            return build_result(
                False,
                f'Draft cites printed page {draft_val}, but this source copy has no printed page markers or same-edition page witness; ladder falls back to {expected_display}.',
            )
        if draft_type in ('chapter', 'section', 'paragraph'):
            if _section_locator_matches(draft_val, source_value):
                return build_result(True, f'Matches {rung.replace("_", " ")} locator {expected_display}.')
            return build_result(
                False,
                f'Draft cites {draft_locator.get("raw", draft_val)}, but matched source resolves to {expected_display}.',
            )
        return build_result(
            False,
            f'Draft cites {draft_locator.get("raw", draft_val)}, which does not match {expected_display}.',
        )

    return build_result(
        False,
        f'Draft cites {draft_locator.get("raw", draft_val)}, but no printed page, page witness, standard reference, or chapter/section locator exists on the matched source.',
    )


# ---------------------------------------------------------------------------
# Candidate matching against library
# ---------------------------------------------------------------------------


def _author_matches_text(cited_author: str, candidate_text: str) -> bool:
    ca = _collapse_ws(cited_author).casefold()
    cand = _collapse_ws(candidate_text).casefold()
    if not ca or not cand:
        return False
    if ca in cand:
        return True
    parts = [re.sub(r'[^a-z0-9]', '', p) for p in ca.split()]
    parts = [p for p in parts if len(p) >= 2]
    if not parts:
        return False
    last_name = parts[-1]
    return bool(re.search(rf'(?<![a-z0-9]){re.escape(last_name)}(?![a-z0-9])', cand))


def _title_matches_text(cited_title: str, candidate_title: str) -> bool:
    ct = _collapse_ws(cited_title).strip('“”"\'.,;: ').casefold()
    wt = _collapse_ws(candidate_title).strip('“”"\'.,;: ').casefold()
    if not ct or not wt:
        return False
    if ct == wt:
        return True
    if len(ct) >= 4 and re.search(rf'(?<![a-z0-9]){re.escape(ct)}(?![a-z0-9])', wt):
        return True
    if len(wt) >= 4 and re.search(rf'(?<![a-z0-9]){re.escape(wt)}(?![a-z0-9])', ct):
        return True
    return False


def _work_matches_citation(work: dict[str, Any], cited_author: str, cited_title: str) -> int:
    """Return a match score (0 = no hint match, >0 = matching author/title)."""
    score = 0
    if cited_author:
        w_author = str(work.get('author') or '')
        contrib_names = ' '.join(str(c.get('name') or '') for c in work.get('contributors', []))
        if _author_matches_text(cited_author, w_author) or _author_matches_text(cited_author, contrib_names):
            score += 2
    if cited_title:
        w_title = str(work.get('title') or '')
        if _title_matches_text(cited_title, w_title):
            score += 3
    return score


def _display_people_names(people: Any) -> list[str]:
    names: list[str] = []
    if not isinstance(people, list):
        return names
    for person in people:
        if isinstance(person, str) and person.strip():
            names.append(person.strip())
        elif isinstance(person, dict):
            disp = str(citations._display(person) or '').strip()
            if not disp:
                disp = str(person.get('name') or person.get('literal') or '').strip()
            if disp:
                names.append(disp)
    return names


def _resolve_scoped_writers(
    *,
    work: dict[str, Any],
    section: dict[str, Any],
    passage_row: Any | None = None,
    passage_blocks: Sequence[dict[str, Any]] = (),
    matched_blocks: Sequence[dict[str, Any]] = (),
    edits: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> tuple[list[str], str]:
    """Resolve the narrowest valid writer credit(s) (`segment -> passage -> section -> work`).

    Keeps authors distinct from volume editors, translators, and quoted people so
    anthology contents are never silently attributed to volume editors or other contributors.
    """
    eff_edits = edits or {}
    passage_id = str(passage_row['id']) if passage_row is not None else ''
    matched_ids = {b.get('id') for b in matched_blocks if b.get('id')}

    # 1. Non-quotation, non-scripture segment credit scoped to the matched blocks
    if passage_id and passage_blocks:
        segments = segments_for_passage(passage_id, eff_edits, passage_blocks)
        overlapping = [
            seg
            for seg in segments
            if not matched_ids or ({b.get('id') for b in seg.get('blocks', [])} & matched_ids)
        ]
        non_quote_segs = [
            seg
            for seg in overlapping
            if str(seg.get('text_type') or '') not in ('quotation', 'scripture')
        ]
        if non_quote_segs:
            seg_writers: list[str] = []
            for seg in non_quote_segs:
                seg_bib = seg.get('bibliography') if isinstance(seg.get('bibliography'), dict) else {}
                seg_authors = _display_people_names(seg_bib.get('authors'))
                if seg_authors:
                    seg_writers.extend(seg_authors)
                else:
                    s_attr = str(seg.get('attribution') or '').strip()
                    if s_attr and 'unverified' not in s_attr.casefold():
                        seg_writers.append(s_attr)
            if seg_writers:
                return list(dict.fromkeys(seg_writers)), 'segment credit'

    # 2. Passage-level explicit attribution or bibliography credit
    if passage_id:
        p_attr_ev = eff_edits.get((passage_id, 'attribution'))
        if isinstance(p_attr_ev, dict):
            pattr = str(p_attr_ev.get('value') or '').strip()
            if pattr and 'unverified' not in pattr.casefold():
                return [pattr], 'passage attribution'
        p_bib_ev = eff_edits.get((passage_id, 'bibliography'))
        if isinstance(p_bib_ev, dict):
            p_bib_val = p_bib_ev.get('value') if isinstance(p_bib_ev.get('value'), dict) else {}
            if 'authors' in p_bib_val and p_bib_val.get('type') != 'scripture':
                return _display_people_names(p_bib_val.get('authors')), 'passage bibliography'

    # 3. Section-level contribution bibliography or non-volume attribution
    sec_id = str(section.get('id') or '')
    work_author = str(work.get('author') or '').strip()
    if sec_id:
        _sec_ev, sb = citations._annotation(eff_edits, sec_id, section.get('source_bibliography'))
        citation_type = str(sb.get('type') or 'book')
        sec_attr_ev = eff_edits.get((sec_id, 'attribution'))
        sec_attr = (
            str(sec_attr_ev.get('value') or '').strip()
            if isinstance(sec_attr_ev, dict)
            else str(section.get('attribution') or '').strip()
        )
        if citation_type != 'book':
            s_authors = _display_people_names(sb.get('authors'))
            if s_authors:
                return s_authors, 'section contribution credit'
            if sec_attr and 'unverified' not in sec_attr.casefold() and sec_attr.casefold() != work_author.casefold():
                return [sec_attr], 'section attribution'
            return [], 'section contribution credit'
        if sec_attr and 'unverified' not in sec_attr.casefold() and sec_attr.casefold() != work_author.casefold():
            return [sec_attr], 'section attribution'

    # 4. Work-level authors (keeping editors, translators, and non-author contributors distinct)
    _work_ev, wb = citations._annotation(eff_edits, work['id']) if work.get('id') else ({}, {})
    if 'authors' in wb:
        w_authors = _display_people_names(wb.get('authors'))
        if w_authors:
            return w_authors, 'work authors'
        w_editors = _display_people_names(wb.get('editors'))
        return w_editors, 'work editors'

    non_author_roles = {
        str(c.get('name') or '').strip().casefold()
        for c in work.get('contributors', [])
        if isinstance(c, dict)
        and str(c.get('name') or '').strip()
        and str(c.get('role') or '').strip().casefold() not in ('', 'author')
    }
    explicit_author_names = {
        str(c.get('name') or '').strip().casefold()
        for c in work.get('contributors', [])
        if isinstance(c, dict)
        and str(c.get('name') or '').strip()
        and str(c.get('role') or '').strip().casefold() == 'author'
    }
    author_role_writers: list[str] = []
    if work_author and (work_author.casefold() in explicit_author_names or work_author.casefold() not in non_author_roles):
        author_role_writers.append(work_author)
    for contrib in work.get('contributors', []):
        if not isinstance(contrib, dict):
            continue
        role = str(contrib.get('role') or '').strip().casefold()
        name = str(contrib.get('name') or '').strip()
        if name and role in ('', 'author') and name not in author_role_writers:
            author_role_writers.append(name)
    if author_role_writers:
        return author_role_writers, 'work authors'

    editor_only: list[str] = []
    for contrib in work.get('contributors', []):
        if not isinstance(contrib, dict):
            continue
        role = str(contrib.get('role') or '').strip().casefold()
        name = str(contrib.get('name') or '').strip()
        if name and role == 'editor' and name not in editor_only:
            editor_only.append(name)
    return editor_only, 'work editors'


def _citation_attribution_conflicts(
    work: dict[str, Any],
    section: dict[str, Any],
    cited_author: str,
    cited_title: str,
    *,
    passage_row: Any | None = None,
    passage_blocks: Sequence[dict[str, Any]] = (),
    matched_blocks: Sequence[dict[str, Any]] = (),
    edits: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> tuple[bool, list[str]]:
    """Return `(conflicts, scoped_writers)` comparing cited author/title against resolved source scope."""
    scoped_writers, _scope_kind = _resolve_scoped_writers(
        work=work,
        section=section,
        passage_row=passage_row,
        passage_blocks=passage_blocks,
        matched_blocks=matched_blocks,
        edits=edits,
    )
    if cited_author:
        if not scoped_writers or not any(_author_matches_text(cited_author, writer) for writer in scoped_writers):
            return True, scoped_writers
    if cited_title:
        w_title = str(work.get('title') or '')
        sec_title = str(section.get('title') or '')
        sb_title = ''
        if section.get('id') and edits is not None:
            _sec_ev, sb = citations._annotation(edits, str(section['id']), section.get('source_bibliography'))
            sb_title = str(sb.get('title') or '')
        if not (
            _title_matches_text(cited_title, w_title)
            or _title_matches_text(cited_title, sec_title)
            or _title_matches_text(cited_title, sb_title)
        ):
            return True, scoped_writers
    return False, scoped_writers


def _search_and_match_quotation(
    lib: Any,
    draft_q: DraftQuotation,
    *,
    works: dict[str, dict[str, Any]],
    catalog: dict[str, Any],
    edits: dict[tuple[str, str], dict[str, Any]],
    db: Any,
    db_works: dict[str, dict[str, Any]],
    sections_cache: dict[str, dict[str, Any]],
    blocks_cache: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    """Match one DraftQuotation against the library using local FTS5 + scholarly span alignment."""
    draft_tokens = _tokenize_draft(draft_q.quote_text)
    query_terms: list[str] = []
    for tok in draft_tokens:
        if tok.kind == 'word':
            w = tok.norm.casefold()
            if w not in _STOPWORDS and len(w) >= 2 and w not in query_terms:
                query_terms.append(w)
    if not query_terms:
        for tok in draft_tokens:
            if tok.kind == 'word':
                w = tok.norm.casefold()
                if w not in query_terms:
                    query_terms.append(w)

    cited_work_scores = {
        wid: _work_matches_citation(w, draft_q.cited_author, draft_q.cited_title)
        for wid, w in works.items()
    }
    cited_work_ids = [wid for wid, sc in cited_work_scores.items() if sc > 0]

    candidate_rows: list[Any] = []
    seen_pids: set[str] = set()
    is_sharded = getattr(db, 'is_sharded', False)

    if query_terms:
        fts_terms = ['"' + t.replace('"', '""') + '"' for t in query_terms[:16]]
        if is_sharded:
            rows = db.search_passages_fts(fts_terms, limit=150)
        else:
            cond = ' OR '.join(fts_terms)
            rows = db.execute(
                'SELECT p.*, bm25(passage_fts, 1, 2, 1) rank '
                'FROM passage_fts JOIN passages p ON p.rowid = passage_fts.rowid '
                'WHERE passage_fts MATCH ? AND p.boilerplate = 0 '
                'ORDER BY rank LIMIT 150',
                (cond,),
            ).fetchall()
        for r in rows:
            if r['id'] not in seen_pids:
                seen_pids.add(r['id'])
                candidate_rows.append(r)

    # Also inspect passages from explicitly cited works in case FTS rank missed a short/drifted quote
    if cited_work_ids:
        target_wids = cited_work_ids[:5]
        if is_sharded:
            for _wid, sdb in db.iter_work_shards(target_wids):
                wrows = sdb.execute(
                    'SELECT * FROM passages WHERE work_id = ? AND boilerplate = 0 LIMIT 120',
                    (_wid,),
                ).fetchall()
                for r in wrows:
                    if r['id'] not in seen_pids:
                        seen_pids.add(r['id'])
                        candidate_rows.append(r)
        else:
            for wid in target_wids:
                wrows = db.execute(
                    'SELECT * FROM passages WHERE work_id = ? AND boilerplate = 0 LIMIT 120',
                    (wid,),
                ).fetchall()
                for r in wrows:
                    if r['id'] not in seen_pids:
                        seen_pids.add(r['id'])
                        candidate_rows.append(r)

    scored_candidates: list[tuple[tuple[int, float, int, float], dict[str, Any]]] = []
    best_wording_key: tuple[int, float, int, float] = (-1, -1.0, -1, -1.0)

    for row in candidate_rows:
        work = works.get(row['work_id'])
        db_work = db_works.get(row['work_id'])
        if work is None or db_work is None:
            continue
        try:
            row_data = json.loads(row['data'])
        except ValueError:
            continue
        if not lib._current_files(row_data, db_work):
            continue

        pid = row['id']
        passage_blocks = blocks_cache.get(pid)
        if passage_blocks is None:
            passage_blocks = block_records.blocks_in_range(
                db, row['work_id'], row['first_ordinal'], row['last_ordinal']
            )
            blocks_cache[pid] = passage_blocks
        if not passage_blocks:
            continue

        alignment = _best_scholarly_alignment(
            draft_q.quote_text,
            passage_blocks,
            has_outer_smart_quotes=draft_q.had_outer_smart_quotes,
        )
        if alignment is None:
            continue

        src_tokens, _ = _tokenize_source_blocks(passage_blocks)
        s0 = alignment['start_token']
        s1 = max(s0 + 1, alignment['end_token'])
        matched_block_indices = [
            src_tokens[k].block_idx
            for k in range(s0, min(s1, len(src_tokens)))
        ]
        if matched_block_indices:
            b_lo = max(0, min(matched_block_indices))
            b_hi = min(len(passage_blocks) - 1, max(matched_block_indices))
            matched_blocks = passage_blocks[b_lo : b_hi + 1]
        else:
            matched_blocks = passage_blocks[:1]

        work_hint_score = cited_work_scores.get(row['work_id'], 0)
        cand_key = (
            1 if alignment['exact'] else 0,
            float(alignment['score']),
            work_hint_score,
            float(alignment['content_overlap']),
        )
        cand_obj = {
            'row': row,
            'work': work,
            'passage_blocks': passage_blocks,
            'matched_blocks': matched_blocks,
            'alignment': alignment,
            'work_hint_score': work_hint_score,
        }
        scored_candidates.append((cand_key, cand_obj))
        if cand_key > best_wording_key:
            best_wording_key = cand_key

    if not scored_candidates:
        return {
            'matched': False,
            'status': 'not_in_library',
            'issues': ['not_in_library'],
            'wording_check': {
                'matched': False,
                'exact': False,
                'alterations_tolerated': [],
                'matched_source_text': '',
                'differences': [],
                'diff_summary': 'No matching source passage was found in the current library.',
            },
            'locator_check': {
                'matched': False,
                'reason': 'Source passage was not found in the current library.',
                'ladder_rung': 'unavailable',
                'uses_page_witness': False,
                'locator_source': 'unavailable',
                'locator_source_label': 'Unavailable',
                'draft_locator': draft_q.cited_locator,
                'source_locator': None,
                'warnings': [],
            },
            'quoted_in': None,
            'source_match': None,
        }

    top_candidates = [c for key, c in scored_candidates if key == best_wording_key]

    def _section_for(cand_row: Any) -> dict[str, Any]:
        sid = cand_row['section_id']
        sec = sections_cache.get(sid)
        if sec is None:
            section_row = db.execute('SELECT data FROM sections WHERE id = ?', (sid,)).fetchone()
            sec = json.loads(section_row['data']) if section_row else {'id': sid, 'title': cand_row['section_title']}
            sections_cache[sid] = sec
        return sec

    # Disambiguate wording-tied candidates using locator agreement (and attribution consistency)
    best = top_candidates[0]
    section = _section_for(best['row'])
    locator_check: dict[str, Any] | None = None
    if len(top_candidates) > 1:
        best_tie_rank = (-1, -1)
        for cand in top_candidates[:12]:
            c_sec = _section_for(cand['row'])
            c_loc = _check_locator_against_ladder(
                lib,
                work=cand['work'],
                section=c_sec,
                passage_row=cand['row'],
                matched_blocks=cand['matched_blocks'],
                catalog=catalog,
                edits=edits,
                draft_locator=draft_q.cited_locator,
            )
            c_conflict, _ = _citation_attribution_conflicts(
                cand['work'],
                c_sec,
                draft_q.cited_author,
                draft_q.cited_title,
                passage_row=cand['row'],
                passage_blocks=cand['passage_blocks'],
                matched_blocks=cand['matched_blocks'],
                edits=edits,
            )
            c_attr_ok = 0 if c_conflict else 1
            c_rank = (c_attr_ok, 1 if c_loc['matched'] else 0)
            if c_rank > best_tie_rank:
                best_tie_rank = c_rank
                best = cand
                section = c_sec
                locator_check = c_loc

    row = best['row']
    work = best['work']
    passage_blocks = best['passage_blocks']
    matched_blocks = best['matched_blocks']
    alignment = best['alignment']

    # Detect embedded quotation ("quoted in")
    embedded = _detect_embedded_quotation(
        db=db,
        work=work,
        section=section,
        passage_row=row,
        passage_blocks=passage_blocks,
        matched_blocks=matched_blocks,
        matched_source_text=alignment['matched_source_text'],
        edits=edits,
        draft_mentions_quoted_in=draft_q.draft_mentions_quoted_in,
    )

    if locator_check is None:
        locator_check = _check_locator_against_ladder(
            lib,
            work=work,
            section=section,
            passage_row=row,
            matched_blocks=matched_blocks,
            catalog=catalog,
            edits=edits,
            draft_locator=draft_q.cited_locator,
        )

    # Reject attribution mismatch whenever cited author or title conflicts with the resolved
    # scoped writer (`segment -> passage -> section -> work`), even if cited book is absent from catalog.
    has_conflict, scoped_writers = _citation_attribution_conflicts(
        work,
        section,
        draft_q.cited_author,
        draft_q.cited_title,
        passage_row=row,
        passage_blocks=passage_blocks,
        matched_blocks=matched_blocks,
        edits=edits,
    )
    if has_conflict:
        cited_desc = ', '.join(p for p in (draft_q.cited_author, draft_q.cited_title) if p)
        actual_writer_desc = '; '.join(scoped_writers) if scoped_writers else (str(work.get('author') or '') or 'unverified attribution')
        locator_check = {
            **locator_check,
            'matched': False,
            'reason': (
                f'Draft citation names “{cited_desc}”, '
                f'but this wording was matched in “{work["title"]}” ({actual_writer_desc}).'
            ),
        }

    issues: list[str] = []
    if embedded is not None:
        issues.append('embedded_quotation')
    if not locator_check['matched']:
        issues.append('locator_mismatch')
    if not alignment['exact']:
        issues.append('wording_drift')
    if not issues:
        issues.append('verified')

    # Primary severity is worst-first
    issues.sort(key=lambda code: SEVERITY_RANK[code])
    primary_status = issues[0]

    base_url = local_base_url(lib)
    passage_id = row['id']
    source_match = {
        'work_id': work['id'],
        'work_title': str(work.get('title') or ''),
        'work_author': str(work.get('author') or ''),
        'section_id': str(section.get('id') or row['section_id']),
        'section_title': str(section.get('title') or row['section_title'] or ''),
        'passage_id': passage_id,
        'block_ids': [b['id'] for b in matched_blocks],
        'read_url': f'{base_url}/read/{passage_id}',
        'cite_url': f'{base_url}/cite/{passage_id}',
        'read_path': f'/read/{passage_id}',
        'cite_path': f'/cite/{passage_id}',
    }

    return {
        'matched': True,
        'status': primary_status,
        'issues': issues,
        'wording_check': {
            'matched': True,
            'exact': bool(alignment['exact']),
            'alterations_tolerated': list(alignment['alterations_tolerated']),
            'matched_source_text': str(alignment['matched_source_text']),
            'differences': list(alignment['differences']),
            'diff_summary': str(alignment['diff_summary']),
        },
        'locator_check': locator_check,
        'quoted_in': embedded,
        'source_match': source_match,
    }


# ---------------------------------------------------------------------------
# Durable, project-scoped, auto-expiring acknowledgments
# ---------------------------------------------------------------------------


def acknowledgments_path(lib: Any) -> Path:
    return lib.state / ACKNOWLEDGMENTS_FILENAME


def _validate_reason(value: Any) -> str:
    return validate_multiline(value, 'Acknowledgment reason', maximum=MAX_REASON_CHARS, required=True)


def _validate_sha256_hex(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{64}', value):
        raise ValueError(f'{label} must be a valid SHA-256 hex digest.')
    return value


def _validate_ack_record(record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ValueError('Quotation-check acknowledgment record must be a JSON object.')
    event = record.get('event')
    if event not in ('acknowledge', 'revoke'):
        raise ValueError('Invalid quotation-check acknowledgment event type.')
    ack_id = validate_identifier(record.get('acknowledgment_id'), 'acknowledgment')
    project_id = validate_identifier(record.get('project_id'), 'project')
    if event == 'acknowledge':
        _validate_sha256_hex(record.get('quote_sha256'), 'Quote SHA-256')
        _validate_sha256_hex(record.get('locator_sha256'), 'Locator SHA-256')
        status = record.get('issue_status')
        if not isinstance(status, str) or status not in DISCREPANCY_STATUSES:
            raise ValueError('Unsupported discrepancy status in acknowledgment record.')
        _validate_reason(record.get('reason'))
    elif event == 'revoke':
        validate_identifier(record.get('target_acknowledgment_id'), 'target acknowledgment')
    _ = ack_id, project_id
    return record


def _load_acknowledgment_events_locked(lib: Any) -> list[dict[str, Any]]:
    path = acknowledgments_path(lib)
    if not assert_ordinary_path(path, 'Quotation-check acknowledgments store', expect_dir=False):
        return []
    flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PolicyConfigurationError('Quotation-check acknowledgments store must not be a symlink.') from None
        raise PolicyConfigurationError(
            f'Quotation-check acknowledgments store could not be opened safely: {_safe_os_error(exc)}'
        ) from None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise PolicyConfigurationError('Quotation-check acknowledgments store must be an ordinary file.')
        if fst.st_size > MAX_ACK_STORE_BYTES:
            raise PolicyConfigurationError('Quotation-check acknowledgments store exceeds maximum size.')
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_ACK_STORE_BYTES:
                raise PolicyConfigurationError('Quotation-check acknowledgments store exceeds maximum size.')
            chunks.append(chunk)
        raw_bytes = b''.join(chunks)
    finally:
        os.close(fd)

    if not raw_bytes:
        return []
    # Split strictly on physical newline (never str.splitlines() which splits on U+2028/U+2029)
    raw_lines = raw_bytes.split(b'\n')
    events: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(raw_lines):
        if raw_line.endswith(b'\r'):
            raw_line = raw_line[:-1]
        if not raw_line:
            continue
        is_last = idx == len(raw_lines) - 1
        try:
            text_line = raw_line.decode('utf-8')
        except UnicodeDecodeError as exc:
            if is_last and not raw_bytes.endswith(b'\n'):
                continue
            raise PolicyConfigurationError('Quotation-check acknowledgments store contains invalid UTF-8.') from exc
        try:
            obj = json.loads(text_line, parse_constant=reject_json_constant)
        except PolicyConfigurationError:
            raise
        except (ValueError, RecursionError) as exc:
            if is_last and not raw_bytes.endswith(b'\n'):
                continue
            raise PolicyConfigurationError('Quotation-check acknowledgments store contains corrupt JSON.') from exc
        validate_json_depth(obj, 'Quotation-check acknowledgment entry', max_depth=MAX_JSON_DEPTH)
        events.append(_validate_ack_record(obj))
    return events


def _append_acknowledgment_event_locked(lib: Any, event: dict[str, Any]) -> None:
    path = acknowledgments_path(lib)
    path.parent.mkdir(parents=True, exist_ok=True)
    assert_ordinary_path(path.parent, 'Private library state directory', expect_dir=True)
    existed = assert_ordinary_path(path, 'Quotation-check acknowledgments store', expect_dir=False)
    line_bytes = (json.dumps(event, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
    current_size = 0

    # Repair any torn trailing line before appending
    if existed:
        flags_rw = os.O_RDWR | _NOFOLLOW | _NONBLOCK
        try:
            fd = os.open(path, flags_rw)
        except OSError as exc:
            raise PolicyConfigurationError(
                f'Quotation-check acknowledgments store could not be opened: {_safe_os_error(exc)}'
            ) from None
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise PolicyConfigurationError('Quotation-check acknowledgments store must be an ordinary file.')
            if fst.st_size == 0:
                _fsync_dir(path.parent)
                current_size = 0
            else:
                if fst.st_size > MAX_ACK_STORE_BYTES:
                    raise PolicyConfigurationError('Quotation-check acknowledgments store exceeds maximum size.')
                chunks: list[bytes] = []
                total = 0
                while True:
                    c = os.read(fd, 65536)
                    if not c:
                        break
                    total += len(c)
                    if total > MAX_ACK_STORE_BYTES:
                        raise PolicyConfigurationError('Quotation-check acknowledgments store exceeds maximum size.')
                    chunks.append(c)
                existing_bytes = b''.join(chunks)
                current_size = len(existing_bytes)
                if existing_bytes and not existing_bytes.endswith(b'\n'):
                    last_nl = existing_bytes.rfind(b'\n')
                    tail = existing_bytes[last_nl + 1:]
                    valid_tail = False
                    try:
                        parsed = json.loads(tail.decode('utf-8'), parse_constant=reject_json_constant)
                        validate_json_depth(parsed, 'Trailing acknowledgment entry', max_depth=MAX_JSON_DEPTH)
                        _validate_ack_record(parsed)
                        valid_tail = True
                    except (UnicodeDecodeError, ValueError, PolicyConfigurationError, RecursionError):
                        valid_tail = False
                    if valid_tail:
                        if current_size + 1 > MAX_ACK_STORE_BYTES:
                            raise PolicyConfigurationError('Quotation-check acknowledgments store would exceed maximum size.')
                        os.lseek(fd, 0, os.SEEK_END)
                        os.write(fd, b'\n')
                        current_size += 1
                    else:
                        new_len = last_nl + 1 if last_nl >= 0 else 0
                        os.ftruncate(fd, new_len)
                        current_size = new_len
                    os.fsync(fd)
        finally:
            os.close(fd)

    if current_size + len(line_bytes) > MAX_ACK_STORE_BYTES:
        raise PolicyConfigurationError('Quotation-check acknowledgments store would exceed maximum size.')
    flags_w = os.O_WRONLY | os.O_CREAT | os.O_APPEND | _NOFOLLOW | _NONBLOCK
    fd = os.open(path, flags_w, 0o600)
    try:
        if not existed:
            os.chmod(fd, 0o600)
            _fsync_dir(path.parent)
        view = memoryview(line_bytes)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError('Short write to quotation-check acknowledgments store.')
            written += n
        os.fsync(fd)
    finally:
        os.close(fd)


def _materialize_acknowledgments(events: Sequence[dict[str, Any]], *, project_id: str | None = None) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []
    for ev in events:
        if project_id is not None and ev.get('project_id') != project_id:
            continue
        if ev['event'] == 'acknowledge':
            aid = ev['acknowledgment_id']
            rec = {
                'acknowledgment_id': aid,
                'project_id': ev['project_id'],
                'quote_sha256': ev['quote_sha256'],
                'locator_sha256': ev['locator_sha256'],
                'quote_excerpt': str(ev.get('quote_excerpt') or ''),
                'cited_locator': str(ev.get('cited_locator') or ''),
                'issue_status': ev['issue_status'],
                'reason': ev['reason'],
                'draft_label': str(ev.get('draft_label') or ''),
                'source_work_id': ev.get('source_work_id'),
                'source_passage_id': ev.get('source_passage_id'),
                'actor': ev.get('actor'),
                'producer': ev.get('producer', 'reading_room'),
                'created_at': ev.get('created_at', ''),
                'active': True,
                'revoked_at': None,
                'revoked_reason': '',
                'request_id': ev.get('request_id'),
                'request_fingerprint': ev.get('request_fingerprint'),
            }
            by_id[aid] = rec
            ordered_ids.append(aid)
        elif ev['event'] == 'revoke':
            tid = ev['target_acknowledgment_id']
            if tid in by_id:
                by_id[tid]['active'] = False
                by_id[tid]['revoked_at'] = ev.get('created_at', '')
                by_id[tid]['revoked_reason'] = str(ev.get('reason') or '')
    return [by_id[aid] for aid in reversed(ordered_ids)]


def list_quotation_acknowledgments(
    lib: Any,
    project_id: str,
    *,
    include_revoked: bool = False,
) -> list[dict[str, Any]]:
    cleaned_project_id = _clean_id(project_id, 'project')
    store = load_store(lib)
    _require_project(store, cleaned_project_id)
    events = _load_acknowledgment_events_locked(lib)
    items = _materialize_acknowledgments(events, project_id=cleaned_project_id)
    if not include_revoked:
        items = [item for item in items if item['active']]
    return items


def _ack_request_fingerprint(
    *,
    actor: Actor,
    project_id: str,
    quote_sha256: str,
    locator_sha256: str,
    issue_status: str,
    reason: str,
    draft_label: str,
    source_work_id: str | None,
    source_passage_id: str | None,
) -> str:
    payload = {
        'actor': actor.to_dict(),
        'project_id': project_id,
        'quote_sha256': quote_sha256,
        'locator_sha256': locator_sha256,
        'issue_status': issue_status,
        'reason': reason,
        'draft_label': draft_label,
        'source_work_id': source_work_id,
        'source_passage_id': source_passage_id,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _revoke_request_fingerprint(
    *,
    actor: Actor,
    project_id: str,
    acknowledgment_id: str,
    reason: str,
) -> str:
    payload = {
        'actor': actor.to_dict(),
        'project_id': project_id,
        'acknowledgment_id': acknowledgment_id,
        'reason': reason,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _should_recover_ack_work_record_locked(
    lib: Any,
    preflight_project: dict[str, Any] | None,
    project_id: str,
    event: dict[str, Any],
) -> bool:
    if preflight_project is None:
        return False
    if event.get('work_record_enabled_at_event') is not True:
        return False
    event_gen = event.get('work_record_generation', 0)
    if isinstance(event_gen, bool) or not isinstance(event_gen, int) or event_gen < 0:
        return False
    return project_work_record_generation_locked(lib, project_id) == event_gen


def acknowledge_quotation_discrepancy(
    lib: Any,
    project_id: str,
    *,
    quote_text: str | None = None,
    quote_sha256: str | None = None,
    cited_locator: str | dict[str, Any] | None = None,
    locator_sha256: str | None = None,
    issue_status: str,
    reason: str,
    draft_label: str = '',
    source_work_id: str | None = None,
    source_passage_id: str | None = None,
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    request_id: str | None = None,
) -> dict[str, Any]:
    """Durably record an author acknowledgment with a reason against a Project.

    Acknowledging a discrepancy closes it without verifying it. When the
    project's work record is enabled, also appends an ``author_work`` entry
    under the same writer lock.
    """
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    if resolved_actor.kind != 'user':
        raise ValueError(
            'Quotation-check acknowledgments record only the author’s editorial decision '
            'and require a user actor, never an agent.'
        )
    cleaned_project_id = _clean_id(project_id, 'project')
    cleaned_producer = validate_producer(producer)
    if not isinstance(issue_status, str) or issue_status not in DISCREPANCY_STATUSES:
        raise ValueError(
            'Only discrepancy statuses (not_in_library, embedded_quotation, locator_mismatch, wording_drift) can be acknowledged.'
        )
    cleaned_reason = _validate_reason(reason)
    cleaned_draft_label = validate_line(
        draft_label or '', 'Draft location', maximum=MAX_DRAFT_LABEL_CHARS, required=False
    )

    if quote_text is not None:
        cleaned_quote = validate_multiline(quote_text, 'Quoted text', maximum=MAX_QUOTE_CHARS, required=True)
        resolved_quote_sha = compute_quote_sha256(cleaned_quote)
        if quote_sha256 is not None and _validate_sha256_hex(quote_sha256, 'Quote SHA-256') != resolved_quote_sha:
            raise ValueError('Supplied quote_sha256 does not match quote_text.')
        quote_excerpt = _collapse_ws(cleaned_quote)[:300]
    elif quote_sha256 is not None:
        resolved_quote_sha = _validate_sha256_hex(quote_sha256, 'Quote SHA-256')
        quote_excerpt = ''
    else:
        raise ValueError('Provide quote_text or quote_sha256 to acknowledge a discrepancy.')

    if locator_sha256 is not None:
        resolved_locator_sha = _validate_sha256_hex(locator_sha256, 'Locator SHA-256')
        if cited_locator is not None and compute_locator_sha256(cited_locator) != resolved_locator_sha:
            raise ValueError('Supplied locator_sha256 does not match cited_locator.')
    else:
        resolved_locator_sha = compute_locator_sha256(cited_locator)
    locator_display = normalize_locator_key(cited_locator)[:300]

    cleaned_work_id = validate_identifier(source_work_id, 'work') if source_work_id else None
    cleaned_passage_id = validate_identifier(source_passage_id, 'passage') if source_passage_id else None
    cleaned_req_id = validate_identifier(request_id, 'request') if request_id else None

    fingerprint = (
        _ack_request_fingerprint(
            actor=resolved_actor,
            project_id=cleaned_project_id,
            quote_sha256=resolved_quote_sha,
            locator_sha256=resolved_locator_sha,
            issue_status=issue_status,
            reason=cleaned_reason,
            draft_label=cleaned_draft_label,
            source_work_id=cleaned_work_id,
            source_passage_id=cleaned_passage_id,
        )
        if cleaned_req_id is not None
        else None
    )

    with _work_records_writer(lib):
        store = load_store(lib)
        raw_project = _require_project(store, cleaned_project_id)
        if raw_project.get('archived'):
            raise ValueError('Restore this archived Project before recording quotation-check acknowledgments.')

        wr_store = work_record_store(lib)
        if raw_project.get('work_record_pending_delete'):
            _flush_pending_delete_locked(lib, store, raw_project, wr_store)
        elif raw_project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, raw_project, wr_store)
        _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_project_id)

        # Preflight project work record integrity BEFORE mutating acknowledgments store
        preflight_proj = _preflight_project_activity_locked(
            lib,
            cleaned_project_id,
            wr_store,
            require_enabled=False,
            flush_pending=False,
        )

        existing_events = _load_acknowledgment_events_locked(lib)
        if cleaned_req_id is not None:
            for ev in existing_events:
                if ev.get('event') == 'acknowledge' and ev.get('project_id') == cleaned_project_id and ev.get('request_id') == cleaned_req_id:
                    if ev.get('request_fingerprint') != fingerprint:
                        raise ValueError('That request_id was already used for a different quotation-check acknowledgment.')
                    existing_ack_id = ev['acknowledgment_id']
                    entry_id = stable('wre_qca', cleaned_project_id, existing_ack_id)
                    wr_entry = _find_committed_entry_locked(wr_store, cleaned_project_id, entry_id)
                    if wr_entry is None and _should_recover_ack_work_record_locked(lib, preflight_proj, cleaned_project_id, ev):
                        wr_entry = _record_ack_work_record_locked(
                            lib,
                            cleaned_project_id,
                            actor=resolved_actor,
                            producer=cleaned_producer,
                            ack_event=ev,
                            entry_id=entry_id,
                        )
                    materialized = _materialize_acknowledgments(existing_events, project_id=cleaned_project_id)
                    match = next((m for m in materialized if m['acknowledgment_id'] == existing_ack_id), None)
                    return {
                        'recorded': True,
                        'idempotent_replay': True,
                        'acknowledgment': match,
                        'work_record_entry': wr_entry,
                        'message': 'Quotation-check discrepancy acknowledgment already recorded (not verified).',
                    }

        ack_id = (
            stable('qca', cleaned_project_id, cleaned_req_id)
            if cleaned_req_id is not None
            else uid('qca')
        )
        timestamp = now()
        wr_enabled_at_event = preflight_proj is not None
        wr_generation = project_work_record_generation_locked(lib, cleaned_project_id)
        event: dict[str, Any] = {
            'event': 'acknowledge',
            'acknowledgment_id': ack_id,
            'project_id': cleaned_project_id,
            'quote_sha256': resolved_quote_sha,
            'locator_sha256': resolved_locator_sha,
            'quote_excerpt': quote_excerpt,
            'cited_locator': locator_display,
            'issue_status': issue_status,
            'reason': cleaned_reason,
            'draft_label': cleaned_draft_label,
            'source_work_id': cleaned_work_id,
            'source_passage_id': cleaned_passage_id,
            'actor': resolved_actor.to_dict(),
            'producer': cleaned_producer,
            'created_at': timestamp,
            'request_id': cleaned_req_id,
            'request_fingerprint': fingerprint,
            'work_record_enabled_at_event': wr_enabled_at_event,
            'work_record_generation': wr_generation,
        }
        _append_acknowledgment_event_locked(lib, event)
        entry_id = stable('wre_qca', cleaned_project_id, ack_id)
        wr_entry = (
            _record_ack_work_record_locked(
                lib,
                cleaned_project_id,
                actor=resolved_actor,
                producer=cleaned_producer,
                ack_event=event,
                entry_id=entry_id,
            )
            if wr_enabled_at_event
            else None
        )
        materialized = _materialize_acknowledgments([*existing_events, event], project_id=cleaned_project_id)
        return {
            'recorded': True,
            'idempotent_replay': False,
            'acknowledgment': materialized[0],
            'work_record_entry': wr_entry,
            'message': 'Acknowledged quotation-check discrepancy with reason (closed without verifying).',
        }


def _record_ack_work_record_locked(
    lib: Any,
    project_id: str,
    *,
    actor: Actor,
    producer: str,
    ack_event: dict[str, Any],
    entry_id: str,
) -> dict[str, Any] | None:
    status_label = STATUS_LABELS.get(ack_event['issue_status'], ack_event['issue_status'])
    summary = f'Acknowledged quotation-check discrepancy ({status_label})'
    if ack_event.get('draft_label'):
        summary += f' at {ack_event["draft_label"]}'
    summary += ' without verifying.'
    details: dict[str, Any] = {
        'acknowledgment_id': ack_event['acknowledgment_id'],
        'issue_status': ack_event['issue_status'],
        'reason': ack_event['reason'],
        'quote_sha256': ack_event['quote_sha256'],
        'locator_sha256': ack_event['locator_sha256'],
    }
    if ack_event.get('quote_excerpt'):
        details['quote_excerpt'] = ack_event['quote_excerpt']
    if ack_event.get('cited_locator'):
        details['cited_locator'] = ack_event['cited_locator']
    if ack_event.get('draft_label'):
        details['draft_label'] = ack_event['draft_label']
    if ack_event.get('source_work_id'):
        details['source_work_id'] = ack_event['source_work_id']
    if ack_event.get('source_passage_id'):
        details['source_passage_id'] = ack_event['source_passage_id']
    return record_project_activity(
        lib,
        project_id,
        actor=actor,
        entry_type='quotation_check_acknowledged',
        summary=summary,
        details=details,
        producer=producer,
        category='author_work',
        attestation='system_recorded',
        entry_id=entry_id,
        _writer_held=True,
        _idempotent=True,
        _flush_pending=False,
    )


def _record_revoke_work_record_locked(
    lib: Any,
    project_id: str,
    *,
    actor: Actor,
    producer: str,
    revoke_event: dict[str, Any],
    entry_id: str,
) -> dict[str, Any] | None:
    target_ack_id = revoke_event['target_acknowledgment_id']
    reason = str(revoke_event.get('reason') or '')
    return record_project_activity(
        lib,
        project_id,
        actor=actor,
        entry_type='quotation_check_acknowledgment_revoked',
        summary=f'Reopened quotation-check discrepancy ({target_ack_id}).',
        details={
            'acknowledgment_id': target_ack_id,
            **({'reason': reason} if reason else {}),
        },
        producer=producer,
        category='author_work',
        attestation='system_recorded',
        entry_id=entry_id,
        _writer_held=True,
        _idempotent=True,
        _flush_pending=False,
    )


def revoke_quotation_acknowledgment(
    lib: Any,
    project_id: str,
    acknowledgment_id: str,
    *,
    reason: str = '',
    actor: Actor | dict[str, Any] | None = None,
    producer: str = 'reading_room',
    request_id: str | None = None,
) -> dict[str, Any]:
    """Reopen an acknowledged quotation-check discrepancy via an append-only revocation event."""
    resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
    if resolved_actor.kind != 'user':
        raise ValueError('Only the author may reopen an acknowledged quotation-check discrepancy.')
    cleaned_project_id = _clean_id(project_id, 'project')
    cleaned_ack_id = validate_identifier(acknowledgment_id, 'acknowledgment')
    cleaned_producer = validate_producer(producer)
    cleaned_reason = validate_multiline(reason or '', 'Revocation reason', maximum=MAX_REASON_CHARS, required=False)
    cleaned_req_id = validate_identifier(request_id, 'request') if request_id else None
    revoke_fingerprint = (
        _revoke_request_fingerprint(
            actor=resolved_actor,
            project_id=cleaned_project_id,
            acknowledgment_id=cleaned_ack_id,
            reason=cleaned_reason,
        )
        if cleaned_req_id is not None
        else None
    )

    with _work_records_writer(lib):
        store = load_store(lib)
        raw_project = _require_project(store, cleaned_project_id)
        if raw_project.get('archived'):
            raise ValueError('Restore this archived Project before modifying quotation-check acknowledgments.')

        wr_store = work_record_store(lib)
        if raw_project.get('work_record_pending_delete'):
            _flush_pending_delete_locked(lib, store, raw_project, wr_store)
        elif raw_project.get('work_record_pending_event'):
            _flush_pending_governance_locked(lib, store, raw_project, wr_store)
        _flush_pending_activities_locked(lib, wr_store, project_id=cleaned_project_id)
        preflight_proj = _preflight_project_activity_locked(
            lib,
            cleaned_project_id,
            wr_store,
            require_enabled=False,
            flush_pending=False,
        )

        existing_events = _load_acknowledgment_events_locked(lib)
        items = _materialize_acknowledgments(existing_events, project_id=cleaned_project_id)
        target = next((item for item in items if item['acknowledgment_id'] == cleaned_ack_id), None)

        if cleaned_req_id is not None:
            for ev in existing_events:
                if ev.get('event') == 'revoke' and ev.get('project_id') == cleaned_project_id and ev.get('request_id') == cleaned_req_id:
                    if ev.get('request_fingerprint') != revoke_fingerprint:
                        raise ValueError('That request_id was already used for a different quotation-check revocation.')
                    existing_rev_id = ev['acknowledgment_id']
                    rev_entry_id = stable('wre_qcr', cleaned_project_id, existing_rev_id)
                    wr_entry = _find_committed_entry_locked(wr_store, cleaned_project_id, rev_entry_id)
                    if wr_entry is None and _should_recover_ack_work_record_locked(lib, preflight_proj, cleaned_project_id, ev):
                        wr_entry = _record_revoke_work_record_locked(
                            lib,
                            cleaned_project_id,
                            actor=resolved_actor,
                            producer=cleaned_producer,
                            revoke_event=ev,
                            entry_id=rev_entry_id,
                        )
                    return {
                        'revoked': True,
                        'already_revoked': True,
                        'idempotent_replay': True,
                        'acknowledgment': target,
                        'work_record_entry': wr_entry,
                        'message': 'Quotation-check acknowledgment was already reopened.',
                    }

        if target is None:
            raise ValueError('Unknown quotation-check acknowledgment for this Project.')
        if not target['active']:
            prior_rev = next(
                (
                    ev
                    for ev in reversed(existing_events)
                    if ev.get('event') == 'revoke'
                    and ev.get('project_id') == cleaned_project_id
                    and ev.get('target_acknowledgment_id') == cleaned_ack_id
                ),
                None,
            )
            wr_entry = None
            if prior_rev is not None:
                rev_entry_id = stable('wre_qcr', cleaned_project_id, prior_rev['acknowledgment_id'])
                wr_entry = _find_committed_entry_locked(wr_store, cleaned_project_id, rev_entry_id)
                if wr_entry is None and _should_recover_ack_work_record_locked(lib, preflight_proj, cleaned_project_id, prior_rev):
                    wr_entry = _record_revoke_work_record_locked(
                        lib,
                        cleaned_project_id,
                        actor=resolved_actor,
                        producer=cleaned_producer,
                        revoke_event=prior_rev,
                        entry_id=rev_entry_id,
                    )
            return {
                'revoked': True,
                'already_revoked': True,
                'acknowledgment': target,
                'work_record_entry': wr_entry,
                'message': 'Quotation-check acknowledgment was already reopened.',
            }

        revoke_id = (
            stable('qcr', cleaned_project_id, cleaned_req_id)
            if cleaned_req_id is not None
            else uid('qcr')
        )
        wr_enabled_at_event = preflight_proj is not None
        wr_generation = project_work_record_generation_locked(lib, cleaned_project_id)
        event: dict[str, Any] = {
            'event': 'revoke',
            'acknowledgment_id': revoke_id,
            'target_acknowledgment_id': cleaned_ack_id,
            'project_id': cleaned_project_id,
            'reason': cleaned_reason,
            'actor': resolved_actor.to_dict(),
            'producer': cleaned_producer,
            'created_at': now(),
            'request_id': cleaned_req_id,
            'request_fingerprint': revoke_fingerprint,
            'work_record_enabled_at_event': wr_enabled_at_event,
            'work_record_generation': wr_generation,
        }
        _append_acknowledgment_event_locked(lib, event)
        rev_entry_id = stable('wre_qcr', cleaned_project_id, revoke_id)
        wr_entry = (
            _record_revoke_work_record_locked(
                lib,
                cleaned_project_id,
                actor=resolved_actor,
                producer=cleaned_producer,
                revoke_event=event,
                entry_id=rev_entry_id,
            )
            if wr_enabled_at_event
            else None
        )
        updated = _materialize_acknowledgments([*existing_events, event], project_id=cleaned_project_id)
        updated_item = next((item for item in updated if item['acknowledgment_id'] == cleaned_ack_id), target)
        return {
            'revoked': True,
            'already_revoked': False,
            'acknowledgment': updated_item,
            'work_record_entry': wr_entry,
            'message': 'Reopened quotation-check discrepancy for re-checking.',
        }


# ---------------------------------------------------------------------------
# Public report runner
# ---------------------------------------------------------------------------


def _attach_acknowledgment_state(
    item: dict[str, Any],
    acks: Sequence[dict[str, Any]],
) -> None:
    """Attach active or expired acknowledgment status to a report item.

    Acknowledgments automatically expire whenever the quoted text or cited
    locator changes, or when a new worse discrepancy status applies.
    """
    qsha = item['quote_sha256']
    lsha = item['locator_sha256']
    status = item['status']

    active_exact = next(
        (
            a
            for a in acks
            if a['active']
            and a['quote_sha256'] == qsha
            and a['locator_sha256'] == lsha
            and a['issue_status'] == status
        ),
        None,
    )
    if active_exact is not None and status in DISCREPANCY_STATUSES:
        item['acknowledged'] = True
        item['effective_status'] = 'acknowledged'
        item['acknowledgment'] = active_exact
        item['expired_acknowledgment'] = None
        return

    item['acknowledged'] = False
    item['effective_status'] = status
    item['acknowledgment'] = None

    # Detect whether an active prior acknowledgment expired due to changed quote text or locator
    expired_match: dict[str, Any] | None = None
    expired_reason = ''
    for a in acks:
        if not a['active']:
            continue
        same_q = a['quote_sha256'] == qsha
        same_l = a['locator_sha256'] == lsha
        if same_q and not same_l:
            expired_match = a
            expired_reason = 'cited_locator_changed'
            break
        if same_l and not same_q:
            # Check if same draft position or high wording similarity
            if (a.get('draft_label') and a['draft_label'] == item['draft_location']) or (
                a.get('quote_excerpt')
                and difflib.SequenceMatcher(
                    None,
                    a['quote_excerpt'].casefold(),
                    _collapse_ws(item['quote_text'])[:300].casefold(),
                    autojunk=False,
                ).ratio()
                >= 0.55
            ):
                expired_match = a
                expired_reason = 'quoted_text_changed'
                break
        if same_q and same_l and a['issue_status'] != status:
            expired_match = a
            expired_reason = 'discrepancy_status_changed'
            break

    if expired_match is not None:
        item['expired_acknowledgment'] = {
            **expired_match,
            'expired_reason': expired_reason,
        }
    else:
        item['expired_acknowledgment'] = None


def check_quotations(
    lib: Any,
    *,
    file_path: Path | None = None,
    raw_bytes: bytes | None = None,
    text: str | None = None,
    fmt: str | None = None,
    filename: str = '',
    project_id: str | None = None,
) -> dict[str, Any]:
    """Run a quotation check on a .docx, Markdown, or plain-text draft against the library."""
    cleaned_project_id: str | None = None
    active_acks: list[dict[str, Any]] = []
    if project_id is not None and str(project_id).strip():
        cleaned_project_id = _clean_id(project_id, 'project')
        store = load_store(lib)
        _require_project(store, cleaned_project_id)
        active_acks = list_quotation_acknowledgments(lib, cleaned_project_id, include_revoked=False)

    draft_items, total_found = _parse_draft_with_counts(
        file_path=file_path,
        raw_bytes=raw_bytes,
        text=text,
        fmt=fmt,
        filename=filename or (file_path.name if file_path is not None else ''),
    )

    catalog = lib._catalog()
    works, edits = lib._effective(catalog)

    checked_items: list[dict[str, Any]] = []
    if draft_items:
        sections_cache: dict[str, dict[str, Any]] = {}
        blocks_cache: dict[str, list[dict[str, Any]]] = {}
        with lib._db() as db:
            db_works = {r['id']: json.loads(r['data']) for r in db.execute('SELECT id, data FROM works')}
            for dq in draft_items:
                match_info = _search_and_match_quotation(
                    lib,
                    dq,
                    works=works,
                    catalog=catalog,
                    edits=edits,
                    db=db,
                    db_works=db_works,
                    sections_cache=sections_cache,
                    blocks_cache=blocks_cache,
                )
                status = match_info['status']
                item_id = stable(
                    'qc',
                    str(dq.index),
                    dq.quote_sha256[:16],
                    dq.locator_sha256[:16],
                )
                cited_locator_display = normalize_locator_key(dq.cited_locator)
                entry: dict[str, Any] = {
                    'item_id': item_id,
                    'index': dq.index,
                    'draft_location': dq.draft_location,
                    'draft_area': dq.area,
                    'paragraph_index': dq.paragraph_index,
                    'note_type': dq.note_type,
                    'note_id': dq.note_id,
                    'quote_text': dq.quote_text,
                    'citation_text': dq.citation_text,
                    'cited_author': dq.cited_author,
                    'cited_title': dq.cited_title,
                    'cited_locator': dq.cited_locator,
                    'cited_locator_display': cited_locator_display,
                    'zotero_detected': dq.zotero_detected,
                    'status': status,
                    'status_label': STATUS_LABELS[status],
                    'severity_rank': SEVERITY_RANK[status],
                    'issues': match_info['issues'],
                    'wording_check': match_info['wording_check'],
                    'locator_check': match_info['locator_check'],
                    'quoted_in': match_info['quoted_in'],
                    'source_match': match_info['source_match'],
                    'quote_sha256': dq.quote_sha256,
                    'locator_sha256': dq.locator_sha256,
                    'acknowledged': False,
                    'effective_status': status,
                    'acknowledgment': None,
                    'expired_acknowledgment': None,
                }
                if cleaned_project_id is not None:
                    _attach_acknowledgment_state(entry, active_acks)
                checked_items.append(entry)

    # Sort worst-first by severity_rank, preserving draft order within each severity
    checked_items.sort(key=lambda it: (int(it['severity_rank']), int(it['index'])))

    by_status = {status: 0 for status in SEVERITY_ORDER}
    acknowledged_count = 0
    open_discrepancies_count = 0
    expired_acknowledgment_count = 0
    for it in checked_items:
        by_status[it['status']] = by_status.get(it['status'], 0) + 1
        if it['acknowledged']:
            acknowledged_count += 1
        elif it['status'] in DISCREPANCY_STATUSES:
            open_discrepancies_count += 1
        if it.get('expired_acknowledgment') is not None:
            expired_acknowledgment_count += 1

    truncated = total_found > MAX_DRAFT_ITEMS
    return {
        'project_id': cleaned_project_id,
        'draft_name': filename or (file_path.name if file_path is not None else 'Draft text'),
        'total_quotations': len(checked_items),
        'total_quotations_found': total_found,
        'truncated': truncated,
        'max_draft_items': MAX_DRAFT_ITEMS,
        'severity_order': list(SEVERITY_ORDER),
        'by_status': by_status,
        'acknowledged_count': acknowledged_count,
        'open_discrepancies_count': open_discrepancies_count,
        'expired_acknowledgment_count': expired_acknowledgment_count,
        'items': checked_items,
    }
