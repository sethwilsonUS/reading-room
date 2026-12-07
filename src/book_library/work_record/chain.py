"""Pure hash-chain construction and tamper detection for project work records."""
from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from .assistant_chats import validate_assistant_chat_chain_references
from .models import (
    ASSISTANT_CHAT_ENTRY_TYPES,
    ASSISTANT_CHAT_LARGE_DETAILS_ENTRY_TYPES,
    ASSISTANT_CHAT_LINK_ENTRY_TYPE,
    Actor,
    EXPECTED_ENTRY_KEYS,
    EXPECTED_HEAD_KEYS,
    EXPECTED_PENDING_KEYS,
    GENESIS_HASH,
    MAX_ASSISTANT_CHAT_DETAILS_BYTES,
    MAX_DETAILS_BYTES,
    MAX_SUMMARY,
    RECORD_EVENT_ENTRY_TYPES,
    SCHEMA_VERSION,
    VerificationIssue,
    VerificationResult,
    WorkRecordEntry,
    is_strict_int,
    utc_now,
    validate_attestation,
    validate_category,
    validate_details,
    validate_entry_semantics,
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


def _canonical_utf8(payload: dict[str, Any]) -> bytes:
    """Encode canonical JSON as strict UTF-8, rejecting unpaired Unicode surrogates."""
    raw = canonical_json(payload)
    try:
        return raw.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError('Record payload contains invalid unpaired Unicode surrogate characters.') from None


def compute_content_hash(payload_without_hash: dict[str, Any]) -> str:
    """Compute the deterministic SHA-256 content & chain hash of a work-record entry."""
    return hashlib.sha256(_canonical_utf8(payload_without_hash)).hexdigest()


def compute_checkpoint_hash(head_without_hash: dict[str, Any]) -> str:
    """Compute the deterministic SHA-256 digest of a head checkpoint record."""
    return hashlib.sha256(_canonical_utf8(head_without_hash)).hexdigest()


def compute_pending_hash(pending_without_hash: dict[str, Any]) -> str:
    """Compute the deterministic SHA-256 digest of a staged pending-append record."""
    return hashlib.sha256(_canonical_utf8(pending_without_hash)).hexdigest()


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
    if category is not None:
        resolved_category = validate_category(category)
    elif cleaned_type == 'record_fingerprint_shared':
        resolved_category = 'ai_assistance' if resolved_actor.kind == 'agent' else 'record_event'
    elif cleaned_type in RECORD_EVENT_ENTRY_TYPES:
        resolved_category = 'record_event'
    elif resolved_actor.kind == 'agent' or cleaned_type in (
        'manual_ai_entry',
        'conversation_linked',
        'conversation_unlinked',
        'ai_revision',
        'assistant_chat_linked',
        'assistant_chat_user_turn',
        'assistant_chat_assistant_turn',
    ):
        resolved_category = 'ai_assistance'
    else:
        resolved_category = 'author_work'
    cleaned_attestation = validate_attestation(attestation)
    cleaned_producer = validate_producer(producer)
    cleaned_summary = validate_line(summary, 'Entry summary', maximum=MAX_SUMMARY, required=True)
    max_det = (
        MAX_ASSISTANT_CHAT_DETAILS_BYTES
        if cleaned_type in ASSISTANT_CHAT_LARGE_DETAILS_ENTRY_TYPES
        else MAX_DETAILS_BYTES
    )
    cleaned_details = validate_details(details, max_bytes=max_det)
    validate_entry_semantics(
        actor=resolved_actor,
        category=resolved_category,
        entry_type=cleaned_type,
        attestation=cleaned_attestation,
        details=cleaned_details,
    )
    cleaned_timestamp = validate_timestamp(timestamp or utc_now(), 'Entry timestamp')
    if cleaned_type == ASSISTANT_CHAT_LINK_ENTRY_TYPE and cleaned_details.get('linked_at') != cleaned_timestamp:
        raise ValueError('An assistant_chat_linked entry timestamp must match details.linked_at.')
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


def build_pending(
    *,
    record_id: str,
    expected_entry_count: int,
    expected_head_seq: int,
    expected_head_hash: str,
    entry: WorkRecordEntry,
) -> dict[str, Any]:
    """Build a cryptographically bound pending-append intent record for crash recovery."""
    cleaned_record_id = validate_identifier(record_id, 'record')
    if not is_strict_int(expected_entry_count) or expected_entry_count < 0:
        raise ValueError('Pending expected_entry_count must be a non-negative integer.')
    if not is_strict_int(expected_head_seq) or expected_head_seq != expected_entry_count:
        raise ValueError('Pending expected_head_seq must equal expected_entry_count.')
    cleaned_prev = validate_hex64(expected_head_hash, 'Expected head hash')
    if entry.record_id != cleaned_record_id:
        raise ValueError('Pending entry record_id must match record_id.')
    if entry.seq != expected_entry_count + 1 or entry.prev_hash != cleaned_prev:
        raise ValueError('Pending entry must chain directly from the expected head.')
    body = {
        'schema_version': SCHEMA_VERSION,
        'record_id': cleaned_record_id,
        'expected_entry_count': expected_entry_count,
        'expected_head_seq': expected_head_seq,
        'expected_head_hash': cleaned_prev,
        'entry': entry.to_dict(),
        'entry_hash': entry.content_hash,
    }
    return {**body, 'pending_hash': compute_pending_hash(body)}


def parse_pending(record_id: str, raw_pending_bytes: bytes) -> tuple[dict[str, Any], WorkRecordEntry]:
    """Strictly validate a pending-append record; raises ValueError on any corruption."""
    cleaned_record_id = validate_identifier(record_id, 'record')
    try:
        obj = parse_strict_json(raw_pending_bytes.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f'Pending append record is not valid JSON ({exc}).') from None
    if not isinstance(obj, dict) or set(obj.keys()) != EXPECTED_PENDING_KEYS:
        raise ValueError('Pending append record has missing or unexpected fields.')
    if not is_strict_int(obj['schema_version']) or obj['schema_version'] != SCHEMA_VERSION:
        raise ValueError('Pending append record has an unsupported schema version.')
    if obj['record_id'] != cleaned_record_id:
        raise ValueError('Pending append record belongs to a different record.')
    expected_count = obj['expected_entry_count']
    expected_seq = obj['expected_head_seq']
    if not is_strict_int(expected_count) or expected_count < 0:
        raise ValueError('Pending append record has an invalid expected_entry_count.')
    if not is_strict_int(expected_seq) or expected_seq != expected_count:
        raise ValueError('Pending append record has an invalid expected_head_seq.')
    expected_head_hash = validate_hex64(obj['expected_head_hash'], 'Expected head hash')
    entry_hash = validate_hex64(obj['entry_hash'], 'Pending entry hash')
    pending_hash = validate_hex64(obj['pending_hash'], 'Pending hash')
    raw_entry = obj['entry']
    if not isinstance(raw_entry, dict):
        raise ValueError('Pending append entry must be a JSON object.')
    entry = WorkRecordEntry.from_dict(raw_entry)
    if entry.record_id != cleaned_record_id:
        raise ValueError('Pending append entry belongs to a different record.')
    if entry.seq != expected_count + 1 or entry.prev_hash != expected_head_hash:
        raise ValueError('Pending append entry does not chain from expected head.')
    payload_without_hash = {k: v for k, v in raw_entry.items() if k != 'content_hash'}
    if compute_content_hash(payload_without_hash) != entry.content_hash or entry.content_hash != entry_hash:
        raise ValueError('Pending append entry hash mismatch.')
    pending_body = {k: v for k, v in obj.items() if k != 'pending_hash'}
    if compute_pending_hash(pending_body) != pending_hash:
        raise ValueError('Pending append digest mismatch.')
    return obj, entry


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON key {key!r}.')
        result[key] = value
    return result


MAX_JSON_DEPTH = 64


def _check_json_depth(value: Any, *, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Iteratively reject JSON payloads nested deeper than ``max_depth`` (Python 3.15 safe)."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise ValueError('JSON exceeds maximum supported nesting depth.')
        if isinstance(current, dict):
            next_depth = depth + 1
            for item in current.values():
                stack.append((item, next_depth))
        elif isinstance(current, list):
            next_depth = depth + 1
            for item in current:
                stack.append((item, next_depth))


def parse_strict_json(raw: str, *, max_depth: int | None = MAX_JSON_DEPTH) -> Any:
    """Parse JSON strictly, rejecting NaN/Infinity constants, duplicate keys, and excessive nesting."""
    def reject_constant(token: str) -> Any:
        raise ValueError(f'Invalid JSON constant {token!r}.')

    try:
        parsed = json.loads(raw, parse_constant=reject_constant, object_pairs_hook=_reject_duplicate_keys)
    except RecursionError:
        raise ValueError('JSON exceeds maximum supported nesting depth.') from None
    if max_depth is not None:
        _check_json_depth(parsed, max_depth=max_depth)
    return parsed


def verify_chain(
    record_id: str,
    *,
    raw_log_bytes: bytes | None,
    raw_head_bytes: bytes | None,
    has_log_file: bool,
    has_head_file: bool,
    raw_pending_bytes: bytes | None = None,
    has_pending_file: bool = False,
    allow_pending_link_incomplete: bool = False,
) -> tuple[VerificationResult, list[WorkRecordEntry]]:
    """Verify every line of the append-only log, its head checkpoint, and any pending append.

    Returns ``(verification_result, parsed_entries)`` where ``parsed_entries``
    contains every entry that could be parsed structurally (even if later or
    neighboring entries failed integrity verification), so UI/exports can warn
    explicitly without crashing.
    """
    cleaned_record_id = validate_identifier(record_id, 'record')

    if has_pending_file:
        assert raw_pending_bytes is not None
        try:
            pending_obj, pending_entry = parse_pending(cleaned_record_id, raw_pending_bytes)
        except ValueError as exc:
            base_res, base_entries = _verify_log_and_head(
                cleaned_record_id,
                raw_log_bytes=raw_log_bytes,
                raw_head_bytes=raw_head_bytes,
                has_log_file=has_log_file,
                has_head_file=has_head_file,
            )
            issues = (
                *base_res.issues,
                VerificationIssue(code='invalid_pending', message=str(exc)),
            )
            return (
                VerificationResult(
                    record_id=cleaned_record_id,
                    valid=False,
                    status='tampered',
                    entry_count=base_res.entry_count,
                    head_seq=base_res.head_seq,
                    head_hash=base_res.head_hash,
                    issues=issues,
                ),
                base_entries,
            )

        expected_count = pending_obj['expected_entry_count']
        expected_head_hash = pending_obj['expected_head_hash']
        pending_line = canonical_json(pending_obj['entry'])
        pending_line_bytes = (pending_line + '\n').encode('utf-8')

        # Case A: Interruption after writing head.json (before removing pending.json),
        # or interruption before appending to entries.jsonl (including a 0-byte file
        # created by opening entries.jsonl before any bytes were written).
        if (
            expected_count == 0
            and expected_head_hash == GENESIS_HASH
            and not has_head_file
            and has_log_file
            and raw_log_bytes == b''
        ):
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

        base_res, base_entries = _verify_log_and_head(
            cleaned_record_id,
            raw_log_bytes=raw_log_bytes,
            raw_head_bytes=raw_head_bytes,
            has_log_file=has_log_file,
            has_head_file=has_head_file,
        )

        def _is_base_recoverable(res: VerificationResult) -> bool:
            if res.valid:
                return True
            return (
                allow_pending_link_incomplete
                and bool(res.issues)
                and all(iss.code == 'invalid_chat_link_reference' for iss in res.issues)
            )

        if _is_base_recoverable(base_res):
            if (
                base_res.entry_count == expected_count
                and base_res.head_hash == expected_head_hash
                and not any(existing.entry_id == pending_entry.entry_id for existing in base_entries)
            ):
                return base_res, base_entries
            if (
                base_res.entry_count == expected_count + 1
                and base_res.head_hash == pending_entry.content_hash
                and raw_log_bytes is not None
                and raw_log_bytes.endswith(pending_line_bytes)
            ):
                return base_res, base_entries

        # Case B: Interruption after appending the exact staged pending entry (or a non-empty
        # strict byte prefix of it during a short write) to entries.jsonl, before head.json was
        # updated. Recover ONLY on exact byte & prior-chain match and unique entry_id.
        if has_log_file and raw_log_bytes is not None:
            prefix_bytes: bytes | None = None
            if raw_log_bytes.endswith(pending_line_bytes):
                prefix_bytes = raw_log_bytes[: len(raw_log_bytes) - len(pending_line_bytes)]
            else:
                last_nl = raw_log_bytes.rfind(b'\n')
                split_at = last_nl + 1 if last_nl != -1 else 0
                partial_bytes = raw_log_bytes[split_at:]
                if (
                    0 < len(partial_bytes) < len(pending_line_bytes)
                    and pending_line_bytes.startswith(partial_bytes)
                ):
                    prefix_bytes = raw_log_bytes[:split_at]

            if prefix_bytes is not None:
                prefix_has_log = len(prefix_bytes) > 0
                prefix_res, prefix_entries = _verify_log_and_head(
                    cleaned_record_id,
                    raw_log_bytes=prefix_bytes if prefix_has_log else None,
                    raw_head_bytes=raw_head_bytes,
                    has_log_file=prefix_has_log,
                    has_head_file=has_head_file,
                )
                if (
                    _is_base_recoverable(prefix_res)
                    and prefix_res.entry_count == expected_count
                    and prefix_res.head_hash == expected_head_hash
                ):
                    if any(existing.entry_id == pending_entry.entry_id for existing in prefix_entries):
                        issues = (
                            *base_res.issues,
                            VerificationIssue(
                                code='duplicate_entry_id',
                                seq=pending_entry.seq,
                                message=(
                                    f'Pending append entry reuses existing entry identifier '
                                    f'{pending_entry.entry_id!r}.'
                                ),
                            ),
                            VerificationIssue(
                                code='invalid_pending',
                                message='Pending append record duplicates an existing entry identifier.',
                            ),
                        )
                        return (
                            VerificationResult(
                                record_id=cleaned_record_id,
                                valid=False,
                                status='tampered',
                                entry_count=base_res.entry_count,
                                head_seq=base_res.head_seq,
                                head_hash=base_res.head_hash,
                                issues=issues,
                            ),
                            base_entries,
                        )
                    combined = [*prefix_entries, pending_entry]
                    combined_chat_issues: list[VerificationIssue] = []
                    if any(entry.entry_type in ASSISTANT_CHAT_LARGE_DETAILS_ENTRY_TYPES for entry in combined):
                        for chat_iss in validate_assistant_chat_chain_references(combined):
                            chat_seq = chat_iss.get('seq') if is_strict_int(chat_iss.get('seq')) else None
                            combined_chat_issues.append(
                                VerificationIssue(
                                    code=str(chat_iss['code']),
                                    line=chat_seq,
                                    seq=chat_seq,
                                    message=str(chat_iss['message']),
                                )
                            )
                    if not combined_chat_issues:
                        return (
                            VerificationResult(
                                record_id=cleaned_record_id,
                                valid=True,
                                status='valid',
                                entry_count=expected_count + 1,
                                head_seq=pending_entry.seq,
                                head_hash=pending_entry.content_hash,
                                issues=(),
                            ),
                            combined,
                        )
                    if allow_pending_link_incomplete and all(
                        iss.code == 'invalid_chat_link_reference' for iss in combined_chat_issues
                    ):
                        return (
                            VerificationResult(
                                record_id=cleaned_record_id,
                                valid=False,
                                status='tampered',
                                entry_count=expected_count + 1,
                                head_seq=pending_entry.seq,
                                head_hash=pending_entry.content_hash,
                                issues=tuple(combined_chat_issues),
                            ),
                            combined,
                        )

        # Pending file does not match any valid interruption point: fail closed.
        issues = (
            *base_res.issues,
            VerificationIssue(
                code='invalid_pending',
                message='Pending append record does not match the current log and checkpoint state.',
            ),
        )
        return (
            VerificationResult(
                record_id=cleaned_record_id,
                valid=False,
                status='tampered',
                entry_count=base_res.entry_count,
                head_seq=base_res.head_seq,
                head_hash=base_res.head_hash,
                issues=issues,
            ),
            base_entries,
        )

    return _verify_log_and_head(
        cleaned_record_id,
        raw_log_bytes=raw_log_bytes,
        raw_head_bytes=raw_head_bytes,
        has_log_file=has_log_file,
        has_head_file=has_head_file,
    )


def _verify_log_and_head(
    cleaned_record_id: str,
    *,
    raw_log_bytes: bytes | None,
    raw_head_bytes: bytes | None,
    has_log_file: bool,
    has_head_file: bool,
) -> tuple[VerificationResult, list[WorkRecordEntry]]:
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
        try:
            expected_content_hash = compute_content_hash(payload_without_hash)
        except ValueError as exc:
            issues.append(VerificationIssue(
                code='invalid_entry',
                line=line_no,
                seq=entry.seq,
                message=f'Line {line_no} (seq #{entry.seq}) cannot be canonically encoded: {exc}',
            ))
            continue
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

    # 1b. Cross-entry verification of native assistant-chat links, turn IDs, and branch references.
    if any(entry.entry_type in ASSISTANT_CHAT_LARGE_DETAILS_ENTRY_TYPES for entry in parsed_entries):
        for chat_iss in validate_assistant_chat_chain_references(parsed_entries):
            chat_seq = chat_iss.get('seq') if is_strict_int(chat_iss.get('seq')) else None
            issues.append(VerificationIssue(
                code=str(chat_iss['code']),
                line=chat_seq,
                seq=chat_seq,
                message=str(chat_iss['message']),
            ))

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
