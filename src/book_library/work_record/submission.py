"""Pure-stdlib Submission seal helpers and safe file validation.

Supports archiving byte-identical copies of optional submitted ``.docx`` or
``.pdf`` files in private project storage, validating uploaded or local source
files without following symlinks or directory traversal, and deriving sealed
submission records from append-only hash-chain entries.

This module intentionally uses Python stdlib only with zero imports from
``book_library`` internals.
"""
from __future__ import annotations

from dataclasses import dataclass
import errno
import hashlib
import os
from pathlib import Path
import stat
from typing import Any, Literal, Sequence

from .conversations import (
    _READ_CHUNK_BYTES,
    _open_parent_dir_no_symlink,
    utc_imported_timestamp,
    validate_source_path_string,
)
from .models import (
    MAX_DISCLOSURE_TEXT,
    MAX_SUBMISSION_BYTES,
    MAX_SUBMISSION_NOTE,
    SCHEMA_VERSION,
    WorkRecordEntry,
    _assert_utf8_encodable,
    is_strict_int,
    validate_hex64,
    validate_multiline,
    validate_preserved_line,
    validate_submission_extension,
    validate_submission_id,
)

SUBMISSIONS_DIRNAME = '_submissions'
SUBMISSION_RAW_FILENAME = 'content'
SUBMISSION_META_FILENAME = 'meta.json'

EXPECTED_SUBMISSION_META_KEYS: frozenset[str] = frozenset({
    'schema_version',
    'submission_id',
    'record_id',
    'sealed_at',
    'seal_seq',
    'seal_entry_id',
    'sealed_head_seq',
    'sealed_head_hash',
    'has_submitted_file',
    'submission_mode',
    'extension',
    'file_sha256',
    'byte_size',
    'raw_filename',
    'source_path',
    'disclosure_text',
    'note',
    'archived_at',
})


