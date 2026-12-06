"""Deterministic Bookshare Web Reader deep links with strict input validation.

Personal Bookshare navigation links (``https://read.bookshare.org/?bookshareId=...``)
remain strictly separate from scholarly citations and Zotero exports per ADR 0010
and ADR 0014.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import gzip
import json
from pathlib import Path
import posixpath
import re
import sqlite3
from typing import Any
from urllib.parse import quote, unquote, urlsplit
import zlib

from .ai_policy import reject_json_constant

BOOKSHARE_READER_ORIGIN = 'https://read.bookshare.org/'
MAX_HREF_LENGTH = 2048
MAX_FRAGMENT_LENGTH = 512

_BOOKSHARE_ID_RE = re.compile(r'^[1-9][0-9]{0,19}$')
_DRIVE_PREFIX_RE = re.compile(r'^[A-Za-z]:')
_UNSAFE_PATH_CHARS = frozenset('?#&=<>"\'`\\;')
_UNSAFE_FRAGMENT_CHARS = frozenset('#?&=/\\<>"\'`%')


def _has_control_or_surrogate(value: str) -> bool:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return True
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return True
    return False


def validate_bookshare_id(value: Any) -> str:
    """Validate and return a clean positive numeric Bookshare ID string."""
    if isinstance(value, bool):
        raise ValueError('Bookshare ID must be a positive numeric identifier.')
    if isinstance(value, int):
        if value <= 0:
            raise ValueError('Bookshare ID must be a positive numeric identifier.')
        candidate = str(value)
    elif isinstance(value, str):
        candidate = value
    else:
        raise ValueError('Bookshare ID must be a positive numeric identifier.')
    if _has_control_or_surrogate(candidate) or not _BOOKSHARE_ID_RE.fullmatch(candidate):
        raise ValueError('Bookshare ID must contain digits only without leading zeros or separators.')
    return candidate


def safe_bookshare_id(value: Any) -> str | None:
    """Return validated numeric Bookshare ID or ``None`` when invalid/absent."""
    if value is None:
        return None
    try:
        return validate_bookshare_id(value)
    except ValueError:
        return None


def _validate_epub_path(path_part: str) -> str:
    """Validate a clean relative EPUB package member path without fragment or unsafe chars."""
    if not isinstance(path_part, str) or not path_part or len(path_part) > MAX_HREF_LENGTH:
        raise ValueError('EPUB href path must be a non-empty relative path.')
    if _has_control_or_surrogate(path_part):
        raise ValueError('EPUB href contains unsupported control characters.')
    if path_part != path_part.strip() or path_part.startswith('//') or path_part.startswith('/') or '\\' in path_part:
        raise ValueError('EPUB href must be a relative path within the OPF package.')
    if _DRIVE_PREFIX_RE.match(path_part):
        raise ValueError('EPUB href must not use a drive prefix.')
    if any(ch in _UNSAFE_PATH_CHARS for ch in path_part):
        raise ValueError('EPUB href path contains empty or unsafe characters.')

    for candidate in _decode_path_candidates(path_part):
        if _has_control_or_surrogate(candidate):
            raise ValueError('EPUB href path contains unsafe decoded characters.')
        if candidate.startswith('/') or candidate.startswith('\\') or '\\' in candidate or _DRIVE_PREFIX_RE.match(candidate):
            raise ValueError('EPUB href path must stay relative to the OPF package.')
        if any(ch in _UNSAFE_PATH_CHARS for ch in candidate):
            raise ValueError('EPUB href path contains unsafe decoded characters.')
        cand_parsed = urlsplit(candidate)
        if cand_parsed.scheme or cand_parsed.netloc or cand_parsed.query:
            raise ValueError('EPUB href must not encode an external scheme or query.')
        segments = candidate.split('/')
        if any(seg in ('', '.', '..') for seg in segments):
            raise ValueError('EPUB href path must not contain empty or dot traversal segments.')

    return path_part


def validate_epub_href(href: Any) -> str:
    """Validate a relative EPUB OPF spine href (with optional fragment ID).

    Rejects path traversal (``..`` or ``.`` segments), absolute/Windows paths,
    external schemes, protocol-relative URLs, control characters, surrogates,
    and unencoded query/HTML delimiter injection.
    """
    if not isinstance(href, str) or not href or len(href) > MAX_HREF_LENGTH:
        raise ValueError('EPUB href must be a non-empty relative path.')
    if _has_control_or_surrogate(href):
        raise ValueError('EPUB href contains unsupported control characters.')
    if href != href.strip() or href.startswith('//') or href.startswith('/') or '\\' in href:
        raise ValueError('EPUB href must be a relative path within the OPF package.')
    if _DRIVE_PREFIX_RE.match(href):
        raise ValueError('EPUB href must not use a drive prefix.')

    parsed = urlsplit(href)
    if parsed.scheme or parsed.netloc or parsed.query:
        raise ValueError('EPUB href must not include an external scheme, host, or query string.')

    if '#' in href:
        path_part, frag_part = href.split('#', 1)
        if '#' in frag_part:
            raise ValueError('EPUB href must contain at most one fragment identifier.')
        if not frag_part or len(frag_part) > MAX_FRAGMENT_LENGTH:
            raise ValueError('EPUB href fragment identifier must be non-empty and bounded.')
        if any(ch.isspace() for ch in frag_part) or any(ch in _UNSAFE_FRAGMENT_CHARS for ch in frag_part):
            raise ValueError('EPUB href fragment identifier contains unsafe characters.')
        try:
            decoded_frag = unquote(frag_part, errors='strict')
        except UnicodeDecodeError:
            raise ValueError('EPUB href fragment contains invalid percent-encoding.') from None
        if decoded_frag != frag_part:
            raise ValueError('EPUB href fragment must not contain raw percent-encoded delimiters.')
    else:
        path_part = href
        frag_part = None

    _validate_epub_path(path_part)
    return f'{path_part}#{frag_part}' if frag_part is not None else path_part


def _decode_path_candidates(path_part: str) -> tuple[str, ...]:
    candidates = [path_part]
    current = path_part
    for _ in range(2):
        try:
            decoded = unquote(current, errors='strict')
        except UnicodeDecodeError:
            raise ValueError('EPUB href path contains invalid percent-encoding.') from None
        if decoded == current:
            break
        candidates.append(decoded)
        current = decoded
    return tuple(candidates)


def build_bookshare_reader_url(bookshare_id: Any, href: str | None = None) -> str:
    """Build and validate a Bookshare Web Reader URL for a book or EPUB anchor."""
    clean_id = validate_bookshare_id(bookshare_id)
    if href is None:
        return f'{BOOKSHARE_READER_ORIGIN}?bookshareId={clean_id}'
    clean_href = validate_epub_href(href)
    return f'{BOOKSHARE_READER_ORIGIN}?bookshareId={clean_id}&href={quote(clean_href, safe="")}'


def opf_relative_member(opf_member: str, target_member: str) -> str | None:
    """Convert a ZIP-root EPUB member path into a safe OPF-relative href, or ``None``."""
    if not isinstance(opf_member, str) or not isinstance(target_member, str):
        return None
    if not opf_member or not target_member:
        return None
    if _has_control_or_surrogate(opf_member) or _has_control_or_surrogate(target_member):
        return None
    opf_norm = posixpath.normpath(opf_member)
    target_norm = posixpath.normpath(target_member)
    if opf_norm.startswith(('/', '..')) or target_norm.startswith(('/', '..')):
        return None
    opf_dir = posixpath.dirname(opf_norm)
    if opf_dir:
        prefix = opf_dir + '/'
        if not target_norm.startswith(prefix):
            return None
        rel = target_norm[len(prefix):]
    else:
        rel = target_norm
    try:
        return _validate_epub_path(rel)
    except ValueError:
        return None


def spine_hrefs_from_extraction_metadata(metadata: Mapping[str, Any] | None) -> dict[str, str]:
    """Extract ``{zip_member: opf_relative_href}`` for spine documents only."""
    if not isinstance(metadata, Mapping):
        return {}
    raw_map = metadata.get('spine_hrefs')
    if isinstance(raw_map, Mapping):
        result: dict[str, str] = {}
        for zip_member, opf_rel in raw_map.items():
            if not isinstance(zip_member, str) or not zip_member:
                continue
            try:
                result[zip_member] = _validate_epub_path(opf_rel)
            except ValueError:
                continue
        return result

    # Compatibility fallback for already-cached extraction JSONs lacking ``spine_hrefs``.
    packages = metadata.get('packages')
    spine_members = metadata.get('spine_members')
    if not isinstance(packages, list) or not isinstance(spine_members, list):
        return {}
    opf_members = list(
        dict.fromkeys(
            pkg.get('member')
            for pkg in packages
            if isinstance(pkg, Mapping) and isinstance(pkg.get('member'), str) and pkg.get('member')
        )
    )
    if not opf_members:
        return {}
    fallback_result: dict[str, str] = {}
    for member in spine_members:
        if not isinstance(member, str) or not member:
            continue
        matches = [
            rel
            for opf_member in opf_members
            if (rel := opf_relative_member(opf_member, member)) is not None
        ]
        # Only emit a relative href when the owning OPF is unambiguous; otherwise
        # fall back to the book-level URL rather than guessing across packages.
        if len(matches) == 1:
            fallback_result[member] = matches[0]
    return fallback_result


def work_bookshare_id(work: Mapping[str, Any] | None) -> str | None:
    """Return validated numeric Bookshare ID for a Bookshare work, else ``None``."""
    if not isinstance(work, Mapping):
        return None
    meta = work.get('metadata')
    meta_map = meta if isinstance(meta, Mapping) else {}
    provider = meta_map.get('acquisition_provider') or meta_map.get('provider') or work.get('provider')
    if isinstance(provider, str) and provider.strip() and provider.strip().lower() != 'bookshare':
        return None
    candidate = meta_map.get('bookshare_id')
    if candidate is None:
        candidate = work.get('bookshare_id')
    return safe_bookshare_id(candidate)


def work_bookshare_reader_url(work: Mapping[str, Any] | None) -> str | None:
    """Return book-level Bookshare Web Reader URL for a Bookshare work, or ``None``."""
    bid = work_bookshare_id(work)
    if bid is None:
        return None
    return build_bookshare_reader_url(bid)


def load_work_epub_spine_hrefs(
    db: sqlite3.Connection | Any,
    state_dir: Path | None,
    work: Mapping[str, Any] | None,
) -> dict[str, dict[str, str]]:
    """Load per-file ``{zip_member: opf_relative_href}`` maps from shard metadata or cache."""
    by_file: dict[str, dict[str, str]] = {}
    target_db = db
    if db is not None and isinstance(work, Mapping) and isinstance(work.get('id'), str) and work['id']:
        from .exact_index import resolve_work_db

        target_db = resolve_work_db(db, work['id'])
    if target_db is not None:
        try:
            row = target_db.execute("SELECT value FROM metadata WHERE key='epub_spine_hrefs'").fetchone()
        except sqlite3.Error:
            row = None
        if row is not None and row[0]:
            try:
                parsed = json.loads(row[0], parse_constant=reject_json_constant)
            except (ValueError, TypeError, RecursionError):
                parsed = None
            if isinstance(parsed, Mapping):
                for fid, mapping in parsed.items():
                    if not isinstance(fid, str) or not isinstance(mapping, Mapping):
                        continue
                    clean_map: dict[str, str] = {}
                    for zip_member, rel_href in mapping.items():
                        if isinstance(zip_member, str) and isinstance(rel_href, str):
                            try:
                                clean_map[zip_member] = _validate_epub_path(rel_href)
                            except ValueError:
                                continue
                    if clean_map:
                        by_file[fid] = clean_map
                if by_file:
                    return by_file

    if state_dir is None or not isinstance(work, Mapping):
        return by_file
    for file_rec in work.get('files') or ():
        if not isinstance(file_rec, Mapping):
            continue
        fid = file_rec.get('id')
        path_str = str(file_rec.get('path') or '')
        cache_name = file_rec.get('cache')
        if not isinstance(fid, str) or not fid or not path_str.lower().endswith('.epub'):
            continue
        if not isinstance(cache_name, str) or not cache_name:
            continue
        cache_path = state_dir / 'extractions' / cache_name
        try:
            if cache_path.is_symlink() or not cache_path.is_file():
                continue
            with gzip.open(cache_path, 'rt', encoding='utf-8') as handle:
                extraction = json.load(handle, parse_constant=reject_json_constant)
        except (OSError, ValueError, TypeError, EOFError, RecursionError, zlib.error):
            continue
        if isinstance(extraction, Mapping):
            spine_map = spine_hrefs_from_extraction_metadata(extraction.get('metadata'))
            if spine_map:
                by_file[fid] = spine_map
    return by_file


def block_anchor_id(
    block: Mapping[str, Any] | None,
    *,
    fallback_blocks: Iterable[Mapping[str, Any]] = (),
) -> str | None:
    """Return a validated element/page anchor ID for a block without guessing."""
    if not isinstance(block, Mapping):
        return None
    locator = block.get('locator')
    if not isinstance(locator, Mapping):
        return None
    element_id = locator.get('element_id')
    if isinstance(element_id, str) and element_id:
        return element_id
    page = locator.get('page')
    member = locator.get('member')
    file_id = block.get('file_id')
    ordinal = block.get('global_ordinal')
    if page and isinstance(member, str) and member:
        best_ordinal = -1
        best_id: str | None = None
        for candidate in fallback_blocks:
            if not isinstance(candidate, Mapping) or candidate.get('kind') != 'pagebreak':
                continue
            if file_id is not None and candidate.get('file_id') != file_id:
                continue
            cand_loc = candidate.get('locator')
            if not isinstance(cand_loc, Mapping):
                continue
            if cand_loc.get('member') != member or cand_loc.get('page') != page:
                continue
            cand_el = cand_loc.get('element_id')
            if not isinstance(cand_el, str) or not cand_el:
                continue
            cand_ord = candidate.get('global_ordinal')
            if isinstance(ordinal, int) and isinstance(cand_ord, int):
                if cand_ord <= ordinal and cand_ord >= best_ordinal:
                    best_ordinal = cand_ord
                    best_id = cand_el
            elif best_id is None:
                best_id = cand_el
        return best_id
    return None


def derive_block_bookshare_reader_url(
    work: Mapping[str, Any] | None,
    block: Mapping[str, Any] | None,
    epub_spine_hrefs_by_file: Mapping[str, Mapping[str, str]] | None = None,
    *,
    fallback_blocks: Iterable[Mapping[str, Any]] = (),
) -> str | None:
    """Derive deep Bookshare Web Reader URL for a block, or book-level fallback.

    Returns ``None`` for non-Bookshare works or invalid ``bookshare_id``.
    For Bookshare EPUB spine blocks with a valid OPF-relative member path,
    includes ``&href=<encoded_opf_relative_member_and_optional_anchor>``.
    For Bookshare DOCX copies or non-spine blocks, falls back to the book-level URL.
    """
    bid = work_bookshare_id(work)
    if bid is None:
        return None
    book_url = build_bookshare_reader_url(bid)
    if not isinstance(block, Mapping) or not epub_spine_hrefs_by_file:
        return book_url
    if block.get('supplemental') is True:
        return book_url
    file_id = block.get('file_id')
    locator = block.get('locator')
    if not isinstance(file_id, str) or not isinstance(locator, Mapping):
        return book_url
    member = locator.get('member')
    if not isinstance(member, str) or not member:
        return book_url
    file_spine = epub_spine_hrefs_by_file.get(file_id)
    if not file_spine:
        return book_url
    opf_rel = file_spine.get(member)
    if not opf_rel:
        return book_url
    try:
        opf_rel = _validate_epub_path(opf_rel)
    except ValueError:
        return book_url
    anchor = block_anchor_id(block, fallback_blocks=fallback_blocks)
    candidate_href = f'{opf_rel}#{anchor}' if anchor else opf_rel
    try:
        return build_bookshare_reader_url(bid, candidate_href)
    except ValueError:
        # If an untrusted/unusual XML id fails strict fragment validation,
        # never fail or invent an anchor: fall back to the validated spine path.
        try:
            return build_bookshare_reader_url(bid, opf_rel)
        except ValueError:
            return book_url


def resolve_block_bookshare_reader_url(
    db: sqlite3.Connection | Any,
    state_dir: Path | None,
    work: Mapping[str, Any] | None,
    target_block: Mapping[str, Any] | None,
    fallback_blocks: Iterable[Mapping[str, Any]] = (),
    *,
    epub_spine_hrefs: Mapping[str, Mapping[str, str]] | None = None,
) -> str | None:
    """Resolve a block-level Bookshare Web Reader URL with DB pagebreak fallback."""
    if work_bookshare_id(work) is None:
        return None
    spine_map = (
        epub_spine_hrefs
        if epub_spine_hrefs is not None
        else load_work_epub_spine_hrefs(db, state_dir, work)
    )
    resolved_fallback: Iterable[Mapping[str, Any]] = fallback_blocks
    if (
        isinstance(target_block, Mapping)
        and isinstance(target_block.get('locator'), Mapping)
        and target_block['locator'].get('page')
        and not block_anchor_id(target_block, fallback_blocks=fallback_blocks)
        and db is not None
        and isinstance(work, Mapping)
        and isinstance(work.get('id'), str)
        and isinstance(target_block.get('global_ordinal'), int)
    ):
        from . import block_records

        loc = target_block['locator']
        member = loc.get('member')
        page = loc.get('page')
        file_id = target_block.get('file_id')
        if isinstance(member, str) and member and page:
            matched_pb = block_records.find_preceding_pagebreak(
                db,
                work['id'],
                target_block['global_ordinal'],
                member=member,
                page=page,
                file_id=file_id if isinstance(file_id, str) else None,
            )
            if matched_pb is not None:
                resolved_fallback = [matched_pb]
    return derive_block_bookshare_reader_url(
        work,
        target_block,
        spine_map,
        fallback_blocks=resolved_fallback,
    )
