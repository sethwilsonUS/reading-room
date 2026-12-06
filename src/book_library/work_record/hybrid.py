"""Pure-stdlib Work notes and Evidence attachments for project work records.

Supports author-attested Work notes, agent-dictated Work notes held in a
pending-confirmation state until confirmed/edited/dismissed by the author,
and byte-identical Evidence attachments archived in private project storage
without brittle vendor parsers.

This module intentionally uses Python stdlib only with zero imports from
``book_library`` internals.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import errno
import hashlib
import os
from pathlib import Path
import stat
from typing import Any, Literal, Sequence

from .conversations import (
    _READ_CHUNK_BYTES,
    _open_parent_dir_no_symlink,
    _sanitize_utf8_text,
    utc_imported_timestamp,
    validate_source_path_string,
)
from .models import (
    ALLOWED_ATTACHMENT_EXTENSIONS,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENT_NOTE,
    MAX_ATTACHMENT_SOURCE_LABEL,
    MAX_WORK_NOTE_SOURCE,
    MAX_WORK_NOTE_TEXT,
    SCHEMA_VERSION,
    WORK_NOTE_ATTRIBUTIONS,
    WORK_NOTE_CATEGORY_LABELS,
    WorkRecordEntry,
    _assert_utf8_encodable,
    is_strict_int,
    validate_attachment_extension,
    validate_attachment_id,
    validate_attachment_kind,
    validate_hex64,
    validate_identifier,
    validate_iso_date,
    validate_line,
    validate_multiline,
    validate_preserved_line,
    validate_timestamp,
    validate_work_note_category,
)

ATTACHMENTS_DIRNAME = '_attachments'
ATTACHMENT_RAW_FILENAME = 'content'
ATTACHMENT_META_FILENAME = 'meta.json'

EXPECTED_ATTACHMENT_META_KEYS: frozenset[str] = frozenset({
    'schema_version',
    'attachment_id',
    'record_id',
    'kind',
    'source_label',
    'event_date',
    'extension',
    'content_sha256',
    'byte_size',
    'raw_filename',
    'source_path',
    'archived_at',
})


class AttachmentNotFoundError(KeyError):
    """Lookup error raised when an archived evidence attachment identifier is not found."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else 'Archived evidence attachment not found.'


@dataclass(frozen=True)
class ArchivedAttachment:
    """Immutable metadata for a byte-identically archived evidence attachment."""

    schema_version: int
    attachment_id: str
    record_id: str
    kind: Literal['external_chat', 'process_evidence']
    source_label: str
    event_date: str
    extension: str
    content_sha256: str
    byte_size: int
    raw_filename: str
    source_path: str
    archived_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            'schema_version': self.schema_version,
            'attachment_id': self.attachment_id,
            'record_id': self.record_id,
            'kind': self.kind,
            'source_label': self.source_label,
            'event_date': self.event_date,
            'extension': self.extension,
            'content_sha256': self.content_sha256,
            'byte_size': self.byte_size,
            'raw_filename': self.raw_filename,
            'source_path': self.source_path,
            'archived_at': self.archived_at,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ArchivedAttachment:
        if not isinstance(raw, dict):
            raise ValueError('Archived attachment metadata must be a JSON object.')
        if set(raw.keys()) != EXPECTED_ATTACHMENT_META_KEYS:
            raise ValueError('Archived attachment metadata has missing or unexpected fields.')
        if not is_strict_int(raw['schema_version']) or raw['schema_version'] != SCHEMA_VERSION:
            raise ValueError('Unsupported archived attachment metadata schema version.')
        if not is_strict_int(raw['byte_size']) or raw['byte_size'] < 1:
            raise ValueError('Archived attachment byte_size must be a positive integer.')
        return cls(
            schema_version=raw['schema_version'],
            attachment_id=validate_attachment_id(raw['attachment_id']),
            record_id=validate_identifier(raw['record_id'], 'record'),
            kind=validate_attachment_kind(raw['kind']),
            source_label=validate_line(
                raw['source_label'],
                'Evidence source label',
                maximum=MAX_ATTACHMENT_SOURCE_LABEL,
                required=True,
            ),
            event_date=validate_iso_date(raw['event_date'], 'Evidence attachment date'),
            extension=validate_attachment_extension(raw['extension']),
            content_sha256=validate_hex64(raw['content_sha256'], 'Evidence attachment SHA-256'),
            byte_size=raw['byte_size'],
            raw_filename=validate_preserved_line(raw['raw_filename'], 'Filename', maximum=255, required=True),
            source_path=validate_source_path_string(raw['source_path']),
            archived_at=validate_timestamp(raw['archived_at'], 'Archived timestamp'),
        )