class SubmissionNotFoundError(KeyError):
    """Lookup error raised when an archived submission identifier is not found."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else 'Archived submission file not found.'


@dataclass(frozen=True)
class ArchivedSubmission:
    """Immutable metadata for an archived submitted ``.docx`` or ``.pdf`` copy."""

    schema_version: int
    submission_id: str
    record_id: str
    sealed_at: str
    seal_seq: int
    seal_entry_id: str
    sealed_head_seq: int
    sealed_head_hash: str
    has_submitted_file: bool
    submission_mode: Literal['file_attached', 'no_file_attached']
    extension: str
    file_sha256: str
    byte_size: int
    raw_filename: str
    source_path: str
    disclosure_text: str
    note: str
    archived_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            'schema_version': self.schema_version,
            'submission_id': self.submission_id,
            'record_id': self.record_id,
            'sealed_at': self.sealed_at,
            'seal_seq': self.seal_seq,
            'seal_entry_id': self.seal_entry_id,
            'sealed_head_seq': self.sealed_head_seq,
            'sealed_head_hash': self.sealed_head_hash,
            'has_submitted_file': self.has_submitted_file,
            'submission_mode': self.submission_mode,
            'extension': self.extension,
            'file_sha256': self.file_sha256,
            'byte_size': self.byte_size,
            'raw_filename': self.raw_filename,
            'source_path': self.source_path,
            'disclosure_text': self.disclosure_text,
            'note': self.note,
            'archived_at': self.archived_at,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ArchivedSubmission:
        if not isinstance(raw, dict):
            raise ValueError('Submission archive metadata must be a JSON object.')
        if set(raw.keys()) != EXPECTED_SUBMISSION_META_KEYS:
            raise ValueError('Submission archive metadata has missing or unexpected fields.')
        if not is_strict_int(raw['schema_version']) or raw['schema_version'] != SCHEMA_VERSION:
            raise ValueError('Unsupported submission archive metadata schema version.')
        if not is_strict_int(raw['seal_seq']) or raw['seal_seq'] < 1:
            raise ValueError('Submission archive seal_seq must be a positive integer.')
        if not is_strict_int(raw['sealed_head_seq']) or raw['sealed_head_seq'] < 0:
            raise ValueError('Submission archive sealed_head_seq must be a non-negative integer.')
        if raw.get('has_submitted_file') is not True:
            raise ValueError('Archived submission metadata requires has_submitted_file=true.')
        if raw.get('submission_mode') != 'file_attached':
            raise ValueError("Archived submission metadata requires submission_mode='file_attached'.")
        if not is_strict_int(raw['byte_size']) or raw['byte_size'] < 1 or raw['byte_size'] > MAX_SUBMISSION_BYTES:
            raise ValueError('Submission archive byte_size must be a valid positive integer.')
        return cls(
            schema_version=raw['schema_version'],
            submission_id=validate_submission_id(raw['submission_id']),
            record_id=validate_preserved_line(raw['record_id'], 'Record identifier', maximum=160, required=True),
            sealed_at=validate_preserved_line(raw['sealed_at'], 'Sealed timestamp', maximum=64, required=True),
            seal_seq=raw['seal_seq'],
            seal_entry_id=validate_preserved_line(raw['seal_entry_id'], 'Seal entry identifier', maximum=160, required=True),
            sealed_head_seq=raw['sealed_head_seq'],
            sealed_head_hash=validate_hex64(raw['sealed_head_hash'], 'Sealed work-record head SHA-256'),
            has_submitted_file=True,
            submission_mode='file_attached',
            extension=validate_submission_extension(raw['extension']),
            file_sha256=validate_hex64(raw['file_sha256'], 'Submitted file SHA-256'),
            byte_size=raw['byte_size'],
            raw_filename=validate_preserved_line(raw['raw_filename'], 'Submitted filename', maximum=255, required=True),
            source_path=validate_source_path_string(raw['source_path']) if raw.get('source_path') else '',
            disclosure_text=validate_multiline(
                raw['disclosure_text'],
                'Finalized AI disclosure statement',
                maximum=MAX_DISCLOSURE_TEXT,
                required=True,
            ),
            note=validate_multiline(
                raw.get('note', '') or '',
                'Submission note',
                maximum=MAX_SUBMISSION_NOTE,
                required=False,
            ),
            archived_at=utc_imported_timestamp(raw['archived_at']),
        )


def submission_id_from_uuid(hex_id: str) -> str:
    return f'sub_{hex_id[:24].lower()}'


def validate_disclosure_text(value: Any) -> str:
    return validate_multiline(
        value,
        'Finalized AI disclosure statement',
        maximum=MAX_DISCLOSURE_TEXT,
        required=True,
    )


def validate_submission_note(value: Any) -> str:
    if value is None:
        return ''
    return validate_multiline(value, 'Submission note', maximum=MAX_SUBMISSION_NOTE, required=False)


def utc_submission_timestamp(value: str | None) -> str:
    return utc_imported_timestamp(value)


def validate_submitted_upload(
    raw_bytes: bytes,
    filename: str,
    *,
    max_bytes: int | None = None,
) -> tuple[bytes, str, str, str]:
    """Validate in-memory uploaded ``.docx`` or ``.pdf`` submission bytes.

    Returns ``(raw_bytes, sha256_hex, safe_filename, extension)``.
    """
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise ValueError('Submitted work upload must be raw file bytes.')
    data = bytes(raw_bytes)
    cap = _resolve_submission_cap(max_bytes)
    if not data:
        raise ValueError('Submitted work file is empty.')
    if len(data) > cap:
        raise ValueError(f'Submitted work exceeds maximum supported size of {cap:,} bytes.')
    safe_name = sanitize_submission_filename(filename)
    extension = validate_submission_extension(Path(safe_name).suffix)
    digest = hashlib.sha256(data).hexdigest()
    return data, digest, safe_name, extension


def sanitize_submission_filename(filename: str) -> str:
    """Validate and extract a safe leaf filename for a submitted ``.docx`` or ``.pdf``."""
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError('Submitted file must have a valid filename ending in .docx or .pdf.')
    _assert_utf8_encodable(filename, 'Submitted filename')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in filename):
        raise ValueError('Submitted filename cannot contain control characters.')
    if '/' in filename or '\\' in filename:
        raise ValueError('Submitted filename cannot contain directory separators.')
    if '..' in Path(filename).parts or filename.strip() in ('.', '..'):
        raise ValueError('Submitted filename cannot contain directory traversal.')
    cleaned = validate_preserved_line(filename.strip(), 'Submitted filename', maximum=255, required=True)
    validate_submission_extension(Path(cleaned).suffix)
    return cleaned


def _resolve_submission_cap(max_bytes: int | None) -> int:
    if max_bytes is None:
        return MAX_SUBMISSION_BYTES
    if not is_strict_int(max_bytes) or max_bytes < 1 or max_bytes > MAX_SUBMISSION_BYTES:
        raise ValueError(f'Maximum submission size override must be between 1 and {MAX_SUBMISSION_BYTES:,} bytes.')
    return max_bytes


def read_submission_source_file(
    source_path: Path | str,
    *,
    max_bytes: int | None = None,
) -> tuple[bytes, str, str, str, str]:
    """Read an ordinary submitted ``.docx`` or ``.pdf`` without following symlinks or traversal.

    Returns ``(raw_bytes, sha256_hex, recorded_source_path, raw_filename, extension)``.
    """
    cap = _resolve_submission_cap(max_bytes)
    if isinstance(source_path, Path):
        raw_str = str(source_path)
    elif isinstance(source_path, str):
        raw_str = source_path
    else:
        raise ValueError('Submitted file path must be a file path.')

    if not raw_str or not raw_str.strip():
        raise ValueError('Provide a path to a submitted .docx or .pdf file.')
    _assert_utf8_encodable(raw_str, 'Submitted file path')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_str):
        raise ValueError('Submitted file path cannot contain control characters.')
    if raw_str.endswith('/') or (os.sep != '/' and raw_str.endswith(os.sep)):
        raise ValueError('Submitted file path must be a file, not a directory.')

    candidate = Path(raw_str).expanduser()
    if '..' in candidate.parts:
        raise ValueError('Submitted file path cannot contain parent-directory traversal ("..").')
    leaf_name = candidate.name
    if not leaf_name or leaf_name in ('.', '..'):
        raise ValueError('Submitted file path must be a file, not a directory.')

    extension = validate_submission_extension(Path(leaf_name).suffix)

    try:
        parent_fd = _open_parent_dir_no_symlink(candidate.parent, 'Submitted file directory')
    except FileNotFoundError:
        raise ValueError(f'Submitted file does not exist: {raw_str}') from None

    hasher = hashlib.sha256()
    chunks: list[bytes] = []
    total = 0
    fd = -1
    try:
        try:
            link_stat = os.lstat(leaf_name, dir_fd=parent_fd)
        except FileNotFoundError:
            raise ValueError(f'Submitted file does not exist: {raw_str}') from None
        except OSError as exc:
            raise ValueError(f'Could not inspect submitted file path ({exc.strerror or exc}).') from None

        if stat.S_ISLNK(link_stat.st_mode):
            raise ValueError('Submitted file path must be an ordinary file, not a symbolic link.')
        if stat.S_ISDIR(link_stat.st_mode):
            raise ValueError('Submitted file path must be a file, not a directory.')
        if not stat.S_ISREG(link_stat.st_mode):
            raise ValueError('Submitted file path must be an ordinary readable file.')
        if link_stat.st_size == 0:
            raise ValueError('Submitted file is empty.')
        if link_stat.st_size > cap:
            raise ValueError(f'Submitted file exceeds maximum supported size of {cap:,} bytes.')

        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        try:
            fd = os.open(leaf_name, flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
                raise ValueError('Submitted file path must be an ordinary readable file.') from None
            raise ValueError(f'Could not open submitted file ({exc.strerror or exc}).') from None

        opened_stat = os.fstat(fd)
        if not stat.S_ISREG(opened_stat.st_mode):
            raise ValueError('Submitted file path must be an ordinary readable file.')
        if opened_stat.st_size > cap:
            raise ValueError(f'Submitted file exceeds maximum supported size of {cap:,} bytes.')
        with os.fdopen(fd, 'rb') as stream:
            fd = -1
            while True:
                chunk = stream.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    raise ValueError(f'Submitted file exceeds maximum supported size of {cap:,} bytes.')
                hasher.update(chunk)
                chunks.append(chunk)
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(parent_fd)

    if total == 0:
        raise ValueError('Submitted file is empty.')

    raw_bytes = b''.join(chunks)
    if candidate.is_absolute():
        recorded_path = str(candidate)
    else:
        recorded_path = str(Path.cwd() / candidate)
    recorded_path = validate_source_path_string(recorded_path)
    raw_filename = validate_preserved_line(leaf_name, 'Filename', maximum=255, required=True)
    return raw_bytes, hasher.hexdigest(), recorded_path, raw_filename, extension


def derive_submission_seals(entries: Sequence[WorkRecordEntry]) -> dict[str, Any]:
    """Derive submission seals and paired post-seal record fingerprints from chain entries."""
    seals: list[dict[str, Any]] = []
    seal_by_seq: dict[int, dict[str, Any]] = {}
    seal_by_id: dict[str, dict[str, Any]] = {}

    for entry in entries:
        etype = getattr(entry, 'entry_type', '')
        details = getattr(entry, 'details', None)
        if not isinstance(details, dict):
            continue
        if etype == 'submission_seal':
            raw_sub_id = details.get('submission_id')
            if not isinstance(raw_sub_id, str):
                continue
            try:
                sub_id = validate_submission_id(raw_sub_id)
            except ValueError:
                continue
            has_file = bool(details.get('has_submitted_file'))
            mode: Literal['file_attached', 'no_file_attached'] = (
                'file_attached' if has_file else 'no_file_attached'
            )
            actor = getattr(entry, 'actor', None)
            actor_dict = actor.to_dict() if actor is not None else {'kind': 'user', 'id': 'author', 'name': 'Author'}
            item: dict[str, Any] = {
                'submission_id': sub_id,
                'seq': entry.seq,
                'entry_id': entry.entry_id,
                'timestamp': entry.timestamp,
                'seal_hash': entry.content_hash,
                'sealed_head_seq': details.get('sealed_head_seq'),
                'sealed_head_hash': details.get('sealed_head_hash'),
                'has_submitted_file': has_file,
                'submission_mode': mode,
                'extension': details.get('extension') if has_file else None,
                'file_sha256': details.get('file_sha256') if has_file else None,
                'byte_size': details.get('byte_size') if has_file else None,
                'raw_filename': details.get('raw_filename') if has_file else None,
                'disclosure_text': str(details.get('disclosure_text') or ''),
                'note': str(details.get('note') or ''),
                'actor': actor_dict,
                'post_seal_fingerprint': None,
            }
            seals.append(item)
            seal_by_seq[entry.seq] = item
            seal_by_id[sub_id] = item
        elif etype == 'record_fingerprint_shared':
            sub_id = details.get('submission_id')
            seal_seq = details.get('seal_seq')
            fp_seq = details.get('fingerprinted_seq')
            target: dict[str, Any] | None = None
            if isinstance(sub_id, str) and sub_id in seal_by_id:
                target = seal_by_id[sub_id]
            elif is_strict_int(seal_seq) and seal_seq in seal_by_seq:
                target = seal_by_seq[seal_seq]
            elif is_strict_int(fp_seq) and fp_seq in seal_by_seq:
                target = seal_by_seq[fp_seq]
            if target is not None:
                target['post_seal_fingerprint'] = {
                    'entry_id': entry.entry_id,
                    'seq': entry.seq,
                    'timestamp': entry.timestamp,
                    'fingerprint': details.get('fingerprint'),
                    'spoken_summary': details.get('spoken_summary'),
                    'captured_at': details.get('captured_at'),
                    'record_tag': details.get('record_tag'),
                    'fingerprinted_seq': details.get('fingerprinted_seq'),
                    'fingerprinted_hash': details.get('fingerprinted_hash'),
                    'format_version': details.get('format_version'),
                }

    latest = seals[-1] if seals else None
    return {
        'submissions': seals,
        'latest_submission': latest,
        'count': len(seals),
    }
