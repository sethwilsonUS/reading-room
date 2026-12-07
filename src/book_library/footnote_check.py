"""Deterministic, local, zero-AI footnote/endnote bibliographic-fact check engine.

Compares each footnote or endnote citing a library source on **author**
(respecting contributor roles — never conflating anthology editors or
translators with authors), **title** (and contribution title when citing an
essay/chapter), **year**, and **edition** (keeping book format strictly
separate from edition) against the library's recorded metadata for the copy
actually quoted or cited.

Every finding distinguishes verified metadata (confirmed curation with source
evidence) from recorded-but-unverified metadata (catalog hints or provisional
curation). Sources outside the library are reported as
``Not checked: not in your library``, never as passing. Uncertain matches are
reported as uncertain, never as errors.

All draft parsing, receipt lookup, and library matching run strictly locally
with zero external network calls and zero AI.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import difflib
import hashlib
import json
from pathlib import Path
import re
from typing import Any
import unicodedata

from . import block_records, citations, quotation_check, unit_citations
from .ai_policy import (
    MAX_JSON_DEPTH,
    PolicyConfigurationError,
    read_strict_text,
    reject_json_constant,
    validate_json_depth,
)
from .local_server import local_base_url
from .passage_curation import passage_credit
from .passage_segments import segment_conflict, segments_for_passage
from .pre_submission_check import list_pre_submission_acknowledgments
from .projects import _clean_id, _require_project, load_store
from .storage import stable
from .work_records import work_record_store

MAX_FOOTNOTE_ITEMS = 500
MAX_CANDIDATES_SHOWN = 5

FOOTNOTE_SEVERITY_ORDER: tuple[str, ...] = (
    'mismatch',
    'uncertain_match',
    'not_in_library',
    'matched_unverified',
    'matched_verified',
)
FOOTNOTE_SEVERITY_RANK: dict[str, int] = {
    status: idx for idx, status in enumerate(FOOTNOTE_SEVERITY_ORDER)
}

FOOTNOTE_STATUS_LABELS: dict[str, str] = {
    'mismatch': 'Bibliographic mismatch',
    'uncertain_match': 'Uncertain match',
    'not_in_library': 'Not checked: not in your library',
    'matched_unverified': 'Matches recorded metadata (unverified)',
    'matched_verified': 'Matches verified metadata',
}

FOOTNOTE_STATUS_TO_FINDING_KIND: dict[str, str] = {
    'mismatch': 'footnote_fact_mismatch',
    'uncertain_match': 'footnote_match_uncertain',
    'not_in_library': 'footnote_not_in_library',
}
FOOTNOTE_ACK_STATUSES: frozenset[str] = frozenset(FOOTNOTE_STATUS_TO_FINDING_KIND.keys())
FOOTNOTE_FINDING_KINDS: frozenset[str] = frozenset(FOOTNOTE_STATUS_TO_FINDING_KIND.values())

MATCH_METHOD_LABELS: dict[str, str] = {
    'quotation_receipt': 'Matched via quotation receipt',
    'quotation_check': 'Matched via quotation check',
    'bibliographic': 'Matched via bibliographic details',
    'ibid': 'Matched via Ibid. reference to preceding note',
    'uncertain': 'Uncertain match (not reported as an error)',
    'not_in_library': 'Not checked: not in your library',
}

NOT_IN_LIBRARY_MESSAGE = 'Not checked: not in your library'

_RECEIPT_TOKEN_RE = re.compile(r'\b((?:receipt|selection)_[a-f0-9]{24})\b')
_RECEIPT_STRIP_RE = re.compile(
    r'(?:<!--\s*(?:receipt|selection)_[a-f0-9]{24}\s*-->'
    r'|\[\s*(?:receipt|selection)_[a-f0-9]{24}\s*\]'
    r'|\(\s*(?:receipt|selection)_[a-f0-9]{24}\s*\)'
    r'|\b(?:receipt|selection)_[a-f0-9]{24}\b)',
    re.I,
)

_LEADING_SIGNAL_RE = re.compile(
    r'^(?:for\s+(?:further\s+)?(?:discussion|details|background|examples?),?\s+see\s+(?:also\s+)?'
    r'|see,?\s+e\.?g\.?,?\s+'
    r'|see\s+also\s+'
    r'|see\s+'
    r'|cf\.?\s+'
    r'|compare\s+'
    r'|e\.?g\.?,?\s+)',
    re.I,
)

_IBID_RE = re.compile(r'^(?:ibid|id)\.?(?:\s*[,:;]|\s+\d|\s*$)', re.I)

_YEAR_RE = re.compile(r'\b(1[4-9]\d{2}|20\d{2})\b')
_PUB_PAREN_RE = re.compile(r'\(([^()]{2,220})\)')
_QUOTED_IN_RE = re.compile(r'\b(?:quoted|qtd\.?|cited)\s+in\b', re.I)

# Format terms (Book format per GLOSSARY.md — NEVER edition errors!)
# Bare words that routinely appear in book titles ("digital", "online", "electronic",
# "print", "accessible", "cloth", "logos") require an explicit format noun ("edition",
# "ed.", "copy", "export", "version", "format") so titles like *Digital Humanities* are
# never stripped or misclassified as formats.
_FORMAT_PHRASES_RE = re.compile(
    r'\b(?:'
    r'bookshare\s+word\s+(?:edition|ed\.?|export|copy)'
    r'|microsoft\s+word\s+(?:document|edition|ed\.?|copy)'
    r'|trade\s+paperback(?:\s+(?:edition|ed\.?))?'
    r'|mass\s+market\s+paperback(?:\s+(?:edition|ed\.?))?'
    r'|kindle(?:\s+(?:edition|ed\.?|e-?book))?'
    r'|e-?book(?:\s+(?:edition|ed\.?))?'
    r'|electronic\s+(?:edition|ed\.?|copy|version|format)'
    r'|digital\s+(?:edition|ed\.?|copy|version|format)'
    r'|online\s+(?:edition|ed\.?|copy|version|format)'
    r'|logos\s+bible\s+software(?:\s+(?:edition|ed\.?))?'
    r'|logos\s+(?:edition|ed\.?)'
    r'|apple\s+books(?:\s+(?:edition|ed\.?))?'
    r'|accessible\s+(?:export|edition|ed\.?|copy|version|format)'
    r'|hardback(?:\s+(?:edition|ed\.?))?'
    r'|hardcover(?:\s+(?:edition|ed\.?))?'
    r'|clothbound(?:\s+(?:edition|ed\.?))?'
    r'|cloth\s+(?:edition|ed\.?|copy)'
    r'|paperback(?:\s+(?:edition|ed\.?))?'
    r'|softcover(?:\s+(?:edition|ed\.?))?'
    r'|print\s+(?:edition|ed\.?|copy|version)'
    r'|epub(?:\s+(?:edition|ed\.?|copy|export))?'
    r'|e-pub(?:\s+(?:edition|ed\.?|copy|export))?'
    r'|pdf(?:\s+(?:edition|ed\.?|copy|export|scan))?'
    r'|docx(?:\s+(?:edition|ed\.?|copy|export))?'
    r'|bookshare(?:\s+(?:export|copy|edition|ed\.?))?'
    r'|daisy(?:\s+(?:export|copy|edition|ed\.?))?'
    r'|audiobook(?:\s+(?:edition|ed\.?))?'
    r'|nook(?:\s+(?:edition|ed\.?))?'
    r'|kobo(?:\s+(?:edition|ed\.?))?'
    r'|pbk\.?'
    r'|hbk\.?'
    r')\b',
    re.I,
)

# Substantive edition phrases (never matches "ed. Name" or "Name, ed.")
_EDITION_ORDINAL_WORDS = (
    'first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|'
    'eleventh|twelfth|thirteenth|fourteenth|fifteenth|sixteenth|seventeenth|'
    'eighteenth|nineteenth|twentieth'
)
_EDITION_QUALIFIERS = (
    'rev(?:ised)?|exp(?:anded)?|updated|enlarged|anniversary|critical|'
    'abridged|unabridged|annotated|new|centenary|commemorative'
)
_SUBSTANTIVE_EDITION_RE = re.compile(
    rf'\b(?:'
    rf'(?:(?:\d{{1,2}}(?:st|nd|rd|th|d)|{_EDITION_ORDINAL_WORDS})'
    rf'(?:\s+(?:and\s+)?(?:{_EDITION_QUALIFIERS})\.?)*'
    rf'\s+(?:ed(?:n)?\.?|edition))'
    rf'|(?:(?:{_EDITION_QUALIFIERS})\.?'
    rf'(?:\s+(?:and\s+)?(?:{_EDITION_QUALIFIERS})\.?)*'
    rf'\s+(?:ed(?:n)?\.?|edition))'
    rf')\b',
    re.I,
)

_EDITION_WORD_MAP: dict[str, str] = {
    'first': '1st',
    'second': '2nd',
    'third': '3rd',
    'fourth': '4th',
    'fifth': '5th',
    'sixth': '6th',
    'seventh': '7th',
    'eighth': '8th',
    'ninth': '9th',
    'tenth': '10th',
    'eleventh': '11th',
    'twelfth': '12th',
    'thirteenth': '13th',
    'fourteenth': '14th',
    'fifteenth': '15th',
    'sixteenth': '16th',
    'seventeenth': '17th',
    'eighteenth': '18th',
    'nineteenth': '19th',
    'twentieth': '20th',
    'revised': 'rev',
    'rev': 'rev',
    'expanded': 'exp',
    'exp': 'exp',
    'updated': 'updated',
    'enlarged': 'enlarged',
    'abridged': 'abridged',
    'unabridged': 'unabridged',
    'critical': 'critical',
    'annotated': 'annotated',
    'anniversary': 'anniversary',
    'new': 'new',
    'centenary': 'centenary',
    'commemorative': 'commemorative',
}

_FORMAT_CANON_WORDS: frozenset[str] = frozenset({
    'hardback', 'hardcover', 'cloth', 'clothbound', 'hb', 'hbk', 'hc',
    'paperback', 'trade', 'mass', 'market', 'softcover', 'pb', 'pbk',
    'epub', 'pdf', 'docx', 'word', 'microsoft', 'document', 'bookshare',
    'kindle', 'ebook', 'electronic', 'digital', 'online', 'logos', 'bible',
    'software', 'apple', 'books', 'nook', 'kobo', 'print', 'accessible',
    'export', 'copy', 'scan', 'daisy', 'audiobook', 'edition', 'ed', 'edn',
})

_TITLE_STOPWORDS: frozenset[str] = frozenset({
    'a', 'an', 'and', 'as', 'at', 'by', 'for', 'from', 'in', 'into', 'of',
    'on', 'or', 'the', 'to', 'with',
})

_NON_TITLE_ITALICS: frozenset[str] = frozenset({
    'ibid', 'ibid.', 'id', 'id.', 'et al', 'et al.', 'sic', 'in', 'see',
    'see also', 'cf', 'cf.', 'ed', 'ed.', 'eds', 'eds.', 'trans', 'trans.',
    'passim', 'supra', 'infra', 'op. cit.', 'loc. cit.',
})

_ROLE_TAG_ED_AFTER_NAME_RE = re.compile(r',\s*(eds?\.?|editors?)$', re.I)
_ROLE_TAG_TRANS_AFTER_NAME_RE = re.compile(r',\s*(trans\.?|translators?)$', re.I)


def _fold(value: str) -> str:
    """NFKD diacritic-folded, lowercase, smart-punctuation-normalized text."""
    smart = quotation_check._collapse_ws(value)
    return ''.join(
        ch for ch in unicodedata.normalize('NFKD', smart).casefold()
        if not unicodedata.combining(ch)
    )


def _keep_alnum_spaces(text: str) -> str:
    """Keep Unicode alphanumeric characters and whitespace; replace punctuation with spaces."""
    return ''.join(ch if (ch.isalnum() or ch.isspace()) else ' ' for ch in text)


def _keep_alnum(text: str) -> str:
    """Keep Unicode alphanumeric characters only."""
    return ''.join(ch for ch in text if ch.isalnum())


def _starts_with_nonlower_letter(text: str) -> bool:
    """Return True if the first alphabetic character in ``text`` is uppercase or non-cased (e.g. Hebrew/CJK)."""
    for ch in text:
        if ch.isalpha():
            return not ch.islower()
    return False


def _norm_title(value: str) -> str:
    folded = _keep_alnum_spaces(_fold(value))
    return re.sub(r'\s+', ' ', folded).strip()


def _strip_leading_article(norm_title: str) -> str:
    return re.sub(r'^(?:the|a|an)\s+', '', norm_title).strip()


def _title_content_words(value: str) -> list[str]:
    words = _norm_title(value).split()
    content = [w for w in words if w not in _TITLE_STOPWORDS]
    return content or words


def _ordinal_token(num: int) -> str:
    """Convert positive integer ``num`` to canonical English ordinal ('1st', '2nd', '3rd', '4th', ...)."""
    if 10 <= (num % 100) <= 20:
        suffix = 'th'
    else:
        suffix = {1: 'st', 2: 'nd', 3: 'rd'}.get(num % 10, 'th')
    return f'{num}{suffix}'


def _extract_format_terms(text: str) -> list[str]:
    found: list[str] = []
    for m in _FORMAT_PHRASES_RE.finditer(text):
        cleaned = re.sub(r'\s+', ' ', m.group(0)).strip()
        if cleaned and cleaned.casefold() not in {f.casefold() for f in found}:
            found.append(cleaned)
    return found


def _extract_substantive_edition(text: str) -> tuple[str, str]:
    """Extract `(raw_edition, normalized_edition)` ignoring pure book-format terms."""
    if not text or not text.strip():
        return '', ''
    # First remove pure format phrases so "Kindle edition" / "Bookshare Word edition" never match
    scrubbed = _FORMAT_PHRASES_RE.sub(' ', text)
    m = _SUBSTANTIVE_EDITION_RE.search(scrubbed)
    if not m:
        return '', ''
    raw = re.sub(r'\s+', ' ', m.group(0)).strip()
    norm = _normalize_edition_value(raw)
    if not norm:
        return '', ''
    return raw, norm


def _normalize_edition_value(value: str) -> str:
    """Normalize a substantive edition string (e.g. 'Second Revised Edition' -> '2nd rev', '2' -> '2nd').

    Returns '' for pure book-format labels ('EPUB edition', 'Kindle', 'Paperback').
    """
    if not value or not value.strip():
        return ''
    scrubbed = _FORMAT_PHRASES_RE.sub(' ', value)
    cleaned = re.sub(r'[.,;:()\[\]/\\\-]+', ' ', _fold(scrubbed))
    tokens: list[str] = []
    for tok in cleaned.split():
        if tok in ('edition', 'ed', 'edn', 'and', '&'):
            continue
        if tok in _FORMAT_CANON_WORDS:
            continue
        if tok.isdigit():
            num_val = int(tok)
            if num_val > 0:
                tokens.append(_ordinal_token(num_val))
            continue
        m_ord = re.fullmatch(r'(\d+)(?:st|nd|rd|th|d)', tok)
        if m_ord:
            num_val = int(m_ord.group(1))
            if num_val > 0:
                tokens.append(_ordinal_token(num_val))
            continue
        mapped = _EDITION_WORD_MAP.get(tok, tok)
        if mapped in ('edition', 'ed', 'edn'):
            continue
        tokens.append(mapped)
    return ' '.join(tokens)


def _is_first_edition_norm(norm_ed: str) -> bool:
    return norm_ed in ('1st', '1')


def _extract_year_digits(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ''
    m = _YEAR_RE.search(str(value))
    return m.group(1) if m else ''


def _split_top_level(text: str, sep: str) -> list[str]:
    """Split text on `sep` only outside parentheses and quotation marks."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote = False
    for ch in text:
        if ch in ('"', '“', '”'):
            in_quote = not in_quote
            buf.append(ch)
        elif not in_quote and ch == '(':
            depth += 1
            buf.append(ch)
        elif not in_quote and ch == ')':
            depth = max(0, depth - 1)
            buf.append(ch)
        elif not in_quote and depth == 0 and ch == sep:
            parts.append(''.join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = ''.join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_person_list(raw: str) -> list[str]:
    """Split a Chicago author/editor string like 'Jane Doe and John Roe' into individual names."""
    cleaned = quotation_check._collapse_ws(raw).strip(' ,.;:')
    if not cleaned:
        return []
    # Preserve 'et al.' marker as a flag-bearing suffix on the preceding name rather than a person
    cleaned = re.sub(r',?\s+et\s+al\.?$', '', cleaned, flags=re.I).strip(' ,.;:')
    if not cleaned:
        return []
    # Handle "Doe, Jane" (single inverted name) vs "Jane Doe, John Roe, and Sam Poe"
    if re.search(r'\s+(?:and|&)\s+', cleaned, re.I):
        chunks = re.split(r',?\s+(?:and|&)\s+', cleaned, flags=re.I)
        names: list[str] = []
        for chunk in chunks:
            sub = [p.strip(' ,.;:') for p in chunk.split(',') if p.strip(' ,.;:')]
            # If every comma piece has >= 2 words, they are separate "First Last" names
            if len(sub) > 1 and all(len(p.split()) >= 2 for p in sub):
                names.extend(sub)
            elif chunk.strip(' ,.;:'):
                names.append(chunk.strip(' ,.;:'))
        return names
    return [cleaned]


def _extract_csl_people(raw_list: Any) -> list[str]:
    names: list[str] = []
    if not isinstance(raw_list, list):
        return names
    for person in raw_list:
        if not isinstance(person, dict):
            continue
        literal = str(person.get('literal') or '').strip()
        if literal:
            names.append(literal)
            continue
        given = str(person.get('given') or '').strip()
        family = str(person.get('family') or '').strip()
        full = ' '.join(p for p in (given, family) if p).strip()
        if full:
            names.append(full)
    return names


def _extract_csl_year(item_data: dict[str, Any]) -> str:
    issued = item_data.get('issued')
    if isinstance(issued, dict):
        date_parts = issued.get('date-parts')
        if isinstance(date_parts, list) and date_parts and isinstance(date_parts[0], list) and date_parts[0]:
            y = _extract_year_digits(date_parts[0][0])
            if y:
                return y
        for key in ('raw', 'literal'):
            y = _extract_year_digits(issued.get(key))
            if y:
                return y
    return _extract_year_digits(item_data.get('year'))


def _parse_person_tokens(name: str) -> tuple[list[str], str]:
    """Return `(given_tokens, surname_token)` for conservative person comparison.

    Handles both 'Jane Doe' and 'Doe, Jane' without falsely matching 'John Doe'
    to 'Jane Doe'.
    """
    raw = quotation_check._collapse_ws(name).strip(' ,.;:')
    if not raw:
        return [], ''
    # Strip honorifics and suffixes
    raw = re.sub(r'^(?:Dr|Prof|Rev|Fr|Sr|St|Mr|Mrs|Ms)\.?\s+', '', raw, flags=re.I)
    raw = re.sub(r',?\s+(?:Jr|Sr|II|III|IV|PhD|ThD|SJ|OP)\.?$', '', raw, flags=re.I)
    folded = _fold(raw)
    if ',' in folded:
        left, right = [p.strip() for p in folded.split(',', 1)]
        surname_parts = [_keep_alnum(t) for t in left.split()]
        surname_parts = [t for t in surname_parts if t]
        given_parts = [_keep_alnum(t) for t in right.split()]
        given_parts = [t for t in given_parts if t]
        if surname_parts:
            return given_parts, surname_parts[-1]
    parts = [_keep_alnum(t) for t in folded.split()]
    parts = [t for t in parts if t]
    if not parts:
        return [], ''
    if len(parts) == 1:
        return [], parts[0]
    return parts[:-1], parts[-1]


def _given_tokens_compatible(a_given: list[str], b_given: list[str]) -> bool:
    """Return True if given names/initials do not contradict each other."""
    if not a_given or not b_given:
        return True
    # Compare first given name / initial
    g1, g2 = a_given[0], b_given[0]
    if g1 == g2:
        return True
    if len(g1) == 1 and g2.startswith(g1):
        return True
    if len(g2) == 1 and g1.startswith(g2):
        return True
    # Allow middle-name match if one used a middle name as first (e.g. "C. S. Lewis" vs "Clive Staples Lewis")
    if any(
        t1 == t2 or (len(t1) == 1 and t2.startswith(t1)) or (len(t2) == 1 and t1.startswith(t2))
        for t1 in a_given
        for t2 in b_given
    ):
        # Only if first tokens don't explicitly contradict as two distinct full names
        if len(g1) >= 2 and len(g2) >= 2 and g1 != g2:
            return False
        return True
    return False


def _person_matches_person(note_person: str, lib_person: dict[str, Any] | str) -> bool:
    """Conservatively check whether a person string in a note matches a library contributor."""
    if isinstance(lib_person, dict):
        lib_display = citations._display(lib_person)
        lib_short = citations._short_name(lib_person)
        lib_family = str(lib_person.get('family') or '').strip()
        lib_given = str(lib_person.get('given') or '').strip()
        lib_literal = str(lib_person.get('literal') or '').strip()
    else:
        lib_display = str(lib_person or '').strip()
        lib_short = ''
        lib_family = ''
        lib_given = ''
        lib_literal = lib_display

    if not note_person.strip() or not lib_display:
        return False
    n_fold = _fold(note_person)
    l_fold = _fold(lib_display)
    if n_fold == l_fold:
        return True
    if lib_short and n_fold == _fold(lib_short):
        return True

    n_given, n_surname = _parse_person_tokens(note_person)
    if not n_surname or (len(n_surname) < 2 and all(ord(c) < 128 for c in n_surname)):
        return False

    if lib_family:
        l_fam_parts = [_keep_alnum(t) for t in _fold(lib_family).split()]
        l_fam_parts = [t for t in l_fam_parts if t]
        l_given_parts = [_keep_alnum(t) for t in _fold(lib_given).split()]
        l_given_parts = [t for t in l_given_parts if t]
        if l_fam_parts and n_surname == l_fam_parts[-1]:
            return _given_tokens_compatible(n_given, l_given_parts)
        return False

    # Literal name (may be Western "Jane Doe" or East Asian "Liu Xinwu"):
    # Check both end token and first token (for family-first literal names)
    l_parts = [_keep_alnum(t) for t in _fold(lib_literal or lib_display).split()]
    l_parts = [t for t in l_parts if t]
    if not l_parts:
        return False
    if n_surname == l_parts[-1]:
        return _given_tokens_compatible(n_given, l_parts[:-1])
    if len(l_parts) >= 2 and n_surname == l_parts[0] and not n_given:
        return True
    # Multi-word literal full match in either order
    if set(n_given + [n_surname]) == set(l_parts) and len(l_parts) >= 2:
        return True
    return False


def _any_person_matches(note_names: Sequence[str], lib_people: Sequence[dict[str, Any]]) -> bool:
    """Return True if every note person matches some person in ``lib_people`` (used for role-confusion hints)."""
    if not note_names or not lib_people:
        return False
    return all(any(_person_matches_person(n, lp) for lp in lib_people) for n in note_names)


def _people_list_matches(
    note_names: Sequence[str],
    lib_people: Sequence[dict[str, Any]],
    *,
    has_et_al: bool = False,
    is_full_note: bool = False,
) -> bool:
    """Return True when the note's named people match the library's recorded role list.

    Full notes without ``et al.`` require the complete ordered list of coauthors/editors.
    Abbreviated matching (lead author only) is reserved for short notes and ``et al.`` forms.
    """
    if not note_names or not lib_people:
        return False
    if len(note_names) > len(lib_people):
        return False
    if has_et_al:
        if len(lib_people) < 2:
            return False
        return all(_person_matches_person(n, l) for n, l in zip(note_names, lib_people))
    if is_full_note:
        return len(note_names) == len(lib_people) and all(
            _person_matches_person(n, l) for n, l in zip(note_names, lib_people)
        )
    # Short note without "et al.": allow lead author alone OR full ordered list
    if len(note_names) == 1:
        return _person_matches_person(note_names[0], lib_people[0])
    return len(note_names) == len(lib_people) and all(
        _person_matches_person(n, l) for n, l in zip(note_names, lib_people)
    )


def _title_match_strength(
    cited_title: str,
    lib_title: str,
    *,
    short_title: str = '',
    is_short_note: bool = False,
) -> tuple[str, float]:
    """Classify title match strength as ``('exact' | 'shortened' | 'fuzzy' | 'weak' | 'none', similarity)``.

    ``'exact'`` and ``'shortened'`` represent verified/supported title forms suitable for passing
    title comparison. ``'fuzzy'`` is strictly for candidate discovery and MUST fail title verification.
    """
    ct = _norm_title(cited_title)
    lt = _norm_title(lib_title)
    if not ct or not lt:
        return 'none', 0.0

    ct_no_art = _strip_leading_article(ct)
    lt_no_art = _strip_leading_article(lt)

    # Check exact match against full title, main title before ':', or curated short_title
    variants = [lt, lt_no_art]
    if ':' in lib_title:
        main = _norm_title(lib_title.split(':', 1)[0])
        if main:
            variants.extend([main, _strip_leading_article(main)])
    if short_title:
        st = _norm_title(short_title)
        if st:
            variants.extend([st, _strip_leading_article(st)])

    for var in variants:
        if var and (ct == var or ct_no_art == var):
            return 'exact', 1.0

    # Check exact main-title match when cited title includes a subtitle while library records main title only
    if ':' in cited_title and ':' not in lib_title:
        c_main = _norm_title(cited_title.split(':', 1)[0])
        c_main_no_art = _strip_leading_article(c_main)
        for var in variants:
            if var and (c_main == var or c_main_no_art == var):
                return 'shortened', 0.95

    # Shortened Chicago title: all content words of cited title appear verbatim and in order in library title
    c_words = _title_content_words(cited_title)
    l_words = _title_content_words(lib_title)
    if c_words and l_words:
        it = iter(l_words)
        in_order = all(w in it for w in c_words)
        if in_order and len(c_words) >= 2:
            if is_short_note or len(c_words) / max(1, len(l_words)) >= 0.5:
                return 'shortened', 0.92
        if (
            in_order
            and len(c_words) == 1
            and (len(c_words[0]) >= 5 or any(ord(ch) > 127 for ch in c_words[0]))
            and is_short_note
        ):
            return 'shortened', 0.88

    # Word-level Jaccard + character similarity — candidate discovery ONLY (never a verified title match!)
    c_set = set(c_words)
    l_set = set(l_words)
    overlap = len(c_set & l_set)
    union = len(c_set | l_set)
    jaccard = overlap / union if union else 0.0
    seq_sim = difflib.SequenceMatcher(None, ct_no_art, lt_no_art, autojunk=False).ratio()
    if ':' in lib_title:
        main_no_art = _strip_leading_article(_norm_title(lib_title.split(':', 1)[0]))
        if main_no_art:
            seq_sim = max(
                seq_sim,
                difflib.SequenceMatcher(None, ct_no_art, main_no_art, autojunk=False).ratio(),
            )

    if jaccard >= 0.8 and overlap >= 2:
        return 'fuzzy', max(jaccard, seq_sim)
    if seq_sim >= 0.85 and overlap >= 1:
        return 'fuzzy', seq_sim
    if (overlap >= 2 and jaccard >= 0.45) or seq_sim >= 0.65:
        return 'weak', max(jaccard, seq_sim)
    return 'none', max(jaccard, seq_sim)


@dataclass
class _ParsedCitationClause:
    raw_text: str
    is_ibid: bool = False
    is_full_note: bool = False
    citation_kind: str = 'book'  # 'book' | 'contribution' | 'edited_book'
    authors: list[str] = field(default_factory=list)
    editors: list[str] = field(default_factory=list)
    translators: list[str] = field(default_factory=list)
    has_et_al: bool = False
    title: str = ''
    contribution_title: str = ''
    year: str = ''
    original_year: str = ''
    edition_raw: str = ''
    edition_norm: str = ''
    formats: list[str] = field(default_factory=list)
    zotero_detected: bool = False
    quoted_in: bool = False
    csl_conflicts: dict[str, tuple[str, str]] = field(default_factory=dict)
    csl_hint_year: str = ''
    csl_hint_edition_norm: str = ''


def _clean_title_fragment(raw: str) -> str:
    cleaned = quotation_check._collapse_ws(raw)
    cleaned = cleaned.strip(' ,.;:()“”"\'')
    return cleaned


def _strip_inline_quoted_phrases(cleaned: str, italic_spans: Sequence[str]) -> str:
    """Strip non-title inline quoted prose without discarding citations that follow a quoted phrase."""
    folded_italics = [_fold(sp) for sp in italic_spans if len(sp.strip()) >= 3]
    for _ in range(4):
        spans = quotation_check._find_quoted_spans(cleaned)
        non_title_span: tuple[int, int, str] | None = None
        for qs, qe, qtxt in spans:
            if not quotation_check._is_citation_title_span(cleaned, qs, qe, [], in_citation_context=True):
                non_title_span = (qs, qe, qtxt)
                break
        if non_title_span is None:
            break
        qs, qe, _qtxt = non_title_span
        before_raw = cleaned[:qs]
        before_q = before_raw.strip()
        after_q = cleaned[qe:].strip()
        before_fold = _fold(before_q)
        after_fold = _fold(after_q)
        before_has_cit = bool(
            before_q
            and (
                _PUB_PAREN_RE.search(before_q)
                or _YEAR_RE.search(before_q)
                or ',' in before_q
                or any(fi in before_fold for fi in folded_italics)
            )
        )
        after_has_cit = bool(
            after_q
            and (
                _PUB_PAREN_RE.search(after_q)
                or _YEAR_RE.search(after_q)
                or _QUOTED_IN_RE.search(after_q)
                or re.match(r'^[,;:]?\s*(?:see(?:\s+also)?|cf\.?|compare)\b', after_q, re.I)
                or any(fi in after_fold for fi in folded_italics)
            )
        )
        if after_has_cit and not before_has_cit:
            next_cleaned = after_q.lstrip(' ,;:')
            next_cleaned = _LEADING_SIGNAL_RE.sub('', next_cleaned).strip()
            if re.match(r'^(?:compare|contrast)\b', before_q, re.I):
                next_cleaned = re.sub(r'^(?:with|to)\s+', '', next_cleaned, flags=re.I).strip()
            if next_cleaned and next_cleaned != cleaned:
                cleaned = next_cleaned
                continue
            break
        if before_has_cit or (before_q and ':' in before_raw and not after_has_cit):
            trimmed = before_q.rstrip(':;,').strip()
            if trimmed:
                cleaned = trimmed
            break
        if after_q and ',' in after_q and not before_has_cit:
            next_cleaned = _LEADING_SIGNAL_RE.sub('', after_q.lstrip(' ,;:')).strip()
            if next_cleaned and next_cleaned != cleaned:
                cleaned = next_cleaned
                continue
        break
    return cleaned


def _extract_and_strip_delimited_formats(
    bib_head: str,
    italic_spans: Sequence[str],
) -> tuple[str, list[str]]:
    """Extract and remove standalone comma-delimited format segments from ``bib_head`` without touching titles."""
    segments = _split_top_level(bib_head, ',')
    if not segments:
        return bib_head, []
    folded_italics = [_fold(sp) for sp in italic_spans if len(sp.strip()) >= 3]
    kept: list[str] = []
    formats: list[str] = []
    for seg in segments:
        seg_fold = _fold(seg)
        prot_italic = bool(
            seg_fold
            and any(fi in seg_fold or seg_fold in fi for fi in folded_italics)
        )
        has_quote = any(ch in seg for ch in ('"', '“', '”'))
        if (
            not prot_italic
            and not has_quote
            and _FORMAT_PHRASES_RE.search(seg)
            and _FORMAT_PHRASES_RE.sub('', seg).strip(' ,.;:-()') == ''
        ):
            for fmt in _extract_format_terms(seg):
                if fmt.casefold() not in {f.casefold() for f in formats}:
                    formats.append(fmt)
            continue
        kept.append(seg)
    return ', '.join(kept), formats


def _extract_csl_clause(csl_item: dict[str, Any]) -> _ParsedCitationClause:
    """Extract structured bibliographic fields from a Zotero CSL itemData payload."""
    csl = _ParsedCitationClause(raw_text='', zotero_detected=True)
    item_data = csl_item.get('itemData') if isinstance(csl_item.get('itemData'), dict) else csl_item
    if not isinstance(item_data, dict):
        return csl
    csl_authors = _extract_csl_people(item_data.get('author'))
    csl_editors = _extract_csl_people(item_data.get('editor'))
    csl_translators = _extract_csl_people(item_data.get('translator'))
    csl_title = str(item_data.get('title') or '').strip()
    csl_container = str(item_data.get('container-title') or '').strip()
    csl_year = _extract_csl_year(item_data)
    raw_ed = str(item_data.get('edition') or '').strip()
    if csl_authors:
        csl.authors = csl_authors
    if csl_editors:
        csl.editors = csl_editors
    if csl_translators:
        csl.translators = csl_translators
    if csl_container:
        csl.citation_kind = 'contribution'
        csl.title = csl_container
        csl.contribution_title = csl_title
    elif csl_title:
        csl.title = csl_title
        if csl_editors and not csl_authors:
            csl.citation_kind = 'edited_book'
    if csl_year:
        csl.year = csl_year
        csl.is_full_note = True
    if raw_ed:
        csl.formats.extend(_extract_format_terms(raw_ed))
        ed_norm = _normalize_edition_value(raw_ed)
        if ed_norm:
            csl.edition_raw = raw_ed
            csl.edition_norm = ed_norm
            csl.is_full_note = True
    if item_data.get('publisher'):
        csl.is_full_note = True
    return csl


def _parse_visible_clause(
    clause_text: str,
    *,
    italic_spans: Sequence[str] = (),
    zotero_detected: bool = False,
) -> _ParsedCitationClause:
    """Parse the visibly displayed text of one citation clause into structured fields."""
    norm = quotation_check._collapse_ws(_RECEIPT_STRIP_RE.sub(' ', clause_text))
    norm = quotation_check._collapse_ws(norm)
    parsed = _ParsedCitationClause(raw_text=norm, zotero_detected=zotero_detected)

    # Strip leading signal words ("See", "See also", "Cf.", etc.)
    cleaned = _LEADING_SIGNAL_RE.sub('', norm).strip()
    if not cleaned:
        return parsed

    # Handle inline quoted phrases (preserving citations after a leading quote; trimming trailing excerpts)
    cleaned = _strip_inline_quoted_phrases(cleaned, italic_spans)

    # Handle "quoted in" / "cited in": compare against the enclosing consulted copy
    qi_match = _QUOTED_IN_RE.search(cleaned)
    if qi_match:
        parsed.quoted_in = True
        after_qi = cleaned[qi_match.end():].strip(' ,:;.')
        if after_qi:
            cleaned = after_qi

    if _IBID_RE.match(cleaned):
        parsed.is_ibid = True
        return parsed

    # Extract publication parenthesis (e.g. "(Example Press, 2004)" or "(1997; repr., Press, 2004)")
    pub_paren_span: tuple[int, int] | None = None
    pub_paren_inner = ''
    for pm in _PUB_PAREN_RE.finditer(cleaned):
        inner = pm.group(1)
        if _YEAR_RE.search(inner):
            pub_paren_span = (pm.start(), pm.end())
            pub_paren_inner = inner
            break

    if pub_paren_span is not None:
        parsed.is_full_note = True
        for fmt in _extract_format_terms(pub_paren_inner):
            if fmt.casefold() not in {f.casefold() for f in parsed.formats}:
                parsed.formats.append(fmt)
        after_paren = cleaned[pub_paren_span[1]:]
        for fmt in _extract_format_terms(after_paren):
            if fmt.casefold() not in {f.casefold() for f in parsed.formats}:
                parsed.formats.append(fmt)
        # Handle reprint notation: "(1997; repr., Example Press, 2004)" or "(2004 [1997])"
        repr_match = re.search(r'\brepr\.?\b[^0-9]*(1[4-9]\d{2}|20\d{2})\b', pub_paren_inner, re.I)
        bracket_orig = re.search(r'\[\s*(1[4-9]\d{2}|20\d{2})\s*\]', pub_paren_inner)
        all_years = _YEAR_RE.findall(pub_paren_inner)
        if repr_match:
            parsed.year = repr_match.group(1)
            if all_years and all_years[0] != parsed.year:
                parsed.original_year = all_years[0]
        elif bracket_orig and len(all_years) >= 2:
            parsed.original_year = bracket_orig.group(1)
            non_orig = [y for y in all_years if y != parsed.original_year]
            parsed.year = non_orig[0] if non_orig else all_years[-1]
        elif all_years:
            parsed.year = all_years[-1]
        ed_raw, ed_norm = _extract_substantive_edition(pub_paren_inner)
        if ed_norm:
            parsed.edition_raw = ed_raw
            parsed.edition_norm = ed_norm

    # Extract bibliographic head (everything before publication parenthesis, or full clause)
    if pub_paren_span is not None:
        bib_head = cleaned[:pub_paren_span[0]].strip(' ,;:')
    else:
        bib_head = re.sub(
            r',\s*(?:pp?\.?\s*(?:\d[\d\s–-]*|[ivxlcdm]{1,8}(?:\s*[–-]\s*[ivxlcdm]{1,8})?)'
            r'|\b(?:chap|chapter|sec|section|para)\.?\s+[^,;()]+'
            r'|\d+(?:\s*[–-]\s*\d+)?'
            r'|[ivxlcdm]{1,8}(?:\s*[–-]\s*[ivxlcdm]{1,8})?)\s*\.?$',
            '',
            cleaned,
            flags=re.I,
        ).strip(' ,;:')

    # Extract standalone comma-delimited format segments from bib_head (never touching italic/quoted titles!)
    work_head, head_formats = _extract_and_strip_delimited_formats(bib_head, italic_spans)
    for fmt in head_formats:
        if fmt.casefold() not in {f.casefold() for f in parsed.formats}:
            parsed.formats.append(fmt)

    # Check for edition statement in work_head (e.g. "Jane Doe, Title, 2nd ed.")
    if not parsed.edition_norm:
        ed_raw, ed_norm = _extract_substantive_edition(work_head)
        if ed_norm:
            # Ensure we don't strip an edition word embedded inside an italicized title
            folded_italics = [_fold(sp) for sp in italic_spans if len(sp.strip()) >= 3]
            if not any(_fold(ed_raw) in fi for fi in folded_italics):
                parsed.edition_raw = ed_raw
                parsed.edition_norm = ed_norm
                parsed.is_full_note = True
                work_head = re.sub(re.escape(ed_raw), ' ', work_head, count=1, flags=re.I)

    work_head = re.sub(r'\s*,\s*,+', ',', work_head)
    work_head = re.sub(r'\s+', ' ', work_head).strip(' ,;:')

    # Also check year in cleaned if no pub_paren (e.g. "Doe 2004" or "Jane Doe, Title, 2004")
    if not parsed.year and pub_paren_span is None:
        m_yr = re.search(r'(?:^|\s|,|\()(1[4-9]\d{2}|20\d{2})(?:\s*[,.)]|$)', cleaned)
        if m_yr:
            prefix = cleaned[:m_yr.start()].rstrip()
            if not re.search(r'\b(?:pp?|pages?|sec|chap|para|vol|no)\.?\s*$', prefix, re.I):
                parsed.year = m_yr.group(1)

    # Handle bare parenthetical citation: "(Jane Doe 2004, 42)" or "(Doe, Title, 42)"
    paren_whole = re.fullmatch(r'\(([^()]+)\)', cleaned)
    if paren_whole:
        inner = paren_whole.group(1).strip()
        if inner and _starts_with_nonlower_letter(inner):
            m_p = re.match(r'^([^,;()\d]{1,80}?)(?:\s+(1[4-9]\d{2}|20\d{2}))?(?:\s*,|$)', inner)
            if m_p:
                lead = m_p.group(1).strip()
                if re.search(r'\bet\s+al\.?\b', lead, re.I):
                    parsed.has_et_al = True
                parsed.authors = _split_person_list(lead)
                if m_p.group(2) and not parsed.year:
                    parsed.year = m_p.group(2)
        m_qt = re.search(r'["“]([^"”]{2,180})["”]', inner)
        if m_qt:
            parsed.title = _clean_title_fragment(m_qt.group(1))
        return parsed

    # Extract trailing role clauses from work_head: ", ed. Bob Editor", ", edited by ...", ", trans. Alex Translator"
    def _peel_role_clauses(segment: str) -> str:
        changed = True
        while changed:
            changed = False
            m_tr = re.search(
                r',?\s+\b(?:trans\.|translated\s+by)\s+([^,()]+?)(?=(?:,\s*(?:ed\.|eds\.|edited\s+by|vol\.|rev\.|\d)|$))',
                segment,
                re.I,
            )
            if m_tr:
                parsed.translators.extend(_split_person_list(m_tr.group(1)))
                segment = (segment[:m_tr.start()] + segment[m_tr.end():]).strip(' ,;:')
                changed = True
                continue
            m_ed = re.search(
                r',?\s+\b(?:eds?\.|edited\s+by)\s+([^,()]+?)(?=(?:,\s*(?:trans\.|translated\s+by|vol\.|rev\.|\d)|$))',
                segment,
                re.I,
            )
            if m_ed:
                parsed.editors.extend(_split_person_list(m_ed.group(1)))
                segment = (segment[:m_ed.start()] + segment[m_ed.end():]).strip(' ,;:')
                changed = True
        return segment

    # Case A: Contribution inside an edited volume:
    #   Alice Writer, "Morning Light," in Collected Essays, ed. Bob Editor
    m_contrib = re.match(
        r'^([^"“”()]{2,120}?),\s*["“]([^"”]{2,240}?)["”]\s*,?\s+in\s+(.+)$',
        work_head,
        re.I,
    )
    if m_contrib:
        parsed.citation_kind = 'contribution'
        lead_people = m_contrib.group(1).strip()
        if re.search(r'\bet\s+al\.?\b', lead_people, re.I):
            parsed.has_et_al = True
        parsed.authors = _split_person_list(lead_people)
        parsed.contribution_title = _clean_title_fragment(m_contrib.group(2))
        container_rest = _peel_role_clauses(m_contrib.group(3).strip())
        matched_italic = _best_italic_in_text(italic_spans, container_rest)
        parsed.title = _clean_title_fragment(
            matched_italic
            if matched_italic
            else (container_rest.split(',')[0] if ',' in container_rest else container_rest)
        )
        return parsed

    # Case B: Edited volume as a whole:
    #   Bob Editor, ed., Collected Essays
    #   Bob Editor and Carol Editor, eds., Collected Essays
    m_ed_book = re.match(
        r'^([^"“”()]{2,140}?),\s*(?:eds?\.|editors?)\s*,\s*(.+)$',
        work_head,
        re.I,
    )
    if m_ed_book:
        parsed.citation_kind = 'edited_book'
        lead_editors = m_ed_book.group(1).strip()
        if re.search(r'\bet\s+al\.?\b', lead_editors, re.I):
            parsed.has_et_al = True
        parsed.editors = _split_person_list(lead_editors)
        rest = _peel_role_clauses(m_ed_book.group(2).strip())
        matched_italic = _best_italic_in_text(italic_spans, rest)
        parsed.title = _clean_title_fragment(matched_italic or rest)
        return parsed

    # Case C: Translator as lead:
    #   Alex Translator, trans., Classic Work
    m_tr_book = re.match(
        r'^([^"“”()]{2,140}?),\s*(?:trans\.|translators?)\s*,\s*(.+)$',
        work_head,
        re.I,
    )
    if m_tr_book:
        lead_trans = m_tr_book.group(1).strip()
        parsed.translators = _split_person_list(lead_trans)
        rest = _peel_role_clauses(m_tr_book.group(2).strip())
        matched_italic = _best_italic_in_text(italic_spans, rest)
        parsed.title = _clean_title_fragment(matched_italic or rest)
        return parsed

    # Case D: Shortened contribution note:
    #   Alice Writer, "Morning Light"
    m_short_contrib = re.match(
        r'^([^"“”()]{2,120}?),\s*["“]([^"”]{2,240}?)["”]\s*$',
        work_head,
    )
    if m_short_contrib:
        parsed.citation_kind = 'contribution'
        lead_people = m_short_contrib.group(1).strip()
        if re.search(r'\bet\s+al\.?\b', lead_people, re.I):
            parsed.has_et_al = True
        parsed.authors = _split_person_list(lead_people)
        parsed.contribution_title = _clean_title_fragment(m_short_contrib.group(2))
        return parsed

    # Case E: Italic-assisted monograph note (handles book titles containing commas!):
    #   Jane Doe, *Faith, Hope, and Memory*, trans. Alex Translator
    peeled = _peel_role_clauses(work_head)
    italic_title = _best_italic_in_text(italic_spans, peeled)
    if italic_title:
        idx_it = _fold(peeled).find(_fold(italic_title))
        if idx_it > 0:
            before_it = peeled[:idx_it].strip(' ,;:')
            if before_it:
                if _ROLE_TAG_ED_AFTER_NAME_RE.search(before_it):
                    parsed.citation_kind = 'edited_book'
                    parsed.editors.extend(
                        _split_person_list(_ROLE_TAG_ED_AFTER_NAME_RE.sub('', before_it))
                    )
                elif _ROLE_TAG_TRANS_AFTER_NAME_RE.search(before_it):
                    parsed.translators.extend(
                        _split_person_list(_ROLE_TAG_TRANS_AFTER_NAME_RE.sub('', before_it))
                    )
                else:
                    if re.search(r'\bet\s+al\.?\b', before_it, re.I):
                        parsed.has_et_al = True
                    parsed.authors = _split_person_list(before_it)
            parsed.title = _clean_title_fragment(italic_title)
            return parsed
        if idx_it == 0:
            parsed.title = _clean_title_fragment(italic_title)
            return parsed

    # Case F: Standard comma-separated note: "Author, Title" or "Author, John, and Jane Roe, Title"
    m_std = re.match(r'^([^,()]{2,120}?),\s+(.+)$', peeled)
    if m_std:
        lead = m_std.group(1).strip()
        rest = m_std.group(2).strip()
        # Handle "Jane Doe, John Roe, and Sam Poe, Book Title"
        m_multi_auth = re.match(
            r'^((?:[A-Z][A-Za-z.\'’\-]+(?:\s+[A-Z][A-Za-z.\'’\-]+){0,3},\s+)*'
            r'(?:and|&)\s+[A-Z][A-Za-z.\'’\-]+(?:\s+[A-Z][A-Za-z.\'’\-]+){0,3}),\s+(.+)$',
            rest,
        )
        if m_multi_auth:
            lead = f'{lead}, {m_multi_auth.group(1)}'
            rest = m_multi_auth.group(2).strip()
        if re.search(r'\bet\s+al\.?\b', lead, re.I):
            parsed.has_et_al = True
        parsed.authors = _split_person_list(lead)
        rest_clean = re.sub(r',\s*vol\.\s*\S+.*$', '', rest, flags=re.I).strip(' ,;:')
        parsed.title = _clean_title_fragment(rest_clean)
        return parsed

    # Case G: Single-segment author-only or title-only note (e.g. "Doe, 42." -> peeled == "Doe")
    if peeled and len(peeled.split()) <= 5 and _starts_with_nonlower_letter(peeled):
        if quotation_check.parse_draft_locator(cleaned) is not None:
            parsed.authors = _split_person_list(peeled)
        else:
            parsed.title = _clean_title_fragment(peeled)

    return parsed


def _parse_single_clause(
    clause_text: str,
    *,
    italic_spans: Sequence[str] = (),
    csl_item: dict[str, Any] | None = None,
    zotero_detected: bool = False,
) -> _ParsedCitationClause:
    """Parse one bibliographic citation clause, verifying visibly displayed text even when Zotero CSL is present."""
    visible = _parse_visible_clause(
        clause_text,
        italic_spans=italic_spans,
        zotero_detected=zotero_detected or isinstance(csl_item, dict),
    )
    if not isinstance(csl_item, dict):
        return visible

    csl = _extract_csl_clause(csl_item)
    if visible.is_ibid:
        return visible

    # If display text parsed nothing substantive at all (e.g. blank Zotero display field), fall back to CSL
    has_visible_core = bool(
        visible.authors
        or visible.editors
        or visible.translators
        or visible.title
        or visible.contribution_title
        or visible.year
        or visible.edition_norm
    )
    if not has_visible_core:
        csl.raw_text = visible.raw_text
        csl.csl_hint_year = csl.year
        csl.csl_hint_edition_norm = csl.edition_norm
        return csl

    # Otherwise, ALWAYS verify visibly displayed fields and flag any disagreement against hidden CSL itemData!
    visible.csl_hint_year = csl.year
    visible.csl_hint_edition_norm = csl.edition_norm

    if csl.formats:
        for fmt in csl.formats:
            if fmt.casefold() not in {f.casefold() for f in visible.formats}:
                visible.formats.append(fmt)

    # 1. Year disagreement
    if visible.year and csl.year and visible.year != csl.year:
        visible.csl_conflicts['year'] = (visible.year, csl.year)

    # 2. Edition disagreement
    if visible.edition_norm and csl.edition_norm and visible.edition_norm != csl.edition_norm:
        visible.csl_conflicts['edition'] = (visible.edition_raw, csl.edition_raw)
    elif (
        visible.is_full_note
        and not visible.edition_norm
        and csl.edition_norm
        and not _is_first_edition_norm(csl.edition_norm)
    ):
        visible.csl_conflicts['edition'] = ('(omitted)', csl.edition_raw)

    # 3. Title / contribution title disagreement
    if visible.title and csl.title:
        t_str, _ = _title_match_strength(
            visible.title, csl.title, is_short_note=not visible.is_full_note
        )
        if t_str not in ('exact', 'shortened'):
            visible.csl_conflicts['title'] = (visible.title, csl.title)
    if visible.contribution_title and csl.contribution_title:
        c_str, _ = _title_match_strength(
            visible.contribution_title, csl.contribution_title, is_short_note=not visible.is_full_note
        )
        if c_str not in ('exact', 'shortened'):
            visible.csl_conflicts['title'] = (visible.contribution_title, csl.contribution_title)

    # 4. Author / editor disagreement
    if visible.authors and csl.authors:
        csl_auth_dicts = [{'literal': a} for a in csl.authors]
        if not _people_list_matches(
            visible.authors,
            csl_auth_dicts,
            has_et_al=visible.has_et_al,
            is_full_note=visible.is_full_note,
        ):
            visible.csl_conflicts['author'] = (', '.join(visible.authors), ', '.join(csl.authors))
    elif visible.authors and csl.editors and not csl.authors:
        visible.csl_conflicts['author'] = (', '.join(visible.authors), f'ed. {", ".join(csl.editors)}')
    elif visible.editors and csl.editors:
        csl_ed_dicts = [{'literal': e} for e in csl.editors]
        if not _people_list_matches(
            visible.editors,
            csl_ed_dicts,
            has_et_al=visible.has_et_al,
            is_full_note=visible.is_full_note,
        ):
            visible.csl_conflicts['author'] = (
                f'ed. {", ".join(visible.editors)}',
                f'ed. {", ".join(csl.editors)}',
            )

    return visible


def _best_italic_in_text(italic_spans: Sequence[str], target_text: str) -> str:
    target_fold = _fold(target_text)
    candidates: list[str] = []
    for span in italic_spans:
        cleaned = quotation_check._collapse_ws(span).strip(' ,.;:')
        if not cleaned or len(cleaned) < 2:
            continue
        if _fold(cleaned) in _NON_TITLE_ITALICS:
            continue
        if _fold(cleaned) in target_fold:
            candidates.append(cleaned)
    if not candidates:
        return ''
    candidates.sort(key=len, reverse=True)
    return candidates[0]


def _is_scripture_only_note(text: str) -> bool:
    norm = quotation_check._collapse_ws(text)
    if not norm:
        return False
    m = quotation_check._SCRIPTURE_BOOK_RE.search(norm)
    if not m:
        return False
    rem = _LEADING_SIGNAL_RE.sub('', norm).strip()
    rem = quotation_check._SCRIPTURE_BOOK_RE.sub('', rem)
    rem = re.sub(r'\(\s*[A-Z]{2,12}\s*\)', '', rem)
    rem = re.sub(r'[\s.,;:–\-and]+', '', rem, flags=re.I)
    return len(rem) == 0


_PROSE_LEAD_WORDS: frozenset[str] = frozenset({
    'if', 'when', 'while', 'although', 'though', 'because', 'since', 'unless',
    'until', 'after', 'before', 'however', 'moreover', 'furthermore', 'nevertheless',
    'nonetheless', 'therefore', 'thus', 'hence', 'indeed', 'meanwhile', 'otherwise',
    'instead', 'besides', 'still', 'yet', 'so', 'but', 'and', 'or', 'nor', 'for',
    'in', 'on', 'at', 'by', 'to', 'from', 'with', 'without', 'under', 'over',
    'between', 'among', 'during', 'through', 'against', 'within', 'beyond',
    'about', 'above', 'below', 'across', 'around', 'toward', 'towards', 'despite',
    'this', 'that', 'these', 'those', 'there', 'here', 'it', 'its', 'they',
    'their', 'we', 'our', 'i', 'my', 'you', 'your', 'he', 'his', 'she', 'her',
    'one', 'some', 'many', 'most', 'all', 'both', 'each', 'every', 'few', 'no',
    'not', 'only', 'even', 'just', 'also', 'already', 'often', 'usually', 'always',
    'never', 'perhaps', 'maybe', 'clearly', 'certainly', 'obviously', 'similarly',
    'conversely', 'finally', 'first', 'second', 'third', 'next', 'then', 'now',
    'note', 'recall', 'notice', 'remember', 'consider', 'suppose', 'assume',
    'as', 'like', 'unlike', 'given', 'according', 'regarding', 'concerning',
    'following', 'strictly', 'broadly', 'generally', 'specifically', 'historically',
    'theologically', 'actually', 'frankly', 'importantly', 'interestingly',
    'significantly', 'notably', 'crucially', 'ironically', 'here', 'elsewhere',
})

_NAME_PARTICLES: frozenset[str] = frozenset({
    'van', 'von', 'de', 'del', 'della', 'der', 'den', 'du', 'la', 'le', 'da', 'di',
    'al', 'ibn', 'bin', 'and', '&',
})


def _looks_like_plausible_person_name(name: str) -> bool:
    """Return True if ``name`` looks like a real person/author credit rather than a prose clause opener."""
    cleaned = quotation_check._collapse_ws(name).strip(' ,.;:')
    if not cleaned:
        return False
    words = cleaned.split()
    if not (1 <= len(words) <= 6):
        return False
    first_alpha = _keep_alnum(_fold(words[0]))
    if not first_alpha or first_alpha in _PROSE_LEAD_WORDS:
        return False
    has_proper_token = False
    for tok in words:
        tok_clean = tok.strip(' ,.;:()')
        if not tok_clean:
            continue
        tok_fold = _keep_alnum(_fold(tok_clean))
        if tok_fold in _NAME_PARTICLES:
            continue
        if not _starts_with_nonlower_letter(tok_clean):
            return False
        has_proper_token = True
    return has_proper_token


def _looks_like_plausible_author_list(names: Sequence[str]) -> bool:
    return bool(names) and all(_looks_like_plausible_person_name(n) for n in names)


def _looks_like_plausible_title_cue(title: str) -> bool:
    """Return True if an unstyled title string looks like a Title-Case/non-Latin title rather than prose."""
    cleaned = quotation_check._collapse_ws(title).strip(' ,.;:')
    if not cleaned or not _starts_with_nonlower_letter(cleaned):
        return False
    words = cleaned.split()
    if not (1 <= len(words) <= 14):
        return False
    content_tokens = [
        w.strip(' ,.;:()"\'“”')
        for w in words
        if _keep_alnum(_fold(w)) and _keep_alnum(_fold(w)) not in _TITLE_STOPWORDS
    ]
    if not content_tokens:
        return False
    title_cased = sum(1 for tok in content_tokens if _starts_with_nonlower_letter(tok))
    return title_cased / len(content_tokens) >= 0.6


def _is_citation_note(
    note: quotation_check._DraftNote,
    clauses: Sequence[_ParsedCitationClause],
    *,
    has_receipt: bool,
    has_attached_quote: bool,
    profiles: Sequence[dict[str, Any]] = (),
) -> bool:
    """Return True when a footnote/endnote appears to cite a source rather than pure editorial prose."""
    if has_receipt or has_attached_quote or bool(note.zotero_spans):
        return True
    if _is_scripture_only_note(note.text):
        return False
    if quotation_check._looks_like_rendered_citation(note.text):
        return True
    for cl in clauses:
        if cl.is_ibid or cl.is_full_note or cl.year or cl.edition_norm:
            return True
        if cl.citation_kind in ('contribution', 'edited_book'):
            return True
        if cl.title and bool(note.italic_spans):
            return True
        people = [*cl.authors, *cl.editors]
        if people and _looks_like_plausible_author_list(people):
            if quotation_check.parse_draft_locator(cl.raw_text) is not None:
                return True
            if cl.title and _looks_like_plausible_title_cue(cl.title):
                return True
            if cl.title and profiles:
                outcome, _p, _s, _c, _r = _bibliographic_match_clause(cl, profiles)
                if outcome in ('matched', 'uncertain'):
                    return True
    return False


# ---------------------------------------------------------------------------
# Selection / quotation receipt lookup
# ---------------------------------------------------------------------------


def _load_selections_safe(lib: Any) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], bool]:
    """Load saved selections/quotation receipts safely without crashing on missing or unreadable state."""
    sel_path = lib.state / 'selections.jsonl'
    by_id: dict[str, dict[str, Any]] = {}
    by_quote: dict[str, list[dict[str, Any]]] = {}
    try:
        raw = read_strict_text(sel_path, 'Saved selections log')
    except (OSError, ValueError, PolicyConfigurationError):
        return {}, {}, True
    if raw is None:
        return {}, {}, False

    for raw_line in raw.split('\n'):
        line = raw_line[:-1] if raw_line.endswith('\r') else raw_line
        if not line.strip():
            continue
        try:
            obj = json.loads(line, parse_constant=reject_json_constant)
            validate_json_depth(obj, 'Saved selections log', max_depth=MAX_JSON_DEPTH)
        except (ValueError, RecursionError, PolicyConfigurationError):
            return {}, {}, True
        if not isinstance(obj, dict):
            return {}, {}, True
        sel_id = obj.get('id')
        if not isinstance(sel_id, str) or not sel_id.strip():
            continue
        by_id[sel_id.strip()] = obj
        rcpt_id = unit_citations._record_receipt_id(obj)
        if rcpt_id:
            by_id[rcpt_id] = obj
        qtext = obj.get('quotation')
        if isinstance(qtext, str) and qtext.strip():
            key = quotation_check.normalize_quote_key(qtext).casefold()
            by_quote.setdefault(key, []).append(obj)
    return by_id, by_quote, False