@dataclass(frozen=True)
class LinkedAttachmentExport:
    """Verified or flagged archived evidence attachment prepared for export rendering."""

    attachment_id: str
    kind: Literal['external_chat', 'process_evidence']
    source_label: str
    event_date: str
    extension: str
    raw_filename: str
    source_path: str
    content_sha256: str
    byte_size: int
    archived_at: str
    attached_seq: int
    attached_at: str
    attached_by: str
    attached_entry_id: str = ''
    attach_note: str = ''
    inline_text: str | None = None
    has_escaped_surrogates: bool = False
    integrity_error: str = ''


def decode_attachment_text(raw_bytes: bytes) -> tuple[str, bool]:
    """Decode ``.md`` or ``.txt`` attachment bytes cleanly for UTF-8 export and span redaction."""
    decoded = raw_bytes.decode('utf-8', errors='surrogateescape')
    normalized = decoded.replace('\r\n', '\n').replace('\r', '\n')
    if any((ord(ch) < 32 and ch not in ('\n', '\t')) or ord(ch) == 127 for ch in normalized):
        escaped_ctrl = ''.join(
            f'\\x{ord(ch):02x}' if ((ord(ch) < 32 and ch not in ('\n', '\t')) or ord(ch) == 127) else ch
            for ch in normalized
        )
    else:
        escaped_ctrl = normalized
    sanitized = _sanitize_utf8_text(escaped_ctrl)
    return sanitized, sanitized != normalized


