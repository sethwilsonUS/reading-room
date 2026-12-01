"""Pure hash-chain construction and tamper detection for project work records."""
from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from .models import (
    Actor,
    EXPECTED_ENTRY_KEYS,
    EXPECTED_HEAD_KEYS,
    GENESIS_HASH,
    MAX_SUMMARY,
    SCHEMA_VERSION,
    VerificationIssue,
    VerificationResult,
    WorkRecordEntry,
    is_strict_int,
    utc_now,
    validate_attestation,
    validate_category,
    validate_details,
    validate_entry_type,
    validate_hex64,
    validate_identifier,
    validate_line,
    validate_producer,
    validate_timestamp,
)


def canonical_json(payload: dict[str, Any]) -> str:
    """Serialize a JSON object deterministically for hashing and append-only logs."""
    return json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def compute_content_hash(payload_without_hash: dict[str, Any]) -> str:
    """Compute the deterministic SHA-256 content & chain hash of a work-record entry."""
    return hashlib.sha256(canonical_json(payload_without_hash).encode('utf-8')).hexdigest()


def compute_checkpoint_hash(head_without_hash: dict[str, Any]) -> str:
    """Compute the deterministic SHA-256 digest of a head checkpoint record."""
    return hashlib.sha256(canonical_json(head_without_hash).encode('utf-8')).hexdigest()


def build_entry(
    *,
    record_id: str,
    seq: int,
    prev_hash: str,
    actor: Actor | dict[str, Any],
    entry_type: str,
    summary: str,
    category: str | None = None,
    details: dict[str, Any] | None = None,
    producer: str = 'work_record',
    attestation: str = 'system_recorded',
    timestamp: str | None = None,
    entry_id: str | None = None,
) -> WorkRecordEntry:
    """Validate inputs and construct a sealed, hash-chained entry."""
    cleaned_record_id = validate_identifier(record_id, 'record')
    if not is_strict_int(seq) or seq < 1:
        raise ValueError('Entry sequence number must be a positive integer.')
    cleaned_prev = validate_hex64(prev_hash, 'Previous hash')
    if seq == 1 and cleaned_prev != GENESIS_HASH:
        raise ValueError('First entry in a work record must link to the genesis hash.')
    resolved_actor = Actor.from_dict(actor)
    cleaned_type = validate_entry_type(entry_type)
    resolved_category = (
        validate_category(category)
        if category is not None
        else ('ai_assistance' if resolved_actor.kind == 'agent' or cleaned_type == 'manual_ai_entry' else 'author_work')
    )
    cleaned_attestation = validate_attestation(attestation)
    cleaned_producer = validate_producer(producer)
    cleaned_summary = validate_line(summary, 'Entry summary', maximum=MAX_SUMMARY, required=True)
    cleaned_details = validate_details(details)
    cleaned_timestamp = validate_timestamp(timestamp or utc_now(), 'Entry timestamp')
    cleaned_entry_id = validate_identifier(entry_id or f'wre_{uuid.uuid4().hex[:20]}', 'entry')

    body: dict[str, Any] = {
        'schema_version': SCHEMA_VERSION,
        'record_id': cleaned_record_id,
        'seq': seq,
        'entry_id': cleaned_entry_id,
        'timestamp': cleaned_timestamp,
        'actor': resolved_actor.to_dict(),
        'producer': cleaned_producer,
        'category': resolved_category,
        'entry_type': cleaned_type,
        'attestation': cleaned_attestation,
        'summary': cleaned_summary,
        'details': cleaned_details,
        'prev_hash': cleaned_prev,
    }
    content_hash = compute_content_hash(body)
    return WorkRecordEntry(
        schema_version=SCHEMA_VERSION,
        record_id=cleaned_record_id,
        seq=seq,
        entry_id=cleaned_entry_id,
        timestamp=cleaned_timestamp,
        actor=resolved_actor,
        producer=cleaned_producer,
        category=resolved_category,
        entry_type=cleaned_type,
        attestation=cleaned_attestation,
        summary=cleaned_summary,
        details=cleaned_details,
        prev_hash=cleaned_prev,
        content_hash=content_hash,
    )


