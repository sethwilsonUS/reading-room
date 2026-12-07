"""Pure-stdlib draft snapshot archival, text extraction, and diff reconciliation (ADR 0015).

Supports local ``.docx`` (body, tables, footnotes, and endnotes), ``.md``, and
``.txt`` draft exports without external LLM calls, Google Docs API dependencies,
or imports from ``book_library`` internals.
"""
from __future__ import annotations

from dataclasses import dataclass
import difflib
import errno
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import sys
from typing import Any, Literal, Sequence
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET
import zipfile
import zlib

from .conversations import _DARWIN_ROOT_SYMLINKS, _READ_CHUNK_BYTES, _open_parent_dir_no_symlink
from .models import (
    DRAFT_FORMATS,
    MAX_COMMENT_TEXT,
    MAX_DRAFT_BYTES,
    MAX_EDIT_ANCHOR,
    MAX_EDIT_CONTEXT,
    MAX_EDIT_NOTE,
    MAX_EDIT_TEXT,
    MAX_JSON_DEPTH,
    MAX_PROOFREAD_COMMENTS,
    MAX_PROOFREAD_EDITS,
    PROOFREAD_CATEGORIES,
    PROOFREAD_CLASSIFICATIONS,
    SNAPSHOTS_DIRNAME,
    WorkRecordEntry,
    _assert_utf8_encodable,
    is_strict_int,
    validate_identifier,
    validate_line,
    validate_multiline,
)

DRAFT_META_FILENAME = 'meta.json'
DRAFT_ARCHIVE_FILENAMES: dict[str, str] = {
    'docx': 'draft.docx',
    'md': 'draft.md',
    'txt': 'draft.txt',
}
_DOCX_W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
_DOCX_MATH_T = '{http://schemas.openxmlformats.org/officeDocument/2006/math}t'
_MAX_DOCX_MEMBERS = 100_000
_MAX_DOCX_EXPANDED_BYTES = 256 * 1024 * 1024
_MAX_DOCX_XML_BYTES = 64 * 1024 * 1024
_MAX_DOCX_XML_DEPTH = 4_096
_MAX_EDIT_PAYLOAD_BYTES = 2 * 1024 * 1024
_MAX_DIFF_LINE_PRODUCT = 16_000_000
_MAX_DIFF_TOKEN_PRODUCT = 2_000_000
_TOKEN_RE = re.compile(r'\w+|[^\w\s]|\s+')
_BLANK_LINE_SPLIT_RE = re.compile(r'\n{2,}')
_SNAPSHOT_ID_RE = re.compile(r'^snap_[a-f0-9]{24}$')
_PARAGRAPH_ANCHOR_RE = re.compile(r'^(?:paragraph|para|p)\s*#?\s*([1-9][0-9]*)\b', re.IGNORECASE)
_NOTE_ANCHOR_RE = re.compile(r'^(footnote|endnote|note)\s*#?\s*([A-Za-z0-9_-]+)\b', re.IGNORECASE)


@dataclass(frozen=True)
class DraftSegment:
    """One extracted paragraph or note unit from a draft export."""

    section: Literal['body', 'footnote', 'endnote']
    index: int
    note_id: str | None
    text: str


@dataclass(frozen=True)
class ExtractedDraft:
    """Normalized body and note text extracted from a local draft file."""

    draft_format: Literal['docx', 'md', 'txt']
    segments: tuple[DraftSegment, ...]
    body_text: str
    footnotes_text: str
    full_text: str
    body_paragraph_count: int
    footnote_count: int
    char_count: int
    extracted_text_sha256: str


def snapshot_id_from_sha256(content_sha256: str) -> str:
    if not isinstance(content_sha256, str) or not re.fullmatch(r'[a-f0-9]{64}', content_sha256):
        raise ValueError('Draft snapshot SHA-256 must be 64 lowercase hexadecimal characters.')
    return f'snap_{content_sha256[:24]}'


def validate_snapshot_id(value: Any) -> str:
    if not isinstance(value, str) or not _SNAPSHOT_ID_RE.fullmatch(value):
        raise ValueError('Invalid draft snapshot identifier (expected snap_<24 hex chars>).')
    return value


def normalize_draft_format(path: Path | str) -> Literal['docx', 'md', 'txt']:
    suffix = Path(path).suffix.lower()
    if suffix == '.docx':
        return 'docx'
    if suffix in ('.md', '.markdown'):
        return 'md'
    if suffix == '.txt':
        return 'txt'
    raise ValueError('Draft file must be a .docx, .md, or .txt file.')


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f'Invalid JSON constant {token!r}.')


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON key {key!r}.')
        result[key] = value
    return result