def read_attachment_source_file(
    source_path: Path | str,
    *,
    max_bytes: int | None = None,
) -> tuple[bytes, str, str, str, str]:
    """Read an ordinary evidence attachment file without following symlinks or traversal.

    Returns ``(raw_bytes, sha256_hex, recorded_source_path, raw_filename, extension)``.
    """
    if max_bytes is None:
        cap = MAX_ATTACHMENT_BYTES
    else:
        if not is_strict_int(max_bytes) or max_bytes < 1 or max_bytes > MAX_ATTACHMENT_BYTES:
            raise ValueError(
                f'Maximum attachment size override must be between 1 and {MAX_ATTACHMENT_BYTES:,} bytes.'
            )
        cap = max_bytes
    if isinstance(source_path, Path):
        raw_str = str(source_path)
    elif isinstance(source_path, str):
        raw_str = source_path
    else:
        raise ValueError('Evidence attachment path must be a file path.')

    if not raw_str or not raw_str.strip():
        raise ValueError('Provide a path to an evidence attachment file (.md, .txt, .json, .html, or .pdf).')
    _assert_utf8_encodable(raw_str, 'Evidence attachment path')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_str):
        raise ValueError('Evidence attachment path cannot contain control characters.')
    if raw_str.endswith('/') or (os.sep != '/' and raw_str.endswith(os.sep)):
        raise ValueError('Evidence attachment path must be a file, not a directory.')

    candidate = Path(raw_str).expanduser()
    if '..' in candidate.parts:
        raise ValueError('Evidence attachment path cannot contain parent-directory traversal ("..").')
    leaf_name = candidate.name
    if not leaf_name or leaf_name in ('.', '..'):
        raise ValueError('Evidence attachment path must be a file, not a directory.')

    extension = validate_attachment_extension(Path(leaf_name).suffix)
    assert extension in ALLOWED_ATTACHMENT_EXTENSIONS

    try:
        parent_fd = _open_parent_dir_no_symlink(candidate.parent, 'Evidence attachment directory')
    except FileNotFoundError:
        raise ValueError(f'Evidence attachment file does not exist: {raw_str}') from None

    hasher = hashlib.sha256()
    chunks: list[bytes] = []
    total = 0
    fd = -1
    try:
        try:
            link_stat = os.lstat(leaf_name, dir_fd=parent_fd)
        except FileNotFoundError:
            raise ValueError(f'Evidence attachment file does not exist: {raw_str}') from None
        except OSError as exc:
            raise ValueError(f'Could not inspect evidence attachment path ({exc.strerror or exc}).') from None

        if stat.S_ISLNK(link_stat.st_mode):
            raise ValueError('Evidence attachment path must be an ordinary file, not a symbolic link.')
        if stat.S_ISDIR(link_stat.st_mode):
            raise ValueError('Evidence attachment path must be a file, not a directory.')
        if not stat.S_ISREG(link_stat.st_mode):
            raise ValueError('Evidence attachment path must be an ordinary readable file.')
        if link_stat.st_size == 0:
            raise ValueError('Evidence attachment file is empty.')
        if link_stat.st_size > cap:
            raise ValueError(f'Evidence attachment exceeds maximum supported size of {cap:,} bytes.')

        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        try:
            fd = os.open(leaf_name, flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
                raise ValueError('Evidence attachment path must be an ordinary readable file.') from None
            raise ValueError(f'Could not open evidence attachment file ({exc.strerror or exc}).') from None

        opened_stat = os.fstat(fd)
        if not stat.S_ISREG(opened_stat.st_mode):
            raise ValueError('Evidence attachment path must be an ordinary readable file.')
        if opened_stat.st_size > cap:
            raise ValueError(f'Evidence attachment exceeds maximum supported size of {cap:,} bytes.')
        with os.fdopen(fd, 'rb') as stream:
            fd = -1
            while True:
                chunk = stream.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    raise ValueError(f'Evidence attachment exceeds maximum supported size of {cap:,} bytes.')
                hasher.update(chunk)
                chunks.append(chunk)
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(parent_fd)

    if total == 0:
        raise ValueError('Evidence attachment file is empty.')

    raw_bytes = b''.join(chunks)
    if candidate.is_absolute():
        recorded_path = str(candidate)
    else:
        recorded_path = str(Path.cwd() / candidate)
    recorded_path = validate_source_path_string(recorded_path)
    raw_filename = validate_preserved_line(leaf_name, 'Filename', maximum=255, required=True)
    return raw_bytes, hasher.hexdigest(), recorded_path, raw_filename, extension


def default_note_date(note_date: str | None) -> str:
    if note_date is None or (isinstance(note_date, str) and not note_date.strip()):
        return dt.date.today().isoformat()
    return validate_iso_date(note_date, 'Work note date')


def default_attachment_date(event_date: str | None) -> str:
    if event_date is None or (isinstance(event_date, str) and not event_date.strip()):
        return dt.date.today().isoformat()
    return validate_iso_date(event_date, 'Evidence attachment date')


def validate_attachment_note(value: Any) -> str:
    if value is None:
        return ''
    return validate_multiline(value, 'Evidence attachment note', maximum=MAX_ATTACHMENT_NOTE, required=False)


def utc_attachment_timestamp(value: str | None) -> str:
    return utc_imported_timestamp(value)


def _actor_dict(entry: WorkRecordEntry) -> dict[str, str]:
    actor = getattr(entry, 'actor', None)
    if actor is not None:
        return actor.to_dict()
    return {'kind': 'user', 'id': 'author', 'name': 'Author'}


def derive_work_notes(entries: Sequence[WorkRecordEntry]) -> dict[str, Any]:
    """Derive current Work note states and full revision histories from append-only entries."""
    by_id: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []

    for entry in entries:
        etype = getattr(entry, 'entry_type', '')
        details = getattr(entry, 'details', None)
        if not isinstance(details, dict):
            continue
        if etype == 'work_note':
            raw_nid = details.get('note_id')
            if not isinstance(raw_nid, str) or not raw_nid.strip():
                continue
            nid = raw_nid.strip()
            raw_date = details.get('note_date')
            raw_cat = details.get('note_category')
            raw_text = details.get('text')
            raw_source = details.get('source', '')
            try:
                note_date = validate_iso_date(raw_date, 'Work note date')
                note_category = validate_work_note_category(raw_cat)
                note_text = validate_multiline(raw_text, 'Work note text', maximum=MAX_WORK_NOTE_TEXT, required=True)
                note_source = validate_line(
                    raw_source if raw_source is not None else '',
                    'Work note source',
                    maximum=MAX_WORK_NOTE_SOURCE,
                    required=False,
                )
            except ValueError:
                continue

            actor_info = _actor_dict(entry)
            is_agent = actor_info['kind'] == 'agent'
            status: Literal['confirmed', 'pending_confirmation', 'dismissed'] = (
                'pending_confirmation' if is_agent else 'confirmed'
            )
            attribution = WORK_NOTE_ATTRIBUTIONS[status]
            rev = {
                'action': 'created',
                'seq': entry.seq,
                'entry_id': entry.entry_id,
                'timestamp': entry.timestamp,
                'actor': actor_info,
                'note_date': note_date,
                'note_category': note_category,
                'text': note_text,
                'source': note_source,
                'status': status,
                'note': '',
            }
            if nid not in by_id:
                ordered_ids.append(nid)
            by_id[nid] = {
                'note_id': nid,
                'created_seq': entry.seq,
                'created_entry_id': entry.entry_id,
                'content_entry_id': entry.entry_id,
                'created_at': entry.timestamp,
                'created_by': actor_info,
                'dictated_by': actor_info if is_agent else None,
                'confirmed_by': None if is_agent else actor_info,
                'confirmed_at': None if is_agent else entry.timestamp,
                'dismissed_by': None,
                'dismissed_at': None,
                'dismiss_reason': '',
                'status': status,
                'attribution': attribution,
                'note_date': note_date,
                'note_category': note_category,
                'note_category_label': WORK_NOTE_CATEGORY_LABELS[note_category],
                'text': note_text,
                'source': note_source,
                'latest_seq': entry.seq,
                'latest_entry_id': entry.entry_id,
                'latest_at': entry.timestamp,
                'revision_count': 0,
                'revisions': [rev],
            }
        elif etype == 'work_note_confirmed':
            raw_nid = details.get('note_id')
            if not isinstance(raw_nid, str) or raw_nid.strip() not in by_id:
                continue
            nid = raw_nid.strip()
            current = by_id[nid]
            if current['status'] != 'pending_confirmation':
                continue
            actor_info = _actor_dict(entry)
            if actor_info['kind'] != 'user':
                continue
            raw_comment = details.get('note', '')
            comment = raw_comment.strip() if isinstance(raw_comment, str) else ''
            current['status'] = 'confirmed'
            current['attribution'] = WORK_NOTE_ATTRIBUTIONS['confirmed']
            current['confirmed_by'] = actor_info
            current['confirmed_at'] = entry.timestamp
            current['latest_seq'] = entry.seq
            current['latest_entry_id'] = entry.entry_id
            current['latest_at'] = entry.timestamp
            current['revisions'].append({
                'action': 'confirmed',
                'seq': entry.seq,
                'entry_id': entry.entry_id,
                'timestamp': entry.timestamp,
                'actor': actor_info,
                'note_date': current['note_date'],
                'note_category': current['note_category'],
                'text': current['text'],
                'source': current['source'],
                'status': 'confirmed',
                'note': comment,
            })
        elif etype == 'work_note_edited':
            raw_nid = details.get('note_id')
            if not isinstance(raw_nid, str) or raw_nid.strip() not in by_id:
                continue
            nid = raw_nid.strip()
            current = by_id[nid]
            if current['status'] == 'dismissed':
                continue
            actor_info = _actor_dict(entry)
            if actor_info['kind'] != 'user':
                continue
            try:
                note_date = validate_iso_date(details.get('note_date'), 'Work note date')
                note_category = validate_work_note_category(details.get('note_category'))
                note_text = validate_multiline(
                    details.get('text'),
                    'Work note text',
                    maximum=MAX_WORK_NOTE_TEXT,
                    required=True,
                )
                raw_source = details.get('source', '')
                note_source = validate_line(
                    raw_source if raw_source is not None else '',
                    'Work note source',
                    maximum=MAX_WORK_NOTE_SOURCE,
                    required=False,
                )
            except ValueError:
                continue
            raw_rev_note = details.get('revision_note', '')
            rev_note = raw_rev_note.strip() if isinstance(raw_rev_note, str) else ''
            was_pending = current['status'] == 'pending_confirmation'
            current['status'] = 'confirmed'
            current['attribution'] = WORK_NOTE_ATTRIBUTIONS['confirmed']
            if was_pending or current['confirmed_by'] is None:
                current['confirmed_by'] = actor_info
                current['confirmed_at'] = entry.timestamp
            current['note_date'] = note_date
            current['note_category'] = note_category
            current['note_category_label'] = WORK_NOTE_CATEGORY_LABELS[note_category]
            current['text'] = note_text
            current['source'] = note_source
            current['latest_seq'] = entry.seq
            current['latest_entry_id'] = entry.entry_id
            current['content_entry_id'] = entry.entry_id
            current['latest_at'] = entry.timestamp
            current['revision_count'] += 1
            current['revisions'].append({
                'action': 'edited',
                'seq': entry.seq,
                'entry_id': entry.entry_id,
                'timestamp': entry.timestamp,
                'actor': actor_info,
                'note_date': note_date,
                'note_category': note_category,
                'text': note_text,
                'source': note_source,
                'status': 'confirmed',
                'note': rev_note,
            })
        elif etype == 'work_note_dismissed':
            raw_nid = details.get('note_id')
            if not isinstance(raw_nid, str) or raw_nid.strip() not in by_id:
                continue
            nid = raw_nid.strip()
            current = by_id[nid]
            if current['status'] != 'pending_confirmation':
                continue
            actor_info = _actor_dict(entry)
            if actor_info['kind'] != 'user':
                continue
            raw_reason = details.get('reason', '')
            reason = raw_reason.strip() if isinstance(raw_reason, str) else ''
            current['status'] = 'dismissed'
            current['attribution'] = WORK_NOTE_ATTRIBUTIONS['dismissed']
            current['dismissed_by'] = actor_info
            current['dismissed_at'] = entry.timestamp
            current['dismiss_reason'] = reason
            current['latest_seq'] = entry.seq
            current['latest_entry_id'] = entry.entry_id
            current['latest_at'] = entry.timestamp
            current['revisions'].append({
                'action': 'dismissed',
                'seq': entry.seq,
                'entry_id': entry.entry_id,
                'timestamp': entry.timestamp,
                'actor': actor_info,
                'note_date': current['note_date'],
                'note_category': current['note_category'],
                'text': current['text'],
                'source': current['source'],
                'status': 'dismissed',
                'note': reason,
            })

    all_notes = [by_id[nid] for nid in ordered_ids]
    confirmed = [item for item in all_notes if item['status'] == 'confirmed']
    pending = [item for item in all_notes if item['status'] == 'pending_confirmation']
    dismissed = [item for item in all_notes if item['status'] == 'dismissed']
    return {
        'notes': all_notes,
        'by_id': by_id,
        'confirmed': confirmed,
        'pending': pending,
        'dismissed': dismissed,
        'counts': {
            'total': len(all_notes),
            'confirmed': len(confirmed),
            'pending': len(pending),
            'dismissed': len(dismissed),
        },
    }


def derive_evidence_attachments(entries: Sequence[WorkRecordEntry]) -> dict[str, Any]:
    """Derive currently linked evidence attachments, unlinked ones, and attach/unlink audit history."""
    linked_map: dict[str, dict[str, Any]] = {}
    unlinked_map: dict[str, dict[str, Any]] = {}
    history: list[dict[str, Any]] = []

    for entry in entries:
        etype = getattr(entry, 'entry_type', '')
        details = getattr(entry, 'details', None)
        if not isinstance(details, dict):
            continue
        if etype == 'evidence_attached':
            raw_aid = details.get('attachment_id')
            if not isinstance(raw_aid, str):
                continue
            try:
                aid = validate_attachment_id(raw_aid)
                kind = validate_attachment_kind(details.get('kind'))
                extension = validate_attachment_extension(details.get('extension'))
            except ValueError:
                continue
            actor_info = _actor_dict(entry)
            raw_size = details.get('byte_size', 0)
            byte_size = raw_size if is_strict_int(raw_size) and raw_size >= 0 else 0
            item = {
                'attachment_id': aid,
                'kind': kind,
                'source_label': str(details.get('source_label') or ''),
                'event_date': str(details.get('event_date') or ''),
                'extension': extension,
                'content_sha256': str(details.get('content_sha256') or ''),
                'byte_size': byte_size,
                'raw_filename': str(details.get('raw_filename') or ''),
                'source_path': str(details.get('source_path') or ''),
                'archived_at': str(details.get('archived_at') or ''),
                'note': str(details.get('note') or ''),
                'attached_seq': entry.seq,
                'attached_entry_id': entry.entry_id,
                'attached_at': entry.timestamp,
                'attached_by': actor_info['name'],
            }
            unlinked_map.pop(aid, None)
            linked_map[aid] = item
            history.append({
                'action': 'attached',
                'attachment_id': aid,
                'seq': entry.seq,
                'entry_id': entry.entry_id,
                'timestamp': entry.timestamp,
                'actor': actor_info,
                'kind': kind,
                'source_label': item['source_label'],
                'event_date': item['event_date'],
                'raw_filename': item['raw_filename'],
                'content_sha256': item['content_sha256'],
                'note': item['note'],
            })
        elif etype == 'evidence_unlinked':
            raw_aid = details.get('attachment_id')
            if not isinstance(raw_aid, str):
                continue
            try:
                aid = validate_attachment_id(raw_aid)
            except ValueError:
                continue
            actor_info = _actor_dict(entry)
            raw_reason = details.get('reason', '')
            reason = raw_reason.strip() if isinstance(raw_reason, str) else ''
            previous = linked_map.pop(aid, None)
            if previous is not None:
                unlinked_map[aid] = {
                    **previous,
                    'unlinked_seq': entry.seq,
                    'unlinked_entry_id': entry.entry_id,
                    'unlinked_at': entry.timestamp,
                    'unlinked_by': actor_info['name'],
                    'unlink_reason': reason,
                }
            history.append({
                'action': 'unlinked',
                'attachment_id': aid,
                'seq': entry.seq,
                'entry_id': entry.entry_id,
                'timestamp': entry.timestamp,
                'actor': actor_info,
                'kind': previous['kind'] if previous is not None else str(details.get('kind') or ''),
                'source_label': previous['source_label'] if previous is not None else str(details.get('source_label') or ''),
                'raw_filename': previous['raw_filename'] if previous is not None else str(details.get('raw_filename') or ''),
                'reason': reason,
            })

    linked = sorted(linked_map.values(), key=lambda row: row['attached_seq'])
    unlinked = sorted(unlinked_map.values(), key=lambda row: row['attached_seq'])
    return {
        'linked': linked,
        'linked_ids': {row['attachment_id'] for row in linked},
        'unlinked': unlinked,
        'history': history,
    }
