"""Standalone append-only file store for tamper-evident project work records.

Operates on any directory supplied by a caller with zero dependency on
``book_library`` internals. Records are never auto-deleted or silently edited.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Iterator

from .chain import build_entry, build_head, build_pending, canonical_json, parse_pending, verify_chain
from .export import render_html, render_markdown, safe_export_filename, summarize_entries
from .models import (
    Actor,
    ExportContext,
    MAX_DESCRIPTION,
    MAX_SUMMARY,
    MAX_TOOL,
    VerificationResult,
    WorkRecordEntry,
    WorkRecordIntegrityError,
    utc_now,
    validate_identifier,
    validate_iso_date,
    validate_line,
    validate_multiline,
)

LOG_FILENAME = 'entries.jsonl'
HEAD_FILENAME = 'head.json'
PENDING_FILENAME = 'pending.json'
LOCK_FILENAME = '.lock'


def _assert_ordinary_dir(path: Path, label: str) -> None:
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise ValueError(f'{label} must be an ordinary directory.')


def _assert_ordinary_file(path: Path, label: str) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f'{label} must be an ordinary file.')


def _fsync_dir(path: Path) -> None:
    """Flush directory entry changes (mkdir, rename, unlink) to stable storage."""
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    dir_fd = os.open(path, flags)
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.EBADF, errno.EOPNOTSUPP):
            raise
    finally:
        os.close(dir_fd)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        _fsync_dir(path.parent)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


class WorkRecordStore:
    """Reusable append-only store for hash-chained project work records."""

    def __init__(self, base_dir: Path | str):
        self.base_dir = Path(base_dir)

    def _record_dir(self, record_id: str) -> Path:
        cleaned = validate_identifier(record_id, 'record')
        _assert_ordinary_dir(self.base_dir, 'Work-record store directory')
        record_dir = self.base_dir / cleaned
        if self.base_dir.exists():
            resolved_base = self.base_dir.resolve()
            resolved_child = (resolved_base / cleaned).resolve()
            if resolved_child.parent != resolved_base:
                raise ValueError('Invalid record identifier path.')
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        return record_dir

    @contextlib.contextmanager
    def _write_lock(self, record_dir: Path) -> Iterator[None]:
        _assert_ordinary_dir(self.base_dir, 'Work-record store directory')
        created_parents: list[Path] = []
        cursor = record_dir
        while not cursor.exists() and cursor != cursor.parent:
            created_parents.append(cursor.parent)
            cursor = cursor.parent
        record_dir.mkdir(parents=True, exist_ok=True)
        _assert_ordinary_dir(record_dir, 'Work-record directory')
        for parent in reversed(created_parents):
            _fsync_dir(parent)
        lock_path = record_dir / LOCK_FILENAME
        _assert_ordinary_file(lock_path, 'Work-record lock file')
        with lock_path.open('a+b') as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    @contextlib.contextmanager
    def _read_lock(self, record_dir: Path) -> Iterator[None]:
        lock_path = record_dir / LOCK_FILENAME
        if lock_path.is_symlink():
            raise ValueError('Work-record lock file must be an ordinary file.')
        if not lock_path.exists():
            yield
            return
        if not lock_path.is_file():
            raise ValueError('Work-record lock file must be an ordinary file.')
        with lock_path.open('rb') as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _read_and_verify_unlocked(self, record_id: str, record_dir: Path) -> tuple[VerificationResult, list[WorkRecordEntry]]:
        log_path = record_dir / LOG_FILENAME
        head_path = record_dir / HEAD_FILENAME
        pending_path = record_dir / PENDING_FILENAME
        _assert_ordinary_file(log_path, 'Work-record log file')
        _assert_ordinary_file(head_path, 'Work-record head checkpoint')
        _assert_ordinary_file(pending_path, 'Work-record pending append record')
        has_log = log_path.exists()
        has_head = head_path.exists()
        has_pending = pending_path.exists()
        raw_log = log_path.read_bytes() if has_log else None
        raw_head = head_path.read_bytes() if has_head else None
        raw_pending = pending_path.read_bytes() if has_pending else None
        return verify_chain(
            record_id,
            raw_log_bytes=raw_log,
            raw_head_bytes=raw_head,
            has_log_file=has_log,
            has_head_file=has_head,
            raw_pending_bytes=raw_pending,
            has_pending_file=has_pending,
        )

    def _read_and_verify_synchronized(self, record_id: str, record_dir: Path) -> tuple[VerificationResult, list[WorkRecordEntry]]:
        """Read and verify a record safely against concurrent first-append lock creation."""
        lock_path = record_dir / LOCK_FILENAME
        for _ in range(5):
            if lock_path.is_symlink():
                raise ValueError('Work-record lock file must be an ordinary file.')
            if lock_path.exists():
                with self._read_lock(record_dir):
                    return self._read_and_verify_unlocked(record_id, record_dir)
            try:
                snapshot = self._read_and_verify_unlocked(record_id, record_dir)
            except FileNotFoundError:
                continue
            if lock_path.exists():
                # A writer initialized the lock during our unlocked snapshot; discard and retry under LOCK_SH.
                continue
            return snapshot
        with self._read_lock(record_dir):
            return self._read_and_verify_unlocked(record_id, record_dir)

    def _recover_pending_unlocked(
        self,
        record_id: str,
        record_dir: Path,
    ) -> tuple[VerificationResult, list[WorkRecordEntry]]:
        """Complete or discard a staged pending append under the exclusive write lock."""
        verification, parsed = self._read_and_verify_unlocked(record_id, record_dir)
        if not verification.valid:
            first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
            raise WorkRecordIntegrityError(
                f'Cannot append to tampered work record {record_id!r}: {first_msg}',
                verification=verification,
            )
        pending_path = record_dir / PENDING_FILENAME
        if pending_path.exists():
            log_path = record_dir / LOG_FILENAME
            head_path = record_dir / HEAD_FILENAME
            _assert_ordinary_file(log_path, 'Work-record log file')
            _assert_ordinary_file(head_path, 'Work-record head checkpoint')
            pending_obj, _ = parse_pending(record_id, pending_path.read_bytes())
            pending_line_bytes = (canonical_json(pending_obj['entry']) + '\n').encode('utf-8')
            if verification.entry_count > 0:
                needs_head = True
                if head_path.exists():
                    try:
                        current_head = json.loads(head_path.read_text(encoding='utf-8'))
                        needs_head = not (
                            isinstance(current_head, dict)
                            and current_head.get('entry_count') == verification.entry_count
                            and current_head.get('head_hash') == verification.head_hash
                        )
                    except (OSError, ValueError):
                        needs_head = True
                # When recovery commits a staged entry into head.json, complete any short write
                # and always fsync entries.jsonl before writing head.json or removing pending.json.
                if needs_head and log_path.exists():
                    raw_log = log_path.read_bytes()
                    remainder = b''
                    if not raw_log.endswith(pending_line_bytes):
                        last_nl = raw_log.rfind(b'\n')
                        split_at = last_nl + 1 if last_nl != -1 else 0
                        partial_bytes = raw_log[split_at:]
                        if (
                            0 < len(partial_bytes) < len(pending_line_bytes)
                            and pending_line_bytes.startswith(partial_bytes)
                        ):
                            remainder = pending_line_bytes[len(partial_bytes) :]
                    with log_path.open('ab') as log_stream:
                        if remainder:
                            log_stream.write(remainder)
                            log_stream.flush()
                        os.fsync(log_stream.fileno())
                if needs_head:
                    head_payload = build_head(
                        record_id=record_id,
                        entry_count=verification.entry_count,
                        head_seq=verification.head_seq,
                        head_hash=verification.head_hash,
                        updated_at=parsed[-1].timestamp,
                    )
                    _atomic_write_json(head_path, head_payload)
            elif log_path.exists() and log_path.stat().st_size == 0 and not head_path.exists():
                log_path.unlink()
            pending_path.unlink()
            _fsync_dir(record_dir)
            verification, parsed = self._read_and_verify_unlocked(record_id, record_dir)
            if not verification.valid:
                first_msg = verification.issues[0].message if verification.issues else 'Hash-chain verification failed.'
                raise WorkRecordIntegrityError(
                    f'Work record recovery failed for {record_id!r}: {first_msg}',
                    verification=verification,
                )
        return verification, parsed

    def recover(self, record_id: str) -> VerificationResult:
        """Complete or discard any staged ``pending.json`` record under the write lock."""
        cleaned = validate_identifier(record_id, 'record')
        record_dir = self._record_dir(cleaned)
        if not record_dir.exists():
            result, _ = verify_chain(
                cleaned,
                raw_log_bytes=None,
                raw_head_bytes=None,
                has_log_file=False,
                has_head_file=False,
            )
            return result
        with self._write_lock(record_dir):
            verification, _ = self._recover_pending_unlocked(cleaned, record_dir)
            return verification

    def list_record_ids(self) -> list[str]:
        """List record identifiers currently stored on disk (read-only)."""
        _assert_ordinary_dir(self.base_dir, 'Work-record store directory')
        if not self.base_dir.exists():
            return []
        ids: list[str] = []
        for child in sorted(self.base_dir.iterdir(), key=lambda p: p.name):
            if child.name.startswith('.') or child.is_symlink() or not child.is_dir():
                continue
            if (
                (child / LOG_FILENAME).exists()
                or (child / HEAD_FILENAME).exists()
                or (child / PENDING_FILENAME).exists()
            ):
                ids.append(child.name)
        return ids

    def verify(self, record_id: str) -> VerificationResult:
        """Verify a record's hash chain and checkpoint without modifying files on disk."""
        cleaned = validate_identifier(record_id, 'record')
        record_dir = self._record_dir(cleaned)
        if not record_dir.exists():
            result, _ = verify_chain(
                cleaned,
                raw_log_bytes=None,
                raw_head_bytes=None,
                has_log_file=False,
                has_head_file=False,
            )
            return result
        result, _ = self._read_and_verify_synchronized(cleaned, record_dir)
        return result

    def inspect(self, record_id: str) -> dict[str, Any]:
        """Return verification status, summary counts, and structurally readable entries."""
        cleaned = validate_identifier(record_id, 'record')
        record_dir = self._record_dir(cleaned)
        if not record_dir.exists():
            result, parsed = verify_chain(
                cleaned,
                raw_log_bytes=None,
                raw_head_bytes=None,
                has_log_file=False,
                has_head_file=False,
            )
        else:
            result, parsed = self._read_and_verify_synchronized(cleaned, record_dir)
        return {
            'record_id': cleaned,
            'verification': result.to_dict(),
            'summary': summarize_entries(parsed),
            'entries': [entry.to_dict() for entry in parsed],
        }

    def entries(self, record_id: str) -> list[WorkRecordEntry]:
        """Return verified entries in sequence order; raises WorkRecordIntegrityError if tampered."""
        cleaned = validate_identifier(record_id, 'record')
        record_dir = self._record_dir(cleaned)
        if not record_dir.exists():
            return []
        result, parsed = self._read_and_verify_synchronized(cleaned, record_dir)
        if not result.valid:
            first_msg = result.issues[0].message if result.issues else 'Hash-chain verification failed.'
            raise WorkRecordIntegrityError(
                f'Project work record {cleaned!r} failed integrity verification: {first_msg}',
                verification=result,
            )
        return parsed

    def append(
        self,
        record_id: str,
        *,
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
        """Append one hash-chained entry to ``record_id`` under an exclusive record lock.

        Uses a staged ``pending.json`` commit record so interruptions before or
        after writing the log or head checkpoint are cleanly recoverable without
        ever weakening tamper detection for arbitrary extra tail entries.
        """
        cleaned = validate_identifier(record_id, 'record')
        record_dir = self._record_dir(cleaned)
        with self._write_lock(record_dir):
            verification, parsed = self._recover_pending_unlocked(cleaned, record_dir)
            next_seq = verification.entry_count + 1
            entry = build_entry(
                record_id=cleaned,
                seq=next_seq,
                prev_hash=verification.head_hash,
                actor=actor,
                entry_type=entry_type,
                summary=summary,
                category=category,
                details=details,
                producer=producer,
                attestation=attestation,
                timestamp=timestamp,
                entry_id=entry_id,
            )
            if any(existing.entry_id == entry.entry_id for existing in parsed):
                raise ValueError(
                    f'Work-record entry identifier {entry.entry_id!r} already exists in record {cleaned!r}.'
                )
            log_path = record_dir / LOG_FILENAME
            head_path = record_dir / HEAD_FILENAME
            pending_path = record_dir / PENDING_FILENAME
            _assert_ordinary_file(log_path, 'Work-record log file')
            _assert_ordinary_file(head_path, 'Work-record head checkpoint')
            _assert_ordinary_file(pending_path, 'Work-record pending append record')

            serialized_line = (canonical_json(entry.to_dict()) + '\n').encode('utf-8')
            pending_payload = build_pending(
                record_id=cleaned,
                expected_entry_count=verification.entry_count,
                expected_head_seq=verification.head_seq,
                expected_head_hash=verification.head_hash,
                entry=entry,
            )
            head_payload = build_head(
                record_id=cleaned,
                entry_count=next_seq,
                head_seq=next_seq,
                head_hash=entry.content_hash,
                updated_at=entry.timestamp,
            )

            _atomic_write_json(pending_path, pending_payload)
            log_created = not log_path.exists()
            with log_path.open('ab') as log_stream:
                log_stream.write(serialized_line)
                log_stream.flush()
                os.fsync(log_stream.fileno())
            if log_created:
                _fsync_dir(record_dir)
            _atomic_write_json(head_path, head_payload)
            pending_path.unlink()
            _fsync_dir(record_dir)
            return entry

    def add_manual_ai_entry(
        self,
        record_id: str,
        *,
        event_date: str,
        tool: str,
        description: str,
        actor: Actor | dict[str, Any] | None = None,
        producer: str = 'work_record',
        timestamp: str | None = None,
    ) -> WorkRecordEntry:
        """Append an author-attested Manual AI entry (distinct from library-verified capture)."""
        resolved_actor = Actor.from_dict(actor) if actor is not None else Actor.user()
        if resolved_actor.kind != 'user':
            raise ValueError('A Manual AI entry must be attested by the author (user actor), not an agent.')
        cleaned_date = validate_iso_date(event_date, 'Date of AI use')
        cleaned_tool = validate_line(tool, 'AI tool or platform', maximum=MAX_TOOL, required=True)
        cleaned_description = validate_multiline(
            description,
            'Description of AI assistance',
            maximum=MAX_DESCRIPTION,
            required=True,
        )
        first_line = ' '.join(next((line for line in cleaned_description.split('\n') if line.strip()), '').split())
        summary_candidate = f'{cleaned_tool} ({cleaned_date}): {first_line}'
        if len(summary_candidate) > MAX_SUMMARY:
            summary_candidate = summary_candidate[: MAX_SUMMARY - 1].rstrip() + '…'

        return self.append(
            record_id,
            actor=resolved_actor,
            entry_type='manual_ai_entry',
            category='ai_assistance',
            attestation='user_attested',
            producer=producer,
            summary=summary_candidate,
            details={
                'event_date': cleaned_date,
                'tool': cleaned_tool,
                'description': cleaned_description,
                'attested_by': resolved_actor.name,
                'verified_by_library': False,
            },
            timestamp=timestamp,
        )

    def export(
        self,
        record_id: str,
        *,
        fmt: str = 'html',
        context: ExportContext | None = None,
    ) -> dict[str, Any]:
        """Render a readable HTML or Markdown timeline export together with verification state."""
        cleaned_fmt = fmt.strip().lower()
        if cleaned_fmt == 'md':
            cleaned_fmt = 'markdown'
        if cleaned_fmt not in ('html', 'markdown'):
            raise ValueError("Export format must be 'html' or 'markdown'.")

        cleaned = validate_identifier(record_id, 'record')
        record_dir = self._record_dir(cleaned)
        if not record_dir.exists():
            verification, parsed = verify_chain(
                cleaned,
                raw_log_bytes=None,
                raw_head_bytes=None,
                has_log_file=False,
                has_head_file=False,
            )
        else:
            verification, parsed = self._read_and_verify_synchronized(cleaned, record_dir)

        ctx = context or ExportContext(project_id=cleaned, generated_at=utc_now())
        if ctx.generated_at is None:
            ctx = ExportContext(
                project_id=ctx.project_id,
                project_title=ctx.project_title,
                parent_label=ctx.parent_label,
                ai_policy=ctx.ai_policy,
                author_label=ctx.author_label,
                generated_at=utc_now(),
            )
        content = (
            render_html(parsed, verification, context=ctx)
            if cleaned_fmt == 'html'
            else render_markdown(parsed, verification, context=ctx)
        )
        return {
            'record_id': cleaned,
            'format': cleaned_fmt,
            'filename': safe_export_filename(cleaned, ctx.project_title, cleaned_fmt),
            'media_type': 'text/html; charset=utf-8' if cleaned_fmt == 'html' else 'text/markdown; charset=utf-8',
            'content': content,
            'verification': verification.to_dict(),
        }

    def export_html(self, record_id: str, *, context: ExportContext | None = None) -> str:
        return self.export(record_id, fmt='html', context=context)['content']

    def export_markdown(self, record_id: str, *, context: ExportContext | None = None) -> str:
        return self.export(record_id, fmt='markdown', context=context)['content']