def validate_json_depth_and_utf8(value: Any, label: str, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Iteratively reject excessive JSON nesting depth and unpaired UTF-16 surrogates."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f'{label} exceeds maximum JSON nesting depth of {max_depth}.')
        if isinstance(current, str):
            _assert_utf8_encodable(current, label)
        elif isinstance(current, dict):
            next_depth = depth + 1
            for key, item in current.items():
                stack.append((key, next_depth))
                stack.append((item, next_depth))
        elif isinstance(current, list):
            next_depth = depth + 1
            for item in current:
                stack.append((item, next_depth))


def parse_proofread_payload_json(
    raw: str,
    *,
    label: str = 'Proofread edits JSON',
    max_bytes: int = _MAX_EDIT_PAYLOAD_BYTES,
) -> Any:
    """Parse proofreading JSON strictly, enforcing iterative depth, constants, and UTF-8 rules."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f'{label} cannot be empty.')
    _assert_utf8_encodable(raw, label)
    if len(raw.encode('utf-8')) > max_bytes:
        raise ValueError(f'{label} must be at most {max_bytes:,} bytes.')
    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant, object_pairs_hook=_reject_duplicate_keys)
    except RecursionError:
        raise ValueError(f'{label} exceeds maximum JSON nesting depth of {MAX_JSON_DEPTH}.') from None
    except ValueError as exc:
        raise ValueError(f'{label} must contain valid JSON ({exc}).') from None
    validate_json_depth_and_utf8(parsed, label, max_depth=MAX_JSON_DEPTH)
    return parsed


def _validate_preserved_multiline(value: Any, label: str, *, maximum: int, allow_empty: bool = False) -> str:
    """Validate multiline edit text while preserving significant leading/trailing whitespace."""
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text.')
    _assert_utf8_encodable(value, label)
    normalized = value.replace('\r\n', '\n').replace('\r', '\n')
    if any((ord(ch) < 32 and ch not in ('\n', '\t')) or ord(ch) == 127 for ch in normalized):
        raise ValueError(f'{label} cannot contain control characters.')
    if not allow_empty and normalized == '':
        raise ValueError(f'{label} is required.')
    if len(normalized) > maximum:
        raise ValueError(f'{label} must be at most {maximum:,} characters.')
    return normalized


def validate_proofread_payload(raw_payload: Any) -> dict[str, Any]:
    """Validate structured proofreading output, keeping mechanics edits separate from substantive comments."""
    validate_json_depth_and_utf8(raw_payload, 'Proofread payload', max_depth=MAX_JSON_DEPTH)
    if isinstance(raw_payload, list):
        raw_edits: Any = raw_payload
        raw_comments: Any = []
    elif isinstance(raw_payload, dict):
        unknown_top = sorted(set(raw_payload.keys()) - {'edits', 'comments'})
        if unknown_top:
            raise ValueError(
                f"Unsupported proofreading payload key(s): {', '.join(unknown_top)}. "
                "Supported keys are 'edits' and 'comments'."
            )
        raw_edits = raw_payload.get('edits', [])
        raw_comments = raw_payload.get('comments', [])
    else:
        raise ValueError("Proofread edits must be a JSON object with 'edits'/'comments' or a JSON array of edits.")

    if not isinstance(raw_edits, list):
        raise ValueError("Proofread 'edits' must be a JSON array.")
    if not isinstance(raw_comments, list):
        raise ValueError("Proofread 'comments' must be a JSON array.")
    if len(raw_edits) > MAX_PROOFREAD_EDITS:
        raise ValueError(f'Proofread pass cannot exceed {MAX_PROOFREAD_EDITS} mechanics edits.')
    if len(raw_comments) > MAX_PROOFREAD_COMMENTS:
        raise ValueError(f'Proofread pass cannot exceed {MAX_PROOFREAD_COMMENTS} substantive comments.')

    allowed_edit_keys = {'edit_id', 'before', 'after', 'category', 'anchor', 'context', 'note'}
    edits: list[dict[str, Any]] = []
    seen_edit_ids: set[str] = set()
    for idx, item in enumerate(raw_edits, start=1):
        if not isinstance(item, dict):
            raise ValueError(f'Edit #{idx} must be a JSON object.')
        unknown_edit = sorted(set(item.keys()) - allowed_edit_keys)
        if unknown_edit:
            raise ValueError(f"Edit #{idx} contains unsupported key(s): {', '.join(unknown_edit)}.")
        if 'before' not in item:
            raise ValueError(f"Edit #{idx} is missing required field 'before'.")
        if 'after' not in item:
            raise ValueError(f"Edit #{idx} is missing required field 'after'.")
        if 'category' not in item:
            raise ValueError(f"Edit #{idx} is missing required field 'category'.")

        before = _validate_preserved_multiline(item['before'], f'Edit #{idx} before', maximum=MAX_EDIT_TEXT, allow_empty=False)
        after = _validate_preserved_multiline(item['after'], f'Edit #{idx} after', maximum=MAX_EDIT_TEXT, allow_empty=True)
        if before == after:
            raise ValueError(f"Edit #{idx} 'before' and 'after' must differ.")

        raw_cat = item['category']
        if not isinstance(raw_cat, str):
            raise ValueError(f"Edit #{idx} category must be one of: {', '.join(PROOFREAD_CATEGORIES)}.")
        category = raw_cat.strip().lower()
        if category not in PROOFREAD_CATEGORIES:
            raise ValueError(
                f"Edit #{idx} category {raw_cat!r} is unsupported. "
                f"Mechanics edits only allow: {', '.join(PROOFREAD_CATEGORIES)}. "
                "Place substantive observations in 'comments'."
            )

        raw_eid = item.get('edit_id')
        if raw_eid is not None:
            edit_id = validate_identifier(raw_eid, f'Edit #{idx} edit_id')
        else:
            edit_id = f'edit_{idx:03d}'
        if edit_id in seen_edit_ids:
            raise ValueError(f'Duplicate edit_id {edit_id!r} in proofreading pass.')
        seen_edit_ids.add(edit_id)

        anchor = (
            validate_line(item['anchor'], f'Edit #{idx} anchor', maximum=MAX_EDIT_ANCHOR, required=False)
            if item.get('anchor') is not None
            else ''
        )
        context = (
            validate_multiline(item['context'], f'Edit #{idx} context', maximum=MAX_EDIT_CONTEXT, required=False)
            if item.get('context') is not None
            else ''
        )
        note = (
            validate_multiline(item['note'], f'Edit #{idx} note', maximum=MAX_EDIT_NOTE, required=False)
            if item.get('note') is not None
            else ''
        )
        edits.append({
            'edit_id': edit_id,
            'before': before,
            'after': after,
            'category': category,
            'anchor': anchor,
            'context': context,
            'note': note,
        })

    allowed_comment_keys = {'comment_id', 'comment', 'text', 'anchor', 'topic'}
    comments: list[dict[str, Any]] = []
    seen_comment_ids: set[str] = set()
    for idx, item in enumerate(raw_comments, start=1):
        if isinstance(item, str):
            body = validate_multiline(item, f'Comment #{idx}', maximum=MAX_COMMENT_TEXT, required=True)
            comment_id = f'comment_{idx:03d}'
            anchor = ''
            topic = ''
        elif isinstance(item, dict):
            unknown_comment = sorted(set(item.keys()) - allowed_comment_keys)
            if unknown_comment:
                raise ValueError(f"Comment #{idx} contains unsupported key(s): {', '.join(unknown_comment)}.")
            if 'comment' in item and 'text' in item:
                raise ValueError(f"Comment #{idx} should specify 'comment' or 'text', not both.")
            raw_body = item.get('comment', item.get('text'))
            body = validate_multiline(raw_body, f'Comment #{idx}', maximum=MAX_COMMENT_TEXT, required=True)
            raw_cid = item.get('comment_id')
            comment_id = validate_identifier(raw_cid, f'Comment #{idx} comment_id') if raw_cid is not None else f'comment_{idx:03d}'
            anchor = (
                validate_line(item['anchor'], f'Comment #{idx} anchor', maximum=MAX_EDIT_ANCHOR, required=False)
                if item.get('anchor') is not None
                else ''
            )
            topic = (
                validate_line(item['topic'], f'Comment #{idx} topic', maximum=120, required=False)
                if item.get('topic') is not None
                else ''
            )
        else:
            raise ValueError(f'Comment #{idx} must be a text string or JSON object.')
        if comment_id in seen_comment_ids:
            raise ValueError(f'Duplicate comment_id {comment_id!r} in proofreading pass.')
        seen_comment_ids.add(comment_id)
        comments.append({
            'comment_id': comment_id,
            'comment': body,
            'anchor': anchor,
            'topic': topic,
        })

    return {'edits': edits, 'comments': comments}


def read_draft_source_file(
    source_path: Path | str,
    *,
    max_bytes: int = MAX_DRAFT_BYTES,
) -> tuple[bytes, str, str, Literal['docx', 'md', 'txt'], str, str]:
    """Read a local draft file safely without following symlinks or mutating it.

    Returns ``(raw_bytes, sha256_hex, snapshot_id, draft_format, display_path, leaf_name)``.
    """
    if isinstance(source_path, Path):
        raw_str = str(source_path)
    elif isinstance(source_path, str):
        raw_str = source_path
    else:
        raise ValueError('Draft file path must be a string or Path.')

    if not raw_str or not raw_str.strip():
        raise ValueError('Provide --draft with the path to a .docx, .md, or .txt draft file.')
    _assert_utf8_encodable(raw_str, 'Draft file path')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_str):
        raise ValueError('Draft file path cannot contain control characters.')
    if raw_str.endswith('/') or (os.sep != '/' and raw_str.endswith(os.sep)):
        raise ValueError('Draft file path must be a regular file, not a directory.')

    candidate = Path(raw_str).expanduser()
    if '..' in candidate.parts:
        raise ValueError('Draft file path cannot contain parent-directory traversal ("..").')
    leaf_name = candidate.name
    if not leaf_name or leaf_name in ('.', '..'):
        raise ValueError('Draft file path must be a regular file, not a directory.')
    draft_format = normalize_draft_format(candidate)

    try:
        parent_fd = _open_parent_dir_no_symlink(candidate.parent, 'Draft source directory')
    except FileNotFoundError:
        raise ValueError(f'Draft file does not exist: {raw_str}') from None

    hasher = hashlib.sha256()
    chunks: list[bytes] = []
    total = 0
    fd = -1
    try:
        try:
            link_stat = os.lstat(leaf_name, dir_fd=parent_fd)
        except FileNotFoundError:
            raise ValueError(f'Draft file does not exist: {raw_str}') from None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError('Draft file must be an ordinary regular file, not a symlink.') from None
            raise ValueError(f'Could not inspect draft file ({exc.strerror or exc}).') from None

        if stat.S_ISLNK(link_stat.st_mode):
            raise ValueError('Draft file must be an ordinary regular file, not a symlink.')
        if not stat.S_ISREG(link_stat.st_mode):
            raise ValueError('Draft file must be an ordinary regular file.')

        open_flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        try:
            fd = os.open(leaf_name, open_flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError('Draft file must be an ordinary regular file, not a symlink.') from None
            if exc.errno == errno.ENXIO:
                raise ValueError('Draft file must be an ordinary regular file.') from None
            raise ValueError(f'Could not open draft file ({exc.strerror or exc}).') from None

        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Draft file must be an ordinary regular file.')
        if st.st_size > max_bytes:
            raise ValueError(f'Draft file exceeds maximum supported size ({max_bytes:,} bytes).')

        while True:
            chunk = os.read(fd, _READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f'Draft file exceeds maximum supported size ({max_bytes:,} bytes).')
            hasher.update(chunk)
            chunks.append(chunk)
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(parent_fd)

    raw_bytes = b''.join(chunks)
    sha256_hex = hasher.hexdigest()
    snap_id = snapshot_id_from_sha256(sha256_hex)
    return raw_bytes, sha256_hex, snap_id, draft_format, raw_str, leaf_name


def _safe_zip_member(name: str) -> None:
    if not name or len(name) >= 4096:
        raise ValueError('Invalid DOCX ZIP member name.')
    if name.startswith('/') or re.match(r'^[A-Za-z]:', name):
        raise ValueError('Absolute DOCX ZIP member path is not allowed.')
    if '\\' in name or '\x00' in name:
        raise ValueError('Unsafe DOCX ZIP member path.')
    if any(part in ('', '.', '..') for part in name.rstrip('/').split('/')):
        raise ValueError('Unsafe DOCX ZIP member path traversal.')


def _read_docx_xml(zf: zipfile.ZipFile, member: str, names: set[str]) -> ET.Element:
    _safe_zip_member(member)
    if member not in names:
        raise ValueError(f'Missing required DOCX member: {member}')
    info = zf.getinfo(member)
    if info.file_size > _MAX_DOCX_XML_BYTES:
        raise ValueError(f'DOCX XML member is too large: {member}')
    try:
        raw = zf.read(member)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
        raise ValueError(f'Corrupt DOCX member {member!r}: {exc}') from None
    if len(raw) > _MAX_DOCX_XML_BYTES:
        raise ValueError(f'DOCX XML member is too large: {member}')
    upper = raw.upper()
    if b'<!ENTITY' in upper or b'<!DOCTYPE' in upper:
        raise ValueError('DOCX XML entity or doctype declarations are unsupported.')
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f'Invalid XML in DOCX member {member}: {exc}') from None


def _docx_paragraph_text(paragraph: ET.Element, *, base_depth: int = 0) -> str:
    tokens: list[str] = []
    stack: list[tuple[ET.Element, int]] = [(paragraph, base_depth)]
    while stack:
        element, depth = stack.pop()
        if depth > _MAX_DOCX_XML_DEPTH:
            raise ValueError('DOCX XML nesting depth limit exceeded.')
        if element.tag in (_DOCX_W + 'del', _DOCX_W + 'moveFrom'):
            continue
        if element.tag in (_DOCX_W + 't', _DOCX_MATH_T):
            tokens.append(element.text or '')
            continue
        if element.tag == _DOCX_W + 'tab':
            tokens.append('\t')
        elif element.tag in (_DOCX_W + 'br', _DOCX_W + 'cr'):
            tokens.append('\n')
        elif element.tag == _DOCX_W + 'noBreakHyphen':
            tokens.append('\u2011')
        elif element.tag == _DOCX_W + 'softHyphen':
            tokens.append('\u00ad')
        next_depth = depth + 1
        for child in reversed(list(element)):
            stack.append((child, next_depth))
    return ''.join(tokens).replace('\r\n', '\n').replace('\r', '\n')


def _walk_docx_container(
    container: ET.Element,
    *,
    section: Literal['body', 'footnote', 'endnote'],
    note_id: str | None,
    segments: list[DraftSegment],
    counters: dict[str, int],
) -> None:
    stack: list[tuple[ET.Element, int]] = [(child, 1) for child in reversed(list(container))]
    while stack:
        child, depth = stack.pop()
        if depth > _MAX_DOCX_XML_DEPTH:
            raise ValueError('DOCX XML nesting depth limit exceeded.')
        if child.tag == _DOCX_W + 'p':
            text = _docx_paragraph_text(child, base_depth=depth)
            if text.strip():
                counters[section] = counters.get(section, 0) + 1
                segments.append(
                    DraftSegment(
                        section=section,
                        index=counters[section],
                        note_id=note_id,
                        text=text,
                    )
                )
        elif child.tag == _DOCX_W + 'tbl':
            row_texts: list[str] = []
            for tr in child.findall(_DOCX_W + 'tr'):
                cell_texts: list[str] = []
                for tc in tr.findall(_DOCX_W + 'tc'):
                    paras = [_docx_paragraph_text(p, base_depth=depth + 2) for p in tc.iter(_DOCX_W + 'p')]
                    cell_texts.append('\n'.join(p for p in paras if p))
                row_texts.append('\t'.join(cell_texts))
            table_text = '\n'.join(r for r in row_texts if r.strip())
            if table_text.strip():
                counters[section] = counters.get(section, 0) + 1
                segments.append(
                    DraftSegment(
                        section=section,
                        index=counters[section],
                        note_id=note_id,
                        text=table_text,
                    )
                )
        elif child.tag not in (_DOCX_W + 'sectPr', _DOCX_W + 'del', _DOCX_W + 'moveFrom'):
            next_depth = depth + 1
            for nested in reversed(list(child)):
                stack.append((nested, next_depth))


def extract_draft_text(raw_bytes: bytes, draft_format: str) -> ExtractedDraft:
    """Extract normalized body and footnote/endnote text from a `.docx`, `.md`, or `.txt` file."""
    if draft_format not in DRAFT_FORMATS:
        raise ValueError(f"Unsupported draft format {draft_format!r}. Expected docx, md, or txt.")

    if draft_format in ('md', 'txt'):
        try:
            decoded = raw_bytes.decode('utf-8')
        except UnicodeDecodeError:
            raise ValueError(f'Draft .{draft_format} file must be valid UTF-8.') from None
        _assert_utf8_encodable(decoded, 'Draft text')
        if '\x00' in decoded:
            raise ValueError(f'Draft .{draft_format} file cannot contain NUL bytes.')
        normalized = decoded.replace('\r\n', '\n').replace('\r', '\n')
        raw_paras = [p for p in _BLANK_LINE_SPLIT_RE.split(normalized.strip()) if p.strip()] if normalized.strip() else []
        segments = tuple(
            DraftSegment(section='body', index=idx, note_id=None, text=para)
            for idx, para in enumerate(raw_paras, start=1)
        )
        full_text = normalized
        body_text = normalized
        footnotes_text = ''
        text_sha = hashlib.sha256(full_text.encode('utf-8')).hexdigest()
        return ExtractedDraft(
            draft_format=draft_format,  # type: ignore[arg-type]
            segments=segments,
            body_text=body_text,
            footnotes_text=footnotes_text,
            full_text=full_text,
            body_paragraph_count=len(segments),
            footnote_count=0,
            char_count=len(full_text),
            extracted_text_sha256=text_sha,
        )

    # .docx extraction
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile:
        raise ValueError('Draft .docx file is not a valid ZIP/DOCX package.') from None

    segments_list: list[DraftSegment] = []
    counters: dict[str, int] = {'body': 0, 'footnote': 0, 'endnote': 0}
    with zf:
        infos = zf.infolist()
        names_list = [info.filename for info in infos]
        if len(infos) > _MAX_DOCX_MEMBERS:
            raise ValueError('DOCX package member limit exceeded.')
        if len(names_list) != len(set(names_list)):
            raise ValueError('DOCX package contains duplicate member names.')
        if sum(info.file_size for info in infos) > _MAX_DOCX_EXPANDED_BYTES:
            raise ValueError('DOCX package expanded-size limit exceeded.')
        for info in infos:
            _safe_zip_member(info.filename)
            if info.flag_bits & 1:
                raise ValueError('Encrypted DOCX packages are unsupported.')
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError('DOCX package contains a symlink member.')
        names = set(names_list)

        document = _read_docx_xml(zf, 'word/document.xml', names)
        if document.tag != _DOCX_W + 'document':
            raise ValueError('Invalid Word document root in word/document.xml.')
        body = document.find(_DOCX_W + 'body')
        if body is None:
            raise ValueError('Missing Word document body in word/document.xml.')
        _walk_docx_container(body, section='body', note_id=None, segments=segments_list, counters=counters)

        note_ids_seen: set[tuple[str, str]] = set()
        for note_kind in ('footnote', 'endnote'):
            member = f'word/{note_kind}s.xml'
            if member not in names:
                continue
            notes_root = _read_docx_xml(zf, member, names)
            for note_el in notes_root:
                note_type = note_el.get(_DOCX_W + 'type', 'normal')
                if note_type != 'normal':
                    continue
                nid = note_el.get(_DOCX_W + 'id')
                before_len = len(segments_list)
                _walk_docx_container(
                    note_el,
                    section=note_kind,  # type: ignore[arg-type]
                    note_id=nid,
                    segments=segments_list,
                    counters=counters,
                )
                if len(segments_list) > before_len and nid is not None:
                    note_ids_seen.add((note_kind, nid))

    segments = tuple(segments_list)
    body_parts = [seg.text for seg in segments if seg.section == 'body']
    note_parts = [
        f'[{seg.section.capitalize()} {seg.note_id}] {seg.text}' if seg.note_id else seg.text
        for seg in segments
        if seg.section != 'body'
    ]
    body_text = '\n\n'.join(body_parts)
    footnotes_text = '\n\n'.join(note_parts)
    if body_text and footnotes_text:
        full_text = f'{body_text}\n\n{footnotes_text}'
    else:
        full_text = body_text or footnotes_text
    text_sha = hashlib.sha256(full_text.encode('utf-8')).hexdigest()
    return ExtractedDraft(
        draft_format='docx',
        segments=segments,
        body_text=body_text,
        footnotes_text=footnotes_text,
        full_text=full_text,
        body_paragraph_count=counters['body'],
        footnote_count=len(note_ids_seen) if note_ids_seen else (counters['footnote'] + counters['endnote']),
        char_count=len(full_text),
        extracted_text_sha256=text_sha,
    )


@dataclass(frozen=True)
class _CharOpcode:
    tag: Literal['equal', 'replace', 'delete', 'insert']
    s_start: int
    s_end: int
    c_start: int
    c_end: int
    oversized: bool = False


def _tokenize_with_offsets(text: str, *, base_offset: int = 0) -> list[tuple[str, int, int]]:
    return [(m.group(0), base_offset + m.start(), base_offset + m.end()) for m in _TOKEN_RE.finditer(text)]


def _token_diff_span(
    snapshot_text: str,
    current_text: str,
    s_start: int,
    s_end: int,
    c_start: int,
    c_end: int,
    ops: list[_CharOpcode],
) -> None:
    if s_start == s_end and c_start == c_end:
        return
    if s_start == s_end:
        ops.append(_CharOpcode(tag='insert', s_start=s_start, s_end=s_end, c_start=c_start, c_end=c_end))
        return
    if c_start == c_end:
        ops.append(_CharOpcode(tag='delete', s_start=s_start, s_end=s_end, c_start=c_start, c_end=c_end))
        return
    s_tokens = _tokenize_with_offsets(snapshot_text[s_start:s_end], base_offset=s_start)
    c_tokens = _tokenize_with_offsets(current_text[c_start:c_end], base_offset=c_start)

    pre = 0
    limit = min(len(s_tokens), len(c_tokens))
    while pre < limit and s_tokens[pre][0] == c_tokens[pre][0]:
        pre += 1

    suf = 0
    rem = min(len(s_tokens) - pre, len(c_tokens) - pre)
    while suf < rem and s_tokens[len(s_tokens) - 1 - suf][0] == c_tokens[len(c_tokens) - 1 - suf][0]:
        suf += 1

    if pre > 0:
        ops.append(
            _CharOpcode(
                tag='equal',
                s_start=s_start,
                s_end=s_tokens[pre - 1][2],
                c_start=c_start,
                c_end=c_tokens[pre - 1][2],
            )
        )

    s_mid_end = len(s_tokens) - suf
    c_mid_end = len(c_tokens) - suf
    s_mid = s_tokens[pre:s_mid_end]
    c_mid = c_tokens[pre:c_mid_end]

    mid_s0 = s_tokens[pre - 1][2] if pre > 0 else s_start
    mid_s1 = s_tokens[s_mid_end][1] if suf > 0 else s_end
    mid_c0 = c_tokens[pre - 1][2] if pre > 0 else c_start
    mid_c1 = c_tokens[c_mid_end][1] if suf > 0 else c_end

    if not s_mid and c_mid:
        ops.append(_CharOpcode(tag='insert', s_start=mid_s0, s_end=mid_s1, c_start=mid_c0, c_end=mid_c1))
    elif s_mid and not c_mid:
        ops.append(_CharOpcode(tag='delete', s_start=mid_s0, s_end=mid_s1, c_start=mid_c0, c_end=mid_c1))
    elif s_mid and c_mid:
        if len(s_mid) * len(c_mid) > _MAX_DIFF_TOKEN_PRODUCT:
            ops.append(
                _CharOpcode(
                    tag='replace',
                    s_start=mid_s0,
                    s_end=mid_s1,
                    c_start=mid_c0,
                    c_end=mid_c1,
                    oversized=True,
                )
            )
        else:
            def _ms(idx: int) -> int:
                if idx <= 0:
                    return mid_s0
                if idx >= len(s_mid):
                    return mid_s1
                return s_mid[idx][1]

            def _mc(idx: int) -> int:
                if idx <= 0:
                    return mid_c0
                if idx >= len(c_mid):
                    return mid_c1
                return c_mid[idx][1]

            matcher = difflib.SequenceMatcher(
                None,
                [tok[0] for tok in s_mid],
                [tok[0] for tok in c_mid],
                autojunk=False,
            )
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                ops.append(
                    _CharOpcode(
                        tag=tag,  # type: ignore[arg-type]
                        s_start=_ms(i1),
                        s_end=_ms(i2),
                        c_start=_mc(j1),
                        c_end=_mc(j2),
                    )
                )

    if suf > 0:
        ops.append(
            _CharOpcode(
                tag='equal',
                s_start=s_tokens[s_mid_end][1],
                s_end=s_end,
                c_start=c_tokens[c_mid_end][1],
                c_end=c_end,
            )
        )


def _compute_char_opcodes(snapshot_text: str, current_text: str) -> list[_CharOpcode]:
    if not snapshot_text and not current_text:
        return []
    if snapshot_text == current_text:
        return [_CharOpcode(tag='equal', s_start=0, s_end=len(snapshot_text), c_start=0, c_end=len(current_text))]

    s_lines = snapshot_text.splitlines(keepends=True)
    c_lines = current_text.splitlines(keepends=True)

    s_offsets = [0]
    for ln in s_lines:
        s_offsets.append(s_offsets[-1] + len(ln))
    c_offsets = [0]
    for ln in c_lines:
        c_offsets.append(c_offsets[-1] + len(ln))

    l_pre = 0
    l_lim = min(len(s_lines), len(c_lines))
    while l_pre < l_lim and s_lines[l_pre] == c_lines[l_pre]:
        l_pre += 1

    l_suf = 0
    l_rem = min(len(s_lines) - l_pre, len(c_lines) - l_pre)
    while l_suf < l_rem and s_lines[len(s_lines) - 1 - l_suf] == c_lines[len(c_lines) - 1 - l_suf]:
        l_suf += 1

    ops: list[_CharOpcode] = []
    if l_pre > 0:
        ops.append(
            _CharOpcode(
                tag='equal',
                s_start=0,
                s_end=s_offsets[l_pre],
                c_start=0,
                c_end=c_offsets[l_pre],
            )
        )

    s_mid_end = len(s_lines) - l_suf
    c_mid_end = len(c_lines) - l_suf
    s_mid = s_lines[l_pre:s_mid_end]
    c_mid = c_lines[l_pre:c_mid_end]

    if s_mid or c_mid:
        if len(s_mid) * len(c_mid) <= _MAX_DIFF_LINE_PRODUCT and max(len(s_mid), len(c_mid)) <= 8_000:
            line_matcher = difflib.SequenceMatcher(None, s_mid, c_mid, autojunk=False)
            for tag, i1, i2, j1, j2 in line_matcher.get_opcodes():
                hs0 = s_offsets[l_pre + i1]
                hs1 = s_offsets[l_pre + i2]
                hc0 = c_offsets[l_pre + j1]
                hc1 = c_offsets[l_pre + j2]
                if tag == 'equal':
                    ops.append(_CharOpcode(tag='equal', s_start=hs0, s_end=hs1, c_start=hc0, c_end=hc1))
                else:
                    _token_diff_span(snapshot_text, current_text, hs0, hs1, hc0, hc1, ops)
        else:
            _token_diff_span(
                snapshot_text,
                current_text,
                s_offsets[l_pre],
                s_offsets[s_mid_end],
                c_offsets[l_pre],
                c_offsets[c_mid_end],
                ops,
            )

    if l_suf > 0:
        ops.append(
            _CharOpcode(
                tag='equal',
                s_start=s_offsets[s_mid_end],
                s_end=len(snapshot_text),
                c_start=c_offsets[c_mid_end],
                c_end=len(current_text),
            )
        )
    return ops


def _find_all_occurrences(haystack: str, needle: str) -> list[tuple[int, int]]:
    if not needle:
        return []
    spans: list[tuple[int, int]] = []
    start = 0
    step = len(needle)
    while True:
        idx = haystack.find(needle, start)
        if idx == -1:
            break
        spans.append((idx, idx + step))
        start = idx + 1
    return spans


def _segment_char_ranges(full_text: str, extracted: ExtractedDraft) -> list[tuple[DraftSegment, int, int]]:
    ranges: list[tuple[DraftSegment, int, int]] = []
    cursor = 0
    for seg in extracted.segments:
        needle = (
            f'[{seg.section.capitalize()} {seg.note_id}] {seg.text}'
            if seg.section != 'body' and seg.note_id
            else seg.text
        )
        pos = full_text.find(needle, cursor)
        if pos == -1 and seg.section != 'body':
            pos = full_text.find(seg.text, cursor)
            if pos != -1:
                ranges.append((seg, pos, pos + len(seg.text)))
                cursor = pos + len(seg.text)
                continue
        if pos != -1:
            if seg.section != 'body' and seg.note_id:
                prefix = f'[{seg.section.capitalize()} {seg.note_id}] '
                text_start = pos + len(prefix)
                ranges.append((seg, text_start, text_start + len(seg.text)))
                cursor = text_start + len(seg.text)
            else:
                ranges.append((seg, pos, pos + len(seg.text)))
                cursor = pos + len(seg.text)
    return ranges


def _filter_by_anchor(
    candidates: list[tuple[int, int]],
    anchor: str,
    seg_ranges: list[tuple[DraftSegment, int, int]],
) -> list[tuple[int, int]]:
    if not anchor or not seg_ranges:
        return candidates
    m_para = _PARAGRAPH_ANCHOR_RE.match(anchor.strip())
    if m_para:
        target_idx = int(m_para.group(1))
        matching_ranges = [
            (s, e) for seg, s, e in seg_ranges if seg.section == 'body' and seg.index == target_idx
        ]
        if matching_ranges:
            return [
                span for span in candidates
                if any(rs <= span[0] and span[1] <= re_ for rs, re_ in matching_ranges)
            ]
    m_note = _NOTE_ANCHOR_RE.match(anchor.strip())
    if m_note:
        note_kind = m_note.group(1).casefold()
        target_nid = m_note.group(2)
        matching_ranges = []
        for seg, s, e in seg_ranges:
            if seg.section == 'body':
                continue
            if note_kind in ('footnote', 'endnote') and seg.section != note_kind:
                continue
            if seg.note_id is not None:
                if seg.note_id == target_nid:
                    matching_ranges.append((s, e))
            elif note_kind == 'note' and str(seg.index) == target_nid:
                matching_ranges.append((s, e))
        if matching_ranges:
            return [
                span for span in candidates
                if any(rs <= span[0] and span[1] <= re_ for rs, re_ in matching_ranges)
            ]
    anchor_cf = anchor.strip().casefold()
    matching_ranges = [(s, e) for seg, s, e in seg_ranges if anchor_cf in seg.text.casefold()]
    if matching_ranges:
        return [
            span for span in candidates
            if any(rs <= span[0] and span[1] <= re_ for rs, re_ in matching_ranges)
        ]
    return candidates


def _locate_edit_in_snapshot(
    edit: dict[str, Any],
    snapshot_text: str,
    seg_ranges: list[tuple[DraftSegment, int, int]],
) -> tuple[tuple[int, int] | None, str | None]:
    before = edit['before']
    candidates = _find_all_occurrences(snapshot_text, before)
    if not candidates:
        return None, 'before_not_found_in_snapshot'
    if len(candidates) == 1:
        return candidates[0], None

    context = edit.get('context') or ''
    if context:
        ctx_spans = _find_all_occurrences(snapshot_text, context)
        if ctx_spans:
            filtered = [
                span for span in candidates
                if any(cs <= span[0] and span[1] <= ce for cs, ce in ctx_spans)
            ]
            if len(filtered) == 1:
                return filtered[0], None
            if filtered:
                candidates = filtered

    anchor = edit.get('anchor') or ''
    if anchor and len(candidates) > 1:
        filtered = _filter_by_anchor(candidates, anchor, seg_ranges)
        if len(filtered) == 1:
            return filtered[0], None
        if filtered:
            candidates = filtered

    return None, 'multiple_snapshot_matches'


def _boundary_insert_applies(
    *,
    op_s_start: int,
    inserted_text: str,
    s_start: int,
    s_end: int,
    before: str,
    after: str,
) -> bool:
    if s_start < op_s_start < s_end:
        return True
    if after == before or not inserted_text:
        return False
    if op_s_start == s_end:
        if len(after) > len(before) and after.startswith(before):
            return True
        return not inserted_text[:1].isspace()
    if op_s_start == s_start:
        if len(after) > len(before) and after.endswith(before):
            return True
        return not inserted_text[-1:].isspace()
    return False


def _render_region_variant(
    *,
    snapshot_text: str,
    reg_s_start: int,
    reg_s_end: int,
    participants: list[tuple[tuple[int, int], str, str, bool]],
) -> str:
    parts: list[str] = []
    cursor = reg_s_start
    for (p_start, p_end), p_before, p_after, use_after in sorted(
        participants, key=lambda item: item[0]
    ):
        parts.append(snapshot_text[cursor:p_start])
        parts.append(p_after if use_after else p_before)
        cursor = p_end
    parts.append(snapshot_text[cursor:reg_s_end])
    return ''.join(parts)


def reconcile_proofread_edits(
    *,
    snapshot_extracted: ExtractedDraft,
    current_extracted: ExtractedDraft,
    edits: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare snapshot, proposed edits, and current draft text without guessing ambiguities.

    Classifies each proposed mechanics edit as ``adopted``, ``rejected``,
    ``rewritten``, or ``ambiguous``. Per ADR 0015, observed wording matches do
    not prove authorial intent unless confirmed; ambiguous matches remain
    explicitly provisional/unresolved.
    """
    counts: dict[str, int] = {cls: 0 for cls in PROOFREAD_CLASSIFICATIONS}
    if not edits:
        return {
            'total_edits': 0,
            'adopted_count': 0,
            'rejected_count': 0,
            'rewritten_count': 0,
            'ambiguous_count': 0,
            'unresolved_count': 0,
            'outcomes': [],
            'ambiguity_notice': (
                'Diff reconciliation observes wording matches against the snapshot and cannot '
                'independently prove editorial intent; ambiguous matches remain provisional until '
                'the author confirms editorial decisions.'
            ),
        }

    snapshot_text = snapshot_extracted.full_text
    current_text = current_extracted.full_text
    seg_ranges = _segment_char_ranges(snapshot_text, snapshot_extracted)
    opcodes = _compute_char_opcodes(snapshot_text, current_text)
    inserted_fragments = [
        current_text[op.c_start:op.c_end]
        for op in opcodes
        if op.tag in ('insert', 'replace')
    ]

    located_spans: list[tuple[int, int] | None] = []
    locate_reasons: list[str | None] = []
    for edit in edits:
        span, reason = _locate_edit_in_snapshot(edit, snapshot_text, seg_ranges)
        located_spans.append(span)
        locate_reasons.append(reason)

    overlapping_indices: set[int] = set()
    for i in range(len(edits)):
        span_i = located_spans[i]
        if span_i is None:
            continue
        for j in range(i + 1, len(edits)):
            span_j = located_spans[j]
            if span_j is None:
                continue
            if max(span_i[0], span_j[0]) < min(span_i[1], span_j[1]):
                overlapping_indices.add(i)
                overlapping_indices.add(j)

    outcomes: list[dict[str, Any]] = []

    for idx, edit in enumerate(edits):
        edit_id = edit['edit_id']
        before = edit['before']
        after = edit['after']
        category = edit['category']
        span = located_spans[idx]

        if span is None:
            classification = 'ambiguous'
            reason = locate_reasons[idx] or 'ambiguous_location'
            observed_text: str | None = None
        elif idx in overlapping_indices:
            classification = 'ambiguous'
            reason = 'overlapping_proposed_edits'
            observed_text = None
        else:
            s_start, s_end = span
            intersecting = [
                op for op in opcodes
                if (
                    (op.tag != 'insert' and max(op.s_start, s_start) < min(op.s_end, s_end))
                    or (
                        op.tag == 'insert'
                        and _boundary_insert_applies(
                            op_s_start=op.s_start,
                            inserted_text=current_text[op.c_start:op.c_end],
                            s_start=s_start,
                            s_end=s_end,
                            before=before,
                            after=after,
                        )
                    )
                )
            ]
            non_equal = [op for op in intersecting if op.tag != 'equal']
            if any(op.oversized for op in intersecting):
                classification = 'ambiguous'
                reason = 'diff_complexity_limit_exceeded'
                observed_text = None
            elif not non_equal:
                classification = 'rejected'
                reason = 'unchanged_in_current_draft'
                observed_text = before
            else:
                first_ne = non_equal[0]
                last_ne = non_equal[-1]
                reg_s_start = min(s_start, first_ne.s_start)
                reg_s_end = max(s_end, last_ne.s_end)
                if reg_s_start < first_ne.s_start:
                    reg_c_start = first_ne.c_start - (first_ne.s_start - reg_s_start)
                else:
                    reg_c_start = first_ne.c_start
                if reg_s_end > last_ne.s_end:
                    reg_c_end = last_ne.c_end + (reg_s_end - last_ne.s_end)
                else:
                    reg_c_end = last_ne.c_end

                actual_c = current_text[reg_c_start:reg_c_end]
                observed_text = actual_c
                broad_span = (reg_s_end - reg_s_start) > (len(before) + 40)

                neighbors = [
                    (j, located_spans[j], edits[j])
                    for j in range(len(edits))
                    if j != idx
                    and j not in overlapping_indices
                    and located_spans[j] is not None
                    and reg_s_start <= located_spans[j][0]
                    and located_spans[j][1] <= reg_s_end
                ]

                if len(neighbors) > 4:
                    classification = 'ambiguous'
                    reason = 'indeterminate_hunk_too_many_neighboring_edits'
                elif neighbors:
                    adopted_match = False
                    rejected_match = False
                    for flags in itertools.product((False, True), repeat=len(neighbors)):
                        base_participants = [
                            (span, before, after, True),
                            *[
                                (n_span, n_edit['before'], n_edit['after'], flag)
                                for (_, n_span, n_edit), flag in zip(neighbors, flags, strict=True)
                            ],
                        ]
                        if _render_region_variant(
                            snapshot_text=snapshot_text,
                            reg_s_start=reg_s_start,
                            reg_s_end=reg_s_end,
                            participants=base_participants,
                        ) == actual_c:
                            adopted_match = True
                        rej_participants = [
                            (span, before, after, False),
                            *[
                                (n_span, n_edit['before'], n_edit['after'], flag)
                                for (_, n_span, n_edit), flag in zip(neighbors, flags, strict=True)
                            ],
                        ]
                        if _render_region_variant(
                            snapshot_text=snapshot_text,
                            reg_s_start=reg_s_start,
                            reg_s_end=reg_s_end,
                            participants=rej_participants,
                        ) == actual_c:
                            rejected_match = True
                    if adopted_match and not rejected_match:
                        classification = 'adopted'
                        reason = 'exact_replacement_observed'
                    elif rejected_match and not adopted_match:
                        classification = 'rejected'
                        reason = 'unchanged_in_current_draft'
                    elif adopted_match and rejected_match:
                        classification = 'ambiguous'
                        reason = 'ambiguous_neighboring_edit_combination'
                    elif broad_span and after and after in actual_c:
                        classification = 'ambiguous'
                        reason = 'surrounding_passage_rewritten_with_proposed_text'
                    elif broad_span and actual_c == '' and any(
                        (after and after in frag) or (before in frag)
                        for frag in inserted_fragments
                    ):
                        classification = 'ambiguous'
                        reason = 'passage_moved_or_recast_elsewhere'
                    else:
                        classification = 'rewritten'
                        reason = 'different_text_observed'
                else:
                    expected_adopted = (
                        snapshot_text[reg_s_start:s_start]
                        + after
                        + snapshot_text[s_end:reg_s_end]
                    )
                    if actual_c == expected_adopted:
                        classification = 'adopted'
                        reason = 'exact_replacement_observed'
                    elif broad_span and after and after in actual_c:
                        classification = 'ambiguous'
                        reason = 'surrounding_passage_rewritten_with_proposed_text'
                    elif broad_span and actual_c == '' and any(
                        (after and after in frag) or (before in frag)
                        for frag in inserted_fragments
                    ):
                        classification = 'ambiguous'
                        reason = 'passage_moved_or_recast_elsewhere'
                    else:
                        classification = 'rewritten'
                        reason = 'different_text_observed'

        counts[classification] += 1
        needs_confirmation = classification == 'ambiguous'
        outcomes.append({
            'edit_id': edit_id,
            'category': category,
            'classification': classification,
            'reason': reason,
            'before': before,
            'after': after,
            'observed_text': observed_text,
            'needs_author_confirmation': needs_confirmation,
            'provisional': needs_confirmation,
            'observed_match_only': classification == 'adopted',
            'confirmed': False,
        })

    return {
        'total_edits': len(edits),
        'adopted_count': counts['adopted'],
        'rejected_count': counts['rejected'],
        'rewritten_count': counts['rewritten'],
        'ambiguous_count': counts['ambiguous'],
        'unresolved_count': counts['ambiguous'],
        'outcomes': outcomes,
        'ambiguity_notice': (
            'Diff reconciliation observes wording matches against the snapshot and cannot '
            'independently prove editorial intent; ambiguous matches remain provisional until '
            'the author confirms editorial decisions.'
        ),
    }


def derive_proofreading_passes(entries: Sequence[WorkRecordEntry]) -> list[dict[str, Any]]:
    """Derive structured proofreading passes, edits vs comments, and reconciliations from chained entries."""
    passes_by_id: dict[str, dict[str, Any]] = {}
    pass_order: list[str] = []

    def _ensure_pass(pass_id: str) -> dict[str, Any]:
        existing = passes_by_id.get(pass_id)
        if existing is not None:
            return existing
        created: dict[str, Any] = {
            'pass_id': pass_id,
            'snapshot_id': '',
            'snapshot_date': '',
            'captured_at': '',
            'draft_format': '',
            'filename': '',
            'source_path': '',
            'content_sha256': '',
            'byte_size': 0,
            'body_paragraph_count': 0,
            'footnote_count': 0,
            'char_count': 0,
            'snapshot_seq': None,
            'snapshot_entry_id': None,
            'agent_name': '',
            'actor': None,
            'producer': '',
            'provider': '',
            'model': '',
            'requested_model': '',
            'level': '',
            'instruction_version': '',
            'citation_style': '',
            'citation_style_profile_version': '',
            'withheld_quotation_count': 0,
            'dropped_quotation_edits_count': 0,
            'chunk_count': 0,
            'warnings': [],
            'token_usage': None,
            'cost_usd': '',
            'timestamp': '',
            'conversation_id': None,
            'attachment_id': None,
            'clean_pass': False,
            'edits': [],
            'comments': [],
            'reconciliations': [],
            'latest_reconciliation': None,
            'incomplete_batch': False,
            'review_progress': {
                'total_items': 0,
                'decided_items': 0,
                'remaining_items': 0,
                'edits_total': 0,
                'edits_decided': 0,
                'edits_remaining': 0,
                'notes_total': 0,
                'notes_reviewed': 0,
                'notes_remaining': 0,
                'next_undecided_index': None,
                'completed': False,
            },
        }
        passes_by_id[pass_id] = created
        pass_order.append(pass_id)
        return created

    def _capture_ai_pass_meta(item: dict[str, Any], details: dict[str, Any]) -> None:
        for key in (
            'provider',
            'model',
            'requested_model',
            'level',
            'instruction_version',
            'citation_style',
            'citation_style_profile_version',
            'cost_usd',
        ):
            val = details.get(key)
            if not item[key] and isinstance(val, str) and val.strip():
                item[key] = val.strip()
        raw_withheld = details.get('withheld_quotation_count')
        if is_strict_int(raw_withheld) and raw_withheld >= 0 and item['withheld_quotation_count'] == 0:
            item['withheld_quotation_count'] = raw_withheld
        raw_dropped = details.get('dropped_quotation_edits_count')
        if is_strict_int(raw_dropped) and raw_dropped >= 0 and item['dropped_quotation_edits_count'] == 0:
            item['dropped_quotation_edits_count'] = raw_dropped
        raw_chunks = details.get('chunk_count')
        if is_strict_int(raw_chunks) and raw_chunks >= 1 and item['chunk_count'] == 0:
            item['chunk_count'] = raw_chunks
        raw_warnings = details.get('warnings')
        if isinstance(raw_warnings, list) and not item['warnings']:
            cleaned_w: list[str] = []
            for w in raw_warnings:
                if isinstance(w, str) and w.strip() and w.strip() not in cleaned_w:
                    cleaned_w.append(w.strip())
            item['warnings'] = cleaned_w
        raw_usage = details.get('token_usage')
        if item['token_usage'] is None and isinstance(raw_usage, dict):
            item['token_usage'] = dict(raw_usage)

    proposal_decisions_by_pass: dict[str, list[tuple[WorkRecordEntry, dict[str, Any]]]] = {}

    for entry in entries:
        details = entry.details if isinstance(entry.details, dict) else {}
        raw_pass_id = details.get('pass_id')
        if not isinstance(raw_pass_id, str) or not raw_pass_id.strip():
            continue
        pass_id = raw_pass_id.strip()

        if entry.entry_type == 'draft_snapshot':
            item = _ensure_pass(pass_id)
            item['snapshot_id'] = str(details.get('snapshot_id') or '')
            item['snapshot_date'] = str(details.get('snapshot_date') or entry.timestamp[:10])
            item['captured_at'] = str(details.get('captured_at') or entry.timestamp)
            item['draft_format'] = str(details.get('draft_format') or '')
            item['filename'] = str(details.get('filename') or '')
            item['source_path'] = str(details.get('source_path') or '')
            item['content_sha256'] = str(details.get('content_sha256') or '')
            raw_size = details.get('byte_size')
            item['byte_size'] = raw_size if is_strict_int(raw_size) else 0
            raw_bp = details.get('body_paragraph_count')
            item['body_paragraph_count'] = raw_bp if is_strict_int(raw_bp) else 0
            raw_fn = details.get('footnote_count')
            item['footnote_count'] = raw_fn if is_strict_int(raw_fn) else 0
            raw_cc = details.get('char_count')
            item['char_count'] = raw_cc if is_strict_int(raw_cc) else 0
            raw_exp = details.get('expected_revision_count')
            if is_strict_int(raw_exp):
                item['_expected_revision_count'] = raw_exp
            item['snapshot_seq'] = entry.seq
            item['snapshot_entry_id'] = entry.entry_id
            _capture_ai_pass_meta(item, details)
            if not item['producer'] and entry.producer:
                item['producer'] = entry.producer
            if not item['timestamp']:
                item['timestamp'] = entry.timestamp
            continue

        if entry.entry_type == 'ai_revision':
            rev_kind = str(details.get('revision_kind') or '')
            item = _ensure_pass(pass_id)
            if not item['agent_name']:
                item['agent_name'] = entry.actor.name
                item['actor'] = entry.actor.to_dict()
            if rev_kind in ('mechanics_edit', 'substantive_comment', 'clean_pass'):
                _capture_ai_pass_meta(item, details)
                if not item.get('_has_revision_producer') and entry.producer:
                    item['producer'] = entry.producer
                    item['_has_revision_producer'] = True
            elif not item['producer'] and entry.producer:
                item['producer'] = entry.producer
            if not item['timestamp'] or rev_kind in ('mechanics_edit', 'substantive_comment', 'clean_pass'):
                if rev_kind in ('mechanics_edit', 'substantive_comment', 'clean_pass') and not item.get('_has_pass_ts'):
                    item['timestamp'] = entry.timestamp
                    item['_has_pass_ts'] = True
            if isinstance(details.get('conversation_id'), str) and details['conversation_id'].strip():
                item['conversation_id'] = details['conversation_id'].strip()
            if isinstance(details.get('attachment_id'), str) and details['attachment_id'].strip():
                item['attachment_id'] = details['attachment_id'].strip()
            if rev_kind == 'mechanics_edit':
                item['edits'].append({
                    'entry_id': entry.entry_id,
                    'seq': entry.seq,
                    'edit_id': str(details.get('edit_id') or entry.entry_id),
                    'category': str(details.get('category') or ''),
                    'before': str(details.get('before') or ''),
                    'after': str(details.get('after') or ''),
                    'anchor': str(details.get('anchor') or ''),
                    'context': str(details.get('context') or ''),
                    'note': str(details.get('note') or ''),
                    'timestamp': entry.timestamp,
                    'classification': 'pending',
                    'reason': '',
                    'needs_author_confirmation': False,
                    'confirmed': False,
                    'review_decision': None,
                    'review_decision_at': '',
                    'review_decision_entry_id': '',
                    'review_note': '',
                })
            elif rev_kind == 'substantive_comment':
                raw_note_kind = details.get('note_kind')
                note_kind = (
                    raw_note_kind.strip()
                    if isinstance(raw_note_kind, str) and raw_note_kind.strip() in ('citation_style', 'substantive')
                    else 'substantive'
                )
                item['comments'].append({
                    'entry_id': entry.entry_id,
                    'seq': entry.seq,
                    'comment_id': str(details.get('comment_id') or entry.entry_id),
                    'comment': str(details.get('comment') or ''),
                    'anchor': str(details.get('anchor') or ''),
                    'topic': str(details.get('topic') or ''),
                    'note_kind': note_kind,
                    'style_id': str(details.get('style_id') or ''),
                    'rule_id': str(details.get('rule_id') or ''),
                    'rule_title': str(details.get('rule_title') or ''),
                    'rule_url': str(details.get('rule_url') or ''),
                    'reviewed': False,
                    'reviewed_at': '',
                    'reviewed_entry_id': '',
                    'timestamp': entry.timestamp,
                })
            elif rev_kind == 'clean_pass':
                item['clean_pass'] = True
            elif rev_kind == 'reconciliation_observation':
                raw_outcomes = details.get('outcomes')
                outcomes = [dict(o) for o in raw_outcomes if isinstance(o, dict)] if isinstance(raw_outcomes, list) else []
                rec = {
                    'entry_id': entry.entry_id,
                    'seq': entry.seq,
                    'timestamp': entry.timestamp,
                    'actor': entry.actor.to_dict(),
                    'decision_kind': 'reconciliation_observation',
                    'current_filename': str(details.get('current_filename') or ''),
                    'current_format': str(details.get('current_format') or ''),
                    'current_sha256': str(details.get('current_sha256') or ''),
                    'adopted_count': details.get('adopted_count') if is_strict_int(details.get('adopted_count')) else 0,
                    'rejected_count': details.get('rejected_count') if is_strict_int(details.get('rejected_count')) else 0,
                    'rewritten_count': details.get('rewritten_count') if is_strict_int(details.get('rewritten_count')) else 0,
                    'ambiguous_count': details.get('ambiguous_count') if is_strict_int(details.get('ambiguous_count')) else 0,
                    'unresolved_count': details.get('unresolved_count') if is_strict_int(details.get('unresolved_count')) else 0,
                    'provisional': True,
                    'confirmed': False,
                    'outcomes': outcomes,
                }
                item['reconciliations'].append(rec)
                item['latest_reconciliation'] = rec
            continue

        if entry.entry_type == 'editorial_decision':
            decision_kind = str(details.get('decision_kind') or '')
            if decision_kind == 'proofread_proposal_decision':
                _ensure_pass(pass_id)
                proposal_decisions_by_pass.setdefault(pass_id, []).append((entry, details))
                continue
            if decision_kind not in ('proofread_reconciliation', 'proofread_confirmation'):
                continue
            item = _ensure_pass(pass_id)
            raw_outcomes = details.get('outcomes')
            outcomes = [dict(o) for o in raw_outcomes if isinstance(o, dict)] if isinstance(raw_outcomes, list) else []
            rec = {
                'entry_id': entry.entry_id,
                'seq': entry.seq,
                'timestamp': entry.timestamp,
                'actor': entry.actor.to_dict(),
                'decision_kind': decision_kind,
                'current_filename': str(details.get('current_filename') or ''),
                'current_format': str(details.get('current_format') or ''),
                'current_sha256': str(details.get('current_sha256') or ''),
                'adopted_count': details.get('adopted_count') if is_strict_int(details.get('adopted_count')) else 0,
                'rejected_count': details.get('rejected_count') if is_strict_int(details.get('rejected_count')) else 0,
                'rewritten_count': details.get('rewritten_count') if is_strict_int(details.get('rewritten_count')) else 0,
                'ambiguous_count': details.get('ambiguous_count') if is_strict_int(details.get('ambiguous_count')) else 0,
                'unresolved_count': details.get('unresolved_count') if is_strict_int(details.get('unresolved_count')) else 0,
                'provisional': bool(details.get('provisional', False)),
                'confirmed': bool(details.get('confirmed', False)),
                'outcomes': outcomes,
            }
            item['reconciliations'].append(rec)
            item['latest_reconciliation'] = rec

    result: list[dict[str, Any]] = []
    for pid in pass_order:
        item = passes_by_id[pid]
        item.pop('_has_pass_ts', None)
        item.pop('_has_revision_producer', None)
        expected_rev = item.pop('_expected_revision_count', None)
        actual_rev = len(item['edits']) + len(item['comments']) + (1 if item['clean_pass'] else 0)
        if expected_rev is not None and actual_rev < expected_rev:
            item['incomplete_batch'] = True
        edits_by_id = {e['edit_id']: e for e in item['edits']}
        comments_by_id = {c['comment_id']: c for c in item['comments']}
        for dec_entry, dec_details in proposal_decisions_by_pass.get(pid, []):
            raw_decision = dec_details.get('decision')
            dec_str = raw_decision.strip().lower() if isinstance(raw_decision, str) else ''
            raw_eid = dec_details.get('edit_id')
            raw_cid = dec_details.get('comment_id')
            if isinstance(raw_eid, str) and raw_eid in edits_by_id and dec_str in ('accepted', 'rejected', 'rewrite'):
                target_edit = edits_by_id[raw_eid]
                target_edit['review_decision'] = dec_str
                target_edit['review_decision_at'] = dec_entry.timestamp
                target_edit['review_decision_entry_id'] = dec_entry.entry_id
                target_edit['review_note'] = str(dec_details.get('note') or '')
            elif isinstance(raw_cid, str) and raw_cid in comments_by_id and dec_str == 'reviewed':
                target_comment = comments_by_id[raw_cid]
                target_comment['reviewed'] = True
                target_comment['reviewed_at'] = dec_entry.timestamp
                target_comment['reviewed_entry_id'] = dec_entry.entry_id
        for rec in item['reconciliations']:
            is_confirmation = rec['decision_kind'] == 'proofread_confirmation'
            for out in rec['outcomes']:
                eid = out.get('edit_id')
                if isinstance(eid, str) and eid in edits_by_id:
                    target_edit = edits_by_id[eid]
                    cls = out.get('classification')
                    if isinstance(cls, str) and cls:
                        target_edit['classification'] = cls
                    target_edit['reason'] = str(out.get('reason') or '')
                    if 'confirmed' in out:
                        is_edit_confirmed = bool(out['confirmed'])
                    else:
                        is_edit_confirmed = is_confirmation and not bool(
                            out.get('needs_author_confirmation', False)
                        )
                    target_edit['confirmed'] = is_edit_confirmed
                    if is_edit_confirmed:
                        target_edit['needs_author_confirmation'] = False
                        target_edit['confirmed_draft_sha256'] = str(
                            out.get('confirmed_draft_sha256') or rec.get('current_sha256') or ''
                        )
                    else:
                        target_edit['needs_author_confirmation'] = (
                            bool(out.get('needs_author_confirmation', False))
                            or target_edit.get('classification') in ('ambiguous', 'pending', '')
                        )
                        target_edit['confirmed_draft_sha256'] = ''
        edits_total = len(item['edits'])
        edits_decided = sum(
            1 for e in item['edits'] if e.get('review_decision') in ('accepted', 'rejected', 'rewrite')
        )
        notes_total = len(item['comments'])
        notes_reviewed = sum(1 for c in item['comments'] if c.get('reviewed') is True)
        total_items = edits_total + notes_total
        decided_items = edits_decided + notes_reviewed
        next_undecided_index: int | None = None
        for q_idx, e in enumerate(item['edits']):
            if e.get('review_decision') not in ('accepted', 'rejected', 'rewrite'):
                next_undecided_index = q_idx
                break
        if next_undecided_index is None:
            for c_idx, c in enumerate(item['comments']):
                if c.get('reviewed') is not True:
                    next_undecided_index = edits_total + c_idx
                    break
        item['review_progress'] = {
            'total_items': total_items,
            'decided_items': decided_items,
            'remaining_items': total_items - decided_items,
            'edits_total': edits_total,
            'edits_decided': edits_decided,
            'edits_remaining': edits_total - edits_decided,
            'notes_total': notes_total,
            'notes_reviewed': notes_reviewed,
            'notes_remaining': notes_total - notes_reviewed,
            'next_undecided_index': next_undecided_index,
            'completed': total_items > 0 and decided_items == total_items,
        }
        result.append(item)
    return result


__all__ = [
    'DRAFT_ARCHIVE_FILENAMES',
    'DRAFT_META_FILENAME',
    'DraftSegment',
    'ExtractedDraft',
    'SNAPSHOTS_DIRNAME',
    'derive_proofreading_passes',
    'extract_draft_text',
    'normalize_draft_format',
    'parse_proofread_payload_json',
    'read_draft_source_file',
    'reconcile_proofread_edits',
    'snapshot_id_from_sha256',
    'validate_json_depth_and_utf8',
    'validate_proofread_payload',
    'validate_snapshot_id',
]