def build_head(
    *,
    record_id: str,
    entry_count: int,
    head_seq: int,
    head_hash: str,
    updated_at: str | None = None,
) -> dict[str, Any]:
    """Construct a sealed checkpoint object that detects tail truncation or tail injection."""
    cleaned_record_id = validate_identifier(record_id, 'record')
    if not is_strict_int(entry_count) or entry_count < 0:
        raise ValueError('Checkpoint entry_count must be a non-negative integer.')
    if not is_strict_int(head_seq) or head_seq != entry_count:
        raise ValueError('Checkpoint head_seq must equal entry_count.')
    cleaned_hash = validate_hex64(head_hash, 'Head hash')
    cleaned_updated = validate_timestamp(updated_at or utc_now(), 'Checkpoint timestamp')
    body = {
        'schema_version': SCHEMA_VERSION,
        'record_id': cleaned_record_id,
        'entry_count': entry_count,
        'head_seq': head_seq,
        'head_hash': cleaned_hash,
        'updated_at': cleaned_updated,
    }
    return {**body, 'checkpoint_hash': compute_checkpoint_hash(body)}


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON key {key!r}.')
        result[key] = value
    return result


def parse_strict_json(raw: str) -> Any:
    """Parse JSON strictly, rejecting NaN/Infinity constants and duplicate object keys."""
    def reject_constant(token: str) -> Any:
        raise ValueError(f'Invalid JSON constant {token!r}.')

    return json.loads(raw, parse_constant=reject_constant, object_pairs_hook=_reject_duplicate_keys)


