"""Pure-stdlib Record fingerprint formatting, parsing, and verification.

This module intentionally uses Python standard library modules only and keeps
zero imports from ``book_library`` internals outside ``work_record``.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import hashlib
import re
from typing import Any, Literal, Sequence

from .export import is_entry_chain_tampered
from .models import (
    VerificationIssue,
    VerificationResult,
    WorkRecordEntry,
    _assert_utf8_encodable,
    is_strict_int,
    utc_now,
    validate_hex64,
    validate_identifier,
    validate_timestamp,
)

FINGERPRINT_FORMAT_VERSION = 'RRFP1'
MAX_FINGERPRINT_LENGTH = 512
MAX_FINGERPRINT_NOTE = 1_000

FINGERPRINT_FAILURE_CODES: tuple[str, ...] = (
    'malformed_fingerprint',
    'unknown_or_other_record',
    'sequence_beyond_head',
    'hash_mismatch',
    'chain_tampering',
    'archive_verification_failed',
)

_RECORD_TAG_RE = re.compile(r'^[a-f0-9]{16}$')
_SEQ_RE = re.compile(r'^[1-9][0-9]{0,11}$')
_HEX64_RE = re.compile(r'^[a-f0-9]{64}$')
_UTC_RE = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$')
_MONTH_NAMES: tuple[str, ...] = (
    'January',
    'February',
    'March',
    'April',
    'May',
    'June',
    'July',
    'August',
    'September',
    'October',
    'November',
    'December',
)


@dataclass(frozen=True)
class ParsedRecordFingerprint:
    """Validated components parsed from a single-line Record fingerprint."""

    format_version: str
    record_tag: str
    head_seq: int
    head_hash: str
    utc_time: str
    canonical: str
    spoken_summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            'format_version': self.format_version,
            'record_tag': self.record_tag,
            'head_seq': self.head_seq,
            'head_hash': self.head_hash,
            'utc_time': self.utc_time,
            'canonical': self.canonical,
            'spoken_summary': self.spoken_summary,
        }


@dataclass(frozen=True)
class FingerprintVerificationResult:
    """Typed, plain-language outcome of verifying a work record against a Record fingerprint."""

    record_id: str
    valid: bool
    status: Literal[
        'valid',
        'malformed_fingerprint',
        'unknown_or_other_record',
        'sequence_beyond_head',
        'hash_mismatch',
        'chain_tampering',
        'archive_verification_failed',
    ]
    failure_code: str | None
    message: str
    chain_valid: bool
    chain_status: str
    current_entry_count: int
    current_head_seq: int
    current_head_hash: str
    fingerprinted_seq: int | None = None
    fingerprinted_hash: str | None = None
    fingerprinted_utc: str | None = None
    fingerprinted_record_tag: str | None = None
    expected_record_tag: str | None = None
    spoken_summary: str | None = None
    entries_added_since: int | None = None
    matched_entry_timestamp: str | None = None
    issues: tuple[VerificationIssue, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            'record_id': self.record_id,
            'valid': self.valid,
            'status': self.status,
            'failure_code': self.failure_code,
            'message': self.message,
            'chain_valid': self.chain_valid,
            'chain_status': self.chain_status,
            'current_entry_count': self.current_entry_count,
            'current_head_seq': self.current_head_seq,
            'current_head_hash': self.current_head_hash,
            'fingerprinted_seq': self.fingerprinted_seq,
            'fingerprinted_hash': self.fingerprinted_hash,
            'fingerprinted_utc': self.fingerprinted_utc,
            'fingerprinted_record_tag': self.fingerprinted_record_tag,
            'expected_record_tag': self.expected_record_tag,
            'spoken_summary': self.spoken_summary,
            'entries_added_since': self.entries_added_since,
            'matched_entry_timestamp': self.matched_entry_timestamp,
            'issues': [issue.to_dict() for issue in self.issues],
        }


def compute_record_tag(record_id: str) -> str:
    """Return a short opaque 16-hex tag for ``record_id`` without exposing project titles or IDs."""
    cleaned = validate_identifier(record_id, 'record')
    return hashlib.sha256(f'work-record:{cleaned}'.encode('utf-8')).hexdigest()[:16]


def format_utc_fingerprint_time(timestamp: str | None = None) -> str:
    """Normalize an ISO-8601 timestamp to canonical UTC ``YYYY-MM-DDTHH:MM:SSZ``."""
    raw = validate_timestamp(timestamp or utc_now(), 'Fingerprint timestamp')
    parsed = dt.datetime.fromisoformat(raw).astimezone(dt.timezone.utc)
    return parsed.strftime('%Y-%m-%dT%H:%M:%SZ')


def format_spoken_summary(*, head_seq: int, utc_time: str) -> str:
    """Format a short spoken summary (sequence and UTC time) so the 64-char hash need not be read aloud."""
    if not is_strict_int(head_seq) or head_seq < 1:
        raise ValueError('Head sequence must be a positive integer.')
    normalized_utc = format_utc_fingerprint_time(utc_time)
    parsed = dt.datetime.strptime(normalized_utc, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc)
    month_name = _MONTH_NAMES[parsed.month - 1]
    return f'Sequence {head_seq}, {month_name} {parsed.day}, {parsed.year} at {parsed:%H:%M:%S} UTC'


def format_record_fingerprint(
    *,
    record_tag: str,
    head_seq: int,
    head_hash: str,
    timestamp: str | None = None,
) -> str:
    """Build a single-line, ASCII-only, paste-safe Record fingerprint string."""
    if not isinstance(record_tag, str) or not _RECORD_TAG_RE.fullmatch(record_tag):
        raise ValueError('Record tag must be 16 lowercase hexadecimal characters.')
    if not is_strict_int(head_seq) or head_seq < 1:
        raise ValueError('Fingerprinted sequence must be a positive integer.')
    cleaned_hash = validate_hex64(head_hash, 'Head hash')
    utc_str = format_utc_fingerprint_time(timestamp)
    return f'{FINGERPRINT_FORMAT_VERSION} rec={record_tag} seq={head_seq} sha256={cleaned_hash} utc={utc_str}'


def parse_record_fingerprint(raw: Any) -> ParsedRecordFingerprint:
    """Strictly parse and validate a single-line Record fingerprint string."""
    if not isinstance(raw, str):
        raise ValueError('Malformed work record reference (Record stamp): reference must be plain text.')
    _assert_utf8_encodable(raw, 'Record stamp')
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError('Malformed work record reference (Record stamp): reference is empty.')
    if len(cleaned) > MAX_FINGERPRINT_LENGTH:
        raise ValueError('Malformed work record reference (Record stamp): exceeds maximum length.')
    if not cleaned.isascii():
        raise ValueError('Malformed work record reference (Record stamp): must contain ASCII characters only.')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError('Malformed work record reference (Record stamp): cannot contain line breaks or control characters.')

    tokens = [tok for tok in cleaned.split(' ') if tok]
    if len(tokens) != 5 or tokens[0] != FINGERPRINT_FORMAT_VERSION:
        raise ValueError(
            f'Malformed work record reference (Record stamp): expected a valid {FINGERPRINT_FORMAT_VERSION} line.'
        )

    expected_keys = ('rec', 'seq', 'sha256', 'utc')
    parsed_fields: dict[str, str] = {}
    for expected_key, token in zip(expected_keys, tokens[1:]):
        key, sep, val = token.partition('=')
        if sep != '=' or key != expected_key or not val:
            raise ValueError(
                'Malformed work record reference (Record stamp): fields are missing or out of order.'
            )
        parsed_fields[key] = val

    record_tag = parsed_fields['rec']
    if not _RECORD_TAG_RE.fullmatch(record_tag):
        raise ValueError('Malformed work record reference (Record stamp): invalid record label.')

    seq_raw = parsed_fields['seq']
    if not _SEQ_RE.fullmatch(seq_raw):
        raise ValueError('Malformed work record reference (Record stamp): sequence number must be a positive integer.')
    head_seq = int(seq_raw)

    head_hash = parsed_fields['sha256']
    if not _HEX64_RE.fullmatch(head_hash):
        raise ValueError('Malformed work record reference (Record stamp): verification code must be 64 lowercase hexadecimal characters.')

    utc_raw = parsed_fields['utc']
    if not _UTC_RE.fullmatch(utc_raw):
        raise ValueError('Malformed work record reference (Record stamp): UTC timestamp must use YYYY-MM-DDTHH:MM:SSZ format.')
    try:
        dt.datetime.strptime(utc_raw, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc)
    except ValueError:
        raise ValueError('Malformed work record reference (Record stamp): UTC timestamp is not a valid calendar date and time.') from None

    canonical = format_record_fingerprint(
        record_tag=record_tag,
        head_seq=head_seq,
        head_hash=head_hash,
        timestamp=utc_raw,
    )
    spoken = format_spoken_summary(head_seq=head_seq, utc_time=utc_raw)
    return ParsedRecordFingerprint(
        format_version=FINGERPRINT_FORMAT_VERSION,
        record_tag=record_tag,
        head_seq=head_seq,
        head_hash=head_hash,
        utc_time=utc_raw,
        canonical=canonical,
        spoken_summary=spoken,
    )


def verify_fingerprint_against_chain(
    *,
    record_id: str,
    against: Any,
    verification: VerificationResult,
    entries: Sequence[WorkRecordEntry],
) -> FingerprintVerificationResult:
    """Verify a Record fingerprint against an already-read chain verification result and entries."""
    cleaned_record_id = validate_identifier(record_id, 'record')
    expected_tag = compute_record_tag(cleaned_record_id)

    try:
        parsed_fp = parse_record_fingerprint(against)
    except ValueError as exc:
        return FingerprintVerificationResult(
            record_id=cleaned_record_id,
            valid=False,
            status='malformed_fingerprint',
            failure_code='malformed_fingerprint',
            message=str(exc),
            chain_valid=not is_entry_chain_tampered(verification),
            chain_status=verification.status,
            current_entry_count=verification.entry_count,
            current_head_seq=verification.head_seq,
            current_head_hash=verification.head_hash,
            expected_record_tag=expected_tag,
            issues=verification.issues,
        )

    if not verification.valid:
        first_issue = (
            verification.issues[0].message
            if verification.issues
            else 'Work-record integrity verification failed.'
        )
        entry_tampered = is_entry_chain_tampered(verification)
        if not entry_tampered:
            return FingerprintVerificationResult(
                record_id=cleaned_record_id,
                valid=False,
                status='archive_verification_failed',
                failure_code='archive_verification_failed',
                message=(
                    'Work-record entries are intact, but linked conversation archive '
                    f'verification failed: {first_issue}'
                ),
                chain_valid=True,
                chain_status=verification.status,
                current_entry_count=verification.entry_count,
                current_head_seq=verification.head_seq,
                current_head_hash=verification.head_hash,
                fingerprinted_seq=parsed_fp.head_seq,
                fingerprinted_hash=parsed_fp.head_hash,
                fingerprinted_utc=parsed_fp.utc_time,
                fingerprinted_record_tag=parsed_fp.record_tag,
                expected_record_tag=expected_tag,
                spoken_summary=parsed_fp.spoken_summary,
                issues=verification.issues,
            )
        return FingerprintVerificationResult(
            record_id=cleaned_record_id,
            valid=False,
            status='chain_tampering',
            failure_code='chain_tampering',
            message=f'Work-record verification failed due to tampering or corruption: {first_issue}',
            chain_valid=False,
            chain_status=verification.status,
            current_entry_count=verification.entry_count,
            current_head_seq=verification.head_seq,
            current_head_hash=verification.head_hash,
            fingerprinted_seq=parsed_fp.head_seq,
            fingerprinted_hash=parsed_fp.head_hash,
            fingerprinted_utc=parsed_fp.utc_time,
            fingerprinted_record_tag=parsed_fp.record_tag,
            expected_record_tag=expected_tag,
            spoken_summary=parsed_fp.spoken_summary,
            issues=verification.issues,
        )

    if parsed_fp.record_tag != expected_tag:
        return FingerprintVerificationResult(
            record_id=cleaned_record_id,
            valid=False,
            status='unknown_or_other_record',
            failure_code='unknown_or_other_record',
            message=(
                f'This Record stamp (work record reference) belongs to another or unknown work record '
                f'(tag {parsed_fp.record_tag}, expected {expected_tag}).'
            ),
            chain_valid=True,
            chain_status=verification.status,
            current_entry_count=verification.entry_count,
            current_head_seq=verification.head_seq,
            current_head_hash=verification.head_hash,
            fingerprinted_seq=parsed_fp.head_seq,
            fingerprinted_hash=parsed_fp.head_hash,
            fingerprinted_utc=parsed_fp.utc_time,
            fingerprinted_record_tag=parsed_fp.record_tag,
            expected_record_tag=expected_tag,
            spoken_summary=parsed_fp.spoken_summary,
            issues=(),
        )

    if parsed_fp.head_seq > verification.head_seq:
        if verification.head_seq == 0:
            msg = (
                f'Record stamp names sequence #{parsed_fp.head_seq} ({parsed_fp.utc_time}), '
                'but this work record currently has 0 entries (empty or deleted).'
            )
        else:
            msg = (
                f'Record stamp names sequence #{parsed_fp.head_seq} ({parsed_fp.utc_time}), '
                f'which is beyond the current record head (sequence #{verification.head_seq}; the record may have been truncated or rebuilt).'
            )
        return FingerprintVerificationResult(
            record_id=cleaned_record_id,
            valid=False,
            status='sequence_beyond_head',
            failure_code='sequence_beyond_head',
            message=msg,
            chain_valid=True,
            chain_status=verification.status,
            current_entry_count=verification.entry_count,
            current_head_seq=verification.head_seq,
            current_head_hash=verification.head_hash,
            fingerprinted_seq=parsed_fp.head_seq,
            fingerprinted_hash=parsed_fp.head_hash,
            fingerprinted_utc=parsed_fp.utc_time,
            fingerprinted_record_tag=parsed_fp.record_tag,
            expected_record_tag=expected_tag,
            spoken_summary=parsed_fp.spoken_summary,
            issues=(),
        )

    target_entry = entries[parsed_fp.head_seq - 1] if parsed_fp.head_seq <= len(entries) else None
    if target_entry is None or target_entry.seq != parsed_fp.head_seq:
        return FingerprintVerificationResult(
            record_id=cleaned_record_id,
            valid=False,
            status='chain_tampering',
            failure_code='chain_tampering',
            message=f'Work-record entry #{parsed_fp.head_seq} could not be resolved cleanly.',
            chain_valid=False,
            chain_status='tampered',
            current_entry_count=verification.entry_count,
            current_head_seq=verification.head_seq,
            current_head_hash=verification.head_hash,
            fingerprinted_seq=parsed_fp.head_seq,
            fingerprinted_hash=parsed_fp.head_hash,
            fingerprinted_utc=parsed_fp.utc_time,
            fingerprinted_record_tag=parsed_fp.record_tag,
            expected_record_tag=expected_tag,
            spoken_summary=parsed_fp.spoken_summary,
            issues=(),
        )

    if target_entry.content_hash != parsed_fp.head_hash:
        return FingerprintVerificationResult(
            record_id=cleaned_record_id,
            valid=False,
            status='hash_mismatch',
            failure_code='hash_mismatch',
            message=(
                f'Record mismatch at sequence #{parsed_fp.head_seq}: the entry in this record does not '
                'match the Record stamp (the record was rebuilt or altered).'
            ),
            chain_valid=True,
            chain_status=verification.status,
            current_entry_count=verification.entry_count,
            current_head_seq=verification.head_seq,
            current_head_hash=verification.head_hash,
            fingerprinted_seq=parsed_fp.head_seq,
            fingerprinted_hash=parsed_fp.head_hash,
            fingerprinted_utc=parsed_fp.utc_time,
            fingerprinted_record_tag=parsed_fp.record_tag,
            expected_record_tag=expected_tag,
            spoken_summary=parsed_fp.spoken_summary,
            matched_entry_timestamp=target_entry.timestamp,
            issues=(),
        )

    added_since = verification.head_seq - parsed_fp.head_seq
    added_unit = 'entry' if added_since == 1 else 'entries'
    total_unit = 'entry' if verification.entry_count == 1 else 'entries'
    if added_since == 0:
        success_msg = (
            f'Full current work record verified ({verification.entry_count} {total_unit}). '
            f"The record through entry #{parsed_fp.head_seq} matches the Record stamp's "
            'verification code; 0 entries currently follow it '
            '(the time of sharing still requires independent evidence).'
        )
    else:
        success_msg = (
            f'Full current work record verified ({verification.entry_count} {total_unit}). '
            f"The record through entry #{parsed_fp.head_seq} matches the Record stamp's "
            f'verification code, with {added_since} {added_unit} currently following it '
            '(the time of sharing still requires independent evidence).'
        )
    return FingerprintVerificationResult(
        record_id=cleaned_record_id,
        valid=True,
        status='valid',
        failure_code=None,
        message=success_msg,
        chain_valid=True,
        chain_status=verification.status,
        current_entry_count=verification.entry_count,
        current_head_seq=verification.head_seq,
        current_head_hash=verification.head_hash,
        fingerprinted_seq=parsed_fp.head_seq,
        fingerprinted_hash=parsed_fp.head_hash,
        fingerprinted_utc=parsed_fp.utc_time,
        fingerprinted_record_tag=parsed_fp.record_tag,
        expected_record_tag=expected_tag,
        spoken_summary=parsed_fp.spoken_summary,
        entries_added_since=added_since,
        matched_entry_timestamp=target_entry.timestamp,
        issues=(),
    )