def _load_project_receipt_ids(lib: Any, project_id: str | None) -> set[str]:
    """Return selection/receipt IDs recorded in the project's work record (best-effort)."""
    if not project_id:
        return set()
    ids: set[str] = set()
    try:
        wr_store = work_record_store(lib)
        entries = wr_store.entries(project_id)
    except (OSError, ValueError, PolicyConfigurationError):
        return ids
    for entry in entries:
        details = entry.details if isinstance(entry.details, dict) else {}
        for k in ('selection_id', 'receipt_id'):
            val = details.get(k)
            if isinstance(val, str) and val.strip():
                ids.add(val.strip())
    return ids


def _resolve_selection_scope(
    db: Any,
    selection_rec: dict[str, Any],
) -> tuple[str | None, str | None, list[str]]:
    """Resolve `(section_id, passage_id, block_ids)` for a saved selection record.

    Inspects all selected blocks rather than only the first block so cross-section
    or cross-passage selections do not collapse to one section or passage.
    """
    work_id = str(selection_rec.get('work_id') or '').strip()
    if not work_id:
        return None, None, []
    ranges = selection_rec.get('source_ranges')
    block_ids: list[str] = []
    if isinstance(ranges, list):
        for item in ranges:
            if isinstance(item, dict) and isinstance(item.get('block_id'), str) and item['block_id'].strip():
                bid = item['block_id'].strip()
                if bid not in block_ids:
                    block_ids.append(bid)
    section_id: str | None = None
    passage_id: str | None = None
    if block_ids and db is not None:
        sec_ids: list[str] = []
        pass_ids: list[str] = []
        for bid in block_ids:
            try:
                b_row = db.execute(
                    'SELECT section_id, ordinal FROM blocks WHERE id = ? AND work_id = ? LIMIT 1',
                    (bid, work_id),
                ).fetchone()
            except Exception:
                b_row = None
            if b_row is None:
                continue
            sid = str(b_row['section_id'] or '')
            if sid and sid not in sec_ids:
                sec_ids.append(sid)
            ordinal = b_row['ordinal']
            if isinstance(ordinal, int):
                try:
                    p_row = db.execute(
                        'SELECT id FROM passages WHERE work_id = ? AND section_id = ? AND first_ordinal <= ? AND last_ordinal >= ? LIMIT 1',
                        (work_id, sid, ordinal, ordinal),
                    ).fetchone()
                    if p_row is None:
                        p_row = db.execute(
                            'SELECT id FROM passages WHERE work_id = ? AND first_ordinal <= ? AND last_ordinal >= ? LIMIT 1',
                            (work_id, ordinal, ordinal),
                        ).fetchone()
                except Exception:
                    p_row = None
                if p_row is not None:
                    pid = str(p_row['id'] or '')
                    if pid and pid not in pass_ids:
                        pass_ids.append(pid)
        if len(sec_ids) == 1:
            section_id = sec_ids[0]
        if len(pass_ids) == 1:
            passage_id = pass_ids[0]
    if section_id is None and not block_ids and isinstance(selection_rec.get('unit_id'), str) and selection_rec['unit_id'].strip():
        try:
            u_row = db.execute(
                'SELECT data FROM reading_units WHERE id = ? AND work_id = ? LIMIT 1',
                (selection_rec['unit_id'].strip(), work_id),
            ).fetchone()
        except Exception:
            u_row = None
        if u_row is not None and u_row['data']:
            try:
                u_data = json.loads(u_row['data'])
            except ValueError:
                u_data = {}
            if isinstance(u_data, dict):
                raw_sec = u_data.get('section_id')
                if isinstance(raw_sec, str) and raw_sec.strip():
                    section_id = raw_sec.strip()
                elif isinstance(u_data.get('section_ids'), list) and len(u_data['section_ids']) == 1:
                    only_sec = u_data['section_ids'][0]
                    if isinstance(only_sec, str) and only_sec.strip():
                        section_id = only_sec.strip()
    return section_id, passage_id, block_ids