def verify_chain(
    record_id: str,
    *,
    raw_log_bytes: bytes | None,
    raw_head_bytes: bytes | None,
    has_log_file: bool,
    has_head_file: bool,
) -> tuple[VerificationResult, list[WorkRecordEntry]]:
    """Verify every line of the append-only log and its companion head checkpoint.

    Returns ``(verification_result, parsed_entries)`` where ``parsed_entries``
    contains every entry that could be parsed structurally (even if later or
    neighboring entries failed integrity verification), so UI/exports can warn
    explicitly without crashing.
    """
    cleaned_record_id = validate_identifier(record_id, 'record')
    issues: list[VerificationIssue] = []
    parsed_entries: list[WorkRecordEntry] = []

    if not has_log_file and not has_head_file:
        return (
            VerificationResult(
                record_id=cleaned_record_id,
                valid=True,
                status='empty',
                entry_count=0,
                head_seq=0,
                head_hash=GENESIS_HASH,
                issues=(),
            ),
            [],
        )

    # 1. Inspect the append-only JSONL log.
    lines: list[str] = []
    if has_log_file:
        assert raw_log_bytes is not None
        try:
            log_text = raw_log_bytes.decode('utf-8')
        except UnicodeDecodeError:
            issues.append(VerificationIssue(
                code='invalid_encoding',
                message='Work-record log is not valid UTF-8 text.',
            ))
            log_text = ''
        if log_text:
            if not log_text.endswith('\n'):
                issues.append(VerificationIssue(
                    code='unterminated_log',
                    message='Work-record log does not end with a newline (possible truncation or partial edit).',
                ))
                lines = log_text.split('\n')
            else:
                lines = log_text[:-1].split('\n')

    expected_prev_hash = GENESIS_HASH
    seen_entry_ids: set[str] = set()
    last_valid_hash = GENESIS_HASH
    last_seq = 0

    for line_no, line in enumerate(lines, start=1):
        if not line.strip():
            issues.append(VerificationIssue(
                code='malformed_line',
                line=line_no,
                seq=line_no,
                message=f'Line {line_no} is blank; append-only logs cannot contain empty lines.',
            ))
            continue
        try:
            obj = parse_strict_json(line)
        except ValueError as exc:
            issues.append(VerificationIssue(
                code='invalid_json',
                line=line_no,
                seq=line_no,
                message=f'Line {line_no} is not valid JSON ({exc}).',
            ))
            continue
        if not isinstance(obj, dict):
            issues.append(VerificationIssue(
                code='invalid_json',
                line=line_no,
                seq=line_no,
                message=f'Line {line_no} must be a JSON object.',
            ))
            continue

        keys = set(obj.keys())
        if keys != EXPECTED_ENTRY_KEYS:
            missing = sorted(EXPECTED_ENTRY_KEYS - keys)
            extra = sorted(keys - EXPECTED_ENTRY_KEYS)
            detail_parts = []
            if missing:
                detail_parts.append('missing ' + ', '.join(missing))
            if extra:
                detail_parts.append('unexpected ' + ', '.join(extra))
            issues.append(VerificationIssue(
                code='unexpected_keys',
                line=line_no,
                seq=obj.get('seq') if is_strict_int(obj.get('seq')) else line_no,
                message=f'Line {line_no} entry schema mismatch ({"; ".join(detail_parts)}).',
            ))
            continue

        try:
            entry = WorkRecordEntry.from_dict(obj)
        except ValueError as exc:
            issues.append(VerificationIssue(
                code='invalid_entry',
                line=line_no,
                seq=obj.get('seq') if is_strict_int(obj.get('seq')) else line_no,
                message=f'Line {line_no} failed entry validation: {exc}',
            ))
            continue

        parsed_entries.append(entry)

        if entry.record_id != cleaned_record_id:
            issues.append(VerificationIssue(
                code='record_id_mismatch',
                line=line_no,
                seq=entry.seq,
                message=f'Line {line_no} belongs to record {entry.record_id!r}, not {cleaned_record_id!r}.',
            ))

        if entry.seq != line_no:
            issues.append(VerificationIssue(
                code='sequence_mismatch',
                line=line_no,
                seq=entry.seq,
                message=f'Line {line_no} has sequence #{entry.seq}, expected #{line_no} (entry removed, inserted, or reordered).',
            ))

        if entry.entry_id in seen_entry_ids:
            issues.append(VerificationIssue(
                code='duplicate_entry_id',
                line=line_no,
                seq=entry.seq,
                message=f'Line {line_no} reuses entry identifier {entry.entry_id!r}.',
            ))
        seen_entry_ids.add(entry.entry_id)

        if entry.prev_hash != expected_prev_hash:
            issues.append(VerificationIssue(
                code='prev_hash_mismatch',
                line=line_no,
                seq=entry.seq,
                message=f'Line {line_no} (seq #{entry.seq}) previous hash does not match the preceding entry (chain broken by removal, insertion, or reordering).',
            ))

        payload_without_hash = {k: v for k, v in obj.items() if k != 'content_hash'}
        expected_content_hash = compute_content_hash(payload_without_hash)
        if entry.content_hash != expected_content_hash:
            issues.append(VerificationIssue(
                code='content_hash_mismatch',
                line=line_no,
                seq=entry.seq,
                message=f'Line {line_no} (seq #{entry.seq}) content hash mismatch (entry content was altered).',
            ))

        expected_prev_hash = entry.content_hash
        last_valid_hash = entry.content_hash
        last_seq = entry.seq

    actual_count = len(lines)

    # 2. Inspect and cross-check the head checkpoint (catches tail truncation & tail injection).
    if not has_head_file:
        issues.append(VerificationIssue(
            code='missing_checkpoint',
            message='Work-record head checkpoint is missing; tail truncation or insertion cannot be ruled out.',
        ))
    else:
        assert raw_head_bytes is not None
        head_obj: Any = None
        head_parsed = False
        try:
            head_obj = parse_strict_json(raw_head_bytes.decode('utf-8'))
            head_parsed = True
        except (UnicodeDecodeError, ValueError) as exc:
            issues.append(VerificationIssue(
                code='invalid_checkpoint',
                message=f'Work-record head checkpoint is not valid JSON ({exc}).',
            ))
        if head_parsed and isinstance(head_obj, dict):
            if set(head_obj.keys()) != EXPECTED_HEAD_KEYS:
                issues.append(VerificationIssue(
                    code='invalid_checkpoint',
                    message='Work-record head checkpoint has missing or unexpected fields.',
                ))
            else:
                head_valid = True
                if not is_strict_int(head_obj['schema_version']) or head_obj['schema_version'] != SCHEMA_VERSION:
                    head_valid = False
                    issues.append(VerificationIssue(
                        code='invalid_checkpoint',
                        message='Work-record head checkpoint has an unsupported schema version.',
                    ))
                if head_obj['record_id'] != cleaned_record_id:
                    head_valid = False
                    issues.append(VerificationIssue(
                        code='checkpoint_record_mismatch',
                        message='Work-record head checkpoint belongs to a different record.',
                    ))
                if not is_strict_int(head_obj['entry_count']) or head_obj['entry_count'] < 0:
                    head_valid = False
                    issues.append(VerificationIssue(
                        code='invalid_checkpoint',
                        message='Work-record head checkpoint has an invalid entry_count.',
                    ))
                if not is_strict_int(head_obj['head_seq']) or head_obj['head_seq'] < 0:
                    head_valid = False
                    issues.append(VerificationIssue(
                        code='invalid_checkpoint',
                        message='Work-record head checkpoint has an invalid head_seq.',
                    ))
                try:
                    validate_hex64(head_obj['head_hash'], 'Head hash')
                    validate_hex64(head_obj['checkpoint_hash'], 'Checkpoint hash')
                    validate_timestamp(head_obj['updated_at'], 'Checkpoint timestamp')
                except ValueError as exc:
                    head_valid = False
                    issues.append(VerificationIssue(
                        code='invalid_checkpoint',
                        message=f'Work-record head checkpoint failed validation: {exc}',
                    ))
                if head_valid:
                    head_body = {k: v for k, v in head_obj.items() if k != 'checkpoint_hash'}
                    if compute_checkpoint_hash(head_body) != head_obj['checkpoint_hash']:
                        issues.append(VerificationIssue(
                            code='checkpoint_hash_mismatch',
                            message='Work-record head checkpoint digest does not match its fields (checkpoint was altered).',
                        ))
                    if head_obj['head_seq'] != head_obj['entry_count']:
                        issues.append(VerificationIssue(
                            code='invalid_checkpoint',
                            message='Work-record head checkpoint sequence does not match its entry count.',
                        ))
                    if not has_log_file and head_obj['entry_count'] > 0:
                        issues.append(VerificationIssue(
                            code='missing_log',
                            message=f"Work-record log file is missing while checkpoint expects {head_obj['entry_count']} entries.",
                        ))
                    else:
                        if actual_count != head_obj['entry_count']:
                            issues.append(VerificationIssue(
                                code='entry_count_mismatch',
                                message=(
                                    f"Log contains {actual_count} entries, but checkpoint expects "
                                    f"{head_obj['entry_count']} (tail entry removed or inserted)."
                                ),
                            ))
                        if last_seq != head_obj['head_seq']:
                            issues.append(VerificationIssue(
                                code='head_seq_mismatch',
                                message=(
                                    f"Last log entry has sequence #{last_seq}, but checkpoint expects "
                                    f"#{head_obj['head_seq']}."
                                ),
                            ))
                        if last_valid_hash != head_obj['head_hash']:
                            issues.append(VerificationIssue(
                                code='head_hash_mismatch',
                                message='Final log entry hash does not match the head checkpoint (tail altered, removed, or inserted).',
                            ))
        elif head_parsed:
            issues.append(VerificationIssue(
                code='invalid_checkpoint',
                message='Work-record head checkpoint must be a JSON object.',
            ))

    valid = len(issues) == 0
    status = 'tampered' if not valid else ('empty' if actual_count == 0 else 'valid')
    return (
        VerificationResult(
            record_id=cleaned_record_id,
            valid=valid,
            status=status,
            entry_count=actual_count,
            head_seq=last_seq,
            head_hash=last_valid_hash,
            issues=tuple(issues),
        ),
        parsed_entries,
    )