# ---------------------------------------------------------------------------
# Scoped library bibliographic metadata resolution (verified vs unverified)
# ---------------------------------------------------------------------------


def _meta_status_label(status: str) -> str:
    if status == 'verified':
        return 'Verified'
    if status == 'recorded_unverified':
        return 'Recorded (unverified)'
    return 'Not recorded'


def _meta_inline_phrase(status: str) -> str:
    if status == 'verified':
        return 'verified'
    if status == 'recorded_unverified':
        return 'recorded, not yet verified'
    return 'not recorded'


def _normalize_person_dicts(raw: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return result
    for item in raw:
        if isinstance(item, dict) and citations._display(item):
            result.append(item)
        elif isinstance(item, str) and item.strip():
            result.append({'literal': item.strip()})
    return result


def _format_people_display(people: Sequence[dict[str, Any]]) -> str:
    names = [citations._display(p) for p in people if citations._display(p)]
    if not names:
        return ''
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f'{names[0]} and {names[1]}'
    return f'{", ".join(names[:-1])}, and {names[-1]}'


def _resolve_work_contributors_by_role(
    work: dict[str, Any],
    edits: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, tuple[list[dict[str, Any]], str]]:
    """Resolve work-level authors, editors, and translators separately with verification status.

    Never promotes an editor or translator into the ``authors`` list.
    """
    work_event, wb = citations._annotation(edits, work['id'])
    contrib_edit = edits.get((work['id'], 'contributors'))
    contrib_edit_verified = bool(
        isinstance(contrib_edit, dict)
        and contrib_edit.get('status') == 'confirmed'
        and bool(contrib_edit.get('evidence'))
    )

    def _from_contributors_list(role: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for c in work.get('contributors', []):
            if not isinstance(c, dict):
                continue
            c_role = str(c.get('role') or '').strip().casefold()
            c_name = str(c.get('name') or '').strip()
            if not c_name or c_name.casefold() == 'unknown':
                continue
            if c_role == role and c_name.casefold() not in seen:
                seen.add(c_name.casefold())
                out.append({'literal': c_name})
        return out

    result: dict[str, tuple[list[dict[str, Any]], str]] = {}
    has_contrib_edit = isinstance(contrib_edit, dict)
    for bib_key, role in (('authors', 'author'), ('editors', 'editor'), ('translators', 'translator')):
        if bib_key in wb:
            if wb[bib_key] is None:
                # Explicit curated "unknown" — do not fall back to acquisition metadata or work['author']
                result[bib_key] = ([], 'unknown')
            else:
                people = _normalize_person_dicts(wb[bib_key])
                is_ver = citations._verified(work_event, bib_key)
                status = 'verified' if is_ver else ('recorded_unverified' if people or wb[bib_key] == [] else 'unknown')
                result[bib_key] = (people, status)
        elif has_contrib_edit:
            # Prefer effective curated work['contributors'] and tie verification strictly to contrib_edit
            curated_people = _from_contributors_list(role)
            if curated_people:
                status = 'verified' if contrib_edit_verified else 'recorded_unverified'
                result[bib_key] = (curated_people, status)
            else:
                result[bib_key] = ([], 'unknown')
        else:
            candidates = citations._name_candidates(work, role)
            if not candidates:
                candidates = _from_contributors_list(role)
            if candidates:
                # Acquisition metadata / unedited contributors are always unverified candidates
                result[bib_key] = (candidates, 'recorded_unverified')
            else:
                result[bib_key] = ([], 'unknown')

    # Only fall back to work['author'] as an unverified author candidate if:
    # - 'authors' was NOT explicitly set in bibliography curation (including explicit [] or None), AND
    # - contributors were NOT explicitly curated via a contributors edit, AND
    # - no explicit authors/editors/translators already claim that name under a non-author role.
    if 'authors' not in wb and not has_contrib_edit and not result['authors'][0]:
        raw_author = str(work.get('author') or '').strip()
        if raw_author and raw_author.casefold() != 'unknown':
            non_author_names = {
                _fold(citations._display(p))
                for k in ('editors', 'translators')
                for p in result[k][0]
            }
            for c in work.get('contributors', []):
                if isinstance(c, dict):
                    c_role = str(c.get('role') or '').strip().casefold()
                    c_name = str(c.get('name') or '').strip()
                    if c_name and c_role not in ('', 'author'):
                        non_author_names.add(_fold(c_name))
            if _fold(raw_author) not in non_author_names:
                result['authors'] = ([{'literal': raw_author}], 'recorded_unverified')

    return result


def _resolve_library_bib(
    *,
    work: dict[str, Any],
    section: dict[str, Any] | None,
    passage_id: str | None,
    matched_block_ids: Sequence[str],
    catalog: dict[str, Any],
    edits: dict[tuple[str, str], dict[str, Any]],
    db: Any,
) -> dict[str, Any]:
    """Resolve authoritative library bibliographic metadata & verification status for a target."""
    meta = work.get('metadata') if isinstance(work.get('metadata'), dict) else {}
    work_event, wb = citations._annotation(edits, work['id'])
    title_edit = edits.get((work['id'], 'title'))

    # 1. Book title & short_title
    if 'title' in wb:
        if wb['title'] is None or not str(wb['title']).strip():
            book_title = ''
            title_status = 'unknown'
        else:
            book_title = str(wb['title']).strip()
            title_status = 'verified' if citations._verified(work_event, 'title') else 'recorded_unverified'
    else:
        book_title = str(work.get('title') or '').strip()
        title_edit_ver = bool(
            isinstance(title_edit, dict)
            and title_edit.get('status') == 'confirmed'
            and bool(title_edit.get('evidence'))
        )
        title_status = 'verified' if (book_title and title_edit_ver) else ('recorded_unverified' if book_title else 'unknown')
    short_title = str(wb.get('short_title') or '').strip()

    # 2. Year
    if 'year' in wb:
        if wb['year'] is None or not str(wb['year']).strip():
            year_val = ''
            year_status = 'unknown'
        else:
            year_raw = str(wb['year']).strip()
            year_val = _extract_year_digits(year_raw) or year_raw
            year_status = 'verified' if citations._verified(work_event, 'year') else 'recorded_unverified'
    else:
        raw_cat_year = meta.get('publication_year') or meta.get('year')
        year_val = _extract_year_digits(raw_cat_year)
        year_status = 'recorded_unverified' if year_val else 'unknown'

    # 3. Edition & book format (strictly separate!)
    formats: list[str] = []
    if isinstance(wb.get('format'), str) and wb['format'].strip():
        formats.append(wb['format'].strip())
    if isinstance(meta.get('format'), str) and meta['format'].strip():
        formats.append(meta['format'].strip())
    for fobj in catalog.get('files', {}).values():
        if isinstance(fobj, dict) and fobj.get('work_id') == work['id']:
            suf = Path(str(fobj.get('path') or '')).suffix.lower().lstrip('.')
            if suf and suf.upper() not in {f.upper() for f in formats}:
                formats.append(suf.upper())

    if 'edition' in wb:
        if wb['edition'] is None or not str(wb['edition']).strip():
            ed_raw = ''
            ed_status = 'unknown'
        else:
            ed_raw = str(wb['edition']).strip()
            ed_status = 'verified' if citations._verified(work_event, 'edition') else 'recorded_unverified'
    else:
        ed_raw = str(meta.get('edition') or '').strip()
        ed_status = 'recorded_unverified' if ed_raw else 'unknown'

    if ed_raw:
        for fmt_term in _extract_format_terms(ed_raw):
            if fmt_term.casefold() not in {f.casefold() for f in formats}:
                formats.append(fmt_term)
    ed_norm = _normalize_edition_value(ed_raw)
    if ed_raw and not ed_norm:
        # Recorded edition string was actually a pure format label (e.g. "EPUB edition")
        ed_raw = ''
        ed_status = 'unknown'

    # 4. Contributors by role (work-level first)
    roles = _resolve_work_contributors_by_role(work, edits)
    work_authors, work_authors_status = roles['authors']
    work_editors, work_editors_status = roles['editors']
    work_translators, work_translators_status = roles['translators']

    # 5. Scoped contribution metadata (component/segment -> passage -> section),
    # preserving component boundaries consistent with unit_citations._credit_groups.
    is_contribution = False
    contrib_authors: list[dict[str, Any]] = []
    contrib_authors_status = 'unknown'
    contrib_title = ''
    contrib_short_title = ''
    contrib_title_status = 'unknown'
    effective_translators = work_translators
    effective_translators_status = work_translators_status
    credit_withheld_reason = ''
    section_id = str(section.get('id') or '') if isinstance(section, dict) else ''
    section_title = str(section.get('title') or '') if isinstance(section, dict) else ''

    seg_matched = False
    withhold_single_credit = False
    if matched_block_ids and db is not None:
        all_passages = [
            dict(r)
            for r in db.execute(
                'SELECT id, section_id, first_ordinal, last_ordinal FROM passages WHERE work_id = ? ORDER BY ordinal',
                (work['id'],),
            ).fetchall()
        ]
        placeholders = ','.join('?' for _ in matched_block_ids)
        b_rows = [
            dict(r)
            for r in db.execute(
                f'SELECT id, section_id, ordinal FROM blocks WHERE work_id = ? AND id IN ({placeholders})',
                (work['id'], *matched_block_ids),
            ).fetchall()
        ]
        # Map passages touched by matched blocks to their segment definitions & conflict status
        block_passage_map: dict[str, dict[str, Any] | None] = {}
        touched_passages: dict[str, dict[str, Any]] = {}
        for br in b_rows:
            matched_p = next(
                (
                    p for p in all_passages
                    if p['section_id'] == br['section_id']
                    and p['first_ordinal'] <= br['ordinal'] <= p['last_ordinal']
                ),
                None,
            )
            block_passage_map[br['id']] = matched_p
            if matched_p is not None:
                touched_passages[matched_p['id']] = matched_p

        block_segment_map: dict[str, dict[str, Any]] = {}
        has_seg_conflict = False
        for pid_t, p_rec in touched_passages.items():
            if segment_conflict(pid_t, edits):
                has_seg_conflict = True
                continue
            if not edits.get((pid_t, 'segments')):
                continue
            p_blocks = block_records.blocks_in_range(
                db, work['id'], p_rec['first_ordinal'], p_rec['last_ordinal']
            )
            for seg in segments_for_passage(pid_t, edits, p_blocks):
                for sb_blk in seg.get('blocks', []):
                    sb_bid = sb_blk.get('id')
                    if isinstance(sb_bid, str):
                        block_segment_map[sb_bid] = seg

        scope_keys: list[tuple[str, ...]] = []
        matched_segs: dict[tuple[str, ...], dict[str, Any]] = {}
        for br in b_rows:
            bid = br['id']
            p_rec = block_passage_map.get(bid)
            pid_b = str(p_rec['id']) if p_rec else ''
            seg_b = block_segment_map.get(bid)
            if seg_b is not None:
                skey: tuple[str, ...] = ('segment', pid_b, str(seg_b.get('segment_id') or ''))
                matched_segs[skey] = seg_b
            elif pid_b and (
                edits.get((pid_b, 'bibliography'))
                or passage_credit(pid_b, edits)
                or edits.get((pid_b, 'segments'))
            ):
                skey = ('passage', pid_b)
            else:
                skey = ('section', str(br['section_id'] or ''))
            if skey not in scope_keys:
                scope_keys.append(skey)

        if has_seg_conflict:
            withhold_single_credit = True
            credit_withheld_reason = (
                'This passage has conflicting segment and user attribution edits; single contributor credit is withheld.'
            )
        elif len(scope_keys) > 1:
            withhold_single_credit = True
            credit_withheld_reason = (
                'The quoted selection crosses distinct source components; single contributor credit is withheld.'
            )
        elif len(scope_keys) == 1 and scope_keys[0][0] == 'segment':
            only_seg = matched_segs[scope_keys[0]]
            seg_text_type = str(only_seg.get('text_type') or '')
            if seg_text_type in ('quotation', 'scripture'):
                withhold_single_credit = True
                credit_withheld_reason = (
                    f'The quoted selection lies inside a {seg_text_type} segment; '
                    'enclosing commentary or volume author credit is withheld.'
                )
            else:
                seg_bib = only_seg.get('bibliography') if isinstance(only_seg.get('bibliography'), dict) else {}
                seg_ev = only_seg.get('event') if isinstance(only_seg.get('event'), dict) else {}
                if seg_bib.get('type') not in (None, 'book') or seg_bib.get('authors'):
                    is_contribution = True
                    seg_matched = True
                    contrib_authors = _normalize_person_dicts(seg_bib.get('authors'))
                    seg_ver = bool(seg_ev.get('status') == 'confirmed' and seg_ev.get('evidence'))
                    contrib_authors_status = 'verified' if (contrib_authors and seg_ver) else ('recorded_unverified' if contrib_authors else 'unknown')
                    if seg_bib.get('title'):
                        contrib_title = str(seg_bib['title']).strip()
                        contrib_title_status = 'verified' if seg_ver else 'recorded_unverified'
                    if seg_bib.get('short_title'):
                        contrib_short_title = str(seg_bib['short_title']).strip()
                    if seg_bib.get('translators') is not None:
                        effective_translators = _normalize_person_dicts(seg_bib.get('translators'))
                        effective_translators_status = 'verified' if seg_ver else ('recorded_unverified' if effective_translators else 'unknown')

    if withhold_single_credit:
        is_contribution = True
        contrib_authors = []
        contrib_authors_status = 'unknown'
        contrib_title = ''
        contrib_short_title = ''
        contrib_title_status = 'unknown'
        effective_translators = []
        effective_translators_status = 'unknown'
    elif not seg_matched and (section is not None or passage_id):
        sec_event: dict[str, Any] = {}
        sb: dict[str, Any] = {}
        if section is not None and section_id:
            sec_event, sb = citations._annotation(edits, section_id, section.get('source_bibliography'))
        if passage_id and edits.get((passage_id, 'bibliography')):
            sec_event, sb = citations._annotation(edits, passage_id, sec_event or None)

        sb_type = str(sb.get('type') or '')
        if sb_type in ('chapter', 'poem', 'entry') or ('authors' in sb and sb.get('authors')):
            is_contribution = True
            contrib_authors = _normalize_person_dicts(sb.get('authors'))
            if contrib_authors:
                contrib_authors_status = (
                    'verified' if citations._verified(sec_event, 'authors') else 'recorded_unverified'
                )
            elif sb.get('authors') == [] and citations._verified(sec_event, 'authors'):
                contrib_authors_status = 'verified'
            if sb.get('title'):
                contrib_title = str(sb['title']).strip()
                contrib_title_status = (
                    'verified' if citations._verified(sec_event, 'title') else 'recorded_unverified'
                )
            if sb.get('short_title'):
                contrib_short_title = str(sb['short_title']).strip()
            if sb.get('translators') is not None:
                effective_translators = _normalize_person_dicts(sb.get('translators'))
                effective_translators_status = (
                    'verified'
                    if citations._verified(sec_event, 'translators')
                    else ('recorded_unverified' if effective_translators else 'unknown')
                )
        elif work_editors and not work_authors and section is not None:
            # Edited volume with a specific quoted section whose contributor may not yet be recorded
            is_contribution = True
            if section_title and not citations._BAD_HEADINGS.fullmatch(section_title):
                contrib_title = section_title
                contrib_title_status = 'recorded_unverified'

    is_edited_volume = bool(work_editors and not work_authors)
    return {
        'work_id': work['id'],
        'edition_id': str(work.get('edition_id') or ''),
        'section_id': section_id,
        'section_title': section_title,
        'passage_id': passage_id or '',
        'is_contribution': is_contribution,
        'is_edited_volume': is_edited_volume,
        'credit_withheld_reason': credit_withheld_reason,
        'title': book_title,
        'short_title': short_title,
        'title_status': title_status,
        'contribution_title': contrib_title,
        'contribution_short_title': contrib_short_title,
        'contribution_title_status': contrib_title_status,
        'authors': contrib_authors if is_contribution else work_authors,
        'authors_status': contrib_authors_status if is_contribution else work_authors_status,
        'work_authors': work_authors,
        'work_authors_status': work_authors_status,
        'editors': work_editors,
        'editors_status': work_editors_status,
        'translators': effective_translators,
        'translators_status': effective_translators_status,
        'year': year_val,
        'year_status': year_status,
        'edition': ed_raw,
        'edition_norm': ed_norm,
        'edition_status': ed_status,
        'formats': formats,
    }


def _find_matching_section_for_contribution(
    db: Any,
    work_id: str,
    contrib_title: str,
    edits: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any] | None:
    """When a bibliographic note cites a contribution title, find the uniquely matching section."""
    if not contrib_title or db is None:
        return None
    try:
        rows = db.execute('SELECT id, data FROM sections WHERE work_id = ?', (work_id,)).fetchall()
    except Exception:
        return None
    exact_matches: list[dict[str, Any]] = []
    fuzzy_matches: list[dict[str, Any]] = []
    for row in rows:
        try:
            sec = json.loads(row['data'])
        except ValueError:
            continue
        sec_id = str(sec.get('id') or row['id'])
        _, sb = citations._annotation(edits, sec_id, sec.get('source_bibliography'))
        sec_bib_title = str(sb.get('title') or '').strip()
        sec_bib_short = str(sb.get('short_title') or '').strip()
        sec_heading = str(sec.get('title') or '').strip()
        best = 'none'
        for candidate_title in (sec_bib_title, sec_heading):
            if not candidate_title:
                continue
            strength, _ = _title_match_strength(
                contrib_title, candidate_title, short_title=sec_bib_short, is_short_note=True
            )
            if strength in ('exact', 'shortened'):
                best = 'exact'
                break
            if strength == 'fuzzy':
                best = 'fuzzy'
        if best == 'exact':
            exact_matches.append(sec)
        elif best == 'fuzzy':
            fuzzy_matches.append(sec)
    if len(exact_matches) == 1:
        return exact_matches[0]
    if not exact_matches and len(fuzzy_matches) == 1:
        return fuzzy_matches[0]
    return None


# ---------------------------------------------------------------------------
# Conservative 3-tier matching: receipts -> quotation-check -> bibliographic
# ---------------------------------------------------------------------------


def _work_search_profile(
    work: dict[str, Any],
    edits: dict[tuple[str, str], dict[str, Any]],
    db: Any,
) -> dict[str, Any]:
    """Build lightweight searchable bibliographic index entry for one library work."""
    meta = work.get('metadata') if isinstance(work.get('metadata'), dict) else {}
    _, wb = citations._annotation(edits, work['id'])
    title = (
        str(wb['title'] or '').strip()
        if 'title' in wb
        else str(work.get('title') or '').strip()
    )
    short_title = str(wb.get('short_title') or '').strip()
    year = (
        _extract_year_digits(wb['year'])
        if 'year' in wb
        else _extract_year_digits(meta.get('publication_year') or meta.get('year'))
    )
    ed_raw = (
        str(wb['edition'] or '').strip()
        if 'edition' in wb
        else str(meta.get('edition') or '').strip()
    )
    ed_norm = _normalize_edition_value(ed_raw)
    roles = _resolve_work_contributors_by_role(work, edits)
    all_people: list[dict[str, Any]] = [
        *roles['authors'][0],
        *roles['editors'][0],
        *roles['translators'][0],
    ]
    section_contribs: list[dict[str, Any]] = []
    if db is not None:
        try:
            rows = db.execute('SELECT id, data FROM sections WHERE work_id = ?', (work['id'],)).fetchall()
        except Exception:
            rows = []
        for row in rows:
            try:
                sec = json.loads(row['data'])
            except ValueError:
                continue
            sec_id = str(sec.get('id') or row['id'])
            _, sb = citations._annotation(edits, sec_id, sec.get('source_bibliography'))
            sec_authors = _normalize_person_dicts(sb.get('authors'))
            sec_title = str(sb.get('title') or sec.get('title') or '').strip()
            sec_short = str(sb.get('short_title') or '').strip()
            if sec_authors or sb.get('type') in ('chapter', 'poem', 'entry'):
                section_contribs.append({
                    'section': sec,
                    'title': sec_title,
                    'short_title': sec_short,
                    'authors': sec_authors,
                })
                all_people.extend(sec_authors)

    display_creator = (
        _format_people_display(roles['authors'][0])
        or (f"ed. {_format_people_display(roles['editors'][0])}" if roles['editors'][0] else '')
        or _format_people_display(roles['translators'][0])
        or ('' if ('authors' in wb or isinstance(edits.get((work['id'], 'contributors')), dict)) else str(work.get('author') or '').strip())
    )
    return {
        'work': work,
        'work_id': work['id'],
        'title': title,
        'short_title': short_title,
        'year': year,
        'edition': ed_raw if ed_norm else '',
        'edition_norm': ed_norm,
        'all_people': all_people,
        'display_creator': display_creator,
        'section_contribs': section_contribs,
    }


def _candidate_summary(profile: dict[str, Any]) -> dict[str, Any]:
    return {
        'work_id': profile['work_id'],
        'title': profile['title'],
        'author': profile['display_creator'],
        'year': profile['year'],
        'edition': profile['edition'],
    }


def _bibliographic_match_clause(
    clause: _ParsedCitationClause,
    profiles: Sequence[dict[str, Any]],
) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None, list[dict[str, Any]], str]:
    """Conservatively match one parsed citation clause against library works.

    Returns ``(outcome, profile_or_none, matched_section_or_none, candidates, reason)``
    where ``outcome`` is ``'matched' | 'uncertain' | 'not_in_library'``.
    """
    note_people = [*clause.authors, *clause.editors, *clause.translators]
    cited_title = clause.title.strip()
    cited_contrib = clause.contribution_title.strip()
    is_short = not clause.is_full_note

    if not cited_title and not cited_contrib and not note_people:
        return 'not_in_library', None, None, [], NOT_IN_LIBRARY_MESSAGE

    strong_matches: list[tuple[int, float, dict[str, Any], dict[str, Any] | None]] = []
    weak_matches: list[tuple[float, dict[str, Any], dict[str, Any] | None]] = []

    for prof in profiles:
        person_hit = bool(
            note_people
            and any(_person_matches_person(np, lp) for np in note_people for lp in prof['all_people'])
        )

        # Evaluate book title match
        t_strength, t_sim = (
            _title_match_strength(cited_title, prof['title'], short_title=prof['short_title'], is_short_note=is_short)
            if cited_title
            else ('none', 0.0)
        )

        # Evaluate section contribution match (especially for short notes citing only '"Contribution Title"')
        matched_sec: dict[str, Any] | None = None
        c_strength = 'none'
        c_sim = 0.0
        if cited_contrib:
            sec_hits: list[tuple[str, float, dict[str, Any]]] = []
            fuzzy_sec_hits: list[tuple[str, float, dict[str, Any]]] = []
            for sc in prof['section_contribs']:
                st, sim = _title_match_strength(
                    cited_contrib, sc['title'], short_title=sc['short_title'], is_short_note=is_short
                )
                if st in ('exact', 'shortened'):
                    sec_hits.append((st, sim, sc['section']))
                elif st == 'fuzzy':
                    fuzzy_sec_hits.append((st, sim, sc['section']))
            if len(sec_hits) == 1:
                c_strength, c_sim, matched_sec = sec_hits[0]
            elif not sec_hits and len(fuzzy_sec_hits) == 1:
                c_strength, c_sim, matched_sec = fuzzy_sec_hits[0]

        # Decide whether this work is a strong candidate, weak candidate, or non-match
        if t_strength in ('exact', 'shortened'):
            if person_hit or not note_people:
                tier_score = 3 if t_strength == 'exact' else 2
                strong_matches.append((tier_score, t_sim, prof, matched_sec))
            elif t_strength == 'exact' and len(_title_content_words(cited_title)) >= 3:
                # Distinctive exact book title (>= 3 content words) even if author has typo/wrong role
                strong_matches.append((1, t_sim, prof, matched_sec))
            else:
                weak_matches.append((t_sim, prof, matched_sec))
        elif t_strength == 'fuzzy':
            if person_hit:
                # Misspelled title with matching creator -> candidate discovery (title check will flag mismatch!)
                strong_matches.append((1, t_sim, prof, matched_sec))
            else:
                weak_matches.append((t_sim, prof, matched_sec))
        elif c_strength in ('exact', 'shortened') and not cited_title:
            # Short contribution note ("Morning Light") matching a recorded anthology essay
            if person_hit or not note_people:
                strong_matches.append((2, c_sim, prof, matched_sec))
            else:
                weak_matches.append((c_sim, prof, matched_sec))
        elif c_strength == 'fuzzy' and not cited_title:
            if person_hit:
                strong_matches.append((1, c_sim, prof, matched_sec))
            else:
                weak_matches.append((c_sim, prof, matched_sec))
        elif person_hit:
            if not cited_title and not cited_contrib:
                # Author-only citation without title (e.g. "Doe, 42.") — conservative: uncertain!
                weak_matches.append((0.5, prof, None))
            elif t_sim >= 0.82:
                # Very close spelling typo on title with matching author (e.g. "River and the Thred")
                strong_matches.append((1, t_sim, prof, matched_sec))
            elif t_strength == 'weak' or t_sim >= 0.50:
                # Partial title overlap with same author -> uncertain, not an error
                weak_matches.append((t_sim, prof, matched_sec))
            # Else: author matches, but cited_title is clearly a DIFFERENT book -> outside source!

    if len(strong_matches) == 1:
        _, _, prof, sec = strong_matches[0]
        return 'matched', prof, sec, [_candidate_summary(prof)], 'Matched uniquely via bibliographic details.'

    if len(strong_matches) > 1:
        # Check if one tier strictly dominates (e.g., exact title + author vs fuzzy title)
        max_tier = max(item[0] for item in strong_matches)
        top = [item for item in strong_matches if item[0] == max_tier]
        if len(top) == 1:
            _, _, prof, sec = top[0]
            return 'matched', prof, sec, [_candidate_summary(prof)], 'Matched uniquely via bibliographic details.'

        # Multiple copies/editions of the same work in the library:
        # Disambiguate ONLY if explicit year/edition (or Zotero CSL hint) uniquely selects one copy!
        disambig_attempts: list[tuple[str, str]] = []
        if clause.year or clause.edition_norm:
            disambig_attempts.append((clause.year, clause.edition_norm))
        if clause.edition_norm and clause.year:
            disambig_attempts.append(('', clause.edition_norm))
            disambig_attempts.append((clause.year, ''))
        if clause.csl_hint_year or clause.csl_hint_edition_norm:
            disambig_attempts.append((clause.csl_hint_year, clause.csl_hint_edition_norm))
            if clause.csl_hint_edition_norm:
                disambig_attempts.append(('', clause.csl_hint_edition_norm))
            if clause.csl_hint_year:
                disambig_attempts.append((clause.csl_hint_year, ''))

        for try_year, try_ed in disambig_attempts:
            if not try_year and not try_ed:
                continue
            narrowed = [
                item for item in top
                if (not try_year or item[2]['year'] == try_year)
                and (not try_ed or item[2]['edition_norm'] == try_ed)
            ]
            if len(narrowed) == 1:
                _, _, prof, sec = narrowed[0]
                return 'matched', prof, sec, [_candidate_summary(prof)], 'Matched uniquely by title, creator, and edition/year.'

        cands = [_candidate_summary(item[2]) for item in top[:MAX_CANDIDATES_SHOWN]]
        return (
            'uncertain',
            None,
            None,
            cands,
            'Multiple library copies match this note; could not determine which copy was cited.',
        )

    if weak_matches:
        weak_matches.sort(key=lambda item: item[0], reverse=True)
        cands = [_candidate_summary(item[1]) for item in weak_matches[:MAX_CANDIDATES_SHOWN]]
        if not cited_title and not cited_contrib:
            reason = 'Note names an author without a title; could not match conservatively to one library copy.'
        else:
            reason = 'Only a partial bibliographic match was found in your library; check whether this note cites a library copy.'
        return 'uncertain', None, None, cands, reason

    return 'not_in_library', None, None, [], NOT_IN_LIBRARY_MESSAGE


# ---------------------------------------------------------------------------
# Field-by-field comparison: author, title, year, edition (vs format)
# ---------------------------------------------------------------------------


def _compare_author_field(
    clause: _ParsedCitationClause,
    lib_bib: dict[str, Any],
    *,
    short_label: str,
) -> dict[str, Any]:
    note_authors = clause.authors
    note_editors = clause.editors
    note_translators = clause.translators
    has_any_note_person = bool(note_authors or note_editors or note_translators)

    lib_authors = lib_bib['authors']
    lib_authors_status = lib_bib['authors_status']
    lib_editors = lib_bib['editors']
    lib_editors_status = lib_bib['editors_status']
    lib_translators = lib_bib['translators']
    lib_translators_status = lib_bib['translators_status']
    is_contribution = lib_bib['is_contribution']
    is_edited_volume = lib_bib['is_edited_volume']

    def _note_credit_display() -> str:
        parts: list[str] = []
        if note_authors:
            suffix = ' et al.' if clause.has_et_al and len(note_authors) == 1 else ''
            parts.append(', '.join(note_authors) + suffix)
        if note_editors:
            ed_tag = 'eds.' if len(note_editors) > 1 else 'ed.'
            parts.append(f'{", ".join(note_editors)} ({ed_tag})')
        if note_translators:
            parts.append(f'{", ".join(note_translators)} (trans.)')
        return '; '.join(parts)

    def _lib_credit_display() -> str:
        parts: list[str] = []
        if lib_authors:
            parts.append(_format_people_display(lib_authors))
        if lib_editors:
            parts.append(f'ed. {_format_people_display(lib_editors)}')
        if lib_translators:
            parts.append(f'trans. {_format_people_display(lib_translators)}')
        return '; '.join(parts)

    if not has_any_note_person:
        primary_status = (
            lib_authors_status if lib_authors else (lib_editors_status if lib_editors else lib_translators_status)
        )
        return {
            'field': 'author',
            'status': 'not_stated_in_note',
            'note_value': '',
            'library_value': _lib_credit_display(),
            'library_metadata_status': primary_status,
            'library_metadata_label': _meta_status_label(primary_status),
            'message': f'{short_label} does not state an author.',
        }

    note_disp = _note_credit_display()
    lib_disp = _lib_credit_display()

    def _combine_meta_statuses(statuses: Sequence[str]) -> str:
        clean = [s for s in statuses if s]
        if not clean or any(s == 'unknown' for s in clean):
            return 'unknown'
        if all(s == 'verified' for s in clean):
            return 'verified'
        return 'recorded_unverified'

    def _check_secondary_roles(
        *,
        primary_status: str,
        check_editors: bool,
        check_translators: bool,
    ) -> tuple[dict[str, Any] | None, str]:
        """Verify every explicitly stated editor/translator credit and fold its verification status."""
        checked_statuses = [primary_status]
        unrecorded_roles: list[str] = []

        if check_editors and note_editors:
            if lib_editors:
                if not _people_list_matches(
                    note_editors, lib_editors, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
                ):
                    ed_phrase = _meta_inline_phrase(lib_editors_status)
                    return (
                        {
                            'field': 'author',
                            'status': 'mismatch',
                            'note_value': note_disp,
                            'library_value': lib_disp,
                            'library_metadata_status': lib_editors_status,
                            'library_metadata_label': _meta_status_label(lib_editors_status),
                            'message': (
                                f'{short_label} names {", ".join(note_editors)} as editor; '
                                f'the library records {_format_people_display(lib_editors)} ({ed_phrase}).'
                            ),
                        },
                        lib_editors_status,
                    )
                checked_statuses.append(lib_editors_status)
            else:
                unrecorded_roles.append(f'editor ({", ".join(note_editors)})')

        if check_translators and note_translators:
            if lib_translators:
                if not _people_list_matches(
                    note_translators, lib_translators, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
                ):
                    tr_phrase = _meta_inline_phrase(lib_translators_status)
                    return (
                        {
                            'field': 'author',
                            'status': 'mismatch',
                            'note_value': note_disp,
                            'library_value': lib_disp,
                            'library_metadata_status': lib_translators_status,
                            'library_metadata_label': _meta_status_label(lib_translators_status),
                            'message': (
                                f'{short_label} names {", ".join(note_translators)} as translator; '
                                f'the library records {_format_people_display(lib_translators)} ({tr_phrase}).'
                            ),
                        },
                        lib_translators_status,
                    )
                checked_statuses.append(lib_translators_status)
            else:
                unrecorded_roles.append(f'translator ({", ".join(note_translators)})')

        if unrecorded_roles:
            return (
                {
                    'field': 'author',
                    'status': 'unknown_in_library',
                    'note_value': note_disp,
                    'library_value': lib_disp,
                    'library_metadata_status': 'unknown',
                    'library_metadata_label': _meta_status_label('unknown'),
                    'message': (
                        f'{short_label} names {" and ".join(unrecorded_roles)}, '
                        f'which is not recorded for this copy in your library.'
                    ),
                },
                'unknown',
            )

        return None, _combine_meta_statuses(checked_statuses)

    # Case 1: Contribution inside an edited/multi-author volume (or component with withheld single credit)
    if is_contribution:
        credit_withheld_reason = str(lib_bib.get('credit_withheld_reason') or '')
        if lib_authors:
            lib_auth_str = _format_people_display(lib_authors)
            lib_ed_str = _format_people_display(lib_editors)
            contrib_label = (
                f' (“{lib_bib["contribution_title"]}”)'
                if lib_bib.get('contribution_title')
                else ''
            )
            meta_phrase = _meta_inline_phrase(lib_authors_status)

            # Trap: Note credited volume editor as author (or cited edited volume without contribution author)
            if not note_authors and note_editors and _any_person_matches(note_editors, lib_editors):
                return {
                    'field': 'author',
                    'status': 'mismatch',
                    'note_value': note_disp,
                    'library_value': lib_disp,
                    'library_metadata_status': lib_authors_status,
                    'library_metadata_label': _meta_status_label(lib_authors_status),
                    'message': (
                        f'{short_label} credits {note_disp} only, without naming the contribution author; '
                        f'the quoted contribution{contrib_label} is by {lib_auth_str} ({meta_phrase}).'
                    ),
                }
            if note_authors and lib_editors and _any_person_matches(note_authors, lib_editors) and not _people_list_matches(
                note_authors, lib_authors, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
            ):
                return {
                    'field': 'author',
                    'status': 'mismatch',
                    'note_value': note_disp,
                    'library_value': lib_disp,
                    'library_metadata_status': lib_authors_status,
                    'library_metadata_label': _meta_status_label(lib_authors_status),
                    'message': (
                        f'{short_label} lists {", ".join(note_authors)} as author, but {", ".join(note_authors)} is volume editor; '
                        f'the quoted contribution{contrib_label} is by {lib_auth_str} '
                        f'(edited by {lib_ed_str}; {meta_phrase}).'
                    ),
                }
            if note_authors and _people_list_matches(
                note_authors, lib_authors, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
            ):
                sec_err, combined_status = _check_secondary_roles(
                    primary_status=lib_authors_status,
                    check_editors=True,
                    check_translators=True,
                )
                if sec_err is not None:
                    return sec_err
                combined_phrase = _meta_inline_phrase(combined_status)
                return {
                    'field': 'author',
                    'status': 'match',
                    'note_value': note_disp,
                    'library_value': lib_disp,
                    'library_metadata_status': combined_status,
                    'library_metadata_label': _meta_status_label(combined_status),
                    'message': (
                        f'{short_label} matches contributor {lib_auth_str} ({combined_phrase}).'
                    ),
                }
            return {
                'field': 'author',
                'status': 'mismatch',
                'note_value': note_disp,
                'library_value': lib_disp,
                'library_metadata_status': lib_authors_status,
                'library_metadata_label': _meta_status_label(lib_authors_status),
                'message': (
                    f'{short_label} names {note_disp}; the quoted contribution{contrib_label} '
                    f'is by {lib_auth_str} ({meta_phrase}).'
                ),
            }

        # Single contributor credit was explicitly withheld (mixed selection or quotation/Scripture segment)
        if credit_withheld_reason:
            return {
                'field': 'author',
                'status': 'unknown_in_library',
                'note_value': note_disp,
                'library_value': 'Single author credit withheld across component boundary',
                'library_metadata_status': 'unknown',
                'library_metadata_label': _meta_status_label('unknown'),
                'message': f'{short_label} names {note_disp}; {credit_withheld_reason}',
            }

        # Contribution author is NOT yet recorded in library, only volume editors exist:
        if lib_editors:
            lib_ed_str = _format_people_display(lib_editors)
            ed_phrase = _meta_inline_phrase(lib_editors_status)
            if note_authors and _any_person_matches(note_authors, lib_editors):
                return {
                    'field': 'author',
                    'status': 'mismatch',
                    'note_value': note_disp,
                    'library_value': lib_disp,
                    'library_metadata_status': lib_editors_status,
                    'library_metadata_label': _meta_status_label(lib_editors_status),
                    'message': (
                        f'{short_label} lists {", ".join(note_authors)} as author, '
                        f'but {lib_ed_str} is recorded as volume editor '
                        f'(contribution author is not yet recorded in your library; {ed_phrase}).'
                    ),
                }
            if note_editors and not _people_list_matches(
                note_editors, lib_editors, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
            ):
                return {
                    'field': 'author',
                    'status': 'mismatch',
                    'note_value': note_disp,
                    'library_value': lib_disp,
                    'library_metadata_status': lib_editors_status,
                    'library_metadata_label': _meta_status_label(lib_editors_status),
                    'message': (
                        f'{short_label} names {", ".join(note_editors)} as volume editor; '
                        f'the library records {lib_ed_str} ({ed_phrase}).'
                    ),
                }
            if note_translators and lib_translators and not _people_list_matches(
                note_translators, lib_translators, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
            ):
                tr_phrase = _meta_inline_phrase(lib_translators_status)
                return {
                    'field': 'author',
                    'status': 'mismatch',
                    'note_value': note_disp,
                    'library_value': lib_disp,
                    'library_metadata_status': lib_translators_status,
                    'library_metadata_label': _meta_status_label(lib_translators_status),
                    'message': (
                        f'{short_label} names {", ".join(note_translators)} as translator; '
                        f'the library records {_format_people_display(lib_translators)} ({tr_phrase}).'
                    ),
                }
            # Author named a distinct contributor while citing the edited volume properly -> don't falsely error
            return {
                'field': 'author',
                'status': 'unknown_in_library',
                'note_value': note_disp,
                'library_value': f'Contribution author not recorded (volume {lib_disp})',
                'library_metadata_status': 'unknown',
                'library_metadata_label': _meta_status_label('unknown'),
                'message': (
                    f'{short_label} names {note_disp}; this contribution’s author is not yet recorded '
                    f'in your library (volume edited by {lib_ed_str}; {ed_phrase}).'
                ),
            }

    # Case 2: Whole edited volume (library records editors, no book-level authors)
    if is_edited_volume:
        lib_ed_str = _format_people_display(lib_editors)
        ed_phrase = _meta_inline_phrase(lib_editors_status)
        if not note_authors and note_editors and _people_list_matches(
            note_editors, lib_editors, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
        ):
            sec_err, combined_status = _check_secondary_roles(
                primary_status=lib_editors_status,
                check_editors=False,
                check_translators=True,
            )
            if sec_err is not None:
                return sec_err
            combined_phrase = _meta_inline_phrase(combined_status)
            return {
                'field': 'author',
                'status': 'match',
                'note_value': note_disp,
                'library_value': lib_disp,
                'library_metadata_status': combined_status,
                'library_metadata_label': _meta_status_label(combined_status),
                'message': f'{short_label} matches editor {lib_ed_str} ({combined_phrase}).',
            }
        if note_authors and _any_person_matches(note_authors, lib_editors):
            return {
                'field': 'author',
                'status': 'mismatch',
                'note_value': note_disp,
                'library_value': lib_disp,
                'library_metadata_status': lib_editors_status,
                'library_metadata_label': _meta_status_label(lib_editors_status),
                'message': (
                    f'{short_label} lists {", ".join(note_authors)} as author, '
                    f'but {lib_ed_str} is recorded as editor of “{lib_bib["title"]}” ({ed_phrase}).'
                ),
            }
        if note_authors and clause.citation_kind == 'contribution':
            # Contribution note in edited volume whose section wasn't individually cataloged
            if note_editors and not _people_list_matches(
                note_editors, lib_editors, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
            ):
                return {
                    'field': 'author',
                    'status': 'mismatch',
                    'note_value': note_disp,
                    'library_value': lib_disp,
                    'library_metadata_status': lib_editors_status,
                    'library_metadata_label': _meta_status_label(lib_editors_status),
                    'message': (
                        f'{short_label} names {", ".join(note_editors)} as volume editor; '
                        f'the library records {lib_ed_str} ({ed_phrase}).'
                    ),
                }
            if note_translators and lib_translators and not _people_list_matches(
                note_translators, lib_translators, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
            ):
                tr_phrase = _meta_inline_phrase(lib_translators_status)
                return {
                    'field': 'author',
                    'status': 'mismatch',
                    'note_value': note_disp,
                    'library_value': lib_disp,
                    'library_metadata_status': lib_translators_status,
                    'library_metadata_label': _meta_status_label(lib_translators_status),
                    'message': (
                        f'{short_label} names {", ".join(note_translators)} as translator; '
                        f'the library records {_format_people_display(lib_translators)} ({tr_phrase}).'
                    ),
                }
            return {
                'field': 'author',
                'status': 'unknown_in_library',
                'note_value': note_disp,
                'library_value': f'Contribution author not recorded (volume {lib_disp})',
                'library_metadata_status': 'unknown',
                'library_metadata_label': _meta_status_label('unknown'),
                'message': (
                    f'{short_label} cites a contribution by {", ".join(note_authors)}; '
                    f'individual contribution authors are not yet recorded for “{lib_bib["title"]}” '
                    f'(edited by {lib_ed_str}; {ed_phrase}).'
                ),
            }
        return {
            'field': 'author',
            'status': 'mismatch',
            'note_value': note_disp,
            'library_value': lib_disp,
            'library_metadata_status': lib_editors_status,
            'library_metadata_label': _meta_status_label(lib_editors_status),
            'message': (
                f'{short_label} names {note_disp}; the library records {lib_ed_str} as editor ({ed_phrase}).'
            ),
        }

    # Case 3: Standard authored book
    if lib_authors:
        lib_auth_str = _format_people_display(lib_authors)
        auth_phrase = _meta_inline_phrase(lib_authors_status)

        # Trap: Note listed translator or editor as author instead of actual author
        if note_authors and lib_translators and _any_person_matches(note_authors, lib_translators) and not _people_list_matches(
            note_authors, lib_authors, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
        ):
            return {
                'field': 'author',
                'status': 'mismatch',
                'note_value': note_disp,
                'library_value': lib_disp,
                'library_metadata_status': lib_authors_status,
                'library_metadata_label': _meta_status_label(lib_authors_status),
                'message': (
                    f'{short_label} lists {", ".join(note_authors)} as author, '
                    f'but {", ".join(note_authors)} is recorded as translator '
                    f'(author is {lib_auth_str}; {auth_phrase}).'
                ),
            }
        if note_authors and lib_editors and _any_person_matches(note_authors, lib_editors) and not _people_list_matches(
            note_authors, lib_authors, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
        ):
            return {
                'field': 'author',
                'status': 'mismatch',
                'note_value': note_disp,
                'library_value': lib_disp,
                'library_metadata_status': lib_authors_status,
                'library_metadata_label': _meta_status_label(lib_authors_status),
                'message': (
                    f'{short_label} lists {", ".join(note_authors)} as author, '
                    f'but {", ".join(note_authors)} is recorded as editor '
                    f'(author is {lib_auth_str}; {auth_phrase}).'
                ),
            }
        if note_authors and _people_list_matches(
            note_authors, lib_authors, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
        ):
            sec_err, combined_status = _check_secondary_roles(
                primary_status=lib_authors_status,
                check_editors=True,
                check_translators=True,
            )
            if sec_err is not None:
                return sec_err
            combined_phrase = _meta_inline_phrase(combined_status)
            return {
                'field': 'author',
                'status': 'match',
                'note_value': note_disp,
                'library_value': lib_disp,
                'library_metadata_status': combined_status,
                'library_metadata_label': _meta_status_label(combined_status),
                'message': f'{short_label} matches author {lib_auth_str} ({combined_phrase}).',
            }
        return {
            'field': 'author',
            'status': 'mismatch',
            'note_value': note_disp,
            'library_value': lib_disp,
            'library_metadata_status': lib_authors_status,
            'library_metadata_label': _meta_status_label(lib_authors_status),
            'message': f'{short_label} names {note_disp}; the library records {lib_auth_str} ({auth_phrase}).',
        }

    # Case 4: Translator-only work
    if lib_translators:
        lib_tr_str = _format_people_display(lib_translators)
        tr_phrase = _meta_inline_phrase(lib_translators_status)
        if not note_authors and note_translators and _people_list_matches(
            note_translators, lib_translators, has_et_al=clause.has_et_al, is_full_note=clause.is_full_note
        ):
            sec_err, combined_status = _check_secondary_roles(
                primary_status=lib_translators_status,
                check_editors=True,
                check_translators=False,
            )
            if sec_err is not None:
                return sec_err
            combined_phrase = _meta_inline_phrase(combined_status)
            return {
                'field': 'author',
                'status': 'match',
                'note_value': note_disp,
                'library_value': lib_disp,
                'library_metadata_status': combined_status,
                'library_metadata_label': _meta_status_label(combined_status),
                'message': f'{short_label} matches translator {lib_tr_str} ({combined_phrase}).',
            }
        if note_authors and _any_person_matches(note_authors, lib_translators):
            return {
                'field': 'author',
                'status': 'mismatch',
                'note_value': note_disp,
                'library_value': lib_disp,
                'library_metadata_status': lib_translators_status,
                'library_metadata_label': _meta_status_label(lib_translators_status),
                'message': (
                    f'{short_label} lists {", ".join(note_authors)} as author, '
                    f'but {lib_tr_str} is recorded as translator ({tr_phrase}).'
                ),
            }

    return {
        'field': 'author',
        'status': 'unknown_in_library',
        'note_value': note_disp,
        'library_value': '',
        'library_metadata_status': 'unknown',
        'library_metadata_label': _meta_status_label('unknown'),
        'message': f'{short_label} names {note_disp}; no author or editor is recorded for this copy in your library.',
    }


def _compare_title_field(
    clause: _ParsedCitationClause,
    lib_bib: dict[str, Any],
    *,
    short_label: str,
) -> dict[str, Any]:
    note_title = clause.title.strip()
    note_contrib = clause.contribution_title.strip()
    lib_title = lib_bib['title']
    lib_short = lib_bib['short_title']
    lib_title_status = lib_bib['title_status']
    lib_contrib = lib_bib['contribution_title']
    lib_contrib_short = lib_bib['contribution_short_title']
    lib_contrib_status = lib_bib['contribution_title_status']
    is_short = not clause.is_full_note

    if not note_title and not note_contrib:
        return {
            'field': 'title',
            'status': 'not_stated_in_note',
            'note_value': '',
            'library_value': lib_title,
            'library_metadata_status': lib_title_status,
            'library_metadata_label': _meta_status_label(lib_title_status),
            'message': f'{short_label} does not state a title.',
        }

    # Short contribution note citing only the contribution title ("Morning Light")
    if note_contrib and not note_title:
        if not lib_contrib:
            return {
                'field': 'title',
                'status': 'unknown_in_library',
                'note_value': f'“{note_contrib}”',
                'library_value': lib_title,
                'library_metadata_status': 'unknown',
                'library_metadata_label': _meta_status_label('unknown'),
                'message': (
                    f'{short_label} cites contribution “{note_contrib}”; '
                    f'no individual contribution title is recorded for this copy.'
                ),
            }
        c_str, _ = _title_match_strength(note_contrib, lib_contrib, short_title=lib_contrib_short, is_short_note=True)
        c_phrase = _meta_inline_phrase(lib_contrib_status)
        if c_str in ('exact', 'shortened'):
            return {
                'field': 'title',
                'status': 'match',
                'note_value': f'“{note_contrib}”',
                'library_value': f'“{lib_contrib}” in {lib_title}',
                'library_metadata_status': lib_contrib_status,
                'library_metadata_label': _meta_status_label(lib_contrib_status),
                'message': f'{short_label} matches contribution title “{lib_contrib}” ({c_phrase}).',
            }
        return {
            'field': 'title',
            'status': 'mismatch',
            'note_value': f'“{note_contrib}”',
            'library_value': f'“{lib_contrib}”',
            'library_metadata_status': lib_contrib_status,
            'library_metadata_label': _meta_status_label(lib_contrib_status),
            'message': f'{short_label} cites “{note_contrib}”; the library records “{lib_contrib}” ({c_phrase}).',
        }

    if not lib_title:
        return {
            'field': 'title',
            'status': 'unknown_in_library',
            'note_value': note_title,
            'library_value': '',
            'library_metadata_status': 'unknown',
            'library_metadata_label': _meta_status_label('unknown'),
            'message': f'{short_label} cites “{note_title}”; no title is recorded for this copy in your library.',
        }

    t_strength, _ = _title_match_strength(note_title, lib_title, short_title=lib_short, is_short_note=is_short)
    t_phrase = _meta_inline_phrase(lib_title_status)

    if t_strength not in ('exact', 'shortened'):
        return {
            'field': 'title',
            'status': 'mismatch',
            'note_value': note_title,
            'library_value': lib_title,
            'library_metadata_status': lib_title_status,
            'library_metadata_label': _meta_status_label(lib_title_status),
            'message': f'{short_label} cites “{note_title}”; the library records “{lib_title}” ({t_phrase}).',
        }

    # Container title matched; if both note and library also have a contribution title, compare it too!
    if note_contrib and lib_contrib:
        c_str, _ = _title_match_strength(note_contrib, lib_contrib, short_title=lib_contrib_short, is_short_note=is_short)
        c_phrase = _meta_inline_phrase(lib_contrib_status)
        if c_str not in ('exact', 'shortened'):
            return {
                'field': 'title',
                'status': 'mismatch',
                'note_value': f'“{note_contrib}” in {note_title}',
                'library_value': f'“{lib_contrib}” in {lib_title}',
                'library_metadata_status': lib_contrib_status,
                'library_metadata_label': _meta_status_label(lib_contrib_status),
                'message': (
                    f'{short_label} cites contribution “{note_contrib}”; '
                    f'the library records “{lib_contrib}” ({c_phrase}).'
                ),
            }
        combined_status = (
            'verified'
            if lib_title_status == 'verified' and lib_contrib_status == 'verified'
            else 'recorded_unverified'
        )
        return {
            'field': 'title',
            'status': 'match',
            'note_value': f'“{note_contrib}” in {note_title}',
            'library_value': f'“{lib_contrib}” in {lib_title}',
            'library_metadata_status': combined_status,
            'library_metadata_label': _meta_status_label(combined_status),
            'message': (
                f'{short_label} matches “{lib_contrib}” in “{lib_title}” '
                f'({_meta_inline_phrase(combined_status)}).'
            ),
        }

    return {
        'field': 'title',
        'status': 'match',
        'note_value': note_title,
        'library_value': lib_title,
        'library_metadata_status': lib_title_status,
        'library_metadata_label': _meta_status_label(lib_title_status),
        'message': f'{short_label} matches title “{lib_title}” ({t_phrase}).',
    }


def _compare_year_field(
    clause: _ParsedCitationClause,
    lib_bib: dict[str, Any],
    *,
    short_label: str,
    copy_phrase: str,
) -> dict[str, Any]:
    note_year = clause.year
    lib_year = lib_bib['year']
    lib_year_status = lib_bib['year_status']

    if not note_year:
        return {
            'field': 'year',
            'status': 'not_stated_in_note',
            'note_value': '',
            'library_value': lib_year,
            'library_metadata_status': lib_year_status,
            'library_metadata_label': _meta_status_label(lib_year_status),
            'message': f'{short_label} does not state a publication year.',
        }

    if not lib_year:
        return {
            'field': 'year',
            'status': 'unknown_in_library',
            'note_value': note_year,
            'library_value': '',
            'library_metadata_status': 'unknown',
            'library_metadata_label': _meta_status_label('unknown'),
            'message': f'{short_label} says {note_year}; no publication year is recorded for {copy_phrase}.',
        }

    y_phrase = _meta_inline_phrase(lib_year_status)
    if note_year == lib_year:
        return {
            'field': 'year',
            'status': 'match',
            'note_value': note_year,
            'library_value': lib_year,
            'library_metadata_status': lib_year_status,
            'library_metadata_label': _meta_status_label(lib_year_status),
            'message': f'{short_label} matches publication year {lib_year} ({y_phrase}).',
        }

    ed_context = f'the {lib_bib["edition"]}, {lib_year}' if lib_bib.get('edition') else lib_year
    verb = 'is' if lib_year_status == 'verified' else 'is recorded as'
    return {
        'field': 'year',
        'status': 'mismatch',
        'note_value': note_year,
        'library_value': lib_year,
        'library_metadata_status': lib_year_status,
        'library_metadata_label': _meta_status_label(lib_year_status),
        'message': f'{short_label} says {note_year}; {copy_phrase} {verb} {ed_context} ({y_phrase}).',
    }


def _compare_edition_field(
    clause: _ParsedCitationClause,
    lib_bib: dict[str, Any],
    *,
    short_label: str,
    copy_phrase: str,
) -> dict[str, Any]:
    note_ed_raw = clause.edition_raw
    note_ed_norm = clause.edition_norm
    note_formats = clause.formats
    lib_ed_raw = lib_bib['edition']
    lib_ed_norm = lib_bib['edition_norm']
    lib_ed_status = lib_bib['edition_status']
    lib_formats = lib_bib['formats']

    # Helper to check whether only format differs (never an edition error!)
    def _has_format_difference() -> bool:
        if not note_formats:
            return False
        if not lib_formats:
            return True
        nf = {_fold(x) for x in note_formats}
        lf = {_fold(x) for x in lib_formats}
        return nf != lf

    # Case 1: Both note and library state a substantive edition
    if note_ed_norm and lib_ed_norm:
        ed_phrase = _meta_inline_phrase(lib_ed_status)
        if note_ed_norm == lib_ed_norm:
            fmt_note = (
                f' (format difference {", ".join(note_formats)} vs. {", ".join(lib_formats)} is not an edition error)'
                if _has_format_difference() and lib_formats
                else ''
            )
            return {
                'field': 'edition',
                'status': 'match',
                'note_value': note_ed_raw,
                'library_value': lib_ed_raw,
                'library_metadata_status': lib_ed_status,
                'library_metadata_label': _meta_status_label(lib_ed_status),
                'message': f'{short_label} matches {lib_ed_raw} ({ed_phrase}){fmt_note}.',
            }
        verb = 'is' if lib_ed_status == 'verified' else 'is recorded as'
        return {
            'field': 'edition',
            'status': 'mismatch',
            'note_value': note_ed_raw,
            'library_value': lib_ed_raw,
            'library_metadata_status': lib_ed_status,
            'library_metadata_label': _meta_status_label(lib_ed_status),
            'message': f'{short_label} cites {note_ed_raw}; {copy_phrase} {verb} the {lib_ed_raw} ({ed_phrase}).',
        }

    # Case 2: Note omits substantive edition, library records a non-first or first edition
    if not note_ed_norm and lib_ed_norm:
        ed_phrase = _meta_inline_phrase(lib_ed_status)
        if _has_format_difference():
            # Format difference alone is never an edition error; still check if a full note omitted a non-first edition
            if not _is_first_edition_norm(lib_ed_norm) and clause.is_full_note:
                verb = 'is' if lib_ed_status == 'verified' else 'is recorded as'
                return {
                    'field': 'edition',
                    'status': 'mismatch',
                    'note_value': '(omitted)',
                    'library_value': lib_ed_raw,
                    'library_metadata_status': lib_ed_status,
                    'library_metadata_label': _meta_status_label(lib_ed_status),
                    'message': (
                        f'{short_label} omits an edition statement; {copy_phrase} {verb} '
                        f'the {lib_ed_raw} ({ed_phrase}). '
                        f'Format difference ({", ".join(note_formats)}) is not counted as an edition error.'
                    ),
                }
            return {
                'field': 'edition',
                'status': 'format_only_difference',
                'note_value': ', '.join(note_formats),
                'library_value': lib_ed_raw,
                'library_metadata_status': lib_ed_status,
                'library_metadata_label': _meta_status_label(lib_ed_status),
                'message': (
                    f'Book format difference only ({", ".join(note_formats)}'
                    + (f' vs. {", ".join(lib_formats)}' if lib_formats else '')
                    + '); format differences alone are not edition errors.'
                ),
            }
        if not clause.is_full_note:
            # Short note: omitting edition is standard
            return {
                'field': 'edition',
                'status': 'not_stated_in_note',
                'note_value': '',
                'library_value': lib_ed_raw,
                'library_metadata_status': lib_ed_status,
                'library_metadata_label': _meta_status_label(lib_ed_status),
                'message': f'{short_label} is a shortened note and omits edition ({lib_ed_raw}; {ed_phrase}).',
            }
        if _is_first_edition_norm(lib_ed_norm):
            # Standard Chicago omits "1st ed." in full notes
            return {
                'field': 'edition',
                'status': 'match',
                'note_value': '',
                'library_value': lib_ed_raw,
                'library_metadata_status': lib_ed_status,
                'library_metadata_label': _meta_status_label(lib_ed_status),
                'message': f'{short_label} omits “1st ed.”, consistent with {lib_ed_raw} ({ed_phrase}).',
            }
        verb = 'is' if lib_ed_status == 'verified' else 'is recorded as'
        return {
            'field': 'edition',
            'status': 'mismatch',
            'note_value': '(omitted)',
            'library_value': lib_ed_raw,
            'library_metadata_status': lib_ed_status,
            'library_metadata_label': _meta_status_label(lib_ed_status),
            'message': (
                f'{short_label} omits an edition statement; {copy_phrase} {verb} '
                f'the {lib_ed_raw} ({ed_phrase}).'
            ),
        }

    # Case 3: Note states a substantive edition, library has no recorded edition
    if note_ed_norm and not lib_ed_norm:
        return {
            'field': 'edition',
            'status': 'unknown_in_library',
            'note_value': note_ed_raw,
            'library_value': '',
            'library_metadata_status': 'unknown',
            'library_metadata_label': _meta_status_label('unknown'),
            'message': f'{short_label} cites {note_ed_raw}; no edition is recorded for {copy_phrase}.',
        }

    # Case 4: Neither states a substantive edition; check format-only difference
    if _has_format_difference():
        return {
            'field': 'edition',
            'status': 'format_only_difference',
            'note_value': ', '.join(note_formats),
            'library_value': ', '.join(lib_formats),
            'library_metadata_status': 'unknown',
            'library_metadata_label': _meta_status_label('unknown'),
            'message': (
                f'Book format difference only ({", ".join(note_formats)}'
                + (f' vs. {", ".join(lib_formats)}' if lib_formats else '')
                + '); format differences alone are not edition errors.'
            ),
        }

    return {
        'field': 'edition',
        'status': 'not_stated_in_note',
        'note_value': '',
        'library_value': '',
        'library_metadata_status': 'unknown',
        'library_metadata_label': _meta_status_label('unknown'),
        'message': f'No edition statement in {short_label} or library record.',
    }


def _apply_csl_conflict_overlay(
    comparisons: list[dict[str, Any]],
    clause: _ParsedCitationClause,
    *,
    short_label: str,
) -> list[dict[str, Any]]:
    """Surface any disagreement between visibly displayed Zotero text and hidden CSL itemData."""
    if not clause.csl_conflicts:
        return comparisons
    updated: list[dict[str, Any]] = []
    for fc in comparisons:
        field_name = fc['field']
        if field_name not in clause.csl_conflicts:
            updated.append(fc)
            continue
        vis_val, csl_val = clause.csl_conflicts[field_name]
        fc_copy = dict(fc)
        if fc_copy['status'] == 'mismatch':
            fc_copy['message'] = (
                f'{fc_copy["message"]} Displayed text (“{vis_val}”) also disagrees with hidden Zotero CSL data (“{csl_val}”).'
            )
        else:
            fc_copy['status'] = 'mismatch'
            fc_copy['note_value'] = fc_copy['note_value'] or vis_val
            fc_copy['message'] = (
                f'{short_label} displays {field_name} “{vis_val}”, which disagrees with hidden Zotero CSL data '
                f'(“{csl_val}”); refreshing Zotero fields could overwrite the visible note.'
            )
        updated.append(fc_copy)
    return updated


def _compare_clause_against_lib_bib(
    clause: _ParsedCitationClause,
    lib_bib: dict[str, Any],
    *,
    short_label: str,
    copy_phrase: str,
) -> list[dict[str, Any]]:
    """Compare all four bibliographic facts for one parsed clause against a resolved library copy."""
    raw = [
        _compare_author_field(clause, lib_bib, short_label=short_label),
        _compare_title_field(clause, lib_bib, short_label=short_label),
        _compare_year_field(clause, lib_bib, short_label=short_label, copy_phrase=copy_phrase),
        _compare_edition_field(clause, lib_bib, short_label=short_label, copy_phrase=copy_phrase),
    ]
    return _apply_csl_conflict_overlay(raw, clause, short_label=short_label)


_FIELD_STATUS_PRIORITY: dict[str, int] = {
    'mismatch': 0,
    'unknown_in_library': 1,
    'match': 2,
    'format_only_difference': 3,
    'not_stated_in_note': 4,
}

_META_STATUS_PRIORITY: dict[str, int] = {
    'unknown': 0,
    'recorded_unverified': 1,
    'verified': 2,
}


def _merge_clause_comparisons(
    clause_comparison_sets: Sequence[list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Merge per-clause comparison lists for the same library work, keeping worst status per field."""
    if not clause_comparison_sets:
        return []
    if len(clause_comparison_sets) == 1:
        return clause_comparison_sets[0]
    field_order = [fc['field'] for fc in clause_comparison_sets[0]]
    merged: list[dict[str, Any]] = []
    for fname in field_order:
        candidates = [
            fc
            for comp_set in clause_comparison_sets
            for fc in comp_set
            if fc['field'] == fname
        ]
        if not candidates:
            continue
        candidates.sort(
            key=lambda fc: (
                _FIELD_STATUS_PRIORITY.get(fc['status'], 99),
                _META_STATUS_PRIORITY.get(str(fc.get('library_metadata_status') or 'unknown'), 99),
            )
        )
        merged.append(candidates[0])
    return merged


def _build_plain_mismatch_summary(
    *,
    short_label: str,
    copy_phrase: str,
    comparisons: Sequence[dict[str, Any]],
    lib_bib: dict[str, Any],
) -> str:
    """Compose a concise, listenable plain-language summary of bibliographic discrepancies."""
    by_field = {c['field']: c for c in comparisons}
    mismatches = [c for c in comparisons if c['status'] == 'mismatch']
    parts: list[str] = []

    # Combine year + edition naturally when neither carries an extra CSL disagreement note
    year_c = by_field.get('year')
    ed_c = by_field.get('edition')
    if (
        year_c is not None
        and year_c['status'] == 'mismatch'
        and ed_c is not None
        and ed_c['status'] == 'mismatch'
        and 'Zotero CSL' not in year_c['message']
        and 'Zotero CSL' not in ed_c['message']
        and lib_bib.get('edition')
        and lib_bib.get('year')
    ):
        both_verified = (
            year_c['library_metadata_status'] == 'verified'
            and ed_c['library_metadata_status'] == 'verified'
        )
        status_phrase = 'verified' if both_verified else 'recorded, not yet verified'
        verb = 'is' if both_verified else 'is recorded as'
        note_desc = (
            f'{ed_c["note_value"]}, {year_c["note_value"]}'
            if ed_c['note_value'] and ed_c['note_value'] != '(omitted)'
            else year_c['note_value']
        )
        parts.append(
            f'{short_label} says {note_desc}; {copy_phrase} {verb} '
            f'the {lib_bib["edition"]}, {lib_bib["year"]} ({status_phrase}).'
        )
        handled = {'year', 'edition'}
    else:
        handled = set()

    for comp in mismatches:
        if comp['field'] in handled:
            continue
        parts.append(comp['message'])

    return ' '.join(parts)


# ---------------------------------------------------------------------------
# Acknowledgment binding & auto-expiration (shared with pre-submission acks)
# ---------------------------------------------------------------------------


def _compute_footnote_target_sha256(
    *,
    note_type: str,
    note_id: str,
    note_sha256: str,
    status: str,
    matched_work_id: str,
    matched_section_id: str,
    field_comparisons: Sequence[dict[str, Any]],
    candidates: Sequence[dict[str, Any]],
) -> str:
    payload = {
        'note_type': note_type,
        'note_id': note_id,
        'note_sha256': note_sha256,
        'status': status,
        'matched_work_id': matched_work_id,
        'matched_section_id': matched_section_id,
        'field_comparisons': [
            {
                'field': fc['field'],
                'status': fc['status'],
                'note_value': fc['note_value'],
                'library_value': fc['library_value'],
                'library_metadata_status': fc['library_metadata_status'],
            }
            for fc in field_comparisons
        ],
        'candidates': [
            {
                'work_id': str(c.get('work_id') or ''),
                'title': str(c.get('title') or ''),
                'author': str(c.get('author') or ''),
                'year': str(c.get('year') or ''),
                'edition': str(c.get('edition') or ''),
            }
            for c in candidates
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _attach_footnote_ack(
    item: dict[str, Any],
    acks: Sequence[dict[str, Any]],
) -> None:
    """Attach active or expired acknowledgment state consistent with quotation check."""
    finding_kind = str(item.get('finding_kind') or '')
    target_key = str(item.get('target_key') or '')
    target_sha = str(item.get('target_sha256') or '')

    if finding_kind in FOOTNOTE_FINDING_KINDS:
        active_exact = next(
            (
                a for a in acks
                if a.get('active') is True
                and a.get('finding_kind') == finding_kind
                and a.get('target_key') == target_key
                and a.get('target_sha256') == target_sha
            ),
            None,
        )
        if active_exact is not None:
            item['acknowledged'] = True
            item['effective_status'] = 'acknowledged'
            item['acknowledgment'] = active_exact
            item['expired_acknowledgment'] = None
            return

    item['acknowledged'] = False
    item['effective_status'] = item['status']
    item['acknowledgment'] = None

    if finding_kind not in FOOTNOTE_FINDING_KINDS:
        # Once a footnote matches cleanly, do not prompt the user to re-acknowledge a resolved note.
        item['expired_acknowledgment'] = None
        return

    # Detect prior active footnote acknowledgment on the same note whose content/metadata/status changed
    expired = next(
        (
            a for a in acks
            if a.get('active') is True
            and a.get('finding_kind') in FOOTNOTE_FINDING_KINDS
            and a.get('target_key') == target_key
            and (a.get('target_sha256') != target_sha or a.get('finding_kind') != finding_kind)
        ),
        None,
    )
    if expired is not None:
        exp_reason = (
            'finding_status_changed'
            if expired.get('finding_kind') != finding_kind
            else 'note_or_metadata_changed'
        )
        item['expired_acknowledgment'] = {
            **expired,
            'expired_reason': exp_reason,
        }
    else:
        item['expired_acknowledgment'] = None


# ---------------------------------------------------------------------------
# Public runner
# ---------------------------------------------------------------------------


_RECEIPT_ADJACENT_GAP_RE = re.compile(r'^[\s.,;:()\[\]<>!-]*$')


def _extract_body_receipt_tokens_by_note(
    body_items: Sequence[quotation_check._DraftParagraph],
) -> tuple[dict[tuple[str, str], list[str]], dict[tuple[str, str], tuple[int, int]]]:
    """Bind body quotation receipts strictly to their own adjacent note reference offset.

    Also returns ``first_ref_order`` mapping ``(note_type, note_id)`` to its first
    ``(paragraph_index, char_offset)`` appearance in the draft body for body-order traversal.
    """
    tokens_by_note: dict[tuple[str, str], list[str]] = {}
    first_ref_order: dict[tuple[str, str], tuple[int, int]] = {}
    for para_idx, para in enumerate(body_items):
        if not para.note_refs:
            continue
        sorted_refs = sorted(para.note_refs, key=lambda r: r[0])
        for ref_off, ntype, nid in sorted_refs:
            key = (ntype, nid)
            if key not in first_ref_order:
                first_ref_order[key] = (para_idx, ref_off)

        for m in _RECEIPT_TOKEN_RE.finditer(para.text):
            m_start, m_end, tok = m.start(), m.end(), m.group(1)
            adjacent: list[tuple[str, str]] = []

            # Find all refs at the nearest offset strictly <= m_start (with wrapper-only gap)
            before_refs = [r for r in sorted_refs if r[0] <= m_start]
            if before_refs:
                nearest_before_off = before_refs[-1][0]
                if _RECEIPT_ADJACENT_GAP_RE.fullmatch(para.text[nearest_before_off:m_start]):
                    for r_off, r_type, r_id in before_refs:
                        if r_off == nearest_before_off:
                            adjacent.append((r_type, r_id))

            # Find all refs at the nearest offset strictly >= m_end (with wrapper-only gap)
            after_refs = [r for r in sorted_refs if r[0] >= m_end]
            if after_refs:
                nearest_after_off = after_refs[0][0]
                if _RECEIPT_ADJACENT_GAP_RE.fullmatch(para.text[m_end:nearest_after_off]):
                    for r_off, r_type, r_id in after_refs:
                        if r_off == nearest_after_off:
                            adjacent.append((r_type, r_id))

            # Bind ONLY when unambiguously attached to a single note reference
            unique_adjacent = list(dict.fromkeys(adjacent))
            if len(unique_adjacent) == 1:
                bucket = tokens_by_note.setdefault(unique_adjacent[0], [])
                if tok not in bucket:
                    bucket.append(tok)

    return tokens_by_note, first_ref_order


def _clause_has_citation_content(clause: _ParsedCitationClause) -> bool:
    """Return True if a semicolon clause carries parsed citation fields (ignoring trailing prose like 'emphasis added')."""
    return bool(
        clause.is_ibid
        or clause.authors
        or clause.editors
        or clause.translators
        or clause.title
        or clause.contribution_title
        or clause.year
        or clause.edition_norm
    )


def _note_sort_key(item: tuple[tuple[str, str], quotation_check._DraftNote]) -> tuple[int, int, str]:
    (ntype, nid), _ = item
    return (0 if ntype == 'footnote' else 1, int(nid) if nid.isdigit() else 999999, nid)


def check_footnotes(
    lib: Any,
    *,
    file_path: Path | None = None,
    raw_bytes: bytes | None = None,
    text: str | None = None,
    fmt: str | None = None,
    filename: str = '',
    project_id: str | None = None,
    quotation_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run deterministic local bibliographic-fact checks on footnotes and endnotes in a draft."""
    cleaned_project_id: str | None = None
    active_acks: list[dict[str, Any]] = []
    if project_id is not None and str(project_id).strip():
        cleaned_project_id = _clean_id(project_id, 'project')
        store = load_store(lib)
        _require_project(store, cleaned_project_id)
        all_pre_sub_acks = list_pre_submission_acknowledgments(
            lib,
            cleaned_project_id,
            include_revoked=False,
        )
        active_acks = [a for a in all_pre_sub_acks if a.get('finding_kind') in FOOTNOTE_FINDING_KINDS]

    resolved_filename = filename or (file_path.name if file_path is not None else '')
    body_items, notes, detected_fmt = quotation_check._parse_draft_document(
        file_path=file_path,
        raw_bytes=raw_bytes,
        text=text,
        fmt=fmt,
        filename=resolved_filename,
    )

    # Short-circuit cleanly when the draft contains no footnotes or endnotes,
    # before loading receipts, work history, catalog state, or opening SQLite.
    if not notes:
        return {
            'project_id': cleaned_project_id,
            'draft_name': resolved_filename or 'Draft text',
            'total_notes': 0,
            'total_notes_found': 0,
            'skipped_non_citation_count': 0,
            'truncated': False,
            'max_footnote_items': MAX_FOOTNOTE_ITEMS,
            'receipts_unavailable': False,
            'severity_order': list(FOOTNOTE_SEVERITY_ORDER),
            'by_status': {st: 0 for st in FOOTNOTE_SEVERITY_ORDER},
            'open_mismatches_count': 0,
            'uncertain_count': 0,
            'not_in_library_count': 0,
            'matched_verified_count': 0,
            'matched_unverified_count': 0,
            'acknowledged_count': 0,
            'expired_acknowledgment_count': 0,
            'items': [],
        }

    if quotation_report is None:
        quotation_report = quotation_check.check_quotations(
            lib,
            file_path=file_path,
            raw_bytes=raw_bytes,
            text=text,
            fmt=detected_fmt,
            filename=resolved_filename,
            project_id=cleaned_project_id,
        )

    # Index quotation-check matches by (note_type, note_id)
    qc_by_note: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if isinstance(quotation_report, dict):
        for q_item in quotation_report.get('items') or []:
            if not isinstance(q_item, dict):
                continue
            nid = q_item.get('note_id')
            if not isinstance(nid, str) or not nid.strip():
                continue
            ntype = q_item.get('note_type')
            if not isinstance(ntype, str) or ntype not in ('footnote', 'endnote'):
                area = str(q_item.get('draft_area') or '')
                if area in ('footnote', 'endnote'):
                    ntype = area
                else:
                    loc = str(q_item.get('draft_location') or '').lower()
                    ntype = 'endnote' if f'(endnote {nid.lower()})' in loc else 'footnote'
            qc_by_note.setdefault((ntype, nid.strip()), []).append(q_item)

    # Bind body quotation receipts strictly by note-reference offset and record body reference order
    body_receipts_by_note, first_ref_order = _extract_body_receipt_tokens_by_note(body_items)

    catalog = lib._catalog()
    works, edits = lib._effective(catalog)
    selections_by_id, selections_by_quote, receipts_unavailable = _load_selections_safe(lib)
    project_receipt_ids = _load_project_receipt_ids(lib, cleaned_project_id)
    base_url = local_base_url(lib)

    def _body_order_sort_key(
        item: tuple[tuple[str, str], quotation_check._DraftNote],
    ) -> tuple[int, tuple[int, int], tuple[int, int, str]]:
        (ntype, nid), _ = item
        return (
            0 if ntype == 'footnote' else 1,
            first_ref_order.get((ntype, nid), (10**9, 10**9)),
            _note_sort_key(item),
        )

    sorted_notes = sorted(notes.items(), key=_body_order_sort_key)
    checked_items: list[dict[str, Any]] = []
    total_notes_found = 0
    skipped_non_citation_count = 0

    with lib._db() as db:
        profiles = [_work_search_profile(w, edits, db) for w in works.values()]
        profiles_by_id = {p['work_id']: p for p in profiles}
        sections_cache: dict[str, dict[str, Any]] = {}

        def _get_section(sec_id: str | None, work_id: str | None = None) -> dict[str, Any] | None:
            if not sec_id:
                return None
            if sec_id in sections_cache:
                return sections_cache[sec_id]
            if work_id:
                row = db.execute('SELECT data FROM sections WHERE id = ? AND work_id = ?', (sec_id, work_id)).fetchone()
            else:
                row = db.execute('SELECT data FROM sections WHERE id = ?', (sec_id,)).fetchone()
            if row is None:
                return None
            try:
                sec = json.loads(row['data'])
            except ValueError:
                return None
            sections_cache[sec_id] = sec
            return sec

        # Track previous note's resolution separately for footnotes vs endnotes (never mix!)
        prev_resolution_by_type: dict[str, dict[str, Any] | None] = {
            'footnote': None,
            'endnote': None,
        }

        for note_order, ((ntype, nid), note) in enumerate(sorted_notes, start=1):
            # Extract explicit receipt / selection tokens from note text and strictly bound body ref
            explicit_tokens: list[str] = []
            for tok in _RECEIPT_TOKEN_RE.findall(note.text):
                if tok not in explicit_tokens:
                    explicit_tokens.append(tok)
            for tok in body_receipts_by_note.get((ntype, nid), []):
                if tok not in explicit_tokens:
                    explicit_tokens.append(tok)

            linked_qc_items = qc_by_note.get((ntype, nid), [])

            # Parse note into one or more citation clauses
            csl_items: list[dict[str, Any]] = []
            for _zs, _ze, csl in note.zotero_spans:
                if isinstance(csl, dict) and isinstance(csl.get('citationItems'), list):
                    for ci in csl['citationItems']:
                        if isinstance(ci, dict):
                            csl_items.append(ci)

            raw_clauses = [rc for rc in _split_top_level(note.text, ';') if rc.strip()]
            parsed_clauses: list[_ParsedCitationClause] = []
            if len(csl_items) > 1:
                if len(raw_clauses) == len(csl_items):
                    for rc, ci in zip(raw_clauses, csl_items):
                        parsed_clauses.append(
                            _parse_single_clause(
                                rc,
                                italic_spans=note.italic_spans,
                                csl_item=ci,
                                zotero_detected=True,
                            )
                        )
                else:
                    for ci in csl_items:
                        parsed_clauses.append(
                            _parse_single_clause(
                                note.text,
                                italic_spans=note.italic_spans,
                                csl_item=ci,
                                zotero_detected=True,
                            )
                        )
            else:
                first_csl = csl_items[0] if csl_items else None
                for rc_idx, rc in enumerate(raw_clauses):
                    parsed_clauses.append(
                        _parse_single_clause(
                            rc,
                            italic_spans=note.italic_spans,
                            csl_item=first_csl if rc_idx == 0 else None,
                            zotero_detected=bool(note.zotero_spans),
                        )
                    )
            if not parsed_clauses:
                parsed_clauses = [_parse_single_clause(note.text, italic_spans=note.italic_spans)]

            # Drop non-citation trailing prose clauses (e.g. "; emphasis added.") when other clauses exist
            if len(parsed_clauses) > 1:
                substantive = [cl for cl in parsed_clauses if _clause_has_citation_content(cl)]
                if substantive:
                    parsed_clauses = substantive

            has_receipt = bool(explicit_tokens)
            has_attached_quote = bool(linked_qc_items)
            if not _is_citation_note(
                note,
                parsed_clauses,
                has_receipt=has_receipt,
                has_attached_quote=has_attached_quote,
                profiles=profiles,
            ):
                skipped_non_citation_count += 1
                prev_resolution_by_type[ntype] = None
                continue

            total_notes_found += 1
            if len(checked_items) >= MAX_FOOTNOTE_ITEMS:
                continue

            note_label = f'{ntype.capitalize()} {nid}'
            short_label = f'Endnote {nid}' if ntype == 'endnote' else f'Note {nid}'
            note_norm = quotation_check._collapse_ws(note.text)
            note_sha256 = hashlib.sha256(note_norm.encode('utf-8')).hexdigest()

            # ---------------------------------------------------------------
            # Conservative 3-tier matching waterfall:
            #   Tier 1: Quotation receipts (explicit ID or matching saved selection)
            #   Tier 2: Quotation-check match
            #   Tier 3: Bibliographic matching / Ibid.
            # ---------------------------------------------------------------
            match_method = 'not_in_library'
            matched_work_id = ''
            matched_section_id: str | None = None
            matched_passage_id: str | None = None
            matched_block_ids: list[str] = []
            pinned_scopes: list[tuple[str | None, str | None, list[str]]] = []
            matched_receipt_id: str | None = None
            matched_selection_id: str | None = None
            candidates: list[dict[str, Any]] = []
            match_reason = NOT_IN_LIBRARY_MESSAGE
            chosen_clause = parsed_clauses[0]
            clauses_with_sections: list[tuple[_ParsedCitationClause, dict[str, Any] | None]] | None = None
            is_multi_source_note = False
            multi_source_extra_note = ''

            # --- Tier 1a: Explicit receipt / selection IDs ---
            receipt_recs: list[dict[str, Any]] = []
            for tok in explicit_tokens:
                rec = selections_by_id.get(tok)
                if rec is not None and rec.get('work_id') in works:
                    if rec.get('id') not in {r.get('id') for r in receipt_recs}:
                        receipt_recs.append(rec)

            # --- Tier 1b: Saved selection receipts matching quoted wording linked to this note ---
            if not receipt_recs and linked_qc_items:
                proj_quote_recs: list[dict[str, Any]] = []
                any_quote_recs: list[dict[str, Any]] = []
                for q_item in linked_qc_items:
                    qkey = quotation_check.normalize_quote_key(str(q_item.get('quote_text') or '')).casefold()
                    if not qkey:
                        continue
                    for rec in selections_by_quote.get(qkey, []):
                        if rec.get('work_id') not in works:
                            continue
                        rid = unit_citations._record_receipt_id(rec)
                        in_proj = (
                            cleaned_project_id is not None
                            and (
                                rec.get('project_id') == cleaned_project_id
                                or rec.get('id') in project_receipt_ids
                                or (rid and rid in project_receipt_ids)
                            )
                        )
                        if in_proj and rec.get('id') not in {r.get('id') for r in proj_quote_recs}:
                            proj_quote_recs.append(rec)
                        if rec.get('id') not in {r.get('id') for r in any_quote_recs}:
                            any_quote_recs.append(rec)
                receipt_recs = proj_quote_recs or any_quote_recs

            if receipt_recs:
                distinct_wids = list(dict.fromkeys(str(r['work_id']) for r in receipt_recs))
                if len(distinct_wids) == 1:
                    chosen_rec = receipt_recs[0]
                    matched_work_id = distinct_wids[0]
                    seen_scopes: set[tuple[str, str, tuple[str, ...]]] = set()
                    for rec in receipt_recs:
                        s_id, p_id, b_ids = _resolve_selection_scope(db, rec)
                        skey = (s_id or '', p_id or '', tuple(b_ids))
                        if skey not in seen_scopes:
                            seen_scopes.add(skey)
                            pinned_scopes.append((s_id, p_id, b_ids))
                    matched_section_id, matched_passage_id, matched_block_ids = pinned_scopes[0]
                    matched_selection_id = str(chosen_rec.get('id') or '') or None
                    matched_receipt_id = unit_citations._record_receipt_id(chosen_rec) or None
                    match_method = 'quotation_receipt'
                    match_reason = f'Matched to quoted library copy via quotation receipt ({matched_receipt_id or matched_selection_id}).'
                else:
                    match_method = 'uncertain'
                    candidates = [
                        _candidate_summary(profiles_by_id[wid])
                        for wid in distinct_wids[:MAX_CANDIDATES_SHOWN]
                        if wid in profiles_by_id
                    ]
                    match_reason = 'Multiple quotation receipts from different library copies are linked to this note.'

            # --- Tier 2: Quotation-check match ---
            if match_method == 'not_in_library' and linked_qc_items:
                qc_matches = [
                    q_item['source_match']
                    for q_item in linked_qc_items
                    if isinstance(q_item.get('source_match'), dict)
                    and q_item['source_match'].get('work_id') in works
                ]
                distinct_qc_wids = list(dict.fromkeys(str(m['work_id']) for m in qc_matches))
                if len(distinct_qc_wids) == 1:
                    matched_work_id = distinct_qc_wids[0]
                    seen_qc_scopes: set[tuple[str, str, tuple[str, ...]]] = set()
                    for m in qc_matches:
                        s_id = str(m.get('section_id') or '') or None
                        p_id = str(m.get('passage_id') or '') or None
                        b_ids = [str(bid) for bid in (m.get('block_ids') or []) if isinstance(bid, str) and bid]
                        skey = (s_id or '', p_id or '', tuple(b_ids))
                        if skey not in seen_qc_scopes:
                            seen_qc_scopes.add(skey)
                            pinned_scopes.append((s_id, p_id, b_ids))
                    matched_section_id, matched_passage_id, matched_block_ids = pinned_scopes[0]
                    match_method = 'quotation_check'
                    match_reason = 'Matched to the library copy quoted in this note via quotation check.'
                elif len(distinct_qc_wids) > 1:
                    sub_profiles = [profiles_by_id[wid] for wid in distinct_qc_wids if wid in profiles_by_id]
                    outcome, prof, sec, cands, reason = _bibliographic_match_clause(chosen_clause, sub_profiles)
                    if outcome == 'matched' and prof is not None:
                        matched_work_id = prof['work_id']
                        seen_qc_scopes = set()
                        for m in qc_matches:
                            if m['work_id'] != matched_work_id:
                                continue
                            s_id = str(m.get('section_id') or '') or None
                            p_id = str(m.get('passage_id') or '') or None
                            b_ids = [str(bid) for bid in (m.get('block_ids') or []) if isinstance(bid, str) and bid]
                            skey = (s_id or '', p_id or '', tuple(b_ids))
                            if skey not in seen_qc_scopes:
                                seen_qc_scopes.add(skey)
                                pinned_scopes.append((s_id, p_id, b_ids))
                        if pinned_scopes:
                            matched_section_id, matched_passage_id, matched_block_ids = pinned_scopes[0]
                        match_method = 'quotation_check'
                        match_reason = 'Matched via quotation check and bibliographic details.'
                    else:
                        match_method = 'uncertain'
                        candidates = [_candidate_summary(p) for p in sub_profiles[:MAX_CANDIDATES_SHOWN]]
                        match_reason = 'Multiple library sources were quoted under this note; could not match unambiguously.'

            # Account for EVERY clause in multi-clause notes (even when pinned by receipt or quotation check!)
            if len(parsed_clauses) > 1 and match_method in ('quotation_receipt', 'quotation_check') and matched_work_id in profiles_by_id:
                pinned_matches: list[tuple[_ParsedCitationClause, dict[str, Any] | None]] = []
                other_outside_count = 0
                other_library_cands: list[dict[str, Any]] = []
                for cl in parsed_clauses:
                    out_cl, prof_cl, sec_cl, cands_cl, _r = _bibliographic_match_clause(cl, profiles)
                    if out_cl == 'matched' and prof_cl is not None and prof_cl['work_id'] == matched_work_id:
                        pinned_matches.append((cl, sec_cl))
                    elif out_cl == 'matched' and prof_cl is not None:
                        other_library_cands.append(_candidate_summary(prof_cl))
                    elif out_cl == 'uncertain':
                        other_library_cands.extend(cands_cl)
                    else:
                        other_outside_count += 1
                if pinned_matches and not other_library_cands and other_outside_count == 0:
                    # All clauses cite the same pinned work: verify EVERY clause against its own section!
                    chosen_clause, chosen_sec = pinned_matches[0]
                    clauses_with_sections = pinned_matches
                    if matched_section_id is None and isinstance(chosen_sec, dict):
                        matched_section_id = str(chosen_sec.get('id') or '') or None
                elif other_library_cands or other_outside_count > 0:
                    is_multi_source_note = True
                    if pinned_matches:
                        chosen_clause, _ = pinned_matches[0]
                        clauses_with_sections = pinned_matches
                    else:
                        chosen_clause = parsed_clauses[0]
                        clauses_with_sections = None
                    if other_outside_count > 0:
                        multi_source_extra_note = (
                            f'Additional cited source(s) in {short_label} could not be checked ({NOT_IN_LIBRARY_MESSAGE}).'
                        )
                    else:
                        multi_source_extra_note = (
                            f'{short_label} also cites another source; the full note cannot be certified as a single source.'
                        )
                    seen_c: set[str] = {matched_work_id}
                    candidates = [_candidate_summary(profiles_by_id[matched_work_id])]
                    for c in other_library_cands:
                        if c['work_id'] not in seen_c:
                            seen_c.add(c['work_id'])
                            candidates.append(c)
                    candidates = candidates[:MAX_CANDIDATES_SHOWN]

            # --- Tier 3: Conservative bibliographic matching (and Ibid.) ---
            if match_method == 'not_in_library':
                prev_for_type = prev_resolution_by_type.get(ntype)
                if chosen_clause.is_ibid and len(parsed_clauses) == 1:
                    if prev_for_type is not None and prev_for_type['outcome'] == 'matched':
                        matched_work_id = prev_for_type['work_id']
                        matched_section_id = prev_for_type.get('section_id')
                        matched_passage_id = prev_for_type.get('passage_id')
                        matched_block_ids = list(prev_for_type.get('block_ids') or [])
                        match_method = 'ibid'
                        match_reason = f'Refers to the same library copy as {prev_for_type["short_label"]}.'
                    elif prev_for_type is not None and prev_for_type['outcome'] == 'not_in_library':
                        match_method = 'not_in_library'
                        match_reason = NOT_IN_LIBRARY_MESSAGE
                    else:
                        match_method = 'uncertain'
                        match_reason = (
                            f'{short_label} uses “Ibid.” without a single unambiguous preceding library source.'
                        )
                elif len(parsed_clauses) > 1:
                    # Multi-citation semicolon note without receipt/quote pinning:
                    # account for EVERY clause — never discard outside or contradictory clauses!
                    clause_matches: list[tuple[_ParsedCitationClause, dict[str, Any], dict[str, Any] | None]] = []
                    clause_uncertain: list[dict[str, Any]] = []
                    clause_outside_count = 0
                    for cl in parsed_clauses:
                        out_cl, prof_cl, sec_cl, cands_cl, _r = _bibliographic_match_clause(cl, profiles)
                        if out_cl == 'matched' and prof_cl is not None:
                            clause_matches.append((cl, prof_cl, sec_cl))
                        elif out_cl == 'uncertain':
                            clause_uncertain.extend(cands_cl)
                        else:
                            clause_outside_count += 1

                    distinct_cl_wids = list(dict.fromkeys(p['work_id'] for _, p, _ in clause_matches))
                    if len(distinct_cl_wids) == 1 and not clause_uncertain and clause_outside_count == 0:
                        # Every clause refers to the ONE same library work — compare ALL clauses against their own section!
                        chosen_clause, prof_cl, sec_cl = clause_matches[0]
                        clauses_with_sections = [(cl, s) for cl, _p, s in clause_matches]
                        matched_work_id = prof_cl['work_id']
                        matched_section_id = str(sec_cl.get('id') or '') if isinstance(sec_cl, dict) else None
                        match_method = 'bibliographic'
                        match_reason = 'Matched uniquely via bibliographic details.'
                    elif distinct_cl_wids or clause_uncertain:
                        is_multi_source_note = True
                        seen_c_ids: set[str] = set()
                        merged_cands: list[dict[str, Any]] = []
                        for _, p, _ in clause_matches:
                            if p['work_id'] not in seen_c_ids:
                                seen_c_ids.add(p['work_id'])
                                merged_cands.append(_candidate_summary(p))
                        for c in clause_uncertain:
                            if c['work_id'] not in seen_c_ids:
                                seen_c_ids.add(c['work_id'])
                                merged_cands.append(c)
                        candidates = merged_cands[:MAX_CANDIDATES_SHOWN]

                        # Check if any uniquely matched library clause has a factual mismatch so we never hide real errors
                        mismatch_hit: tuple[_ParsedCitationClause, dict[str, Any], dict[str, Any] | None] | None = None
                        for cl_m, prof_m, sec_m in clause_matches:
                            w_m = works[prof_m['work_id']]
                            sec_obj_m = sec_m
                            if sec_obj_m is None and cl_m.contribution_title:
                                sec_obj_m = _find_matching_section_for_contribution(
                                    db, prof_m['work_id'], cl_m.contribution_title, edits
                                )
                            bib_m = _resolve_library_bib(
                                work=w_m,
                                section=sec_obj_m,
                                passage_id=None,
                                matched_block_ids=(),
                                catalog=catalog,
                                edits=edits,
                                db=db,
                            )
                            comps_m = _compare_clause_against_lib_bib(
                                cl_m,
                                bib_m,
                                short_label=short_label,
                                copy_phrase='the matched library copy',
                            )
                            if any(fc['status'] == 'mismatch' for fc in comps_m):
                                mismatch_hit = (cl_m, prof_m, sec_obj_m)
                                break

                        if mismatch_hit is not None:
                            chosen_clause, prof_m, sec_obj_m = mismatch_hit
                            clauses_with_sections = [(chosen_clause, sec_obj_m)]
                            matched_work_id = prof_m['work_id']
                            matched_section_id = str(sec_obj_m.get('id') or '') if isinstance(sec_obj_m, dict) else None
                            match_method = 'bibliographic'
                            match_reason = (
                                f'Matched one clause in {short_label} via bibliographic details '
                                '(multi-source note; additional clause(s) remain unchecked or separate).'
                            )
                            multi_source_extra_note = (
                                f'Additional cited source(s) in {short_label} were not checked ({NOT_IN_LIBRARY_MESSAGE}).'
                                if clause_outside_count > 0
                                else f'{short_label} cites multiple sources; verify the remaining clause(s) separately.'
                            )
                        else:
                            match_method = 'uncertain'
                            if clause_outside_count > 0 and clause_matches:
                                match_reason = (
                                    f'{short_label} cites multiple sources (including {clause_outside_count} outside '
                                    f'your library — {NOT_IN_LIBRARY_MESSAGE}); cannot verify the whole note as a single library copy.'
                                )
                            else:
                                match_reason = (
                                    f'{short_label} cites multiple sources; match is uncertain without a quotation receipt.'
                                )
                    else:
                        is_multi_source_note = True
                        match_method = 'not_in_library'
                        match_reason = NOT_IN_LIBRARY_MESSAGE
                else:
                    outcome, prof, sec, cands, reason = _bibliographic_match_clause(chosen_clause, profiles)
                    if outcome == 'matched' and prof is not None:
                        matched_work_id = prof['work_id']
                        matched_section_id = str(sec.get('id') or '') if isinstance(sec, dict) else None
                        match_method = 'bibliographic'
                        match_reason = reason
                    elif outcome == 'uncertain':
                        match_method = 'uncertain'
                        candidates = cands
                        match_reason = reason
                    else:
                        match_method = 'not_in_library'
                        match_reason = NOT_IN_LIBRARY_MESSAGE

            # ---------------------------------------------------------------
            # Build comparisons & status
            # ---------------------------------------------------------------
            field_comparisons: list[dict[str, Any]] = []
            source_match: dict[str, Any] | None = None
            metadata_verification = 'not_applicable'
            metadata_verification_label = ''
            status = 'not_in_library'
            summary = f'{NOT_IN_LIBRARY_MESSAGE}.'

            if match_method == 'uncertain':
                status = 'uncertain_match'
                cand_desc = '; '.join(
                    f'“{c["title"]}”'
                    + (f' ({", ".join(p for p in (c.get("edition"), c.get("year")) if p)})' if (c.get('edition') or c.get('year')) else '')
                    for c in candidates[:3]
                )
                summary = (
                    f'Uncertain match (not reported as an error): {match_reason}'
                    + (f' Candidates: {cand_desc}.' if cand_desc else '')
                )
                prev_resolution_by_type[ntype] = {'outcome': 'uncertain', 'short_label': short_label}

            elif match_method == 'not_in_library' or not matched_work_id or matched_work_id not in works:
                status = 'not_in_library'
                summary = f'{NOT_IN_LIBRARY_MESSAGE}.'
                prev_resolution_by_type[ntype] = (
                    {'outcome': 'uncertain', 'short_label': short_label}
                    if is_multi_source_note
                    else {'outcome': 'not_in_library', 'short_label': short_label}
                )

            else:
                work = works[matched_work_id]
                pinned_section_obj = _get_section(matched_section_id, matched_work_id)
                if (
                    pinned_section_obj is None
                    and clauses_with_sections is None
                    and chosen_clause.contribution_title
                ):
                    pinned_section_obj = _find_matching_section_for_contribution(
                        db, matched_work_id, chosen_clause.contribution_title, edits
                    )
                    if pinned_section_obj is not None:
                        matched_section_id = str(pinned_section_obj.get('id') or '') or None

                raw_pairs: list[tuple[_ParsedCitationClause, dict[str, Any] | None]] = (
                    list(clauses_with_sections)
                    if clauses_with_sections is not None
                    else [(chosen_clause, pinned_section_obj)]
                )

                # Resolve each clause's own section object so distinct anthology essays are compared against their own credits
                resolved_sec_per_clause: list[dict[str, Any] | None] = []
                for cl_item, sec_cl_item in raw_pairs:
                    sec_resolved = sec_cl_item
                    if sec_resolved is None and cl_item.contribution_title:
                        sec_resolved = _find_matching_section_for_contribution(
                            db, matched_work_id, cl_item.contribution_title, edits
                        )
                    resolved_sec_per_clause.append(sec_resolved)

                claimed_sec_ids = {
                    str(s.get('id') or '')
                    for s in resolved_sec_per_clause
                    if isinstance(s, dict) and str(s.get('id') or '')
                }
                effective_pinned_scopes: list[tuple[str | None, str | None, list[str]]] = (
                    list(pinned_scopes)
                    if match_method in ('quotation_receipt', 'quotation_check') and pinned_scopes
                    else (
                        [(matched_section_id, matched_passage_id, matched_block_ids)]
                        if match_method in ('quotation_receipt', 'quotation_check')
                        and (matched_section_id or matched_passage_id or matched_block_ids)
                        else []
                    )
                )
                claimed_pinned_indices: set[int] = set()

                copy_phrase = (
                    'the copy you quoted'
                    if match_method in ('quotation_receipt', 'quotation_check')
                    else 'the matched library copy'
                )

                clause_bibs: list[dict[str, Any]] = []
                clause_comp_sets: list[list[dict[str, Any]]] = []
                target_keys: list[str] = []

                for (cl_item, _orig_sec), sec_resolved in zip(raw_pairs, resolved_sec_per_clause):
                    sec_for_clause = sec_resolved
                    scope_pass_id: str | None = None
                    scope_blk_ids: list[str] = []

                    if sec_for_clause is None:
                        if len(raw_pairs) == 1:
                            sec_for_clause = pinned_section_obj
                        else:
                            # Assign the first unclaimed pinned scope whose section isn't claimed by another clause
                            for p_idx, (p_sid, _p_pid, _p_bids) in enumerate(effective_pinned_scopes):
                                if p_idx in claimed_pinned_indices:
                                    continue
                                if p_sid and p_sid in claimed_sec_ids:
                                    continue
                                p_sec = _get_section(p_sid, matched_work_id)
                                if p_sec is not None:
                                    sec_for_clause = p_sec
                                    break

                    sec_for_id = (
                        str(sec_for_clause.get('id') or '')
                        if isinstance(sec_for_clause, dict)
                        else ''
                    )
                    if effective_pinned_scopes:
                        matched_p_idx: int | None = None
                        for p_idx, (p_sid, _p_pid, _p_bids) in enumerate(effective_pinned_scopes):
                            if p_sid and sec_for_id and p_sid == sec_for_id:
                                matched_p_idx = p_idx
                                break
                            if not p_sid and sec_for_clause is None and p_idx not in claimed_pinned_indices:
                                matched_p_idx = p_idx
                                break
                        if matched_p_idx is None and len(raw_pairs) == 1:
                            matched_p_idx = 0
                        if matched_p_idx is not None:
                            claimed_pinned_indices.add(matched_p_idx)
                            _, scope_pass_id, scope_blk_ids = effective_pinned_scopes[matched_p_idx]
                    elif len(raw_pairs) == 1:
                        scope_pass_id = matched_passage_id
                        scope_blk_ids = matched_block_ids

                    bib_item = _resolve_library_bib(
                        work=work,
                        section=sec_for_clause,
                        passage_id=scope_pass_id,
                        matched_block_ids=scope_blk_ids,
                        catalog=catalog,
                        edits=edits,
                        db=db,
                    )
                    clause_bibs.append(bib_item)
                    clause_comp_sets.append(
                        _compare_clause_against_lib_bib(
                            cl_item,
                            bib_item,
                            short_label=short_label,
                            copy_phrase=copy_phrase,
                        )
                    )
                    if sec_for_id and (bib_item['is_contribution'] or cl_item.contribution_title):
                        tkey = f'sec:{sec_for_id}'
                    elif cl_item.contribution_title:
                        tkey = f'contrib:{_norm_title(cl_item.contribution_title)}'
                    else:
                        tkey = 'work'
                    if tkey not in target_keys:
                        target_keys.append(tkey)

                # Account for EVERY pinned/quoted scope that no clause matched (e.g. quoted Essay A,
                # note cited only Essays B and C from the same anthology — NEVER let that pass as verified!)
                unclaimed_mismatch_bib: dict[str, Any] | None = None
                unclaimed_pinned_note = ''
                unclaimed_pinned_uncertain_reason = ''
                for p_idx, (p_sid, p_pid, p_bids) in enumerate(effective_pinned_scopes):
                    if p_idx in claimed_pinned_indices:
                        continue
                    if not (p_sid or p_pid or p_bids):
                        continue
                    p_sec_obj = _get_section(p_sid, matched_work_id)
                    pinned_lib_bib = _resolve_library_bib(
                        work=work,
                        section=p_sec_obj,
                        passage_id=p_pid,
                        matched_block_ids=p_bids,
                        catalog=catalog,
                        edits=edits,
                        db=db,
                    )
                    pinned_comp_sets = [
                        _compare_clause_against_lib_bib(
                            cl_item,
                            pinned_lib_bib,
                            short_label=short_label,
                            copy_phrase=copy_phrase,
                        )
                        for cl_item, _ in raw_pairs
                    ]
                    pinned_comp_sets.sort(
                        key=lambda cset: (
                            sum(1 for fc in cset if fc['status'] == 'mismatch'),
                            sum(1 for fc in cset if fc['status'] == 'unknown_in_library'),
                        )
                    )
                    best_pinned_comps = pinned_comp_sets[0]
                    if any(fc['status'] == 'mismatch' for fc in best_pinned_comps):
                        clause_comp_sets.append(best_pinned_comps)
                        if unclaimed_mismatch_bib is None:
                            unclaimed_mismatch_bib = pinned_lib_bib
                            q_label = (
                                f'contribution “{pinned_lib_bib["contribution_title"]}”'
                                if pinned_lib_bib.get('contribution_title')
                                else (
                                    f'section “{pinned_lib_bib["section_title"]}”'
                                    if pinned_lib_bib.get('section_title')
                                    else 'quoted passage'
                                )
                            )
                            unclaimed_pinned_note = (
                                f'None of the cited clauses in {short_label} matches the quoted {q_label}.'
                            )
                    elif any(fc['status'] == 'unknown_in_library' for fc in best_pinned_comps):
                        clause_comp_sets.append(best_pinned_comps)
                        if unclaimed_mismatch_bib is None:
                            unclaimed_mismatch_bib = pinned_lib_bib
                    elif p_sid and p_sid not in claimed_sec_ids:
                        p_title = str((p_sec_obj or {}).get('title') or p_sid)
                        if not unclaimed_pinned_uncertain_reason:
                            unclaimed_pinned_uncertain_reason = (
                                f'The quoted section (“{p_title}”) does not match any section cited in {short_label}.'
                            )

                cites_multiple_sections = len(target_keys) > 1 or bool(unclaimed_mismatch_bib or unclaimed_pinned_uncertain_reason)
                field_comparisons = _merge_clause_comparisons(clause_comp_sets)
                has_mismatch = any(fc['status'] == 'mismatch' for fc in field_comparisons)

                if unclaimed_mismatch_bib is not None:
                    lib_bib = unclaimed_mismatch_bib
                    matched_section_id = lib_bib['section_id'] or None
                elif cites_multiple_sections:
                    mismatched_indices = [
                        idx
                        for idx, cset in enumerate(clause_comp_sets)
                        if any(fc['status'] == 'mismatch' for fc in cset)
                    ]
                    if len(mismatched_indices) == 1 and mismatched_indices[0] < len(clause_bibs):
                        lib_bib = clause_bibs[mismatched_indices[0]]
                    else:
                        lib_bib = _resolve_library_bib(
                            work=work,
                            section=None,
                            passage_id=None,
                            matched_block_ids=(),
                            catalog=catalog,
                            edits=edits,
                            db=db,
                        )
                    matched_section_id = lib_bib['section_id'] or None
                else:
                    lib_bib = clause_bibs[0]

                # If a multi-source note (e.g. pinned library copy + outside source) or an unclaimed
                # quoted section without distinct bibliographic fields has NO factual mismatch,
                # DO NOT certify the whole note as matched_verified/unverified!
                if (is_multi_source_note or unclaimed_pinned_uncertain_reason) and not has_mismatch:
                    match_method = 'uncertain'
                    status = 'uncertain_match'
                    field_comparisons = []
                    if not candidates and matched_work_id in profiles_by_id:
                        candidates = [_candidate_summary(profiles_by_id[matched_work_id])]
                    cand_desc = '; '.join(
                        f'“{c["title"]}”'
                        + (f' ({", ".join(p for p in (c.get("edition"), c.get("year")) if p)})' if (c.get('edition') or c.get('year')) else '')
                        for c in candidates[:3]
                    )
                    match_reason = (
                        unclaimed_pinned_uncertain_reason
                        or multi_source_extra_note
                        or f'{short_label} cites multiple sources and cannot be verified as a single library copy.'
                    )
                    summary = (
                        f'Uncertain match (not reported as an error): {match_reason}'
                        + (f' Candidates: {cand_desc}.' if cand_desc else '')
                    )
                    prev_resolution_by_type[ntype] = {'outcome': 'uncertain', 'short_label': short_label}
                else:
                    # Determine overall metadata verification status across actively compared fields.
                    # Distinguish writer-omitted fields (`not_stated_in_note`) from stated facts the
                    # library does not record (`unknown_in_library`) — never report `matched_verified`
                    # when a stated fact could not be verified!
                    unknown_stated_fields = [
                        fc['field']
                        for fc in field_comparisons
                        if fc['status'] == 'unknown_in_library'
                    ]
                    active_statuses = [
                        fc['library_metadata_status']
                        for fc in field_comparisons
                        if fc['status'] in ('match', 'mismatch')
                        and fc['library_metadata_status'] in ('verified', 'recorded_unverified')
                    ]
                    if not active_statuses and not unknown_stated_fields:
                        # E.g. Ibid. note: derive from core work fields (title, authors/editors, year)
                        core_statuses = [
                            s for s in (
                                lib_bib['title_status'],
                                lib_bib['authors_status'] if lib_bib['authors'] else lib_bib['editors_status'],
                                lib_bib['year_status'],
                            )
                            if s in ('verified', 'recorded_unverified')
                        ]
                        active_statuses = core_statuses

                    if active_statuses and all(s == 'verified' for s in active_statuses) and not unknown_stated_fields:
                        metadata_verification = 'verified'
                        metadata_verification_label = 'Verified library metadata'
                    elif active_statuses and any(s == 'verified' for s in active_statuses):
                        metadata_verification = 'mixed'
                        metadata_verification_label = (
                            'Partially verified (some stated facts are not recorded in library)'
                            if unknown_stated_fields
                            else 'Partially verified (some fields recorded, unverified)'
                        )
                    else:
                        metadata_verification = 'recorded_unverified'
                        metadata_verification_label = (
                            'Stated facts not recorded in library'
                            if unknown_stated_fields and not active_statuses
                            else 'Recorded library metadata (not yet verified)'
                        )

                    if has_mismatch:
                        status = 'mismatch'
                        summary = _build_plain_mismatch_summary(
                            short_label=short_label,
                            copy_phrase=copy_phrase,
                            comparisons=field_comparisons,
                            lib_bib=lib_bib,
                        )
                        if unclaimed_pinned_note:
                            summary = f'{summary} {unclaimed_pinned_note}'
                        if multi_source_extra_note:
                            summary = f'{summary} {multi_source_extra_note}'
                    elif metadata_verification == 'verified':
                        status = 'matched_verified'
                        if match_method == 'ibid':
                            summary = f'{short_label} ({match_reason}) matches verified library metadata for “{lib_bib["title"]}”.'
                        else:
                            summary = f'{short_label} matches verified library metadata for “{lib_bib["title"]}”.'
                    else:
                        status = 'matched_unverified'
                        if unknown_stated_fields:
                            missing_list = ', '.join(unknown_stated_fields)
                            summary = (
                                f'{short_label} agrees with recorded library metadata for “{lib_bib["title"]}”, '
                                f'but {missing_list} could not be verified (not recorded for this copy).'
                            )
                        elif match_method == 'ibid':
                            summary = (
                                f'{short_label} ({match_reason}) agrees with recorded library metadata '
                                f'for “{lib_bib["title"]}” (recorded, not yet verified).'
                            )
                        else:
                            summary = (
                                f'{short_label} agrees with recorded library metadata '
                                f'for “{lib_bib["title"]}” (recorded, not yet verified).'
                            )

                    book_path = f'/books/{matched_work_id}'
                    read_path = f'/read/{matched_passage_id}' if matched_passage_id else book_path
                    cite_path = f'/cite/{matched_passage_id}' if matched_passage_id else book_path
                    source_match = {
                        'work_id': matched_work_id,
                        'work_title': lib_bib['title'],
                        'work_author': (
                            _format_people_display(lib_bib['authors'])
                            or (f'ed. {_format_people_display(lib_bib["editors"])}' if lib_bib['editors'] else '')
                            or _format_people_display(lib_bib['translators'])
                        ),
                        'work_year': lib_bib['year'],
                        'work_edition': lib_bib['edition'],
                        'work_formats': lib_bib['formats'],
                        'section_id': lib_bib['section_id'],
                        'section_title': lib_bib['section_title'],
                        'contribution_title': lib_bib['contribution_title'],
                        'passage_id': lib_bib['passage_id'],
                        'receipt_id': matched_receipt_id,
                        'selection_id': matched_selection_id,
                        'book_path': book_path,
                        'read_path': read_path,
                        'cite_path': cite_path,
                        'read_url': f'{base_url}{read_path}',
                        'cite_url': f'{base_url}{cite_path}',
                    }
                    # Multi-source and multi-essay notes NEVER serve as an unambiguous Ibid. predecessor!
                    prev_resolution_by_type[ntype] = (
                        {'outcome': 'uncertain', 'short_label': short_label}
                        if (is_multi_source_note or cites_multiple_sections)
                        else {
                            'outcome': 'matched',
                            'work_id': matched_work_id,
                            'section_id': matched_section_id,
                            'passage_id': matched_passage_id,
                            'block_ids': matched_block_ids,
                            'short_label': short_label,
                        }
                    )

            finding_kind = FOOTNOTE_STATUS_TO_FINDING_KIND.get(status, '')
            target_key = f'footnote:{ntype}:{nid}'
            target_sha256 = _compute_footnote_target_sha256(
                note_type=ntype,
                note_id=nid,
                note_sha256=note_sha256,
                status=status,
                matched_work_id=matched_work_id if status != 'uncertain_match' else '',
                matched_section_id=(matched_section_id or '') if status != 'uncertain_match' else '',
                field_comparisons=field_comparisons,
                candidates=candidates,
            )
            item_id = stable('fn', ntype, nid, target_sha256[:16])

            item: dict[str, Any] = {
                'item_id': item_id,
                'index': note_order,
                'note_type': ntype,
                'note_id': nid,
                'note_label': note_label,
                'short_note_label': short_label,
                'note_text': note.text,
                'note_sha256': note_sha256,
                'status': status,
                'status_label': FOOTNOTE_STATUS_LABELS[status],
                'severity_rank': FOOTNOTE_SEVERITY_RANK[status],
                'finding_kind': finding_kind,
                'acknowledgeable': status in FOOTNOTE_ACK_STATUSES,
                'target_key': target_key,
                'target_sha256': target_sha256,
                'match_method': match_method,
                'match_method_label': MATCH_METHOD_LABELS[match_method],
                'match_reason': match_reason,
                'metadata_verification': metadata_verification,
                'metadata_verification_label': metadata_verification_label,
                'summary': summary,
                'parsed_citation': {
                    'citation_kind': chosen_clause.citation_kind,
                    'is_ibid': chosen_clause.is_ibid,
                    'is_full_note': chosen_clause.is_full_note,
                    'authors': list(chosen_clause.authors),
                    'editors': list(chosen_clause.editors),
                    'translators': list(chosen_clause.translators),
                    'title': chosen_clause.title,
                    'contribution_title': chosen_clause.contribution_title,
                    'year': chosen_clause.year,
                    'edition': chosen_clause.edition_raw,
                    'formats': list(chosen_clause.formats),
                    'zotero_detected': chosen_clause.zotero_detected,
                    'quoted_in': chosen_clause.quoted_in,
                },
                'field_comparisons': field_comparisons,
                'mismatched_fields': [fc['field'] for fc in field_comparisons if fc['status'] == 'mismatch'],
                'source_match': source_match,
                'candidates': candidates,
                'acknowledged': False,
                'effective_status': status,
                'acknowledgment': None,
                'expired_acknowledgment': None,
            }
            if cleaned_project_id is not None:
                _attach_footnote_ack(item, active_acks)
            checked_items.append(item)

    # Sort worst-first, preserving draft order within each severity tier
    checked_items.sort(key=lambda it: (int(it['severity_rank']), int(it['index'])))

    by_status = {st: 0 for st in FOOTNOTE_SEVERITY_ORDER}
    open_mismatches_count = 0
    uncertain_count = 0
    not_in_library_count = 0
    matched_verified_count = 0
    matched_unverified_count = 0
    acknowledged_count = 0
    expired_acknowledgment_count = 0

    for it in checked_items:
        st = it['status']
        by_status[st] = by_status.get(st, 0) + 1
        if it['acknowledged']:
            acknowledged_count += 1
        elif st == 'mismatch':
            open_mismatches_count += 1
        elif st == 'uncertain_match':
            uncertain_count += 1
        if st == 'not_in_library':
            not_in_library_count += 1
        elif st == 'matched_verified':
            matched_verified_count += 1
        elif st == 'matched_unverified':
            matched_unverified_count += 1
        if it.get('expired_acknowledgment') is not None:
            expired_acknowledgment_count += 1

    truncated = total_notes_found > MAX_FOOTNOTE_ITEMS
    return {
        'project_id': cleaned_project_id,
        'draft_name': resolved_filename or 'Draft text',
        'total_notes': len(checked_items),
        'total_notes_found': total_notes_found,
        'skipped_non_citation_count': skipped_non_citation_count,
        'truncated': truncated,
        'max_footnote_items': MAX_FOOTNOTE_ITEMS,
        'receipts_unavailable': receipts_unavailable,
        'severity_order': list(FOOTNOTE_SEVERITY_ORDER),
        'by_status': by_status,
        'open_mismatches_count': open_mismatches_count,
        'uncertain_count': uncertain_count,
        'not_in_library_count': not_in_library_count,
        'matched_verified_count': matched_verified_count,
        'matched_unverified_count': matched_unverified_count,
        'acknowledged_count': acknowledged_count,
        'expired_acknowledgment_count': expired_acknowledgment_count,
        'items': checked_items,
    }


__all__ = [
    'FOOTNOTE_ACK_STATUSES',
    'FOOTNOTE_FINDING_KINDS',
    'FOOTNOTE_SEVERITY_ORDER',
    'FOOTNOTE_STATUS_LABELS',
    'FOOTNOTE_STATUS_TO_FINDING_KIND',
    'MATCH_METHOD_LABELS',
    'MAX_FOOTNOTE_ITEMS',
    'NOT_IN_LIBRARY_MESSAGE',
    'check_footnotes',
]
